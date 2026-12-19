"""AP-04C_02A: productive settings page against the real client services.

The page runs with the real ``SettingsUISession`` / ``SettingsService`` /
``V2ControlService`` on a deterministic socket and HTTP fault boundary
(``tests.test_v2_settings_ui.runtime``) and the real ``V2SettingsBridge``;
only the host port (local AppConfig apply, devices, history, AP-04A switch)
is a recorded double. Every case runs in its own offscreen child process.
"""
from __future__ import annotations

import json
import unittest

from tests.test_settings_integration_support import IN_CHILD, ChildQtCase, CoreLoop, FakeHost, accept_decision

KEY = "activation.followupTimeoutMs"
WARNING = "activation.segmentWatchdogWarningMs"
REFRESH = "activation.segmentWatchdogRefreshMs"
SECRET = "synthetic-admin-secret-4711"
SHORT_SECRET = "mi"  # occurs inside "Admin" of the 401 message
# C3 reorganizes presentation; all existing setting and action IDs stay stable.
AREAS = {"area.client": ("tab.connection", "tab.audio", "tab.general", "tab.appearance",
                         "tab.feedback", "tab.diagnostics"),
         "area.server": ("tab.session", "tab.admin")}
TABS = tuple(tab for tabs in AREAS.values() for tab in tabs)


class PageCase(ChildQtCase):
    with_core = True

    def setUp(self):
        if not IN_CHILD:
            return
        from dynamic_settings_widget import Status, WriteStatus
        from voice_stt_client.ui.settings_v2 import create_settings_page
        self.Status, self.WriteStatus = Status, WriteStatus
        self.core = CoreLoop() if self.with_core else None
        from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH
        self.host = FakeHost(AppConfig._load_single(DEFAULT_CONFIG_PATH), core=self.core)
        self.decisions = accept_decision()
        self.confirmations = []
        self.page = create_settings_page(self.host, decision_provider=self.decisions,
                                         confirm=lambda text: self.confirmations.append(text) or True)
        self.page.resize(1200, 860)
        self.page.show()
        self.page.activate()
        self.session = self.page.session
        if self.with_core:
            self.pump(lambda: self.page.lease.view is not None and self.page.coordinator.idle)
        self.settle(0.15)

    def tearDown(self):
        if not IN_CHILD:
            return
        self.page.shutdown()
        self.page.deleteLater()
        self.settle(0.05)
        if self.core is not None:
            self.core.close()

    # helpers
    def state(self, element_id):
        return self.session.state(element_id)

    def submit(self):
        report = self.page.apply()
        self.pump(lambda: report.finished, timeout=10, message="submit did not finish")
        self.settle(0.05)
        return report

    def result(self, report, element_id):
        return report.results[element_id]

    def verify_admin(self, key=SECRET):
        self.assertTrue(self.session.authenticate("admin.protected", {"key": key}))
        self.pump(lambda: self.session.auth(self._scope()).status.value in ("granted", "failed"))
        self.pump(lambda: self.page.coordinator.idle)

    def click_action(self, element_id):
        """Like a user click: the action widget asks for confirmation first."""
        self.assertTrue(self.page.navigate_to(element_id), element_id)
        self.settle(0.02)
        widgets = [w for w in self.page.findChildren(object)
                   if getattr(getattr(w, "element", None), "id", None) == element_id and hasattr(w, "_trigger")]
        self.assertTrue(widgets, element_id)
        widgets[0]._trigger()
        self.pump(lambda: not self.session.action_state(element_id).busy)
        return self.session.action_state(element_id).result

    def options(self, element_id):
        source = self.session.choices_source(self.session.element(element_id))
        found = []
        self.pump(lambda: found.append(self.session.options(source)) or found[-1] is not None,
                  message=f"choices of {element_id} not loaded")
        return found[-1]

    def _scope(self):
        element = self.session.tree.by_id["admin.protected"]
        return element.auth.scope


