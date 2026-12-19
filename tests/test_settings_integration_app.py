"""The real V2 main window and settings page with isolated I/O boundaries.

The production composition of AP-04A tests (``tests.test_v2_server_switch``)
is reused unchanged: V2Runtime with transport, mirror, settings, media,
controls and results; only network, audio device, Win32 injection and the
credential vault are fakes. The page talks to the application exclusively
through ``V2ApplicationHostPort`` in the production MainWindow.
Every case runs in its own offscreen child process; files live in a temp
folder, the real Windows Credential Manager is never touched.
"""
from __future__ import annotations

from copy import deepcopy
import tempfile
import unittest
from unittest.mock import patch

from tests.test_settings_integration_support import IN_CHILD, ChildQtCase, accept_decision


class AppHostCase(ChildQtCase):
    open_before_start = False
    layered_config = False

    def setUp(self):
        if not IN_CHILD:
            return
        from dynamic_settings_widget import Status, WriteStatus
        from voice_stt_client.core.credential_store import CredentialStore
        from voice_stt_client.core.v2_runtime import V2Runtime
        from voice_stt_client.ui.settings_v2 import SettingsPage
        from voice_stt_client.ui.v2_application import V2DesktopApplication
        from voice_stt_client.ui.v2_core_bridge import V2CoreBridge
        from tests.test_text_injector import MockInjectionBackend
        from tests.test_ui_application import FakeGuard, FakeHotkeyBackend, FakeLedFeedback
        from tests.test_v2_runtime_integration import Stream, config_in, devices
        from tests.test_v2_server_switch import FakeVault, World

        self.Status, self.WriteStatus = Status, WriteStatus
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.vault = FakeVault()
        for target, kwargs in (
                ("sounddevice.query_devices", dict(side_effect=devices)),
                ("sounddevice.check_input_settings", {}), ("sounddevice.InputStream", dict(new=Stream)),
                ("voice_stt_client.core.settings_ui_service.CredentialStore",
                 dict(new=lambda backend=None: CredentialStore(self.vault)))):
            active = patch(target, **kwargs)
            active.start()
            self.addCleanup(active.stop)
        self.world = World()
        config = config_in(self.folder.name)
        if self.layered_config:
            from voice_stt_client.core.config import AppConfig
            config.save(config._config_source_path)
            config = AppConfig.load(config._config_source_path, environ={})
        self.runtime = None
        self.injection_backend = MockInjectionBackend()

        def factory(cfg):
            self.runtime = V2Runtime(cfg, connector=self.world.connector, http=self.world.http_factory(cfg.server.url),
                                     http_factory=self.world.http_factory, backend=self.injection_backend,
                                     switch_timeout=5)
            return self.runtime

        self.bridge = V2CoreBridge(config, runtime_factory=factory)
        from tests.test_v2_main_window import FakeManager
        self.manager = FakeManager()
        self.desktop = V2DesktopApplication(self.qapp, config, FakeGuard(), bridge=self.bridge,
                                            hotkey_backend=FakeHotkeyBackend(), led_feedback=FakeLedFeedback(),
                                            observability_manager=self.manager)
        self.host = self.desktop.settings_host
        self.page = self.desktop.settings_page
        self.assertIsInstance(self.page, SettingsPage)
        self.assertFalse(self.page._started)
        if self.open_before_start:
            self.desktop.show_settings()
            self.pump(lambda: self.page.coordinator.idle)
            self.assertIsNone(self.page.lease.view)
        self.assertTrue(self.desktop.start())
        self.pump(lambda: self.desktop._runtime_ready and self.runtime.media._gate, timeout=15)
        self.decisions = accept_decision()
        self.page.decisions = self.decisions
        self.page._confirm = lambda text: True
        self.desktop.show_settings()
        self.session = self.page.session
        self.pump(lambda: self.page.lease.view is not None and self.page.coordinator.idle, timeout=15)
        self.settle(0.2)

    def tearDown(self):
        if not IN_CHILD:
            return
        self.desktop.shutdown()
        self.settle(0.1)

    def submit(self):
        report = self.page.apply()
        self.pump(lambda: report.finished, timeout=20, message="submit did not finish")
        self.settle(0.05)
        return report

    def path(self):
        return self.desktop.config._config_source_path


