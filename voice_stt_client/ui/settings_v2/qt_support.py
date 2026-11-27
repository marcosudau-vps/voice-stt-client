"""GUI-thread dispatch and timers for the Qt-free request coordinator."""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from voice_stt_client.core.settings_integration.coordinator import RequestCoordinator


class GuiDispatcher(QObject):
    """Runs callables on the thread that owns this object (the GUI thread)."""

    _call = Signal(object)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._closed = False
        self._call.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def dispatch(self, fn: Callable[[], None]) -> None:
        if self._closed:
            return
        try:
            self._call.emit(fn)
        except RuntimeError:  # Qt object already deleted
            pass

    @Slot(object)
    def _run(self, fn) -> None:
        if not self._closed:
            fn()

    def schedule(self, delay: float, fn: Callable[[], None]) -> Callable[[], None]:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(fn)
        timer.timeout.connect(timer.deleteLater)
        timer.start(max(0, int(delay * 1000)))

        def cancel() -> None:
            try:
                timer.stop()
                timer.deleteLater()
            except RuntimeError:
                pass
        return cancel

    def close(self) -> None:
        self._closed = True


def make_coordinator(dispatcher: GuiDispatcher, *, timeout: float = 150.0) -> RequestCoordinator:
    return RequestCoordinator(dispatcher.dispatch, dispatcher.schedule, default_timeout=timeout)
