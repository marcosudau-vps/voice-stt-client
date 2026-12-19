"""AP-FINAL-CONNECTION-R03 WP7: server-bound session profiles (store and validation)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from voice_stt_client.core.server_profiles import (
    PROFILE_SCHEMA_VERSION, ServerProfileError, ServerProfileStore, default_session, endpoint_key,
    profile_filename, resolve_session_profile, server_default_session,
)
from voice_stt_client.core.settings_service import Setting, SettingsError

A = "wss://a.example.test/ws/v2"
B = "wss://b.example.test/ws/v2"


def setting(key, default, *, minimum=None, maximum=None, less_than=()):
    constraints = {}
    if minimum is not None:
        constraints["min"] = minimum
    if maximum is not None:
        constraints["max"] = maximum
    if less_than:
        constraints["lessThanKeys"] = list(less_than)
    return Setting.parse({"key": key, "scope": "session", "auth": "session", "type": "int",
                          "constraints": constraints, "defaultValue": default, "applyPolicy": "next_activation"})


SCHEMA = {
    "activation.followupTimeoutMs": setting("activation.followupTimeoutMs", 2000, minimum=100, maximum=60000),
    "activation.segmentWatchdogWarningMs": setting("activation.segmentWatchdogWarningMs", 5000, minimum=0,
                                                   maximum=600000,
                                                   less_than=("activation.segmentWatchdogInitialMs",)),
    "activation.segmentWatchdogInitialMs": setting("activation.segmentWatchdogInitialMs", 10000, minimum=0,
                                                   maximum=600000),
}


class Catalog:
    def __init__(self, known):
        self.known = set(known)

    def resolve(self, ids):
        missing = [x for x in ids if x not in self.known]
        if missing:
            raise SettingsError("unknown_wake_word")
        return list(ids)

    def validate_selection(self, ids, *, backend, required):
        if required and not ids:
            raise SettingsError("wake_selection_required")


def session(**desired):
    data = default_session()
    data["desired_settings"] = desired
    return data


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ServerProfileStore(Path(self._tmp.name) / "server_profiles")

    def tearDown(self):
        self._tmp.cleanup()

    def test_unknown_server_writes_nothing(self):
        load = self.store.load(A)
        self.assertEqual(load.status, "unknown")
        self.assertFalse(self.store.directory.exists())

    def test_normalized_key_and_filename(self):
        self.assertEqual(endpoint_key("WSS://A.Example.Test:443/"), A)
        self.assertEqual(self.store.path_for("wss://A.example.test/ws/v2"), self.store.path_for(A))
        self.assertNotEqual(self.store.path_for(A), self.store.path_for(B))
        self.assertTrue(profile_filename(A).startswith("wss-a.example.test-443-"))

    def test_save_and_load_roundtrip_without_secrets(self):
        stored = session(**{"activation.followupTimeoutMs": 3000})
        path = self.store.save(A, stored, server={"serverVersion": "2.0.0", "adminKey": "secret-4711"})
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["profile_schema_version"], PROFILE_SCHEMA_VERSION)
        self.assertEqual(raw["server_url"], A)
        self.assertEqual(raw["server"], {"serverVersion": "2.0.0"})
        self.assertNotIn("secret-4711", path.read_text(encoding="utf-8"))
        load = self.store.load(A)
        self.assertEqual(load.status, "stored")
        self.assertEqual(dict(load.profile.session["desired_settings"]), {"activation.followupTimeoutMs": 3000})

    def test_alternating_servers_do_not_leak(self):
        """A -> B -> A -> B: every endpoint keeps exactly its own values."""
        self.store.save(A, session(**{"activation.followupTimeoutMs": 1111}))
        self.assertEqual(self.store.load(B).status, "unknown")
        self.store.save(B, session(**{"activation.followupTimeoutMs": 2222}))
        for _ in range(2):
            self.assertEqual(self.store.load(A).profile.session["desired_settings"]["activation.followupTimeoutMs"],
                             1111)
            self.assertEqual(self.store.load(B).profile.session["desired_settings"]["activation.followupTimeoutMs"],
                             2222)

    def test_foreign_or_damaged_files_are_reported_not_used(self):
        path = self.store.path_for(A)
        path.parent.mkdir(parents=True)
        path.write_text("profile_schema_version: 1\nserver_url: " + B + "\nsession: {}\n", encoding="utf-8")
        self.assertEqual(self.store.load(A).status, "invalid")
        path.write_text("profile_schema_version: 99\n", encoding="utf-8")
        self.assertEqual(self.store.load(A).status, "newer_schema")
        path.write_text(":\n  - [", encoding="utf-8")
        self.assertEqual(self.store.load(A).status, "unreadable")
        before = path.read_bytes()
        self.store.load(A)
        self.assertEqual(path.read_bytes(), before)        # loading never repairs or rewrites

    def test_invalid_session_is_refused(self):
        with self.assertRaises(ServerProfileError):
            self.store.save(A, {"manual": "yes"})


class ResolveTests(unittest.TestCase):
    def test_valid_profile_is_used_unchanged(self):
        stored = session(**{"activation.followupTimeoutMs": 3000})
        used, fallbacks = resolve_session_profile(stored, SCHEMA, {}, Catalog(()))
        self.assertEqual(used["desired_settings"], {"activation.followupTimeoutMs": 3000})
        self.assertEqual(fallbacks, ())

    def test_single_value_falls_back_and_original_is_reported(self):
        stored = session(**{"activation.followupTimeoutMs": 99})
        used, fallbacks = resolve_session_profile(stored, SCHEMA, {}, Catalog(()))
        self.assertNotIn("activation.followupTimeoutMs", used["desired_settings"])
        self.assertEqual([(f.key, f.stored, f.used, f.reason) for f in fallbacks],
                         [("activation.followupTimeoutMs", 99, 2000, "out_of_range")])
        self.assertEqual(stored["desired_settings"], {"activation.followupTimeoutMs": 99})  # input untouched

    def test_unknown_key_falls_back(self):
        stored = session(**{"activation.closingRecoveryTimeoutMs": 500})
        used, fallbacks = resolve_session_profile(stored, SCHEMA, {}, Catalog(()))
        self.assertEqual(used["desired_settings"], {})
        self.assertEqual(fallbacks[0].reason, "unknown_key")

    def test_dependent_pair_falls_back_together(self):
        stored = session(**{"activation.segmentWatchdogWarningMs": 9000,
                            "activation.segmentWatchdogInitialMs": 8000})
        used, fallbacks = resolve_session_profile(stored, SCHEMA, {}, Catalog(()))
        self.assertEqual(used["desired_settings"], {})
        self.assertEqual({f.key for f in fallbacks}, {"activation.segmentWatchdogWarningMs",
                                                      "activation.segmentWatchdogInitialMs"})

    def test_unavailable_wake_word_resets_the_trigger_group(self):
        stored = default_session() | {"wake_word": True, "wake_word_ids": ["gone"]}
        used, fallbacks = resolve_session_profile(stored, SCHEMA, {}, Catalog(("present",)))
        self.assertEqual((used["manual"], used["wake_word"], used["wake_word_ids"]), (True, False, None))
        self.assertEqual(fallbacks[0].key, "trigger")

    def test_server_default_session_is_complete(self):
        defaults = server_default_session(SCHEMA)
        self.assertEqual(defaults["desired_settings"]["activation.followupTimeoutMs"], 2000)
        self.assertIs(defaults["manual"], True)


if __name__ == "__main__":
    unittest.main()
