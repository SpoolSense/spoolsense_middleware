"""Tests for inventory.py — the GET /api/printers contract: slot states,
staged-versus-loaded separation, freshness, slot order and identity."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

sys.modules.setdefault("paho", MagicMock())
sys.modules.setdefault("paho.mqtt", MagicMock())
sys.modules.setdefault("paho.mqtt.client", MagicMock())

import app_state  # noqa: E402
import afc_status  # noqa: E402
import happy_hare  # noqa: E402
from inventory import build_printers  # noqa: E402

FRESH = {"mqtt": "connected", "moonraker": "connected",
         "spoolman": "connected", "klipper": "ready"}


def _reset(**cfg) -> None:
    app_state.cfg = {
        "moonraker_url": "http://moonraker:7125",
        "scanners": {"ecb338": {"action": "afc_stage"}},
        "toolheads": [],
    }
    app_state.cfg.update(cfg)
    app_state.state_lock = threading.Lock()
    app_state.slot_updated_at = {}
    app_state.active_spools = app_state._StampedDict()
    app_state.lane_load_states = app_state._StampedDict()
    app_state.lane_statuses = {}
    app_state.active_spool_tracking = {}
    app_state.pending_spool_afc = None
    app_state.pending_spool_toolhead = None
    app_state.indx_active_tool = None
    app_state.toolhead_status_sync = None
    app_state.spoolman_client = None
    app_state.service_health = dict(FRESH)


def _printer() -> dict:
    return build_printers()["printers"][0]


def _slots() -> dict:
    return {slot["id"]: slot for slot in _printer()["slots"]}


class _Sync:
    """Stands in for ToolheadStatusSync: only the polled spool id matters."""

    def __init__(self, active_spool_id):
        self.active_spool_id = active_spool_id


class TestAfcLanes(unittest.TestCase):

    def setUp(self) -> None:
        _reset()

    def test_staged_spool_is_not_a_loaded_slot(self):
        app_state.lane_load_states["lane1"] = False
        app_state.pending_spool_afc = {"spoolman_id": 42, "uid": "AABBCCDD"}
        printer = _printer()
        self.assertEqual(
            printer["staged"],
            [{"kind": "afc_stage", "spoolman_id": 42, "tag_uid": "aabbccdd"}])
        slot = printer["slots"][0]
        self.assertEqual(
            (slot["id"], slot["state"], slot["spoolman_id"], slot["verified_by"]),
            ("lane1", "empty", None, None))

    def test_staged_then_lane_load_becomes_verified_loaded(self):
        # Driven through the real AFC websocket handler, not hand-set state
        app_state.lane_load_states["lane1"] = False
        app_state.pending_spool_afc = {"spoolman_id": 42, "uid": "aabbccdd"}
        with patch("afc_status._publish_lane_actions"):
            afc_status._sync_lane_state_single(
                "lane1", {"load": True, "spool_id": 42, "status": "Loaded"})
        printer = _printer()
        self.assertEqual(printer["staged"], [])
        slot = printer["slots"][0]
        self.assertEqual(
            (slot["state"], slot["spoolman_id"], slot["verified_by"]),
            ("loaded", 42, "afc_load_sensor"))
        self.assertIsNotNone(slot["updated_at"])

    def test_replacing_the_loaded_spool_changes_id_and_timestamp(self):
        with patch.object(app_state, "time") as clock:
            clock.time.return_value = 1000.0
            app_state.lane_load_states["lane1"] = True
            app_state.active_spools["lane1"] = 42
            first = _slots()["lane1"]
            clock.time.return_value = 2000.0
            app_state.active_spools["lane1"] = 43
            second = _slots()["lane1"]
            clock.time.return_value = 3000.0
            app_state.active_spools["lane1"] = 43
            third = _slots()["lane1"]
        self.assertEqual((first["spoolman_id"], first["updated_at"]), (42, 1000.0))
        self.assertEqual(
            (second["state"], second["spoolman_id"], second["updated_at"]),
            ("loaded", 43, 2000.0))
        self.assertEqual(third["updated_at"], 2000.0)

    def test_same_spool_removed_and_reloaded_gets_a_new_timestamp(self):
        with patch.object(app_state, "time") as clock:
            clock.time.return_value = 1000.0
            app_state.lane_load_states["lane1"] = True
            app_state.active_spools["lane1"] = 42
            clock.time.return_value = 2000.0
            app_state.active_spools.pop("lane1", None)
            app_state.lane_load_states["lane1"] = False
            self.assertEqual(_slots()["lane1"]["state"], "empty")
            clock.time.return_value = 3000.0
            app_state.lane_load_states["lane1"] = True
            app_state.active_spools["lane1"] = 42
        slot = _slots()["lane1"]
        self.assertEqual((slot["state"], slot["updated_at"]), ("loaded", 3000.0))

    def test_lane_states(self):
        app_state.lane_load_states["lane1"] = True        # filament, no identity
        app_state.lane_load_states["lane2"] = False
        app_state.active_spools["lane2"] = 7              # assigned, not loaded
        app_state.lane_load_states["lane3"] = False
        app_state.active_spools["lane3"] = None
        app_state.cfg["toolheads"] = ["lane4"]            # configured, never reported
        slots = _slots()
        self.assertEqual(
            {name: slot["state"] for name, slot in slots.items()},
            {"lane1": "unknown", "lane2": "assigned", "lane3": "empty", "lane4": "unknown"})
        self.assertEqual(slots["lane2"]["spoolman_id"], 7)
        self.assertIsNone(slots["lane4"]["updated_at"])
        self.assertTrue(all(slot["verified_by"] is None for slot in slots.values()))

    def test_slot_listed_in_two_sources_appears_once(self):
        app_state.lane_load_states["lane1"] = False
        app_state.lane_statuses["lane1"] = {"status": "Idle"}
        slots = _printer()["slots"]
        self.assertEqual([slot["id"] for slot in slots], ["lane1"])

    def test_staged_without_uid_has_null_tag_uid(self):
        app_state.pending_spool_afc = {"spoolman_id": 42}
        self.assertEqual(
            _printer()["staged"],
            [{"kind": "afc_stage", "spoolman_id": 42, "tag_uid": None}])

    def test_both_pending_slots_are_listed_afc_first(self):
        app_state.pending_spool_afc = {"spoolman_id": 42, "uid": "AABB"}
        app_state.pending_spool_toolhead = {"spoolman_id": 7, "uid": "04A1B2"}
        self.assertEqual(
            _printer()["staged"],
            [{"kind": "afc_stage", "spoolman_id": 42, "tag_uid": "aabb"},
             {"kind": "toolhead_stage", "spoolman_id": 7, "tag_uid": "04a1b2"}])

    def test_staged_spools_never_change_a_slot(self):
        # Spec: a staged spool never changes any slot's spoolman_id or state
        app_state.lane_load_states["lane1"] = True
        app_state.active_spools["lane1"] = 42
        app_state.pending_spool_afc = {"spoolman_id": 44, "uid": "FF"}
        printer = _printer()
        slot = printer["slots"][0]
        self.assertEqual((slot["state"], slot["spoolman_id"]), ("loaded", 42))
        self.assertEqual(len(printer["staged"]), 1)


class TestStale(unittest.TestCase):

    def setUp(self) -> None:
        _reset()
        app_state.lane_load_states["lane1"] = True
        app_state.active_spools["lane1"] = 42

    def test_fresh_sources_report_loaded(self):
        printer = _printer()
        self.assertFalse(printer["stale"])
        self.assertEqual(printer["slots"][0]["state"], "loaded")
        self.assertEqual(printer["sources"], FRESH)

    def test_stale_sources_never_report_loaded(self):
        for health in ({"moonraker": "unreachable"}, {"moonraker": "unknown"},
                       {"klipper": "disconnected"}, {"klipper": "unknown"}):
            app_state.service_health = dict(FRESH, **health)
            printer = _printer()
            slot = printer["slots"][0]
            self.assertTrue(printer["stale"], health)
            self.assertEqual(
                (slot["state"], slot["spoolman_id"], slot["verified_by"]),
                ("assigned", 42, None), health)
            self.assertEqual(printer["sources"], app_state.service_health)

    def test_spoolman_outage_does_not_affect_the_read(self):
        app_state.service_health = dict(FRESH, spoolman="unreachable")
        app_state.spoolman_client = MagicMock()
        printer = _printer()
        self.assertFalse(printer["stale"])
        self.assertEqual(printer["slots"][0]["state"], "loaded")
        self.assertEqual(printer["sources"]["spoolman"], "unreachable")
        self.assertEqual(app_state.spoolman_client.mock_calls, [])

    def test_sources_missing_keys_report_unknown(self):
        app_state.service_health = {"moonraker": "connected", "klipper": "ready"}
        printer = _printer()
        self.assertEqual(printer["sources"],
                         {"moonraker": "connected", "klipper": "ready",
                          "spoolman": "unknown", "mqtt": "unknown"})
        self.assertFalse(printer["stale"])


class TestTools(unittest.TestCase):

    def setUp(self) -> None:
        _reset(scanners={"ecb338": {"action": "toolhead", "toolhead": "T0"}},
               toolheads=["T0"])

    def test_single_toolhead_loaded_when_moonraker_agrees(self):
        app_state.active_spools["T0"] = 5
        app_state.toolhead_status_sync = _Sync(5)
        slot = _slots()["T0"]
        self.assertEqual(
            (slot["kind"], slot["index"], slot["state"], slot["verified_by"]),
            ("tool", 0, "loaded", "moonraker_active_spool"))

    def test_assigned_when_moonraker_does_not_agree(self):
        app_state.active_spools["T0"] = 5
        for active in (6, None):
            app_state.toolhead_status_sync = _Sync(active)
            self.assertEqual(_slots()["T0"]["state"], "assigned", active)
        app_state.toolhead_status_sync = None
        self.assertEqual(_slots()["T0"]["state"], "assigned")

    def test_shared_spool_id_is_not_verified(self):
        app_state.cfg["toolheads"] = ["T0", "T1"]
        app_state.active_spools["T0"] = 5
        app_state.active_spools["T1"] = 5
        app_state.toolhead_status_sync = _Sync(5)
        self.assertEqual(
            [slot["state"] for slot in _printer()["slots"]], ["assigned", "assigned"])

    def test_empty_versus_unknown(self):
        app_state.cfg["toolheads"] = ["T0", "T1", "T2"]
        app_state.active_spools["T0"] = None              # ejected
        app_state.slot_updated_at["T1"] = 500.0           # binding read, nothing bound
        slots = _slots()
        self.assertEqual(
            [slots[name]["state"] for name in ("T0", "T1", "T2")],
            ["empty", "empty", "unknown"])
        self.assertEqual(slots["T1"]["updated_at"], 500.0)
        self.assertIsNone(slots["T2"]["updated_at"])

    def test_indx_mounted_tool_is_loaded(self):
        app_state.cfg["toolheads"] = ["T0", "T1", "T2", "T3"]
        app_state.active_spools["T1"] = 11
        app_state.active_spools["T2"] = 12
        app_state.indx_active_tool = 2
        slots = _slots()
        self.assertEqual(
            (slots["T2"]["state"], slots["T2"]["verified_by"]), ("loaded", "active_tool"))
        self.assertEqual(slots["T1"]["state"], "assigned")
        app_state.indx_active_tool = None                 # parked
        self.assertEqual(_slots()["T2"]["state"], "assigned")

    def test_toolhead_stage_candidate_is_not_assigned_to_a_tool(self):
        app_state.cfg["toolheads"] = ["T0", "T1"]
        app_state.pending_spool_toolhead = {"spoolman_id": 7, "uid": "04A1B2"}
        printer = _printer()
        self.assertEqual(
            printer["staged"],
            [{"kind": "toolhead_stage", "spoolman_id": 7, "tag_uid": "04a1b2"}])
        self.assertEqual(
            [(slot["state"], slot["spoolman_id"]) for slot in printer["slots"]],
            [("unknown", None), ("unknown", None)])

    def test_tag_uid_comes_from_tracking(self):
        app_state.active_spools["T0"] = 5
        app_state.active_spool_tracking = {"T0": app_state.ActiveSpool(uid="04a1b2")}
        self.assertEqual(_slots()["T0"]["tag_uid"], "04a1b2")

    def test_zero_and_negative_spool_ids_report_null(self):
        # spoolman_id is a positive int or null; 0 and -3 are not positive
        app_state.cfg["toolheads"] = ["T0", "T1"]
        app_state.active_spools["T0"] = 0
        app_state.active_spools["T1"] = -3
        slots = _slots()
        self.assertEqual(
            [(slots[n]["spoolman_id"], slots[n]["state"]) for n in ("T0", "T1")],
            [(None, "empty"), (None, "empty")])

    def test_updated_at_is_rounded_to_three_decimals(self):
        app_state.cfg["toolheads"] = ["T0"]
        app_state.slot_updated_at["T0"] = 1000.12345
        self.assertEqual(_slots()["T0"]["updated_at"], 1000.123)

    def test_lowercase_tool_name_is_a_tool_lowercase_gate_is_a_lane(self):
        # tool matches [Tt]<n>, gate only uppercase G<n>
        app_state.cfg["toolheads"] = ["t0", "g0"]
        slots = _slots()
        self.assertEqual((slots["t0"]["kind"], slots["t0"]["index"]), ("tool", 0))
        self.assertEqual((slots["g0"]["kind"], slots["g0"]["index"]), ("lane", None))


class TestGates(unittest.TestCase):

    def setUp(self) -> None:
        _reset(scanners={"ecb338": {"action": "happy_hare_stage"}},
               happy_hare={"enabled": True, "num_gates": 4},
               mobile={"enabled": False, "action": "happy_hare_stage"})

    def test_selected_gate_is_loaded_others_assigned_or_empty(self):
        # Driven through the real printer.mmu websocket handler
        happy_hare.on_ws_mmu({"gate": 2, "gate_spool_id": [3, -1, 9, -1]})
        self.assertEqual(
            [(slot["id"], slot["kind"], slot["index"], slot["state"],
              slot["spoolman_id"], slot["verified_by"]) for slot in _printer()["slots"]],
            [("G0", "gate", 0, "assigned", 3, None),
             ("G1", "gate", 1, "empty", None, None),
             ("G2", "gate", 2, "loaded", 9, "selected_gate"),
             ("G3", "gate", 3, "empty", None, None)])

    def test_gates_listed_before_any_printer_data(self):
        self.assertEqual(
            [(slot["id"], slot["state"]) for slot in _printer()["slots"]],
            [("G0", "unknown"), ("G1", "unknown"), ("G2", "unknown"), ("G3", "unknown")])

    def test_phone_staged_spool_is_a_happy_hare_candidate(self):
        app_state.pending_spool_toolhead = {"spoolman_id": 7, "uid": "04A1B2"}
        self.assertEqual(
            _printer()["staged"],
            [{"kind": "happy_hare_stage", "spoolman_id": 7, "tag_uid": "04a1b2"}])

    def test_gates_only_when_num_gates_is_an_int(self):
        # G0..G{n-1} requires an int num_gates; missing or a string lists no gates
        for hh in ({"enabled": True}, {"enabled": True, "num_gates": "4"},
                   {"enabled": True, "num_gates": 0}):
            _reset(scanners={"ecb338": {"action": "happy_hare_stage"}}, happy_hare=hh)
            self.assertEqual(_printer()["slots"], [], hh)


class TestOrderAndIdentity(unittest.TestCase):

    def setUp(self) -> None:
        _reset()

    def test_tools_and_gates_sort_by_number_lanes_keep_reported_order(self):
        app_state.cfg["toolheads"] = ["T10", "T2", "T0", "spare"]
        for lane in ("lane2", "lane10", "lane1"):
            app_state.lane_load_states[lane] = False
        app_state.active_spools["G1"] = None
        app_state.active_spools["G0"] = None
        self.assertEqual(
            [slot["id"] for slot in _printer()["slots"]],
            ["T0", "T2", "T10", "lane2", "lane10", "lane1", "spare", "G0", "G1"])

    def test_default_identity_derives_from_config(self):
        expected = hashlib.sha256(b"http://moonraker:7125\necb338").hexdigest()[:12]
        printer = _printer()
        self.assertEqual(printer["id"], expected)
        self.assertEqual(printer["name"], "moonraker")
        self.assertEqual(printer["type"], "klipper")
        self.assertEqual(_printer()["id"], expected)

    def test_default_id_differs_between_installs_on_localhost(self):
        _reset(moonraker_url="http://localhost:7125",
               scanners={"aaa111": {"action": "afc_stage"}})
        first = _printer()["id"]
        _reset(moonraker_url="http://localhost:7125",
               scanners={"bbb222": {"action": "afc_stage"}})
        self.assertNotEqual(first, _printer()["id"])

    def test_scanner_order_does_not_change_the_id(self):
        _reset(scanners={"b": {"action": "afc_stage"}, "a": {"action": "afc_stage"}})
        first = _printer()["id"]
        _reset(scanners={"a": {"action": "afc_stage"}, "b": {"action": "afc_stage"}})
        self.assertEqual(first, _printer()["id"])

    def test_configured_identity_wins(self):
        app_state.cfg["rest_api"] = {"enabled": True, "port": 5001,
                                     "printer_id": "voron-24", "printer_name": "Voron 2.4"}
        printer = _printer()
        self.assertEqual((printer["id"], printer["name"]), ("voron-24", "Voron 2.4"))

    def test_printer_id_without_name_falls_back_to_host(self):
        app_state.cfg["rest_api"] = {"printer_id": "voron-24"}
        printer = _printer()
        self.assertEqual((printer["id"], printer["name"]), ("voron-24", "moonraker"))

    def test_printer_name_without_id_keeps_derived_id(self):
        expected = hashlib.sha256(b"http://moonraker:7125\necb338").hexdigest()[:12]
        app_state.cfg["rest_api"] = {"printer_name": "Voron 2.4"}
        printer = _printer()
        self.assertEqual((printer["id"], printer["name"]), (expected, "Voron 2.4"))

    def test_build_reads_without_changing_state_or_calling_out(self):
        app_state.lane_load_states["lane1"] = True
        app_state.active_spools["lane1"] = 42
        app_state.pending_spool_afc = {"spoolman_id": 9, "uid": "aa"}

        def snapshot():
            return (dict(app_state.active_spools), dict(app_state.lane_load_states),
                    dict(app_state.slot_updated_at), dict(app_state.pending_spool_afc))

        before = snapshot()
        with patch("requests.get") as http_get, patch("requests.post") as http_post:
            build_printers()
            build_printers()
        http_get.assert_not_called()
        http_post.assert_not_called()
        self.assertEqual(before, snapshot())


class TestStampedDict(unittest.TestCase):

    def setUp(self) -> None:
        _reset()

    def test_only_value_changes_are_stamped(self):
        stamped = app_state._StampedDict()
        with patch.object(app_state, "time") as clock:
            clock.time.return_value = 1.0
            stamped["a"] = None                 # first sighting counts
            clock.time.return_value = 2.0
            stamped["a"] = None                 # unchanged
            self.assertEqual(app_state.slot_updated_at["a"], 1.0)
            clock.time.return_value = 3.0
            stamped["a"] = 5
            self.assertEqual(app_state.slot_updated_at["a"], 3.0)
            clock.time.return_value = 4.0
            stamped.pop("missing", None)
            self.assertNotIn("missing", app_state.slot_updated_at)
            stamped.pop("a")
            self.assertEqual(app_state.slot_updated_at["a"], 4.0)
            clock.time.return_value = 5.0
            stamped.update({"b": 1})
            stamped.setdefault("c", 2)
            clock.time.return_value = 6.0
            del stamped["b"]
        self.assertEqual(app_state.slot_updated_at["b"], 6.0)
        self.assertEqual(app_state.slot_updated_at["c"], 5.0)
        self.assertEqual(dict(stamped), {"c": 2})

    def test_fresh_process_wires_stamped_dicts(self):
        # Other tests replace these module attributes, so check a clean import
        code = ("import app_state as a; "
                "assert isinstance(a.active_spools, a._StampedDict); "
                "assert isinstance(a.lane_load_states, a._StampedDict); "
                "a.active_spools['T0'] = 1; assert 'T0' in a.slot_updated_at")
        middleware_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run([sys.executable, "-c", code], cwd=middleware_dir,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
