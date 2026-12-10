"""
Tests for rest_api.py — FastAPI HTTP endpoints: config summary, mobile-scan
processing, and assign-tool ASSIGN_SPOOL macro dispatch.
"""
from __future__ import annotations

import copy
import os
import sys
import threading
import types
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

sys.modules.setdefault("paho", MagicMock())
sys.modules.setdefault("paho.mqtt", MagicMock())
sys.modules.setdefault("paho.mqtt.client", MagicMock())
sys.modules.setdefault("watchdog", MagicMock())
sys.modules.setdefault("watchdog.observers", MagicMock())
sys.modules.setdefault("watchdog.events", MagicMock())

# Stub heavy optional modules so rest_api.py can be imported in isolation
for _mod in (
    "var_watcher",
    "tag_sync",
    "tag_sync.policy",
    "tag_sync.scanner_writer",
    "spoolman",
    "spoolman.client",
    "yaml",
):
    sys.modules.setdefault(_mod, MagicMock())

import app_state  # noqa: E402
app_state.DISPATCHER_AVAILABLE = True

from fastapi.testclient import TestClient  # noqa: E402
from state.models import ScanEvent  # noqa: E402

# rest_api imports activation._activate_from_scan and publishers.klipper._send_gcode;
# both require live Moonraker — patch them out for unit tests
with (
    patch("activation._activate_from_scan"),
    patch("publishers.klipper._send_gcode"),
):
    from rest_api import app, _redacted_full_config  # noqa: E402

client = TestClient(app)


def _reset_app_state(
    mobile_enabled: bool = True,
    mobile_action: str = "afc_stage",
) -> None:
    app_state.cfg = {
        "moonraker_url": "http://moonraker:7125",
        "spoolman_url": "http://spoolman:7912",
        "mobile": {
            "enabled": mobile_enabled,
            "action": mobile_action,
        },
        "scanners": {
            "ecb338": {"action": "afc_lane", "lane": "lane1"},
        },
        "toolheads": ["T0", "T1"],
        "low_spool_threshold": 100,
    }
    app_state.lane_locks = {}
    app_state.active_spools = {}
    app_state.pending_spool_afc = None
    app_state.pending_spool_toolhead = None
    app_state.pending_spool_toolhead_gen = 0
    app_state.state_lock = threading.Lock()
    import tempfile
    app_state.TRACKING_FILE = os.path.join(tempfile.gettempdir(), "ss-test-tracking.json")
    app_state.spoolman_client = None


def _make_scan_event(**kwargs) -> ScanEvent:
    """Minimal ScanEvent for route-level tests."""
    from datetime import datetime, timezone
    defaults = dict(
        source="mobile",
        target_id="mobile",
        scanned_at=datetime.now(timezone.utc).isoformat(),
        uid="aabbccdd",
        present=True,
        tag_data_valid=True,
        blank=False,
        material_type="PLA",
        material_name="PLA Basic",
        color_hex="FF0000",
        remaining_weight_g=200.0,
        scanner_spoolman_id=42,
    )
    defaults.update(kwargs)
    return ScanEvent(**defaults)


# ---------------------------------------------------------------------------
# GET /api/config
# ---------------------------------------------------------------------------

class TestGetConfig(unittest.TestCase):

    def setUp(self):
        _reset_app_state()

    def test_returns_200(self):
        resp = client.get("/api/config")
        self.assertEqual(resp.status_code, 200)

    def test_contains_mobile_section(self):
        resp = client.get("/api/config")
        data = resp.json()
        self.assertIn("mobile", data)
        self.assertEqual(data["mobile"]["enabled"], True)

    def test_scanners_view_is_list(self):
        resp = client.get("/api/config")
        data = resp.json()
        self.assertIsInstance(data["scanners"], list)

    def test_scanner_entry_has_expected_keys(self):
        resp = client.get("/api/config")
        scanner = resp.json()["scanners"][0]
        self.assertIn("device_id", scanner)
        self.assertIn("action", scanner)
        self.assertIn("target", scanner)

    def test_spoolman_url_present(self):
        resp = client.get("/api/config")
        self.assertEqual(resp.json()["spoolman_url"], "http://spoolman:7912")

    def test_toolheads_forwarded_to_mobile(self):
        resp = client.get("/api/config")
        self.assertEqual(resp.json()["mobile"]["toolheads"], ["T0", "T1"])


# ---------------------------------------------------------------------------
# POST /api/mobile-scan
# ---------------------------------------------------------------------------

