"""AP-FINAL-CONNECTION-R03 WP6/WP10: configuration layers and targeted persistence.

Every case works in its own temporary folder; the real user profile is never
read or written (explicit persistent path, empty environment).
"""
from __future__ import annotations

import tempfile
import unittest
from copy import deepcopy
from unittest import mock
from pathlib import Path

import yaml

from voice_stt_client.core.config import DEFAULT_SERVER_URL, AppConfig, derive_health_url
from voice_stt_client.core.config_layers import (
    CONFIG_SCHEMA_VERSION, SCHEMA_KEY, ConfigPersistenceError, changes_between,
)

OTHER = "wss://other.example.test/ws/v2"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "config.yaml"

    def tearDown(self):
        self._tmp.cleanup()

    def load(self, **kwargs):
        kwargs.setdefault("environ", {})
        return AppConfig.load(self.path, **kwargs)

    def write(self, data, path=None):
        (path or self.path).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    def read(self, path=None):
        return yaml.safe_load((path or self.path).read_text(encoding="utf-8"))


class DefaultAddressTests(unittest.TestCase):
    def test_new_default_and_derived_health(self):
        self.assertEqual(DEFAULT_SERVER_URL, "wss://voice-stt-server.marcosudau.com/ws/v2")
        self.assertEqual(derive_health_url(DEFAULT_SERVER_URL), "https://voice-stt-server.marcosudau.com/health")
        self.assertEqual(derive_health_url("ws://127.0.0.1:8765/ws/v2"), "http://127.0.0.1:8765/health")

    def test_packaged_config_uses_the_central_default(self):
        from voice_stt_client.core.config import DEFAULT_CONFIG_PATH
        packaged = yaml.safe_load(Path(DEFAULT_CONFIG_PATH).read_text(encoding="utf-8"))
        self.assertEqual(packaged["server"]["url"], DEFAULT_SERVER_URL)
        self.assertNotIn("health_url", packaged["server"])
        self.assertIs(packaged["server"]["connection_fallback"], False)


class DefaultFileTests(Base):
    def default_load(self, **kwargs):
        # The default persistent path (no explicit path) is redirected to the temp folder.
        with mock.patch("voice_stt_client.core.config.DEFAULT_USER_CONFIG_PATH", self.path):
            return AppConfig.load(environ=kwargs.pop("environ", {}), **kwargs)

    def test_first_start_creates_complete_default_once(self):
        config = self.default_load(create_default=True)
        self.assertTrue(self.path.is_file())
        document = self.read()
        self.assertEqual(document[SCHEMA_KEY], CONFIG_SCHEMA_VERSION)
        self.assertEqual(document["server"]["url"], DEFAULT_SERVER_URL)
        self.assertNotIn("health_url", document["server"])
        self.assertNotIn("log_dir", document.get("logging", {}))
        for key in ("manual", "wake_word", "wake_word_ids", "desired_settings"):
            self.assertNotIn(key, document.get("v2_profile", {}))
        self.assertEqual(config.server.url, DEFAULT_SERVER_URL)

    def test_existing_file_is_never_overwritten(self):
        self.path.write_text("server:\n  url: " + OTHER + "\n# user comment\n", encoding="utf-8")
        before = self.path.read_bytes()
        config = self.default_load(create_default=True)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(config.server.url, OTHER)

    def test_damaged_file_is_not_replaced(self):
        self.path.write_text("server: [unclosed\n", encoding="utf-8")
        before = self.path.read_bytes()
        config = self.default_load(create_default=True)       # starts with defaults
        self.assertEqual(config.server.url, DEFAULT_SERVER_URL)
        candidate = deepcopy(config)
        candidate.logging.level = "DEBUG"
        with self.assertRaises(ConfigPersistenceError) as ctx:
            candidate.save_user()
        self.assertEqual(ctx.exception.code, "persistent_config_unreadable")
        self.assertEqual(self.path.read_bytes(), before)


