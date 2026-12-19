"""AP-04C overview, composition and viewer lifecycle with synthetic inputs."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import asyncio
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QLabel, QSystemTrayIcon

from tests.test_obs050_ui import FakeManager, FakeService, QtTestCase, view as log_record
from tests.test_ui_application import FakeBridge, FakeGuard, FakeHotkeyBackend, FakeLedFeedback
from tests.test_v2_server_switch import Harness, until
from voice_stt_client.core.activation_mirror import ActivationMirror, ActivationView, InputView, MirrorState, freeze
from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.event_models import EventConnectionState
from voice_stt_client.core.observability.query.base import QueryFilter
from voice_stt_client.core.protocol_v2 import InputPhase
from voice_stt_client.core.server_metadata import (
    BuildIdentity, ModelEvidence, ServerMetadata, build_identity, display_endpoint, parse_model_health,
)
from voice_stt_client.core.v2_controls import ControlConfig
from voice_stt_client.core.v2_feedback import project_feedback
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_runtime import RuntimeView
from voice_stt_client.ui.logs.log_page import MODE_LIVE
from voice_stt_client.ui.logs.log_window import LogWindow
from voice_stt_client.ui.main_window import MainPage
from voice_stt_client.ui.overview_page import BuildInformationDialog, OverviewPage
from voice_stt_client.ui.overview_projection import ClientOverviewInputs, project_overview
from voice_stt_client.ui.overview_state import Tone
from voice_stt_client.ui.v2_application import V2DesktopApplication


ENDPOINT = "wss://speech.example.test/ws/v2"
SERVER_ID = build_identity("2.0.0-dummy", "b" * 40, protocol=2)
CLIENT_ID = build_identity("2.0.0", "a" * 40, "2026-11-27T16:30:00+01:00", 2)
CLIENT = ClientOverviewInputs(CLIENT_ID, "Ctrl+F8", True, True)
HEALTH = {
    "models": {
        "state": "loaded", "loaded": True,
        "active": {
            "final": {"engine": "faster_whisper", "model": "large-v3", "resolvedModel": "large-v3-turbo"},
            "realtime": {"engine": "faster_whisper", "model": "small", "sharedWithFinal": False},
        },
    },
    "sttModels": {"revision": 17},
}


def demo_runtime(phase=InputPhase.IDLE, *, generation=1, session="dummy-session", manual=True,
                 wake=True, paused=False, audio=True, capabilities=("jarvis", "computer"),
                 selected=("jarvis",), models=HEALTH):
    trigger = freeze({
        "configured": {"manual": manual, "wakeWord": wake},
        "suppressed": {"manual": False, "wakeWord": paused},
        "effective": {"manual": manual and audio, "wakeWord": wake and audio and not paused},
    })
    mirror = replace(ActivationMirror().view, generation=generation, session_id=session,
                     state=MirrorState.READY,
                     input=InputView(phase, None if phase == InputPhase.IDLE else "activation"),
                     audio_available=audio, trigger=trigger,
                     effective_settings=freeze({"wakeWord.selection": selected if wake else ()}),
                     capabilities=freeze({"catalogRevision": 1, "availableWakeWordIds": capabilities}))
    runtime = RuntimeView(generation, session, "ready", "", True, False, mirror,
                          ControlConfig(primary_key="Ctrl+F8"), ENDPOINT, microphone_name="Demo-Mikrofon")
    return replace(runtime, server_metadata=ServerMetadata(
        runtime.scope, SERVER_ID, (("jarvis", "Hey Jarvis"), ("computer", "Computer")),
        parse_model_health(models) if models is not None else None))


class TestOverviewProjection(unittest.TestCase):
    def test_all_phases_and_independent_result_drain(self):
        expected = {
            InputPhase.IDLE: ("Leerlauf", Tone.SUCCESS),
            InputPhase.WAITING_FIRST_SPEECH: ("Wartet auf Sprache", Tone.ACTIVE),
            InputPhase.SEGMENT_ACTIVE: ("Aufnahme läuft", Tone.ACTIVE),
            InputPhase.FOLLOWUP_WAIT: ("Wartet auf Folgeeingabe", Tone.ACTIVE),
            InputPhase.CLOSING_INPUT: ("Diktat wird geschlossen", Tone.WARNING),
        }
        for phase, (title, tone) in expected.items():
            with self.subTest(phase=phase):
                runtime = demo_runtime(phase)
                pending = ActivationView("finished-input", input_closed=True, status="draining")
                runtime = replace(runtime, mirror=replace(runtime.mirror, activations=freeze({"old": pending})))
                state = project_overview(runtime, CLIENT)
                self.assertEqual((state.dictation.title, state.dictation.tone), (title, tone))
                self.assertEqual(state.pending_results, 1)
                self.assertEqual(state.wake.title, "Aktiv" if phase == InputPhase.IDLE else "Nicht bereit")

    def test_manual_wake_both_none_pause_and_actual_catalog_availability(self):
        for manual, wake, expected in (
            (True, False, "Bereit für den manuellen Start."),
            (False, True, "Bereit für ein Wake Word."),
            (True, True, "Bereit für Wake Word oder manuellen Start."),
            (False, False, "Zurzeit ist kein Startauslöser bereit."),
        ):
            with self.subTest(manual=manual, wake=wake):
                runtime = demo_runtime(manual=manual, wake=wake)
                state = project_overview(runtime, CLIENT)
                self.assertEqual(state.dictation.detail, expected)
                self.assertEqual(state.manual.title, "Bereit" if manual else "Deaktiviert")
                self.assertEqual(state.wake.title, "Aktiv" if wake else "Deaktiviert")
        runtime = demo_runtime(paused=True)
        state = project_overview(runtime, CLIENT)
        self.assertEqual(state.wake.title, "Pausiert")
        self.assertIn("Hey Jarvis", state.wake.detail)
        runtime = demo_runtime(capabilities=("computer",), selected=("jarvis", "computer"))
        state = project_overview(runtime, CLIENT)
        self.assertEqual(state.wake.title, "Aktiv")
        self.assertEqual(state.wake.detail, "Computer\nNicht verfügbar: Hey Jarvis")
        state = project_overview(demo_runtime(capabilities=()), CLIENT)
        self.assertEqual(state.wake.title, "Nicht verfügbar")
        state = project_overview(demo_runtime(audio=False), CLIENT)
        self.assertEqual(state.manual.title, "Nicht bereit")
        self.assertEqual(state.microphone.title, "Nicht verfügbar")
        state = project_overview(replace(demo_runtime(), microphone_muted=True), CLIENT)
        self.assertEqual(state.microphone.title, "Stummgeschaltet")
        self.assertEqual(state.dictation.detail, "Zurzeit ist kein Startauslöser bereit.")
        runtime = demo_runtime()
        trigger = freeze({"configured": {"manual": True}, "effective": {"manual": True},
                          "suppressed": {"manual": True}})
        state = project_overview(replace(runtime, mirror=replace(runtime.mirror, trigger=trigger)), CLIENT)
        self.assertEqual(state.manual.title, "Pausiert")

    def test_transport_admission_and_reconnect_are_independent(self):
        runtime = demo_runtime()
        for transport, message, admission in (
            ("accepting", "Sitzungsannahme läuft", "Sitzungsannahme läuft"),
            ("configuring", "Sitzung wird eingerichtet", "Zugelassen · noch nicht bereit"),
            ("connecting", "Verbindung wird aufgebaut", "Nicht bestätigt"),
            ("backoff", "Wiederverbindung läuft", "Nicht bestätigt"),
            ("blocked", "Verbindungsfehler", "Nicht bestätigt"),
        ):
            with self.subTest(transport=transport):
                view = replace(runtime, transport=transport, ready=False,
                               session_id=runtime.session_id if transport == "configuring" else None)
                state = project_overview(view, CLIENT)
                self.assertEqual((state.transport.title, state.admission.title), (message, admission))
                self.assertNotEqual(state.transport.tone, Tone.SUCCESS)
                self.assertEqual(state.dictation.title, "Nicht bereit")
        changed = replace(runtime, ready=False, mirror=replace(runtime.mirror, snapshot_pending=True))
        state = project_overview(changed, CLIENT)
        self.assertEqual((state.transport.title, state.admission.title), ("Sitzung wird synchronisiert", "Wird synchronisiert"))
        changed = replace(runtime, transport="closed", session_id=None, recovery_required=True)
        self.assertEqual(project_overview(changed, CLIENT).transport.tone, Tone.ERROR)

    def test_identity_wake_names_and_model_lanes_do_not_survive_scope_changes(self):
        runtime = demo_runtime()
        feedback = project_feedback(runtime.mirror, 5, log_state=EventConnectionState.LIVE,
                                    issues=("injection_failed",))
        self.assertIn("eingefügt", project_overview(runtime, CLIENT, feedback).problem)
        for changes in (dict(generation=2), dict(session_id="other"), dict(endpoint="wss://other.test/ws/v2"),
                        dict(transport="backoff")):
            with self.subTest(changes=changes):
                state = project_overview(replace(runtime, **changes), CLIENT)
                self.assertIsNone(state.server.version)
                self.assertNotIn("turbo", state.final_model.detail)
                self.assertNotIn("Hey Jarvis", state.wake.detail)
        stale_feedback = project_overview(demo_runtime(generation=2, session="other"), CLIENT, feedback)
        self.assertIsNone(stale_feedback.problem)

    def test_models_show_configured_resolved_and_shared_data_with_accurate_labels(self):
        models = deepcopy(HEALTH)
        models["models"]["active"]["realtime"]["sharedWithFinal"] = True
        state = project_overview(demo_runtime(models=models), CLIENT)
        self.assertEqual(state.server, SERVER_ID)
        self.assertEqual(state.client, CLIENT_ID)
        self.assertEqual(state.final_model.title, "Beim letzten Abruf geladen")
        self.assertIn("large-v3-turbo", state.realtime_model.detail)
        self.assertIn("Gemeinsam mit Final", state.realtime_model.detail)
        models["models"].update(loaded=False, state="unloaded")
        state = project_overview(demo_runtime(models=models), CLIENT)
        self.assertEqual(state.final_model.title, "Konfiguriert")
        self.assertNotIn("turbo", state.final_model.detail)
        state = project_overview(demo_runtime(models=None), CLIENT)
        self.assertEqual(state.final_model.title, "Nicht bestätigt")
        self.assertIsNone(state.server.built_at)
        self.assertEqual(state.client.built_at, datetime.fromisoformat("2026-11-27T16:30:00+01:00"))
        self.assertIsNone(build_identity("2.0.0", "unknown", "2026-11-27T16:30:00").built_at)

    def test_allowlisted_metadata_and_failures_never_publish_keys(self):
        secret = "SECRET-DUMMY-ONLY"
        endpoint = display_endpoint(f"wss://name:{secret}@[::1]:8080/ws/v2?token={secret}")
        self.assertEqual(endpoint, "wss://[::1]:8080/ws/v2")
        models = deepcopy(HEALTH)
        models.update(adminKey=secret)
        final = models["models"]["active"]["final"]
        final.update(resolvedModel=f"https://example.test/?token={secret}", privateKey=secret)
        runtime = replace(demo_runtime(models=models), endpoint=endpoint, transport="blocked",
                          reason=f"Exception: key {secret}")
        self.assertNotIn(secret, repr(parse_model_health(models)))
        self.assertNotIn(secret, repr(project_overview(runtime, CLIENT)))
        self.assertEqual(build_identity(f"https://{secret}", secret), BuildIdentity())

    def test_configured_chord_without_confirmed_registration_is_labelled(self):
        runtime = demo_runtime()
        state = project_overview(runtime, replace(CLIENT, registered_primary="Ctrl+F9"))
        self.assertEqual(state.manual.title, "Bereit")
        self.assertIn("Registrierung nicht bestätigt", state.manual.detail)
        self.assertIn("Ctrl+F8 · registriert", project_overview(runtime, CLIENT).manual.detail)


class TestSessionMetadata(Harness):
    async def test_catalog_names_refresh_after_reconnect_even_with_same_revision(self):
        runtime, _ = await self.start(profile=V2Profile(wake_word=True, wake_word_ids=["hey_jarvis"]))
        self.assertEqual(runtime.get_snapshot().server_metadata.wake_names, (("hey_jarvis", "Jarvis"),))
        catalog = self.world.a.http.catalog
        catalog["wakeWords"][0]["displayName"] = "Demo Jarvis"
        generation = runtime.get_snapshot().generation
        await runtime.reconnect_server()
        await until(lambda: runtime.is_ready and runtime.session.generation > generation)
        self.assertEqual(runtime.get_snapshot().server_metadata.wake_names, (("hey_jarvis", "Demo Jarvis"),))

    async def test_public_read_is_coalesced_and_never_uses_admin_credentials(self):
        http = self.world.a.http
        http.health = deepcopy(HEALTH)
        runtime, _ = await self.start()
        await until(lambda: runtime.get_snapshot().server_metadata.models is not None)
        models = runtime.get_snapshot().server_metadata.models
        self.assertEqual((models.evidence, models.revision), (ModelEvidence.CONFIRMED, 17))
        self.assertEqual(sum(path == "/health" for _, path, _ in http.calls), 1)
        for _ in range(4):
            runtime.get_snapshot()
        self.assertEqual(sum(path == "/health" for _, path, _ in http.calls), 1)
        self.assertEqual(http.admin_requests, [])
        self.assertEqual(runtime.get_snapshot().server_metadata.scope, runtime.get_snapshot().scope)

    async def test_model_refresh_replaces_both_old_lanes_on_the_same_connection(self):
        http = self.world.a.http
        http.health = deepcopy(HEALTH)
        runtime, _ = await self.start()
        await until(lambda: runtime.get_snapshot().server_metadata.models is not None)
        first = runtime.get_snapshot()
        self.assertIn("large-v3-turbo", project_overview(first, CLIENT).final_model.detail)
        http.health = {"models": {"loaded": False, "state": "unloaded", "active": {
            "final": {"engine": "kroko_onnx", "model": "kroko-de-pro-32-l"},
            "realtime": {"engine": "kroko_onnx", "model": "kroko-de-pro-32-l", "sharedWithFinal": True},
        }}}
        runtime.settings_ui_session().on_model_state_changed()
        self.assertIsNone(runtime.get_snapshot().server_metadata.models)
        await until(lambda: runtime.get_snapshot().server_metadata.models is not None)
        snapshot = runtime.get_snapshot()
        self.assertEqual(snapshot.scope, first.scope)
        overview = project_overview(snapshot, CLIENT)
        for lane in (overview.final_model, overview.realtime_model):
            self.assertEqual(lane.title, "Konfiguriert")
            self.assertIn("kroko-de-pro-32-l", lane.detail)
        self.assertEqual(sum(path == "/health" for _, path, _ in http.calls), 2)
        self.assertFalse(http.admin_requests)

    async def test_late_model_response_after_reconnect_cannot_publish(self):
        http = self.world.a.http
        entered, release, old_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = http.request
        calls = 0

        async def request(method, path, **kwargs):
            nonlocal calls
            if path == "/health":
                calls += 1
                if calls == 1:
                    entered.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        await release.wait()
                    old = deepcopy(HEALTH)
                    old["sttModels"]["revision"] = 1
                    old_finished.set()
                    return replace(await original(method, path, **kwargs), body=old)
            return await original(method, path, **kwargs)

        http.health = deepcopy(HEALTH)
        with patch.object(http, "request", side_effect=request):
            runtime, _ = await self.start()
            await entered.wait()
            first = runtime.get_snapshot()
            try:
                await runtime.reconnect_server()
                await until(lambda: runtime.is_ready and runtime.session.generation > first.generation)
                await until(lambda: runtime.get_snapshot().server_metadata.models is not None)
            finally:
                release.set()
            await asyncio.wait_for(old_finished.wait(), 2)
            await asyncio.sleep(0)
            snapshot = runtime.get_snapshot()
            self.assertEqual(snapshot.server_metadata.models.revision, 17)
            self.assertNotEqual(snapshot.scope, first.scope)
            self.assertEqual(calls, 2)


class TestMainWindow(QtTestCase):
    def make_desktop(self, manager=None):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = QSettings(str(Path(folder.name) / "view.ini"), QSettings.Format.IniFormat)
        bridge, guard, hotkeys = FakeBridge(), FakeGuard(), FakeHotkeyBackend()
        with patch("voice_stt_client.ui.logs.log_page.QSettings", return_value=store):
            desktop = V2DesktopApplication(self.application, AppConfig(), guard, bridge=bridge,
                                           hotkey_backend=hotkeys, led_feedback=FakeLedFeedback(),
                                           observability_manager=manager)
        self.addCleanup(desktop.shutdown)
        return desktop, bridge, hotkeys, guard

    def test_tray_and_settings_link_reuse_window_without_runtime_or_hotkey_side_effects(self):
        manager = FakeManager()
        desktop, bridge, hotkeys, guard = self.make_desktop(manager)
        self.assertTrue(desktop.start())
        registrations = tuple(hotkeys.registered)
        bridge_calls = list(bridge.calls)
        self.assertIsNone(desktop.settings_dialog)
        desktop.tray.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        window = desktop.main_window
        self.assertTrue(window.isVisible())
        self.assertEqual(window.current_page, MainPage.OVERVIEW)
        desktop.tray.logs_action.trigger()
        self.assertEqual(window.current_page, MainPage.LOGS)
        desktop.tray.settings_action.trigger()
        self.assertEqual(window.current_page, MainPage.SETTINGS)
        self.assertIsNone(desktop.settings_dialog)
        window.close()
        self.assertFalse(window.isVisible())
        self.assertEqual(guard.released, 0)
        desktop.open_action.trigger()
        self.assertIs(window, desktop.main_window)
        self.assertEqual(window.current_page, MainPage.OVERVIEW)
        self.assertEqual(bridge.calls, bridge_calls)
        self.assertEqual(tuple(hotkeys.registered), registrations)
        self.assertFalse(hotkeys.unregistered)
        self.assertIsNone(desktop.log_window)
        self.assertEqual(window.findChildren(LogWindow), [])
        desktop.tray.settings_action.trigger()
        self.pump(.03)
        page = desktop.settings_page
        self.assertTrue(page.isVisible())
        self.assertIsNotNone(bridge.settings_port)
        page.logs_requested.emit()
        self.assertEqual(window.current_page, MainPage.LOGS)
        self.assertFalse(page.isVisible())
        self.assertIsNone(desktop.settings_dialog)
        desktop.shutdown()
        desktop.shutdown()
        self.assertFalse(window.isVisible())
        self.assertEqual(bridge.calls.count(("stop", 10)), 1)
        self.assertEqual(guard.released, 1)
        self.assertEqual(desktop.log_controller.request_page("local", QueryFilter()), 0)

    def test_overview_is_live_before_settings_and_after_window_close(self):
        desktop, bridge, _, _ = self.make_desktop()
        desktop.show_main_window()
        bridge.settings_bridge = Mock(wraps=bridge.settings_bridge)
        bridge.snapshot_changed.emit(demo_runtime())
        self.assertNotEqual(desktop.overview_page.state.transport.title, "Verbunden")
        self.pump(.03)
        self.assertEqual(desktop.overview_page.connection.title.text(), "Verbunden")
        bridge.settings_bridge.assert_not_called()
        desktop.show_settings()
        self.pump(.03)
        desktop.main_window.close()
        self.assertIsNone(desktop.settings_dialog)
        self.assertIsNone(desktop.settings_page.lease.view)
        desktop.show_main_window()
        bridge.snapshot_changed.emit(demo_runtime(InputPhase.SEGMENT_ACTIVE, generation=2))
        bridge.snapshot_changed.emit(demo_runtime(generation=1))  # queued stale state
        self.pump(.03)
        self.assertEqual(desktop.overview_page.dictation.title.text(), "Aufnahme läuft")

    def test_red_retry_updates_tray_overlay_overview_and_settings_at_same_context(self):
        from tests.test_v2_tray_icon import center, decision_for, disconnected
        from voice_stt_client.core.v2_connection_diagnosis import ConnectionCheck, ConnectionIssue
        from voice_stt_client.core.v2_transport import RetryActivity, TransportStatus, V2TransportState
        from voice_stt_client.ui.settings_v2.page import _ConnectionStatusElement
        from voice_stt_client.ui.presentation import IndicatorColor

        desktop, bridge, _, _ = self.make_desktop()
        tray = desktop.tray
        first = demo_runtime()
        bridge.snapshot_changed.emit(first)
        bridge.feedback_decision_received.emit(decision_for(first, 1))
        self.pump(.03)
        self.assertEqual(tray.status_action.text(), "Bereit")
        self.assertTrue(tray.toggle_action.isEnabled())

        desktop.show_settings()
        desktop.settings_page.navigate_to("info.connection_status")
        issue = ConnectionIssue(ConnectionCheck.HELLO, "protocol_incompatible", server_protocols=(3,))
        red = replace(disconnected(first), transport="backoff", reason=issue.code, publication=10,
            connection=TransportStatus(V2TransportState.BACKOFF, first.generation, issue.code, .5,
                                       issue, RetryActivity.WAITING))
        accepting = replace(red, transport="accepting", reason="", publication=9,
            connection=TransportStatus(V2TransportState.ACCEPTING, first.generation, retry=RetryActivity.ATTEMPTING))
        bridge.snapshot_changed.emit(accepting)
        self.pump(.03)
        page = desktop.settings_page
        row = page.findChild(_ConnectionStatusElement)
        self.assertIsNotNone(row)
        self.assertEqual(row.widget.style_name(), "warning")
        with patch.object(page.lease, "context_changed", wraps=page.lease.context_changed) as context_changed:
            bridge.snapshot_changed.emit(red)
            self.pump(.03)
            context_changed.assert_not_called()
        self.assertEqual(row.widget.style_name(), "error")
        self.assertIn("Nächster Versuch", row.widget.text())
        self.assertIn("Protokoll inkompatibel", desktop.overview_page.connection.title.text())
        self.assertIn("Server 3", desktop.overview_page.problem.text())
        self.assertEqual(desktop.overlay.widget._circle._appearance.background_color, "#CE2028")
        self.assertEqual(tray.status_action.text(), "Protokoll inkompatibel")
        tooltip = tray.tray.toolTip()
        self.assertIn("Voice STT Client", tooltip)
        self.assertIn("Wird erneut versucht", tooltip)
        self.assertNotIn(issue.code, tooltip)
        self.assertLessEqual(len(tooltip.encode("utf-16-le")) // 2, 127)
        self.assertFalse(tray.toggle_action.isEnabled())

        page.lease.availability_changed.emit(True, "")
        bridge.snapshot_changed.emit(accepting)  # stale publication in the same generation/scope
        bridge.feedback_decision_received.emit(decision_for(red, 2))
        bridge.feedback_decision_received.emit(decision_for(first, 3))
        self.pump(.03)
        self.assertEqual(row.widget.style_name(), "error")
        self.assertEqual(tray.status_action.text(), "Protokoll inkompatibel")
        self.assertEqual(tray.tray.toolTip(), tooltip)
        self.assertFalse(tray.toggle_action.isEnabled())
        self.assertEqual(center(tray.tray.icon()).name(), IndicatorColor.RED.value)
        self.assertFalse(tray._v2_icon._controller.is_animating)

        self.assertTrue(tray.reconnect_server_action.isEnabled())
        with patch.object(tray, "notify"):
            tray.reconnect_server_action.trigger()
        self.assertIn("reconnect_server", bridge.calls)
        restored = replace(demo_runtime(generation=2, session="manual"), publication=12)
        bridge.snapshot_changed.emit(replace(restored, transport="connecting", ready=False, session_id=None, publication=11))
        self.pump(.03)
        self.assertIn("Verbindung wird aufgebaut", tray.tray.toolTip())
        bridge.snapshot_changed.emit(restored)
        bridge.feedback_decision_received.emit(decision_for(restored, 1))
        self.pump(.03)
        self.assertEqual(tray.status_action.text(), "Bereit")
        self.assertEqual(tray.tray.toolTip(), "RealtimeSTT – Bereit")
        self.assertTrue(tray.toggle_action.isEnabled())
        self.assertEqual(center(tray.tray.icon()).name(), IndicatorColor.DARK_BLUE.value)
        self.assertEqual(row.widget.style_name(), "success")

    def test_late_blocked_runtime_view_keeps_worker_fatal_tray_presentation(self):
        from tests.test_v2_tray_icon import center, disconnected
        from voice_stt_client.ui.presentation import IndicatorColor

        desktop, bridge, _, _ = self.make_desktop()
        tray = desktop.tray
        bridge.fatal_error.emit("Synthetischer Core-Abbruch")
        bridge.snapshot_changed.emit(replace(disconnected(demo_runtime()), transport="blocked"))
        self.pump(.03)
        self.assertEqual(tray.status_action.text(), "Client-Kern ausgefallen")
        self.assertEqual(tray.tray.toolTip(), "Voice STT Client – Client-Kern ausgefallen")
        self.assertEqual(center(tray.tray.icon()).name(), IndicatorColor.RED.value)

    def test_embedded_logs_ignore_hidden_replies_and_restart_on_reopen(self):
        entered, release = Event(), Event()

        class DelayedService(FakeService):
            def query(self, *args, **kwargs):
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("dummy query")
                return super().query(*args, **kwargs)

        service = DelayedService([log_record(1)])
        desktop, _, _, _ = self.make_desktop(FakeManager(service=service))
        self.addCleanup(release.set)
        logs = desktop.log_page
        logs.set_mode(MODE_LIVE)
        self.pump(.05)
        self.assertFalse(entered.is_set())
        self.assertFalse(logs._health_timer.isActive())
        desktop.show_logs()
        self.assertTrue(entered.wait(1))
        desktop.show_main_window()
        release.set()
        self.pump(.32)
        self.assertFalse(logs._live_timer.isActive())
        self.assertFalse(logs._health_timer.isActive())
        self.assertEqual(logs.model.rowCount(), 0)
        self.assertEqual(len(service.queries), 1)
        desktop.show_logs()
        self.pump(.08)
        self.assertEqual(logs.model.rowCount(), 1)
        self.assertTrue(logs._live_timer.isActive())
        desktop.main_window.showMinimized()
        self.pump(.03)
        self.assertFalse(logs._health_timer.isActive())
        desktop.show_logs()
        self.assertFalse(desktop.main_window.isMinimized())
        self.assertTrue(logs._health_timer.isActive())
        logs.filter_bar.text_edit.setText("Zeile")
        desktop.main_window.close()
        self.assertFalse(logs.filter_bar._debounce.isActive())
        count = len(service.queries)
        self.pump(.32)
        self.assertEqual(len(service.queries), count)
        desktop.show_logs()
        self.pump(.08)
        self.assertEqual(service.queries[-1][1].text, "Zeile")

    def test_build_information_dialog_displays_stamp_and_discards_stale_identity(self):
        page = OverviewPage()
        self.addCleanup(page.close)
        page.set_state(project_overview(demo_runtime(), CLIENT))
        page.show()
        page.info_button.click()
        dialog = page.findChild(BuildInformationDialog)
        self.assertTrue(dialog.isVisible())
        text = [label.text() for label in dialog.findChildren(QLabel)]
        self.assertIn("2026-11-27 16:30:00+01:00", text)
        self.assertIn("Nicht verfügbar", text)
        self.assertIn("a" * 40, text)
        self.assertIn("2.0.0-dummy", text)
        page.set_state(project_overview(None, CLIENT))
        self.assertFalse(dialog.isVisible())
