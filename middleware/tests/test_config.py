"""Tests for config.py — scanner validation, legacy migration, toolhead derivation."""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# Mock paho.mqtt and watchdog before importing anything from middleware
sys.modules.setdefault("paho", MagicMock())
sys.modules.setdefault("paho.mqtt", MagicMock())
sys.modules.setdefault("paho.mqtt.client", MagicMock())
sys.modules.setdefault("watchdog", MagicMock())
sys.modules.setdefault("watchdog.observers", MagicMock())
sys.modules.setdefault("watchdog.events", MagicMock())

from unittest.mock import patch  # noqa: E402

import app_state  # noqa: E402

from config import (  # noqa: E402
    _apply_scanner_defaults,
    _validate_scanners,
    _validate_happy_hare,
    _validate_mobile,
    _derive_toolheads,
    _migrate_legacy_config,
    has_afc_scanners,
    has_happy_hare_scanners,
    has_toolhead_scanners,
    has_toolhead_stage_scanners,
    merge_url_login,
    split_url_credentials,
    url_without_login,
)


class TestValidateScanners(unittest.TestCase):

    def _call(self, config):
        with self.assertRaises(SystemExit):
            _validate_scanners(config)

    def _ok(self, config):
        _validate_scanners(config)  # should not raise

    def test_valid_afc_stage(self):
        self._ok({"scanners": {"abc123": {"action": "afc_stage"}}})

    def test_valid_afc_lane(self):
        self._ok({"scanners": {"abc123": {"action": "afc_lane", "lane": "lane1"}}})

    def test_valid_toolhead(self):
        self._ok({"scanners": {"abc123": {"action": "toolhead", "toolhead": "T0"}}})

    def test_toolhead_defaults_to_t0(self):
        # Single-toolhead users shouldn't need to specify toolhead: "T0" (#44).
        # Defaulting runs in load_config() via _apply_scanner_defaults() before
        # validation — mirror that order here.
        config = {"scanners": {"abc123": {"action": "toolhead"}}}
        _apply_scanner_defaults(config)
        self._ok(config)
        self.assertEqual(config["scanners"]["abc123"]["toolhead"], "T0")

    def test_explicit_toolhead_not_overwritten_by_default(self):
        config = {"scanners": {"abc123": {"action": "toolhead", "toolhead": "T3"}}}
        _apply_scanner_defaults(config)
        self.assertEqual(config["scanners"]["abc123"]["toolhead"], "T3")

    def test_defaults_do_not_touch_other_actions(self):
        config = {"scanners": {"abc123": {"action": "afc_stage"}}}
        _apply_scanner_defaults(config)
        self.assertNotIn("toolhead", config["scanners"]["abc123"])

    def test_valid_toolhead_stage(self):
        self._ok({"scanners": {"abc123": {"action": "toolhead_stage"}}})

    def test_multiple_valid_scanners(self):
        config = {
            "scanners": {
                "aaa": {"action": "afc_lane", "lane": "lane1"},
                "bbb": {"action": "afc_lane", "lane": "lane2"},
                "ccc": {"action": "afc_stage"},
            }
        }
        self._ok(config)

    def test_invalid_action_rejected(self):
        self._call({"scanners": {"abc123": {"action": "badaction"}}})

    def test_none_action_rejected(self):
        self._call({"scanners": {"abc123": {"action": None}}})

    def test_missing_action_rejected(self):
        self._call({"scanners": {"abc123": {}}})

    def test_afc_lane_missing_lane(self):
        self._call({"scanners": {"abc123": {"action": "afc_lane"}}})

    def test_afc_lane_empty_lane(self):
        self._call({"scanners": {"abc123": {"action": "afc_lane", "lane": ""}}})

    def test_toolhead_missing_toolhead(self):
        self._call({"scanners": {"abc123": {"action": "toolhead"}}})

    def test_toolhead_empty_toolhead(self):
        self._call({"scanners": {"abc123": {"action": "toolhead", "toolhead": ""}}})

    def test_afc_lane_with_toolhead_field_rejected(self):
        self._call({"scanners": {"abc123": {"action": "afc_lane", "lane": "lane1", "toolhead": "T0"}}})

    def test_toolhead_with_lane_field_rejected(self):
        self._call({"scanners": {"abc123": {"action": "toolhead", "toolhead": "T0", "lane": "lane1"}}})

    def test_afc_stage_with_lane_rejected(self):
        self._call({"scanners": {"abc123": {"action": "afc_stage", "lane": "lane1"}}})

    def test_afc_stage_with_toolhead_rejected(self):
        self._call({"scanners": {"abc123": {"action": "afc_stage", "toolhead": "T0"}}})

    def test_toolhead_stage_with_lane_rejected(self):
        self._call({"scanners": {"abc123": {"action": "toolhead_stage", "lane": "lane1"}}})

    def test_happy_hare_stage_no_target_accepted(self):
        self._ok({"scanners": {"abc123": {"action": "happy_hare_stage"}}})

    def test_happy_hare_stage_with_lane_rejected(self):
        self._call({"scanners": {"abc123": {"action": "happy_hare_stage", "lane": "lane1"}}})

    def test_happy_hare_stage_with_toolhead_rejected(self):
        self._call({"scanners": {"abc123": {"action": "happy_hare_stage", "toolhead": "T0"}}})

    def test_empty_scanners_dict_rejected(self):
        self._call({"scanners": {}})

    def test_missing_scanners_key_rejected(self):
        self._call({})


