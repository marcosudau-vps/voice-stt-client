"""AP-04C_02A: Qt-free building blocks of the productive settings page.

Inventory/binding coverage, exact ms<->s conversion, outcome mapping, the
serialized request coordinator and the shared feedback candidate (S02-S04).
No Qt, no DSW widgets, no network.
"""
from __future__ import annotations

import dataclasses
import json
import threading
import unittest
from copy import deepcopy

from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH
from voice_stt_client.core.feedback_mapping import FeedbackMappingConfig
from voice_stt_client.core.settings_integration import feedback_candidate as fc
from voice_stt_client.core.settings_integration import inventory, outcomes, values
from voice_stt_client.core.settings_integration.coordinator import (
    NotExecuted, OutcomeUnclear, RequestCoordinator,
)
from voice_stt_client.core.settings_service import (
    NA_KEYS, SERVER_DEFAULT_KEYS, SESSION_KEYS, SUPPRESSION_KEYS, UNSUPPORTED_SESSION,
)
from voice_stt_client.core.v2_controls import ControlConfig


def packaged_config() -> AppConfig:
    return AppConfig._load_single(DEFAULT_CONFIG_PATH)


class ManualLoop:
    """Deterministic dispatch/schedule pair: nothing runs until ``run()``."""

    def __init__(self):
        self.calls: list = []
        self.timers: list = []

    def dispatch(self, fn):
        self.calls.append(fn)

    def schedule(self, delay, fn):
        entry = [delay, fn, True]
        self.timers.append(entry)

        def cancel():
            entry[2] = False
        return cancel

    def run(self):
        while self.calls:
            self.calls.pop(0)()

    def fire_timers(self):
        for entry in list(self.timers):
            if entry[2]:
                entry[2] = False
                entry[1]()
        self.run()


class InventoryTests(unittest.TestCase):
    def test_inventory_is_derived_from_the_real_authorities(self):
        refs = inventory.required_refs()
        from voice_stt_client.ui.floating_overlay.config import FIELD_SPECS
        overlay = {"v2_overlay.visible", "v2_overlay.show_realtime_text"} | {
            f"v2_overlay.appearance.{name}" for name in FIELD_SPECS
        }
        self.assertEqual({path for path in refs["local"] if path.startswith("v2_overlay.")}, overlay)
        # AP-FINAL-CONNECTION-R03: + server.connection_fallback (WP8).
        self.assertEqual(len(refs["local"] - overlay), 28)
        self.assertIn("server.connection_fallback", refs["local"])
        from voice_stt_client.core.v2_overlay_config import OVERLAY_PREFERENCES
        for name, spec in FIELD_SPECS.items():
            saved = OVERLAY_PREFERENCES[name]
            for field in ("kind", "default", "minimum", "maximum", "unit", "choices"):
                self.assertEqual(getattr(saved, field), getattr(spec, field), (name, field))
        self.assertEqual(refs["control"], {f.name for f in dataclasses.fields(ControlConfig)})
        self.assertEqual(refs["profile"], {"manual", "wake_word"})
        # Config-capable servers additionally support language at session setup.
        self.assertEqual(refs["session"], {*SESSION_KEYS, "recorder.language"})
        self.assertEqual(refs["admin"], set(SERVER_DEFAULT_KEYS))
        self.assertEqual(refs["connection"], {"server.url"})
        self.assertTrue(set(inventory.FEEDBACK_LOCAL_PATHS) <= refs["local"])
        # The only server.* local preference is the R03 fallback toggle; the
        # address itself stays with the connection widget (refs["connection"]).
        self.assertEqual({path for path in refs["local"] if path.startswith(inventory.V1_ONLY_PREFIXES)},
                         {"server.connection_fallback"})
        for key in SESSION_KEYS:
            self.assertTrue(key in NA_KEYS or key in UNSUPPORTED_SESSION or key in SUPPRESSION_KEYS
                            or key == "wakeWord.selection", key)

    def test_productive_bindings_cover_every_source_exactly_once(self):
        from voice_stt_client.ui.settings_v2.catalog import BINDINGS_PATH
        raw = json.loads(BINDINGS_PATH.read_text(encoding="utf-8"))
        missing, bad = inventory.check_bindings({**raw["entries"], **raw["implicit"]})
        self.assertEqual(missing, [])
        self.assertEqual(bad, [])

    def test_missing_unknown_and_duplicate_bindings_are_reported(self):
        from voice_stt_client.ui.settings_v2.catalog import BINDINGS_PATH
        raw = json.loads(BINDINGS_PATH.read_text(encoding="utf-8"))
        entries = {**raw["entries"], **raw["implicit"]}
        broken = dict(entries)
        removed = next(k for k, v in broken.items() if (v.get("source") or {}).get("kind") == "admin")
        claim = broken.pop(removed)["source"]
        broken["x.unknown"] = {"source": {"kind": "local", "ref": "does.not.exist"}}
        first_local = next(k for k, v in entries.items() if (v.get("source") or {}).get("kind") == "local")
        broken["x.duplicate"] = {"source": dict(entries[first_local]["source"])}
        missing, bad = inventory.check_bindings(broken)
        self.assertEqual(missing, [(claim["kind"], claim["ref"])])
        self.assertEqual(sorted(bad), ["x.duplicate", "x.unknown"])


