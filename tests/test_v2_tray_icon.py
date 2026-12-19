"""V2 tray decisions, readiness and legacy circle compatibility."""

from dataclasses import replace
from types import SimpleNamespace
import unittest

from PySide6.QtCore import QCoreApplication, QEvent, QSize
from PySide6.QtWidgets import QApplication

from tests.test_v2_main_window import demo_runtime as overview_runtime
from voice_stt_client.core.activation_mirror import InputView, MirrorState
from voice_stt_client.core.event_models import EventConnectionState, FeedbackSource, FeedbackState
from voice_stt_client.core.feedback_mapping import FeedbackRule
from voice_stt_client.core.feedback_reducer import FeedbackDecision
from voice_stt_client.core.protocol_v2 import InputPhase
from voice_stt_client.core.v2_feedback import project_feedback
from voice_stt_client.ui.feedback import V2FeedbackOutput
from voice_stt_client.ui.presentation import IndicatorColor
from voice_stt_client.ui.tray import TrayController, create_status_icon


def demo_runtime(*args, wake=False, **kwargs):
    return overview_runtime(*args, wake=wake, **kwargs)


def make_tray(*, dynamic=True, **actions):
    callbacks = dict.fromkeys(("on_toggle", "on_reinsert_last", "on_reinsert_entry",
                               "on_request_history", "on_quit"), lambda *_: None)
    callbacks.update(actions)
    return TrayController(**callbacks, dynamic_v2_icon=dynamic)


def make_output(tray):
    return V2FeedbackOutput(tray=tray, overlay=SimpleNamespace(apply_feedback_snapshot=lambda _: None),
                            sound=None, led=None)


def decision_for(view, revision):
    snapshot = project_feedback(view.mirror, revision, log_state=EventConnectionState.LIVE)
    if not view.ready and snapshot.availability == MirrorState.READY:
        snapshot = replace(snapshot, availability=view.transport, manual_available=False)
    return FeedbackDecision(FeedbackState.IDLE, FeedbackSource.DOMAIN, FeedbackRule(),
                            revision=revision, snapshot=snapshot, persistent=True)


def disconnected(view):
    return replace(view, ready=False, session_id=None,
                   mirror=replace(view.mirror, input=InputView(), state=MirrorState.DISCONNECTED))