class TestMobileScan(unittest.TestCase):

    def setUp(self):
        _reset_app_state(mobile_enabled=True, mobile_action="afc_stage")

    def _post(self, payload: dict):
        return client.post("/api/mobile-scan", json=payload)

    def test_returns_503_when_mobile_disabled(self):
        _reset_app_state(mobile_enabled=False)
        resp = self._post({"uid": "aabb", "present": True, "tag_data_valid": True})
        self.assertEqual(resp.status_code, 503)

    def test_valid_scan_returns_success(self):
        scan = _make_scan_event()
        with (
            patch("rest_api.detect_and_parse", return_value=scan),
            patch("rest_api._activate_from_scan"),
        ):
            resp = self._post({"uid": "aabbccdd", "present": True, "tag_data_valid": True})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])

    def test_absent_tag_returns_failure(self):
        scan = _make_scan_event(present=False)
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "aabbccdd", "present": False, "tag_data_valid": False})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["success"])

    def test_toolhead_stage_stores_pending_spool(self):
        _reset_app_state(mobile_enabled=True, mobile_action="toolhead_stage")
        scan = _make_scan_event()
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "aabbccdd", "present": True, "tag_data_valid": True})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["pending"])
        # Pending spool was stored in app_state
        self.assertIsNotNone(app_state.pending_spool_toolhead)

    def test_toolhead_stage_pending_uid_stored_as_sent(self):
        # Frozen iOS contract: /api/status echoes the pending dict and the
        # shipped app reads the uid back — it must keep the case the app sent
        _reset_app_state(mobile_enabled=True, mobile_action="toolhead_stage")
        scan = _make_scan_event(uid="AABBCCDD")
        with patch("rest_api.detect_and_parse", return_value=scan):
            self._post({"uid": "AABBCCDD", "present": True, "tag_data_valid": True})
        self.assertEqual(app_state.pending_spool_toolhead["uid"], "AABBCCDD")

    def test_toolhead_stage_replaced_flag_set_on_second_scan(self):
        _reset_app_state(mobile_enabled=True, mobile_action="toolhead_stage")
        # Pre-populate a pending spool to simulate scanning twice
        app_state.pending_spool_toolhead = {"uid": "00000000", "spoolman_id": 1}
        scan = _make_scan_event()
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "aabbccdd", "present": True, "tag_data_valid": True})
        self.assertTrue(resp.json()["replaced"])

    def test_ios_temp_and_length_fields_reach_the_parser(self):
        # The shipped app sends these; the model silently dropped them (#101)
        captured = {}
        def fake_parse(payload, target_id, topic=""):
            captured.update(payload)
            return _make_scan_event()
        with (
            patch("rest_api.detect_and_parse", side_effect=fake_parse),
            patch("rest_api._activate_from_scan"),
        ):
            resp = self._post({
                "uid": "AABB", "present": True, "tag_data_valid": True,
                "min_print_temp": 190, "max_print_temp": 220,
                "min_bed_temp": 50, "max_bed_temp": 60,
                "filament_length_m": 240.0,
            })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(captured["min_print_temp"], 190)
        self.assertEqual(captured["max_print_temp"], 220)
        self.assertEqual(captured["min_bed_temp"], 50)
        self.assertEqual(captured["max_bed_temp"], 60)
        self.assertEqual(captured["filament_length_m"], 240.0)

    def test_parse_error_returns_failure_not_500(self):
        with patch("rest_api.detect_and_parse", side_effect=ValueError("bad format")):
            resp = self._post({"uid": "aabbccdd", "present": True, "tag_data_valid": True})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["success"])


# ---------------------------------------------------------------------------
# POST /api/assign-tool
# ---------------------------------------------------------------------------

class TestAssignTool(unittest.TestCase):

    def setUp(self):
        _reset_app_state(mobile_enabled=True, mobile_action="toolhead_stage")
        # Pre-populate a pending spool so assign-tool has something to work with
        app_state.pending_spool_toolhead = {
            "uid": "aabbccdd",
            "spoolman_id": 42,
            "color_hex": "FF0000",
            "material": "PLA",
            "remaining_g": 200.0,
        }

    def _post(self, toolhead: str):
        return client.post("/api/assign-tool", json={"toolhead": toolhead})

    def test_returns_503_when_mobile_disabled(self):
        _reset_app_state(mobile_enabled=False, mobile_action="toolhead_stage")
        resp = self._post("T0")
        self.assertEqual(resp.status_code, 503)

    def test_returns_failure_for_wrong_action_mode(self):
        _reset_app_state(mobile_enabled=True, mobile_action="afc_stage")
        resp = self._post("T0")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["success"])

    def test_valid_assign_sends_gcode_and_returns_success(self):
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post("T0")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        # ASSIGN_SPOOL TOOL= must be sent — this is the contract with Klipper macros
        mock_gcode.assert_called_once()
        call_args = mock_gcode.call_args[0]
        self.assertIn("ASSIGN_SPOOL", call_args[1])
        self.assertIn("T0", call_args[1])

    def test_toolhead_uppercased(self):
        # Mobile clients may send lowercase toolhead names
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post("t0")
        self.assertEqual(resp.status_code, 200)
        call_args = mock_gcode.call_args[0]
        self.assertIn("T0", call_args[1])

    def test_invalid_toolhead_returns_failure(self):
        with patch("rest_api.send_gcode"):
            resp = self._post("T9")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["success"])

    def test_no_pending_spool_returns_409(self):
        app_state.pending_spool_afc = None
        app_state.pending_spool_toolhead = None
        resp = self._post("T0")
        self.assertEqual(resp.status_code, 409)

    def test_moonraker_error_returns_502(self):
        with patch("rest_api.send_gcode", side_effect=Exception("connection refused")):
            resp = self._post("T0")
        self.assertEqual(resp.status_code, 502)

    def test_response_includes_spool_id(self):
        with patch("rest_api.send_gcode"):
            resp = self._post("T0")
        self.assertEqual(resp.json()["spool_id"], 42)


