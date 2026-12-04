"""Qt implementation of the lifecycle ``Scheduler`` (single-shot QTimers).

Exactly one ``QTimer`` per timer name, owned by a QObject; a timer only runs
while a countdown is pending (no timers in idle). Every start bumps a token so
that a callback already queued by Qt for an older start is ignored.
"""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer

__all__ = ["QtScheduler"]


class QtScheduler(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._timers: dict[str, QTimer] = {}
        self._tokens: dict[str, int] = {}
        self._callbacks: dict[str, Callable[[], None]] = {}
        self._counter = 0
        self._disposed = False

    def start(self, name: str, delay_ms: int, callback: Callable[[], None]) -> None:
        if self._disposed:
            return
        timer = self._timers.get(name)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.CoarseTimer)
            timer.timeout.connect(lambda n=name: self._fire(n))
            self._timers[name] = timer
        timer.stop()
        self._counter += 1
        self._tokens[name] = self._counter
        self._callbacks[name] = callback
        timer.setProperty("token", self._counter)
        timer.start(max(0, int(delay_ms)))

    def _fire(self, name: str) -> None:
        timer = self._timers.get(name)
        if timer is None or self._disposed:
            return
        token = timer.property("token")
        if self._tokens.get(name) != token:
            return
        self._tokens.pop(name, None)
        cb = self._callbacks.pop(name, None)
        if cb is not None:
            cb()

    def cancel(self, name: str) -> None:
        timer = self._timers.get(name)
        if timer is not None:
            timer.stop()
        self._tokens.pop(name, None)
        self._callbacks.pop(name, None)

    def cancel_all(self) -> None:
        for name in list(self._timers):
            self.cancel(name)

    def is_active(self, name: str) -> bool:
        timer = self._timers.get(name)
        return timer is not None and timer.isActive()

    def active_names(self) -> set[str]:
        return {n for n, t in self._timers.items() if t.isActive()}

    def dispose(self) -> None:
        self.cancel_all()
        self._disposed = True
