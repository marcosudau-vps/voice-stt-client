"""Visibility / expansion / interaction lifecycle (no widgets, deterministic).

Three independent properties: ``visible`` (whole overlay), ``expanded`` (text
panel open) and ``interactive`` (temporary read/select mode). Timers run
through a small :class:`Scheduler` abstraction: :class:`QtScheduler` in the
widget, :class:`ManualScheduler` (virtual clock) in tests.

Every scheduled callback is bound to a generation token; cancelling or
restarting a timer invalidates the old token, so an old callback can never
close a newer opening ("kein alter Timer darf eine neue Öffnung schließen").

Rules – also documented in the README ("Lifecycle"):

* **Auto-open**: first non-empty text of an *active* session opens the panel
  (reason ``AUTO``) if ``auto_open`` and the overlay is visible and the user
  did not collapse manually during this session. Never opens per segment,
  never shows a hidden overlay.
* **Auto-close**: only after the host *confirms* completion
  (``session_finished``) the linger countdown starts (``auto_close``); on
  expiry the expanded panel collapses, including a manual expansion that
  existed during the completed session. Missing updates never close anything.
  A new session cancels the countdown.
* **Manual collapse** during a session suppresses auto-open until the next
  real session start.
* **Manual expand** opens with reason ``MANUAL``: idle review stays open,
  but completion of a subsequent active session starts auto-close if enabled.
  Explicit reopening after completion cancels the pending close.
* **Interaction** (explicit host/menu action only) opens the panel if needed
  (reason ``INTERACTION``), makes it read-only operable and starts the full
  timeout only while the pointer is *outside* the panel. Enter cancels the
  countdown, each leave restarts the full duration. Open menus and an ongoing
  mouse drag (selection) pause/postpone it. While interactive, the linger
  countdown is not enforced against the reader.
* **Interaction end** (timeout or manual): back to passive. A close pending
  from confirmed completion resumes with the full linger time. Otherwise the
  panel stays open if it was opened manually before, or a session is active
  and auto-open applies; otherwise it collapses.
* **hide / collapse / dispose** end interaction and cancel all timers. Hide
  keeps a *manual* expansion wish (shown again on ``show``) and drops a
  transient automatic one.

Reentrancy (R01-A): every operation is an *atomic transition*. It first
computes the complete new state (visible, expanded + reason, interactive,
timers) and only then calls :meth:`_publish`, which reports the difference
between the last *notified* state and the current state, one property at a
time, in a fixed order: ``interactive→False``, ``expanded→False``,
``visible→False``, ``visible→True``, ``expanded→True``, ``interactive→True``.
The notified value is recorded *before* the sink is called. A sink callback
may therefore call any operation synchronously (including ``dispose``): the
nested operation performs its own complete transition and publishes it; the
outer publish then re-reads the current state and never continues a
superseded transition, never resurrects a cancelled timer and never reports a
stale value. After ``dispose`` only a final ``interactive→False`` is reported.
"""

from __future__ import annotations

import enum
import heapq
import itertools
from typing import Callable, Protocol

__all__ = [
    "ExitReason", "Lifecycle", "LifecycleSink", "ManualScheduler", "OpenReason", "Scheduler",
    "TIMER_INTERACTION", "TIMER_LINGER",
]

TIMER_LINGER = "linger"
TIMER_INTERACTION = "interaction"


class OpenReason(enum.Enum):
    AUTO = "auto"
    MANUAL = "manual"
    INTERACTION = "interaction"


class ExitReason(enum.Enum):
    TIMEOUT = "timeout"
    MANUAL = "manual"
    COLLAPSE = "collapse"
    HIDE = "hide"
    DISPOSE = "dispose"


class Scheduler(Protocol):
    def start(self, name: str, delay_ms: int, callback: Callable[[], None]) -> None:
        """(Re)start the single-shot timer ``name``; replaces a pending one."""

    def cancel(self, name: str) -> None: ...

    def is_active(self, name: str) -> bool: ...

    def cancel_all(self) -> None: ...


