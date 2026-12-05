"""Native Win32 global hotkeys integrated through Qt's native event filter."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import random
import sys
from typing import Callable, Optional, Protocol

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication

from voice_stt_client.core.config import normalize_hotkey_spec
from voice_stt_client.core.v2_controls import ControlConfig, ControlSlot
from voice_stt_client.core.observability.adapters.client_events import ClientEventEmitter
from voice_stt_client.core.observability.ingress import NULL_INGRESS

logger = logging.getLogger("ui.hotkeys")

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

HOTKEY_ID_TOGGLE = 0x5101
HOTKEY_ID_REINSERT_LAST = 0x5102
HOTKEY_ID_FINISH = 0x5103
HOTKEY_ID_CANCEL = 0x5104
HOTKEY_ID_OVERLAY_TOGGLE = 0x5105

# CONTRACTS §12.2: client.hotkey.pressed carries WHICH action was triggered,
# not the key. The key combination is a user setting and belongs in the
# configuration record, not in one audit line per press.
HOTKEY_ACTION_NAMES = {
    HOTKEY_ID_TOGGLE: "toggle",
    HOTKEY_ID_REINSERT_LAST: "reinsert_last",
    HOTKEY_ID_FINISH: "finish",
    HOTKEY_ID_CANCEL: "cancel",
    HOTKEY_ID_OVERLAY_TOGGLE: "overlay_toggle",
}

_MODIFIER_BITS = {
    "Ctrl": MOD_CONTROL,
    "Alt": MOD_ALT,
    "Shift": MOD_SHIFT,
    "Win": MOD_WIN,
}
_NAMED_VIRTUAL_KEYS = {
    "Space": 0x20,
    "PageUp": 0x21,
    "PageDown": 0x22,
    "End": 0x23,
    "Home": 0x24,
    "Left": 0x25,
    "Up": 0x26,
    "Right": 0x27,
    "Down": 0x28,
    "Insert": 0x2D,
    "Delete": 0x2E,
    "Enter": 0x0D,
    "Tab": 0x09,
    "Escape": 0x1B,
    "Backspace": 0x08,
}

HOTKEY_FIELDS = {
    HOTKEY_ID_TOGGLE: "toggle_key",
    HOTKEY_ID_REINSERT_LAST: "reinsert_last_key",
    HOTKEY_ID_FINISH: "finish_key",
    HOTKEY_ID_CANCEL: "cancel_key",
    HOTKEY_ID_OVERLAY_TOGGLE: "overlay_toggle_key",
}

# New IDs on every successful/attempted replacement invalidate queued messages
# from a previous role assignment. IDs are process-wide, never reused.
_V2_IDS = iter(range(0x6000, 0xBFFF))


def hotkey_suggestion_pool() -> list[str]:
    """Use one conservative candidate pool for all automatic suggestions."""
    return [
        f"{modifiers}+F{key}"
        for modifiers in ("Ctrl+Alt+Shift", "Ctrl+Shift", "Ctrl+Alt")
        for key in range(5, 12)
    ]


def fallback_hotkeys(excluded: set[str] | None = None) -> list[str]:
    """Unusual Windows combinations, shuffled to avoid a universal collision."""
    blocked = set()
    for candidate in excluded or ():
        try:
            blocked.add(normalize_hotkey_spec(candidate))
        except (ValueError, TypeError):
            continue
    pool = hotkey_suggestion_pool()
    random.SystemRandom().shuffle(pool)
    return [candidate for candidate in pool if normalize_hotkey_spec(candidate) not in blocked]


def hotkey_failure_message(error: Exception | None) -> str:
    """User-facing categories; Win32 does not reveal who owns a hotkey."""
    if isinstance(error, OSError):
        if error.errno == 1409:
            return "Diese Tastenkombination ist bereits durch Windows oder eine andere App belegt."
        if error.errno in (5, 1260):
            return "Windows hat die Registrierung dieser Tastenkombination verweigert."
        return "Windows konnte die Tastenkombination nicht registrieren."
    if isinstance(error, ValueError):
        return "Die Tastenkombination ist ungültig oder doppelt vergeben."
    return "Die Tastenkombination konnte nicht aktiviert werden."


def probe_hotkey_availability(
    candidate: str, *, backend: HotkeyBackend | None = None,
) -> bool:
    """Check a candidate via Win32; never keep a probe registration.

    Availability is a point-in-time check, not a reservation. The final
    transactional Apply still has to register the actual hotkey.
    """
    try:
        spec = parse_hotkey(candidate)
        hotkey_backend = backend or CtypesHotkeyBackend()
        hotkey_backend.register(0, 0x51FE, spec.modifiers, spec.virtual_key)
    except (OSError, ValueError, KeyError):
        return False
    hotkey_backend.unregister(0, 0x51FE)
    return True


def find_available_hotkey(
    excluded: set[str] | None = None,
    *,
    backend: HotkeyBackend | None = None,
) -> str | None:
    """Probe candidate combos through Windows, releasing the probe immediately.

    The final Apply must register again: probing alone is never an accepted
    setting, because another application may take the combination meanwhile.
    """
    hotkey_backend = backend or CtypesHotkeyBackend()
    for candidate in fallback_hotkeys(excluded):
        if probe_hotkey_availability(candidate, backend=hotkey_backend):
            return candidate
    return None


@dataclass(frozen=True)
class HotkeySpec:
    canonical: str
    modifiers: int
    virtual_key: int


def parse_hotkey(value: str) -> HotkeySpec:
    """Parse a validated config hotkey into Win32 modifier and key codes."""
    canonical = normalize_hotkey_spec(value)
    tokens = canonical.split("+")
    key_name = tokens[-1]
    modifiers = MOD_NOREPEAT
    for token in tokens[:-1]:
        modifiers |= _MODIFIER_BITS[token]

    if len(key_name) == 1 and key_name.isalnum():
        virtual_key = ord(key_name.upper())
    elif key_name.startswith("F") and key_name[1:].isdigit():
        virtual_key = 0x70 + int(key_name[1:]) - 1
    else:
        virtual_key = _NAMED_VIRTUAL_KEYS[key_name]

    return HotkeySpec(
        canonical=canonical,
        modifiers=modifiers,
        virtual_key=virtual_key,
    )


class HotkeyBackend(Protocol):
    def register(
        self, window_handle: int, hotkey_id: int, modifiers: int, virtual_key: int
    ) -> None: ...

    def unregister(self, window_handle: int, hotkey_id: int) -> None: ...


class CtypesHotkeyBackend:
    """Small checked wrapper around RegisterHotKey/UnregisterHotKey."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Native global hotkeys require Windows")
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.RegisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        self._user32 = user32

    def register(
        self, window_handle: int, hotkey_id: int, modifiers: int, virtual_key: int
    ) -> None:
        if not self._user32.RegisterHotKey(
            window_handle, hotkey_id, modifiers, virtual_key
        ):
            error = ctypes.get_last_error()
            raise OSError(
                error,
                f"RegisterHotKey failed for id={hotkey_id}",
            )

    def unregister(self, window_handle: int, hotkey_id: int) -> None:
        if not self._user32.UnregisterHotKey(window_handle, hotkey_id):
            error = ctypes.get_last_error()
            if error:
                logger.debug(
                    "UnregisterHotKey returned false for id=%s (error=%s)",
                    hotkey_id,
                    error,
                )


