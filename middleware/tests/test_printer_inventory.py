"""Contract tests for the read-only printer inventory endpoint."""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app_state  # noqa: E402
import moonraker_client  # noqa: E402
import printer_inventory  # noqa: E402
from config import _validate_rest_api, split_url_credentials  # noqa: E402
from rest_api import app, inventory_app  # noqa: E402


@pytest.fixture
def printer(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cfg = {
        "moonraker_url": "http://printer.invalid:7125",
        "spoolman_url": "https://spoolman.invalid",
        "scanners": {},
        "rest_api": {"enabled": True, "printer_name": "Test Klipper"},
    }
    monkeypatch.setattr(app_state, "cfg", cfg)
    monkeypatch.setattr(app_state, "active_spools", {})
    monkeypatch.setattr(app_state, "pending_spool_afc", None)
    monkeypatch.setattr(app_state, "pending_spool_toolhead", None)
    monkeypatch.setattr(printer_inventory, "_last_afc_layout", None)
    monkeypatch.setattr(printer_inventory, "_last_mmu_layout", None)
    monkeypatch.setattr(printer_inventory, "_last_tool_layout", None)
    monkeypatch.setattr(moonraker_client.requests, "post", Mock(side_effect=AssertionError("printer write")))
    monkeypatch.setattr(moonraker_client.requests, "patch", Mock(side_effect=AssertionError("catalogue write")))
    # Contract tests read fresh state on every call; cache tests opt back in.
    monkeypatch.setattr(printer_inventory, "_snapshot_cache", None)
    monkeypatch.setattr(printer_inventory, "_SNAPSHOT_TTL", 0.0)
    return cfg


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _scripted_reads(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, script: dict[str, tuple[float, Any]],
) -> list[tuple[str, float]]:
    """Replace requests.get: each path maps to (seconds taken, JSON body or None for a stall)."""
    calls: list[tuple[str, float]] = []

    def read(url: str, *, timeout: float) -> Mock:
        path = next((key for key in script if key in url), None)
        if path is None:
            pytest.fail("unexpected printer read")
        calls.append((path, timeout))
        seconds, body = script[path]
        if body is None or seconds > timeout:
            clock.now += timeout
            raise moonraker_client.requests.Timeout()
        clock.now += seconds
        response = Mock()
        response.json.return_value = body
        return response

    monkeypatch.setattr(moonraker_client.requests, "get", read)
    return calls


def test_companion_app_exposes_only_get_inventory(printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    query = Mock(return_value={"webhooks": {"state": "ready"}})
    monkeypatch.setattr(printer_inventory, "query_objects", query)
    with TestClient(inventory_app) as client:
        response = client.get("/api/printers")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        assert payload["schema_version"] == 1
        assert payload["printer"]["name"] == "Test Klipper"
        assert payload["printer"]["type"] == "klipper"
        assert "printer.invalid" not in response.text
        assert "spoolman.invalid" not in response.text
        assert client.post("/api/printers").status_code == 405
        assert client.post("/api/mobile-scan", json={}).status_code == 404
        assert client.post("/api/save-config", json={}).status_code == 404
        assert client.get("/api/full-config").status_code == 404
    with TestClient(app) as client:
        assert client.get("/api/printers").json()["printer"] == payload["printer"]
    assert query.call_count == 2


def test_independent_rest_settings_and_port_validation() -> None:
    cfg = {}
    _validate_rest_api(cfg)
    assert cfg == {"rest_api": {
        "enabled": False, "port": 5001, "printer_name": "Klipper printer", "single_toolhead": False,
    }}
    cfg = {"rest_api": {
        "enabled": True, "port": 8120, "printer_name": " My printer ", "single_toolhead": True,
    }}
    _validate_rest_api(cfg)
    assert cfg["rest_api"] == {
        "enabled": True, "port": 8120, "printer_name": "My printer", "single_toolhead": True,
    }
    for settings in (
        "yes", [], {"enabled": "yes"}, {"port": True}, {"port": 0}, {"printer_name": ""},
        {"single_toolhead": "true"},
    ):
        with pytest.raises(SystemExit):
            _validate_rest_api({"rest_api": settings})


def test_empty_rest_api_heading_gets_defaults() -> None:
    cfg = yaml.safe_load("rest_api:\n  # enabled: true\n")
    assert cfg == {"rest_api": None}
    _validate_rest_api(cfg)
    assert cfg == {"rest_api": {
        "enabled": False, "port": 5001, "printer_name": "Klipper printer", "single_toolhead": False,
    }}


def test_afc_load_verification_keeps_physical_order_and_pending_intact(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    app_state.pending_spool_afc = {"spoolman_id": 17}
    lanes = {
        "system": {"spoolman": "https://spoolman.invalid"},
        "unit_z": {
            "lane_c": {"lane": 3, "spool_id": 17, "load": False, "prep": True},
            "lane_a": {"lane": 1, "spool_id": 0, "load": False, "prep": False},
            "lane_d": {"lane": 4, "load": True, "prep": True, "color": "123456"},
        },
        "unit_a": {"lane_e": {"lane": 1, "spool_id": 14, "load": True, "prep": True}},
    }
    settings = {
        "afc_stepper lane_c": {"load": "fixture-pin-c"},
        "afc_stepper lane_d": {"load": "fixture-pin-d"},
        "afc_lane lane_e": {"load": "fixture-pin-e"},
    }
    online = Mock(return_value={
        "webhooks": {"state": "ready"},
        "configfile": {"settings": settings},
    })
    monkeypatch.setattr(printer_inventory, "query_objects", online)
    monkeypatch.setattr(printer_inventory, "_fetch_afc_status", Mock(return_value={"status:": {"AFC": lanes}}))

    result = printer_inventory.printer_snapshot()
    assert result["status"] == "partial"
    assert result["staged"] == [{"kind": "afc_stage", "spool_id": 17}]
    slots = result["slots"]
    assert [(s["id"], s["position"]) for s in slots] == [
        ("lane_a", 1), ("lane_c", 3), ("lane_d", 4), ("lane_e", 5),
    ]
    assert [(s["state"], s["verified_loaded"]) for s in slots] == [
        ("empty", False), ("last_known", False), ("loaded", False), ("loaded", True),
    ]
    assert slots[2]["color_hex"] == "#123456"
    assert app_state.pending_spool_afc == {"spoolman_id": 17}
    assert app_state.active_spools == {}

    lanes["unit_z"]["lane_c"]["load"] = True
    assert printer_inventory.printer_snapshot()["slots"][1]["verified_loaded"]
    lanes["unit_z"]["lane_c"]["prep"] = False
    sensorless = printer_inventory.printer_snapshot()["slots"][1]
    assert sensorless["state"] == "last_known" and not sensorless["verified_loaded"]
    lanes["unit_z"]["lane_c"]["prep"] = True
    prior_settings = settings.pop("afc_stepper lane_c")
    sensorless = printer_inventory.printer_snapshot()["slots"][1]
    assert sensorless["state"] == "last_known" and not sensorless["verified_loaded"]
    settings["afc_stepper lane_c"] = prior_settings
    lanes["unit_z"]["lane_c"]["spool_id"] = 19
    assert printer_inventory.printer_snapshot()["slots"][1]["spool_id"] == 19

    lanes["unit_z"]["lane_a"]["lane"] = 0
    invalid_layout = printer_inventory.printer_snapshot()
    assert invalid_layout["status"] == "partial"
    assert [slot["position"] for slot in invalid_layout["slots"]] == [1, 3, 4, 5]
    assert all(not slot["verified_loaded"] for slot in invalid_layout["slots"])

    online.return_value = None
    result = printer_inventory.printer_snapshot()
    assert result["status"] == "unavailable"
    assert [(s["id"], s["position"]) for s in result["slots"]] == [
        ("lane_a", 1), ("lane_c", 3), ("lane_d", 4), ("lane_e", 5),
    ]
    assert all(not slot["verified_loaded"] for slot in result["slots"])
    assert result["slots"][1]["spool_id"] == 19

    printer["spoolman_url"] = "https://replacement-catalogue.invalid"
    changed_catalogue = printer_inventory.printer_snapshot()
    assert [slot["position"] for slot in changed_catalogue["slots"]] == [1, 3, 4, 5]
    assert all(slot["spool_id"] is None for slot in changed_catalogue["slots"])

    printer["spoolman_url"] = "https://spoolman.invalid"
    online.return_value = {
        "webhooks": {"state": "ready"},
        "configfile": {"settings": settings},
    }
    lanes["system"]["spoolman"] = "https://replacement-catalogue.invalid"
    assert all(slot["spool_id"] is None for slot in printer_inventory.printer_snapshot()["slots"])
    online.return_value = None
    assert all(slot["spool_id"] is None for slot in printer_inventory.printer_snapshot()["slots"])


def test_saved_tool_assignments_are_not_physical_verification(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["toolheads"] = ["T10", "T0", "T2"]
    printer["scanners"] = {"fixture-reader": {"action": "toolhead_stage"}}
    app_state.pending_spool_toolhead = {"spoolman_id": 19}
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={
        "webhooks": {"state": "ready"},
        "save_variables": {"variables": {"active_tool": 2, "t2_spool_id": 18, "t0_spool_id": 99}},
    }))
    result = printer_inventory.printer_snapshot()
    assert result["staged"] == [{"kind": "toolhead_stage", "spool_id": 19}]
    assert [(s["id"], s["position"], s["state"], s["spool_id"]) for s in result["slots"]] == [
        ("T0", 1, "last_known", 99), ("T2", 3, "last_known", 18), ("T10", 11, "unknown", None),
    ]
    assert not any(slot["verified_loaded"] for slot in result["slots"])


def test_happy_hare_verifies_only_the_fully_loaded_matching_gate(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["happy_hare"] = {"enabled": True, "num_gates": 4}
    catalogue = Mock(return_value="https://spoolman.invalid")
    monkeypatch.setattr(printer_inventory, "get_spoolman_server", catalogue)
    status = {
        "enabled": True, "num_gates": 4, "gate": 2, "filament_pos": 10,
        "action": "Idle", "spoolman_support": "pull", "active_filament": {"spool_id": 19},
        "runout": False, "sensors": {"extruder": True, "toolhead": None},
        "gate_spool_id": [17, -1, 19, -1], "gate_status": [1, 0, 1, -1],
    }
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={
        "webhooks": {"state": "ready"}, "mmu": status,
    }))
    slots = printer_inventory.printer_snapshot()["slots"]
    assert [s["state"] for s in slots] == ["last_known", "empty", "loaded", "unknown"]
    assert [s["verified_loaded"] for s in slots] == [False, False, True, False]
    for change in (
        {"action": "Selecting"}, {"active_filament": {"spool_id": 18}}, {"filament_pos": 9},
        {"runout": True}, {"gate_status": [1, 0, 0, -1]},
        {"sensors": {}}, {"sensors": {"extruder": True, "toolhead": False}},
    ):
        monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={
            "webhooks": {"state": "ready"}, "mmu": {**status, **change},
        }))
        assert not any(s["verified_loaded"] for s in printer_inventory.printer_snapshot()["slots"])


