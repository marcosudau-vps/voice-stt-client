"""Feature/Release integration boundaries; no V2 lifecycle implementation."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml
from PySide6.QtWidgets import QApplication

from voice_stt_client import app
from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.history import TranscriptHistoryManager
from voice_stt_client.ui.v2_application import V2DesktopApplication as DesktopApplication
from voice_stt_client.ui.settings_dialog import SettingsDialog
from tests.test_ui_application import FakeBridge, FakeGuard, FakeHotkeyBackend, FakeLedFeedback


class IntegratedPreferences(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def test_disabled_hotkeys_remain_disabled_and_do_not_block_startup(self):
        config = AppConfig()
        config.hotkey.enabled = False
        bridge = FakeBridge()
        backend = FakeHotkeyBackend(fail=True)
        desktop = DesktopApplication(
            self.qt, config, FakeGuard(), bridge=bridge,
            hotkey_backend=backend, led_feedback=FakeLedFeedback(),
        )
        self.addCleanup(desktop.shutdown)
        with patch("voice_stt_client.ui.application.QMessageBox.critical"):
            self.assertTrue(desktop.start())
        self.assertFalse(config.hotkey.enabled)
        self.assertEqual(backend.registered, [])
        self.assertIn("start", bridge.calls)


    def test_cli_profile_argument_reaches_loader_without_touching_runtime(self):
        # AP-FINAL-CONNECTION-R03: --config is the temporary CLI layer, never
        # the persistence target; the default file is created first if absent.
        profile = Path("explicit-profile.yaml")
        with patch("voice_stt_client.core.data_paths.initialize_data_layout", return_value=()) as initialize, \
                patch.object(app.AppConfig, "load", side_effect=RuntimeError("loader reached")) as loader:
            with self.assertRaisesRegex(RuntimeError, "loader reached"):
                app.main(["--config", str(profile), "--headless"])
        initialize.assert_called_once()
        loader.assert_called_once_with(cli_config=profile, cli_overrides=None, create_default=True)
        with patch("voice_stt_client.core.data_paths.initialize_data_layout", return_value=()), \
                patch.object(app.AppConfig, "load", side_effect=RuntimeError("loader reached")) as loader:
            with self.assertRaisesRegex(RuntimeError, "loader reached"):
                app.main(["--server-url", "wss://b.example/ws/v2", "--headless"])
        loader.assert_called_once_with(cli_config=None, cli_overrides={"server": {"url": "wss://b.example/ws/v2"}},
                                       create_default=True)

    def test_explicit_profile_keeps_feature_flags_and_preferences_on_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            profile = Path(folder) / "profile.yaml"
            profile.write_text(yaml.safe_dump({
                "session": {"manual_trigger_enabled": True, "wake_word_trigger_enabled": True},
                "hotkey": {"enabled": False, "toggle_key": "Ctrl+F8"},
                "feedback": {"sounds_enabled": False, "start_sound": "custom.wav"},
                "led": {"brightness": 37},
            }), encoding="utf-8")
            config = AppConfig.load(profile)
            config.save_user()
            loaded = AppConfig.load(profile)
            self.assertTrue(loaded.session.effective_manual_trigger_enabled)
            self.assertTrue(loaded.session.effective_wake_word_trigger_enabled)
            self.assertFalse(loaded.hotkey.enabled)
            self.assertEqual(loaded.hotkey.toggle_key, "Ctrl+F8")
            self.assertFalse(loaded.feedback.sounds_enabled)
            self.assertEqual(loaded.feedback.start_sound, "custom.wav")
            self.assertEqual(loaded.led.brightness, 37)

    def test_environment_profile_is_a_temporary_override_and_never_written(self):
        # AP-FINAL-CONNECTION-R03: VOICESTT_CLIENT_CONFIG is layer 4. A missing
        # file is an error (no silent fallback); a save writes only the
        # changed value into the persistent file, never into the ENV file.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            selected = root / "selected.yaml"
            persistent = root / "v2" / "config.yaml"
            with patch.dict(os.environ, {"VOICESTT_CLIENT_CONFIG": str(selected)}), patch(
                "voice_stt_client.core.config.DEFAULT_USER_CONFIG_PATH", persistent
            ):
                with self.assertRaises(FileNotFoundError):
                    AppConfig.load()
                selected.write_text("overlay:\n  opacity: 0.54\n", encoding="utf-8")
                config = AppConfig.load()
                self.assertEqual(config.overlay.opacity, 0.54)
                self.assertEqual(config.setting_source("overlay", "opacity"), "env")
                config.led.brightness = 41
                config.save_user()
                # No file existed: the complete default document plus the one
                # change is written; the ENV value 0.54 is not part of it.
                saved = yaml.safe_load(persistent.read_text(encoding="utf-8"))
                self.assertEqual(saved["led"]["brightness"], 41)
                self.assertNotEqual(saved["overlay"]["opacity"], 0.54)
                self.assertNotIn("health_url", saved["server"])
                self.assertEqual(saved["config_schema_version"], 1)
            self.assertEqual(selected.read_text(encoding="utf-8"), "overlay:\n  opacity: 0.54\n")

    def test_legacy_history_is_never_read_or_touched(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            legacy = root / "local" / "RealtimeSTT_Client" / "transcript_history.db"
            v1 = root / "client" / "data" / "transcript_history.db"
            config = AppConfig().history
            config.persistent.store_all = True
            for path in (legacy, v1):
                TranscriptHistoryManager(config, db_path=path).add_entry("old-session", 1, "synthetic fixture")
            before = {path: path.read_bytes() for path in (legacy, v1)}
            with patch.dict(os.environ, {"LOCALAPPDATA": str(root / "local"),
                                         "VOICESTT_CLIENT_HOME": str(root / "client")}):
                loaded = TranscriptHistoryManager(config)
            expected = root / "client" / "v2" / "data" / "transcript_history.db"
            self.assertEqual(loaded.db_path, expected)
            self.assertEqual(loaded.get_persistent_entries(), [])
            self.assertEqual({path: path.read_bytes() for path in (legacy, v1)}, before)

    def test_feature_pr_ci_tests_namespace_build_and_installed_wheel(self):
        root = Path(__file__).resolve().parents[1]
        workflow = yaml.load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertIn("pull_request", workflow["on"])
        self.assertIn("feat/client-v2", workflow["on"]["push"]["branches"])
        commands = "\n".join(step.get("run", "") for step in workflow["jobs"]["test-and-build"]["steps"])
        for command in ("unittest discover", "compileall -q voice_stt_client", "scripts/build.py", "build --sdist --wheel", "find_spec('core')", "find_spec('ui')"):
            self.assertIn(command, commands)


if __name__ == "__main__":
    unittest.main()