class TestDeriveToolheads(unittest.TestCase):

    def test_derives_lanes_from_afc_lane_scanners(self):
        config = {
            "scanners": {
                "aaa": {"action": "afc_lane", "lane": "lane1"},
                "bbb": {"action": "afc_lane", "lane": "lane2"},
            }
        }
        result = _derive_toolheads(config)
        assert result == ["lane1", "lane2"]

    def test_derives_toolheads_from_toolhead_scanners(self):
        config = {
            "scanners": {
                "aaa": {"action": "toolhead", "toolhead": "T0"},
                "bbb": {"action": "toolhead", "toolhead": "T1"},
            }
        }
        result = _derive_toolheads(config)
        assert result == ["T0", "T1"]

    def test_afc_stage_does_not_contribute(self):
        config = {
            "scanners": {
                "stage": {"action": "afc_stage"},
                "lane": {"action": "afc_lane", "lane": "lane1"},
            }
        }
        result = _derive_toolheads(config)
        assert result == ["lane1"]

    def test_toolhead_stage_does_not_contribute(self):
        config = {
            "scanners": {
                "stage": {"action": "toolhead_stage"},
                "th": {"action": "toolhead", "toolhead": "T0"},
            }
        }
        result = _derive_toolheads(config)
        assert result == ["T0"]

    def test_deduplicates_targets(self):
        config = {
            "scanners": {
                "aaa": {"action": "afc_lane", "lane": "lane1"},
                "bbb": {"action": "afc_lane", "lane": "lane1"},
            }
        }
        result = _derive_toolheads(config)
        assert result == ["lane1"]

    def test_empty_scanners_returns_empty(self):
        assert _derive_toolheads({"scanners": {}}) == []

    def test_no_scanners_key_returns_empty(self):
        assert _derive_toolheads({}) == []