class F1LocalHostTests(AppHostCase):
    layered_config = True

    def test_shared_contract_commits_and_resets_through_the_runtime(self):
        from voice_stt_client.core.config import AppConfig
        from voice_stt_client.core.settings_contract import Operation as Op

        config = self.host.local_config
        address = "text_injection.append_space"
        initial = config.read(Op.INFO, address)
        self.assertIs(initial.value.effective, False)
        results = []
        config.mutate(Op.SET, key=address, value=True, base_revision=initial.revision, done=results.append)
        self.pump(lambda: len(results) == 1)
        self.assertTrue(results[-1].success, results[-1])
        self.assertTrue(AppConfig.load(self.path(), environ={}).text_injection.append_space)
        config.mutate(Op.RESET, key=address, base_revision=results[-1].revision, done=results.append)
        self.pump(lambda: len(results) == 2)
        self.assertTrue(results[-1].success, results[-1])
        self.assertTrue(results[-1].value.effective)
        self.assertEqual(self.runtime.config.setting_source("text_injection", "append_space"), "packaged")

class AppHostTests(AppHostCase):
    def test_local_apply_uses_the_established_transaction_and_persists(self):
        from voice_stt_client.core.config import AppConfig
        wanted = not self.desktop.config.v2_overlay.visible
        self.session.edit("local.v2_overlay.visible", wanted)
        report = self.submit()
        self.assertIs(report.results["local.v2_overlay.visible"].status, self.WriteStatus.APPLIED, report.summary())
        self.assertEqual(self.desktop.config.v2_overlay.visible, wanted)
        self.assertEqual(AppConfig.load(self.path()).v2_overlay.visible, wanted)
        self.assertIs(self.session.state("local.v2_overlay.visible").status, self.Status.CLEAN)

    def test_busy_local_transaction_is_not_executed(self):
        original = self.desktop.config.v2_overlay.appearance["panel_opacity"]
        self.desktop._pending_config = object()   # another local apply holds the slot
        try:
            self.session.edit("local.v2_overlay.appearance.panel_opacity", 0.42)
            report = self.submit()
        finally:
            self.desktop._pending_config = None
        result = report.results["local.v2_overlay.appearance.panel_opacity"]
        self.assertIs(result.status, self.WriteStatus.FAILED)
        self.assertIn("noch angewendet", result.message)
        self.assertEqual(self.desktop.config.v2_overlay.appearance["panel_opacity"], original)

    def test_profile_apply_reaches_the_runtime_and_the_config_file(self):
        from voice_stt_client.core.config import AppConfig
        self.session.edit("control.secondary_key", "Ctrl+Shift+F11")
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(self.runtime.settings.profile.controls["secondary_key"], "Ctrl+Shift+F11")
        self.assertEqual(AppConfig.load(self.path()).v2_profile["controls"]["secondary_key"], "Ctrl+Shift+F11")

    def test_overlay_expand_hotkey_registers_and_recovers_from_os_collision(self):
        from voice_stt_client.core.config import AppConfig
        key = "control.overlay_expand_key"
        self.assertIsNone(self.session.state(key).display)
        self.assertTrue(self.session.edit(key, "Ctrl+Shift+F11"))
        self.assertTrue(self.submit().ok)
        self.assertEqual(AppConfig.load(self.path()).v2_profile["controls"]["overlay_expand_key"], "Ctrl+Shift+F11")
        current = self.desktop.hotkeys.role_ids["overlay_expand"]
        backend = self.desktop.hotkeys._backend
        register = backend.register

        def refuse_f12(hwnd, hotkey_id, modifiers, virtual_key):
            if virtual_key == 0x7B:
                raise OSError(1409, "synthetic occupied chord")
            register(hwnd, hotkey_id, modifiers, virtual_key)

        with patch.object(backend, "register", side_effect=refuse_f12):
            self.assertTrue(self.session.edit(key, "Ctrl+Shift+F12"))
            self.assertFalse(self.submit().ok)
        self.assertEqual(self.desktop.hotkeys.role_ids["overlay_expand"], current)
        self.assertEqual(self.runtime.controls.config.overlay_expand_key, "Ctrl+Shift+F11")
        self.assertEqual(AppConfig.load(self.path()).v2_profile["controls"]["overlay_expand_key"], "Ctrl+Shift+F11")
        self.assertTrue(self.desktop.hotkeys.dispatch_hotkey_id(current))
        self.assertTrue(self.desktop.overlay.widget.is_expanded())
        self.pump(lambda: self.desktop.config.v2_overlay.expanded)

    def test_audio_devices_come_from_the_real_bridge(self):
        source = self.session.choices_source(self.session.element("local.audio.device"))
        found = []
        self.pump(lambda: found.append(self.session.options(source)) or (found[-1] and len(found[-1]) > 1))
        self.assertIn("synthetic PCM", [o.label for o in found[-1]])

    def test_probe_then_explicit_switch_rebuilds_the_lease_on_the_new_origin(self):
        from tests.test_v2_server_switch import ORIGIN_A, ORIGIN_B, URL_B
        from dynamic_settings_widget.widgets import ServerConnectionEditor
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QComboBox, QLineEdit, QPushButton
        from voice_stt_client.core.config import AppConfig

        self.assertEqual(self.page.lease.view.origin, ORIGIN_A)
        self.assertTrue(self.page.navigate_to("connection.target"))
        self.pump(lambda: self.page.findChild(ServerConnectionEditor) is not None)
        editor = self.page.findChild(ServerConnectionEditor)
        address = editor.findChild(QLineEdit)
        endpoint = editor.findChild(QComboBox)
        test = next(button for button in editor.findChildren(QPushButton) if button.text() == "Testen")
        apply = next(button for button in editor.findChildren(QPushButton) if button.text().startswith("Übernehmen"))

        def edit(text):
            address.selectAll()
            QTest.keyClicks(address, text)

        original = self.desktop.config.server.url
        generation = self.runtime.session.generation
        edit("https://unsupported.test")
        self.assertFalse(test.isEnabled())
        edit("wss://unreachable.voice-stt.test")
        QTest.mouseClick(test, Qt.MouseButton.LeftButton)
        self.pump(lambda: not editor._busy, timeout=8)
        self.assertIn("Server nicht erreichbar", editor._result.text())
        self.assertEqual(endpoint.currentData(), "/ws/v2")
        target = {"address": "wss://b.voice-stt.test:8443", "endpoint": "/ws/v2"}
        edit(target["address"])
        QTest.mouseClick(test, Qt.MouseButton.LeftButton)
        self.pump(lambda: "Server erreichbar und kompatibel" in editor._result.text(), timeout=8)
        self.assertEqual(self.desktop.config.server.url, original)
        self.assertEqual(self.runtime.session.generation, generation)
        self.assertFalse(self.path().exists())
        QTest.mouseClick(apply, Qt.MouseButton.LeftButton)
        self.pump(lambda: self.desktop.config.server.url == URL_B, timeout=20)
        self.pump(lambda: self.page.lease.view is not None and self.page.lease.view.origin == ORIGIN_B, timeout=20)
        self.pump(lambda: self.session.state("connection.target").status is self.Status.CLEAN, timeout=10)
        self.assertEqual(self.session.state("connection.target").display, target)
        self.assertEqual(AppConfig.load(self.path()).server.url, URL_B)

    def test_connection_editor_marks_a_delayed_result_and_presents_real_diagnoses(self):
        from dynamic_settings_widget.widgets import ServerConnectionEditor
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLineEdit, QPushButton
        from voice_stt_client.core.settings_service import SettingsError

        self.page.navigate_to("connection.target")
        self.pump(lambda: self.page.findChild(ServerConnectionEditor) is not None)
        editor = self.page.findChild(ServerConnectionEditor)
        address = editor.findChild(QLineEdit)
        test = next(button for button in editor.findChildren(QPushButton) if button.text() == "Testen")

        def edit(text):
            address.selectAll()
            QTest.keyClicks(address, text)

        edit("wss://b.voice-stt.test:8443")
        self.world.b.http.delay = 0.3
        QTest.mouseClick(test, Qt.MouseButton.LeftButton)
        edit("wss://different.voice-stt.test")
        self.pump(lambda: not editor._busy)
        self.assertIn("Ergebnis gilt für vorherige Eingabe", editor._result.text())
        self.world.b.http.delay = 0
        edit("wss://b.voice-stt.test:8443")
        with patch.object(self.world.b.http, "request", side_effect=SettingsError("http_tls_verification_failed")):
            QTest.mouseClick(test, Qt.MouseButton.LeftButton)
            self.pump(lambda: not editor._busy)
            self.assertIn("Serverzertifikat ungültig", editor._result.text())
        self.world.b.http.info["protocolVersion"] = 1
        QTest.mouseClick(test, Qt.MouseButton.LeftButton)
        self.pump(lambda: not editor._busy)
        self.assertIn("Protokoll inkompatibel", editor._result.text())
        self.assertEqual(address.text(), "wss://b.voice-stt.test:8443")
        self.assertTrue(self.desktop._runtime_ready)

    def test_settings_lease_is_bound_to_the_real_runtime(self):
        view = self.page.lease.view
        self.assertTrue(view.schema)
        self.assertIsNotNone(view.settings)
        self.assertEqual(self.session.state("session.activation.followupTimeoutMs").status, self.Status.CLEAN)