class LifecycleSink(Protocol):
    def lifecycle_visible_changed(self, visible: bool) -> None: ...

    def lifecycle_expanded_changed(self, expanded: bool, animate: bool) -> None: ...

    def lifecycle_interactive_changed(self, interactive: bool) -> None: ...


class ManualScheduler:
    """Deterministic virtual-time scheduler for tests (``advance(ms)``)."""

    def __init__(self) -> None:
        self.now_ms = 0
        self._heap: list[tuple[int, int, str, int]] = []
        self._tokens: dict[str, int] = {}
        self._callbacks: dict[tuple[str, int], Callable[[], None]] = {}
        self._seq = itertools.count()

    def start(self, name: str, delay_ms: int, callback: Callable[[], None]) -> None:
        self.cancel(name)
        token = next(self._seq)
        self._tokens[name] = token
        self._callbacks[(name, token)] = callback
        heapq.heappush(self._heap, (self.now_ms + max(0, int(delay_ms)), token, name, token))

    def cancel(self, name: str) -> None:
        token = self._tokens.pop(name, None)
        if token is not None:
            self._callbacks.pop((name, token), None)

    def cancel_all(self) -> None:
        for name in list(self._tokens):
            self.cancel(name)

    def is_active(self, name: str) -> bool:
        return name in self._tokens

    def active_names(self) -> set[str]:
        return set(self._tokens)

    def remaining_ms(self, name: str) -> int | None:
        token = self._tokens.get(name)
        for due, _, n, t in self._heap:
            if n == name and t == token:
                return due - self.now_ms
        return None

    def advance(self, ms: int) -> None:
        target = self.now_ms + ms
        while self._heap and self._heap[0][0] <= target:
            due, _, name, token = heapq.heappop(self._heap)
            self.now_ms = due
            cb = self._callbacks.pop((name, token), None)
            if cb is not None and self._tokens.get(name) == token:
                del self._tokens[name]
                cb()
        self.now_ms = target


