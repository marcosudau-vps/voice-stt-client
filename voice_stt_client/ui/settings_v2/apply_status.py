"""Settings footer messages for a reconnecting language change or saved model choice.

The reconnect is a context boundary: DSW ends the running submission as
unknown. This module keeps that one operation and replaces its panel message
only when the newly accepted session of the same server and profile confirms
the requested value. It reads; it never writes or retries.

Without a confirmation in time the message says so, but the operation stays
correlated: a later matching session replaces that warning, however late. The
correlation ends with a new submission, a server or profile change (also away
and back), a core error, or the end of the dialog.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QTimer
from dynamic_settings_widget import WriteStatus

from voice_stt_client.core.settings_integration.values import thaw

from .adapters.base import same_value
from .adapters.models import MODEL_SAVED_MESSAGE, SELECTION_KEYS

LANGUAGE_KEY = "recorder.language"
LANGUAGE_BINDING = "session." + LANGUAGE_KEY
REPLY_TIMEOUT_MS = 150_000      # until the core answered the apply
CONFIRM_TIMEOUT_MS = 45_000     # from that answer to the "not confirmed" message

CHECKING = "Übernahme wird geprüft …"
UNCONFIRMED = "Übernahme nicht bestätigt"
CONTEXT_SWITCHED = "Übernahme nicht bestätigt (Server oder Profil gewechselt)"
_PROFILE_FIELDS = ("manual", "wake_word", "wake_word_ids", "controls", "desired_settings")
_MODEL_BINDINGS = frozenset(f"admin.{key}" for key in SELECTION_KEYS)


def _model_saved_results(report):
    return {key for key, result in report.results.items()
            if key in _MODEL_BINDINGS and result.status is WriteStatus.PENDING
            and result.message == MODEL_SAVED_MESSAGE}


def _footer_text(report, *, exclude=(), extra=""):
    """Keep write outcomes intact; only explain a confirmed model choice in the footer."""
    saved = _model_saved_results(report)
    remaining = {key: result for key, result in report.results.items()
                 if key not in saved and key not in exclude}
    pieces = []
    if remaining or report.invalid or report.withheld:
        pieces.append(replace(report, results=remaining).summary())
    if saved:
        pieces.append(MODEL_SAVED_MESSAGE)
    if extra:
        pieces.append(extra)
    return " · ".join(pieces) or report.summary()


def _profile_of(profile) -> dict:
    plain = thaw(profile)
    return {name: plain.get(name) for name in _PROFILE_FIELDS}


def _profile_url(view) -> Optional[str]:
    return (getattr(view, "profile_origin", None) or {}).get("url")


class ReconnectApply:
    """What one submitted apply must be confirmed against."""

    def __init__(self, view, profile: dict):
        self.origin = view.origin
        self.profile_url = _profile_url(view)
        self.generation = view.context.generation
        self.session_id = view.context.session_id
        self.profile = _profile_of(profile)
        self.value = self.profile["desired_settings"].get(LANGUAGE_KEY)
        self.replied = self.failed = False
        self.changed: Callable[[], None] = lambda: None

    def reply(self, error: Optional[str]) -> None:
        """The core's own answer to this apply request."""
        self.replied, self.failed = True, error is not None
        self.changed()

    def left(self, view) -> bool:
        """True if ``view`` no longer belongs to the server and profile written to."""
        if view.origin != self.origin or _profile_url(view) != self.profile_url:
            return True
        # Before the core answered, the old profile is still the expected one.
        return self.replied and _profile_of(view.profile) != self.profile

    def confirmed_by(self, view) -> bool:
        context, settings = view.context, view.settings
        if not (view.connected_ready and context.generation > self.generation
                and context.session_id not in (None, self.session_id)
                and settings.session_id == context.session_id):
            return False
        state = getattr(settings, "states", {}).get(LANGUAGE_KEY)
        return (same_value(settings.requested.get(LANGUAGE_KEY), self.value)
                and same_value(settings.effective.get(LANGUAGE_KEY), self.value)
                and (state is None or state.application_status == "effective"))


