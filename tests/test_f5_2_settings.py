"""C2 regression for the declaration and session setup of the language field."""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dynamic_settings_widget import UNSET, SubmissionReport, WriteResult, WriteStatus

from tests import test_f3_settings_dsw
from voice_stt_client.core.server_profiles import ProfileWish, ServerProfileStore, default_session
from voice_stt_client.core.v2_runtime import V2Runtime
from voice_stt_client.ui import v2_application
from voice_stt_client.ui.quit_guard import DISCARD_LABEL, KEEP_LABEL, confirm_quit
from voice_stt_client.ui.v2_application import V2DesktopApplication
from voice_stt_client.core.settings_contract import Address, Operation, ValueState
from voice_stt_client.core.settings_service import profile_value_error
from voice_stt_client.ui.settings_v2.adapters.base import EXTENDED
from voice_stt_client.ui.settings_v2.apply_status import ReconnectApplyStatus
from voice_stt_client.ui.settings_v2.adapters.profile import ProfileAdapter
from voice_stt_client.ui.settings_v2.catalog import load_settings_catalog


KEY = "recorder.language"
BINDING = "session." + KEY
UNCONFIRMED_TEXT = "1 mit unklarem Ausgang – Übernahme nicht bestätigt"


class TranscriptionLanguage(unittest.TestCase):
    def test_existing_dialog_binds_language_once_via_profile(self):
        catalog = load_settings_catalog()
        self.assertEqual(catalog.entry_id("profile", BINDING), BINDING)
        node = catalog.tree.by_id[BINDING]
        self.assertEqual((node.bind.adapter, node.bind.key, node.datatype), ("profile", BINDING, "string"))
        self.assertIs(node.default, UNSET)
        self.assertFalse(catalog.loaded.diagnostics)

    def test_setup_only_language_distinguishes_unsupported_pending_and_effective(self):
        view = test_f3_settings_dsw.RemoteProjection().view()
        adapter = ProfileAdapter(None, SimpleNamespace(revision=1), expected={KEY: "string"}, decide=None)
        adapter.take_view(view)
        self.assertNotIn(BINDING, adapter.describe().keys)

        prototype = view.schema["recorder.initialPrompt"]
        definition = replace(prototype, address=Address(prototype.address.context, KEY), nullable=False,
                             default="de", write_auth=None, declared_auth="session", setup_only=True,
                             has_server_default=True, apply_policy="next_session",
                             operations=frozenset({Operation.GET, Operation.INFO, Operation.SCHEMA}))
        view.schema = {KEY: definition}
        view.server_effective = {KEY: "de"}
        view.profile["desired_settings"][KEY] = "en"
        admitted = ValueState(definition, 4, "de", "de", "server_default", "server_default", "effective")
        view.settings = replace(view.settings, states={KEY: admitted}, pending={KEY: "en"})
        adapter.take_view(view)
        meta = adapter.describe().keys[BINDING]
        self.assertTrue(meta.writable)
        self.assertIsNone(meta.choices_list)
        self.assertNotIn("choices", meta.constraints)
        self.assertNotIn("set", meta.operations if EXTENDED else {})
        if EXTENDED:
            self.assertIn("set_profile", meta.operations)
        status = adapter.read([BINDING])[0]
        self.assertEqual((status.requested, status.effective, status.default), ("en", "de", "de"))
        self.assertTrue(status.effective_from)

        effective = replace(admitted, revision=5, requested="en", effective="en",
                            requested_source="session_override", effective_source="session_override")
        view.settings = replace(view.settings, session_revision=5, states={KEY: effective}, pending={})
        adapter.take_view(view)
        status = adapter.read([BINDING])[0]
        self.assertEqual((status.requested, status.effective, status.default), ("en", "en", "de"))
        self.assertFalse(status.effective_from)
        self.assertEqual(profile_value_error(definition, ""), "invalid_value")
        self.assertEqual(profile_value_error(definition, None), "invalid_type")
        self.assertIsNone(profile_value_error(definition, "en"))


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in self.slots:
            slot(*args)


