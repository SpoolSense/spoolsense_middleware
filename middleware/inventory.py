"""
inventory.py — read-only printer and slot inventory for companion apps.

Builds the GET /api/printers response from state the sync services already
cache in app_state. Never calls Moonraker, Spoolman or the printer, so a
read cannot trigger a scan, load, assignment or gcode.
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Any
from urllib.parse import urlsplit

import app_state

_TOOL_RE = re.compile(r"[Tt](\d+)")
_GATE_RE = re.compile(r"G(\d+)")
_KIND_ORDER = {"tool": 0, "lane": 1, "gate": 2}
_SOURCES = ("moonraker", "klipper", "spoolman", "mqtt")


def _classify(name: str) -> tuple[str, int | None]:
    """(kind, index) for a toolhead, lane or gate name."""
    match = _TOOL_RE.fullmatch(name)
    if match:
        return "tool", int(match.group(1))
    match = _GATE_RE.fullmatch(name)
    if match:
        return "gate", int(match.group(1))
    return "lane", None


def _order(name: str) -> tuple[int, int]:
    kind, index = _classify(name)
    return _KIND_ORDER[kind], index or 0


def _spool_id(value: Any) -> int | None:
    """A positive Spoolman id, or None for empty, zero and junk values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if isinstance(value, int) and value > 0:
        return value
    return None


def _slot_names(cfg: dict, load_states: dict, lane_names: list, spools: dict) -> list[str]:
    """Every known slot in printer order: tools and gates by number, AFC
    lanes in the order the printer reported them."""
    names = list(load_states) + list(lane_names)
    names += list(cfg.get("toolheads") or [])
    happy_hare = cfg.get("happy_hare") or {}
    num_gates = happy_hare.get("num_gates")
    if happy_hare.get("enabled") and isinstance(num_gates, int):
        names += [f"G{i}" for i in range(num_gates)]
    names += list(spools)
    unique = dict.fromkeys(n for n in names if isinstance(n, str))
    return sorted(unique, key=_order)


def _printer_identity(cfg: dict) -> tuple[str, str]:
    """(id, name). rest_api.printer_id / printer_name win; the defaults
    derive from moonraker_url and the scanner ids, so they change if
    either does."""
    rest_cfg = cfg.get("rest_api") or {}
    moonraker_url = cfg.get("moonraker_url") or ""
    printer_id = rest_cfg.get("printer_id")
    if not printer_id:
        seed = "\n".join([moonraker_url] + sorted(str(s) for s in cfg.get("scanners") or {}))
        printer_id = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    try:
        host = urlsplit(moonraker_url).hostname
    except ValueError:
        host = None
    return printer_id, rest_cfg.get("printer_name") or host or printer_id


def _toolhead_stage_kind(cfg: dict) -> str:
    """The toolhead pending slot also holds phone-staged Happy Hare spools."""
    if (cfg.get("mobile") or {}).get("action") == "happy_hare_stage":
        return "happy_hare_stage"
    return "toolhead_stage"


def _staged(kind: str, pending: dict | None) -> list[dict[str, Any]]:
    if not pending:
        return []
    uid = pending.get("uid")
    return [{
        "kind": kind,
        "spoolman_id": _spool_id(pending.get("spoolman_id")),
        "tag_uid": str(uid).lower() if uid else None,
    }]


def build_printers() -> dict[str, Any]:
    """Response body for GET /api/printers: this install's one printer."""
    cfg = app_state.cfg
    with app_state.state_lock:
        spools = {name: _spool_id(value) for name, value in app_state.active_spools.items()}
        load_states = dict(app_state.lane_load_states)
        lane_names = list(app_state.lane_statuses)
        stamps = dict(app_state.slot_updated_at)
        tag_uids = {target: getattr(record, "uid", None)
                    for target, record in app_state.active_spool_tracking.items()}
        staged = (_staged("afc_stage", app_state.pending_spool_afc)
                  + _staged(_toolhead_stage_kind(cfg), app_state.pending_spool_toolhead))
        active_index = app_state.indx_active_tool
        health = dict(app_state.service_health)

    moonraker_spool = _spool_id(getattr(app_state.toolhead_status_sync, "active_spool_id", None))
    fresh = health.get("moonraker") == "connected" and health.get("klipper") == "ready"
    # indx_active_tool carries the selected gate on Happy Hare, the mounted tool otherwise
    active_kind = "gate" if (cfg.get("happy_hare") or {}).get("enabled") else "tool"

    slots = []
    for name in _slot_names(cfg, load_states, lane_names, spools):
        kind, index = _classify(name)
        spool = spools.get(name)
        state, verified_by = "unknown", None
        if kind == "lane":
            if spool is not None and load_states.get(name):
                state, verified_by = "loaded", "afc_load_sensor"
            elif spool is not None:
                state = "assigned"
            elif name in load_states and not load_states[name]:
                state = "empty"
        elif spool is not None:
            state = "assigned"
            if kind == active_kind and index == active_index:
                state = "loaded"
                verified_by = "selected_gate" if kind == "gate" else "active_tool"
            elif (kind == "tool" and spool == moonraker_spool
                    and list(spools.values()).count(spool) == 1):
                state, verified_by = "loaded", "moonraker_active_spool"
        elif name in spools or name in stamps:
            state = "empty"
        # Last-known data is never presented as verified
        if state == "loaded" and not fresh:
            state, verified_by = "assigned", None
        updated_at = stamps.get(name)
        slots.append({
            "id": name,
            "kind": kind,
            "index": index,
            "state": state,
            "spoolman_id": spool,
            "tag_uid": tag_uids.get(name),
            "verified_by": verified_by,
            "updated_at": round(updated_at, 3) if updated_at is not None else None,
        })

    printer_id, printer_name = _printer_identity(cfg)
    return {
        "generated_at": round(time.time(), 3),
        "printers": [{
            "id": printer_id,
            "name": printer_name,
            "type": "klipper",
            "stale": not fresh,
            "sources": {name: health.get(name, "unknown") for name in _SOURCES},
            "slots": slots,
            "staged": staged,
        }],
    }
