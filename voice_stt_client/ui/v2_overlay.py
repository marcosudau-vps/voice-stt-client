"""GUI-thread host adapter for the qualified Floating Overlay Widget."""

from dataclasses import replace
import time

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from voice_stt_client.ui.floating_overlay import OverlayAppearance, OverlayConfig, create_overlay

from voice_stt_client.core.activation_mirror import MirrorState
from voice_stt_client.core.protocol_v2 import InputPhase
from voice_stt_client.core.v2_transport import V2TransportState as Transport
from .connection_presentation import connection_tooltip
from .presentation import presentation_for_v2_snapshot
from .v2_overlay_menu import OverlayTrayMenu
from .v2_overlay_text import OverlayTranscript


# Colors and effects from the accepted overlay, assigned here by the host.
_BLUE = ('#103C85', '#A9DDF8')
_GREEN = ('#087A38', '#9BF0AB')
_ORANGE_DARK, _ORANGE_LIGHT = '#B45309', '#FFC24D'
_WHITE, _RED, _YELLOW, _DARK, _GREY = '#FFFFFF', '#CE2028', '#FFDD32', '#202020', '#C7CCD2'
_RETRY = {Transport.CONNECTING, Transport.ACCEPTING, Transport.CONFIGURING, Transport.BACKOFF}