def test_separate_afc_catalogue_and_overlarge_layout_fail_closed(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={"webhooks": {"state": "ready"}}))
    data = {"system": {"spoolman": "https://other.invalid"}, "unit": {
        "lane": {"lane": 1, "load": True, "prep": True, "spool_id": 12},
    }}
    monkeypatch.setattr(printer_inventory, "_fetch_afc_status", Mock(return_value=data))
    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert not slot["verified_loaded"] and slot["spool_id"] is None
    data["system"]["spoolman"] = None
    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert not slot["verified_loaded"] and slot["spool_id"] is None
    monkeypatch.setattr(printer_inventory, "_last_afc_layout", None)
    data["unit"] = {f"lane_{i}": {"lane": i, "load": True, "spool_id": i} for i in range(1, 67)}
    assert printer_inventory.printer_snapshot()["slots"] == []


def test_spoolman_scope_is_the_same_with_and_without_the_login() -> None:
    with_login = "https://fixture:placeholder@spoolman.invalid:443/"
    clean, auth = split_url_credentials(with_login)
    assert (clean, auth) == ("https://spoolman.invalid:443/", ("fixture", "placeholder"))
    namespace = printer_inventory._spoolman_namespace(clean)
    assert namespace is not None
    assert namespace == printer_inventory._spoolman_namespace(with_login)
    assert namespace == printer_inventory._spoolman_namespace("https://spoolman.invalid")