class TestAssignToolSpoolBinding(unittest.TestCase):
    """POST /api/assign-tool with uid binding — rejects stale assignments
    when another scan replaced pending_spool between mobile-scan and
    assign-tool (spoolsense-mobile #31)."""

    def setUp(self):
        _reset_app_state(mobile_enabled=True, mobile_action="toolhead_stage")
        app_state.pending_spool_toolhead = {
            "uid": "aabbccdd",
            "spoolman_id": 42,
            "color_hex": "FF0000",
            "material": "PLA",
            "remaining_g": 200.0,
        }

    def _post(self, payload: dict):
        return client.post("/api/assign-tool", json=payload)

    def test_matching_uid_assigns(self):
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post({"toolhead": "T0", "uid": "aabbccdd"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        mock_gcode.assert_called_once()

    def test_uid_match_is_case_insensitive(self):
        # Mobile sends uppercase hex; middleware stores lowercase elsewhere
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post({"toolhead": "T0", "uid": "AABBCCDD"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        mock_gcode.assert_called_once()

    def test_mismatched_uid_returns_409(self):
        # A second scan replaced pending_spool after this client scanned
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post({"toolhead": "T0", "uid": "11223344"})
        self.assertEqual(resp.status_code, 409)
        detail = resp.json()["detail"]
        self.assertEqual(detail["code"], "pending_spool_changed")
        self.assertIn("rescan", detail["message"].lower())
        # Must reject before any gcode goes out — never assign the wrong spool
        mock_gcode.assert_not_called()

    def test_omitted_uid_preserves_old_behavior(self):
        # Old mobile clients send only {"toolhead": ...} — no binding check
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post({"toolhead": "T0"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        mock_gcode.assert_called_once()

    def test_uid_with_no_pending_returns_409(self):
        app_state.pending_spool_afc = None
        app_state.pending_spool_toolhead = None
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post({"toolhead": "T0", "uid": "aabbccdd"})
        self.assertEqual(resp.status_code, 409)
        mock_gcode.assert_not_called()

    def test_pending_record_without_uid_returns_409(self):
        # Pending record lacks a uid — binding can't be verified, refuse to guess
        app_state.pending_spool_toolhead = {"spoolman_id": 42}
        with patch("rest_api.send_gcode") as mock_gcode:
            resp = self._post({"toolhead": "T0", "uid": "aabbccdd"})
        self.assertEqual(resp.status_code, 409)
        mock_gcode.assert_not_called()

    def test_spool_id_accepted(self):
        # spool_id rides along for the mobile half — accepted without error;
        # response spool_id still comes from the pending record
        with patch("rest_api.send_gcode"):
            resp = self._post({"toolhead": "T0", "uid": "aabbccdd", "spool_id": 42})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["spool_id"], 42)

    def test_mismatch_rejected_before_moonraker_call(self):
        # If the check ran after the gcode call, a stale uid would surface as
        # 502 (Moonraker down) instead of 409 — pin the ordering
        with patch("rest_api.send_gcode", side_effect=Exception("unreachable")) as mock_gcode:
            resp = self._post({"toolhead": "T0", "uid": "deadbeef"})
        self.assertEqual(resp.status_code, 409)
        mock_gcode.assert_not_called()


class TestUnlockTarget(unittest.TestCase):
    """POST /api/unlock/{target} — explicit unlock for #76."""

    def setUp(self):
        _reset_app_state()
        # Mix of toolhead + AFC scanners so we cover both target kinds
        app_state.cfg["scanners"] = {
            "ecb338": {"action": "afc_lane", "lane": "lane1"},
            "f08538": {"action": "toolhead", "toolhead": "T0"},
        }

    def test_unlocks_locked_target(self):
        app_state.lane_locks["T0"] = True
        resp = client.post("/api/unlock/T0")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["toolhead"], "T0")
        self.assertFalse(app_state.lane_locks["T0"])

    def test_idempotent_when_already_unlocked(self):
        app_state.lane_locks["T0"] = False
        resp = client.post("/api/unlock/T0")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        self.assertIn("already unlocked", resp.json()["message"])

    def test_works_for_afc_lane_target(self):
        app_state.lane_locks["lane1"] = True
        resp = client.post("/api/unlock/lane1")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(app_state.lane_locks["lane1"])

    def test_unknown_target_returns_404(self):
        # Targets not present in the scanner config are rejected — prevents
        # callers from poisoning lane_locks with arbitrary keys
        resp = client.post("/api/unlock/T99")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("Unknown target", resp.json()["detail"])

    def test_does_not_touch_other_targets(self):
        app_state.lane_locks["T0"] = True
        app_state.lane_locks["lane1"] = True
        client.post("/api/unlock/T0")
        self.assertFalse(app_state.lane_locks["T0"])
        self.assertTrue(app_state.lane_locks["lane1"])


class TestMobileScanHappyHare(unittest.TestCase):
    """mobile.action happy_hare_stage: scan stages for the gate picker (#82/#91
    HH-for-mobile). The bind writes to Spoolman, so scans resolve the spool
    at scan time and reject unknown tags with a visible message."""

    def setUp(self):
        _reset_app_state(mobile_enabled=True, mobile_action="happy_hare_stage")
        app_state.cfg["happy_hare"] = {"enabled": True, "printer_name": "muffin",
                                       "num_gates": 4}
        app_state.cfg["toolheads"] = ["G0", "G1", "G2", "G3"]

    def _post(self, payload):
        return client.post("/api/mobile-scan", json=payload)

    def test_scan_stages_with_uid_resolved_spool(self):
        scan = _make_scan_event(uid="AABB11")
        scan.scanner_spoolman_id = 42
        app_state.spoolman_client = MagicMock()
        app_state.spoolman_client.find_by_nfc.return_value = {"id": 42}
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "AABB11", "present": True,
                               "tag_data_valid": True, "spoolman_id": 42})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        self.assertTrue(resp.json()["pending"])
        self.assertEqual(resp.json()["spool_id"], 42)
        self.assertEqual(app_state.pending_spool_toolhead["spoolman_id"], 42)
        self.assertEqual(app_state.pending_spool_toolhead["uid"], "AABB11")

    def test_uid_resolution_beats_stale_payload_id(self):
        # A relinked tag: payload still carries the OLD spool id — the uid
        # lookup is authoritative and must win
        scan = _make_scan_event(uid="AABB11")
        scan.scanner_spoolman_id = 42
        app_state.spoolman_client = MagicMock()
        app_state.spoolman_client.find_by_nfc.return_value = {"id": 77}
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "AABB11", "present": True,
                               "tag_data_valid": True, "spoolman_id": 42})
        self.assertEqual(resp.json()["spool_id"], 77)
        self.assertEqual(app_state.pending_spool_toolhead["spoolman_id"], 77)

    def test_scan_without_id_resolves_via_spoolman_lookup(self):
        scan = _make_scan_event(uid="AABB11")
        scan.scanner_spoolman_id = None
        app_state.spoolman_client = MagicMock()
        app_state.spoolman_client.find_by_nfc.return_value = {"id": 7}
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "AABB11", "present": True,
                               "tag_data_valid": True})
        self.assertTrue(resp.json()["success"])
        self.assertEqual(app_state.pending_spool_toolhead["spoolman_id"], 7)

    def test_unknown_spool_rejected_with_message(self):
        scan = _make_scan_event(uid="AABB11")
        scan.scanner_spoolman_id = None
        app_state.spoolman_client = MagicMock()
        app_state.spoolman_client.find_by_nfc.return_value = None
        with patch("rest_api.detect_and_parse", return_value=scan):
            resp = self._post({"uid": "AABB11", "present": True,
                               "tag_data_valid": True})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["success"])
        self.assertIn("Spoolman", resp.json()["message"])
        self.assertIsNone(app_state.pending_spool_toolhead)


