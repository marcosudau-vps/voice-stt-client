"""Read-only packaging probe used by source, installed and frozen build gates.

No recording, paste, credential access or user configuration writes. The optional
loopback connection uses the production V2 transport/settings/mirror services.
"""
from __future__ import annotations

import asyncio
import hashlib
from importlib import resources
import json
from pathlib import Path
import sys
import wave
import tempfile
import time
import threading
from dataclasses import asdict
from urllib.parse import urlsplit

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH
from voice_stt_client.core.version import BUILD_IDENTITY, __version__, __commit__
from voice_stt_client.core.v2_transport import V2STTSession, V2TransportConfig, V2TransportState


async def network_probe(url):
    from voice_stt_client.core.settings_service import SettingsService
    from voice_stt_client.core.v2_profile import V2Profile
    from voice_stt_client.core.v2_mirror import V2MirrorConnection
    # This packaging diagnostic must never connect to an arbitrary/live host.
    parts = urlsplit(url)
    if parts.scheme != 'ws' or parts.hostname not in ('127.0.0.1', 'localhost', '::1') or parts.path != '/ws/v2':
        raise ValueError('Packaging probe requires a loopback /ws/v2 endpoint')
    session = V2STTSession(V2TransportConfig(url=url))
    mirror = V2MirrorConnection(session)
    settings = SettingsService(session, V2Profile())
    async def bootstrap(client, binding):
        await client.bootstrap_command(binding, p.CommandType.AUDIO_AVAILABILITY, audioAvailable=False)
        await settings.bootstrap(client, binding)
    session.bootstrap = bootstrap
    task = asyncio.create_task(session.run())
    try:
        async def wait():
            while not session.is_ready:
                if task.done() or session.status.state == V2TransportState.BLOCKED:
                    raise RuntimeError('V2 probe blocked: ' + session.status.reason)
                await asyncio.sleep(.01)
        await asyncio.wait_for(wait(), 20)
        binding = session.binding
        snapshot = await session.request(p.CommandType.SNAPSHOT_REQUEST)
        if not snapshot.ack.accepted or not mirror.mirror.view.operations_ready:
            raise RuntimeError('V2 snapshot not confirmed')
        return dict(result='PASS', serverCommit=binding.accepted.payload['serverCommit'],
                    sessionId=binding.session_id, settingsRevision=mirror.mirror.view.settings_revision,
                    audioAvailable=False, snapshotAck=str(snapshot.ack.result))
    finally:
        await session.stop()
        await mirror.close()
        await asyncio.gather(task, return_exceptions=True)


def desktop_probe(url, qt, packaged_config):
    """Actual desktop/bridge/core with a deliberately invalid capture device.

    Uses native mutex/Qt, production services and temporary history/profile.
    No global key registration, physical audio capture, USB or text injection.
    """
    from copy import deepcopy
    from voice_stt_client.core.v2_profile import V2Profile
    from voice_stt_client.ui.v2_application import V2DesktopApplication
    from voice_stt_client.ui.single_instance import SingleInstanceGuard
    with tempfile.TemporaryDirectory(prefix='cv2-release-desktop-') as folder:
        config = deepcopy(packaged_config)
        config.server.url = url
        config.audio.device = 2147483647  # Explicitly nonexistent; never default mic.
        config.led.enabled = False
        config.feedback.sounds_enabled = False
        config.event_stream.enabled = False
        config.event_stream.cursor_persistence_enabled = False
        profile = V2Profile()
        profile.controls['enabled'] = False
        config.v2_profile = asdict(profile)
        config._config_source_path = Path(folder)/'profile.yaml'
        config._v2_migration_source = {'v2_profile': asdict(profile)}
        config.history.persistent.db_path = str(Path(folder)/'history.sqlite')
        guard = SingleInstanceGuard('Local\\CV2_release_probe_' + p.new_id())
        if not guard.acquire().acquired:
            raise RuntimeError('Native probe mutex failed')
        desktop = None
        try:
            desktop = V2DesktopApplication(qt, config, guard)
            if not desktop.start():
                raise RuntimeError('Actual V2 desktop did not start')
            deadline = time.monotonic() + 30
            while not desktop._runtime_ready:
                qt.processEvents()
                if time.monotonic() > deadline:
                    raise RuntimeError('Actual desktop bootstrap timed out')
                time.sleep(.01)
            desktop.show_settings()
            qt.processEvents()
            if not desktop.settings_page.isVisible():
                raise RuntimeError('Actual V2 settings did not show')
            runtime = desktop.bridge._controller
            identity = runtime.session.binding.accepted.payload['serverCommit']
            result = dict(result='PASS', serverCommit=identity, settingsVisible=True,
                settingsTabs=len(desktop.settings_page.catalog.tree.root.children),
                coreThreadSeparate=desktop.bridge.worker_thread_id != threading.get_ident(),
                audioAvailable=runtime.media.audio_available, audioCaptured=runtime.audio.is_running,
                globalKeysRegistered=bool(desktop.hotkeys._registered_ids))
            if result['audioCaptured'] or result['globalKeysRegistered'] or not result['coreThreadSeparate']:
                raise RuntimeError('Probe isolation or threading failed')
            desktop.shutdown()
            result['coreStopped'] = not desktop.bridge.is_running
            return result
        finally:
            if desktop is not None:
                desktop.shutdown()
            guard.release()



