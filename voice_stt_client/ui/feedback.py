"""Optional, non-blocking and failure-tolerant mapped sound feedback."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable, Optional
from collections import OrderedDict

from PySide6.QtCore import QObject, QUrl, Signal, Slot, Qt
from PySide6.QtMultimedia import QSoundEffect

from voice_stt_client.core.config import FeedbackConfig
from voice_stt_client.core.event_models import CanonicalEventType
from voice_stt_client.core.feedback_mapping import LedVerb, SoundCueId, SoundEffect as MappedSoundEffect
from voice_stt_client.core.feedback_sound_editing import (
    SoundPathError,
    default_cue_value,
    inspect_sound_value,
    package_resource_root,
    resolve_sound_value,
)

logger = logging.getLogger("ui.feedback")


def application_resource_root() -> Path:
    """Return the package root for source and PyInstaller data files."""
    return package_resource_root()


def resolve_sound_asset(path_value: str, *, resource_root: Path | None = None) -> Path:
    """Resolve an external absolute path or one bundled application asset.

    Also understands SoundSelectionWidget references (``bundled:``/``external:``)
    and refuses ambiguous or escaping relative paths with ``SoundPathError``
    (a ``ValueError``) instead of handing them to the file system.
    """
    path = resolve_sound_value(path_value, resource_root=resource_root or application_resource_root())
    if path is None:
        raise SoundPathError("no sound configured")
    return path


class SoundFeedback(QObject):
    failure = Signal(str)

    def __init__(
        self,
        config: FeedbackConfig,
        parent: Optional[QObject] = None,
        *,
        effect_factory: Optional[Callable[[QObject], QSoundEffect]] = None,
        resource_root: Path | None = None,
    ):
        super().__init__(parent)
        self.config = config
        self._effect_factory = effect_factory or QSoundEffect
        self._resource_root = resource_root
        self._effects: dict[SoundCueId, QSoundEffect] = {}
        self._reported_failures: set[str] = set()
        # AP-FINAL-CONNECTION-R03 (WP5): per-cue load fallback; the configured
        # value itself is never changed (it stays visible in the settings).
        self._usable: dict[SoundCueId, tuple[Optional[str], Optional[Path], str]] = {}

    def apply_config(self, config: FeedbackConfig) -> None:
        for effect in self._effects.values():
            try:
                effect.stop()
                effect.deleteLater()
            except Exception:
                logger.debug("Could not release old sound effect.", exc_info=True)
        self._effects.clear()
        self.config = config
        self._reported_failures.clear()
        self._usable.clear()

    def usable_path(self, cue: SoundCueId) -> tuple[Optional[Path], str]:
        """(file actually played, 'configured'|'default'|'disabled'|'unset').

        Validated once per configuration: the configured file, else the
        packaged default sound for the cue, else the cue is disabled.
        """
        value = self._path_for_cue(cue)
        cached = self._usable.get(cue)
        if cached is not None and cached[0] == value:
            return cached[1], cached[2]
        root = self._resource_root or application_resource_root()
        if not value:
            result = (None, "unset")
        else:
            check = inspect_sound_value(value, resource_root=root)
            if check.ok and check.path is not None:
                result = (check.path, "configured")
            else:
                default = inspect_sound_value(default_cue_value(cue), resource_root=root)
                if default.ok and default.path is not None:
                    result = (default.path, "default")
                else:
                    result = (None, "disabled")
                self._report_failure(
                    f"fallback:{cue.value}",
                    "Configured sound for cue %s is not usable (%s); using %s.",
                    cue.value, check.status.value,
                    "the packaged default" if result[1] == "default" else "no sound",
                )
        self._usable[cue] = (value, *result)
        return result

    def play(self, effect: Optional[MappedSoundEffect]) -> bool:
        if not self.config.sounds_enabled or effect is None:
            return False
        if effect.action == "stop":
            player = self._effects.get(effect.cue)
            if player is None:
                return False
            player.stop()
            return True
        if effect.cue is not SoundCueId.TIMEOUT_TICK:
            timeout_player = self._effects.get(SoundCueId.TIMEOUT_TICK)
            if timeout_player is not None:
                timeout_player.stop()
        path, _origin = self.usable_path(effect.cue)
        if path is None:
            return False
        if not path.is_file():
            self._report_failure(
                f"missing:{effect.cue.value}:{path}",
                "Sound asset is unavailable: %s",
                path,
            )
            self._usable.pop(effect.cue, None)
            return False
        try:
            player = self._effect_for_cue(effect.cue)
            source = QUrl.fromLocalFile(str(path.resolve()))
            if player.source() != source:
                player.setSource(source)
            player.setVolume(float(effect.volume))
            player.play()
            return True
        except Exception:
            self._report_failure(
                f"backend:{effect.cue.value}",
                "Sound feedback failed for %s.",
                effect.cue.value,
                exception=True,
            )
            return False

    def _path_for_cue(self, cue: SoundCueId) -> Optional[str]:
        return {
            SoundCueId.WAKE_WORD: self.config.wake_word_sound,
            SoundCueId.START: self.config.start_sound,
            SoundCueId.STOP: self.config.stop_sound,
            SoundCueId.COMPLETE: self.config.complete_sound,
            SoundCueId.CANCEL: self.config.cancel_sound,
            SoundCueId.WARNING: self.config.warning_sound,
            SoundCueId.ERROR: self.config.error_sound,
            SoundCueId.TIMEOUT_TICK: self.config.timeout_tick_sound,
        }[cue]

    def _effect_for_cue(self, cue: SoundCueId) -> QSoundEffect:
        existing = self._effects.get(cue)
        if existing is not None:
            return existing
        effect = self._effect_factory(self)
        status_changed = getattr(effect, "statusChanged", None)
        if status_changed is not None:
            status_changed.connect(
                lambda *_, selected=cue, player=effect: self._check_status(
                    selected, player
                )
            )
        self._effects[cue] = effect
        return effect

    def _check_status(self, cue: SoundCueId, effect: QSoundEffect) -> None:
        try:
            is_error = effect.status() == QSoundEffect.Status.Error
        except Exception:
            is_error = True
        if is_error:
            self._report_failure(
                f"load:{cue.value}",
                "Sound backend could not load cue %s.",
                cue.value,
            )

    def _report_failure(
        self,
        key: str,
        message: str,
        *args: object,
        exception: bool = False,
    ) -> None:
        if key in self._reported_failures:
            return
        if len(self._reported_failures) >= 64:
            self._reported_failures.pop()
        self._reported_failures.add(key)
        if exception:
            logger.exception(message, *args)
        else:
            logger.warning(message, *args)
        self.failure.emit(key)


__all__ = ["SoundFeedback", "application_resource_root", "resolve_sound_asset"]


class V2FeedbackOutput(QObject):
    """Queued main-thread fanout to the existing tray/overlay/sound/LEFX ports.

    Adapter errors are independent and reported only once by category. This
    port has no reference to transport/controls/history or audio. App wiring is
    AP100; checkpoints may connect controlled adapters to this actual port.
    """
    decision_received = Signal(object)
    failure = Signal(str)

    def __init__(self, *, tray, overlay, sound, led, parent=None):
        super().__init__(parent)
        self.tray, self.overlay, self.sound, self.led = tray, overlay, sound, led
        self._identity = None
        self._revision = -1
        self._reported = set()
        self._seen_impulses = OrderedDict()
        self._persistent_revision = None
        self._warning = None
        self._warning_sound = None
        self._warning_overlay = None
        self._closed = False
        self.decision_received.connect(self.apply, Qt.ConnectionType.QueuedConnection)

    def _call(self, category, operation):
        try:
            operation()
        except Exception:
            if category not in self._reported:
                self._reported.add(category)
                self.failure.emit(category)

    @Slot(object)
    def apply(self, decision):
        from voice_stt_client.core.feedback_reducer import FeedbackDecision
        from voice_stt_client.ui.presentation import presentation_for_feedback_decision
        if self._closed or not isinstance(decision, FeedbackDecision) or not decision.publish or decision.replay:
            return
        snapshot = decision.snapshot
        if snapshot is None:
            return
        identity = (snapshot.generation, snapshot.session_id)
        if self._identity is not None:
            if snapshot.generation < self._identity[0]:
                return
            if snapshot.generation == self._identity[0]:
                if snapshot.revision < self._revision:
                    return
                if identity != self._identity and (
                    snapshot.revision == self._revision
                    or snapshot.session_id is not None and self._identity[1] is not None
                ):
                    return
        self._identity, self._revision = identity, snapshot.revision
        if decision.persistent:
            publication = identity, snapshot.revision
            if publication == self._persistent_revision:
                return
            self._persistent_revision = publication
        if self._warning is not None and self._warning != (identity, snapshot.watchdog):
            self._clear_warning()
        if not decision.persistent and decision.event is not None:
            key = (identity, decision.event.correlation_id or decision.event.event_id)
            if key in self._seen_impulses:
                return
            self._seen_impulses[key] = None
            while len(self._seen_impulses) > 2048:
                self._seen_impulses.popitem(last=False)
        warning = (decision.event is not None and snapshot.watchdog is not None and
                   decision.event.event_type == CanonicalEventType.CLIENT_DICTATION_TIMEOUT_WARNING)
        if warning:
            self._warning = (identity, snapshot.watchdog)
        def update_overlay():
            if self.overlay.apply_feedback_snapshot(snapshot) is not False:
                message = presentation_for_feedback_decision(decision, operating_mode='hotkey')
                if message is not None:
                    self.overlay.show_feedback(message)
        if snapshot.session_id is not None:
            self._call('tray_failed', lambda: self.tray.update_feedback_decision(decision))
            self._call('overlay_failed', update_overlay)
        if decision.rule.sound is not None:
            effect = decision.rule.sound
            def sound():
                if self.sound.play(effect) is not False:
                    if self._warning_sound is not None and effect.cue == self._warning_sound.cue:
                        self._warning_sound = None
                    if warning and effect.action == 'play':
                        self._warning_sound = effect
            self._call('sound_failed', sound)
        if decision.rule.led:
            def led():
                if self.led.submit(decision.rule.led, live=not decision.persistent) is False:
                    return
                overlay = next((call for call in reversed(decision.rule.led) if call.verb == LedVerb.SET_OVERLAY), None)
                if overlay is not None:
                    self._warning_overlay = None
                    if warning:
                        # LEFX has one timed-overlay slot. Replacing it leaves
                        # persistent state and the independent event lane intact.
                        replacement = decision.watchdog_clear_led or (overlay,)
                        calls = tuple(replace(call, config=dict(call.config, duration_ms=1)) for call in replacement)
                        self._warning_overlay = (time.monotonic() + overlay.config['duration_ms'] / 1000, calls)
            self._call('led_unavailable', led)

    def _clear_warning(self):
        self._warning = None
        sound, self._warning_sound = self._warning_sound, None
        overlay, self._warning_overlay = self._warning_overlay, None
        if sound is not None:
            self._call('sound_failed', lambda: self.sound.play(replace(sound, action='stop')))
        if overlay is not None and time.monotonic() < overlay[0]:
            self._call('led_unavailable', lambda: self.led.submit(overlay[1], live=True))

    def close(self):
        """Invalidate already queued decisions before owner shutdown."""
        self._closed = True
        self._clear_warning()


__all__.append('V2FeedbackOutput')
