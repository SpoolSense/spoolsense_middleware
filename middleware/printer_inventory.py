"""Build a read-only snapshot of this installation's printer and assignments."""
from __future__ import annotations

import hashlib
import re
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
_TOOL = re.compile(r"[Tt](\d{1,4})")
_COLOR = re.compile(r"[0-9a-fA-F]{6}")
_PHASE_READY = "ready"

# Accessed under app_state.state_lock. Keep only this installation's last
# observed layout so an outage does not compact discovered AFC lanes.
_last_afc_layout: tuple[str, tuple[Slot, ...]] | None = None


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
        match = _TOOL.fullmatch(cfg["mobile"].get("toolhead", ""))
        if match and int(match[1]) + 1 <= _MAX_POSITION:
            tools.add(int(match[1]))
    return sorted(tools), list(dict.fromkeys(lanes))


def _tool_slots(
    cfg: dict[str, Any],
    tools: list[int],
    live: dict[str, Any] | None,
    previous: dict[str, Any],
    namespace: str | None,
    observed_at: str,
) -> list[Slot]:
    saved = (live or {}).get("save_variables")
    variables = saved.get("variables") if isinstance(saved, dict) else None
    if not isinstance(variables, dict):
        variables = {}
    active_spool = FETCH_ERROR
    if live is not None and namespace and len(tools) == 1 and not has_afc_scanners(cfg):
        moonraker = cfg["moonraker_url"]
        global_source = get_spoolman_server(moonraker, timeout=_READ_TIMEOUT)
        if _spoolman_namespace(global_source) == namespace:
            active_spool = get_active_spool_id(moonraker, timeout=_READ_TIMEOUT)
    slots = []
    kind = "toolhead_stage" if has_toolhead_stage_scanners(cfg) else "toolhead"
    for number in tools:
        name = f"T{number}"
        stored_key = f"t{number}_spool_id"
        if active_spool is not FETCH_ERROR:
            raw = active_spool
        elif stored_key in variables:
            raw = variables[stored_key]
        else:
            raw = previous.get(name)
        assigned = _spool_id(raw) if namespace else None
        # A Klipper macro or Moonraker active-spool setting supplies only a
        # logical assignment. Tool pickup and stored variables do not sense
        # whether filament is physically present.
        state = "last_known" if assigned else "unknown" if live is not None else "unavailable"
        reported_at = observed_at if active_spool is not FETCH_ERROR or stored_key in variables else None
        slots.append(Slot(name, name, number + 1, kind, state, spool_id=assigned, observed_at=reported_at))
    return slots


def _afc_slots(
    data: dict[str, Any],
    printer_settings: dict[str, Any],
    first_position: int,
    namespace: str | None,
    observed_at: str,
) -> list[Slot] | None:
    block = _extract_afc_data(data)
    if not isinstance(block, dict):
        return None
    system = block.get("system", {})
    if not isinstance(system, dict):
        return None
    afc_namespace = _spoolman_namespace(system.get("spoolman"))
    # AFC can use a different catalogue, including none on tag-only rigs.
    # Require a matching source before interpreting numeric spool assignments.
    if afc_namespace != namespace:
        namespace = None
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
                material=_text(lane.get("material")),
            ))
        next_position += ordered[-1][0]
    return slots or None


def _gate_value(status: dict[str, Any], key: str, gate: int) -> Any:
    values = status.get(key)
    return values[gate] if isinstance(values, list) and gate < len(values) else None


def _happy_hare_slots(
    cfg: dict[str, Any],
    live: dict[str, Any] | None,
    previous: dict[str, Any],
    namespace: str | None,
    first_position: int,
    observed_at: str,
) -> list[Slot]:
    mmu = (live or {}).get("mmu")
    if not isinstance(mmu, dict) or mmu.get("enabled") is not True:
        mmu = None
    count = (mmu or {}).get("num_gates", cfg.get("happy_hare", {}).get("num_gates"))
    if type(count) is not int or not 1 <= count <= _MAX_SLOTS:
        return []
    active = (mmu or {}).get("active_filament")
    active_id = _spool_id(active.get("spool_id")) if isinstance(active, dict) else None
    slots = []
    for gate in range(count):
        name = f"G{gate}"
        if mmu is None:
            assigned = _spool_id(previous.get(name)) if namespace else None
            slots.append(Slot(name, name, first_position + gate, "happy_hare_gate",
                              "last_known" if assigned else "unavailable", spool_id=assigned))
            continue
        assigned = _spool_id(_gate_value(mmu, "gate_spool_id", gate)) if namespace else None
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
        slots.append(Slot(
            name, name, first_position + gate, "happy_hare_gate", state,
            verified_loaded=loaded, spool_id=assigned, observed_at=observed_at,
            color_hex=_color(_gate_value(mmu, "gate_color", gate)) if state in ("loaded", "last_known") else None,
            material=_text(_gate_value(mmu, "gate_material", gate)),
        ))
    return slots