class TestMigrateLegacyConfig(unittest.TestCase):

    def test_afc_mode_converts_to_afc_lane(self):
        config = {
            "toolhead_mode": "afc",
            "scanner_lane_map": {"ecb338": "lane1", "abcd12": "lane2"},
        }
        result = _migrate_legacy_config(config)
        assert result["scanners"] == {
            "ecb338": {"action": "afc_lane", "lane": "lane1"},
            "abcd12": {"action": "afc_lane", "lane": "lane2"},
        }

    def test_toolchanger_mode_converts_to_toolhead(self):
        config = {
            "toolhead_mode": "toolchanger",
            "scanner_lane_map": {"ecb338": "T0"},
        }
        result = _migrate_legacy_config(config)
        assert result["scanners"] == {
            "ecb338": {"action": "toolhead", "toolhead": "T0"},
        }

    def test_single_mode_converts_to_toolhead(self):
        config = {
            "toolhead_mode": "single",
            "scanner_lane_map": {"aaa": "T0"},
        }
        result = _migrate_legacy_config(config)
        assert result["scanners"] == {
            "aaa": {"action": "toolhead", "toolhead": "T0"},
        }

    def test_legacy_and_scanners_present_scanners_wins(self):
        existing_scanners = {"xyz": {"action": "afc_lane", "lane": "lane3"}}
        config = {
            "scanners": existing_scanners,
            "toolhead_mode": "afc",
            "scanner_lane_map": {"ecb338": "lane1"},
        }
        result = _migrate_legacy_config(config)
        assert result["scanners"] is existing_scanners

    def test_no_legacy_keys_returns_unchanged(self):
        config = {"scanners": {"abc": {"action": "afc_stage"}}}
        result = _migrate_legacy_config(config)
        assert result is config

    def test_legacy_key_with_empty_map_returns_unchanged(self):
        config = {"toolhead_mode": "afc", "scanner_lane_map": {}}
        result = _migrate_legacy_config(config)
        assert "scanners" not in result

    def test_afc_var_path_key_triggers_migration(self):
        config = {
            "afc_var_path": "/some/path",
            "scanner_lane_map": {"aaa": "lane1"},
        }
        result = _migrate_legacy_config(config)
        # default mode is "afc" when toolhead_mode absent
        assert result["scanners"]["aaa"]["action"] == "afc_lane"


class TestHasScannerFunctions(unittest.TestCase):

    def test_has_afc_scanners_true_for_afc_stage(self):
        config = {"scanners": {"a": {"action": "afc_stage"}}}
        assert has_afc_scanners(config) is True

    def test_has_afc_scanners_true_for_afc_lane(self):
        config = {"scanners": {"a": {"action": "afc_lane", "lane": "lane1"}}}
        assert has_afc_scanners(config) is True

    def test_has_afc_scanners_false_for_toolhead(self):
        config = {"scanners": {"a": {"action": "toolhead", "toolhead": "T0"}}}
        assert has_afc_scanners(config) is False

    def test_has_afc_scanners_empty_config(self):
        assert has_afc_scanners({}) is False

    def test_has_toolhead_scanners_true(self):
        config = {"scanners": {"a": {"action": "toolhead", "toolhead": "T0"}}}
        assert has_toolhead_scanners(config) is True

    def test_has_toolhead_scanners_false_for_afc(self):
        config = {"scanners": {"a": {"action": "afc_lane", "lane": "lane1"}}}
        assert has_toolhead_scanners(config) is False

    def test_has_toolhead_scanners_false_for_toolhead_stage(self):
        config = {"scanners": {"a": {"action": "toolhead_stage"}}}
        assert has_toolhead_scanners(config) is False

    def test_has_toolhead_stage_scanners_true(self):
        config = {"scanners": {"a": {"action": "toolhead_stage"}}}
        assert has_toolhead_stage_scanners(config) is True

    def test_has_toolhead_stage_scanners_false_for_toolhead(self):
        config = {"scanners": {"a": {"action": "toolhead", "toolhead": "T0"}}}
        assert has_toolhead_stage_scanners(config) is False

    def test_has_toolhead_stage_scanners_empty(self):
        assert has_toolhead_stage_scanners({}) is False

    def test_mixed_scanners_all_functions(self):
        config = {
            "scanners": {
                "a": {"action": "afc_lane", "lane": "lane1"},
                "b": {"action": "toolhead", "toolhead": "T0"},
                "c": {"action": "toolhead_stage"},
            }
        }
        assert has_afc_scanners(config) is True
        assert has_toolhead_scanners(config) is True
        assert has_toolhead_stage_scanners(config) is True


