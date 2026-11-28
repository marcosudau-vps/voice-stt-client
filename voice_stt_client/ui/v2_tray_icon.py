"""Project confirmed V2 feedback onto the existing tray circle."""

from __future__ import annotations

from typing import TYPE_CHECKING

from dynamic_icon_engine import CircleProfile, IconAppearance, IconController, IconRenderer

from voice_stt_client.core.activation_mirror import MirrorState
from voice_stt_client.core.v2_feedback import FeedbackSnapshot
from voice_stt_client.core.v2_transport import V2TransportState as Transport
from .presentation import IndicatorColor, TrayPresentation

if TYPE_CHECKING:
    from PySide6.QtWidgets import QSystemTrayIcon
    from voice_stt_client.core.v2_runtime import RuntimeView


_RETRYING = (Transport.CONNECTING, Transport.ACCEPTING, Transport.CONFIGURING, Transport.BACKOFF)
_STOPPED = (Transport.STOPPING, Transport.CLOSED)
_RECOVERY_COLORS = (IndicatorColor.DARK_GREEN, IndicatorColor.GREEN)


class V2TrayIcon:
    """Use runtime readiness and the mirror's confirmed foreground snapshot.

    The only transition retained here is whether a proven operational
    connection was interrupted and still owes one visual recovery cue.
    """

    def __init__(self, tray: QSystemTrayIcon) -> None:
        self._tray = tray
        self._controller = self._new_controller()
        self._border = None
        self._view: RuntimeView | None = None
        self._revision = -1
        self._operational = False
        self._recovery_pending = False
        self._blink_phase = None
        self._muted = False
        self._fatal = False
        self._show(IndicatorColor.YELLOW)

    def _new_controller(self, border: str | None = None) -> IconController:
        # The shell has always supplied a single 32 px pixmap to Qt.
        profile = CircleProfile("#20242a" if border is None else border, 1 if border is None else 3)
        controller = IconController(renderer=IconRenderer(sizes=(32,), profile=profile), parent=self._tray)
        controller.iconChanged.connect(self._tray.setIcon)
        return controller

    def _show(self, color: IndicatorColor, *, border: str | None = None, animation: str = "none") -> None:
        if self._border != border:
            # The border belongs to the renderer profile, not the animated fill.
            self._controller.dispose()
            self._controller.deleteLater()
            self._controller = self._new_controller(border)
            self._border = border
        self._controller.set_appearance(IconAppearance(color.value, "#FFFFFF", animation=animation))

    @staticmethod
    def _retrying(view: RuntimeView) -> bool:
        return (view.transport in _RETRYING
                or view.transport == Transport.READY and view.mirror.state != MirrorState.READY)

    def _cancel_blink(self) -> None:
        if self._blink_phase is not None:
            self._blink_phase = None
            self._controller.stop_animation()

    def apply_runtime_view(self, view: RuntimeView) -> bool:
        """Return whether the runtime view may update the tray presentation."""
        if self._fatal or self._controller.is_disposed:
            return False
        previous = self._view
        if previous is not None and view.generation < previous.generation:
            return False
        if previous is not None and view.generation != previous.generation:
            self._revision = -1
        self._view = view

        switched = previous is not None and previous.endpoint != view.endpoint
        stopped = view.closing or view.recovery_required or view.transport in _STOPPED
        blocked = view.transport == Transport.BLOCKED
        if switched or stopped or blocked or view.microphone_muted:
            self._operational = self._recovery_pending = False
        if stopped or blocked or self._retrying(view):
            self._blink_phase = None
            if stopped or blocked:
                self._show(IndicatorColor.YELLOW)
            else:
                self._recovery_pending |= self._operational
                self._operational = False
                self._show(IndicatorColor.YELLOW, animation="pulse_slow")
            return True

        mirror = view.mirror
        suppression = mirror.trigger.get("suppressed", {})
        phase = (mirror.input.phase, mirror.input.activation_id,
                 bool(suppression.get("manual")), bool(suppression.get("wakeWord")))
        if (switched or (previous is not None and previous.scope != view.scope)
                or not mirror.audio_available or view.microphone_muted or phase != self._blink_phase):
            self._cancel_blink()
        return True

    def apply_snapshot(self, snapshot: FeedbackSnapshot, presentation: TrayPresentation) -> bool:
        """Return whether the tray may present the decision's text and actions."""
        view = self._view
        if (self._fatal or self._controller.is_disposed or view is None or view.closing
                or view.transport == Transport.BLOCKED
                or snapshot.generation != view.generation or snapshot.revision <= self._revision):
            return False
        session_id = view.session_id
        if session_id is None and snapshot.availability == MirrorState.DISCONNECTED:
            # The mirror emits its final disconnected snapshot after the binding is cleared.
            session_id = view.mirror.session_id
        runtime_controls_icon = (view.recovery_required or view.transport in _STOPPED
                                 or self._retrying(view))
        ready_snapshot = snapshot.availability == MirrorState.READY
        if (snapshot.session_id != session_id or (view.ready and not ready_snapshot)
                or (runtime_controls_icon and ready_snapshot)):
            return False
        self._revision = snapshot.revision
        if runtime_controls_icon:
            return True

        phase = (snapshot.phase, snapshot.activation_id, snapshot.manual_suppressed, snapshot.wake_suppressed)
        if phase != self._blink_phase or not snapshot.audio_available:
            self._cancel_blink()
        if view.ready:
            self._operational = snapshot.audio_available and not (self._muted or view.microphone_muted)
            if self._operational and self._recovery_pending:
                self._recovery_pending = False
                if presentation.color in _RECOVERY_COLORS:
                    self._blink_phase = phase
        self._show(presentation.color, border=presentation.border_color,
                   animation="blink_triple" if self._blink_phase is not None else "none")
        return True

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        if muted:
            self._operational = self._recovery_pending = False
            self._cancel_blink()

    def show_core_failure(self) -> None:
        if not self._controller.is_disposed:
            self._fatal = True
            self._blink_phase = None
            self._show(IndicatorColor.RED)

    def dispose(self) -> None:
        self._blink_phase = None
        self._controller.dispose()