class StructureTests(PageCase):
    with_core = False

    def test_catalog_has_client_server_areas_every_binding_and_no_error_diagnostics(self):
        from dynamic_settings_widget import Severity
        root = self.session.tree.root
        self.assertEqual(tuple(child.id for child in root.children), tuple(AREAS))
        self.assertEqual([child.label for child in root.children], ["Client", "Server"])
        for area in root.children:
            self.assertEqual(tuple(child.id for child in area.children), AREAS[area.id])
        bindings = self.page.catalog.bindings["entries"]
        for entry_id in bindings:
            self.assertIn(entry_id, self.session.tree.by_id, entry_id)
        exact = "exact_int" in self.page.registry.widgets
        for facet in ("session", "admin"):
            for key in (WARNING, "wakeWord.cooldownMs", "wakeWord.preRollMs"):
                element = self.session.tree.by_id[f"{facet}.{key}"]
                self.assertEqual(element.widget, "exact_int" if exact else "server_slider_spin")
                self.assertEqual(element.datatype, "int" if exact else "float")
            self.assertEqual(self.session.tree.by_id[f"{facet}.{KEY}"].widget, "server_slider_spin")
        self.assertFalse([d for d in self.page.catalog.loaded.diagnostics if d.severity is Severity.ERROR])
        # Domain facts live in the catalog, the layout only places IDs.
        layout = json.loads(self.page.catalog.loaded and (
            __import__("voice_stt_client.ui.settings_v2.catalog", fromlist=["LAYOUT_PATH"]).LAYOUT_PATH
        ).read_text(encoding="utf-8"))
        text = json.dumps(layout)
        for forbidden in ('"default"', '"min"', '"max"', '"choices"', '"datatype"'):
            self.assertNotIn(forbidden, text)

    def test_c3_places_daily_settings_above_collapsed_details(self):
        tree = self.session.tree
        self.assertEqual([node.label for node in tree.by_id["area.client"].children],
                         ["Verbindung", "Mikrofon & Hotkeys", "Text & Verlauf", "Overlay",
                          "Signaltöne & LED", "Diagnose"])
        self.assertEqual([node.id for node in tree.by_id["tab.session"].children],
                         ["session.timing", "session.wake"])
        for below, abroad in (
            ("local.audio.sample_rate", "audio.mic.details"),
            ("action.history_clear", "history.details"),
            ("local.v2_overlay.appearance.font_size_pt", "appearance.overlay_font"),
            ("session.activation.segmentWatchdogWarningMs", "session.timing.safety"),
            ("session.wakeWord.cooldownMs", "session.wake.details"),
        ):
            with self.subTest(below=below):
                self.assertIn(abroad, [e.id for e in tree.by_id[below].ancestors()])
                self.assertFalse(self.page.panel.view._containers[abroad].is_expanded())
                self.assertTrue(self.page.navigate_to(below), below)
                self.assertTrue(self.page.panel.view._containers[abroad].is_expanded())
        for element, scope in (
            ("local.v2_overlay.show_realtime_text", "area.client"),
            ("session.recorder.language", "tab.session"),
            ("profile.wake_word", "session.wake"),
            ("admin.activation.followupTimeoutMs", "admin.protected"),
            ("admin.models.realtime", "admin.protected"),
        ):
            self.assertIn(scope, [e.id for e in tree.by_id[element].ancestors()])

    def test_choice_lists_come_from_the_value_authority(self):
        for element in self.session.tree.walk():
            if element.choices_from is not None and element.bind is not None:
                self.assertEqual(element.choices_from.adapter, element.bind.adapter, element.id)

    def test_every_tab_can_be_navigated_and_renders(self):
        for tab in TABS:
            self.assertTrue(self.page.navigate_to(tab), tab)
            self.settle(0.02)

    def test_without_core_profile_and_admin_are_unavailable_and_local_stays_usable(self):
        self.pump(lambda: self.state("control.primary_key").status is self.Status.UNAVAILABLE)
        # Status and message arrive on separate bindings; await both (R04:
        # seen once as "Wird geladen" under full-suite load).
        self.pump(lambda: "nicht" in self.state("control.primary_key").message)
        self.assertIn("nicht", self.state("control.primary_key").message)
        self.assertIs(self.state("admin.activation.followupTimeoutMs").status, self.Status.UNAVAILABLE)
        self.assertIs(self.state("local.v2_overlay.appearance.panel_opacity").status, self.Status.CLEAN)
        self.assertTrue(self.session.edit("local.v2_overlay.appearance.panel_opacity", 0.5))
        report = self.submit()
        self.assertIs(self.result(report, "local.v2_overlay.appearance.panel_opacity").status, self.WriteStatus.APPLIED)
        self.assertEqual(self.host.config.v2_overlay.appearance["panel_opacity"], 0.5)

    def test_local_apply_failure_and_refusal_are_never_applied(self):
        original = self.host.config.v2_overlay.appearance["panel_opacity"]
        self.host.apply_mode = "fail"
        self.session.edit("local.v2_overlay.appearance.panel_opacity", 0.4)
        report = self.submit()
        self.assertIs(self.result(report, "local.v2_overlay.appearance.panel_opacity").status, self.WriteStatus.REJECTED)
        self.assertEqual(self.host.config.v2_overlay.appearance["panel_opacity"], original)
        self.assertTrue(self.session.dirty, "the draft survives a failed apply")
        self.host.apply_mode = "refuse"
        report = self.submit()
        self.assertIs(self.result(report, "local.v2_overlay.appearance.panel_opacity").status, self.WriteStatus.FAILED)
        self.assertEqual(self.host.config.v2_overlay.appearance["panel_opacity"], original)

    def test_overlay_optional_color_round_trips_to_automatic(self):
        key = "local.v2_overlay.appearance.panel_color"
        self.assertIsNone(self.state(key).display)
        self.assertTrue(self.session.edit(key, "#AABBCC"))
        self.assertIs(self.result(self.submit(), key).status, self.WriteStatus.APPLIED)
        self.assertEqual(self.host.config.v2_overlay.appearance["panel_color"], "#AABBCC")
        self.assertTrue(self.session.edit(key, None))
        self.assertIs(self.result(self.submit(), key).status, self.WriteStatus.APPLIED)
        self.assertIsNone(self.host.config.v2_overlay.appearance["panel_color"])

    def test_restart_policy_is_pending_not_applied(self):
        from voice_stt_client.core.settings_metadata import ApplyPolicy
        from voice_stt_client.core.settings_integration.inventory import local_definitions
        restart = next(d for d in local_definitions() if d.apply_policy is ApplyPolicy.APP_RESTART
                       and d.setting_type.value == "boolean")
        entry_id = "local." + restart.path
        current = self.state(entry_id).display
        self.session.edit(entry_id, not current)
        report = self.submit()
        self.assertIs(self.result(report, entry_id).status, self.WriteStatus.PENDING)
        self.assertIs(self.state(entry_id).status, self.Status.PENDING)

    def test_audio_device_choices_come_from_the_host_list(self):
        options = self.options("local.audio.device")
        self.assertEqual([o.value for o in options][:1], ["system-default"])
        self.assertIn("1", [o.value for o in options])
        self.assertIn("4", [o.value for o in options])

    def test_lifecycle_drafts_survive_deactivate_and_close_asks(self):
        self.session.edit("local.v2_overlay.appearance.panel_opacity", 0.33)
        self.page.deactivate()
        self.page.activate()
        self.assertTrue(self.page.is_dirty())
        self.assertTrue(self.page.request_close())
        self.assertTrue(self.confirmations)
        self.assertFalse(self.page.is_dirty())

    def test_shutdown_rejects_late_work_and_held_apply_is_unclear(self):
        from voice_stt_client.core.settings_integration.coordinator import NotExecuted, OutcomeUnclear
        self.host.apply_mode = "hold"
        self.session.edit("local.v2_overlay.appearance.panel_opacity", 0.2)
        self.page.apply()
        self.pump(lambda: self.host.held)
        running = self.page.coordinator._running.future
        queued = self.page.coordinator.submit("late", lambda completion: None)
        self.page.shutdown()
        self.settle(0.1)
        # The running apply may have reached the application: unclear, never success.
        self.assertIsInstance(running.exception(0), OutcomeUnclear)
        self.assertIsInstance(queued.exception(0), NotExecuted)
        self.assertEqual(self.page.coordinator.submit("after", lambda c: None).exception(0).code,
                         "coordinator_closed")
        # A late host completion after shutdown is harmless (no refresh, no crash).
        self.host.release(True)
        self.settle(0.05)

    def test_feedback_sound_and_led_in_both_orders(self):
        from voice_stt_client.core.settings_integration import feedback_candidate as fc
        projection = json.loads(self.state("feedback.event_sounds").display)
        event_id = next(k for k, v in projection.items() if v is not None)
        projection[event_id] = dict(projection[event_id], volume=0.35)
        led = json.loads(self.state("feedback.led_rules").display)
        led_event = next(iter(led))
        led_draft = dict(led)
        led_draft.pop(led_event)
        # Both drafts started on the same revision; both are applied together.
        self.session.edit("feedback.event_sounds", json.dumps(projection, sort_keys=True))
        self.session.edit("feedback.led_rules", json.dumps(led_draft, sort_keys=True))
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        config = self.host.config
        self.assertEqual(fc.event_sound_projection(config)[event_id]["volume"], 0.35)
        self.assertEqual(config.feedback_mappings.events[led_event].led, ())

    def test_stale_feedback_draft_conflicts_instead_of_overwriting(self):
        from voice_stt_client.core.settings_integration import feedback_candidate as fc
        projection = json.loads(self.state("feedback.event_sounds").display)
        event_id = next(k for k, v in projection.items() if v is not None)
        projection[event_id] = dict(projection[event_id], volume=0.15)
        self.session.edit("feedback.event_sounds", json.dumps(projection, sort_keys=True))
        # Another path changes the sound part meanwhile (e.g. a cue file).
        changed, _ = fc.build_candidate(self.host.config, sounds_enabled=not self.host.config.feedback.sounds_enabled)
        self.host.config = changed
        self.page._refresh_config()
        self.settle(0.05)
        report = self.submit()
        self.assertIs(self.result(report, "feedback.event_sounds").status, self.WriteStatus.CONFLICT)
        self.assertNotEqual(fc.event_sound_projection(self.host.config)[event_id]["volume"], 0.15)

    def test_connection_is_explicit_and_reports_the_probe(self):
        from voice_stt_client.core.v2_server_switch import ServerProbeResult
        self.session.edit("connection.target", {"address": "wss://other.example.test", "endpoint": "/ws/v2"})
        report = self.submit()
        self.assertNotIn("connection.target", report.results)
        self.assertEqual([c for c in self.host.calls if c[0] == "switch_server"], [])
        self.host.probe_result = ServerProbeResult(False, "unreachable", error="http_unavailable")
        results = []
        self.assertTrue(self.session.run_element_action("connection.target", "test",
                                                        {**self.state("connection.target").display,
                                                         "url": "wss://untrusted.invalid/ws/v2"},
                                                        results.append))
        self.pump(lambda: results)
        self.assertFalse(results[0].ok)
        self.assertEqual(self.host.calls[-1][:3], ("test_server_candidate", "wss://other.example.test", "/ws/v2"))

    def test_actions_history_logs_and_diagnostics(self):
        from types import SimpleNamespace
        logs = []
        self.page.logs_requested.connect(lambda: logs.append(True))
        self.assertTrue(self.session.trigger("action.show_logs"))
        self.assertEqual(logs, [True])
        for action in ("action.led_reconnect", "action.clear_diagnostics", "action.mic_test", "action.history_clear"):
            result = self.click_action(action)
            self.assertTrue(result is not None and result.ok, action)
        names = [c[0] for c in self.host.calls]
        for expected in ("reconnect_led_device", "clear_diagnostics", "microphone_test", "clear_history"):
            self.assertIn(expected, names)
        self.assertTrue(any("Verlauf" in text or "löschen" in text for text in self.confirmations))
        self.host.history_entries = [SimpleNamespace(id="e1", text="hallo", timestamp="t", attempts=())]
        self.page.history.refresh_history()
        self.pump(lambda: self.page.history.history_entries)