def center(icon, size=32):
    return icon.pixmap(QSize(size, size), 1.0).toImage().pixelColor(size // 2, size // 2)


class TestV2TrayIcon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.mute_calls = []
        self.tray = make_tray(on_toggle_mute=self.mute_calls.append)
        self.output = make_output(self.tray)
        self.addCleanup(self.tray.hide)
        self.addCleanup(self.tray.dispose_v2_icon)
        self.addCleanup(self.output.close)
        self.output_errors = []
        self.output.failure.connect(self.output_errors.append)
        self.addCleanup(self.assertEqual, self.output_errors, [])

    @property
    def controller(self):
        return self.tray._v2_icon._controller

    def feed(self, view, revision):
        self.tray.update_v2_runtime_view(view)
        decision = decision_for(view, revision)
        self.output.apply(decision)
        return decision

    def assert_look(self, color, animation="none"):
        self.assertEqual(self.controller.appearance.animation, animation)
        self.assertEqual(self.controller.appearance.background_color, color.value.upper())
        self.assertEqual(center(self.tray.tray.icon()).alpha(), 255)

    def recover(self, phase=InputPhase.IDLE):
        first = demo_runtime()
        self.feed(first, 1)
        self.feed(disconnected(first), 2)
        current = demo_runtime(phase, generation=2, session="recovered")
        decision = self.feed(current, 1)
        return current, decision

    def test_startup_and_bare_transport_never_blink(self):
        self.assert_look(IndicatorColor.YELLOW)
        first = demo_runtime()
        for transport in ("connecting", "accepting", "configuring"):
            self.feed(replace(first, transport=transport, ready=False), 1)
            self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        self.tray.update_v2_runtime_view(first)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        self.output.apply(decision_for(first, 2))
        self.assert_look(IndicatorColor.DARK_GREEN)

    def test_recovery_requires_confirmed_audio_and_preserves_existing_color(self):
        first = demo_runtime(InputPhase.SEGMENT_ACTIVE)
        self.feed(first, 1)
        self.assert_look(IndicatorColor.GREEN)
        self.feed(disconnected(first), 2)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        self.assertFalse(self.tray.toggle_action.isEnabled())
        current = demo_runtime(generation=2, session="fresh", audio=False)
        self.feed(replace(current, transport="configuring", ready=False), 1)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        self.feed(current, 2)
        self.assert_look(IndicatorColor.YELLOW)
        confirmed = demo_runtime(InputPhase.SEGMENT_ACTIVE, generation=2, session="fresh")
        self.feed(confirmed, 3)
        self.assert_look(IndicatorColor.GREEN, "blink_triple")

    def test_duplicate_replay_and_stale_session_generation_revision_do_not_restart(self):
        current, decision = self.recover()
        start = self.controller._start_ms
        finished = []
        self.controller.animationFinished.connect(lambda: finished.append(True))
        stale_range = demo_runtime(InputPhase.SEGMENT_ACTIVE, generation=2, session="stale")
        self.output.apply(decision_for(demo_runtime(), 20))
        self.output.apply(decision_for(stale_range, 20))
        self.output.apply(decision)
        self.feed(current, 2)
        self.output.apply(replace(decision_for(current, 50), replay=True))
        self.assertEqual(self.controller._start_ms, start)
        self.controller._clock = lambda: start + 1200
        self.controller._on_timeout()
        self.assertEqual(finished, [True])
        self.feed(current, 3)
        self.assertFalse(self.controller.is_animating)
        self.assertEqual(self.controller._start_ms, start)

    def test_waiting_and_followup_keep_white_rim_but_cancel_blink(self):
        current, _ = self.recover(InputPhase.WAITING_FIRST_SPEECH)
        blink = self.controller
        self.assert_look(IndicatorColor.DARK_GREEN, "blink_triple")
        self.assertEqual(blink.renderer.graphic_set, None)
        followup = replace(current, mirror=replace(current.mirror,
            input=replace(current.mirror.input, phase=InputPhase.FOLLOWUP_WAIT)))
        self.tray.update_v2_runtime_view(followup)
        self.assertFalse(blink.is_animating)
        # An older scope/revision must leave both circle and menu unchanged.
        self.output.apply(decision_for(current, 0))
        self.output.apply(decision_for(followup, 2))
        self.assert_look(IndicatorColor.DARK_GREEN)
        self.assertEqual(self.tray.status_action.text(), "Wartet auf Fortsetzung")

    def test_second_loss_interrupts_blink_and_earns_one_new_cue(self):
        current, _ = self.recover()
        finished = []
        self.controller.animationFinished.connect(lambda: finished.append(True))
        self.feed(disconnected(current), 2)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        third = demo_runtime(generation=3, session="third")
        self.feed(third, 1)
        self.assert_look(IndicatorColor.DARK_GREEN, "blink_triple")
        self.assertEqual(finished, [])

    def test_cancelled_retry_and_target_switch_discard_recovery(self):
        first = demo_runtime()
        self.feed(first, 1)
        down = disconnected(first)
        self.feed(down, 2)
        self.tray.update_v2_runtime_view(replace(down, transport="closed"))
        self.assert_look(IndicatorColor.YELLOW)
        current = demo_runtime(generation=2, session="other")
        self.feed(current, 1)
        self.assert_look(IndicatorColor.DARK_GREEN)
        self.feed(disconnected(current), 2)
        new_endpoint = replace(demo_runtime(generation=3, session="new-target"),
                               endpoint="wss://other.example.test/ws/v2")
        self.tray.update_v2_runtime_view(replace(new_endpoint, transport="configuring", ready=False))
        self.output.apply(decision_for(current, 3))
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        self.feed(new_endpoint, 1)
        self.assert_look(IndicatorColor.DARK_GREEN)

    def test_routine_confirmed_mirror_refresh_and_audio_only_loss_do_not_blink(self):
        first = demo_runtime()
        self.feed(first, 1)
        refresh = replace(first, ready=False, mirror=replace(first.mirror, snapshot_pending=True))
        self.feed(refresh, 2)
        self.assert_look(IndicatorColor.YELLOW)
        self.feed(first, 3)
        self.assert_look(IndicatorColor.DARK_GREEN)
        self.feed(demo_runtime(audio=False), 4)
        self.assert_look(IndicatorColor.YELLOW)
        self.feed(first, 5)
        self.assert_look(IndicatorColor.DARK_GREEN)

    def test_confirmed_mirror_resync_can_recover_within_the_same_session(self):
        first = demo_runtime()
        self.feed(first, 1)
        resync = replace(first, ready=False, mirror=replace(first.mirror, state=MirrorState.RESYNCING))
        self.feed(resync, 2)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        self.feed(first, 3)
        self.assert_look(IndicatorColor.DARK_GREEN, "blink_triple")

    def test_both_paused_stay_gray_and_resume_without_a_late_cue(self):
        first = demo_runtime()
        self.feed(first, 1)
        self.feed(disconnected(first), 2)
        current = demo_runtime(generation=2, session="paused")
        trigger = dict(current.mirror.trigger, suppressed={"manual": True, "wakeWord": True},
                       effective={"manual": False, "wakeWord": False})
        self.feed(replace(current, mirror=replace(current.mirror, trigger=trigger)), 1)
        self.assert_look(IndicatorColor.GRAY)
        self.feed(current, 2)
        self.assert_look(IndicatorColor.DARK_GREEN)

    def test_idle_icon_tracks_confirmed_wake_without_a_dictation(self):
        combinations = ((True, False, False), (True, True, False), (True, True, True),
                        (False, True, False), (False, False, False))
        for revision, (manual, wake, paused) in enumerate(combinations, 1):
            with self.subTest(manual=manual, wake=wake, paused=paused):
                self.feed(demo_runtime(manual=manual, wake=wake, paused=paused), revision)
                expected = IndicatorColor.DARK_BLUE if wake and not paused else IndicatorColor.DARK_GREEN
                self.assert_look(expected)
                self.assertEqual(center(self.tray.tray.icon()).name(), expected.value)
                self.assertEqual(self.tray.toggle_action.isEnabled(), manual)

    def test_wake_idle_recovery_keeps_blue_and_one_recovery_cue(self):
        prior = demo_runtime(wake=True)
        self.feed(prior, 1)
        self.assert_look(IndicatorColor.DARK_BLUE)
        self.feed(disconnected(prior), 2)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        current = demo_runtime(generation=2, session="new-wake", wake=True)
        self.feed(current, 1)
        self.assert_look(IndicatorColor.DARK_BLUE, "blink_triple")
        self.feed(replace(current, mirror=replace(current.mirror, audio_available=False)), 2)
        self.assert_look(IndicatorColor.YELLOW)

    def test_mute_interrupts_blink_and_unmute_does_not_repeat_it(self):
        current, _ = self.recover()
        self.tray.set_muted(True)
        self.assertTrue(self.tray.mute_action.isChecked())
        self.assertFalse(self.controller.is_animating)
        self.assertEqual(self.mute_calls, [])
        muted = replace(current, microphone_muted=True, mirror=replace(current.mirror, audio_available=False))
        self.feed(muted, 2)
        self.assert_look(IndicatorColor.YELLOW)
        self.tray.set_muted(False)
        self.feed(current, 3)
        self.assert_look(IndicatorColor.DARK_GREEN)

    def test_concrete_retry_stops_reconnect_pulse_shows_static_red_and_recovers_once(self):
        from voice_stt_client.core.v2_connection_diagnosis import ConnectionCheck, ConnectionIssue
        from voice_stt_client.core.v2_transport import RetryActivity, TransportStatus, V2TransportState

        current, _ = self.recover()
        down = disconnected(current)
        self.feed(down, 2)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")
        issue = ConnectionIssue(ConnectionCheck.HELLO, "protocol_incompatible")
        red = TransportStatus(V2TransportState.BACKOFF, down.generation, issue.code, .5, issue, RetryActivity.WAITING)
        self.feed(replace(down, reason=issue.code, connection=red), 3)
        self.assert_look(IndicatorColor.RED)
        self.assertFalse(self.controller.is_animating)
        recovered = demo_runtime(generation=3, session="recovered")
        self.feed(recovered, 1)
        self.assert_look(IndicatorColor.DARK_GREEN, "blink_triple")

    def test_worker_fatal_stops_blink_and_remains_red_after_blocked_view(self):
        current, _ = self.recover()
        self.assert_look(IndicatorColor.DARK_GREEN, "blink_triple")
        self.tray.set_fatal_icon()
        self.feed(replace(disconnected(current), transport="blocked"), 2)
        self.assert_look(IndicatorColor.RED)
        self.assertFalse(self.controller.is_animating)

    def test_dispose_drops_queued_feedback_and_stops_pulse(self):
        first = demo_runtime()
        self.feed(first, 1)
        self.feed(disconnected(first), 2)
        self.output.decision_received.emit(decision_for(first, 3))
        self.output.close()
        self.tray.dispose_v2_icon()
        QCoreApplication.sendPostedEvents(self.output, QEvent.Type.MetaCall)
        self.assertTrue(self.controller.is_disposed)
        self.assertFalse(self.controller.is_animating)
        self.assert_look(IndicatorColor.YELLOW, "pulse_slow")

    def test_static_circle_matches_legacy_pixmaps_and_v1_actions(self):
        for rev, (phase, color, border) in enumerate((
            (InputPhase.IDLE, IndicatorColor.DARK_GREEN, None),
            (InputPhase.WAITING_FIRST_SPEECH, IndicatorColor.DARK_GREEN, "#ffffff"),
            (InputPhase.SEGMENT_ACTIVE, IndicatorColor.GREEN, None),
        ), 1):
            self.feed(demo_runtime(phase), rev)
            reference = create_status_icon(color, border_color=border)
            for size in (16, 20, 24, 32):
                target = QSize(size, size)
                self.assertEqual(self.tray.tray.icon().pixmap(target, 1.0).toImage(),
                                 reference.pixmap(target, 1.0).toImage())
        invoked = []
        old = make_tray(dynamic=False, on_toggle=lambda: invoked.append("toggle"))
        self.addCleanup(old.hide)
        self.assertIsNone(old._v2_icon)
        old.toggle_action.trigger()
        self.assertEqual(invoked, ["toggle"])
        old.set_fatal_icon()
        self.assertEqual(center(old.tray.icon()).name(), IndicatorColor.RED.value)