def test_inventory_uses_read_endpoints_and_preserves_single_tool_assignment(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["scanners"] = {"fixture-reader": {"action": "toolhead", "toolhead": "T0"}}
    printer["rest_api"]["single_toolhead"] = True
    printer["spoolman_url"] = "https://fixture:placeholder@spoolman.invalid:443/"
    calls = []
    moonraker_spoolman = "https://spoolman.invalid"
    variables = None

    def read(url: str, *, timeout: float) -> Mock:
        calls.append((url, timeout))
        response = Mock()
        if url.endswith("/printer/objects/query?webhooks&save_variables"):
            response.json.return_value = {
                "result": {"status": {
                    "webhooks": {"state": "ready"}, "save_variables": {"variables": variables},
                }}
            }
        elif url.endswith("/server/config"):
            response.json.return_value = {"result": {"config": {"spoolman": {"server": moonraker_spoolman}}}}
        elif url.endswith("/server/spoolman/spool_id"):
            response.json.return_value = {"result": {"spool_id": 42}}
        else:
            pytest.fail("unexpected printer read")
        return response

    monkeypatch.setattr(moonraker_client.requests, "get", read)
    with TestClient(inventory_app) as client:
        response = client.get("/api/printers")
    [slot] = response.json()["slots"]
    assert (slot["state"], slot["spool_id"], slot["verified_loaded"]) == ("last_known", 42, False)
    assert response.json()["spoolman_namespace"] == printer_inventory._spoolman_namespace(
        "https://spoolman.invalid"
    )
    assert len(calls) == 3
    assert "placeholder" not in response.text

    calls.clear()
    moonraker_spoolman = "https://different-catalogue.invalid"
    result = printer_inventory.printer_snapshot()
    assert result["slots"][0]["spool_id"] is None
    assert len(calls) == 2
    assert not any(url.endswith("/server/spoolman/spool_id") for url, _timeout in calls)

    calls.clear()
    moonraker_spoolman = "https://spoolman.invalid"
    variables = {"t0_spool_id": 50}
    result = printer_inventory.printer_snapshot()
    assert result["slots"][0]["spool_id"] == 50
    assert len(calls) == 1

    calls.clear()
    variables = {"t0_spool_id": 0}
    result = printer_inventory.printer_snapshot()
    assert result["slots"][0]["spool_id"] is None
    assert len(calls) == 1


@pytest.mark.parametrize("tool", ["T0", "T2"])
def test_one_scanner_target_does_not_prove_a_single_physical_tool(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tool: str,
) -> None:
    printer["scanners"] = {"fixture-reader": {"action": "toolhead", "toolhead": tool}}
    printer["toolheads"] = [tool]
    variables: dict[str, int] = {}
    read_objects = Mock(return_value={"webhooks": {"state": "ready"}, "save_variables": {"variables": variables}})
    monkeypatch.setattr(printer_inventory, "query_objects", read_objects)
    get_catalogue = Mock(return_value="https://spoolman.invalid")
    get_active = Mock(return_value=7)
    monkeypatch.setattr(printer_inventory, "get_spoolman_server", get_catalogue)
    monkeypatch.setattr(printer_inventory, "get_active_spool_id", get_active)
    app_state.active_spools[tool] = 7
    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert slot["spool_id"] is None
    assert slot["state"] == "unknown"

    variables[f"{tool.lower()}_spool_id"] = 42
    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert slot["spool_id"] == 42
    assert slot["state"] == "last_known"

    read_objects.return_value = None
    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert slot["spool_id"] == 42
    assert slot["state"] == "last_known"
    get_catalogue.assert_not_called()
    get_active.assert_not_called()


def test_happy_hare_outage_reuses_only_gate_ids_read_from_the_matching_catalogue(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["happy_hare"] = {"enabled": True, "num_gates": 2}
    reported_catalogue = Mock(return_value="https://other.invalid")
    read_objects = Mock(return_value=None)
    monkeypatch.setattr(printer_inventory, "get_spoolman_server", reported_catalogue)
    monkeypatch.setattr(printer_inventory, "query_objects", read_objects)
    app_state.active_spools["G1"] = 8  # Unscoped gate ID from the websocket.
    assert [slot["spool_id"] for slot in printer_inventory.printer_snapshot()["slots"]] == [None, None]

    online = {
        "webhooks": {"state": "ready"},
        "mmu": {
            "enabled": True, "num_gates": 2, "gate": 1,
            "gate_status": [0, 1], "gate_spool_id": [-1, 17],
            "active_filament": {"spool_id": 17},
            "filament_pos": 10, "action": "Idle", "runout": False,
            "spoolman_support": "pull", "sensors": {"toolhead": True},
        },
    }
    read_objects.return_value = online
    assert printer_inventory.printer_snapshot()["slots"][1]["spool_id"] is None
    read_objects.return_value = None
    assert printer_inventory.printer_snapshot()["slots"][1]["spool_id"] is None

    read_objects.return_value = online
    reported_catalogue.return_value = printer["spoolman_url"]
    assert printer_inventory.printer_snapshot()["slots"][1]["verified_loaded"]
    read_objects.return_value = None
    cached = printer_inventory.printer_snapshot()["slots"][1]
    assert (cached["spool_id"], cached["state"], cached["verified_loaded"]) == (17, "last_known", False)

    printer["spoolman_url"] = "https://newly-configured-catalogue.invalid"
    assert printer_inventory.printer_snapshot()["slots"][1]["spool_id"] is None
    printer["spoolman_url"] = reported_catalogue.return_value
    printer["moonraker_url"] = "http://other-printer.invalid:7125"
    assert printer_inventory.printer_snapshot()["slots"][1]["spool_id"] is None


def test_companion_listener_does_not_start_mobile_app(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import spoolsense
    import uvicorn

    class StartedThread:
        def __init__(self, *, target: Any, name: str, daemon: bool) -> None:
            self.target = target
            assert name == "rest-api" and daemon

        def start(self) -> None:
            self.target()

    service = Mock()
    monkeypatch.setattr(spoolsense.threading, "Thread", StartedThread)
    monkeypatch.setattr(uvicorn, "run", service)
    printer.update(rest_api={"enabled": False}, mobile={"enabled": False})
    spoolsense._start_rest_api()
    service.assert_not_called()

    printer["rest_api"] = {"enabled": True, "port": 4044}
    spoolsense._start_rest_api()
    service.assert_called_once_with(inventory_app, host="0.0.0.0", port=4044, log_level="warning")

    service.reset_mock()
    printer["mobile"] = {"enabled": True, "port": 5001}
    spoolsense._start_rest_api()
    service.assert_called_once_with(app, host="0.0.0.0", port=5001, log_level="warning")


def test_printer_id_is_persisted_and_independent_of_the_moonraker_url(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value=None))
    first = printer_inventory.printer_snapshot()["printer"]["id"]
    assert str(uuid.UUID(first)) == first
    assert json.loads(Path(app_state.PRINTER_ID_FILE).read_text()) == {"printer_id": first}

    printer["moonraker_url"] = "http://renumbered.invalid:7125"
    assert printer_inventory.printer_snapshot()["printer"]["id"] == first

    monkeypatch.setattr(printer_inventory, "_printer_id_memo", None)  # Restart.
    assert printer_inventory.printer_snapshot()["printer"]["id"] == first

    # Another installation with the same Moonraker URL has its own state file.
    monkeypatch.setattr(app_state, "PRINTER_ID_FILE", str(tmp_path / "other" / "printer_id.json"))
    other = printer_inventory.printer_snapshot()["printer"]["id"]
    assert other != first
    assert str(uuid.UUID(other)) == other


@pytest.mark.parametrize("content", [
    "{not json", "[]", '{"printer_id": 7}', '{"printer_id": "klipper:0123"}',
])
def test_unreadable_printer_id_file_is_replaced(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, content: str,
) -> None:
    Path(app_state.PRINTER_ID_FILE).write_text(content)
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value=None))
    printer_id = printer_inventory.printer_snapshot()["printer"]["id"]
    assert str(uuid.UUID(printer_id)) == printer_id
    assert json.loads(Path(app_state.PRINTER_ID_FILE).read_text()) == {"printer_id": printer_id}