class TestValidateHappyHare(unittest.TestCase):
    """The optional `happy_hare:` section + cross-check against scanner actions."""

    def _call(self, config):
        with self.assertRaises(SystemExit):
            _validate_happy_hare(config)

    def _ok(self, config):
        _validate_happy_hare(config)

    def test_section_absent_is_ok(self):
        # No happy_hare section, no happy_hare_stage scanners → defaults applied, no error
        cfg = {"scanners": {"abc123": {"action": "afc_stage"}}}
        self._ok(cfg)
        assert cfg["happy_hare"]["enabled"] is False

    def test_disabled_with_no_hh_scanner_is_ok(self):
        self._ok({
            "scanners": {"abc123": {"action": "afc_stage"}},
            "happy_hare": {"enabled": False},
        })

    def test_enabled_without_printer_name_rejected(self):
        self._call({
            "scanners": {"abc123": {"action": "happy_hare_stage"}},
            "happy_hare": {"enabled": True},
        })

    def test_hh_scanner_without_enabled_rejected(self):
        # Cross-check: scanner action present but integration disabled → fail loud
        self._call({
            "scanners": {"abc123": {"action": "happy_hare_stage"}},
            "happy_hare": {"enabled": False},
        })

    def test_hh_scanner_without_spoolman_url_rejected(self):
        # HH bind writes to Spoolman — tag-only mode isn't supported
        self._call({
            "scanners": {"abc123": {"action": "happy_hare_stage"}},
            "happy_hare": {"enabled": True, "printer_name": "muffin"},
        })

    def test_hh_scanner_with_spoolman_url_accepted(self):
        self._ok({
            "scanners": {"abc123": {"action": "happy_hare_stage"}},
            "happy_hare": {"enabled": True, "printer_name": "muffin"},
            "spoolman_url": "http://spoolman:7912",
        })

    def test_null_happy_hare_section_rejected(self):
        # `happy_hare: null` in YAML would crash setdefault otherwise
        self._call({
            "scanners": {"abc123": {"action": "afc_stage"}},
            "happy_hare": None,
        })

    def test_string_happy_hare_section_rejected(self):
        # `happy_hare: "yes"` in YAML would crash setdefault otherwise
        self._call({
            "scanners": {"abc123": {"action": "afc_stage"}},
            "happy_hare": "yes",
        })


class TestHasHappyHareScanners(unittest.TestCase):
    def test_returns_true_when_present(self):
        assert has_happy_hare_scanners(
            {"scanners": {"a": {"action": "happy_hare_stage"}}}
        ) is True

    def test_returns_false_when_only_other_actions(self):
        assert has_happy_hare_scanners(
            {"scanners": {"a": {"action": "afc_stage"}, "b": {"action": "toolhead"}}}
        ) is False

    def test_returns_false_when_no_scanners(self):
        assert has_happy_hare_scanners({}) is False



class TestHappyHareNumGates(unittest.TestCase):
    """num_gates drives the mobile gate picker; strict validation."""

    def _hh(self, **kw):
        base = {"enabled": True, "printer_name": "muffin"}
        base.update(kw)
        return {"scanners": {}, "spoolman_url": "http://s:7912", "happy_hare": base}

    def test_valid_num_gates_ok(self):
        _validate_happy_hare(self._hh(num_gates=8))

    def test_absent_num_gates_ok(self):
        _validate_happy_hare(self._hh())

    def test_invalid_num_gates_rejected(self):
        for bad in (0, 33, -1, "four", True, 2.5):
            with self.assertRaises(SystemExit, msg=f"accepted {bad!r}"):
                _validate_happy_hare(self._hh(num_gates=bad))