class ProductiveHooksTests(AppHostCase):
    """Exercise the production hooks in their composed window."""

    def test_public_apply_hook_and_completion_signal_are_used(self):
        from voice_stt_client.core.config import AppConfig
        self.assertEqual(self.host.capabilities.missing, ())
        wanted = not self.desktop.config.v2_overlay.visible
        self.session.edit("local.v2_overlay.visible", wanted)
        report = self.submit()
        self.assertIs(report.results["local.v2_overlay.visible"].status, self.WriteStatus.APPLIED, report.summary())
        self.assertEqual(AppConfig.load(self.path()).v2_overlay.visible, wanted)

    def test_diagnostics_result_text_reaches_the_page(self):
        result = []
        with patch.object(self.manager, "clear_history", return_value=3):
            self.assertTrue(self.host.clear_diagnostics(lambda ok, text: result.append((ok, text))))
            self.pump(lambda: result)
        self.assertEqual(result, [(True, "3 Diagnoseeinträge gelöscht.")])

    def test_microphone_error_arrives_via_timer_with_a_safe_message(self):
        outcome = []
        with patch("sounddevice.rec", side_effect=RuntimeError("private driver details")):
            self.host._record_microphone(None, 16000, outcome.append)
            self.assertEqual(outcome, [])
            self.pump(lambda: outcome)
        self.assertFalse(outcome[0].ok)
        self.assertIn("RuntimeError", outcome[0].message)
        self.assertNotIn("private driver details", outcome[0].message)

    def test_microphone_does_not_start_during_production_capture(self):
        outcome = []
        with patch("sounddevice.rec") as record:
            self.assertTrue(self.host.microphone_test(None, 16000, outcome.append))
            self.pump(lambda: outcome)
            record.assert_not_called()
        self.assertFalse(outcome[0].ok)
        self.assertIn("vom Client verwendet", outcome[0].message)

    def test_close_confirmation_and_log_navigation(self):
        from voice_stt_client.ui.main_window import MainPage
        window = self.desktop.main_window
        self.session.edit("local.v2_overlay.appearance.panel_opacity", 0.42)
        self.assertTrue(self.page.is_dirty())
        self.page._confirm = lambda text: False
        self.page.logs_requested.emit()
        self.assertEqual(window.current_page, MainPage.LOGS)
        self.assertTrue(self.page.is_dirty())
        self.assertTrue(self.desktop.log_page.isVisible())
        window.close()
        self.assertTrue(window.isVisible())
        self.page._confirm = lambda text: True
        old = self.page.lease._bridge._session
        window.close()
        self.assertFalse(window.isVisible())
        self.assertFalse(old.active)
        self.assertTrue(self.bridge.is_running)
        self.desktop.tray.settings_action.trigger()
        self.pump(lambda: self.page.lease.available)
        self.assertIs(self.desktop.settings_page, self.page)
        self.assertFalse(self.page.is_dirty())
        self.assertIsNot(old, self.page.lease._bridge._session)
        self.assertIsNone(self.desktop.settings_dialog)
        self.assertIsNone(self.desktop.log_window)

    def test_sound_change_does_not_restart_led_or_network(self):
        with patch.object(self.desktop, "_replace_led_feedback") as led, \
                patch.object(self.runtime.logs, "update_config", wraps=self.runtime.logs.update_config) as network:
            wanted = not self.desktop.config.feedback.sounds_enabled
            self.session.edit("feedback.sounds_enabled", wanted)
            report = self.submit()
            self.assertTrue(report.ok, report.summary())
            self.assertEqual(self.desktop.config.feedback.sounds_enabled, wanted)
            led.assert_not_called()
            network.assert_not_called()

    def test_wake_choices_are_reloaded_when_settings_reopens_in_same_session(self):
        key = "session.wakeWord.selection"
        self.assertTrue(self.page.navigate_to(key))
        source = self.session.choices_source(self.session.element(key))
        self.pump(lambda: bool(self.session.options(source)))
        choices = self.session.options(source)
        old_context = self.page.lease.view.settings.session_id

        self.desktop.main_window.close()
        self.pump(lambda: not self.page.lease.available)
        self.desktop.tray.settings_action.trigger()
        self.pump(lambda: self.page.lease.view is not None and self.page.lease.view.connected_ready)
        self.assertEqual(self.page.lease.view.settings.session_id, old_context)
        self.assertTrue(self.page.navigate_to(key))
        self.pump(lambda: self.session.options(source) == choices, message="wake choices missing after reopen")

    def test_queued_profile_is_rejected_when_the_connection_context_changes(self):
        from dynamic_settings_widget import WriteRequest
        from tests.test_v2_server_switch import URL_B

        hold = []
        self.page.coordinator.submit("test.wait", hold.append)
        self.pump(lambda: hold)
        adapter = self.page.profile
        key = "control.secondary_key"
        original = self.runtime.settings.profile.controls["secondary_key"]
        revision = adapter.revision(key)
        self.assertIsNotNone(revision)
        queued = adapter.write([WriteRequest(key, "Ctrl+Shift+F11", revision)])
        view = self.page.lease.view
        with patch.object(self.page.lease, "send", wraps=self.page.lease.send) as send:
            self.page.runtime_context_changed(URL_B, view.context.generation + 1, "new-connection")
            hold[0].resolve()
            self.pump(queued.done)
            self.assertFalse(any(args[0] == "apply_profile" for args, _ in send.call_args_list))
        self.assertEqual(queued.result()[0].status, self.WriteStatus.CONFLICT)
        self.assertEqual(self.runtime.settings.profile.controls["secondary_key"], original)

    def test_history_reinsert_reports_worker_result_after_the_send(self):
        from threading import Event
        entered, release = Event(), Event()
        send = self.injection_backend.send_input_keyboard

        def delayed(events):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("synthetic worker timeout")
            return send(events)

        entry = self.runtime.history.add_entry("synthetic", 1, "History worker proof")
        outcomes = []
        with patch.object(self.injection_backend, "send_input_keyboard", side_effect=delayed):
            try:
                self.assertTrue(self.host.reinsert_history_entry(entry.id, outcomes.append))
                self.pump(entered.is_set)
                self.assertEqual(outcomes, [])
            finally:
                release.set()
            self.pump(lambda: outcomes)
        self.assertEqual(outcomes, ["command_sent"])

    def test_apply_choice_opens_the_same_page_without_a_dialog(self):
        from PySide6.QtWidgets import QDialog
        from voice_stt_client.core.controller import CommandResult
        from voice_stt_client.ui.main_window import MainPage

        self.desktop.show_main_window()
        self.bridge.command_completed.emit("reconnect_server", CommandResult(False, "apply_choice_required"))
        self.pump(lambda: self.desktop.main_window.current_page is MainPage.SETTINGS)
        self.assertTrue(self.page.isVisible())
        self.assertFalse(any(dialog.isVisible() for dialog in self.page.findChildren(QDialog)))


class EarlyOpeningTests(AppHostCase):
    open_before_start = True

    def test_settings_open_before_bridge_start_recovers_without_reopening_window(self):
        self.assertTrue(self.page.active)
        self.assertTrue(self.page.lease.available)
        self.pump(lambda: self.page.lease.view is not None and self.page.lease.view.connected_ready)
        self.assertIsNone(self.desktop.settings_dialog)


if __name__ == "__main__":
    unittest.main()