class ReconnectApplyStatus(QObject):
    def __init__(self, panel, session, lease, parent: QObject | None = None):
        super().__init__(parent)
        self.panel, self.session, self.lease = panel, session, lease
        self.confirm_timeout_ms = CONFIRM_TIMEOUT_MS
        self._pending: Optional[ReconnectApply] = None
        self._report = None                     # the submission that shows it
        self._overdue = False                   # "not confirmed" is shown, still correlated
        self._note: Optional[tuple[str, str]] = None
        self._shown = ""                        # panel text as last written here
        self._written: Optional[tuple[str, str]] = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timed_out)
        session.submission_finished.connect(self._submission_finished)
        session.busy_changed.connect(lambda _: self.check())
        session.state_changed.connect(self._state_changed)
        session.access_changed.connect(lambda _: self.check())
        panel.view.pending_input_changed.connect(self.check)
        lease.view_changed.connect(lambda _: self.check())

    def begin(self, view, profile: dict, keys) -> Optional[ReconnectApply]:
        """A profile apply is being sent; ``keys`` are those that reconnect.

        Every send ends the previous correlation. Only a language change that
        reconnects opens a new one.
        """
        self.discard()
        if LANGUAGE_BINDING not in keys:
            return None
        pending = self._pending = ReconnectApply(view, profile)
        pending.changed = lambda: self._replied(pending)
        self._timer.start(REPLY_TIMEOUT_MS)
        return pending

    def discard(self) -> None:
        """Drop the correlation and take our message off the panel."""
        if self._shown and self.panel.status.text() == self._shown:
            self.panel.status.show_message("")
        self._forget()

    def server_changed(self) -> None:
        if self._pending is None:
            return
        if self._report is None:
            self.discard()
        else:
            self._resolve(CONTEXT_SWITCHED)

    def _forget(self) -> None:
        self._timer.stop()
        self._pending = self._report = self._note = None
        self._overdue, self._shown = False, ""

    def _replied(self, pending) -> None:
        if pending is self._pending:
            self._timer.start(self.confirm_timeout_ms)
            self.check()

    def _timed_out(self) -> None:
        if self._pending is None:
            return
        self._overdue = True
        self.check()
        if self._pending is not None and self._note is not None:
            self._write(self._note)

    def _state_changed(self, element_id: str) -> None:
        if (self._report is not None or self._note is not None) and self.session.state(element_id).in_flight:
            self.discard()                      # a new submission is running
        else:
            self.check()

    def _submission_finished(self, report) -> None:
        result = report.results.get(LANGUAGE_BINDING)
        if self._pending is not None and self._report is None:
            if result is None:
                return                      # another submission; ours is still running
            if result.status in (WriteStatus.UNKNOWN, WriteStatus.PENDING):
                self._report = report
                self.check()
                if self._overdue and self._note is not None:
                    self._write(self._note)     # replaces the summary just shown
                return
        # A newer or plainly answered submission owns the message now.
        self._forget()
        if _model_saved_results(report):
            self._finish((_footer_text(report), "success" if report.ok else "warning"))

    def check(self) -> None:
        pending = self._pending
        if pending is not None and self._report is not None:
            view = self.lease.view
            if pending.failed:
                self._resolve(UNCONFIRMED)
            elif view is not None and pending.left(view):
                self._resolve(CONTEXT_SWITCHED)
            elif (view is not None and pending.replied and pending.confirmed_by(view)
                    and self._field_shows(pending.value)):
                self._confirm()
            elif not self._overdue:
                self._note = (self._summary_without_language(CHECKING), "info")
            elif self._field_shows(pending.value):
                # Shown is not yet attributed: no success, but "not confirmed" is outdated.
                self._note = (self._summary_without_language(
                    f"Feld zeigt „{pending.value}“ – Ergebnis der Übernahme noch offen"), "info")
            else:
                self._note = (f"{_footer_text(self._report)} – {UNCONFIRMED}", "warning")
        self._show()

    def _field_shows(self, value: Any) -> bool:
        if self.session.busy:
            return False
        state = self.session.state(LANGUAGE_BINDING)
        return (state.available and state.problem is None and not state.in_flight
                and same_value(state.effective, value))

    def _summary_without_language(self, state: str) -> str:
        return _footer_text(self._report, exclude=(LANGUAGE_BINDING,), extra=state)

    def _confirm(self) -> None:
        report = self._report
        results = dict(report.results)
        results[LANGUAGE_BINDING] = replace(results[LANGUAGE_BINDING], status=WriteStatus.APPLIED,
                                            message="Übernommen.")
        confirmed = replace(report, results=results)
        self._finish((_footer_text(confirmed), "success" if confirmed.ok else "warning"))

    def _resolve(self, reason: str) -> None:
        """Final: not confirmed, and nothing can confirm it any more."""
        self._finish((f"{_footer_text(self._report)} – {reason}", "warning"))

    def _finish(self, note: tuple[str, str]) -> None:
        self._timer.stop()
        self._pending = self._report = None
        self._overdue = False
        self._note = note
        self._write(note)

    def _write(self, note: tuple[str, str]) -> None:
        self.panel.status.show_message(*note)
        self._shown, self._written = self.panel.status.text(), note

    def _show(self) -> None:
        """Keep the message across the panel's own busy indicator."""
        if self._note is None:
            return
        # While checking, the check itself is the running operation.
        checking = self._report is not None and not self._overdue
        text = self.panel.status.text()
        outdated = text == self._shown and self._note != self._written
        if checking or (not self.session.busy and (not text or outdated)):
            self._write(self._note)


__all__ = ["LANGUAGE_BINDING", "ReconnectApply", "ReconnectApplyStatus"]