class TestMobileHappyHareAction(unittest.TestCase):
    """mobile.action happy_hare_stage gating."""

    def _cfg(self, scanners=None, hh_enabled=True, spoolman="http://s:7912",
             num_gates=4, toolheads=None):
        cfg = {
            "scanners": scanners or {},
            "spoolman_url": spoolman,
            "happy_hare": {"enabled": hh_enabled, "printer_name": "muffin",
                           "num_gates": num_gates},
            "mobile": {"enabled": True, "action": "happy_hare_stage"},
        }
        if toolheads:
            cfg["toolheads"] = toolheads
        return cfg

    def test_allowed_when_hh_enabled(self):
        _validate_mobile(self._cfg())

    def test_rejected_without_hh_enabled(self):
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(hh_enabled=False))

    def test_rejected_with_toolhead_stage_scanners(self):
        # Both flows stage into the same pending slot — the ASSIGN_SPOOL
        # watcher would steal the HH-staged spool
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(
                scanners={"abc": {"action": "toolhead_stage"}}))

    def test_rejected_with_toolhead_scanners(self):
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(
                scanners={"abc": {"action": "toolhead", "toolhead": "T0"}}))

    def test_rejected_with_afc_scanners(self):
        # AFC + publish_lane_data starts the ASSIGN_SPOOL consumer that
        # would steal the HH-staged spool; lanes also suppress gate targets
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(
                scanners={"abc": {"action": "afc_lane", "lane": "lane1"}}))

    def test_allowed_with_hh_scanners(self):
        _validate_mobile(self._cfg(
            scanners={"abc": {"action": "happy_hare_stage"}}))

    def test_rejected_without_spoolman_url(self):
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(spoolman=""))

    def test_rejected_without_num_gates(self):
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(num_gates=None))

    def test_rejected_with_explicit_toolheads(self):
        with self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(toolheads=["T0", "T1"]))


class TestMobileToolheadAction(unittest.TestCase):
    """mobile.action toolhead needs a tool name the inventory can parse."""

    def _cfg(self, **mobile):
        return {"scanners": {}, "mobile": {"enabled": True, "action": "toolhead", **mobile}}

    def test_tool_names_accepted(self):
        for name in ("T0", "t3", "T1234"):
            cfg = self._cfg(toolhead=name)
            _validate_mobile(cfg)
            self.assertEqual(cfg["mobile"]["toolhead"], name)

    def test_missing_or_empty_rejected(self):
        for cfg in (self._cfg(), self._cfg(toolhead=None), self._cfg(toolhead="")):
            with self.assertLogs("config", level="ERROR") as logs, self.assertRaises(SystemExit):
                _validate_mobile(cfg)
            self.assertIn("requires a 'toolhead' field", logs.output[0])

    def test_non_string_or_unparseable_rejected(self):
        for bad in (0, 1, [0], True, "0", "T", "T12345", "T0 ", "lane1"):
            with self.assertRaises(SystemExit, msg=f"accepted {bad!r}"):
                _validate_mobile(self._cfg(toolhead=bad))

    def test_zero_reports_the_type_problem(self):
        with self.assertLogs("config", level="ERROR") as logs, self.assertRaises(SystemExit):
            _validate_mobile(self._cfg(toolhead=0))
        self.assertIn("mobile.toolhead must be a tool name", logs.output[0])

    def test_staging_action_needs_no_toolhead(self):
        _validate_mobile({"scanners": {}, "mobile": {"enabled": True, "action": "toolhead_stage"}})

    def test_disabled_mobile_still_validates_the_toolhead(self):
        # The tool name is checked even when mobile.enabled is false.
        with self.assertRaises(SystemExit):
            _validate_mobile({"scanners": {}, "mobile": {"enabled": False, "action": "toolhead", "toolhead": 0}})
        cfg = {"scanners": {}, "mobile": {"enabled": False, "action": "toolhead", "toolhead": "T0"}}
        _validate_mobile(cfg)
        self.assertEqual(cfg["mobile"]["toolhead"], "T0")


class TestGateDerivationEndToEnd(unittest.TestCase):
    """load_config derives G0..G{n-1} for HH-mobile configs — the linchpin
    of the phone gate picker, tested through the real loader."""

    def _load(self, yaml_text):
        import tempfile, config as config_mod
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(yaml_text)
            path = f.name
        old = config_mod.CONFIG_PATH
        config_mod.CONFIG_PATH = path
        try:
            return config_mod.load_config()
        finally:
            config_mod.CONFIG_PATH = old
            os.unlink(path)

    def test_hh_mobile_config_derives_gate_targets(self):
        cfg = self._load(
            "mqtt: {broker: b, port: 1883, username: '', password: ''}\n"
            "spoolman_url: http://s:7912\n"
            "moonraker_url: http://m:7125\n"
            "scanners: {vethh: {action: happy_hare_stage}}\n"
            "happy_hare: {enabled: true, num_gates: 3}\n"
            "mobile: {enabled: true, action: happy_hare_stage}\n"
        )
        self.assertEqual(cfg["toolheads"], ["G0", "G1", "G2"])