class Lifecycle:
    def __init__(self, scheduler: Scheduler, sink: LifecycleSink, *, auto_open: bool = True,
                 auto_close: bool = True, linger_ms: int = 5000, interaction_ms: int = 5000) -> None:
        self._sched = scheduler
        self._sink = sink
        self.configure(auto_open=auto_open, auto_close=auto_close, linger_ms=linger_ms,
                       interaction_ms=interaction_ms)
        self._visible = False
        self._expanded = False
        self._reason: OpenReason | None = None
        self._pre_interaction_reason: OpenReason | None = None
        self._interactive = False
        self._session_active = False
        self._close_pending = False
        self._suppress_auto = False
        self._hovered = False
        self._pressed = False
        self._menus_open = 0
        self._deferred_expiry = False
        self._disposed = False
        # last values reported to the sink (see "Reentrancy" in the module docstring)
        self._notified = {"visible": False, "expanded": False, "interactive": False}
        self._expand_animate = True

    # -- configuration ----------------------------------------------------
    def configure(self, *, auto_open: bool, auto_close: bool, linger_ms: int, interaction_ms: int) -> None:
        """New values apply to the next countdown start; running timers continue."""
        self._auto_open = auto_open
        self._auto_close = auto_close
        self._linger_ms = int(linger_ms)
        self._interaction_ms = int(interaction_ms)

    # -- read access ------------------------------------------------------
    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def expanded(self) -> bool:
        return self._expanded

    @property
    def open_reason(self) -> OpenReason | None:
        return self._reason if self._expanded else None

    @property
    def interactive(self) -> bool:
        return self._interactive

    @property
    def session_active(self) -> bool:
        return self._session_active

    @property
    def auto_open_suppressed(self) -> bool:
        return self._suppress_auto

    @property
    def hovered(self) -> bool:
        return self._hovered

    @property
    def notified_expanded(self) -> bool:
        """Expansion state last reported to the sink (may lag behind ``expanded``
        while a transition is being published)."""
        return self._notified["expanded"]

    @property
    def notified_visible(self) -> bool:
        """Visibility last reported to the sink."""
        return self._notified["visible"]

    # -- visibility -------------------------------------------------------
    def show(self) -> bool:
        if self._disposed or self._visible:
            return False
        self._visible = True
        self._publish()
        return True

    def hide(self) -> bool:
        if self._disposed or not self._visible:
            return False
        self._end_interaction(ExitReason.HIDE)
        self._sched.cancel(TIMER_LINGER)
        if self._expanded and (self._close_pending or self._reason is not OpenReason.MANUAL):
            self._set_expanded(False, None, animate=False)
        self._visible = False
        self._publish()
        return True

    # -- expansion --------------------------------------------------------
    def expand(self) -> bool:
        """Manual expand (API, hotkey via host, double click, menu)."""
        if self._disposed:
            return False
        self._suppress_auto = False
        self._close_pending = False
        self._sched.cancel(TIMER_LINGER)
        if self._interactive:
            # Stays open after the interaction ends (and across hide/show).
            self._pre_interaction_reason = OpenReason.MANUAL
            self._reason = OpenReason.MANUAL
            return False
        if self._expanded:
            changed = self._reason is not OpenReason.MANUAL
            self._reason = OpenReason.MANUAL
            return changed
        self._set_expanded(True, OpenReason.MANUAL, animate=True)
        self._publish()
        return True

    def collapse(self) -> bool:
        """Manual collapse. During an active session auto-open stays suppressed
        until the next real session start."""
        if self._disposed:
            return False
        if self._session_active:
            self._suppress_auto = True
        self._sched.cancel(TIMER_LINGER)
        ended = self._end_interaction(ExitReason.COLLAPSE)
        changed = self._expanded
        if changed:
            self._set_expanded(False, None, animate=True)
        if changed or ended:
            self._publish()
        return changed

    def toggle_expanded(self) -> bool:
        return self.collapse() if self._expanded else self.expand()

    # -- session ----------------------------------------------------------
    def session_started(self) -> None:
        if self._disposed:
            return
        self._session_active = True
        self._close_pending = False
        self._suppress_auto = False
        self._sched.cancel(TIMER_LINGER)

    def session_text(self) -> None:
        """Non-empty text arrived for the active session."""
        if self._disposed or not self._session_active:
            return
        if (self._auto_open and self._visible and not self._suppress_auto
                and not self._expanded and not self._interactive):
            self._set_expanded(True, OpenReason.AUTO, animate=True)
            self._publish()

    def session_finished(self) -> None:
        """Host confirmed completion including processing."""
        if self._disposed or not self._session_active:
            return
        self._session_active = False
        self._suppress_auto = False
        self._close_pending = bool(self._visible and self._expanded and self._auto_close)
        if self._close_pending and not self._interactive:
            self._sched.start(TIMER_LINGER, self._linger_ms, self._on_linger)

    def _on_linger(self) -> None:
        if self._disposed or self._interactive or self._session_active:
            return
        if self._expanded and self._close_pending:
            self._set_expanded(False, None, animate=True)
            self._publish()

    # -- interaction ------------------------------------------------------
    def enter_interaction(self, *, pointer_inside: bool = False) -> bool:
        if self._disposed or not self._visible:
            return False
        self._sched.cancel(TIMER_LINGER)
        self._hovered = pointer_inside
        if self._interactive:
            self._restart_interaction_timer()
            return False
        if self._expanded:
            self._pre_interaction_reason = self._reason
        else:
            self._pre_interaction_reason = OpenReason.INTERACTION
            self._set_expanded(True, OpenReason.INTERACTION, animate=True)
        self._interactive = True
        self._deferred_expiry = False
        self._restart_interaction_timer()
        self._publish()
        return True

    def exit_interaction(self) -> bool:
        if self._disposed:
            return False
        ended = self._end_interaction(ExitReason.MANUAL)
        if ended:
            self._publish()
        return ended

    def pointer_entered(self) -> None:
        self._hovered = True
        self._sched.cancel(TIMER_INTERACTION)

    def pointer_left(self) -> None:
        self._hovered = False
        self._restart_interaction_timer()

    def pointer_pressed(self) -> None:
        self._pressed = True

    def pointer_released(self, *, inside: bool) -> None:
        self._pressed = False
        self._hovered = inside
        if self._deferred_expiry or not inside:
            self._deferred_expiry = False
            self._restart_interaction_timer()

    def menu_opened(self) -> None:
        self._menus_open += 1
        self._sched.cancel(TIMER_INTERACTION)

    def menu_closed(self, *, pointer_inside: bool) -> None:
        self._menus_open = max(0, self._menus_open - 1)
        self._hovered = pointer_inside
        self._restart_interaction_timer()

    def _restart_interaction_timer(self) -> None:
        if not self._interactive or self._hovered or self._menus_open:
            self._sched.cancel(TIMER_INTERACTION)
            return
        self._sched.start(TIMER_INTERACTION, self._interaction_ms, self._on_interaction_timeout)

    def _on_interaction_timeout(self) -> None:
        if self._disposed or not self._interactive or self._hovered or self._menus_open:
            return
        if self._pressed:  # never abort a selection drag
            self._deferred_expiry = True
            return
        if self._end_interaction(ExitReason.TIMEOUT):
            self._publish()

    def _end_interaction(self, reason: ExitReason) -> bool:
        """State change only (no notification); callers publish."""
        self._sched.cancel(TIMER_INTERACTION)
        self._deferred_expiry = False
        if not self._interactive:
            return False
        self._interactive = False
        pre = self._pre_interaction_reason
        self._pre_interaction_reason = None
        if reason in (ExitReason.TIMEOUT, ExitReason.MANUAL) and self._expanded and not self._disposed:
            if self._close_pending:
                self._reason = pre or OpenReason.AUTO
                self._sched.start(TIMER_LINGER, self._linger_ms, self._on_linger)
            elif pre is OpenReason.MANUAL:
                self._reason = OpenReason.MANUAL
            elif self._session_active and self._auto_open and not self._suppress_auto:
                self._reason = OpenReason.AUTO
            else:
                self._set_expanded(False, None, animate=True)
        return True

    # -- disposal ---------------------------------------------------------
    def dispose(self) -> None:
        if self._disposed:
            return
        self._end_interaction(ExitReason.DISPOSE)
        self._disposed = True  # first: nested calls from the final notification are no-ops
        self._sched.cancel_all()
        self._publish()

    # -- internals --------------------------------------------------------
    def _set_expanded(self, expanded: bool, reason: OpenReason | None, *, animate: bool) -> None:
        """State change only (no notification); callers publish."""
        if not expanded:
            self._close_pending = False
            self._sched.cancel(TIMER_LINGER)
        if expanded != self._expanded:
            self._expand_animate = animate
        self._expanded = expanded
        self._reason = reason if expanded else None

    def _next_notification(self) -> tuple[str, bool] | None:
        n = self._notified
        if n["interactive"] and not self._interactive:
            return "interactive", False
        if self._disposed:
            return None  # after dispose only the final interaction end is reported
        current = {"visible": self._visible, "expanded": self._expanded, "interactive": self._interactive}
        for name in ("expanded", "visible"):
            if n[name] and not current[name]:
                return name, False
        for name in ("visible", "expanded", "interactive"):
            if current[name] and not n[name]:
                return name, True
        return None

    def _publish(self) -> None:
        """Report the current state to the sink (reentrancy-safe, see module docstring)."""
        while True:
            step = self._next_notification()
            if step is None:
                return
            name, value = step
            self._notified[name] = value  # record first: nested publishes see it as reported
            if name == "visible":
                self._sink.lifecycle_visible_changed(value)
            elif name == "expanded":
                self._sink.lifecycle_expanded_changed(value, self._expand_animate)
            else:
                self._sink.lifecycle_interactive_changed(value)
