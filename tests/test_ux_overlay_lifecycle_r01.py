"""Acceptance: automatic close after a confirmed dictation, also when expanded manually."""
import unittest
from voice_stt_client.ui.floating_overlay.lifecycle import Lifecycle, ManualScheduler, OpenReason, TIMER_LINGER


class Sink:
    def lifecycle_visible_changed(self, visible):
        pass
    def lifecycle_expanded_changed(self, expanded, animate):
        pass
    def lifecycle_interactive_changed(self, interactive):
        pass


class AutoCloseAcceptance(unittest.TestCase):
    def make(self, **kw):
        clock = ManualScheduler()
        life = Lifecycle(clock, Sink(), linger_ms=5000, interaction_ms=1000, **kw)
        life.show()
        return life, clock

    def test_idle_manual_expansion_stays_until_confirmed_dictation_end(self):
        life, clock = self.make()
        life.expand()
        clock.advance(30000)
        self.assertTrue(life.expanded)
        self.assertIs(life.open_reason, OpenReason.MANUAL)
        life.session_started()
        life.session_text()
        clock.advance(30000)
        self.assertTrue(life.expanded)
        self.assertFalse(clock.is_active(TIMER_LINGER))
        life.session_finished()
        clock.advance(4999)
        self.assertTrue(life.expanded)
        clock.advance(1)
        self.assertFalse(life.expanded)

    def test_interaction_delays_close_until_full_linger_after_exit(self):
        life, clock = self.make()
        life.expand()
        life.session_started()
        life.session_text()
        life.enter_interaction(pointer_inside=True)
        life.session_finished()
        clock.advance(10000)
        self.assertTrue(life.expanded)
        self.assertTrue(life.interactive)
        life.exit_interaction()
        clock.advance(4999)
        self.assertTrue(life.expanded)
        clock.advance(1)
        self.assertFalse(life.expanded)

    def test_new_session_invalidates_previous_close(self):
        life, clock = self.make()
        life.session_started()
        life.session_text()
        life.session_finished()
        clock.advance(1000)
        life.session_started()
        life.session_text()
        clock.advance(10000)
        self.assertTrue(life.expanded)
        life.session_finished()
        clock.advance(5000)
        self.assertFalse(life.expanded)

    def test_explicit_reopen_after_completion_cancels_pending_close(self):
        life, clock = self.make()
        life.session_started()
        life.session_text()
        life.session_finished()
        life.expand()
        clock.advance(10000)
        self.assertTrue(life.expanded)
        self.assertIs(life.open_reason, OpenReason.MANUAL)

    def test_auto_close_disabled_preserves_manual_opening(self):
        life, clock = self.make(auto_close=False)
        life.expand()
        life.session_started()
        life.session_text()
        life.session_finished()
        clock.advance(30000)
        self.assertTrue(life.expanded)

    def test_hide_clears_pending_close_without_reopening(self):
        life, clock = self.make()
        life.expand()
        life.session_started()
        life.session_text()
        life.session_finished()
        life.hide()
        clock.advance(30000)
        life.show()
        self.assertFalse(life.expanded)