def test_unreadable_printer_id_file_is_kept_and_warns(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # Spec: an existing file that cannot be read keeps its content and warns;
    # only a missing file creates and saves a new ID.
    saved = str(uuid.uuid4())
    Path(app_state.PRINTER_ID_FILE).write_text(json.dumps({"printer_id": saved}))
    real_open = open

    def refuse(file, *args, **kwargs):
        if str(file) == app_state.PRINTER_ID_FILE:
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse)
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value=None))
    with caplog.at_level(logging.WARNING, logger="printer_inventory"):
        printer_id = printer_inventory.printer_snapshot()["printer"]["id"]
    assert str(uuid.UUID(printer_id)) == printer_id
    assert printer_id != saved
    assert json.loads(real_open(app_state.PRINTER_ID_FILE).read()) == {"printer_id": saved}
    warnings = [
        record for record in caplog.records
        if record.levelno == logging.WARNING and record.name == "printer_inventory"
    ]
    assert len(warnings) == 1
    assert "cannot read" in warnings[0].getMessage()


def test_unwritable_state_directory_still_serves_a_stable_id(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    monkeypatch.setattr(app_state, "PRINTER_ID_FILE", str(blocker / "printer_id.json"))
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value=None))
    with TestClient(inventory_app) as client:
        first = client.get("/api/printers")
        second = client.get("/api/printers")
    assert first.status_code == 200
    assert first.json()["printer"]["id"] == second.json()["printer"]["id"]