def _starting_position(config, legacy):
    if config.center is not None:
        return config.center
    if legacy.position == 'bottom_center' and legacy.margin == 60:
        return None
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return None
    area = screen.availableGeometry()
    offset = min(legacy.margin + config.appearance['circle_diameter'] // 2,
                 min(area.width(), area.height()) // 2)
    x = area.center().x()
    if legacy.position.endswith('left'):
        x = area.left() + offset
    elif legacy.position.endswith('right'):
        x = area.right() - offset
    y = area.top() + offset if legacy.position.startswith('top') else area.bottom() - offset
    return x, y


class V2Overlay(QObject):
    preference_changed = Signal(str, object)

    def __init__(self, config, legacy, tray, parent):
        super().__init__(parent)
        self._config = config
        self._started = self._disposed = self._applying = False
        self._view = self._snapshot = None
        self._publication = 0
        self._retired_scope = None
        self._fatal = self._hint = ''
        self._hint_message = None
        self._muted = False
        self._operational = self._recovery_pending = self._confirming = False
        self.widget = create_overlay(OverlayConfig.from_mapping(config.appearance),
                                     position=_starting_position(config, legacy), parent=self)
        self._text = OverlayTranscript(self.widget, config)
        self.menu = OverlayTrayMenu(tray, self.widget, self)
        self._hint_timer = QTimer(self, singleShot=True)
        self._hint_timer.timeout.connect(self._clear_hint)
        self.widget.visibilityChanged.connect(self._visibility_changed)
        self.widget.expandedChanged.connect(self._expanded_changed)
        self.widget.positionChanged.connect(self._position_changed)
        self._render()

    def start(self):
        self._started = True
        self.apply_config(self._config)

    def apply_config(self, config):
        self._applying = True
        try:
            if self._config.appearance != config.appearance:
                self.widget.set_config(OverlayConfig.from_mapping(config.appearance))
            self._text.configure(config, self._view)
            self._config = config
            if config.center is not None and self.widget.position().toTuple() != config.center:
                self.widget.set_position(config.center)
            if self._started:
                if config.expanded and self.widget.open_reason() != 'manual':
                    self.widget.expand()
                elif not config.expanded and self.widget.open_reason() == 'manual':
                    self.widget.collapse()
                (self.widget.show if config.visible else self.widget.hide)()
        finally:
            self._applying = False
        if config.center is not None and self.widget.position().toTuple() != config.center:
            self._position_changed(self.widget.position())

    def toggle_visibility(self):
        if self._started and not self._disposed:
            self.widget.toggle_visibility()

    def toggle_expanded(self):
        if self._started and not self._disposed:
            self.widget.toggle_expanded()

    def _visibility_changed(self, visible):
        if not visible:
            self._confirming = False
            self._clear_hint()
        self._write_preference('visible', visible)

    def _expanded_changed(self, expanded):
        self._write_preference('expanded', bool(expanded and self.widget.open_reason() == 'manual'))

    def _position_changed(self, position):
        self._write_preference('center', position.toTuple())

    def _write_preference(self, key, value):
        if self._started and not self._applying and not self._disposed:
            self.preference_changed.emit(key, value)

    def set_muted(self, muted):
        self._muted = muted
        if muted:
            self._reset_recovery()
            self._reset_hint()
        self.menu.refresh()
        self._render()

    def apply_runtime_view(self, view):
        previous = self._view
        if (self._disposed or self._fatal or view.publication and view.publication <= self._publication
                or view.scope is not None and view.scope == self._retired_scope
                or previous is not None and view.scope is not None and view.scope == previous.scope
                and view.mirror.last_event_seq < previous.mirror.last_event_seq
                or previous is not None and view.generation < previous.generation):
            return False
        self._publication = view.publication or self._publication
        switched = previous is not None and previous.endpoint != view.endpoint
        changed_scope = previous is not None and previous.scope != view.scope
        if changed_scope and previous.scope is not None:
            self._retired_scope = previous.scope
        manual = view.transport == Transport.BLOCKED or view.reason == 'user_reconnect'
        if switched or manual or view.closing or view.recovery_required or view.transport in (
                Transport.CLOSED, Transport.STOPPING) or self._is_muted(view):
            self._reset_recovery()
        elif not view.ready and (view.connection_error or view.transport in _RETRY
                or view.mirror.state in (MirrorState.RESYNCING, MirrorState.RECONNECT_REQUIRED)):
            self._recovery_pending |= self._operational
            self._operational = self._confirming = False
        self._view = view
        if changed_scope or manual:
            self._snapshot = None
            self._reset_hint()
            self.widget.exit_interaction()
        elif self._hint_message and not self._hint_current(self._hint_message):
            self._reset_hint()
        if switched:
            self._text.finish()
            if self.widget.open_reason() == 'auto':
                self.widget.collapse()
            self.widget.clear_transcript()
        self._text.update(view)
        if view.ready and view.mirror.audio_available and not self._is_muted(view):
            self._operational = True
            if self._recovery_pending:
                if not self.widget.is_visible():
                    self._recovery_pending = False
                elif self._idle(view):
                    self._confirming = True
                    self._recovery_pending = False
        elif view.ready:
            self._operational = self._confirming = False
        self._render()
        return True

    def apply_feedback_snapshot(self, snapshot):
        view = self._view
        if (self._disposed or self._fatal or view is None or view.scope is None
                or not view.ready or view.connection_error
                or (snapshot.generation, snapshot.session_id) != (view.generation, view.session_id)
                or snapshot.event_seq < view.mirror.last_event_seq
                or self._snapshot is not None and snapshot.revision < self._snapshot.revision):
            return False
        self._snapshot = snapshot
        self._render()
        return True

    def show_feedback(self, message):
        if self._disposed or self._fatal or not self._hint_current(message):
            return
        self._hint_message = message
        self._hint = message.text
        self._hint_timer.start(message.duration_ms)
        self._render()

    def _clear_hint(self):
        self._reset_hint()
        self._render()

    def _reset_hint(self):
        self._hint_timer.stop()
        self._hint = ''
        self._hint_message = None

    def _hint_current(self, message):
        view = self._view
        if (view is None or not view.ready or view.connection_error or view.closing
                or self._is_muted(view) or not view.mirror.audio_available):
            return False
        current = view.mirror.input
        if message.terminal:
            return current.activation_id == message.activation_id or current.phase == InputPhase.IDLE
        if message.watchdog is not None:
            active = view.mirror.activations.get(current.activation_id)
            return bool(active and current.activation_id == message.activation_id
                        and active.watchdog == message.watchdog)
        return True

    def _is_muted(self, view):
        return self._muted or (view is not None and view.microphone_muted)

    def _reset_recovery(self):
        self._operational = self._recovery_pending = self._confirming = False

    @staticmethod
    def _idle(view):
        return view.mirror.input.phase == InputPhase.IDLE and not any(
            activation.status == 'draining' for activation in view.mirror.activations.values())

    def show_core_failure(self, reason):
        if self._disposed:
            return
        self._fatal = reason or 'Core wurde unerwartet beendet'
        self._clear_hint()
        self._text.finish()
        self.widget.exit_interaction()

    def _appearance(self):
        view = self._view
        if self._fatal:
            return OverlayAppearance(_RED, _WHITE, tooltip='Voice STT Client – Client-Kern ausgefallen')
        if view is None:
            return OverlayAppearance(_YELLOW, _DARK, tooltip='Voice STT Client startet')
        if view.connection_error:
            return OverlayAppearance(_RED, _WHITE, tooltip=connection_tooltip(view))
        if not view.ready or view.closing:
            retrying = not (view.closing or view.recovery_required) and (
                view.transport in _RETRY or view.transport == Transport.READY and view.scope is not None
                and view.mirror.state in (MirrorState.RESYNCING, MirrorState.RECONNECT_REQUIRED))
            return OverlayAppearance(_YELLOW, _DARK, effect='spin' if retrying else 'none',
                                     tooltip=connection_tooltip(view))
        if self._is_muted(view):
            return OverlayAppearance(_GREY, _RED, symbol_ext=True, tooltip='Mikrofon stummgeschaltet')
        mirror = view.mirror
        if not mirror.audio_available:
            return OverlayAppearance(_YELLOW, _DARK, tooltip='Mikrofon nicht verfügbar')
        dark, light = _BLUE if mirror.trigger.get('configured', {}).get('wakeWord') else _GREEN
        phase = mirror.input.phase
        if phase == InputPhase.WAITING_FIRST_SPEECH:
            return OverlayAppearance(light, _ORANGE_DARK, effect='breathe', tooltip='Wartet auf Sprache')
        if phase == InputPhase.FOLLOWUP_WAIT:
            return OverlayAppearance(light, _ORANGE_DARK, effect='breathe', tooltip='Wartet auf Fortsetzung')
        if phase == InputPhase.SEGMENT_ACTIVE:
            return OverlayAppearance(light, _ORANGE_LIGHT, effect='glow', tooltip='Sprache wird aufgenommen')
        if not self._idle(view):
            return OverlayAppearance(dark, _ORANGE_DARK, effect='spin', tooltip='Transkription wird verarbeitet')
        if self._confirming:
            return OverlayAppearance(dark, _WHITE, effect='confirm', tooltip='Wieder betriebsbereit')
        return OverlayAppearance(dark, _WHITE, tooltip='Bereit')

    def _render(self):
        if self._disposed:
            return
        appearance = self._appearance()
        if appearance.effect != 'confirm':
            self._confirming = False
        notes = [appearance.tooltip]
        connected = self._view is not None and self._view.ready and not self._view.connection_error
        if self._hint and connected:
            notes.append(self._hint)
        if self._snapshot is not None and not self._fatal and connected:
            feedback = presentation_for_v2_snapshot(self._snapshot, now=time.monotonic()).tooltip.splitlines()
            notes.extend(line for line in feedback[1:] if line not in notes)
        self.widget.set_appearance(replace(appearance, tooltip='\n'.join(dict.fromkeys(notes))))

    def dispose(self):
        self._disposed = True
        self._hint_timer.stop()
        self.menu.dispose()
        self.widget.dispose()