class _Label:
    value = ""

    def show_message(self, text, role="plain"):
        self.value = text

    def text(self):
        return self.value


def _view(session, generation, language, *, origin="http://a", ready=True, extra=None):
    profile = {"manual": True, "wake_word": False, "wake_word_ids": [], "controls": {},
               "desired_settings": {KEY: "en", **(extra or {})}}
    settings = SimpleNamespace(session_id=session, requested={KEY: language}, effective={KEY: language}, states={})
    return SimpleNamespace(origin=origin, profile=profile, profile_origin={"url": origin}, connected_ready=ready,
                           context=SimpleNamespace(generation=generation, session_id=session), settings=settings)


class ReconnectApplyMessage(unittest.TestCase):
    """The panel message of a language apply that ends at the reconnect boundary."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.field = SimpleNamespace(available=True, problem=None, in_flight=False, effective=None)
        self.session = SimpleNamespace(submission_finished=_Signal(), busy_changed=_Signal(),
                                       state_changed=_Signal(), access_changed=_Signal(), busy=False,
                                       state=lambda _: self.field)
        self.start()

    def start(self):
        self.field.effective = None
        self.label = _Label()
        panel = SimpleNamespace(status=self.label, view=SimpleNamespace(pending_input_changed=_Signal()))
        for signal in (self.session.submission_finished, self.session.busy_changed, self.session.state_changed,
                       self.session.access_changed):
            signal.slots.clear()
        self.lease = SimpleNamespace(view=None, view_changed=_Signal())
        self.status = ReconnectApplyStatus(panel, self.session, self.lease)
        self.addCleanup(self.status.discard)
        old = _view("old", 1, "de")
        self.pending = self.status.begin(old, old.profile, (BINDING,))
        report = SubmissionReport(results={BINDING: WriteResult(BINDING, WriteStatus.UNKNOWN, "boundary")},
                                  finished=True)
        self.label.show_message(report.summary())
        self.session.submission_finished.emit(report)

    def test_model_footer_keeps_other_pending_and_failed_results(self):
        from voice_stt_client.ui.settings_v2.adapters.models import MODEL_SAVED_MESSAGE

        self.status.discard()
        report = SubmissionReport(results={
            "admin.models.final": WriteResult("models.final", WriteStatus.PENDING, MODEL_SAVED_MESSAGE),
            "profile.wake_word": WriteResult("wake_word", WriteStatus.PENDING, "Later"),
            "client.foo": WriteResult("foo", WriteStatus.REJECTED, "Rejected"),
        }, finished=True)
        self.session.submission_finished.emit(report)
        self.assertIn(MODEL_SAVED_MESSAGE, self.label.text())
        self.assertIn("1 angenommen, noch nicht wirksam", self.label.text())
        self.assertIn("1 abgelehnt", self.label.text())
        self.assertIs(report.results["admin.models.final"].status, WriteStatus.PENDING)

    def see(self, view):
        self.lease.view = view
        self.field.effective = view.settings.effective.get(KEY)
        self.lease.view_changed.emit(view)

    def test_only_the_new_session_with_the_value_and_the_core_answer_confirms(self):
        self.see(_view("new", 2, "en"))                       # the core has not answered yet
        self.assertIn("wird geprüft", self.label.text())
        self.pending.reply(None)
        self.assertEqual(self.label.text(), "1 übernommen")
        self.label.show_message("")                           # the panel's busy indicator ends
        self.session.busy_changed.emit(False)
        self.assertEqual(self.label.text(), "1 übernommen")

    def test_old_session_other_value_or_unready_session_keeps_checking(self):
        self.pending.reply(None)
        for view in (_view("old", 2, "en"), _view("new", 1, "en"), _view("new", 2, "de"),
                     _view("new", 2, "en", ready=False)):
            self.see(view)
            self.assertIn("wird geprüft", self.label.text())

    def test_shown_value_after_the_timeout_is_neither_success_nor_unconfirmed(self):
        for replied in (True, False):
            self.start()
            if replied:
                self.pending.reply(None)
            self.status._timer.timeout.emit()
            self.assertEqual(self.label.text(), UNCONFIRMED_TEXT)
            self.see(_view("new", 2, "en", ready=not replied))     # one half of the proof is missing
            self.assertIn("noch offen", self.label.text())
            self.assertNotIn("nicht bestätigt", self.label.text())
            self.assertNotIn("übernommen", self.label.text())
            self.field.effective = None                             # the connection drops again
            self.session.state_changed.emit(BINDING)
            self.assertEqual(self.label.text(), UNCONFIRMED_TEXT)
            if not replied:
                self.pending.reply(None)
            self.see(_view("new", 2, "en"))
            self.assertEqual(self.label.text(), "1 übernommen")

    def test_late_confirmation_replaces_the_timeout_warning(self):
        self.pending.reply(None)
        self.status._timer.timeout.emit()
        self.assertEqual(self.label.text(), UNCONFIRMED_TEXT)
        self.label.show_message("")                           # busy cycle of a reconnect attempt
        self.see(_view("new", 2, "de"))
        self.assertEqual(self.label.text(), UNCONFIRMED_TEXT)
        self.see(_view("newer", 7, "en"))
        self.assertEqual(self.label.text(), "1 übernommen")

    def test_late_core_answer_can_still_confirm_after_the_timeout(self):
        self.status._timer.timeout.emit()
        self.see(_view("new", 2, "en"))
        self.assertIn("noch offen", self.label.text())         # shown, not yet attributed
        self.assertNotIn("übernommen", self.label.text())
        self.pending.reply(None)
        self.assertEqual(self.label.text(), "1 übernommen")

    def test_timeout_before_the_submission_ends_still_shows_the_warning(self):
        old = _view("old", 1, "de")
        self.pending = self.status.begin(old, old.profile, (BINDING,))
        self.status._timer.timeout.emit()
        self.label.show_message("1 mit unklarem Ausgang")     # the panel's own summary
        self.session.submission_finished.emit(SubmissionReport(
            results={BINDING: WriteResult(BINDING, WriteStatus.UNKNOWN, "boundary")}, finished=True))
        self.assertEqual(self.label.text(), UNCONFIRMED_TEXT)

    def overdue(self):
        self.start()
        self.pending.reply(None)
        self.status._timer.timeout.emit()

    def test_after_the_timeout_a_switch_away_and_back_never_confirms(self):
        for leave in (lambda: self.status.server_changed(),
                      lambda: self.see(_view("other", 2, "en", origin="http://b"))):
            self.overdue()
            leave()
            self.see(_view("back", 3, "en"))
            self.assertIn("Server oder Profil gewechselt", self.label.text())
            self.assertNotIn("übernommen", self.label.text())

    def test_a_new_submission_or_the_end_of_the_dialog_drops_the_operation(self):
        def submit():
            self.field.in_flight = True
            self.session.state_changed.emit(BINDING)
            self.field.in_flight = False

        for end in (submit, lambda: self.status.begin(_view("old", 1, "de"), {}, ()),
                    lambda: self.status.discard()):
            self.overdue()
            end()
            self.assertEqual(self.label.text(), "")           # no stale warning beside a clean field
            self.see(_view("new", 2, "en"))
            self.assertEqual(self.label.text(), "")

    def test_apply_status_imports_in_a_fresh_interpreter(self):
        code = "from voice_stt_client.ui.settings_v2.apply_status import ReconnectApply"
        result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_core_error_other_server_or_changed_profile_never_confirms(self):
        self.pending.reply("profile_persistence_failed")
        self.assertIn("nicht bestätigt", self.label.text())
        for view in (_view("new", 2, "en", origin="http://b"),
                     _view("new", 2, "en", extra={"wakeWord.sensitivity": .4})):
            self.start()
            self.pending.reply(None)
            self.see(view)
            self.assertIn("Server oder Profil gewechselt", self.label.text())
            self.assertNotIn("übernommen", self.label.text())


class UnsavedLanguageBeforeQuit(unittest.TestCase):
    """C2-R3: a language wish that only lives in memory is not dropped silently."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def ask(self, unsaved, press=None, meanwhile=None):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox

        texts, timer, watchdog = [], QTimer(), QTimer()

        def answer():
            box = QApplication.activeModalWidget()
            if isinstance(box, QMessageBox):
                texts.append(box.text() + " " + box.informativeText())
                if meanwhile is not None:
                    meanwhile()
                if press is not None:
                    next(button for button in box.buttons() if button.text() == press).click()

        timer.timeout.connect(answer)
        timer.start(20)
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(lambda: QApplication.activeModalWidget().reject())
        watchdog.start(3000)
        try:
            return confirm_quit(None, unsaved), texts
        finally:
            timer.stop()
            watchdog.stop()

    def test_nothing_unsaved_asks_nothing(self):
        self.assertEqual(self.ask(lambda: None), (True, []))

    def test_waiting_keeps_the_app_and_only_the_explicit_choice_drops_the_change(self):
        confirmed, texts = self.ask(lambda: ("en", "de"), KEEP_LABEL)
        self.assertFalse(confirmed)
        self.assertIn("„en“", texts[0])
        self.assertIn("gilt wieder „de“", texts[0])
        self.assertTrue(self.ask(lambda: ("en", "de"), DISCARD_LABEL)[0])
        self.assertFalse(self.ask(lambda: ("en", None))[0])     # closed without a choice

    def test_question_closes_itself_once_the_change_is_stored(self):
        wish = [("en", "de")]
        confirmed, texts = self.ask(lambda: wish[0], meanwhile=lambda: wish.__setitem__(0, None))
        self.assertTrue(confirmed)
        self.assertTrue(texts)

    def test_core_reports_only_wishes_that_differ_from_the_stored_profile(self):
        url = "ws://127.0.0.1:9/ws/v2"
        with tempfile.TemporaryDirectory() as directory:
            core = SimpleNamespace(_pending_profile={}, profile_store=ServerProfileStore(Path(directory)))
            unsaved = lambda: V2Runtime.unsaved_desired_setting(core, KEY)
            self.assertIsNone(unsaved())
            core._pending_profile[url] = {("desired", KEY): ProfileWish(1, ("desired", KEY), "en")}
            self.assertEqual(unsaved(), ("en", None))
            core.profile_store.save(url, {**default_session(), "desired_settings": {KEY: "de"}})
            self.assertEqual(unsaved(), ("en", "de"))
            core.profile_store.save(url, {**default_session(), "desired_settings": {KEY: "en"}})
            self.assertIsNone(unsaved())

    def test_tray_quit_asks_first_and_releases_the_main_window_before_quitting(self):
        calls = []
        desktop = SimpleNamespace(
            _asking_to_quit=False,
            main_window=SimpleNamespace(isVisible=lambda: False,
                                        hide=lambda force: calls.append(f"hide {force}")),
            bridge=SimpleNamespace(unsaved_desired_setting=lambda _: None),
            settings_page=SimpleNamespace(request_close=lambda: calls.append("drafts") or True),
            _flush_overlay_edits=lambda: calls.append("flush"))
        V2DesktopApplication.request_quit(desktop)
        self.assertEqual(calls, ["drafts", "hide True", "flush"])
        calls.clear()
        with patch.object(v2_application, "confirm_quit", return_value=False):
            V2DesktopApplication.request_quit(desktop)
        self.assertEqual(calls, [])