def _valid_layout(slots: list[Slot]) -> bool:
    return (
        len(slots) <= _MAX_SLOTS
        and all(slot.position <= _MAX_POSITION for slot in slots)
        and len({slot.id.casefold() for slot in slots}) == len(slots)
        and len({slot.position for slot in slots}) == len(slots)
    )


def printer_snapshot() -> dict[str, Any]:
    """Read Moonraker telemetry without changing assignments or touching Spoolman."""
    global _last_afc_layout
    with app_state.state_lock:
        cfg = app_state.cfg
        previous = app_state.active_spools.copy()
        pending = (
            ("afc_stage", (app_state.pending_spool_afc or {}).copy()),
            ("happy_hare_stage" if cfg.get("happy_hare", {}).get("enabled") else "toolhead_stage",
             (app_state.pending_spool_toolhead or {}).copy()),
        )
    moonraker = cfg.get("moonraker_url", "")
    printer_id = "klipper:" + hashlib.sha256(moonraker.encode()).hexdigest()[:16]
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
    live = query_objects(moonraker, query, timeout=_READ_TIMEOUT, context="printer inventory")
    webhook = live.get("webhooks") if isinstance(live, dict) else None
    if not isinstance(webhook, dict) or webhook.get("state") != _PHASE_READY:
        live = None
    slots = _tool_slots(cfg, tools, live, previous, namespace, observed_at)
    if use_afc:
        first = slots[-1].position + 1 if slots else 1
        data = _fetch_afc_status(timeout=_READ_TIMEOUT) if live is not None else None
        configfile = (live or {}).get("configfile")
        settings = configfile.get("settings") if isinstance(configfile, dict) else None
        afc = _afc_slots(
            data, settings if isinstance(settings, dict) else {},
            first, namespace, observed_at,
        ) if isinstance(data, dict) else None
        with app_state.state_lock:
            if afc is not None and _valid_layout(afc):
                _last_afc_layout = (printer_id, tuple(afc))
            elif _last_afc_layout and _last_afc_layout[0] == printer_id:
                afc = [
                    replace(slot, state="last_known" if slot.spool_id else "unavailable",
                            verified_loaded=False, color_hex=None)
                    for slot in _last_afc_layout[1]
                ]
            else:
                afc = [
                    Slot(lane, lane, first + index, "afc_lane", "unavailable")
                    for index, lane in enumerate(configured_lanes)
                ]
        slots.extend(afc)
    if use_happy_hare:
        first = slots[-1].position + 1 if slots else 1
        hh_namespace = namespace
        if live is not None and namespace is not None:
            hh_source = get_spoolman_server(moonraker, timeout=_READ_TIMEOUT)
            if _spoolman_namespace(hh_source) != namespace:
                hh_namespace = None
        slots.extend(_happy_hare_slots(cfg, live, previous, hh_namespace, first, observed_at))
    if not _valid_layout(slots):
        slots = []
    status = "unavailable" if live is None else "partial"
    if live is not None and slots and all(slot.state in ("loaded", "empty") for slot in slots):
        status = "ready"
    return {
        "schema_version": 1,
        "printer": {"id": printer_id, "name": name, "type": "klipper"},
        "status": status,
        "observed_at": observed_at,
        "spoolman_namespace": namespace,
        "slots": [asdict(slot) for slot in slots],
        "staged": [
            {"kind": kind, "spool_id": _spool_id(value.get("spoolman_id")) if namespace else None}
            for kind, value in pending if value
        ],
    }