class GlobalHotkeyManager(QAbstractNativeEventFilter):
    """Own two atomically registered application hotkeys."""

    def __init__(
        self,
        *,
        toggle_key: str,
        reinsert_last_key: str,
        on_toggle: Callable[[], None],
        on_reinsert_last: Callable[[], None],
        finish_key: Optional[str] = None,
        cancel_key: Optional[str] = None,
        overlay_toggle_key: Optional[str] = None,
        on_finish: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
        on_overlay_toggle: Optional[Callable[[], None]] = None,
        enabled: bool = True,
        backend: Optional[HotkeyBackend] = None,
        application: Optional[QCoreApplication] = None,
        observability=NULL_INGRESS,
    ) -> None:
        super().__init__()
        self._observe = ClientEventEmitter(observability, component="ui.hotkeys")
        self._action_names = HOTKEY_ACTION_NAMES
        self.enabled = enabled
        self.toggle_spec = parse_hotkey(toggle_key)
        self.reinsert_last_spec = parse_hotkey(reinsert_last_key)
        self._specs: dict[int, HotkeySpec] = {
            HOTKEY_ID_TOGGLE: self.toggle_spec,
            HOTKEY_ID_REINSERT_LAST: self.reinsert_last_spec,
        }
        self._callbacks: dict[int, Callable[[], None]] = {
            HOTKEY_ID_TOGGLE: on_toggle,
            HOTKEY_ID_REINSERT_LAST: on_reinsert_last,
        }
        optional = (
            (HOTKEY_ID_FINISH, finish_key, on_finish),
            (HOTKEY_ID_CANCEL, cancel_key, on_cancel),
            (HOTKEY_ID_OVERLAY_TOGGLE, overlay_toggle_key, on_overlay_toggle),
        )
        for hotkey_id, value, callback in optional:
            if value is None or not value.strip():
                continue
            if callback is None:
                raise ValueError(f"callback missing for configured hotkey id={hotkey_id}")
            self._specs[hotkey_id] = parse_hotkey(value)
            self._callbacks[hotkey_id] = callback
        canonical = [spec.canonical for spec in self._specs.values()]
        if len(canonical) != len(set(canonical)):
            raise ValueError("all configured action hotkeys must differ")
        self._backend = backend
        self._application = application or QCoreApplication.instance()
        self._registered_ids: list[int] = []
        self._installed = False
        self.last_failure: tuple[int, Exception] | None = None

    @property
    def is_registered(self) -> bool:
        return bool(self._registered_ids) or not self.enabled

    def register(self) -> bool:
        if not self.enabled:
            return True
        if self._registered_ids:
            return True
        if self._application is None:
            raise RuntimeError("QCoreApplication must exist before hotkeys register")
        if self._backend is None:
            self._backend = CtypesHotkeyBackend()

        registrations = tuple(self._specs.items())
        self.last_failure = None
        current_id = registrations[0][0]
        try:
            for hotkey_id, spec in registrations:
                current_id = hotkey_id
                self._backend.register(
                    0, hotkey_id, spec.modifiers, spec.virtual_key
                )
                self._registered_ids.append(hotkey_id)
            self._application.installNativeEventFilter(self)
            self._installed = True
            return True
        except Exception as exc:
            self.last_failure = (current_id, exc)
            logger.exception("Global hotkey registration failed.")
            self.unregister()
            return False

    def unregister(self) -> None:
        backend = self._backend
        for hotkey_id in reversed(self._registered_ids):
            try:
                if backend is not None:
                    backend.unregister(0, hotkey_id)
            except Exception:
                logger.exception(
                    "Failed to unregister global hotkey id=%s.", hotkey_id
                )
        self._registered_ids.clear()
        if self._installed and self._application is not None:
            self._application.removeNativeEventFilter(self)
        self._installed = False

    def dispatch_hotkey_id(self, hotkey_id: int, lparam: int | None = None) -> bool:
        """Dispatch an ID; public for deterministic native-event tests."""
        callback = self._callbacks.get(hotkey_id)
        if callback is None or hotkey_id not in self._registered_ids:
            return False
        if lparam is not None:
            spec = self._specs[hotkey_id]
            # Windows lParam contains modifiers (without MOD_NOREPEAT) and VK.
            if (lparam & 0xFFFF) != (spec.modifiers & ~MOD_NOREPEAT) or (lparam >> 16) & 0xFFFF != spec.virtual_key:
                return False
        # CONTRACTS §12.2: "ui/hotkeys.py -- heute voellig ungeloggt". Emitted
        # BEFORE the callback, so a press stays visible even if the command it
        # triggers fails; the callback's own outcome is a separate record.
        self._observe.audit(
            "client.hotkey.pressed",
            details={"action": self._action_names.get(hotkey_id, "unknown")},
        )
        try:
            callback()
        except Exception:
            logger.exception("Global hotkey callback failed for id=%s.", hotkey_id)
        return True

    def nativeEventFilter(self, event_type, message):  # noqa: N802 (Qt API)
        if sys.platform != "win32":
            return False, 0
        try:
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                handled = self.dispatch_hotkey_id(int(msg.wParam), int(msg.lParam))
                return handled, 0
        except Exception:
            logger.exception("Failed to decode native Windows message.")
        return False, 0