class ValueConversionTests(unittest.TestCase):
    def test_ms_seconds_round_trip_is_exact(self):
        for ms in (0, 1, 7, 999, 1000, 1001, 12345, 90000, 3_600_000):
            seconds = values.ms_to_seconds(ms)
            self.assertEqual(values.seconds_to_ms(seconds), ms)
        self.assertEqual(values.seconds_to_ms(1.5), 1500)
        self.assertEqual(values.seconds_to_ms(0.001), 1)

    def test_non_exact_seconds_are_rejected_not_rounded(self):
        for bad in (0.0005, 1.2345, float("nan"), float("inf"), -1.0, "1.5", True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                values.seconds_to_ms(bad)
        with self.assertRaises(ValueError):
            values.ms_to_seconds(1.5)

    def test_constraints_are_converted_never_invented(self):
        self.assertEqual(values.seconds_constraints({"min": 500, "max": 60000, "unit": "ms"}),
                         {"min": 0.5, "max": 60.0})
        self.assertEqual(values.seconds_constraints({"unit": "ms"}), {})

    def test_audio_choice_and_canonical_json(self):
        self.assertEqual(values.to_audio_choice(None), values.AUDIO_SYSTEM_DEFAULT)
        self.assertEqual(values.from_audio_choice("3"), 3)
        self.assertIsNone(values.from_audio_choice(values.AUDIO_SYSTEM_DEFAULT))
        with self.assertRaises(ValueError):
            values.from_audio_choice("Lautsprecher")
        self.assertEqual(values.canonical_json({"b": 1, "a": [1, "ä"]}), '{"a":[1,"ä"],"b":1}')
        with self.assertRaises(ValueError):
            values.canonical_json(float("nan"))


class OutcomeTests(unittest.TestCase):
    def test_codes_map_to_honest_outcomes(self):
        O = outcomes.Outcome
        cases = {
            "admin_unauthorized": O.DENIED, "admin_disabled": O.DENIED,
            "settings_revision_conflict": O.CONFLICT, "stale_revision": O.CONFLICT,
            "server_settings_rejected": O.REJECTED, "duplicate_control_hotkey": O.REJECTED,
            "core_unavailable": O.FAILED, "coordinator_closed": O.FAILED,
            "http_outcome_unknown": O.UNKNOWN, "timeout": O.UNKNOWN,
            "drain_pending_retry": O.PENDING, None: O.UNKNOWN, "never_seen_code": O.UNKNOWN,
        }
        for code, expected in cases.items():
            self.assertIs(outcomes.classify(code), expected, code)

    def test_no_code_is_classified_twice(self):
        sets = [outcomes._REJECTED, outcomes._DENIED, outcomes._CONFLICT, outcomes._FAILED, outcomes._UNKNOWN]
        seen: set = set()
        for group in sets:
            self.assertFalse(seen & group, seen & group)
            seen |= group

    def test_messages_never_echo_unsafe_codes(self):
        self.assertIn("(unbekannt)", outcomes.message("secret value with spaces"))
        self.assertIn("(abc_def)", outcomes.message("abc_def"))
        self.assertIn("401", outcomes.message("admin_unauthorized"))


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.loop = ManualLoop()
        self.coordinator = RequestCoordinator(self.loop.dispatch, self.loop.schedule, default_timeout=5)

    def test_jobs_run_strictly_one_after_another(self):
        started = []
        handles = {}

        def job(name):
            def start(completion):
                started.append(name)
                handles[name] = completion
            return start

        first = self.coordinator.submit("a", job("a"))
        second = self.coordinator.submit("b", job("b"))
        self.loop.run()
        self.assertEqual(started, ["a"])
        handles["a"].resolve(1)
        self.loop.run()
        self.assertEqual(started, ["a", "b"])
        self.assertEqual(first.result(0), 1)
        handles["b"].fail(NotExecuted("settings_busy"))
        self.assertIsInstance(second.exception(0), NotExecuted)
        self.assertTrue(self.coordinator.idle)

    def test_stale_and_second_resolutions_are_ignored(self):
        handles = []
        future = self.coordinator.submit("a", handles.append)
        self.loop.run()
        self.assertTrue(handles[0].resolve("first"))
        self.assertFalse(handles[0].resolve("second"))
        self.assertFalse(handles[0].fail(RuntimeError()))
        self.assertEqual(future.result(0), "first")

    def test_timeout_is_unknown_but_keeps_the_slot_blocked(self):
        handles = []
        late_started = []
        future = self.coordinator.submit("slow", handles.append)
        follower = self.coordinator.submit("next", late_started.append)
        self.loop.run()
        self.loop.fire_timers()
        self.assertIsInstance(future.exception(0), OutcomeUnclear)
        self.assertEqual(future.exception(0).code, "timeout")
        self.assertEqual(late_started, [], "an unclear mutation must not be overtaken")
        handles[0].resolve("late")
        self.loop.run()
        self.assertEqual(len(late_started), 1)
        self.assertFalse(follower.done())

    def test_close_rejects_queued_and_marks_running_unclear(self):
        handles = []
        running = self.coordinator.submit("a", handles.append)
        queued = self.coordinator.submit("b", handles.append)
        self.loop.run()
        self.coordinator.close()
        self.assertIsInstance(running.exception(0), OutcomeUnclear)
        self.assertIsInstance(queued.exception(0), NotExecuted)
        after = self.coordinator.submit("c", handles.append)
        self.assertEqual(after.exception(0).code, "coordinator_closed")
        self.assertEqual(len(handles), 1)

    def test_start_failures_never_claim_success(self):
        def broken(_completion):
            raise RuntimeError("boom")

        def rejected(_completion):
            raise NotExecuted("lease_unavailable")

        first = self.coordinator.submit("a", broken)
        second = self.coordinator.submit("b", rejected)
        self.loop.run()
        self.assertEqual(first.exception(0).code, "settings_operation_failed")
        self.assertIsInstance(first.exception(0), OutcomeUnclear)
        self.assertIsInstance(second.exception(0), NotExecuted)

    def test_submit_from_worker_threads_is_safe(self):
        handles = []
        futures = []
        threads = [threading.Thread(target=lambda: futures.append(self.coordinator.submit("w", handles.append)))
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for _ in range(8):
            self.loop.run()
            handles[-1].resolve(len(handles))
        self.loop.run()
        self.assertEqual(sorted(f.result(0) for f in futures), list(range(1, 9)))


class FeedbackCandidateTests(unittest.TestCase):
    def setUp(self):
        self.config = packaged_config()
        self.led_event = next(name for name, rule in self.config.feedback_mappings.events.items() if rule.led)
        self.sound_event = next(event_id for event_id, sound in fc.event_sound_projection(self.config).items()
                                if sound is not None)

    def led_mapping_without(self, config, event_id):
        events = dict(config.feedback_mappings.events)
        events[event_id] = dataclasses.replace(events[event_id], led=())
        return FeedbackMappingConfig(config.feedback_mappings.schema_version, events)

    def test_unchanged_candidate_is_identical(self):
        candidate, led_changed = fc.build_candidate(self.config)
        self.assertFalse(led_changed)
        self.assertEqual(fc.signatures(candidate), fc.signatures(self.config))
        self.assertEqual(candidate.feedback_mappings.to_mapping(), self.config.feedback_mappings.to_mapping())

    def test_sound_change_keeps_led_and_signature_split(self):
        current = fc.event_sound_projection(self.config)[self.sound_event]
        wanted = dict(current, volume=0.25 if current["volume"] != 0.25 else 0.5)
        candidate, led_changed = fc.build_candidate(self.config, event_sounds={self.sound_event: wanted})
        self.assertFalse(led_changed)
        before, after = fc.signatures(self.config), fc.signatures(candidate)
        self.assertNotEqual(before["sound"], after["sound"])
        self.assertEqual(before["led"], after["led"])
        self.assertEqual(fc.event_sound_projection(candidate)[self.sound_event], wanted)

    def test_led_change_keeps_sound_and_untouched_rules(self):
        candidate, led_changed = fc.build_candidate(
            self.config, led_mapping=self.led_mapping_without(self.config, self.led_event))
        self.assertTrue(led_changed)
        before, after = fc.signatures(self.config), fc.signatures(candidate)
        self.assertEqual(before["sound"], after["sound"])
        self.assertNotEqual(before["led"], after["led"])
        self.assertEqual(candidate.feedback_mappings.events[self.led_event].led, ())
        for name, rule in self.config.feedback_mappings.events.items():
            if name != self.led_event:
                self.assertEqual(candidate.feedback_mappings.events[name], rule, name)

    def test_both_edit_orders_give_the_same_combined_result(self):
        current = fc.event_sound_projection(self.config)[self.sound_event]
        sound_edit = {self.sound_event: dict(current, volume=0.3 if current["volume"] != 0.3 else 0.4)}

        sound_first, _ = fc.build_candidate(self.config, event_sounds=sound_edit)
        # The LED editor's draft was built on the *old* config: only its LED
        # difference is merged, the fresh sound change survives.
        combined_a, _ = fc.build_candidate(sound_first, led_mapping=self.led_mapping_without(self.config,
                                                                                               self.led_event))
        led_first, _ = fc.build_candidate(self.config, led_mapping=self.led_mapping_without(self.config,
                                                                                            self.led_event))
        combined_b, _ = fc.build_candidate(led_first, event_sounds=sound_edit)
        self.assertEqual(combined_a.feedback_mappings.to_mapping(), combined_b.feedback_mappings.to_mapping())
        self.assertEqual(fc.signatures(combined_a), fc.signatures(combined_b))
        self.assertEqual(fc.event_sound_projection(combined_a)[self.sound_event], sound_edit[self.sound_event])

    def test_invalid_input_changes_nothing(self):
        original = deepcopy(self.config)
        with self.assertRaises(Exception):
            fc.build_candidate(self.config, event_sounds={"no.such.event": None})
        with self.assertRaises(Exception):
            fc.build_candidate(self.config, cue_references={"nonsense": None})
        with self.assertRaises(Exception):
            fc.build_candidate(self.config, event_sounds={self.sound_event: {"cue": "start"}})
        self.assertEqual(self.config.feedback_mappings.to_mapping(), original.feedback_mappings.to_mapping())
        self.assertEqual(self.config.feedback, original.feedback)

    def test_event_rows_are_the_38_canonical_events(self):
        rows = fc.event_rows()
        self.assertEqual(len(rows), 38)
        self.assertEqual(len({row["event_id"] for row in rows}), 38)


class ChildRunnerNamingTests(unittest.TestCase):
    """Qt page cases run in a child by dotted name: valid for CI discovery and runs by name."""

    def test_child_name_is_the_package_form_for_both_import_forms(self):
        from tests.test_settings_integration_support import ChildQtCase
        expected = "tests.test_settings_integration_page.CoreTests.test_x"
        for module in ("test_settings_integration_page", "tests.test_settings_integration_page"):
            with self.subTest(module=module):
                self.assertEqual(ChildQtCase.child_test_name(module, "CoreTests", "test_x"), expected)

    def test_ci_discovery_runs_a_child_case_successfully(self):
        """Exactly the CI form (``discover -s tests``) on one real child case."""
        import subprocess
        import sys
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        probe = ("import sys, unittest\n"
                 "suite = unittest.defaultTestLoader.discover('tests', pattern='test_settings_integration_page.py')\n"
                 "def flat(s):\n"
                 "    for t in s:\n"
                 "        yield from (flat(t) if isinstance(t, unittest.TestSuite) else [t])\n"
                 "cases = [t for t in flat(suite) if t.id().endswith('test_catalog_has_client_server_areas_every_binding_and_no_error_diagnostics')]\n"
                 "assert len(cases) == 1 and not cases[0].id().startswith('tests.'), [t.id() for t in cases]\n"
                 "result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(cases))\n"
                 "sys.exit(0 if result.wasSuccessful() and result.testsRun == 1 else 1)\n")
        child = subprocess.run([sys.executable, "-c", probe], cwd=root, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=180)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)


class QtFreeBoundaryTests(unittest.TestCase):
    """ARCH §5.2 (``core/**`` never uses the Qt bindings) for the new core package."""

    PACKAGE = "voice_stt_client.core.settings_integration"

    def test_package_text_never_names_the_qt_binding(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1] / "voice_stt_client" / "core" / "settings_integration"
        for path in sorted(root.glob("*.py")):
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("PySide" + "6", text)   # same text rule as tests.test_obs050_contracts
                self.assertNotIn("dynamic_settings", text)

    def test_every_module_imports_without_qt_or_dsw(self):
        import subprocess
        import sys
        from pathlib import Path
        modules = ["coordinator", "feedback_candidate", "host_port", "inventory", "outcomes", "values"]
        probe = ("import sys\n"
                 + "".join(f"import {self.PACKAGE}.{name}\n" for name in modules)
                 + "loaded = [m for m in sys.modules if m.split('.')[0] in ('PySide" + "6', 'dynamic_settings', 'dynamic_settings_widget')]\n"
                 + "print(loaded)\nraise SystemExit(1 if loaded else 0)\n")
        child = subprocess.run([sys.executable, "-c", probe], cwd=Path(__file__).resolve().parents[1],
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)


if __name__ == "__main__":
    unittest.main()