class TestAssignGate(unittest.TestCase):
    """Gate-targeted assign for happy_hare_stage — same uid/409 contract as
    the toolhead flow; the endpoint itself consumes the stage and restores
    it on a failed bind."""

    def setUp(self):
        _reset_app_state(mobile_enabled=True, mobile_action="happy_hare_stage")
        app_state.cfg["happy_hare"] = {"enabled": True, "printer_name": "muffin",
                                       "num_gates": 4}
        app_state.cfg["toolheads"] = ["G0", "G1", "G2", "G3"]
        self.pending = {"spoolman_id": 42, "uid": "AABB11", "color_hex": "FF0000",
                        "material": "PLA", "remaining_g": 500.0}
        app_state.pending_spool_toolhead = dict(self.pending)

    def _assign(self, toolhead="G1", uid="AABB11"):
        body = {"toolhead": toolhead}
        if uid is not None:
            body["uid"] = uid
        return client.post("/api/assign-tool", json=body)

    def test_assign_binds_and_consumes_stage(self):
        with patch("happy_hare.bind_spool_to_gate", return_value=True) as mock_bind:
            resp = self._assign("G1")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["success"])
        self.assertEqual(resp.json()["toolhead"], "G1")
        self.assertEqual(resp.json()["spool_id"], 42)
        mock_bind.assert_called_once_with(1, 42)
        self.assertIsNone(app_state.pending_spool_toolhead)

    def test_lowercase_gate_name_accepted(self):
        with patch("happy_hare.bind_spool_to_gate", return_value=True) as mock_bind:
            resp = self._assign("g2")
        self.assertTrue(resp.json()["success"])
        mock_bind.assert_called_once_with(2, 42)

    def test_no_pending_returns_409(self):
        app_state.pending_spool_toolhead = None
        resp = self._assign("G1")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["code"], "no_pending_spool")

    def test_stale_uid_returns_409_and_keeps_stage(self):
        resp = self._assign("G1", uid="DIFFERENT")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["code"], "pending_spool_changed")
        self.assertIsNotNone(app_state.pending_spool_toolhead)

    def test_invalid_gate_name_rejected(self):
        for bad in ("T0", "G9", "gate1"):
            resp = self._assign(bad)
            self.assertEqual(resp.status_code, 200, bad)
            self.assertFalse(resp.json()["success"], bad)
        self.assertIsNotNone(app_state.pending_spool_toolhead)

    def test_failed_bind_restores_stage_and_returns_502(self):
        with patch("happy_hare.bind_spool_to_gate", return_value=False):
            resp = self._assign("G1")
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(app_state.pending_spool_toolhead["spoolman_id"], 42)

    def test_failed_bind_does_not_overwrite_newer_scan(self):
        newer = {"spoolman_id": 99, "uid": "CCDD22"}
        def bind_and_stage(gate, spool_id):
            app_state.pending_spool_toolhead = newer
            app_state.pending_spool_toolhead_gen += 1
            return False
        with patch("happy_hare.bind_spool_to_gate", side_effect=bind_and_stage):
            resp = self._assign("G1")
        self.assertEqual(resp.status_code, 502)
        self.assertIs(app_state.pending_spool_toolhead, newer)

    def test_failed_bind_does_not_resurrect_consumed_newer_scan(self):
        # ABA: during our slow failing bind, a newer scan is staged AND
        # consumed by a concurrent assign — the slot is None again, but
        # restoring our stale claim would resurrect a ghost spool
        def bind_stage_and_consume(gate, spool_id):
            app_state.pending_spool_toolhead = {"spoolman_id": 99, "uid": "CCDD22"}
            app_state.pending_spool_toolhead_gen += 1
            app_state.pending_spool_toolhead = None   # concurrent assign consumed it
            return False
        with patch("happy_hare.bind_spool_to_gate", side_effect=bind_stage_and_consume):
            resp = self._assign("G1")
        self.assertEqual(resp.status_code, 502)
        self.assertIsNone(app_state.pending_spool_toolhead)