def _load_yaml(yaml_text):
    import tempfile, config as config_mod
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        f.write(yaml_text)
        path = f.name
    old = config_mod.CONFIG_PATH
    config_mod.CONFIG_PATH = path
    try:
        return config_mod.load_config()
    finally:
        config_mod.CONFIG_PATH = old
        os.unlink(path)


_CLEAN = "https://spoolman.example"
_LOGIN = ("example_user", "example_password")
_STORED_URL = "https://example_user:example_password@spoolman.example"


class TestSplitUrlCredentials(unittest.TestCase):
    """spoolman_url may carry a user:pass@ login (#127)."""

    def test_url_without_login_is_returned_unchanged(self):
        for url in ("http://spoolman:7912", "https://spoolman.example/",
                    "http://spoolman:7912/path@x", "spoolman:7912", ""):
            with self.subTest(url=url):
                self.assertEqual(split_url_credentials(url), (url, None))

    def test_login_is_split_off(self):
        cases = {
            "https://example_user:example_password@spoolman.example": (_CLEAN, _LOGIN),
            "http://example_user:example_password@spoolman.example:7912/spoolman/":
                ("http://spoolman.example:7912/spoolman/", _LOGIN),
            "https://example_user:example_password@[2001:db8::1]:7912":
                ("https://[2001:db8::1]:7912", _LOGIN),
            "HTTPS://example_user:example_password@spoolman.example": (_CLEAN, _LOGIN),
            "https://example_user@spoolman.example": (_CLEAN, ("example_user", "")),
            "https://example_user:@spoolman.example": (_CLEAN, ("example_user", "")),
            "https://@spoolman.example": (_CLEAN, None),
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(split_url_credentials(url), expected)

    def test_special_characters_in_the_password(self):
        cases = {
            "https://example_user:p%40ss@spoolman.example": "p@ss",
            "https://example_user:p@ss@spoolman.example": "p@ss",
            "https://example_user:pa:ss@spoolman.example": "pa:ss",
            "https://example_user:p%3Ass@spoolman.example": "p:ss",
            "https://example_user:p%40ss%3Aw%25rd@spoolman.example": "p@ss:w%rd",
            "https://example_user:50%off@spoolman.example": "50%off",
        }
        for url, password in cases.items():
            with self.subTest(url=url):
                self.assertEqual(split_url_credentials(url),
                                 (_CLEAN, ("example_user", password)))

    def test_login_split_off_keeps_path_query_and_fragment(self):
        url = "https://example_user:example_password@spoolman.example:7912/spoolman/?q=1#frag"
        self.assertEqual(
            split_url_credentials(url),
            ("https://spoolman.example:7912/spoolman/?q=1#frag", _LOGIN),
        )

    def test_matches_what_requests_reads_from_the_url(self):
        from requests.utils import get_auth_from_url
        for url in (
            "https://example_user:example_password@spoolman.example",
            "https://example_user:p%40ss%3Aw%25rd@spoolman.example",
            "https://example_user:p@ss@spoolman.example",
            "https://example%5Fuser:pa:ss@spoolman.example:7912/x",
        ):
            with self.subTest(url=url):
                self.assertEqual(split_url_credentials(url)[1], get_auth_from_url(url))

    def test_invalid_login_urls_raise_without_echoing_the_url(self):
        cases = {
            "example_user:example_password@spoolman.example:7912":
                "has a login but does not start with http:// or https://",
            "//example_user:example_password@spoolman.example":
                "has a login but does not start with http:// or https://",
            "ftp://example_user:example_password@spoolman.example":
                "has a login but does not start with http:// or https://",
            "https://example_user:example_password@": "has a login but no host",
            "https://example_user:example[password@spoolman.example": "is not a valid URL",
        }
        for url, message in cases.items():
            with self.subTest(url=url):
                with self.assertRaises(ValueError) as raised:
                    split_url_credentials(url)
                self.assertEqual(str(raised.exception), message)
                self.assertIsNone(raised.exception.__cause__)


class TestUrlWithoutLogin(unittest.TestCase):

    def test_removes_the_login(self):
        self.assertEqual(
            url_without_login("http://example_user:example_password@moonraker.example:7125"),
            "http://moonraker.example:7125",
        )

    def test_passes_through_values_without_a_login(self):
        self.assertEqual(url_without_login("http://moonraker:7125"), "http://moonraker:7125")
        self.assertEqual(url_without_login(""), "")
        self.assertIsNone(url_without_login(None))

    def test_other_non_string_values_pass_through(self):
        self.assertEqual(url_without_login(42), 42)

    def test_unsplittable_login_url_is_masked(self):
        self.assertEqual(
            url_without_login("example_user:example_password@moonraker.example"),
            "(invalid URL)",
        )


class TestMergeUrlLogin(unittest.TestCase):
    """Web panel save rules for a URL login (#127)."""

    def test_same_origin_keeps_the_stored_login(self):
        cases = {
            "https://spoolman.example": "https://example_user:example_password@spoolman.example",
            "https://spoolman.example:443/":
                "https://example_user:example_password@spoolman.example:443/",
            "https://SPOOLMAN.example/spoolman":
                "https://example_user:example_password@SPOOLMAN.example/spoolman",
        }
        for new_url, written in cases.items():
            with self.subTest(new_url=new_url):
                self.assertEqual(merge_url_login(new_url, _STORED_URL), written)

    def test_different_origin_drops_the_stored_login(self):
        for new_url in ("https://other.example", "http://spoolman.example",
                        "https://spoolman.example:8443", "spoolman.example", ""):
            with self.subTest(new_url=new_url):
                self.assertEqual(merge_url_login(new_url, _STORED_URL), new_url)

    def test_new_login_replaces_the_stored_one(self):
        for new_url in ("https://new_user:new_password@spoolman.example",
                        "https://new_user:new_password@other.example:7912/x"):
            with self.subTest(new_url=new_url):
                self.assertEqual(merge_url_login(new_url, _STORED_URL), new_url)

    def test_login_is_written_percent_encoded(self):
        self.assertEqual(
            merge_url_login("https://example_user:p%40ss%3Aw%25rd@spoolman.example", None),
            "https://example_user:p%40ss%3Aw%25rd@spoolman.example",
        )

    def test_kept_login_round_trips_through_the_config_file(self):
        from urllib.parse import quote
        user = "us:er@x"
        for password in ("p@ss", "pa:ss", "p%40ss", "50%off", "sl/ash?q#f", "sp ace", "ünï", ""):
            with self.subTest(password=password):
                stored = ("https://" + quote(user, safe="") + ":"
                          + quote(password, safe="") + "@spoolman.example")
                kept = merge_url_login(_CLEAN, stored)
                self.assertEqual(kept, stored)
                self.assertEqual(split_url_credentials(kept), (_CLEAN, (user, password)))

    def test_stored_explicit_default_port_still_matches(self):
        # Default-port fill-in applies to the stored side too: :443 equals no port
        self.assertEqual(
            merge_url_login(_CLEAN, "https://example_user:example_password@spoolman.example:443"),
            _STORED_URL,
        )

    def test_ipv6_origin_keeps_the_stored_login(self):
        stored = "https://example_user:example_password@[2001:db8::1]:7912"
        self.assertEqual(merge_url_login("https://[2001:db8::1]:7912", stored), stored)

    def test_empty_password_is_written_with_the_colon(self):
        # user:@ keeps Basic auth with an empty password; user@ would send
        # no Authorization header at all.
        self.assertEqual(merge_url_login("https://example_user:@spoolman.example", None),
                         "https://example_user:@spoolman.example")

    def test_username_only_login_is_written_without_the_colon(self):
        # A submitted user@ URL must not gain a colon: that would turn it into
        # Basic auth with an empty password.
        submitted = "https://placeholder_user@spoolman.example"
        self.assertEqual(merge_url_login(submitted, None), submitted)

    def test_stored_username_only_login_keeps_no_colon(self):
        stored = "https://placeholder_user@spoolman.example"
        self.assertEqual(merge_url_login(_CLEAN, stored), stored)

    def test_empty_userinfo_keeps_the_stored_login(self):
        # https://@host splits to no login, so the same-origin keep rule applies
        self.assertEqual(merge_url_login("https://@spoolman.example", _STORED_URL),
                         _STORED_URL)

    def test_stored_value_without_a_usable_login(self):
        for stored in (None, 42, "", _CLEAN, "example_user:example_password@spoolman.example"):
            with self.subTest(stored=stored):
                self.assertEqual(merge_url_login(_CLEAN, stored), _CLEAN)

    def test_malformed_new_url_raises(self):
        with self.assertRaises(ValueError) as raised:
            merge_url_login("example_user:example_password@spoolman.example", _STORED_URL)
        self.assertNotIn("example", str(raised.exception))


class TestLoadConfigSpoolmanLogin(unittest.TestCase):
    """load_config splits the login off spoolman_url (#127)."""

    _BASE = (
        "mqtt: {broker: b}\n"
        "scanners: {aabbcc: {action: afc_stage}}\n"
    )
    _MOONRAKER = "moonraker_url: http://m:7125\n"

    def test_login_is_split_off_at_load(self):
        cfg = _load_yaml(
            self._BASE + self._MOONRAKER
            + 'spoolman_url: "https://example_user:p%40ss%3Aw%25rd@spoolman.example:7912/"\n'
        )
        self.assertEqual(cfg["spoolman_url"], "https://spoolman.example:7912")
        self.assertEqual(cfg["_spoolman_auth"], ("example_user", "p@ss:w%rd"))

    def test_url_without_login_is_unchanged(self):
        cfg = _load_yaml(self._BASE + self._MOONRAKER + "spoolman_url: http://s:7912/\n")
        self.assertEqual(cfg["spoolman_url"], "http://s:7912")
        self.assertIsNone(cfg["_spoolman_auth"])

    def test_tag_only_mode_has_no_login(self):
        cfg = _load_yaml(self._BASE + self._MOONRAKER)
        self.assertIsNone(cfg["spoolman_url"])
        self.assertIsNone(cfg["_spoolman_auth"])

    def test_auth_key_in_the_file_is_ignored(self):
        cfg = _load_yaml(
            self._BASE + self._MOONRAKER
            + "spoolman_url: http://s:7912\n"
            + "_spoolman_auth: [example_user, example_password]\n"
        )
        self.assertIsNone(cfg["_spoolman_auth"])

    def test_malformed_login_url_exits_without_logging_it(self):
        with self.assertLogs("config", level="ERROR") as logs, self.assertRaises(SystemExit):
            _load_yaml(
                self._BASE + self._MOONRAKER
                + 'spoolman_url: "example_user:example_password@spoolman.example:7912"\n'
            )
        logged = "\n".join(logs.output)
        self.assertIn("spoolman_url has a login but does not start with http:// or https://", logged)
        self.assertNotIn("example_password", logged)

    def test_happy_hare_stage_accepts_a_login_url(self):
        # Cross-stage: the split runs before the happy_hare spoolman_url check,
        # so a login URL satisfies it and the stored value lands clean.
        cfg = _load_yaml(
            "mqtt: {broker: b}\n"
            "moonraker_url: http://m:7125\n"
            "scanners: {vethh: {action: happy_hare_stage}}\n"
            "happy_hare: {enabled: true, num_gates: 3}\n"
            'spoolman_url: "https://example_user:example_password@spoolman.example"\n'
        )
        self.assertEqual(cfg["spoolman_url"], _CLEAN)
        self.assertEqual(cfg["_spoolman_auth"], _LOGIN)

    def test_moonraker_url_keeps_its_login(self):
        cfg = _load_yaml(
            self._BASE + "moonraker_url: http://example_user:example_password@m:7125/\n"
        )
        self.assertEqual(cfg["moonraker_url"], "http://example_user:example_password@m:7125")


if __name__ == "__main__":
    unittest.main()
