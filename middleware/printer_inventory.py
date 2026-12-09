"""Build a read-only snapshot of this installation's printer and assignments."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import app_state
from afc_status import _extract_afc_data, _fetch_afc_status
from config import has_afc_scanners, has_toolhead_stage_scanners
from moonraker_client import FETCH_ERROR, get_active_spool_id, get_spoolman_server, query_objects

_MAX_SLOTS = 64
_MAX_POSITION = 4096
_READ_TIMEOUT = 2.0
_SNAPSHOT_TTL = 2.0
_REQUEST_BUDGET = 3.0
_TOOL = re.compile(r"[Tt](\d{1,4})")
_COLOR = re.compile(r"[0-9a-fA-F]{6}")
_PHASE_READY = "ready"

logger = logging.getLogger(__name__)

_printer_id_lock = threading.Lock()
# (state file path, printer ID), accessed under _printer_id_lock.
_printer_id_memo: tuple[str, str] | None = None

_now = time.monotonic
# Held across the Moonraker reads so concurrent requests share one fetch.
_snapshot_lock = threading.Lock()
# (completion time, payload), accessed under _snapshot_lock.
_snapshot_cache: tuple[float, dict[str, Any]] | None = None

# Accessed under app_state.state_lock. Keep only this installation's last
# observed layout per provider so an outage preserves physical positions.
_last_afc_layout: CachedSlotLayout | None = None
_last_mmu_layout: CachedSlotLayout | None = None
_last_tool_layout: CachedSlotLayout | None = None


@dataclass(frozen=True)
class Slot:
    id: str
    name: str
    position: int
    kind: str
    state: str
    verified_loaded: bool = False
    spool_id: int | None = None
    observed_at: str | None = None
    color_hex: str | None = None
    material: str | None = None


@dataclass(frozen=True)
class CachedSlotLayout:
    moonraker_key: str
    namespace: str | None
    observed_at: str
    slots: tuple[Slot, ...]


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:120]
    return None


def _spool_id(value: object) -> int | None:
    if type(value) is int and 0 < value <= 2**53 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9]\d{0,15}", value):
        return _spool_id(int(value))
    return None


def _color(value: object) -> str | None:
    if isinstance(value, str) and _COLOR.fullmatch(value.lstrip("#")):
        return "#" + value.lstrip("#").upper()
    return None


def _spoolman_namespace(value: object) -> str | None:
    """Identify the configured catalogue without including its URL or credentials."""
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment:
            return None
        default_port = 80 if url.scheme == "http" else 443
        host = url.hostname.encode("idna").decode("ascii")
        if ":" in host:
            host = f"[{host}]"
        if url.port and url.port != default_port:
            host = f"{host}:{url.port}"
        path = url.path.rstrip("/").removesuffix("/api/v1")
        canonical = f"{url.scheme}://{host}{path}"
        return "spoolman:" + hashlib.sha256(canonical.encode()).hexdigest()[:16]
    except (ValueError, UnicodeError):
        return None


def _installation_id() -> str:
    """Return the printer ID saved for this installation. Never raises."""
    global _printer_id_memo
    path = app_state.PRINTER_ID_FILE
    with _printer_id_lock:
        if _printer_id_memo is not None and _printer_id_memo[0] == path:
            return _printer_id_memo[1]
        printer_id = None
        try:
            with open(path) as f:
                stored = json.load(f).get("printer_id")
            if isinstance(stored, str):
                printer_id = str(uuid.UUID(stored))
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            # An existing file that cannot be read must survive: overwriting
            # it with a new ID would break the stability this file provides.
            logger.warning(
                "printer inventory: cannot read %s (%s); using a temporary ID without overwriting the file",
                path, exc,
            )
            _printer_id_memo = (path, str(uuid.uuid4()))
            return _printer_id_memo[1]
        except (ValueError, AttributeError):
            pass
        if printer_id is None:
            printer_id = str(uuid.uuid4())
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path + ".tmp", "w") as f:
                    json.dump({"printer_id": printer_id}, f)
                os.replace(path + ".tmp", path)
            except OSError:
                logger.warning(
                    "printer inventory: could not save %s; the printer ID will change on restart", path,
                )
        _printer_id_memo = (path, printer_id)
        return printer_id


def _timeout_left(deadline: float) -> float:
    """Clamp the next Moonraker read to what remains of the request budget."""
    return max(0.0, min(_READ_TIMEOUT, deadline - _now()))


def _configured_targets(cfg: dict[str, Any]) -> tuple[list[int], list[str]]:
    scanner_configs = cfg.get("scanners", {}).values()
    tools = set()
    lanes = []
    for target in (*cfg.get("toolheads", []), *(s.get("toolhead") for s in scanner_configs)):
        match = _TOOL.fullmatch(target) if isinstance(target, str) else None
        if match and int(match[1]) + 1 <= _MAX_POSITION:
            tools.add(int(match[1]))
    for scanner in scanner_configs:
        if scanner.get("action") == "afc_lane" and _text(scanner.get("lane")):
            lanes.append(scanner["lane"])
    if cfg.get("mobile", {}).get("action") == "toolhead":
        target = cfg["mobile"].get("toolhead")
        match = _TOOL.fullmatch(target) if isinstance(target, str) else None
        if match and int(match[1]) + 1 <= _MAX_POSITION:
            tools.add(int(match[1]))
    return sorted(tools), list(dict.fromkeys(lanes))


def _tool_slots(
    cfg: dict[str, Any],
    tools: list[int],
    live: dict[str, Any] | None,
    namespace: str | None,
    moonraker_key: str,
    observed_at: str,
    deadline: float,
) -> list[Slot]:
    global _last_tool_layout
    saved = (live or {}).get("save_variables")
    variables = saved.get("variables") if isinstance(saved, dict) else None
    if not isinstance(variables, dict):
        variables = {}
    active_spool = FETCH_ERROR
    use_cached = True
    mobile = cfg.get("mobile", {})
    # One configured scanner target is not evidence of one physical tool.
    # Use the printer-wide ID only when the operator confirms a single T0
    # and it has no saved assignment.
    if (
        live is not None and namespace and tools == [0]
        and cfg.get("rest_api", {}).get("single_toolhead") is True
        and not has_afc_scanners(cfg) and not has_toolhead_stage_scanners(cfg)
        and not cfg.get("happy_hare", {}).get("enabled")
        and not (mobile.get("enabled") and mobile.get("action") != "toolhead")
        and "t0_spool_id" not in variables and "active_tool" not in variables
    ):
        moonraker = cfg["moonraker_url"]
        timeout = _timeout_left(deadline)
        global_source = get_spoolman_server(moonraker, timeout=timeout) if timeout > 0 else None
        reported_scope = _spoolman_namespace(global_source)
        if reported_scope == namespace:
            timeout = _timeout_left(deadline)
            if timeout > 0:
                active_spool = get_active_spool_id(moonraker, timeout=timeout, quiet=True)
        elif reported_scope is not None:
            use_cached = False
    with app_state.state_lock:
        cached = _last_tool_layout
    previous = (
        {slot.id: slot for slot in cached.slots}
        if use_cached and cached is not None
        and cached.moonraker_key == moonraker_key and cached.namespace == namespace
        else {}
    )
    slots = []
    for number in tools:
        name = f"T{number}"
        stored_key = f"t{number}_spool_id"
        if stored_key in variables or active_spool is not FETCH_ERROR:
            raw = variables.get(stored_key, active_spool)
            assigned = _spool_id(raw) if namespace else None
            reported_at = observed_at
        else:
            # The shared active_spools map can be populated by printer-wide
            # polling. Reuse only an assignment observed by this endpoint.
            cached_slot = previous.get(name)
            assigned = cached_slot.spool_id if cached_slot else None
            reported_at = cached_slot.observed_at if cached_slot else None
        # A Klipper macro or Moonraker active-spool setting supplies only a
        # logical assignment. Tool pickup and stored variables do not sense
        # whether filament is physically present.
        state = "last_known" if assigned else "unknown" if live is not None else "unavailable"
        slots.append(Slot(name, name, number + 1, "toolhead", state, spool_id=assigned, observed_at=reported_at))
    with app_state.state_lock:
        if _last_tool_layout is None or observed_at >= _last_tool_layout.observed_at:
            _last_tool_layout = CachedSlotLayout(moonraker_key, namespace, observed_at, tuple(slots))
    return slots


def _afc_slots(
    block: dict[str, Any],
    printer_settings: dict[str, Any],
    first_position: int,
    namespace: str | None,
    observed_at: str,
) -> list[Slot] | None:
    slots = []
    next_position = first_position
    for unit, lanes in block.items():
        if unit in ("system", "Tools") or not isinstance(lanes, dict):
            continue
        entries = [(name, lane) for name, lane in lanes.items() if name != "system" and isinstance(lane, dict)]
        if not entries:
            continue
        indexes = [lane.get("lane") for _, lane in entries]
        if all(type(index) is int and 0 < index < _MAX_POSITION for index in indexes):
            if len(set(indexes)) != len(indexes):
                return None
            ordered = sorted(zip(indexes, entries), key=lambda entry: entry[0])
        elif all(index is None or (type(index) is int and index == 0) for index in indexes):
            # Older AFC reports provide the unit's configured lane iteration
            # order, but do not publish the physical lane index.
            ordered = list(enumerate(entries, 1))
        else:
            return None
        for index, (name, lane) in ordered:
            if not _text(name) or len(name) > 120:
                return None
            assigned = _spool_id(lane.get("spool_id")) if namespace else None
            load = lane.get("load")
            prep = lane.get("prep")
            # AFC can synthesize load=True without a switch and some units
            # mirror load into prep. Corroborate the reported load using the
            # current Klipper lane configuration.
            lane_settings = printer_settings.get(f"afc_lane {name.lower()}")
            if not isinstance(lane_settings, dict):
                lane_settings = printer_settings.get(f"afc_stepper {name.lower()}")
            load_pin = lane_settings.get("load") if isinstance(lane_settings, dict) else None
            if _text(load_pin) and load is True and prep is True:
                state = "loaded"
            elif assigned:
                state = "last_known"
            elif load is False and prep is False:
                state = "empty"
            else:
                state = "unknown"
            slots.append(Slot(
                name, name, next_position + index - 1, "afc_lane", state,
                verified_loaded=state == "loaded" and assigned is not None,
                spool_id=assigned,
                observed_at=observed_at,
                color_hex=_color(lane.get("color")) if state == "loaded" else None,
                material=_text(lane.get("material")) if state == "loaded" else None,
            ))
        next_position += ordered[-1][0]
    return slots or None


def _gate_value(status: dict[str, Any], key: str, gate: int) -> Any:
    values = status.get(key)
    return values[gate] if isinstance(values, list) and gate < len(values) else None


def _cached_unavailable_slots(
    cached: CachedSlotLayout | None, moonraker_key: str, namespace: str | None,
) -> list[Slot] | None:
    if cached is None or cached.moonraker_key != moonraker_key:
        return None
    scope_matches = namespace is not None and namespace == cached.namespace
    return [
        replace(
            slot, state="last_known" if scope_matches and slot.spool_id else "unavailable",
            spool_id=slot.spool_id if scope_matches else None,
            verified_loaded=False, color_hex=None, material=None,
        )
        for slot in cached.slots
    ]


def _invalidate_changed_scope(
    cached: CachedSlotLayout | None, moonraker_key: str, scope: str | None, observed_at: str,
) -> CachedSlotLayout | None:
    if (
        cached is not None and cached.moonraker_key == moonraker_key
        and observed_at >= cached.observed_at and cached.namespace != scope
    ):
        return replace(cached, namespace=None, observed_at=observed_at)
    return cached


def _happy_hare_slots(
    cfg: dict[str, Any],
    live: dict[str, Any] | None,
    namespace: str | None,
    moonraker_key: str,
    first_position: int,
    observed_at: str,
    deadline: float,
) -> list[Slot]:
    global _last_mmu_layout
    mmu = (live or {}).get("mmu")
    configured_count = cfg.get("happy_hare", {}).get("num_gates", 0)
    if not isinstance(mmu, dict) or mmu.get("enabled") is not True:
        with app_state.state_lock:
            cached = _last_mmu_layout
        # The websocket active_spools map also contains IDs from external
        # catalogues. Only reuse IDs from an earlier scoped inventory read.
        last_known = _cached_unavailable_slots(cached, moonraker_key, namespace)
        if last_known is not None:
            return last_known
        return [
            Slot(f"G{gate}", f"G{gate}", first_position + gate, "happy_hare_gate", "unavailable")
            for gate in range(configured_count)
        ] if type(configured_count) is int and 1 <= configured_count <= _MAX_SLOTS else []

    timeout = _timeout_left(deadline) if namespace else 0.0
    reported_url = get_spoolman_server(cfg["moonraker_url"], timeout=timeout) if timeout > 0 else None
    scope = namespace if namespace and _spoolman_namespace(reported_url) == namespace else None
    count = mmu.get("num_gates", configured_count)
    if type(count) is not int or not 1 <= count <= _MAX_SLOTS:
        with app_state.state_lock:
            _last_mmu_layout = _invalidate_changed_scope(
                _last_mmu_layout, moonraker_key, scope, observed_at,
            )
        return []
    active = mmu.get("active_filament")
    active_id = _spool_id(active.get("spool_id")) if isinstance(active, dict) else None
    slots = []
    for gate in range(count):
        name = f"G{gate}"
        assigned = _spool_id(_gate_value(mmu, "gate_spool_id", gate)) if scope else None
        selected = mmu.get("gate")
        gate_status = _gate_value(mmu, "gate_status", gate)
        sensors = mmu.get("sensors")
        presence = (
            (sensors.get("extruder"), sensors.get("toolhead"))
            if isinstance(sensors, dict) else ()
        )
        filament_position = mmu.get("filament_pos")
        loaded = (
            type(selected) is int and selected == gate
            and type(filament_position) is int and filament_position == 10
            and mmu.get("action") == "Idle"
            and any(value is True for value in presence)
            and all(value is not False for value in presence)
            and mmu.get("runout") is False
            and type(gate_status) is int and gate_status in (1, 2)
            and assigned is not None and assigned == active_id
            and mmu.get("spoolman_support") == "pull"
        )
        if loaded:
            state = "loaded"
        elif type(gate_status) is int and gate_status == 0 and selected != gate:
            state = "empty"
            assigned = None
        elif assigned:
            state = "last_known"
        else:
            state = "unknown"
        show_metadata = state in ("loaded", "last_known")
        slots.append(Slot(
            name, name, first_position + gate, "happy_hare_gate", state,
            verified_loaded=loaded, spool_id=assigned, observed_at=observed_at,
            color_hex=_color(_gate_value(mmu, "gate_color", gate)) if show_metadata else None,
            material=_text(_gate_value(mmu, "gate_material", gate)) if show_metadata else None,
        ))
    with app_state.state_lock:
        if _last_mmu_layout is None or observed_at >= _last_mmu_layout.observed_at:
            _last_mmu_layout = CachedSlotLayout(moonraker_key, scope, observed_at, tuple(slots))
    return slots


def _valid_layout(slots: list[Slot]) -> bool:
    return (
        len(slots) <= _MAX_SLOTS
        and all(slot.position <= _MAX_POSITION for slot in slots)
        and len({slot.id.casefold() for slot in slots}) == len(slots)
        and len({slot.position for slot in slots}) == len(slots)
    )


def _build_snapshot(deadline: float) -> dict[str, Any]:
    """Read Moonraker telemetry without changing assignments or touching Spoolman."""
    global _last_afc_layout
    with app_state.state_lock:
        cfg = app_state.cfg
        pending = (
            ("afc_stage", (app_state.pending_spool_afc or {}).copy()),
            ("happy_hare_stage" if cfg.get("happy_hare", {}).get("enabled") else "toolhead_stage",
             (app_state.pending_spool_toolhead or {}).copy()),
        )
    moonraker = cfg.get("moonraker_url", "")
    moonraker_key = hashlib.sha256(moonraker.encode()).hexdigest()[:16]
    name = cfg.get("rest_api", {}).get("printer_name", "Klipper printer")
    namespace = _spoolman_namespace(cfg.get("spoolman_url"))
    observed_at = datetime.now(timezone.utc).isoformat()
    tools, configured_lanes = _configured_targets(cfg)
    use_afc = has_afc_scanners(cfg) or (
        cfg.get("mobile", {}).get("enabled") and cfg["mobile"].get("action") == "afc_stage"
    )
    use_happy_hare = cfg.get("happy_hare", {}).get("enabled", False)
    query = "webhooks"
    if tools:
        query += "&save_variables"
    if use_happy_hare:
        query += "&mmu"
    if use_afc:
        query += "&configfile=settings"
    live = query_objects(
        moonraker, query, timeout=_timeout_left(deadline), context="printer inventory", quiet=True,
    )
    webhook = live.get("webhooks") if isinstance(live, dict) else None
    if not isinstance(webhook, dict) or webhook.get("state") != _PHASE_READY:
        live = None
    slots = _tool_slots(cfg, tools, live, namespace, moonraker_key, observed_at, deadline)
    if use_afc:
        first = slots[-1].position + 1 if slots else 1
        timeout = _timeout_left(deadline) if live is not None else 0.0
        data = _fetch_afc_status(timeout=timeout, quiet=True) if timeout > 0 else None
        configfile = (live or {}).get("configfile")
        settings = configfile.get("settings") if isinstance(configfile, dict) else None
        afc_data = _extract_afc_data(data) if isinstance(data, dict) else None
        system = afc_data.get("system", {}) if isinstance(afc_data, dict) else None
        source = _spoolman_namespace(system.get("spoolman")) if isinstance(system, dict) else None
        scope = namespace if source == namespace else None
        afc = _afc_slots(
            afc_data, settings if isinstance(settings, dict) else {},
            first, scope, observed_at,
        ) if isinstance(afc_data, dict) else None
        with app_state.state_lock:
            if afc is not None and _valid_layout(afc):
                if _last_afc_layout is None or observed_at >= _last_afc_layout.observed_at:
                    _last_afc_layout = CachedSlotLayout(moonraker_key, scope, observed_at, tuple(afc))
            else:
                # When AFC responds, its report can rule out the cached scope
                # even if its lane data are malformed.
                if afc_data is not None:
                    _last_afc_layout = _invalidate_changed_scope(
                        _last_afc_layout, moonraker_key, scope, observed_at,
                    )
                fallback_scope = scope if afc_data is not None else namespace
                afc = _cached_unavailable_slots(_last_afc_layout, moonraker_key, fallback_scope)
                if afc is None:
                    afc = [
                        Slot(lane, lane, first + index, "afc_lane", "unavailable")
                        for index, lane in enumerate(configured_lanes)
                    ]
        slots.extend(afc)
    if use_happy_hare:
        first = slots[-1].position + 1 if slots else 1
        slots.extend(_happy_hare_slots(cfg, live, namespace, moonraker_key, first, observed_at, deadline))
    if not _valid_layout(slots):
        slots = []
    status = "unavailable" if live is None else "partial"
    if live is not None and slots and all(slot.state in ("loaded", "empty") for slot in slots):
        status = "ready"
    return {
        "schema_version": 1,
        "printer": {"id": _installation_id(), "name": name, "type": "klipper"},
        "status": status,
        "observed_at": observed_at,
        "spoolman_namespace": namespace,
        "slots": [asdict(slot) for slot in slots],
        "staged": [
            {"kind": kind, "spool_id": _spool_id(value.get("spoolman_id")) if namespace else None}
            for kind, value in pending if value
        ],
    }


def printer_snapshot() -> dict[str, Any]:
    """Return the inventory snapshot, shared between requests for a short time."""
    global _snapshot_cache
    with _snapshot_lock:
        if _snapshot_cache is None or _now() - _snapshot_cache[0] >= _SNAPSHOT_TTL:
            snapshot = _build_snapshot(_now() + _REQUEST_BUDGET)
            _snapshot_cache = (_now(), snapshot)
        return copy.deepcopy(_snapshot_cache[1])