def test_unvalidated_mobile_toolhead_does_not_break_inventory_reads(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["mobile"] = {"enabled": True, "action": "toolhead", "toolhead": 1}
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={"webhooks": {"state": "ready"}}))
    with TestClient(inventory_app) as client:
        response = client.get("/api/printers")
    assert response.status_code == 200
    assert response.json()["slots"] == []
    printer["mobile"]["toolhead"] = "T1"
    assert [slot["id"] for slot in printer_inventory.printer_snapshot()["slots"]] == ["T1"]


def test_staged_spool_moves_to_a_tool_slot_without_sharing_a_kind(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["toolheads"] = ["T0", "T1"]
    printer["scanners"] = {"fixture-reader": {"action": "toolhead_stage"}}
    variables: dict[str, int] = {}
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={
        "webhooks": {"state": "ready"}, "save_variables": {"variables": variables},
    }))
    app_state.pending_spool_toolhead = {"spoolman_id": 19}
    staged = printer_inventory.printer_snapshot()
    assert staged["staged"] == [{"kind": "toolhead_stage", "spool_id": 19}]
    assert [(s["id"], s["kind"], s["state"], s["spool_id"]) for s in staged["slots"]] == [
        ("T0", "toolhead", "unknown", None), ("T1", "toolhead", "unknown", None),
    ]

    # ASSIGN_SPOOL consumes the pending scan and Klipper saves the binding.
    app_state.pending_spool_toolhead = None
    variables.update(active_tool=1, t1_spool_id=19)
    assigned = printer_inventory.printer_snapshot()
    assert assigned["staged"] == []
    assert [
        (s["id"], s["kind"], s["state"], s["spool_id"], s["verified_loaded"]) for s in assigned["slots"]
    ] == [
        ("T0", "toolhead", "unknown", None, False), ("T1", "toolhead", "last_known", 19, False),
    ]