def composed_gui_probe(qt, config):
    from dataclasses import replace
    from PySide6.QtCore import QSettings, QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit, QPushButton, QTabBar, QToolButton
    from dynamic_settings_widget import __version__ as settings_widget_version
    from dynamic_settings_widget.widgets import ServerConnectionEditor
    from types import SimpleNamespace
    from voice_stt_client.core.activation_mirror import (
        ActivationMirror, ActivationView, FinalResult, InputView, MirrorState, SegmentView,
    )
    from voice_stt_client.core.controller import CommandResult
    from voice_stt_client.core.feedback_reducer import FeedbackEngine
    from voice_stt_client.core.observability.query.service import LogQueryService
    from voice_stt_client.core.v2_controls import ControlConfig
    from voice_stt_client.core.v2_runtime import RuntimeView
    from voice_stt_client.core.v2_server_switch import ServerProbeResult
    from voice_stt_client.ui.main_window import MainPage, PAGE_LABELS
    from voice_stt_client.ui.overview_page import BuildInformationDialog
    from voice_stt_client.ui.settings_v2.editors import EventSoundsEditor, LefxRulesEditor
    from voice_stt_client.ui.v2_application import V2DesktopApplication
    from voice_stt_client.ui.v2_core_bridge import V2CoreBridge

    class OfflineBridge(V2CoreBridge):
        def __init__(self, snapshot):
            super().__init__(snapshot)
            self.apply_status = "applied"
            self.connection_probes = []

        def test_server_candidate(self, base_url, route, *, done=None):
            self.connection_probes.append((base_url, route))
            QTimer.singleShot(0, self, lambda: done(ServerProbeResult(True, "ready")))
            return True

        def apply_runtime_config(self, candidate, *, settings_correlation_id=None, done=None):
            status = self.apply_status
            QTimer.singleShot(0, self, lambda: done(CommandResult(status == "applied", status)))
            return True

        def request_audio_devices(self, *, done=None):
            if done is not None:
                QTimer.singleShot(0, self, lambda: done(()))
            return True

        def request_history(self, limit=10, *, done=None):
            if done is not None:
                QTimer.singleShot(0, self, lambda: done(()))
            return True

        def clear_diagnostics(self, clear, *, done):
            QTimer.singleShot(0, self, lambda: done(clear()))
            return True

    def wait(predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            qt.processEvents()
            if predicate():
                return
            time.sleep(.01)
        raise RuntimeError("Timed out waiting for the composed Qt interface.")

    def require(condition, description):
        if not condition:
            raise RuntimeError(description)

    guard = SimpleNamespace(release=lambda: None)
    led_calls, sounds = [], []
    leds = SimpleNamespace(
        verify_targets=lambda _: None, watch_device_mute=lambda: None,
        unavailable_seconds=lambda: 0.0, shutdown=lambda: True,
        submit=lambda calls, **_: led_calls.extend(calls))
    manager = SimpleNamespace(
        query_service=LogQueryService(), health_snapshot=lambda: None, clear_history=lambda: 3)
    with tempfile.TemporaryDirectory(prefix="cv2-release-gui-") as folder:
        prefs = QSettings(str(Path(folder) / "logs.ini"), QSettings.Format.IniFormat)
        bridge = OfflineBridge(config)
        desktop = V2DesktopApplication(qt, config, guard, bridge=bridge, led_feedback=leds,
                                       observability_manager=manager, log_settings=prefs)
        window, page = desktop.main_window, desktop.settings_page
        try:
            desktop.overlay.start()
            session, activation, segment = p.new_id(), p.new_id(), p.new_id()
            mirror = replace(ActivationMirror().view, generation=1, session_id=session,
                             state=MirrorState.READY, audio_available=True,
                             input=InputView(p.InputPhase.SEGMENT_ACTIVE, activation),
                             activations={activation: ActivationView(activation, sequence=1)},
                             segments={segment: SegmentView(activation, segment, 1, preview='V2 packaging par')})
            view = RuntimeView(1, session, 'ready', '', True, False, mirror, ControlConfig(), publication=1)
            bridge.snapshot_changed.emit(view)
            overlay = desktop.overlay.widget
            wait(lambda: overlay.is_visible() and overlay.is_expanded())
            require(overlay.transcript_text() == 'V2 packaging par', 'The qualified overlay missed a partial.')
            final = FinalResult(session, activation, segment, 1, 'V2 packaging probe', p.new_id(), 2)
            completed = replace(mirror, input=InputView(),
                                activations={activation: ActivationView(
                                    activation, 1, input_closed=True, status='completed')},
                                segments={segment: replace(mirror.segments[segment], status='completed')})
            bridge.snapshot_changed.emit(replace(view, mirror=completed, publication=2, confirmed_finals=(final,)))
            wait(lambda: overlay.transcript_text() == 'V2 packaging probe')
            require(not desktop.tray.tray.icon().isNull()
                    and any(entry.action_id == 'tray.settings' for entry in overlay.menu_entries
                            if hasattr(entry, 'action_id')),
                    'The dynamic tray icon or shared action is missing.')

            # Exercise the packaged decoder, mirror and queued desktop output
            # using complete wire fixtures and isolated sound/LEFX sinks.
            desktop.output.sound = SimpleNamespace(play=sounds.append)
            fixture_path = resources.files('voice_stt_client').joinpath('resources', 'protocol-v2-client-fixtures.json')
            fixtures = json.loads(fixture_path.read_text(encoding='utf-8'))
            template = fixtures['snapshot']
            initial = p.parse_snapshot(dict(template, audioAvailable=True))
            reducer, engine = ActivationMirror(), FeedbackEngine(config.feedback_mappings)
            reducer.begin(2, initial, time.monotonic())
            event_templates = {event['type']: event for event in fixtures['events']}
            T = p.EventType

            def publish(kind, **fields):
                seq = reducer.last_event_seq + 1
                message = p.decode_server_message(dict(event_templates[kind], eventId=p.new_id(),
                    eventSeq=seq, stateVersion=seq, sessionId=initial.sessionId, **fields))
                reduced = reducer.consume(2, message, time.monotonic())
                bridge.snapshot_changed.emit(replace(view, generation=2, session_id=initial.sessionId,
                    mirror=reduced.view, publication=seq, confirmed_finals=reduced.finals))
                for decision in engine.handle_reduction(reduced):
                    bridge.feedback_decision_received.emit(decision)
                qt.processEvents()

            publish(T.ACTIVATION_STARTED)
            fixture_activation = event_templates[T.ACTIVATION_STARTED]['activationId']
            publish(T.PHASE_CHANGED, activationId=fixture_activation,
                    previousPhase='waiting_first_speech', inputPhase='segment_active',
                    deadlineAtUnixMs=100000, remainingMs=10000)
            publish(T.RECORDING_STARTED)
            publish(T.WATCHDOG_WARNING, deadlineAtUnixMs=100000, remainingMs=3000)
            publish(T.PHASE_CHANGED, activationId=fixture_activation,
                    previousPhase='segment_active', inputPhase='segment_active',
                    deadlineAtUnixMs=160000, remainingMs=63000)
            countdown = [call.config['duration_ms'] for call in led_calls if call.verb.value == 'set_overlay']
            require(countdown == [3000, 1] and desktop.overlay._snapshot.watchdog is None,
                    'The watchdog did not release its packaged LED effect on refresh.')
            publish(T.INPUT_CLOSED, reason='finished')
            publish(T.COMPLETED, text='V2 packaging probe')
            publish(T.FAILED, reason='synthetic contradictory terminal')
            require(desktop.overlay._hint == 'Transkription abgeschlossen'
                    and [sound.cue.value for sound in sounds].count('complete') == 1
                    and not any(sound.cue.value == 'error' for sound in sounds),
                    'The packaged desktop lost the idle terminal or announced a contradictory terminal.')

            desktop.show_main_window()
            require(not page._started and desktop.overview_page.isVisible(), "Overview started a settings lease.")
            desktop.overview_page.info_button.click()
            info = desktop.overview_page.findChild(BuildInformationDialog)
            require(info is not None and info.isVisible(), "Build information dialog failed.")
            info.accept()

            window.resize(window.minimumSize())
            tabs = window.findChild(QTabBar, options=Qt.FindChildOption.FindDirectChildrenOnly)
            for tab in MainPage:
                window.navigate(tab)
                qt.processEvents()
                expected = list(PAGE_LABELS.values())
                require([tabs.tabText(i) for i in range(tabs.count())] == expected, "Main navigation is incomplete.")
                require(all(tabs.rect().contains(tabs.tabRect(i)) for i in range(tabs.count()))
                        and not any(button.isVisible() for button in tabs.findChildren(QToolButton)),
                        "Main navigation clipped a tab at minimum size.")
            desktop.tray.settings_action.trigger()
            wait(lambda: page.active and page.coordinator.idle)
            require(page.isVisible() and not page.lease.available and desktop.settings_dialog is None,
                    "Offline settings lifecycle failed.")
            # AP-FINAL-CONNECTION-R03 (WP9): areas Client/Server with their pages.
            areas = page.catalog.tree.root.children
            settings_areas = {area.label: [child.label for child in area.children] for area in areas}
            tabs_count = sum(len(area.children) for area in areas)
            expected_areas = {
                "area.client": ("tab.connection", "tab.audio", "tab.general", "tab.appearance",
                                "tab.feedback", "tab.diagnostics"),
                "area.server": ("tab.session", "tab.admin"),
            }
            actual_areas = {area.id: tuple(child.id for child in area.children) for area in areas}
            require(list(actual_areas) == list(expected_areas) and actual_areas == expected_areas,
                    "Settings tab inventory does not match the approved C3 layout.")

            page.navigate_to("connection.target")
            wait(lambda: page.findChild(ServerConnectionEditor) is not None)
            editor = page.findChild(ServerConnectionEditor)
            address = editor.findChild(QLineEdit)
            button = next(item for item in editor.findChildren(QPushButton) if item.text() == "Testen")
            original_address, original_url = address.text(), desktop.config.server.url
            address.selectAll()
            QTest.keyClicks(address, "wss://probe.example.test:8443")
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            wait(lambda: "Server erreichbar und kompatibel" in editor._result.text())
            require(bridge.connection_probes == [("wss://probe.example.test:8443", "/ws/v2")]
                    and desktop.config.server.url == original_url,
                    "The packaged Test button did not make an isolated candidate probe.")
            address.selectAll()
            QTest.keyClicks(address, original_address)

            page.navigate_to("feedback.event_sounds")
            wait(lambda: page.findChild(EventSoundsEditor) is not None)
            page.navigate_to("feedback.led_rules")
            wait(lambda: page.findChild(LefxRulesEditor) is not None and page._lefx_catalogue is not None)
            catalogue = page._lefx_catalogue
            targets = tuple(config.feedback_mappings.led_targets())
            require(bool(catalogue.entries()) and bool(targets), "LEFX has no effects or default targets.")
            for target in targets:
                catalogue.resolve(target)

            key = "local.v2_overlay.visible"
            wait(lambda: page.session.access(page.session.element(key)).editable)
            wanted = not desktop.config.v2_overlay.visible
            page.session.edit(key, wanted)
            report = page.apply()
            wait(lambda: report.finished)
            require(report.ok and desktop.config.v2_overlay.visible == wanted
                    and overlay.is_visible() == wanted, "Settings apply result was not adopted.")
            bridge.apply_status = "local_apply_failed"
            page.session.edit(key, not wanted)
            report = page.apply()
            wait(lambda: report.finished)
            require(not report.ok and desktop.config.v2_overlay.visible == wanted
                    and overlay.is_visible() == wanted, "Settings apply failure was misreported.")
            diagnostic = []
            require(desktop.settings_host.clear_diagnostics(lambda *outcome: diagnostic.append(outcome)),
                    "Diagnostics action could not be started.")
            wait(lambda: diagnostic)
            require(diagnostic == [(True, "3 Diagnoseeinträge gelöscht.")], "Diagnostics completion was lost.")

            page.logs_requested.emit()
            require(window.current_page == MainPage.LOGS and desktop.log_page.isVisible()
                    and desktop.log_window is None, "Logs link did not navigate to the embedded page.")
            page._confirm = lambda _: False
            window.close()
            require(window.isVisible(), "Window closed despite a dirty draft and cancellation.")
            page._confirm = lambda _: True
            window.close()
            require(not window.isVisible() and not page.is_dirty(), "Approved close did not discard drafts.")
            desktop.tray.settings_action.trigger()
            wait(lambda: page.active)
            require(page.isVisible() and not desktop.hotkeys._registered_ids, "Settings failed to reopen in isolation.")
            return dict(mainTabs=list(PAGE_LABELS.values()), settingsTabs=tabs_count, settingsAreas=settings_areas,
                        settingsVisible=True,
                        lefxEntries=len(catalogue.entries()), lefxTargets=len(targets),
                        localApply=True, applyFailure=True, diagnostics=True, closeReopen=True, embeddedLogs=True,
                        overlayVisible=True, overlayTranscript=True, sharedTrayMenu=True, icon=True,
                        watchdogRefresh=True, idleTerminal=True, contradictoryTerminalSilent=True,
                        connectionTestButton=True, dynamicSettingsWidgetVersion=settings_widget_version)
        finally:
            desktop.shutdown()
            qt.processEvents()

def run_probe(output: Path | None = None, server_url: str | None = None):
    from PySide6.QtCore import QUrl
    from PySide6.QtMultimedia import QAudioDecoder, QMediaDevices, QSoundEffect
    from PySide6.QtWidgets import QApplication
    from voice_stt_client.ui.feedback import resolve_sound_asset

    qt = QApplication.instance() or QApplication([])
    audio_output_available = bool(QMediaDevices.audioOutputs())
    config = AppConfig._load_single(DEFAULT_CONFIG_PATH)
    sounds, effects = {}, []
    try:
        for name, value in vars(config.feedback).items():
            if name.endswith('_sound') and value:
                path = resolve_sound_asset(value)
                with wave.open(str(path), 'rb') as sound:
                    if sound.getnframes() <= 0:
                        raise RuntimeError('Empty sound asset')
                if audio_output_available:
                    effect = QSoundEffect()
                    effect.setSource(QUrl.fromLocalFile(str(path.resolve())))
                    effects.append(effect)
                else:
                    # A CI desktop may have no audio output. Decode the real
                    # asset through Qt instead of requiring playback hardware.
                    decoder = QAudioDecoder()
                    decoded = {'frames': 0, 'finished': False, 'error': False}
                    def read_buffer():
                        decoded['frames'] += decoder.read().frameCount()
                    decoder.bufferReady.connect(read_buffer)
                    decoder.finished.connect(lambda: decoded.update(finished=True))
                    decoder.error.connect(lambda *_: decoded.update(error=True))
                    decoder.setSource(QUrl.fromLocalFile(str(path.resolve())))
                    try:
                        decoder.start()
                        deadline = time.monotonic() + 10
                        while not (decoded['finished'] or decoded['error']) and time.monotonic() < deadline:
                            qt.processEvents()
                            time.sleep(.01)
                        if decoded['error'] or not decoded['finished'] or decoded['frames'] <= 0:
                            raise RuntimeError('Qt sound decoder failed: ' + decoder.errorString())
                    finally:
                        decoder.stop()
                        decoder.deleteLater()
                        qt.processEvents()
                sounds[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        # Loading uses Qt's real multimedia backend without audibly playing.
        deadline = time.monotonic() + 10
        while any(x.status() == QSoundEffect.Status.Loading for x in effects) and time.monotonic() < deadline:
            qt.processEvents()
            time.sleep(.01)
        if any(x.status() != QSoundEffect.Status.Ready for x in effects):
            raise RuntimeError('Qt sound assets failed to load')
        resource_hashes = {}
        for relative in ('resources/protocol-v2-vectors.json', 'resources/protocol-v2-client-fixtures.json',
                         'resources/protocol-v2-provenance.json', 'ui/settings_v2/resources/catalog_bindings.json',
                         'ui/settings_v2/resources/layout.json'):
            name = Path(relative).name
            content = resources.files('voice_stt_client').joinpath(*relative.split('/')).read_bytes()
            json.loads(content)
            resource_hashes[name] = hashlib.sha256(content).hexdigest()
        hello = p.build_hello(clientVersion=__version__, clientCommit=__commit__, clientRunId=p.new_id(),
            manual=True, wakeWord=False, wakeWordIds=[], suppressManual=True, suppressWakeWord=True)
        from voice_stt_client.core.data_paths import LAYOUT
        from voice_stt_client.ui.app_identity import application_icon, application_icon_path
        icon = application_icon()
        # Reports, never creates: the probe must not touch a user data location.
        distribution = dict(variant=LAYOUT.variant, major=LAYOUT.major, dataHome=str(LAYOUT.home),
            dataHomeExists=LAYOUT.home.exists(), executable=str(Path(sys.executable).resolve()),
            credentialPrefix=LAYOUT.credential_prefix,
            iconSha256=hashlib.sha256(application_icon_path().read_bytes()).hexdigest(),
            iconSizes=sorted(size.width() for size in icon.availableSizes()))
        result = dict(result='PASS', version=__version__, buildIdentity=BUILD_IDENTITY,
            distribution=distribution,
            packageRoot=str(Path(__file__).resolve().parent), cwd=str(Path.cwd()),
            frozen=bool(getattr(sys, 'frozen', False)), configUrl=config.server.url,
            sounds=sounds, resources=resource_hashes, hello=hello.to_mapping(),
            gui=dict(platform=qt.platformName(),
                audioOutputAvailable=audio_output_available,
                soundLoadMode='QSoundEffect' if audio_output_available else 'QAudioDecoder',
                playbackTest='NOT_RUN', **composed_gui_probe(qt, config)))
        if server_url:
            result['network'] = asyncio.run(network_probe(server_url))
            result['desktop'] = desktop_probe(server_url, qt, config)
        if output:
            Path(output).write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
        return result
    finally:
        for effect in effects:
            effect.stop()
            effect.deleteLater()
        qt.processEvents()
