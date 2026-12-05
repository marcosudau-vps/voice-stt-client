"""V2 composition with the released Qt widget and synthetic host facts."""

from copy import deepcopy
from dataclasses import asdict, replace
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from voice_stt_client.ui.floating_overlay import MenuAction, MenuSubmenu

from tests.test_obs050_ui import QtTestCase
from tests.test_ui_application import FakeBridge, FakeGuard, FakeHotkeyBackend, FakeLedFeedback
from tests.test_v2_main_window import demo_runtime
from tests.test_v2_tray_icon import decision_for, disconnected
from voice_stt_client.core.activation_mirror import ActivationView, FinalResult, InputView, SegmentView
from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.controller import CommandResult
from voice_stt_client.core.history import HistoryEntry
from voice_stt_client.core.protocol_v2 import InputPhase, new_id
from voice_stt_client.core.settings_metadata import ApplyPolicy
from voice_stt_client.core.v2_controls import ControlConfig, DuplicateControlHotkey
from voice_stt_client.core.v2_profile import V2Profile, migrate_profile
from voice_stt_client.ui.presentation import FeedbackPresentation, IndicatorColor
from voice_stt_client.ui.v2_application import V2DesktopApplication


def composed_frame(*, live=(), phase=InputPhase.IDLE, foreground=None, segments=(), finals=(),
                   generation=1, publication=1, wake=True):
    view = demo_runtime(phase, generation=generation, wake=wake)
    mirror = replace(view.mirror, last_event_seq=publication, input=InputView(phase, foreground),
                     activations={entry.activation_id: entry for entry in live},
                     segments={entry.segment_id: entry for entry in segments})
    return replace(view, mirror=mirror, publication=publication, confirmed_finals=tuple(finals))


class PreferenceBridge(FakeBridge):
    def __init__(self):
        super().__init__()
        self.accept = True
        self.failure = 'local_apply_failed'
        self.candidates = []

    def apply_runtime_config(self, candidate, *, settings_correlation_id=None, done=None):
        self.candidates.append(deepcopy(candidate))
        if self.accept:
            candidate.save_user()
        result = CommandResult(self.accept, 'applied' if self.accept else self.failure)
        QTimer.singleShot(0, self, lambda: done(result))
        return True