class TestDeductionApplied(unittest.TestCase):
    """POST /api/deductions/{uid}/applied — legacy full clear (empty body,
    shipped mobile 1.0.0) and partial acknowledgment via applied_g (#94)."""

    def setUp(self) -> None:
        _reset_app_state()
        app_state.pending_mobile_deductions = {"aabb11": 25.5}

    def test_empty_body_clears_all_legacy(self) -> None:
        # Shipped 1.0.0 posts `{}` and expects a full clear
        resp = client.post("/api/deductions/AABB11/applied", json={})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["cleared_g"], 25.5)
        self.assertEqual(data["remaining_pending_g"], 0.0)
        self.assertNotIn("aabb11", app_state.pending_mobile_deductions)

    def test_no_body_clears_all_legacy(self) -> None:
        resp = client.post("/api/deductions/AABB11/applied")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["cleared_g"], 25.5)
        self.assertNotIn("aabb11", app_state.pending_mobile_deductions)

    def test_partial_apply_retains_remainder(self) -> None:
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"applied_g": 10.0})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["cleared_g"], 10.0)
        self.assertEqual(data["remaining_pending_g"], 15.5)
        # Remainder visible on the read endpoint
        get_resp = client.get("/api/deductions/AABB11")
        self.assertEqual(get_resp.json()["pending_g"], 15.5)

    def test_full_amount_clears_entry(self) -> None:
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"applied_g": 25.5})
        self.assertEqual(resp.json()["cleared_g"], 25.5)
        self.assertEqual(resp.json()["remaining_pending_g"], 0.0)
        self.assertNotIn("aabb11", app_state.pending_mobile_deductions)

    def test_overshoot_clamps_to_pending(self) -> None:
        # Clock skew vs a concurrent scanner deduction — clamp, don't error
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"applied_g": 30.0})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["cleared_g"], 25.5)
        self.assertEqual(resp.json()["remaining_pending_g"], 0.0)
        self.assertNotIn("aabb11", app_state.pending_mobile_deductions)

    def test_apply_against_no_pending_is_noop(self) -> None:
        resp = client.post("/api/deductions/UNSEEN99/applied",
                           json={"applied_g": 5.0})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["cleared_g"], 0.0)
        self.assertEqual(resp.json()["remaining_pending_g"], 0.0)

    def test_zero_applied_rejected(self) -> None:
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"applied_g": 0})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_negative_applied_rejected(self) -> None:
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"applied_g": -5.0})
        self.assertEqual(resp.status_code, 400)

    def test_non_numeric_applied_rejected(self) -> None:
        for bad in ("10.0", True, [10], None):
            resp = client.post("/api/deductions/AABB11/applied",
                               json={"applied_g": bad})
            self.assertEqual(resp.status_code, 400, f"bad value: {bad!r}")
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_non_finite_applied_rejected(self) -> None:
        # Python's JSON parser accepts bare NaN/Infinity tokens — they pass
        # numeric comparisons and would corrupt the stored pending value
        for bad in ("NaN", "Infinity", "-Infinity"):
            resp = client.post("/api/deductions/AABB11/applied",
                               content='{"applied_g": %s}' % bad,
                               headers={"Content-Type": "application/json"})
            self.assertEqual(resp.status_code, 400, f"bad value: {bad}")
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_top_level_null_body_rejected(self) -> None:
        # Explicit `null` is malformed, not a legacy clear — pending survives
        resp = client.post("/api/deductions/AABB11/applied",
                           content="null",
                           headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_malformed_json_body_rejected(self) -> None:
        resp = client.post("/api/deductions/AABB11/applied",
                           content='{"applied_g": ',
                           headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_oversized_integer_rejected(self) -> None:
        # A JSON integer too large for float conversion must 400, not 500
        resp = client.post("/api/deductions/AABB11/applied",
                           content='{"applied_g": %s}' % ("9" * 400),
                           headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_nonempty_body_without_applied_g_rejected(self) -> None:
        # A misspelled field must not silently clear the full pending value —
        # only an absent or empty body means legacy full clear
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"appliedG": 10.0})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(app_state.pending_mobile_deductions["aabb11"], 25.5)

    def test_repeated_partial_posts_subtract_again(self) -> None:
        # Documented semantics: NOT idempotent — a retry must re-GET first
        client.post("/api/deductions/AABB11/applied", json={"applied_g": 10.0})
        resp = client.post("/api/deductions/AABB11/applied",
                           json={"applied_g": 10.0})
        self.assertEqual(resp.json()["cleared_g"], 10.0)
        self.assertEqual(resp.json()["remaining_pending_g"], 5.5)


class TestSaveConfigDockerRestart(unittest.TestCase):
    """In Docker (SPOOLSENSE_IN_DOCKER set), save-config self-terminates via
    SIGTERM so the container restart policy relaunches with the new config —
    systemctl doesn't exist there (#102)."""

    def _post_save(self):
        return client.post("/api/save-config", json={
            "moonraker_url": "http://moonraker:7125",
            "spoolman_url": "",
            "mqtt": {"broker": "192.168.1.167"},
        })

    def test_docker_env_schedules_self_sigterm_not_systemctl(self):
        import tempfile, yaml as yamlmod  # noqa: F401
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("moonraker_url: http://old:7125\n")
            tmp = f.name
        try:
            with patch("rest_api.CONFIG_PATH", tmp), \
                 patch.dict(os.environ, {"SPOOLSENSE_IN_DOCKER": "1"}), \
                 patch("rest_api.threading.Timer") as mock_timer, \
                 patch("rest_api.subprocess.Popen") as mock_popen:
                resp = self._post_save()
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["success"])
            mock_timer.assert_called_once()
            mock_timer.return_value.start.assert_called_once()
            mock_popen.assert_not_called()
        finally:
            os.unlink(tmp)

    def test_bare_install_uses_systemctl(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("moonraker_url: http://old:7125\n")
            tmp = f.name
        try:
            env = {k: v for k, v in os.environ.items() if k != "SPOOLSENSE_IN_DOCKER"}
            with patch("rest_api.CONFIG_PATH", tmp), \
                 patch.dict(os.environ, env, clear=True), \
                 patch("rest_api.threading.Timer") as mock_timer, \
                 patch("rest_api.subprocess.Popen") as mock_popen:
                resp = self._post_save()
            self.assertEqual(resp.status_code, 200)
            mock_popen.assert_called_once()
            mock_timer.assert_not_called()
        finally:
            os.unlink(tmp)


_STORED_MQTT = {
    "broker": "mqtt.example.local",
    "port": 1883,
    "username": "example_user",
    "password": "example_password",
}


class TestFullConfigRedaction(unittest.TestCase):
    """GET /api/full-config must never return the MQTT login (#135)."""

    def setUp(self) -> None:
        _reset_app_state()

    def _get(self):
        # The handler imports the service entry point for its version string;
        # a stub keeps this test independent of that module.
        stub = types.ModuleType("spoolsense")
        stub.__version__ = "0.0.0-test"
        with patch.dict(sys.modules, {"spoolsense": stub}):
            resp = client.get("/api/full-config")
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_login_left_out_and_has_password_true(self) -> None:
        app_state.cfg["mqtt"] = dict(_STORED_MQTT)
        resp = self._get()
        self.assertEqual(resp.json()["mqtt"], {
            "broker": "mqtt.example.local",
            "port": 1883,
            "has_password": True,
        })
        self.assertNotIn("example_user", resp.text)
        self.assertNotIn("example_password", resp.text)

    def test_has_password_false_without_a_password(self) -> None:
        for label, password in (("none", None), ("empty", "")):
            with self.subTest(password=label):
                app_state.cfg["mqtt"] = dict(_STORED_MQTT, password=password)
                self.assertEqual(self._get().json()["mqtt"], {
                    "broker": "mqtt.example.local",
                    "port": 1883,
                    "has_password": False,
                })

    def test_has_password_false_when_password_key_missing(self) -> None:
        mqtt = dict(_STORED_MQTT)
        del mqtt["password"]
        app_state.cfg["mqtt"] = mqtt
        self.assertEqual(self._get().json()["mqtt"], {
            "broker": "mqtt.example.local",
            "port": 1883,
            "has_password": False,
        })

    def test_missing_mqtt_section(self) -> None:
        self.assertNotIn("mqtt", app_state.cfg)
        self.assertEqual(self._get().json()["mqtt"], {"has_password": False})

    def test_other_fields_and_version_kept(self) -> None:
        app_state.cfg["mqtt"] = dict(_STORED_MQTT)
        body = self._get().json()
        self.assertEqual(body["moonraker_url"], "http://moonraker:7125")
        self.assertEqual(body["low_spool_threshold"], 100)
        self.assertEqual(body["scanners"],
                         {"ecb338": {"action": "afc_lane", "lane": "lane1"}})
        self.assertEqual(body["_version"], "0.0.0-test")

    def test_app_state_cfg_not_changed(self) -> None:
        app_state.cfg["mqtt"] = dict(_STORED_MQTT)
        before = copy.deepcopy(app_state.cfg)
        self._get()
        second = self._get()
        self.assertEqual(app_state.cfg, before)
        self.assertNotIn("_version", app_state.cfg)
        self.assertTrue(second.json()["mqtt"]["has_password"])

    def test_helper_returns_new_dicts(self) -> None:
        cfg = {"mqtt": dict(_STORED_MQTT), "low_spool_threshold": 100}
        out = _redacted_full_config(cfg)
        self.assertIsNot(out, cfg)
        self.assertIsNot(out["mqtt"], cfg["mqtt"])
        self.assertEqual(cfg["mqtt"], _STORED_MQTT)
        self.assertEqual(out["low_spool_threshold"], 100)

    def test_helper_shallow_copies_other_sections(self) -> None:
        # Spec: keys other than mqtt pass through as the same objects
        # (shallow copy), so a deep-copying helper must fail here.
        scanners = {"ecb338": {"action": "afc_lane", "lane": "lane1"}}
        cfg = {"mqtt": dict(_STORED_MQTT), "scanners": scanners}
        out = _redacted_full_config(cfg)
        self.assertIs(out["scanners"], scanners)

    def test_helper_tolerates_non_dict_mqtt(self) -> None:
        for value in (None, "broken"):
            with self.subTest(mqtt=value):
                self.assertEqual(_redacted_full_config({"mqtt": value})["mqtt"],
                                 {"has_password": False})

    def test_helper_recomputes_stored_has_password(self) -> None:
        cfg = {"mqtt": {"broker": "mqtt.example.local", "has_password": True}}
        self.assertEqual(_redacted_full_config(cfg)["mqtt"],
                         {"broker": "mqtt.example.local", "has_password": False})


class TestSaveConfigKeepsMqttLogin(unittest.TestCase):
    """The panel sends only broker and port; the stored MQTT login must
    survive the save (#135)."""

    def test_stored_username_and_password_survive_panel_save(self) -> None:
        import tempfile
        stored = {
            "moonraker_url": "http://old:7125",
            "mqtt": dict(_STORED_MQTT),
            "scanners": {"ecb338": {"action": "afc_lane", "lane": "lane1"}},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("moonraker_url: http://old:7125\n")
            tmp = f.name
        try:
            # yaml may be stubbed at import time in this module, so drive the
            # load/dump boundary directly instead of reading the file back.
            with patch("rest_api.CONFIG_PATH", tmp), \
                 patch("rest_api.yaml") as mock_yaml, \
                 patch("rest_api.threading.Timer"), \
                 patch("rest_api.subprocess.Popen"):
                mock_yaml.safe_load.return_value = stored
                resp = client.post("/api/save-config", json={
                    "moonraker_url": "http://moonraker:7125",
                    "spoolman_url": "",
                    "mqtt": {"broker": "mqtt2.example.local", "port": 1884},
                })
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["success"])
            mock_yaml.dump.assert_called_once()
            saved = mock_yaml.dump.call_args[0][0]
            self.assertEqual(saved["mqtt"], {
                "broker": "mqtt2.example.local",
                "port": 1884,
                "username": "example_user",
                "password": "example_password",
            })
            self.assertEqual(saved["scanners"],
                             {"ecb338": {"action": "afc_lane", "lane": "lane1"}})
        finally:
            os.unlink(tmp)


_SPOOLMAN_LOGIN = ("example_user", "example_password")
_SPOOLMAN_WITH_LOGIN = "https://example_user:example_password@spoolman.example"
_MOONRAKER_WITH_LOGIN = "http://example_user:example_password@moonraker.example:7125"


def _get_full_config():
    stub = types.ModuleType("spoolsense")
    stub.__version__ = "0.0.0-test"
    with patch.dict(sys.modules, {"spoolsense": stub}):
        return client.get("/api/full-config")


class TestUrlLoginsHidden(unittest.TestCase):
    """URL logins never leave through the REST API (#127)."""

    def setUp(self) -> None:
        _reset_app_state()

    def test_config_returns_the_clean_spoolman_url(self) -> None:
        app_state.cfg["spoolman_url"] = "https://spoolman.example"
        app_state.cfg["_spoolman_auth"] = _SPOOLMAN_LOGIN
        resp = client.get("/api/config")
        self.assertEqual(resp.json()["spoolman_url"], "https://spoolman.example")
        self.assertNotIn("example_password", resp.text)
        self.assertNotIn("_spoolman_auth", resp.text)

    def test_config_cleans_a_login_left_in_the_url(self) -> None:
        app_state.cfg["spoolman_url"] = _SPOOLMAN_WITH_LOGIN
        resp = client.get("/api/config")
        self.assertEqual(resp.json()["spoolman_url"], "https://spoolman.example")
        self.assertNotIn("example_password", resp.text)

    def test_config_tag_only_value_is_unchanged(self) -> None:
        app_state.cfg["spoolman_url"] = None
        self.assertIsNone(client.get("/api/config").json()["spoolman_url"])

    def test_full_config_hides_the_spoolman_login(self) -> None:
        app_state.cfg["spoolman_url"] = "https://spoolman.example"
        app_state.cfg["_spoolman_auth"] = _SPOOLMAN_LOGIN
        resp = _get_full_config()
        body = resp.json()
        self.assertEqual(body["spoolman_url"], "https://spoolman.example")
        self.assertIs(body["spoolman_has_auth"], True)
        self.assertNotIn("_spoolman_auth", body)
        self.assertNotIn("example_password", resp.text)
        self.assertNotIn("example_user", resp.text)
        self.assertEqual(app_state.cfg["_spoolman_auth"], _SPOOLMAN_LOGIN)

    def test_full_config_without_a_login(self) -> None:
        body = _get_full_config().json()
        self.assertEqual(body["spoolman_url"], "http://spoolman:7912")
        self.assertIs(body["spoolman_has_auth"], False)

    def test_full_config_hides_the_moonraker_login(self) -> None:
        app_state.cfg["moonraker_url"] = _MOONRAKER_WITH_LOGIN
        resp = _get_full_config()
        self.assertEqual(resp.json()["moonraker_url"], "http://moonraker.example:7125")
        self.assertNotIn("example_password", resp.text)
        self.assertEqual(app_state.cfg["moonraker_url"], _MOONRAKER_WITH_LOGIN)

    def test_helper_cleans_a_login_left_in_the_spoolman_url(self) -> None:
        out = _redacted_full_config({"spoolman_url": _SPOOLMAN_WITH_LOGIN})
        self.assertEqual(out["spoolman_url"], "https://spoolman.example")

    def test_helper_tag_only_and_stale_flag(self) -> None:
        out = _redacted_full_config({"spoolman_url": None, "spoolman_has_auth": True})
        self.assertIsNone(out["spoolman_url"])
        self.assertIs(out["spoolman_has_auth"], False)
        self.assertNotIn("moonraker_url", out)


class TestSaveConfigUrlLogins(unittest.TestCase):
    """Web panel save: store a new login, keep it for the same host, drop it
    for a new one (#127)."""

    def _save(self, stored: dict, **fields):
        """POST over a stored config. Returns (response, dict written or None, restarted)."""
        import tempfile
        payload = {
            "moonraker_url": "http://moonraker:7125",
            "spoolman_url": "",
            "mqtt": {"broker": "mqtt.example.local"},
        }
        payload.update(fields)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("moonraker_url: http://old:7125\n")
            tmp = f.name
        try:
            # yaml may be stubbed at import time in this module, so drive the
            # load/dump boundary directly instead of reading the file back.
            with patch("rest_api.CONFIG_PATH", tmp), \
                 patch("rest_api.yaml") as mock_yaml, \
                 patch("rest_api.threading.Timer") as mock_timer, \
                 patch("rest_api.subprocess.Popen") as mock_popen:
                mock_yaml.safe_load.return_value = stored
                resp = client.post("/api/save-config", json=payload)
            saved = mock_yaml.dump.call_args[0][0] if mock_yaml.dump.called else None
            return resp, saved, mock_timer.called or mock_popen.called
        finally:
            os.unlink(tmp)

    def _stored(self) -> dict:
        return {
            "moonraker_url": _MOONRAKER_WITH_LOGIN,
            "spoolman_url": _SPOOLMAN_WITH_LOGIN,
            "mqtt": dict(_STORED_MQTT),
        }

    def test_same_host_without_a_login_keeps_the_stored_one(self) -> None:
        resp, saved, restarted = self._save(
            self._stored(),
            spoolman_url="https://spoolman.example:443/",
            moonraker_url="http://moonraker.example:7125",
        )
        self.assertTrue(resp.json()["success"])
        self.assertTrue(restarted)
        self.assertEqual(saved["spoolman_url"],
                         "https://example_user:example_password@spoolman.example:443/")
        self.assertEqual(saved["moonraker_url"], _MOONRAKER_WITH_LOGIN)

    def test_stored_empty_password_keeps_the_colon(self) -> None:
        # user:@ must survive a login-free save on the same host: dropping
        # the colon turns it into user@ and silently disables Basic auth.
        resp, saved, _ = self._save(
            {"moonraker_url": "http://example_user:@moonraker.example:7125"},
            moonraker_url="http://moonraker.example:7125",
        )
        self.assertTrue(resp.json()["success"])
        assert saved is not None
        self.assertEqual(saved["moonraker_url"],
                         "http://example_user:@moonraker.example:7125")

    def test_stored_username_only_login_keeps_no_colon(self) -> None:
        # user@ stays without the colon on an ordinary panel save, so the
        # request behaviour of a username-only Moonraker URL is unchanged.
        resp, saved, _ = self._save(
            {"moonraker_url": "http://placeholder_user@moonraker.example:7125"},
            moonraker_url="http://moonraker.example:7125",
        )
        self.assertTrue(resp.json()["success"])
        assert saved is not None
        self.assertEqual(saved["moonraker_url"],
                         "http://placeholder_user@moonraker.example:7125")

    def test_new_host_without_a_login_drops_the_stored_one(self) -> None:
        for spoolman_url in ("https://other.example", "http://spoolman.example",
                             "https://spoolman.example:8443", ""):
            with self.subTest(spoolman_url=spoolman_url):
                resp, saved, _ = self._save(
                    self._stored(), spoolman_url=spoolman_url,
                    moonraker_url="http://other-printer.example:7125",
                )
                self.assertTrue(resp.json()["success"])
                self.assertEqual(saved["spoolman_url"], spoolman_url)
                self.assertEqual(saved["moonraker_url"], "http://other-printer.example:7125")

    def test_url_with_a_login_stores_it(self) -> None:
        resp, saved, _ = self._save(
            self._stored(), spoolman_url="https://new_user:p%40w%3Ap%25ss@spoolman.example")
        self.assertTrue(resp.json()["success"])
        self.assertEqual(saved["spoolman_url"],
                         "https://new_user:p%40w%3Ap%25ss@spoolman.example")

    def test_kept_login_is_percent_encoded_and_reads_back(self) -> None:
        from config import split_url_credentials
        stored = self._stored()
        stored["spoolman_url"] = "https://example_user:p%40ss%3Aw%25rd@spoolman.example"
        resp, saved, _ = self._save(stored, spoolman_url="https://spoolman.example/")
        self.assertTrue(resp.json()["success"])
        self.assertEqual(saved["spoolman_url"],
                         "https://example_user:p%40ss%3Aw%25rd@spoolman.example/")
        self.assertEqual(split_url_credentials(saved["spoolman_url"]),
                         ("https://spoolman.example/", ("example_user", "p@ss:w%rd")))

    def test_config_without_a_stored_login_saves_the_url_as_sent(self) -> None:
        resp, saved, _ = self._save(
            {"moonraker_url": "http://old:7125"}, spoolman_url="http://spoolman:7912")
        self.assertTrue(resp.json()["success"])
        self.assertEqual(saved["spoolman_url"], "http://spoolman:7912")
        self.assertEqual(saved["moonraker_url"], "http://moonraker:7125")

    def test_malformed_login_url_is_refused_and_nothing_is_written(self) -> None:
        cases = {
            "spoolman_url": "example_user:example_password@spoolman.example",
            "moonraker_url": "example_user:example_password@moonraker.example",
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                resp, saved, restarted = self._save(self._stored(), **{key: value})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {
                    "success": False,
                    "message": f"{key} has a login but does not start with http:// or https://",
                })
                self.assertIsNone(saved)
                self.assertFalse(restarted)


if __name__ == "__main__":
    unittest.main()