class TargetedPersistenceTests(Base):
    def test_only_the_changed_setting_is_written(self):
        self.write({"server": {"url": OTHER}, "logging": {"level": "INFO"}, "unknown_section": {"x": 1}})
        config = self.load()
        candidate = deepcopy(config)
        candidate.logging.level = "DEBUG"
        candidate.save_user()
        document = self.read()
        self.assertEqual(document["logging"]["level"], "DEBUG")
        self.assertEqual(document["server"], {"url": OTHER})
        self.assertEqual(document["unknown_section"], {"x": 1})   # foreign content stays
        self.assertNotIn("audio", document)                       # no full dump of defaults

    def test_no_change_writes_nothing(self):
        self.write({"logging": {"level": "INFO"}})
        before = self.path.read_bytes()
        config = self.load()
        receipt = deepcopy(config).save_user()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(receipt.changes, ())

    def test_revert_restores_exact_bytes(self):
        self.path.write_text("# mine\nlogging:\n  level: INFO\n", encoding="utf-8")
        before = self.path.read_bytes()
        config = self.load()
        candidate = deepcopy(config)
        candidate.logging.level = "ERROR"
        receipt = candidate.save_user()
        self.assertNotEqual(self.path.read_bytes(), before)
        candidate.revert_user(receipt)
        self.assertEqual(self.path.read_bytes(), before)

    def test_session_values_are_never_persisted_locally(self):
        self.write({"logging": {"level": "INFO"}})
        config = self.load()
        candidate = deepcopy(config)
        profile = dict(candidate.v2_profile or {})
        profile["desired_settings"] = {"activation.followupTimeoutMs": 1234}
        candidate.v2_profile = profile
        candidate.save_user()
        self.assertNotIn("desired_settings", (self.read().get("v2_profile") or {}))

    def test_changes_between_reports_leaves(self):
        self.assertEqual(changes_between({"a": {"b": 1, "c": 2}}, {"a": {"b": 1, "c": 3}}), {("a", "c"): 3})


class OverrideTests(Base):
    def test_cli_override_is_temporary_and_not_written(self):
        self.write({"server": {"url": OTHER}})
        before = self.path.read_bytes()
        config = self.load(cli_overrides={"server": {"url": "wss://cli.example.test/ws/v2"}})
        self.assertEqual(config.server.url, "wss://cli.example.test/ws/v2")
        self.assertEqual(config.setting_source("server", "url"), "cli")
        candidate = deepcopy(config)
        candidate.logging.level = "WARNING"
        candidate.save_user()
        document = self.read()
        self.assertEqual(document["server"]["url"], OTHER)          # override never persisted
        self.assertEqual(document["logging"]["level"], "WARNING")
        self.assertNotEqual(self.path.read_bytes(), before)

    def test_env_file_override_from_environment(self):
        override = self.dir / "env.yaml"
        self.write({"logging": {"level": "ERROR"}}, override)
        self.write({"logging": {"level": "INFO"}})
        with mock.patch("voice_stt_client.core.config.DEFAULT_USER_CONFIG_PATH", self.path):
            config = AppConfig.load(environ={"VOICESTT_CLIENT_CONFIG": str(override)})
        self.assertEqual(config.logging.level, "ERROR")
        self.assertEqual(config.setting_source("logging", "level"), "env")
        self.assertEqual(self.read()["logging"]["level"], "INFO")

    def test_explicit_change_releases_override_for_this_run(self):
        self.write({"logging": {"level": "INFO"}})
        config = self.load(cli_overrides={"logging": {"level": "ERROR"}})
        candidate = deepcopy(config)
        candidate.logging.level = "DEBUG"
        candidate.save_user()
        self.assertEqual(self.read()["logging"]["level"], "DEBUG")
        self.assertEqual(config.layers.source_of(("logging", "level")), "user")

    def test_invalid_override_is_rejected_with_message(self):
        self.write({"logging": {"level": "INFO"}})
        with self.assertRaises(ValueError) as ctx:
            self.load(cli_overrides={"server": {"ping_interval": -1}})
        self.assertIn("temporary configuration override", str(ctx.exception))


class FallbackOnLoadTests(Base):
    def test_invalid_value_falls_back_and_original_stays_in_file(self):
        self.write({"server": {"ping_interval": -1}, "audio": {"sample_rate": 16000}})
        before = self.path.read_bytes()
        config = self.load()
        self.assertGreater(config.server.ping_interval, 0)
        self.assertEqual(config.audio.sample_rate, 16000)
        self.assertTrue(any(f.path[:2] == ("server", "ping_interval") for f in config.layers.fallbacks))
        self.assertEqual(self.path.read_bytes(), before)

    def test_newer_schema_is_read_only(self):
        self.write({SCHEMA_KEY: CONFIG_SCHEMA_VERSION + 1, "logging": {"level": "INFO"}})
        config = self.load()
        candidate = deepcopy(config)
        candidate.logging.level = "DEBUG"
        with self.assertRaises(ConfigPersistenceError):
            candidate.save_user()
        self.assertEqual(self.read()["logging"]["level"], "INFO")

    def test_fallback_toggle_must_be_bool(self):
        self.write({"server": {"connection_fallback": "yes"}})
        config = self.load()
        self.assertIs(config.server.connection_fallback, False)


if __name__ == "__main__":
    unittest.main()