class OverlayCompositionTests(QtTestCase):
    def make_desktop(self, *, hotkeys=None, **appearance):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = AppConfig()
        config._config_source_path = Path(folder.name) / 'config.yaml'
        config.v2_overlay.appearance.update(animations='off', **appearance)
        config.v2_overlay.center = (270, 235)
        if hotkeys is not None:
            config.v2_profile = asdict(V2Profile(controls=asdict(hotkeys)))
        bridge, backend = PreferenceBridge(), FakeHotkeyBackend()
        desktop = V2DesktopApplication(self.application, config, FakeGuard(), bridge=bridge,
                                       hotkey_backend=backend, led_feedback=FakeLedFeedback())
        self.addCleanup(desktop.shutdown)
        self.assertTrue(desktop.start())
        return desktop, bridge, backend

    def publish(self, bridge, view, *, feedback=True):
        bridge.snapshot_changed.emit(view)
        if feedback:
            bridge.feedback_decision_received.emit(decision_for(view, view.publication))
        self.application.processEvents()

    def test_idle_terminals_reach_the_production_overlay_once_at_status_priority(self):
        from tests.test_v2_feedback import DomainFeedback
        from voice_stt_client.core import protocol_v2 as p
        from voice_stt_client.core.v2_connection_diagnosis import ConnectionCheck, ConnectionIssue
        from voice_stt_client.core.v2_transport import TransportStatus, V2TransportState

        T = p.EventType
        d = DomainFeedback()
        d.setUp()
        desktop, bridge, _ = self.make_desktop()
        widget = desktop.overlay.widget
        real_show = desktop.overlay.show_feedback

        def emit(decisions, **state):
            view = replace(demo_runtime(session=d.m.session_id), mirror=d.m.view, **state)
            bridge.snapshot_changed.emit(view)
            for decision in decisions:
                bridge.feedback_decision_received.emit(decision)
            self.application.processEvents()

        def close_input(aid, sequence):
            d.start(aid, sequence=sequence)
            d.send(T.RECORDING_STARTED, aid=aid, sid=p.new_id(), segment_sequence=sequence)
            emit(d.send(T.INPUT_CLOSED, aid=aid, acceptedSegmentCount=1))
            return next(s.segment_id for s in d.m.view.segments.values() if s.activation_id == aid)

        with patch.object(desktop.overlay, 'show_feedback', wraps=real_show) as shown:
            for sequence, (kind, expected) in enumerate((
                (T.COMPLETED, 'Transkription abgeschlossen'),
                (T.DISCARDED, 'Wartet auf Hotkey'),
                (T.FAILED, 'Aktion fehlgeschlagen'),
                (T.ACTIVATION_CANCELLED, 'Wartet auf Hotkey'),
                (T.ACTIVATION_FAILED, 'Aktion fehlgeschlagen'),
            ), 1):
                with self.subTest(kind=kind):
                    aid = p.new_id()
                    sid = close_input(aid, sequence)
                    fields = {'text': 'synthetic'} if kind == T.COMPLETED else {}
                    decisions = d.send(kind, aid=aid, sid=sid, segment_sequence=sequence, **fields)
                    emit(decisions[:1])
                    before = widget._circle._appearance
                    count = shown.call_count
                    emit(decisions[1:])
                    self.assertEqual(replace(widget._circle._appearance, tooltip=''), replace(before, tooltip=''))
                    self.assertIn(expected, widget._circle.toolTip())
                    emit(decisions)
                    self.assertEqual(shown.call_count, count + 1)
                    desktop.overlay._clear_hint()

        aid = p.new_id()
        sid = close_input(aid, 6)
        new = p.new_id()
        emit(d.start(new, sequence=7))
        old = d.send(T.COMPLETED, aid=aid, sid=sid, segment_sequence=6, text='synthetic old')
        emit(old)
        self.assertNotIn('Transkription abgeschlossen', widget._circle.toolTip())
        emit(d.send(T.INPUT_CLOSED, aid=new, acceptedSegmentCount=0))
        emit(old)
        self.assertNotIn('Transkription abgeschlossen', widget._circle.toolTip())
        for sequence, blocked in enumerate((
            {'microphone_muted': True},
            {'ready': False, 'transport': 'backoff'},
            {'ready': False, 'transport': 'backoff', 'connection': TransportStatus(
                V2TransportState.BACKOFF, 1, issue=ConnectionIssue(ConnectionCheck.HELLO, 'session_rejected'))},
        ), 8):
            aid = p.new_id()
            sid = close_input(aid, sequence)
            emit(d.send(T.COMPLETED, aid=aid, sid=sid, segment_sequence=sequence, text='synthetic blocked'),
                 **blocked)
            self.assertNotIn('Transkription abgeschlossen', widget._circle.toolTip())

        aid = p.new_id()
        sid = close_input(aid, 11)
        decisions = d.send(T.COMPLETED, aid=aid, sid=sid, segment_sequence=11, text='synthetic no app')
        emit([decisions[0], replace(decisions[1], rule=replace(decisions[1].rule, app=None))])
        self.assertNotIn('Transkription abgeschlossen', widget._circle.toolTip())

    def test_appearance_priority_and_recovery_edges(self):
        desktop, bridge, _ = self.make_desktop()
        widget = desktop.overlay.widget
        phases = {
            InputPhase.IDLE: ('#103C85', '#FFFFFF', 'none'),
            InputPhase.WAITING_FIRST_SPEECH: ('#A9DDF8', '#B45309', 'breathe'),
            InputPhase.SEGMENT_ACTIVE: ('#A9DDF8', '#FFC24D', 'glow'),
            InputPhase.FOLLOWUP_WAIT: ('#A9DDF8', '#B45309', 'breathe'),
            InputPhase.CLOSING_INPUT: ('#103C85', '#B45309', 'spin'),
        }
        for revision, (phase, expected) in enumerate(phases.items(), 1):
            with self.subTest(phase=phase):
                view = replace(demo_runtime(phase, paused=True), publication=revision)
                self.publish(bridge, view)
                appearance = widget._circle._appearance
                self.assertEqual((appearance.background_color, appearance.symbol_color, appearance.effect), expected)

        view = replace(demo_runtime(wake=False), publication=6)
        self.publish(bridge, view)
        self.assertEqual(widget._circle._appearance.background_color, '#087A38')
        desktop.tray.mute_action.trigger()
        self.assertTrue(widget._circle._appearance.symbol_ext)
        self.assertEqual(widget._circle._appearance.background_color, '#C7CCD2')
        lost = replace(disconnected(view), transport='backoff', publication=7)
        self.publish(bridge, lost, feedback=False)
        self.assertEqual(widget._circle._appearance.background_color, '#FFDD32')
        desktop.tray.mute_action.trigger()
        first_ready = replace(demo_runtime(generation=2), publication=8)
        self.publish(bridge, first_ready)
        self.assertEqual(widget._circle._appearance.effect, 'none')  # muted loss
        self.publish(bridge, replace(disconnected(first_ready), transport='backoff', publication=9), feedback=False)
        self.assertEqual(widget._circle._appearance.effect, 'spin')
        recovered = replace(demo_runtime(generation=3), publication=10)
        with patch.object(widget._circle, '_restart_effect', wraps=widget._circle._restart_effect) as restarted:
            self.publish(bridge, recovered)
            self.publish(bridge, recovered)  # replay cannot emit another one-shot
            self.assertEqual(widget._circle._appearance.effect, 'confirm')
            self.assertEqual(restarted.call_count, 1)
        from voice_stt_client.core.v2_connection_diagnosis import ConnectionCheck, ConnectionIssue
        from voice_stt_client.core.v2_transport import RetryActivity, TransportStatus, V2TransportState
        issue = ConnectionIssue(ConnectionCheck.HELLO, "session_rejected")
        red = TransportStatus(V2TransportState.BACKOFF, recovered.generation, issue.code, .5, issue, RetryActivity.WAITING)
        blocked = replace(disconnected(recovered), connection=red, publication=11)
        self.publish(bridge, blocked, feedback=False)
        self.assertEqual(widget._circle._appearance.effect, 'none')
        self.assertEqual(widget._circle._appearance.background_color, '#CE2028')
        self.assertIn('Sitzung abgelehnt', widget._circle.toolTip())
        self.publish(bridge, replace(demo_runtime(generation=4), publication=12))
        self.assertEqual(widget._circle._appearance.effect, 'confirm')
        bridge.fatal_error.emit('synthetischer Core-Ausfall')
        self.application.processEvents()
        self.publish(bridge, replace(demo_runtime(generation=5), publication=13))
        self.assertEqual(widget._circle._appearance.background_color, '#CE2028')
        self.assertIn('Client-Kern ausgefallen', widget._circle.toolTip())

    def test_overlap_partials_finals_and_confirmed_linger(self):
        desktop, bridge, _ = self.make_desktop(linger_s=0.1)
        widget = desktop.overlay.widget
        a, b, c = ActivationView('A', 1), ActivationView('B', 2), ActivationView('C', 3)
        sa = SegmentView('A', 'a', 1, preview='erste Vor')
        sb = SegmentView('B', 'b', 2, preview='zweite Vor')
        first = composed_frame(live=[a], phase=InputPhase.SEGMENT_ACTIVE, foreground='A', segments=[sa])
        self.publish(bridge, first)
        self.assertEqual(widget.transcript_text(), 'erste Vor')
        self.assertEqual(widget.open_reason(), 'auto')
        self.assertTrue(widget.diagnostics()['panel_input_transparent'])

        a = replace(a, input_closed=True, status='draining', accepted_count=1)
        b = replace(b, input_closed=True, status='draining', accepted_count=1)
        both = composed_frame(live=[a, b, c], publication=2, phase=InputPhase.SEGMENT_ACTIVE, foreground='C',
                              segments=[sb, replace(sa, preview='erste Vorschau')])
        self.publish(bridge, both)
        self.assertEqual(widget.transcript_text(), 'erste Vorschau zweite Vor')
        self.assertEqual(widget._circle._appearance.symbol_color, '#FFC24D')

        done_b = replace(b, status='completed', terminal_count=1)
        done_c = replace(c, input_closed=True, status='completed')
        final_b = FinalResult(both.session_id, 'B', 'b', 2, 'zweites Final', new_id(), 3)
        drain = composed_frame(live=[a, done_b, done_c], publication=3,
                               segments=[sa, replace(sb, status='completed', preview=None)], finals=[final_b])
        self.publish(bridge, drain)
        self.pump(.16)
        self.assertTrue(widget.is_expanded(), 'A is still draining')
        self.assertEqual(widget._circle._appearance.symbol_color, '#B45309')
        self.publish(bridge, first)  # old RuntimeView with old text and activation
        self.assertEqual(widget.transcript_text(), 'erste Vor zweites Final')

        done_a = replace(a, status='completed', terminal_count=1)
        final_a = FinalResult(both.session_id, 'A', 'a', 1, 'erstes Final', new_id(), 4)
        finished = composed_frame(live=[done_a, done_b, done_c], publication=4,
                                  segments=[replace(sa, status='completed'), replace(sb, status='completed')],
                                  finals=[final_a])
        self.publish(bridge, finished)
        self.assertEqual(widget.transcript_text(), 'erstes Final zweites Final')
        self.assertTrue(widget.is_expanded())
        self.pump(.16)
        self.assertFalse(widget.is_expanded())
        self.publish(bridge, replace(finished, publication=5))
        self.assertFalse(widget.is_expanded())
        self.assertEqual(widget.transcript_text(), 'erstes Final zweites Final')

    def test_manually_expanded_overlay_closes_after_confirmed_dictation(self):
        desktop, bridge, _ = self.make_desktop(linger_s=0.1)
        widget = desktop.overlay.widget
        desktop.overlay.toggle_expanded()
        self.pump(.05)
        self.assertEqual(widget.open_reason(), 'manual')
        self.assertTrue(desktop.config.v2_overlay.expanded)
        a = ActivationView('A', 1)
        segment = SegmentView('A', 'a', 1, preview='Test')
        self.publish(bridge, composed_frame(live=[a], foreground='A',
                     phase=InputPhase.SEGMENT_ACTIVE, segments=[segment]))
        self.pump(.16)
        self.assertTrue(widget.is_expanded(), 'still recording')
        done = replace(a, input_closed=True, status='completed',
                       accepted_count=1, terminal_count=1)
        final = FinalResult('dummy-session', 'A', 'a', 1, 'Test abgeschlossen', new_id(), 2)
        self.publish(bridge, composed_frame(live=[done], publication=2,
                     segments=[replace(segment, status='completed')], finals=[final]))
        self.assertTrue(widget.is_expanded())
        self.pump(.25)
        self.assertFalse(widget.is_expanded())
        self.assertFalse(AppConfig.load(desktop.config._config_source_path).v2_overlay.expanded)

    def test_eviction_generation_and_server_switch_guard(self):
        desktop, bridge, _ = self.make_desktop(max_segments=2)
        widget = desktop.overlay.widget
        first = SegmentView('A', 'first', 1, preview='alt')
        activation = ActivationView('A', 1)
        for i in range(1, 69):
            items = [first] + [SegmentView('A', str(n), n + 1, preview=f'Wort{n}') for n in range(2, i + 1)]
            self.publish(bridge, composed_frame(live=[activation], foreground='A',
                         phase=InputPhase.SEGMENT_ACTIVE, publication=i, segments=items), feedback=False)
        current = widget.transcript_text()
        self.assertEqual(current, 'Wort67 Wort68')
        result = FinalResult('dummy-session', 'A', 'first', 1, 'darf nicht zurückkehren', new_id(), 69)
        self.publish(bridge, composed_frame(live=[activation], foreground='A', phase=InputPhase.SEGMENT_ACTIVE,
                     publication=69, finals=[result], segments=[first]), feedback=False)
        self.assertEqual(widget.transcript_text(), current)
        new = replace(demo_runtime(generation=2), publication=70, endpoint='wss://other.example.test/ws/v2')
        self.publish(bridge, new, feedback=False)
        self.assertEqual(widget.transcript_text(), '')
        self.publish(bridge, composed_frame(live=[activation], foreground='A',
                     phase=InputPhase.SEGMENT_ACTIVE, publication=71, segments=[first]), feedback=False)
        self.assertEqual(widget.transcript_text(), '')
        self.assertFalse(widget.is_expanded())

    def test_menu_hotkeys_persistence_and_rollback(self):
        keys = ControlConfig(overlay_toggle_key='Ctrl+F11', overlay_expand_key='Ctrl+F12')
        desktop, bridge, backend = self.make_desktop(hotkeys=keys)
        widget = desktop.overlay.widget
        self.assertEqual(V2Profile().controls['overlay_expand_key'], '')
        desktop.tray.set_history_entries([HistoryEntry('example', 'sess', 'seg', 1, 'Hallo', 5)])
        self.pump(.03)
        menu = widget.menu_entries
        self.assertTrue(any(isinstance(entry, MenuSubmenu) and entry.label == 'Neu verbinden' for entry in menu))
        history = next(entry for entry in menu if isinstance(entry, MenuSubmenu) and entry.label == 'Verlauf')
        self.assertEqual(history.items[0].action_id, 'tray.history.entry.example')
        self.assertTrue(any(isinstance(entry, MenuAction) and entry.action_id == 'tray.status'
                            and not entry.enabled for entry in menu))
        before = len(bridge.calls)
        widget.actionTriggered.emit('tray.history.entry.example')
        widget.actionTriggered.emit('tray.reconnect_server')
        widget.actionTriggered.emit('tray.mute')
        self.assertEqual(bridge.calls[before:], [('reinsert_entry', 'example'), 'reconnect_server', ('mute', True)])
        self.assertTrue(next(entry for entry in widget.menu_entries
                             if isinstance(entry, MenuAction) and entry.action_id == 'tray.mute').checked)

        ids = desktop.hotkeys.role_ids
        self.assertTrue(desktop.hotkeys.dispatch_hotkey_id(ids['overlay_expand']))
        self.assertEqual(widget.open_reason(), 'manual')
        self.assertTrue(desktop.hotkeys.dispatch_hotkey_id(ids['overlay_toggle']))
        self.assertFalse(widget.is_visible())
        self.pump(.04)
        saved = AppConfig.load(desktop.config._config_source_path)
        self.assertFalse(saved.v2_overlay.visible)
        self.assertTrue(saved.v2_overlay.expanded)
        self.assertTrue(saved.overlay.enabled)
        registrations = list(backend.registered)

        bridge.accept = False
        desktop.hotkeys.dispatch_hotkey_id(ids['overlay_toggle'])
        self.assertTrue(widget.is_visible())
        self.pump(.05)
        self.assertFalse(widget.is_visible())
        self.assertEqual(backend.registered, registrations)
        with self.assertRaises(DuplicateControlHotkey):
            ControlConfig(overlay_toggle_key='Ctrl+F11', overlay_expand_key='ctrl+f11')

    def test_hidden_and_manual_timeout_and_shutdown(self):
        desktop, bridge, _ = self.make_desktop(interaction_timeout_s=1)
        widget = desktop.overlay.widget
        desktop.overlay.toggle_visibility()
        segment = SegmentView('A', 'a', 1, preview='Leseprobe')
        view = composed_frame(live=[ActivationView('A', 1)], foreground='A',
                              phase=InputPhase.SEGMENT_ACTIVE, segments=[segment])
        self.publish(bridge, view)
        self.assertFalse(widget.is_visible())
        self.assertFalse(widget.is_expanded())
        self.assertEqual(widget.transcript_text(), 'Leseprobe')
        desktop.overlay.toggle_visibility()
        desktop.overlay.toggle_expanded()
        self.assertTrue(widget.is_expanded())
        widget.enter_interaction()
        widget._lifecycle.pointer_left()
        self.assertIn('interaction', widget.diagnostics()['active_timers'])
        self.pump(1.15)
        self.assertFalse(widget.is_interactive())
        self.assertTrue(widget.is_expanded())
        desktop.overlay.show_feedback(FeedbackPresentation(IndicatorColor.RED, 'Lokaler Hinweis', 60))
        self.assertIn('Lokaler Hinweis', widget._circle.toolTip())
        self.assertNotIn('Lokaler Hinweis', widget.transcript_text())
        self.pump(.12)
        self.assertNotIn('Lokaler Hinweis', widget._circle.toolTip())
        bridge.snapshot_changed.emit(replace(view, publication=2))
        desktop.shutdown()
        self.application.processEvents()
        self.assertTrue(widget.diagnostics()['disposed'])
        self.assertEqual(widget.diagnostics()['active_timers'], [])

    def test_hide_during_server_switch_stays_hidden_and_is_saved_on_completion(self):
        desktop, bridge, _ = self.make_desktop()
        bridge.accept = False
        bridge.failure = 'server_switch_in_progress'
        desktop.overlay.toggle_visibility()
        self.pump(.1)
        self.assertFalse(desktop.overlay.widget.is_visible())
        self.assertTrue(desktop.config.v2_overlay.visible)
        self.assertEqual(len(bridge.candidates), 1)
        bridge.accept = True
        bridge.command_completed.emit('switch_server', CommandResult(True, 'applied'))
        self.pump(.1)
        self.assertFalse(desktop.overlay.widget.is_visible())
        self.assertFalse(AppConfig.load(desktop.config._config_source_path).v2_overlay.visible)

    def test_visual_matrix_and_snapshot_evidence(self):
        desktop, bridge, backend = self.make_desktop()
        widget = desktop.overlay.widget
        registrations = list(backend.registered)
        evidence = os.environ.get('VOICE_STT_OVERLAY_SCREENSHOTS')
        self.publish(bridge, composed_frame(live=[ActivationView('A', 1)], foreground='A',
                     phase=InputPhase.SEGMENT_ACTIVE, segments=[SegmentView(
                         'A', 'a', 1, preview='Ein synthetischer Satz für die Overlay-Anzeige.')]))
        for theme, side, diameter in (('light', 'right', 80), ('dark', 'left', 112)):
            candidate = deepcopy(desktop.config)
            screen = QGuiApplication.primaryScreen().availableGeometry()
            candidate.v2_overlay.center = screen.center().toTuple()
            candidate.v2_overlay.appearance.update(theme=theme, expand_direction=side, circle_diameter=diameter,
                                                   panel_width=250)
            self.assertTrue(desktop.apply_settings_candidate(candidate, {ApplyPolicy.IMMEDIATE}))
            self.pump(.08)
            self.assertTrue(widget.is_expanded())
            self.assertEqual(widget.diagnostics()['panel_side'], side)
            self.assertEqual(widget._circle.diameter, diameter)
            self.assertEqual(widget.position().toTuple(), candidate.v2_overlay.center)
            if evidence:
                for part, window in (('circle', widget._circle), ('text', widget._panel)):
                    self.assertTrue(window.grab().save(str(Path(evidence) / f'{theme}-{side}-{part}.png')))
        self.assertEqual(backend.registered, registrations)

    def test_legacy_config_and_missing_new_hotkey_migrate_without_v1_loss(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'old.yaml'
            path.write_text('overlay:\n  enabled: false\n  width: 721\n  max_height: 120\n'
                            '  opacity: 0.41\n  position: top_left\n  text_color: "#cd6819"\n',
                            encoding='utf-8')
            cfg = AppConfig.load(path)
            self.assertFalse(cfg.v2_overlay.visible)
            self.assertEqual(cfg.v2_overlay.appearance['panel_width'], 721)
            self.assertEqual(cfg.v2_overlay.appearance['panel_opacity'], .41)
            self.assertEqual(cfg.v2_overlay.appearance['text_color'], '#cd6819')
            cfg.save_user()
            loaded = AppConfig.load(path)
            self.assertEqual(loaded.overlay, cfg.overlay)
            self.assertEqual(loaded.v2_overlay, cfg.v2_overlay)
        old_profile = asdict(V2Profile())
        old_profile['controls'].pop('overlay_expand_key')
        self.assertEqual(migrate_profile({'v2_profile': old_profile}).controls['overlay_expand_key'], '')