class CoreTests(PageCase):
    def test_fresh_page_has_no_invalid_or_unavailable_values(self):
        # AP-FINAL-DELIVERY: the admin model facet is read via the admin-only
        # GET /api/models; before the shared admin gate is open it has no server
        # value and must show exactly "locked/unavailable" (fail closed), read-only.
        locked_models = {"admin.models.final", "admin.models.realtime_shared", "admin.models.realtime",
                         *(f"admin.models.lifecycle.{name}" for name in
                           ("automaticUnloadEnabled", "idleTimeoutSeconds", "memoryPolicyEnabled",
                            "allowTwoMediumModels"))}
        # This fixture implements the legacy server contract without Config setup fields.
        language = "session.recorder.language"
        self.assertEqual(self.state(language).status, self.Status.UNAVAILABLE)
        self.assertFalse(self.session.access(language).editable)
        bad, locked = [], set()
        for element in self.session.tree.walk():
            if element.bind is None or element.id == language:
                continue
            status = self.state(element.id).status
            if element.id in locked_models:
                locked.add(element.id)
                self.assertEqual(status, self.Status.UNAVAILABLE, element.id)
                self.assertIn("Gesperrt", self.state(element.id).message, element.id)
                self.assertFalse(self.session.access(element.id).editable, element.id)
                continue
            if status in (self.Status.INVALID, self.Status.UNAVAILABLE, self.Status.LOADING):
                bad.append((element.id, status.name, self.state(element.id).message))
        self.assertEqual(bad, [])
        self.assertEqual(locked, locked_models)
        self.assertFalse(self.session.dirty)

    def test_session_values_are_seconds_and_apply_is_exact_ms(self):
        state = self.state("session." + KEY)
        self.assertEqual(state.display, 4.0)  # profile wish 4000 ms
        self.session.edit("session." + KEY, 5.7)
        report = self.submit()
        self.assertIn(self.result(report, "session." + KEY).status,
                      (self.WriteStatus.APPLIED, self.WriteStatus.PENDING))
        self.assertEqual(self.core.saved[-1]["desired_settings"][KEY], 5700)

    def test_non_exact_seconds_are_rejected_before_anything_is_saved(self):
        self.session.edit("session." + KEY, 5.7004)
        report = self.submit()
        self.assertTrue(report.invalid or report.failed, report.summary())
        self.assertEqual(self.core.saved, [])

    def test_less_than_uses_the_shared_candidate(self):
        # warning >= refresh is rejected as a whole; nothing is saved.
        refresh = self.state("session." + REFRESH).display
        warning_id = "session." + WARNING
        native_ms = self.session.tree.by_id[warning_id].datatype == "int"
        self.session.edit(warning_id, round(refresh * 1000) if native_ms else refresh)
        report = self.submit()
        self.assertFalse(report.ok)
        self.assertEqual(self.core.saved, [])
        # Lowering warning and raising refresh *together* is fine.
        self.session.discard_all()
        self.session.edit(warning_id, 40000 if native_ms else 40.0)
        self.session.edit("session." + REFRESH, 200.0)
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(self.core.saved[-1]["desired_settings"][WARNING], 40000)
        self.assertEqual(self.core.saved[-1]["desired_settings"][REFRESH], 200000)

    def test_triggerless_and_duplicate_hotkeys_are_rejected(self):
        self.session.edit("profile.manual", False)
        self.session.edit("profile.wake_word", False)
        report = self.submit()
        self.assertFalse(report.ok)
        self.assertEqual(self.core.saved, [])
        self.session.discard_all()
        primary = self.state("control.primary_key").display
        self.session.edit("control.secondary_key", primary)
        report = self.submit()
        self.assertFalse(report.ok)
        self.assertEqual(self.core.saved, [])

    def test_hotkey_change_is_saved_through_the_profile(self):
        self.session.edit("control.secondary_key", "Ctrl+F8")
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(self.core.saved[-1]["controls"]["secondary_key"], "Ctrl+F8")

    def test_suppression_is_read_only_runtime_authority(self):
        self.assertFalse(self.session.access("session.runtimeSuppression.manual").editable)

    def test_admin_is_locked_until_verified_and_secret_never_leaks(self):
        self.assertFalse(self.page.admin_granted())
        self.assertFalse(self.session.access("admin." + KEY).editable)
        self.verify_admin()
        self.assertTrue(self.page.admin_granted())
        self.assertTrue(self.session.access("admin." + KEY).editable)
        self.session.edit("admin." + KEY, 5.5)
        report = self.submit()
        self.assertIn(self.result(report, "admin." + KEY).status,
                      (self.WriteStatus.APPLIED, self.WriteStatus.PENDING))
        server = {x["key"]: x["requestedValue"] for x in self.core.http.server["settings"]}
        self.assertEqual(server[KEY], 5500)
        dump = repr([(e.kind, e.target, e.message, e.data) for e in self.session.log_events]) \
            if hasattr(self.session, "log_events") else ""
        for text in (dump, repr(self.session.values()), repr(self.page.lease.view),
                     repr(self.core.http.calls), repr(self.host.config)):
            self.assertNotIn(SECRET, text)

    def test_wrong_key_stays_locked_with_message(self):
        self.core.http.patch_status = 401
        self.verify_admin("synthetic-wrong")
        self.assertFalse(self.page.admin_granted())
        self.assertIn("401", self.session.auth(self._scope()).message)

    def test_short_secret_echo_is_withheld_not_leaked(self):
        # "mi" occurs inside "Admin" of the 401 text: DSW withholds the whole
        # message instead of showing it (no partial echo of a short secret).
        self.core.http.patch_status = 401
        self.verify_admin(SHORT_SECRET)
        self.assertFalse(self.page.admin_granted())
        state = self.session.auth(self._scope())
        self.assertEqual(state.status.value, "failed")
        self.assertIn("ausgeblendet", state.message)
        self.assertNotIn("Admin-Key fehlt", state.message)

    def test_remember_and_explicit_delete_of_the_saved_key(self):
        self.session.edit("admin.remember_key", True)
        self.pump(lambda: self.page.admin._remember and self.state("admin.remember_key").status is self.Status.CLEAN)
        self.verify_admin()
        self.pump(lambda: self.page.lease.view.credential_saved)
        self.assertEqual(list(self.core.backend.values.values()), [SECRET])
        # Locking or a revoke never deletes the saved key.
        self.session.lock(self._scope())
        self.pump(lambda: self.page.coordinator.idle)
        self.assertEqual(list(self.core.backend.values.values()), [SECRET])
        # Use the saved key: unlocked again without typing it.
        self.assertTrue(self.session.trigger("action.admin_use_saved_key"))
        self.pump(lambda: self.page.admin_granted())
        # Only the explicit, confirmed action deletes it.
        result = self.click_action("action.admin_delete_saved_key")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.core.backend.values, {})
        self.assertTrue(self.confirmations)

    def test_server_conflict_is_reported_not_overwritten(self):
        self.verify_admin()
        self.session.edit("admin." + KEY, 6.0)
        self.core.http.patch_status = 409
        report = self.submit()
        self.assertIn(self.result(report, "admin." + KEY).status,
                      (self.WriteStatus.CONFLICT, self.WriteStatus.DENIED, self.WriteStatus.REJECTED))
        server = {x["key"]: x["requestedValue"] for x in self.core.http.server["settings"]}
        self.assertNotEqual(server[KEY], 6000)

    def test_unknown_patch_outcome_is_unknown_and_reread(self):
        self.verify_admin()
        self.session.edit("admin." + KEY, 6.5)
        self.core.http.unknown_after_apply = True
        report = self.submit()
        self.assertIn(self.result(report, "admin." + KEY).status,
                      (self.WriteStatus.UNKNOWN, self.WriteStatus.APPLIED, self.WriteStatus.PENDING))
        self.assertIsNot(self.result(report, "admin." + KEY).status, self.WriteStatus.REJECTED)

    def test_wake_word_selection_choices_come_from_the_catalog(self):
        options = self.options("session.wakeWord.selection")
        self.assertTrue({"hey_jarvis", "alexa"} <= {o.value for o in options})
        self.session.edit("profile.wake_word", True)
        self.session.edit("session.wakeWord.selection", ["alexa"])
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(self.core.saved[-1]["wake_word_ids"], ["alexa"])

    def refresh_view(self):
        future = self.page.lease.request("inspect")
        self.pump(future.done)
        self.pump(lambda: self.page.coordinator.idle)

    def wake_candidate(self):
        self.session.edit("profile.wake_word", True)
        self.session.edit("session.wakeWord.selection", ["alexa"])

    def test_open_dictation_needs_a_decision_and_no_decision_changes_nothing(self):
        activation = self.core.open_activation()
        self.refresh_view()
        self.assertEqual(self.page.lease.view.context.activation_id, activation)
        self.decisions.answer = None   # dialog closed without a choice
        self.wake_candidate()
        report = self.submit()
        self.assertEqual(len(self.decisions.calls), 1)
        self.assertEqual(self.decisions.calls[0].activation_id, activation)
        self.assertIs(self.result(report, "profile.wake_word").status, self.WriteStatus.REJECTED)
        self.assertIn("keine Entscheidung", self.result(report, "profile.wake_word").message)
        self.assertEqual(self.core.saved, [])
        self.assertTrue(self.session.dirty, "the draft survives")

    def test_defer_keeps_the_dictation_and_saves_for_later(self):
        from voice_stt_client.core.settings_ui_service import ApplyChoice
        self.core.open_activation()
        self.refresh_view()
        self.decisions.answer = (ApplyChoice.DEFER, "wait")
        self.wake_candidate()
        report = self.submit()
        self.assertEqual(len(self.decisions.calls), 1)
        self.assertTrue(report.ok, report.summary())
        self.assertTrue(self.core.saved)
        self.assertTrue(self.core.saved[-1]["wake_word"])
        # Not connected with wake word yet: honestly pending, not applied.
        self.assertIs(self.result(report, "profile.wake_word").status, self.WriteStatus.PENDING)

    def test_profile_persistence_failure_is_rejected_and_nothing_adopted(self):
        self.core.persist_fails = True
        self.session.edit("control.secondary_key", "Ctrl+F8")
        report = self.submit()
        result = self.result(report, "control.secondary_key")
        self.assertIs(result.status, self.WriteStatus.REJECTED)
        self.assertIn("nicht gespeichert", result.message)
        self.assertNotEqual(self.page.lease.view.profile["controls"]["secondary_key"], "Ctrl+F8")

    def test_lease_ended_by_the_core_is_rebuilt_without_old_rights(self):
        self.verify_admin()
        self.assertTrue(self.page.admin_granted())
        leases = len(self.core.leases)
        # The runtime invalidates leases on a switch started elsewhere.
        self.core.call(lambda: [lease.invalidate() for lease in self.core.leases])
        self.page.lease.request("inspect")
        self.pump(lambda: len(self.core.leases) > leases and self.page.coordinator.idle, timeout=10)
        self.pump(lambda: self.page.lease.available)
        self.assertFalse(self.page.admin_granted())
        self.assertFalse(self.page.lease.view.admin_verified)
        self.assertIs(self.state("session." + KEY).status, self.Status.CLEAN)

    def test_origin_change_revokes_admin(self):
        from dataclasses import replace
        self.verify_admin()
        self.assertTrue(self.page.admin_granted())
        view = self.page.lease.view
        self.page._on_view(replace(view, origin="https://other.example.test", admin_verified=False))
        self.settle(0.1)
        self.assertFalse(self.page.admin_granted())


if __name__ == "__main__":
    unittest.main()
