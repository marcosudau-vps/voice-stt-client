"""Local F1 contract, using real temporary-profile persistence."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.config_layers import ConfigPersistenceError
from voice_stt_client.core.settings_contract import Change, Operation as Op, UNSET
from voice_stt_client.core.settings_integration.host_port import LocalApplyOutcome
from voice_stt_client.core.settings_integration.inventory import local_definitions
from voice_stt_client.core.settings_integration.local_config import LocalConfig


class PersistentHost:
    def __init__(self, path, **load):
        self.config = AppConfig.load(user_path=path, environ={}, **load)
        self.calls = []
        self.defer = False
        self.pending = None

    def current_config(self):
        return deepcopy(self.config)

    def apply_local(self, candidate, policies, done):
        self.calls.append(policies)
        self.pending = candidate, done
        if not self.defer:
            self.finish()
        return True

    def finish(self):
        candidate, done = self.pending
        self.pending = None
        try:
            candidate.save_user()
        except ConfigPersistenceError as error:
            done(LocalApplyOutcome(False, error.code))
        else:
            self.config = candidate
            done(LocalApplyOutcome(True, "applied", candidate))


class LocalConfigTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(root) / "config.yaml"
        self.path.write_text("text_injection:\n  append_space: false\n", encoding="utf-8")
        self.host = PersistentHost(self.path)
        self.settings = LocalConfig(self.host)

    def call(self, operation, key=None, *, value=UNSET, revision=None, changes=()):
        results = []
        self.settings.mutate(operation, key=key, base_revision=revision, value=value,
                             changes=changes, done=results.append)
        self.assertEqual(len(results), 1)
        return results[0]

    def test_inventory_and_typed_states(self):
        definitions = self.settings.read(Op.SCHEMA).value
        self.assertTrue({item.path for item in local_definitions()} <= definitions.keys())
        self.assertNotIn("server.health_url", definitions)
        self.assertNotIn("session.mode", definitions)
        self.assertNotIn("v2_overlay.center", definitions)
        self.assertIn("logging.observability", self.settings.read(Op.CATEGORIES).value)
        for key in ("event_stream.cursor_path", "server.url", "v2_profile.controls.primary_key",
                    "led.effect_paths", "feedback_mappings.events"):
            self.assertIsNone(definitions[key].write_auth)
        self.assertEqual(self.settings.read(Op.INFO, "feedback_mappings.events").value.application_status, "configured")
        device = self.settings.read(Op.INFO, "audio.device").value
        self.assertTrue(device.available)
        self.assertIsNone(device.effective)
        self.assertIsNone(device.definition.default)
        self.assertIsNot(UNSET, None)

    def test_persistent_roundtrip_conflict_validation_and_reset(self):
        key = "text_injection.append_space"
        before = self.settings.read(Op.INFO, key)
        result = self.call(Op.SET, key, revision=before.revision, value=True)
        self.assertTrue(result.success)
        self.assertEqual(result.transaction.changed_keys, (key,))
        self.assertTrue(AppConfig.load(self.path, environ={}).text_injection.append_space)
        revision = result.revision
        kept = self.path.read_bytes()
        result = self.call(Op.SET, key, revision=before.revision, value=False)
        self.assertEqual(result.status, 409)
        self.assertIs(result.readback.value.effective, True)
        self.assertEqual(self.call(Op.SET, key, revision=revision, value=1).status, 422)
        self.assertEqual(self.call(Op.SET, "local.unknown", revision=revision, value=True).status, 404)
        self.assertEqual(self.path.read_bytes(), kept)
        result = self.call(Op.RESET, key, revision=revision)
        self.assertTrue(result.value.effective)
        self.assertEqual(result.transaction.changed_keys, (key,))
        self.assertNotIn("text_injection", yaml.safe_load(self.path.read_bytes()))
        self.assertTrue(AppConfig.load(self.path, environ={}).text_injection.append_space)

    def test_scalar_batch_atomicity_and_native_limit(self):
        states = self.settings.read(Op.INFO)
        injection = states.value["text_injection.append_space"].definition.address
        clipboard = states.value["clipboard.restore_previous"].definition.address
        audio = states.value["audio.sample_rate"].definition.address
        batch = (Change(injection, Op.SET, True), Change(clipboard, Op.SET, True))
        invalid = (batch[0], Change(clipboard, Op.SET, "true"))
        original = self.path.read_bytes()
        self.assertEqual(self.call(Op.BATCH, revision=states.revision, changes=invalid).status, 422)
        limited = self.call(Op.BATCH, revision=states.revision, changes=(batch[0], Change(audio, Op.SET, 44100)))
        self.assertEqual(limited.code, "native_batch_unsupported")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.host.calls, [])
        result = self.call(Op.BATCH, revision=states.revision, changes=batch)
        self.assertEqual(result.transaction.changed_keys, (injection.id, clipboard.id))
        self.assertEqual(len(self.host.calls), 1)
        loaded = AppConfig.load(self.path, environ={})
        self.assertTrue(loaded.text_injection.append_space)
        self.assertTrue(loaded.clipboard.restore_previous)
        self.assertEqual(self.call(Op.UNDO, revision=result.revision).code, "unsupported_operation")

    def test_map_update_remove_and_restart_status(self):
        key = "logging.channel_levels"
        info = self.settings.read(Op.INFO, key)
        written = self.call(Op.UPDATE, key, revision=info.revision, value={"audio": "DEBUG", "server": "WARNING"})
        self.assertTrue(written.transaction.requires_restart)
        self.assertEqual(written.value.effective, {})
        self.assertEqual(written.value.requested["audio"], "DEBUG")
        removed = self.call(Op.REMOVE, key, revision=written.revision, value="audio")
        self.assertEqual(removed.value.requested, {"server": "WARNING"})
        self.assertEqual(AppConfig.load(self.path, environ={}).logging.channel_levels, {"server": "WARNING"})

    def test_reset_restores_precedence_without_persisting_temporary_values(self):
        override = self.path.with_name("override.yaml")
        override.write_text("text_injection:\n  append_space: false\n", encoding="utf-8")
        self.host = PersistentHost(self.path, cli_config=override)
        self.settings = LocalConfig(self.host)
        key = "text_injection.append_space"
        old = self.settings.read(Op.INFO, key)
        written = self.call(Op.SET, key, revision=old.revision, value=True)
        self.assertTrue(written.value.effective)
        reset = self.call(Op.RESET, key, revision=written.revision)
        self.assertIs(reset.value.effective, False)
        self.assertEqual(reset.value.effective_source, "cli")
        self.assertNotIn("text_injection", yaml.safe_load(self.path.read_bytes()))

    def test_concurrent_apply_and_disk_change_are_fail_closed(self):
        key = "text_injection.append_space"
        initial = self.settings.read(Op.INFO, key)
        self.host.defer = True
        delivered = []
        self.settings.mutate(Op.SET, key=key, value=True, base_revision=initial.revision, done=delivered.append)
        self.assertEqual(self.call(Op.SET, key, value=True, revision=initial.revision).code, "local_apply_busy")
        with self.path.open("a", encoding="utf-8") as file:
            file.write("# External edit\n")
        expected = self.path.read_bytes()
        self.host.finish()
        self.assertEqual(delivered[0].status, 409)
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertIs(self.settings.read(Op.GET, key).value, False)

    def test_persist_failure_does_not_confirm_candidate(self):
        key = "text_injection.append_space"
        before = self.settings.read(Op.INFO, key)
        with patch("voice_stt_client.core.config_layers._atomic_write", side_effect=OSError):
            result = self.call(Op.SET, key, value=True, revision=before.revision)
        self.assertEqual(result.code, "config_write_failed")
        self.assertEqual(self.settings.read(Op.INFO, key).revision, before.revision)
        self.assertFalse(AppConfig.load(self.path, environ={}).text_injection.append_space)