class V2HotkeyManager(GlobalHotkeyManager):
    """Qt-side role adapter with transactional Apply on the Qt/Win32 thread.

    on_control forwards ONE slot to the core bridge, which uses the published
    MirrorView to bind the intent. Utilities have their independent callbacks.
    Registration is independent of configured/effective trigger sources.
    """

    def __init__(self, config: ControlConfig, *, on_control, on_reinsert_last=None,
                 on_overlay_toggle=None, on_overlay_expand=None, backend=None, application=None,
                 observability=NULL_INGRESS):
        # Reuse the established checked backend, native filter and lifecycle.
        super().__init__(toggle_key="Ctrl+Shift+Space", reinsert_last_key="Ctrl+Alt+Space",
                         on_toggle=lambda: None, on_reinsert_last=lambda: None,
                         enabled=config.enabled, backend=backend, application=application,
                         observability=observability)
        self._on_control = on_control
        self._utilities = {"reinsert_last": on_reinsert_last, "overlay_toggle": on_overlay_toggle,
                           "overlay_expand": on_overlay_expand}
        self._applying = False
        self.rollback_failure = None
        self.config = config
        self._specs, self._callbacks, self._action_names = self._bindings(config)

    def _bindings(self, config):
        specs, callbacks, names = {}, {}, {}
        for role, key in ((ControlSlot.PRIMARY, config.primary_key),
                          (ControlSlot.SECONDARY, config.secondary_key),
                          (ControlSlot.WAKE_PAUSE, config.wake_pause_key),
                          ("reinsert_last", config.reinsert_last_key),
                          ("overlay_toggle", config.overlay_toggle_key),
                          ("overlay_expand", config.overlay_expand_key)):
            if not key:
                continue
            callback = (lambda slot=role: self._on_control(slot)) if isinstance(role, ControlSlot) else self._utilities[role]
            if callback is None:
                raise ValueError(f"callback missing for {role}")
            hotkey_id = next(_V2_IDS)
            specs[hotkey_id], callbacks[hotkey_id], names[hotkey_id] = parse_hotkey(key), callback, str(role)
        return specs, callbacks, names

    @property
    def role_ids(self):
        return {role: hotkey_id for hotkey_id, role in self._action_names.items()}

    def registered_key(self, role: ControlSlot) -> str | None:
        """Report an installed native binding, even when other roles are unbound."""
        hotkey_id = self.role_ids.get(str(role))
        if hotkey_id in self._registered_ids:
            return self._specs[hotkey_id].canonical
        return None

    @property
    def is_registered(self):
        return super().is_registered or not self._specs

    def register(self):
        if not self._specs:
            # An all-unbound profile is legitimate; there is no filter to install.
            return True
        return super().register()

    def dispatch_hotkey_id(self, hotkey_id, lparam=None):
        if self._applying:
            return False
        return super().dispatch_hotkey_id(hotkey_id, lparam)

    def apply(self, config: ControlConfig) -> bool:
        """Return true only after all actual registrations succeed.

        Prevalidation has no side effects. Partial failure restores the exact old
        bindings. A rare rollback OS failure disables dispatch and is reported;
        it is never presented as a successfully applied/rolled-back profile.
        Caller saves preferences only after this method returns true.
        """
        new = self._bindings(config)
        old = (self._specs, self._callbacks, self._action_names)
        old_config, was_active = self.config, bool(self._registered_ids) or not self.enabled
        self.rollback_failure = None
        self._applying = True
        try:
            self.unregister()
            self._specs, self._callbacks, self._action_names = new
            self.enabled = config.enabled
            if self.register():
                self.config = config
                return True
            failure = self.last_failure
            self._specs, self._callbacks, self._action_names = old
            self.enabled = old_config.enabled
            if was_active and not self.register():
                self.rollback_failure = self.last_failure
            self.last_failure = failure
            return False
        finally:
            self._applying = False