def test_afc_material_follows_color_visibility(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    lanes = {
        "system": {"spoolman": "https://spoolman.invalid"},
        "unit": {
            "loaded": {"lane": 1, "spool_id": 11, "load": True, "prep": True, "color": "112233", "material": "PLA"},
            "known": {"lane": 2, "spool_id": 12, "load": False, "prep": True, "color": "445566", "material": "ABS"},
            "empty": {"lane": 3, "spool_id": 0, "load": False, "prep": False, "color": "778899", "material": "PETG"},
            "unknown": {"lane": 4, "load": True, "prep": False, "color": "AABBCC", "material": "TPU"},
        },
    }
    online = Mock(return_value={
        "webhooks": {"state": "ready"},
        "configfile": {"settings": {"afc_lane loaded": {"load": "fixture-pin"}}},
    })
    monkeypatch.setattr(printer_inventory, "query_objects", online)
    monkeypatch.setattr(printer_inventory, "_fetch_afc_status", Mock(return_value={"status:": {"AFC": lanes}}))
    slots = printer_inventory.printer_snapshot()["slots"]
    assert [(s["state"], s["color_hex"], s["material"]) for s in slots] == [
        ("loaded", "#112233", "PLA"), ("last_known", None, None),
        ("empty", None, None), ("unknown", None, None),
    ]

    online.return_value = None
    slots = printer_inventory.printer_snapshot()["slots"]
    assert [(s["state"], s["color_hex"], s["material"]) for s in slots] == [
        ("last_known", None, None), ("last_known", None, None),
        ("unavailable", None, None), ("unavailable", None, None),
    ]


def test_happy_hare_material_follows_color_visibility(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["happy_hare"] = {"enabled": True, "num_gates": 4}
    monkeypatch.setattr(printer_inventory, "get_spoolman_server", Mock(return_value="https://spoolman.invalid"))
    online = Mock(return_value={"webhooks": {"state": "ready"}, "mmu": {
        "enabled": True, "num_gates": 4, "gate": 2, "filament_pos": 10,
        "action": "Idle", "spoolman_support": "pull", "active_filament": {"spool_id": 19},
        "runout": False, "sensors": {"extruder": True, "toolhead": None},
        "gate_spool_id": [17, -1, 19, -1], "gate_status": [1, 0, 1, -1],
        "gate_color": ["112233", "445566", "778899", "AABBCC"],
        "gate_material": ["PLA", "ABS", "PETG", "TPU"],
    }})
    monkeypatch.setattr(printer_inventory, "query_objects", online)
    slots = printer_inventory.printer_snapshot()["slots"]
    assert [(s["state"], s["color_hex"], s["material"]) for s in slots] == [
        ("last_known", "#112233", "PLA"), ("empty", None, None),
        ("loaded", "#778899", "PETG"), ("unknown", None, None),
    ]

    online.return_value = None
    slots = printer_inventory.printer_snapshot()["slots"]
    assert [(s["state"], s["color_hex"], s["material"]) for s in slots] == [
        ("last_known", None, None), ("unavailable", None, None),
        ("last_known", None, None), ("unavailable", None, None),
    ]


def test_spoolman_disabled_reports_layout_without_spool_ids(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    printer["spoolman_url"] = None
    printer["toolheads"] = ["T0"]
    printer["rest_api"]["single_toolhead"] = True
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    app_state.pending_spool_afc = {"spoolman_id": 17}
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={
        "webhooks": {"state": "ready"},
        "save_variables": {"variables": {"t0_spool_id": 42}},
        "configfile": {"settings": {"afc_lane lane1": {"load": "fixture-pin"}}},
    }))
    monkeypatch.setattr(printer_inventory, "_fetch_afc_status", Mock(return_value={"status:": {"AFC": {
        "system": {"spoolman": "https://spoolman.invalid"},
        "unit": {"lane1": {"lane": 1, "spool_id": 12, "load": True, "prep": True, "material": "PLA"}},
    }}}))
    catalogue = Mock(side_effect=AssertionError("catalogue lookup"))
    monkeypatch.setattr(printer_inventory, "get_spoolman_server", catalogue)
    monkeypatch.setattr(printer_inventory, "get_active_spool_id", catalogue)

    result = printer_inventory.printer_snapshot()
    assert result["spoolman_namespace"] is None
    assert result["status"] == "partial"
    assert result["staged"] == [{"kind": "afc_stage", "spool_id": None}]
    assert [
        (s["id"], s["position"], s["state"], s["spool_id"], s["verified_loaded"]) for s in result["slots"]
    ] == [("T0", 1, "unknown", None, False), ("lane1", 2, "loaded", None, False)]
    assert result["slots"][1]["material"] == "PLA"


def test_afc_loaded_lane_gates_material_by_state_not_by_color(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "material is hidden wherever color_hex is hidden" is the state rule:
    # a loaded lane keeps whichever of the two the provider reports.
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    lanes = {
        "system": {"spoolman": "https://spoolman.invalid"},
        "unit": {
            "no_color": {"lane": 1, "spool_id": 11, "load": True, "prep": True, "material": "PLA"},
            "no_material": {"lane": 2, "spool_id": 12, "load": True, "prep": True, "color": "112233"},
        },
    }
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value={
        "webhooks": {"state": "ready"},
        "configfile": {"settings": {
            "afc_lane no_color": {"load": "fixture-pin"},
            "afc_lane no_material": {"load": "fixture-pin"},
        }},
    }))
    monkeypatch.setattr(printer_inventory, "_fetch_afc_status", Mock(return_value={"status:": {"AFC": lanes}}))
    slots = printer_inventory.printer_snapshot()["slots"]
    assert [(s["id"], s["state"], s["color_hex"], s["material"], s["verified_loaded"]) for s in slots] == [
        ("no_color", "loaded", None, "PLA", True),
        ("no_material", "loaded", "#112233", None, True),
    ]


def test_unwritable_state_directory_warns_once_across_requests(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    # Spec: unwritable state dir -> HTTP 200, same ID on both requests, one
    # WARNING. The memo short-circuits the second attempt, so only the first
    # request logs.
    blocker = tmp_path / "blocker"
    blocker.write_text("")
    monkeypatch.setattr(app_state, "PRINTER_ID_FILE", str(blocker / "printer_id.json"))
    monkeypatch.setattr(printer_inventory, "query_objects", Mock(return_value=None))
    caplog.set_level(logging.DEBUG)
    with TestClient(inventory_app) as client:
        first = client.get("/api/printers")
        second = client.get("/api/printers")
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["printer"]["id"] == second.json()["printer"]["id"]
    warnings = [
        record for record in caplog.records
        if record.levelno == logging.WARNING and record.name == "printer_inventory"
    ]
    assert len(warnings) == 1
    assert "could not save" in warnings[0].getMessage()


def test_snapshot_is_shared_for_the_cache_window(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(printer_inventory, "_now", clock)
    monkeypatch.setattr(printer_inventory, "_SNAPSHOT_TTL", 2.0)
    query = Mock(return_value={"webhooks": {"state": "ready"}})
    monkeypatch.setattr(printer_inventory, "query_objects", query)
    with TestClient(inventory_app) as client:
        first = client.get("/api/printers").json()
        app_state.pending_spool_toolhead = {"spoolman_id": 19}
        clock.now = 1001.5
        assert client.get("/api/printers").json() == first
        assert query.call_count == 1

        printer_inventory.printer_snapshot()["slots"].append("caller edit")
        assert printer_inventory.printer_snapshot() == first
        assert query.call_count == 1

        clock.now = 1002.0
        refreshed = client.get("/api/printers").json()
    assert query.call_count == 2
    assert first["staged"] == []
    assert refreshed["staged"] == [{"kind": "toolhead_stage", "spool_id": 19}]


def test_concurrent_requests_share_one_moonraker_read(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(printer_inventory, "_now", FakeClock())
    monkeypatch.setattr(printer_inventory, "_SNAPSHOT_TTL", 2.0)

    def slow_read(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        time.sleep(0.05)
        return {"webhooks": {"state": "ready"}}

    query = Mock(side_effect=slow_read)
    monkeypatch.setattr(printer_inventory, "query_objects", query)
    start = threading.Barrier(8)
    results: list[dict[str, Any]] = []

    def request() -> None:
        start.wait(timeout=5)
        results.append(printer_inventory.printer_snapshot())

    threads = [threading.Thread(target=request) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(results) == 8
    assert query.call_count == 1
    assert all(result == results[0] for result in results)


def test_stalled_moonraker_costs_one_read_and_logs_at_debug(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    printer["toolheads"] = ["T0"]
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    printer["happy_hare"] = {"enabled": True, "num_gates": 2}
    clock = FakeClock()
    monkeypatch.setattr(printer_inventory, "_now", clock)
    calls = _scripted_reads(monkeypatch, clock, {"/printer/objects/query": (0.0, None)})
    caplog.set_level(logging.DEBUG)

    result = printer_inventory.printer_snapshot()
    assert result["status"] == "unavailable"
    assert [slot["state"] for slot in result["slots"]] == ["unavailable"] * 3
    assert calls == [("/printer/objects/query", 2.0)]
    assert clock.now - 1000.0 == 2.0
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert any("timed out" in record.getMessage() for record in caplog.records)


def test_follow_up_reads_on_afc_and_happy_hare_share_the_request_budget(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    printer["toolheads"] = ["T0"]
    printer["scanners"] = {"fixture-reader": {"action": "afc_stage"}}
    printer["happy_hare"] = {"enabled": True, "num_gates": 2}
    clock = FakeClock()
    monkeypatch.setattr(printer_inventory, "_now", clock)
    calls = _scripted_reads(monkeypatch, clock, {
        "/printer/objects/query": (1.5, {"result": {"status": {
            "webhooks": {"state": "ready"},
            "save_variables": {"variables": {}},
            "mmu": {"enabled": True, "num_gates": 2, "gate_status": [1, 1], "gate_spool_id": [17, 18]},
            "configfile": {"settings": {}},
        }}}),
        "/printer/afc/status": (0.0, None),
        "/server/config": (0.0, None),
    })
    caplog.set_level(logging.DEBUG)

    result = printer_inventory.printer_snapshot()
    assert calls == [("/printer/objects/query", 2.0), ("/printer/afc/status", 1.5)]
    assert clock.now - 1000.0 == 3.0 == printer_inventory._REQUEST_BUDGET
    assert result["status"] == "partial"
    assert [(s["id"], s["state"], s["spool_id"]) for s in result["slots"]] == [
        ("T0", "unknown", None), ("G0", "unknown", None), ("G1", "unknown", None),
    ]
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_follow_up_reads_on_a_single_toolhead_share_the_request_budget(
    printer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    printer["scanners"] = {"fixture-reader": {"action": "toolhead", "toolhead": "T0"}}
    printer["rest_api"]["single_toolhead"] = True
    clock = FakeClock()
    monkeypatch.setattr(printer_inventory, "_now", clock)
    ready = {"result": {"status": {"webhooks": {"state": "ready"}, "save_variables": {"variables": {}}}}}
    catalogue = {"result": {"config": {"spoolman": {"server": "https://spoolman.invalid"}}}}
    script = {
        "/printer/objects/query": (0.5, ready),
        "/server/config": (1.5, catalogue),
        "/server/spoolman/spool_id": (0.0, None),
    }
    calls = _scripted_reads(monkeypatch, clock, script)
    caplog.set_level(logging.DEBUG)

    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert calls == [
        ("/printer/objects/query", 2.0), ("/server/config", 2.0), ("/server/spoolman/spool_id", 1.0),
    ]
    assert clock.now - 1000.0 == 3.0
    assert (slot["state"], slot["spool_id"]) == ("unknown", None)

    # No budget left after the catalogue read: the spool read is skipped.
    calls.clear()
    started = clock.now
    script["/printer/objects/query"] = (1.0, ready)
    script["/server/config"] = (2.0, catalogue)
    [slot] = printer_inventory.printer_snapshot()["slots"]
    assert calls == [("/printer/objects/query", 2.0), ("/server/config", 2.0)]
    assert clock.now - started == 3.0
    assert (slot["state"], slot["spool_id"]) == ("unknown", None)
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
