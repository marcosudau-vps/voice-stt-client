"""
Configuration model for the RealtimeSTT client.

Loads settings from a YAML file with sensible defaults.
All paths are resolved relative to the application directory.
"""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
import copy
import dataclasses
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

from voice_stt_client.core.feedback_mapping import FeedbackMappingConfig, default_feedback_mappings
from voice_stt_client.core.v2_overlay_config import V2OverlayConfig
from voice_stt_client.core.data_paths import LAYOUT as DATA_LAYOUT
from voice_stt_client.core import config_layers as layers_module
from voice_stt_client.core.config_layers import (
    ConfigLayers, ConfigPersistenceError, LoadFallback, OverrideLayer, PersistReceipt,
)

logger = logging.getLogger(__name__)

# Application directory: where app.py lives
APP_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = APP_DIR / "config.yaml"
LED_SINKS = ("respeaker", "simulator", "null")
"""Where LEFX puts its frames. 'simulator' needs the optional package installed."""
# One neutral resolution for source/installed/portable (core/data_paths.py):
# the home of *this* major version (``<root>/v<major>`` or portable ``Data``).
# There is no V1 or %LOCALAPPDATA% fallback (AP-FINAL-CONNECTION-R03).
DEFAULT_USER_DATA_DIR = DATA_LAYOUT.home
# Compatibility name for integrations that already import this constant.
DEFAULT_LOCAL_APP_DIR = DEFAULT_USER_DATA_DIR
DEFAULT_LOG_DIR = DATA_LAYOUT.logs_dir
DEFAULT_USER_CONFIG_PATH = DATA_LAYOUT.config_path

# AP-FINAL-CONNECTION-R03 (§62/63): the one place that names the default V2
# server. The health URL is always derived from the WebSocket URL.
DEFAULT_SERVER_URL = "wss://voice-stt-server.marcosudau.com/ws/v2"


def derive_health_url(url: str) -> str:
    """``wss://host[:port]/ws/v2`` -> ``https://host[:port]/health`` (ws -> http)."""
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError):
        return ""
    scheme = {"wss": "https", "ws": "http"}.get(parts.scheme)
    if scheme is None or not parts.netloc:
        return ""
    return urlunsplit((scheme, parts.netloc, "/health", "", ""))


DEFAULT_HEALTH_URL = derive_health_url(DEFAULT_SERVER_URL)

_HOTKEY_MODIFIER_ALIASES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "shift": "Shift",
    "alt": "Alt",
    "win": "Win",
    "windows": "Win",
    "super": "Win",
    "meta": "Win",
}
_HOTKEY_NAMED_KEYS = {
    "space": "Space",
    "enter": "Enter",
    "return": "Enter",
    "tab": "Tab",
    "escape": "Escape",
    "esc": "Escape",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
}
_HOTKEY_MODIFIER_ORDER = ("Ctrl", "Alt", "Shift", "Win")


def normalize_hotkey_spec(value: str) -> str:
    """Validate and normalize a user-visible global hotkey specification."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("hotkey must be a non-empty string")

    cleaned = re.sub(r"<\s*([^>]+?)\s*>", r"\1", value.strip())
    raw_tokens = [token.strip() for token in cleaned.split("+")]
    if not raw_tokens or any(not token for token in raw_tokens):
        raise ValueError(f"invalid hotkey syntax: {value!r}")

    modifiers: set[str] = set()
    key: Optional[str] = None
    for raw_token in raw_tokens:
        token = raw_token.casefold().replace("_", "").replace("-", "")
        modifier = _HOTKEY_MODIFIER_ALIASES.get(token)
        if modifier is not None:
            if modifier in modifiers:
                raise ValueError(f"duplicate hotkey modifier: {modifier}")
            modifiers.add(modifier)
            continue

        if key is not None:
            raise ValueError("hotkey must contain exactly one non-modifier key")
        if len(raw_token) == 1 and raw_token.isascii() and raw_token.isalnum():
            key = raw_token.upper()
        elif re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", token):
            key = token.upper()
        else:
            key = _HOTKEY_NAMED_KEYS.get(token)
            if key is None:
                raise ValueError(f"unsupported hotkey key: {raw_token!r}")

    if not modifiers:
        raise ValueError("global hotkey must contain at least one modifier")
    if key is None:
        raise ValueError("hotkey must contain exactly one non-modifier key")

    ordered = [name for name in _HOTKEY_MODIFIER_ORDER if name in modifiers]
    return "+".join((*ordered, key))


@dataclass
class ServerConfig:
    """WebSocket server connection settings."""

    url: str = DEFAULT_SERVER_URL
    # Derived from ``url`` (``__post_init__``); kept as a field for readers.
    health_url: str = DEFAULT_HEALTH_URL
    reconnect_min_delay: float = 0.5
    reconnect_max_delay: float = 30.0
    reconnect_jitter: float = 0.3
    server_busy_min_delay: float = 10.0
    ping_interval: float = 10.0
    ping_timeout_count: int = 3
    start_confirmation_timeout: float = 10.0
    hello_timeout: float = 5.0
    ready_timeout: float = 180.0
    # AP-FINAL-CONNECTION-R03 (WP8): optional, explicit connection fallback to
    # other configured addresses. Separate from automatic reconnect.
    connection_fallback: bool = False

    def __post_init__(self) -> None:
        self.health_url = derive_health_url(self.url) if isinstance(self.url, str) else ""

    def validate(self) -> None:
        """Validate server configuration ranges and consistency."""
        if not isinstance(self.url, str) or not self.url.strip():
            raise ValueError("server.url must be a non-empty string")
        if type(self.connection_fallback) is not bool:
            raise ValueError("server.connection_fallback must be a boolean")
        numeric_values = {
            "reconnect_min_delay": self.reconnect_min_delay,
            "reconnect_max_delay": self.reconnect_max_delay,
            "reconnect_jitter": self.reconnect_jitter,
            "server_busy_min_delay": self.server_busy_min_delay,
            "ping_interval": self.ping_interval,
            "start_confirmation_timeout": self.start_confirmation_timeout,
            "hello_timeout": self.hello_timeout,
            "ready_timeout": self.ready_timeout,
        }
        for name, value in numeric_values.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} must be a finite number")

        if (
            isinstance(self.ping_timeout_count, bool)
            or not isinstance(self.ping_timeout_count, int)
        ):
            raise ValueError("ping_timeout_count must be an integer >= 1")

        if self.reconnect_min_delay <= 0:
            raise ValueError("reconnect_min_delay must be > 0")
        if self.reconnect_max_delay < self.reconnect_min_delay:
            raise ValueError("reconnect_max_delay cannot be less than reconnect_min_delay")
        if self.reconnect_max_delay < self.server_busy_min_delay:
            raise ValueError("reconnect_max_delay cannot be less than server_busy_min_delay")
        if not (0.0 <= self.reconnect_jitter < 1.0):
            raise ValueError("reconnect_jitter must be >= 0.0 and < 1.0")
        if self.server_busy_min_delay <= 0:
            raise ValueError("server_busy_min_delay must be > 0")
        if self.ping_interval <= 0:
            raise ValueError("ping_interval must be > 0")
        if self.ping_timeout_count < 1:
            raise ValueError("ping_timeout_count must be >= 1")
        if self.start_confirmation_timeout <= 0:
            raise ValueError("start_confirmation_timeout must be > 0")
        if self.hello_timeout <= 0:
            raise ValueError("hello_timeout must be > 0")
        if self.ready_timeout <= 0:
            raise ValueError("ready_timeout must be > 0")


@dataclass
class EventStreamConfig:
    """Reliable `/ws/logs` transport limits without any access token data."""

    enabled: bool = True
    connect_timeout: float = 10.0
    handshake_timeout: float = 10.0
    replay_timeout: float = 60.0
    message_timeout: float = 30.0
    reconnect_min_delay: float = 0.5
    reconnect_max_delay: float = 30.0
    reconnect_jitter: float = 0.3
    max_message_size: int = 1024 * 1024
    queue_maxsize: int = 512
    cursor_persistence_enabled: bool = True
    cursor_path: Optional[str] = None

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("event_stream.enabled must be a boolean")
        if not isinstance(self.cursor_persistence_enabled, bool):
            raise ValueError(
                "event_stream.cursor_persistence_enabled must be a boolean"
            )
        for name, value in {
            "connect_timeout": self.connect_timeout,
            "handshake_timeout": self.handshake_timeout,
            "replay_timeout": self.replay_timeout,
            "message_timeout": self.message_timeout,
            "reconnect_min_delay": self.reconnect_min_delay,
            "reconnect_max_delay": self.reconnect_max_delay,
            "reconnect_jitter": self.reconnect_jitter,
        }.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"event_stream.{name} must be a finite number")
        for name in (
            "connect_timeout", "handshake_timeout", "replay_timeout",
            "message_timeout", "reconnect_min_delay", "reconnect_max_delay",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"event_stream.{name} must be > 0")
        if self.reconnect_max_delay < self.reconnect_min_delay:
            raise ValueError(
                "event_stream.reconnect_max_delay cannot be less than reconnect_min_delay"
            )
        if not 0.0 <= self.reconnect_jitter < 1.0:
            raise ValueError("event_stream.reconnect_jitter must be >= 0 and < 1")
        for name, value, minimum, maximum in (
            ("max_message_size", self.max_message_size, 1024, 64 * 1024 * 1024),
            ("queue_maxsize", self.queue_maxsize, 1, 100000),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not minimum <= value <= maximum
            ):
                raise ValueError(
                    f"event_stream.{name} must be between {minimum} and {maximum}"
                )
        if self.cursor_path is not None and (
            not isinstance(self.cursor_path, str) or not self.cursor_path.strip()
        ):
            raise ValueError("event_stream.cursor_path must be null or non-empty")
        if self.cursor_path is not None and not Path(self.cursor_path).expanduser().is_absolute():
            raise ValueError("event_stream.cursor_path must be an absolute path")

    @staticmethod
    def build_url(server_base_url: str, websocket_path: str) -> str:
        """Build a same-origin event URL from the server-confirmed path."""
        if not isinstance(server_base_url, str) or not server_base_url.strip():
            raise ValueError("server_base_url must be a non-empty string")
        base = urlsplit(server_base_url.strip())
        if base.scheme not in {"ws", "wss"} or not base.netloc:
            raise ValueError("server_base_url must be an absolute ws:// or wss:// URL")
        if base.username or base.password:
            raise ValueError("server_base_url must not contain credentials")
        if not isinstance(websocket_path, str) or not websocket_path.startswith("/"):
            raise ValueError("websocket_path must be an absolute server path")
        path = urlsplit(websocket_path)
        if path.scheme or path.netloc or path.query or path.fragment:
            raise ValueError("websocket_path must not change origin or contain a query")
        return urlunsplit((base.scheme, base.netloc, path.path, "", ""))


class OperatingMode(str, Enum):
    """Supported session-local operating modes."""

    HOTKEY = "hotkey"
    WAKE_WORD = "wake_word"


@dataclass
class SessionConfig:
    """Session-local recorder configuration exposed by the server."""

    mode: str = OperatingMode.HOTKEY.value
    manual_trigger_enabled: Optional[bool] = None
    wake_word_trigger_enabled: Optional[bool] = None
    wake_word_backend: Optional[str] = None
    wake_words: Optional[str] = "hey_jarvis"
    wake_word_inference_framework: Optional[str] = None
    wake_word_sensitivity: Optional[float] = None
    wake_word_activation_delay: Optional[float] = None
    wake_word_timeout: Optional[float] = None
    wake_word_buffer_duration: Optional[float] = None
    wake_word_followup_window: Optional[float] = None
    initial_speech_timeout: Optional[float] = None
    followup_timeout: Optional[float] = None
    extension_seconds: Optional[float] = None

    @property
    def effective_manual_trigger_enabled(self) -> bool:
        """Whether the hotkey may open an activation.

        An explicit flag always wins. Only when it is absent does the legacy
        ``mode`` field decide, and then exactly as the migration rule
        prescribes: ``hotkey`` means manual only, ``wake_word`` means wake word
        only. Defaulting to ``True`` here would silently migrate a wake-word
        installation to *both* triggers, which is forbidden.
        """
        if self.manual_trigger_enabled is not None:
            return bool(self.manual_trigger_enabled)
        return self.mode == OperatingMode.HOTKEY.value

    @property
    def effective_wake_word_trigger_enabled(self) -> bool:
        """Whether a wake word may open an activation."""
        if self.wake_word_trigger_enabled is not None:
            return bool(self.wake_word_trigger_enabled)
        return self.mode == OperatingMode.WAKE_WORD.value

    @property
    def wake_word_enabled(self) -> bool:
        """Alias kept for the existing consumers of the wake-word flag."""
        return self.effective_wake_word_trigger_enabled

    @property
    def migrated_from_legacy_mode(self) -> bool:
        """True while the session still relies on the old ``mode`` field."""
        return (
            self.manual_trigger_enabled is None
            and self.wake_word_trigger_enabled is None
        )

    @property
    def presentation_mode(self) -> str:
        """What the UI should show as the waiting state.

        Derived from the **effective trigger flags**, never from the legacy
        ``mode`` field: a session may well have the wake word enabled while
        ``mode`` still says ``hotkey``, and the UI would otherwise announce
        "waiting for hotkey" for a wake-word session.
        """
        if self.effective_wake_word_trigger_enabled:
            return OperatingMode.WAKE_WORD.value
        return OperatingMode.HOTKEY.value

    def validate(self) -> None:
        if self.mode not in {mode.value for mode in OperatingMode}:
            raise ValueError("session.mode must be 'hotkey' or 'wake_word'")
        optional_strings = {
            "session.wake_word_backend": self.wake_word_backend,
            "session.wake_words": self.wake_words,
            "session.wake_word_inference_framework": self.wake_word_inference_framework,
        }
        for name, value in optional_strings.items():
            if value is not None and (
                not isinstance(value, str) or not value.strip()
            ):
                raise ValueError(f"{name} must be null or a non-empty string")

        optional_numbers = {
            "session.wake_word_sensitivity": self.wake_word_sensitivity,
            "session.wake_word_activation_delay": self.wake_word_activation_delay,
            "session.wake_word_timeout": self.wake_word_timeout,
            "session.wake_word_buffer_duration": self.wake_word_buffer_duration,
            "session.wake_word_followup_window": self.wake_word_followup_window,
            "session.initial_speech_timeout": self.initial_speech_timeout,
            "session.followup_timeout": self.followup_timeout,
            "session.extension_seconds": self.extension_seconds,
        }
        for name, value in optional_numbers.items():
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{name} must be null or a finite number >= 0")
        if (
            self.wake_word_sensitivity is not None
            and self.wake_word_sensitivity > 1
        ):
            raise ValueError(
                "session.wake_word_sensitivity must be between 0 and 1"
            )
        for name, value in (
            ("session.manual_trigger_enabled", self.manual_trigger_enabled),
            ("session.wake_word_trigger_enabled", self.wake_word_trigger_enabled),
        ):
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{name} must be null or a boolean")

        if not self.effective_manual_trigger_enabled and (
            not self.effective_wake_word_trigger_enabled
        ):
            raise ValueError(
                "At least one trigger source (manual_trigger_enabled or "
                "wake_word_trigger_enabled) must be enabled"
            )




@dataclass
class DictationWindowConfig:
    """Hotkey-mode timing driven by authoritative server VAD events."""

    initial_speech_timeout: float = 15.0
    followup_timeout: float = 3.0
    extension_seconds: float = 15.0
    timeout_warning_seconds: float = 3.0

    def validate(self) -> None:
        for name, value in {
            "dictation_window.initial_speech_timeout": self.initial_speech_timeout,
            "dictation_window.followup_timeout": self.followup_timeout,
            "dictation_window.extension_seconds": self.extension_seconds,
            "dictation_window.timeout_warning_seconds": self.timeout_warning_seconds,
        }.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a finite number > 0")



@dataclass
class AudioConfig:
    """Microphone and audio capture settings."""

    device: Optional[int] = None  # None = system default
    sample_rate: int = 16000  # preferred; will resample if device doesn't support
    channels: int = 1
    chunk_duration_ms: int = 40  # ~40ms chunks like the browser reference client
    dtype: str = "int16"

    @property
    def chunk_frames(self) -> int:
        """Number of frames per chunk based on sample rate and duration."""
        return int(self.sample_rate * self.chunk_duration_ms / 1000)


@dataclass
class TextInjectionConfig:
    """How recognized text is inserted into the target application."""

    # Strategy for final text: "clipboard" (Ctrl+V), "sendkeys" (char-by-char), "both"
    final_strategy: str = "clipboard"
    # Delay between clipboard set and Ctrl+V (ms) - some apps need time
    paste_delay_ms: int = 50
    # Whether to add a trailing space after each final segment
    append_space: bool = True
    # Whether to warn about elevated target windows
    warn_elevated: bool = True


@dataclass
class HotkeyConfig:
    """Global hotkey configuration."""

    enabled: bool = True
    # Kept for backwards compatibility with the technical AP06 first stage.
    mode: str = "actions"
    toggle_key: str = "Ctrl+Shift+Space"
    reinsert_last_key: str = "Ctrl+Alt+Space"
    finish_key: Optional[str] = None
    cancel_key: Optional[str] = None
    overlay_toggle_key: Optional[str] = None
    # Deprecated legacy field accepted when loading older configuration files.
    key: Optional[str] = field(default=None, repr=False)
    auto_start: bool = False

    @property
    def effective_toggle_key(self) -> str:
        return self.key if self.key else self.toggle_key

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("hotkey.enabled must be a boolean")
        if self.mode not in {"toggle", "actions"}:
            raise ValueError("hotkey.mode must be 'toggle' or 'actions'")
        if not isinstance(self.auto_start, bool):
            raise ValueError("hotkey.auto_start must be a boolean")

        bindings = [
            self.effective_toggle_key,
            self.reinsert_last_key,
            self.finish_key,
            self.cancel_key,
            self.overlay_toggle_key,
        ]
        normalized = [
            normalize_hotkey_spec(value)
            for value in bindings
            if value is not None and value.strip()
        ]
        if len(normalized) != len(set(normalized)):
            raise ValueError("all configured action hotkeys must differ")


@dataclass
class OverlayConfig:
    """Floating overlay window settings."""

    enabled: bool = True
    # Position: "bottom_center", "top_right", "top_left", "bottom_right", "bottom_left"
    position: str = "bottom_center"
    # Overlay dimensions
    width: int = 600
    max_height: int = 100
    # Opacity (0.0 - 1.0)
    opacity: float = 0.85
    # How long to show after final text (seconds)
    fade_after: float = 2.0
    # Font size
    font_size: int = 14
    font_family: Optional[str] = None
    background_color: str = "#20242a"
    text_color: str = "#ffffff"
    # Offset from screen edge (pixels)
    margin: int = 60
    show_realtime_text: bool = True

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("overlay.enabled must be a boolean")
        if not isinstance(self.show_realtime_text, bool):
            raise ValueError("overlay.show_realtime_text must be a boolean")
        if self.font_family is not None and (
            not isinstance(self.font_family, str)
            or not self.font_family.strip()
        ):
            raise ValueError("overlay.font_family must be null or non-empty")
        for name, value in {
            "overlay.background_color": self.background_color,
            "overlay.text_color": self.text_color,
        }.items():
            if not isinstance(value, str) or re.fullmatch(
                r"#[0-9a-fA-F]{6}", value
            ) is None:
                raise ValueError(f"{name} must use #RRGGBB format")
        allowed_positions = {
            "bottom_center",
            "top_right",
            "top_left",
            "bottom_right",
            "bottom_left",
        }
        if not isinstance(self.position, str) or self.position not in allowed_positions:
            raise ValueError(
                f"overlay.position must be one of {sorted(allowed_positions)}"
            )
        positive_ints = {
            "overlay.width": self.width,
            "overlay.max_height": self.max_height,
            "overlay.font_size": self.font_size,
        }
        for name, value in positive_ints.items():
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if (
            isinstance(self.margin, bool)
            or not isinstance(self.margin, int)
            or self.margin < 0
        ):
            raise ValueError("overlay.margin must be a non-negative integer")
        numeric_values = {
            "overlay.opacity": self.opacity,
            "overlay.fade_after": self.fade_after,
        }
        for name, value in numeric_values.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} must be a finite number")
        if not 0.0 <= self.opacity <= 1.0:
            raise ValueError("overlay.opacity must be between 0.0 and 1.0")
        if self.fade_after < 0:
            raise ValueError("overlay.fade_after must be >= 0")


@dataclass
class HistoryMemoryConfig:
    """In-memory transcript history limits.

    ``max_entries`` of 0 means an unlimited in-memory history.
    """

    max_entries: int = 5


@dataclass
class HistoryPersistentConfig:
    """Persistent (SQLite) transcript history settings.

    Semantics for the limit values (matching the implementation roadmap):

    * ``max_entries: 0`` disables cleanup by entry count.
    * ``retention_days: 0`` disables cleanup by age.
    * ``min_characters`` is the threshold above which a final transcript is
      persisted even before any injection attempt is made.
    * ``store_failed_injections`` controls whether entries that later turn out
      to be skipped or failed are (re-)persisted for recovery.
    * ``store_all`` persists every final transcript regardless of length. This
      is an extension point for later configuration and defaults to ``False``.
    """

    enabled: bool = True
    max_entries: int = 100
    retention_days: int = 0
    min_characters: int = 1000
    store_failed_injections: bool = True
    store_all: bool = False
    # Database location. ``None`` resolves to the platform default inside the
    # local application data directory (never inside the repository).
    db_path: Optional[str] = None


@dataclass
class HistoryConfig:
    """Transcript history configuration for final transcripts."""

    enabled: bool = True
    memory: HistoryMemoryConfig = field(default_factory=HistoryMemoryConfig)
    persistent: HistoryPersistentConfig = field(default_factory=HistoryPersistentConfig)


@dataclass
class ClipboardConfig:
    """Clipboard backup and restore settings."""

    restore_previous: bool = False
    restore_delay_ms: int = 300
    backup_max_bytes: int = 1048576
    open_retries: int = 5
    open_retry_delay_ms: int = 20


@dataclass
class FeedbackConfig:
    """Optional non-blocking UI feedback."""

    sounds_enabled: bool = False
    wake_word_sound: Optional[str] = None
    start_sound: Optional[str] = None
    stop_sound: Optional[str] = None
    complete_sound: Optional[str] = None
    cancel_sound: Optional[str] = None
    warning_sound: Optional[str] = None
    error_sound: Optional[str] = None
    timeout_tick_sound: Optional[str] = None

    def validate(self) -> None:
        if not isinstance(self.sounds_enabled, bool):
            raise ValueError("feedback.sounds_enabled must be a boolean")
        for name, value in {
            "feedback.wake_word_sound": self.wake_word_sound,
            "feedback.start_sound": self.start_sound,
            "feedback.stop_sound": self.stop_sound,
            "feedback.complete_sound": self.complete_sound,
            "feedback.cancel_sound": self.cancel_sound,
            "feedback.warning_sound": self.warning_sound,
            "feedback.error_sound": self.error_sound,
            "feedback.timeout_tick_sound": self.timeout_tick_sound,
        }.items():
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be null or a string")


@dataclass
class LedConfig:
    """LED output, driven by the LEFX V3 controller in a thread of this process.

    The client no longer speaks USB itself. What is configured here is which
    output LEFX drives, how hard it is driven, and how long it may take to stop
    — not firmware registers.

    ``brightness`` stays on its original 0..255 scale even though LEFX takes a
    fraction. The number is divided by 255 on the way out. Rescaling it to 0..100
    would have been tidier and would have silently made everybody's ring four
    times brighter on the next start.
    """

    enabled: bool = True
    sink: str = "respeaker"
    fps: float = 30.0
    vendor_id: int = 0x2886
    product_id: int = 0x001A
    brightness: int = 64
    usb_timeout_ms: int = 1000
    shutdown_timeout: float = 1.5
    effect_paths: list = field(default_factory=list)
    simulation_offer_after_s: float = 120.0

    @property
    def brightness_fraction(self) -> float:
        """``brightness`` as LEFX wants it: 0.0 to 1.0."""
        return max(0.0, min(1.0, self.brightness / 255.0))

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("led.enabled must be a boolean")
        if self.sink not in LED_SINKS:
            raise ValueError(f"led.sink must be one of {list(LED_SINKS)}")
        for name, value, minimum, maximum in (
            ("vendor_id", self.vendor_id, 0, 0xFFFF),
            ("product_id", self.product_id, 0, 0xFFFF),
            ("brightness", self.brightness, 0, 255),
            ("usb_timeout_ms", self.usb_timeout_ms, 50, 5000),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not minimum <= value <= maximum
            ):
                raise ValueError(
                    f"led.{name} must be an integer between {minimum} and {maximum}"
                )
        for name, value, minimum, maximum in (
            ("fps", self.fps, 1.0, 120.0),
            ("shutdown_timeout", self.shutdown_timeout, 0.1, 10.0),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not minimum <= value <= maximum
            ):
                raise ValueError(f"led.{name} must be between {minimum} and {maximum}")
        if (
            isinstance(self.simulation_offer_after_s, bool)
            or not isinstance(self.simulation_offer_after_s, (int, float))
            or not math.isfinite(self.simulation_offer_after_s)
            or self.simulation_offer_after_s < 0
        ):
            raise ValueError(
                "led.simulation_offer_after_s must be 0 (never offer) or a "
                "positive number of seconds"
            )
        if not isinstance(self.effect_paths, list) or not all(
            isinstance(item, str) and item.strip() for item in self.effect_paths
        ):
            raise ValueError("led.effect_paths must be a list of directory paths")


_OBSERVABILITY_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _resolved_normcase(value: Any) -> str:
    """Fully resolved, case-normalised path text. ``realpath`` collapses
    ``..``, ``.`` and symlinks/junctions, so the P-8 check below cannot be
    bypassed by a path form that merely *looks* like it stays inside."""
    return os.path.normcase(os.path.realpath(str(value)))


def user_profile_roots() -> tuple[str, ...]:
    """The roots a store or sink path must stay inside (CONTRACTS §4.3 P-8).

    ``USERPROFILE`` is the Windows user profile; ``HOME``/``Path.home()``
    is the same notion on other platforms and in test environments.
    ``DEFAULT_LOCAL_APP_DIR`` is always allowed because it *is* the frozen
    default location (CONTRACTS §5.1) — including the fallback form it takes
    when ``LOCALAPPDATA`` is unset.
    """
    candidates: list[Any] = []
    for env_name in ("USERPROFILE", "HOME"):
        value = os.environ.get(env_name)
        if value and value.strip():
            candidates.append(value.strip())
    try:
        candidates.append(Path.home())
    except Exception:  # noqa: BLE001 - a missing home directory must not crash validation
        pass
    candidates.append(DEFAULT_LOCAL_APP_DIR)

    roots: list[str] = []
    for candidate in candidates:
        try:
            resolved = _resolved_normcase(candidate)
        except Exception:  # noqa: BLE001
            continue
        if resolved and resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def is_inside_user_profile(path: Any) -> bool:
    """``True`` when the **resolved** ``path`` lies inside one of the user
    profile roots (CONTRACTS §4.3 P-8 / R-7)."""
    try:
        target = _resolved_normcase(path)
    except Exception:  # noqa: BLE001
        return False
    for root in user_profile_roots():
        if target == root:
            return True
        if target.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _validate_user_profile_path(value: Any, field_name: str) -> None:
    """CONTRACTS §4.3 P-8: *"Es wird KEIN eigenes Verzeichnis mit
    abweichenden Rechten angelegt und KEIN Pfad ausserhalb des
    Benutzerprofils akzeptiert. Ein konfigurierter absoluter Pfad wird gegen
    das Benutzerprofil geprueft."* Vorbild ist ``EventStreamConfig.validate``,
    das bereits einen absoluten Pfad verlangt. The check runs against the
    resolved path, so ``..``, an absolute path elsewhere, a drive-relative
    or a UNC form are all rejected alike."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be null or a non-empty string")
    candidate = Path(value.strip()).expanduser()
    if not candidate.is_absolute():
        raise ValueError(
            f"{field_name} must be an absolute path inside the user profile"
        )
    if not is_inside_user_profile(candidate):
        raise ValueError(
            f"{field_name} must resolve to a path inside the user profile "
            f"(CONTRACTS §4.3 P-8): {candidate} is outside"
        )


@dataclass
class LoggingObservabilityConfig:
    """``logging.observability`` sub-section (OBS-030).

    Frozen source: ``LOGGING_CONTRACTS_FREEZE_V1.md`` §10.1. Defaults match
    the frozen schema exactly. ``db_path``/``file_sink_dir`` of ``None`` mean
    "use the default path" (``ObservabilityManager`` resolves those).
    """

    enabled: bool = True
    level: str = "INFO"
    store_enabled: bool = True
    db_path: Optional[str] = None
    retention_days: int = 14
    max_entries: int = 200_000
    max_db_bytes: int = 268_435_456
    queue_size: int = 8192
    batch_size: int = 200
    flush_interval_s: float = 0.5
    file_sink_enabled: bool = False
    file_sink_dir: Optional[str] = None
    store_transcription_content: bool = False
    store_raw_payload: bool = True

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("logging.observability.enabled must be a boolean")
        if not isinstance(self.level, str) or self.level.upper() not in _OBSERVABILITY_LEVELS:
            raise ValueError(
                "logging.observability.level must be one of "
                f"{_OBSERVABILITY_LEVELS}"
            )
        if not isinstance(self.store_enabled, bool):
            raise ValueError("logging.observability.store_enabled must be a boolean")
        if self.db_path is not None and not isinstance(self.db_path, str):
            raise ValueError("logging.observability.db_path must be null or a string")
        if self.db_path is not None:
            _validate_user_profile_path(self.db_path, "logging.observability.db_path")
        for name, minimum in (
            ("retention_days", 0),
            ("max_entries", 0),
            ("max_db_bytes", 0),
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"logging.observability.{name} must be an integer >= {minimum}")
        if isinstance(self.queue_size, bool) or not isinstance(self.queue_size, int) or self.queue_size < 1:
            raise ValueError("logging.observability.queue_size must be an integer >= 1")
        if isinstance(self.batch_size, bool) or not isinstance(self.batch_size, int) or self.batch_size < 1:
            raise ValueError("logging.observability.batch_size must be an integer >= 1")
        if (
            isinstance(self.flush_interval_s, bool)
            or not isinstance(self.flush_interval_s, (int, float))
            or not math.isfinite(self.flush_interval_s)
            or self.flush_interval_s <= 0
        ):
            raise ValueError("logging.observability.flush_interval_s must be a positive number")
        if not isinstance(self.file_sink_enabled, bool):
            raise ValueError("logging.observability.file_sink_enabled must be a boolean")
        if self.file_sink_dir is not None and not isinstance(self.file_sink_dir, str):
            raise ValueError("logging.observability.file_sink_dir must be null or a string")
        if self.file_sink_dir is not None:
            _validate_user_profile_path(
                self.file_sink_dir, "logging.observability.file_sink_dir"
            )
        if not isinstance(self.store_transcription_content, bool):
            raise ValueError("logging.observability.store_transcription_content must be a boolean")
        if not isinstance(self.store_raw_payload, bool):
            raise ValueError("logging.observability.store_raw_payload must be a boolean")


@dataclass
class LoggingConfig:
    """Logging configuration."""

    level: str = "INFO"
    log_dir: str = str(DEFAULT_LOG_DIR)
    # Max size per log file before rotation
    max_bytes: int = 5 * 1024 * 1024  # 5 MB
    backup_count: int = 3
    # Whether to also log to stdout
    stdout: bool = True
    # JSON Lines format for machine readability
    json_format: bool = True
    # Per-channel log levels (channel_name -> level)
    channel_levels: dict[str, str] = field(default_factory=dict)
    # NEW (OBS-030): observability sub-section (CONTRACTS §10.1). Resolved
    # from nested YAML dicts in ``_from_dict`` the same way as ``history``
    # (see the special-casing there). The user-facing settings UI that lets
    # someone actually edit this section remains OBS-050 scope (Nachweis N-12).
    observability: LoggingObservabilityConfig = field(default_factory=LoggingObservabilityConfig)


@dataclass
class AppConfig:
    """Root configuration combining all sections."""

    server: ServerConfig = field(default_factory=ServerConfig)
    event_stream: EventStreamConfig = field(default_factory=EventStreamConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    # Explicit V2 migration lives in v2_profile.migrate_config_file. V1 fields
    # remain available until AP100 composes the new runtime. Never derive V2
    # intent from legacy mode/timers after this versioned profile is present.
    v2_profile: Optional[dict] = None
    dictation_window: DictationWindowConfig = field(
        default_factory=DictationWindowConfig
    )
    audio: AudioConfig = field(default_factory=AudioConfig)
    text_injection: TextInjectionConfig = field(default_factory=TextInjectionConfig)
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    overlay: OverlayConfig = field(default_factory=OverlayConfig)
    v2_overlay: V2OverlayConfig = field(default_factory=V2OverlayConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    clipboard: ClipboardConfig = field(default_factory=ClipboardConfig)
    feedback: FeedbackConfig = field(default_factory=FeedbackConfig)
    led: LedConfig = field(default_factory=LedConfig)
    feedback_mappings: FeedbackMappingConfig = field(
        default_factory=default_feedback_mappings
    )

    def validate(self) -> None:
        """Validate configuration consistency."""
        if self.v2_profile is not None:
            from .v2_profile import V2Profile
            V2Profile(**self.v2_profile)  # Preserve blocked migration diagnostics.
        self.server.validate()
        self.event_stream.validate()
        if self.v2_profile is None:
            self.session.validate()
            self.dictation_window.validate()
            self.hotkey.validate()
        self.overlay.validate()
        self.v2_overlay.validate()
        self.feedback.validate()
        self.led.validate()
        self.feedback_mappings.validate()
        self.logging.observability.validate()

    @classmethod
    def load(
        cls,
        path: Optional[Path] = None,
        *,
        user_path: Optional[Path] = None,
        cli_config: Optional[Path] = None,
        cli_overrides: Optional[dict] = None,
        environ: Optional[dict] = None,
        create_default: bool = False,
    ) -> AppConfig:
        """Layered configuration (AP-FINAL-CONNECTION-R03, WP6).

        ``path``/``user_path`` name the persistent file (layer 3, default: the
        major home's ``config.yaml``; ``path`` must exist). With the default
        persistent file, ``VOICESTT_CLIENT_CONFIG`` (source/installed only) is
        the temporary layer 4; ``cli_config``/``cli_overrides`` are the
        temporary layer 5. Only layer 3 is ever written, and only as a change
        set (``save_user``). ``create_default`` writes the complete default
        file first when none exists (never overwrites one).
        """
        environ = os.environ if environ is None else environ
        project_raw = cls._read_mapping(DEFAULT_CONFIG_PATH, required=True)
        if not project_raw:
            raise ValueError("Packaged configuration is empty")
        explicit = path if path is not None else user_path
        persistent_path = (Path(explicit) if explicit is not None else DEFAULT_USER_CONFIG_PATH).expanduser()
        if create_default and explicit is None and not persistent_path.exists():
            cls._layers_for(project_raw, persistent_path, {}, ()).ensure_default_file()
        read_only_reason = None
        try:
            persistent_raw = cls._read_mapping(persistent_path, required=path is not None
                                               or persistent_path.exists())
        except ValueError:
            if path is not None:
                raise
            # A damaged file is never replaced: defaults for this run, saving
            # is refused until the user repaired or removed the file.
            logger.error("Configuration %s is unreadable; defaults are used and the file is kept "
                         "unchanged (saving is disabled).", persistent_path)
            persistent_raw, read_only_reason = {}, "persistent_config_unreadable"
        persistent_raw, writable = layers_module.migrate_schema(persistent_raw, persistent_path)
        if read_only_reason:
            writable = False
        persistent_raw = cls._without_legacy_sound_slots(persistent_raw)
        cls._warn_unknown(persistent_raw, persistent_path)

        overrides = []
        env_value = environ.get("VOICESTT_CLIENT_CONFIG")
        if explicit is None and not DATA_LAYOUT.portable and env_value:
            overrides.append(cls._override_file("env", Path(env_value).expanduser()))
        if cli_config is not None:
            overrides.append(cls._override_file("cli", Path(cli_config).expanduser()))
        if cli_overrides:
            if not isinstance(cli_overrides, dict):
                raise ValueError("CLI overrides must be a mapping")
            label = "--" + "/".join(sorted(".".join(p) for p in layers_module.leaf_paths(cli_overrides)))
            overrides.append(OverrideLayer("cli", label, copy.deepcopy(cli_overrides)))

        fallbacks = cls._persistent_fallbacks(project_raw, persistent_raw)
        layers = cls._layers_for(project_raw, persistent_path, persistent_raw, tuple(overrides),
                                 fallbacks=fallbacks, writable=writable)
        layers.read_only_reason = read_only_reason or (None if writable else "config_schema_newer")
        merged = layers_module.deep_merge(project_raw, layers._clean_persistent(persistent_raw))
        for _, _, data in layers._override_data():
            merged = layers_module.deep_merge(merged, data)
        try:
            config = cls._from_dict(merged)
        except (ValueError, TypeError) as exc:
            if not overrides:
                raise
            names = ", ".join(layer.label for layer in overrides)
            raise ValueError(f"Invalid temporary configuration override ({names}): {exc}") from exc
        for fallback in fallbacks:
            logger.warning("Invalid persisted setting %s in %s (%s); the default is used, the file is kept.",
                           ".".join(map(str, fallback.path)), persistent_path, fallback.reason)
        layers.baseline = config.to_document()
        config._layers = layers
        # Persistence target: always layer 3, never an override file.
        config._config_source_path = persistent_path
        # Migration uses actual supplied values, before packaged defaults are
        # layered. Otherwise a default time/key would become a user wish.
        config._v2_migration_source = (dataclasses.asdict(config) if config.v2_profile is not None
                                       else layers.supplied_mapping())
        config._v2_migration_path = persistent_path
        return config

    @classmethod
    def _layers_for(cls, packaged, persistent_path, persistent, overrides, *, fallbacks=(), writable=True):
        return ConfigLayers(packaged=packaged, persistent_path=persistent_path, persistent=persistent,
                            writable=writable, overrides=overrides, fallbacks=fallbacks,
                            builder=cls._from_dict, plain=lambda config: config.to_document(),
                            local_profile=default_local_profile)

    @classmethod
    def _override_file(cls, source: str, path: Path) -> OverrideLayer:
        data = cls._without_legacy_sound_slots(cls._read_mapping(path, required=True))
        data.pop(layers_module.SCHEMA_KEY, None)
        cls._warn_unknown(data, path)
        return OverrideLayer(source, str(path), data)

    @classmethod
    def _warn_unknown(cls, data: dict, path: Path) -> None:
        unknown = [name for name in cls._unknown_paths(cls(), data) if name != layers_module.SCHEMA_KEY]
        if unknown:
            logger.warning("Ignoring unknown configuration fields in %s: %s", path, ", ".join(unknown))

    @staticmethod
    def _without_legacy_sound_slots(raw: dict) -> dict:
        # Older clients wrote the whole dataclass into the user file. Their
        # eight empty sound slots represented the then-empty defaults, not an
        # explicit request to silence every cue. Preserve individual custom
        # paths/nulls, but migrate this exact legacy all-null shape.
        feedback_override = raw.get("feedback")
        if (isinstance(feedback_override, dict)
                and all(name in feedback_override and feedback_override[name] is None for name in SOUND_SLOTS)):
            raw = dict(raw)
            raw["feedback"] = {k: v for k, v in feedback_override.items() if k not in SOUND_SLOTS}
        return raw

    @classmethod
    def _persistent_fallbacks(cls, packaged: dict, persistent: dict) -> tuple:
        """Per-parameter, then per-group fallback for an invalid persisted file.

        The file itself is never modified; the affected values simply do not
        take effect (and are not rewritten by a later targeted save).
        """
        data = layers_module.strip_session(copy.deepcopy(persistent))
        data.pop(layers_module.SCHEMA_KEY, None)

        def builds(layer):
            try:
                cls._from_dict(layers_module.deep_merge(packaged, layer))
                return True
            except (ValueError, TypeError, AttributeError, KeyError):
                return False

        if builds(data):
            return ()
        fallbacks = []
        for section in list(data):
            value = data[section]
            if builds({section: value}):
                continue
            leaves = list(layers_module.leaf_paths(value)) if isinstance(value, dict) else []
            culprit = None
            for leaf in leaves:
                trial = copy.deepcopy(value)
                layers_module.remove_path(trial, leaf)
                if builds({section: trial}):
                    culprit = leaf
                    break
            if culprit is not None:
                fallbacks.append(LoadFallback((section, *culprit), "invalid_value"))
                continue
            bad = []
            for leaf in leaves:
                single = {}
                layers_module.set_path(single, leaf, layers_module.get_path(value, leaf))
                if not builds({section: single}):
                    bad.append(leaf)
            kept = copy.deepcopy(value)
            for leaf in bad:
                layers_module.remove_path(kept, leaf)
            if bad and builds({section: kept}):
                fallbacks.extend(LoadFallback((section, *leaf), "invalid_value") for leaf in bad)
            else:
                fallbacks.append(LoadFallback((section,), "invalid_group"))
        cleaned = copy.deepcopy(data)
        for fallback in fallbacks:
            layers_module.remove_path(cleaned, fallback.path)
        if not builds(cleaned):
            return tuple(LoadFallback((section,), "invalid_group") for section in data)
        return tuple(fallbacks)

    # -- layer information for presentation (no values of secrets exist here) -------
    @property
    def layers(self) -> Optional[ConfigLayers]:
        return getattr(self, "_layers", None)

    def setting_source(self, *path: str) -> str:
        """``default|packaged|persistent|env|cli|user`` for one setting."""
        layers = self.layers
        return layers.source_of(tuple(path)) if layers is not None else "default"

    def temporary_session_wish(self) -> dict:
        """Server-session values supplied by a temporary override (or in memory)."""
        layers = self.layers
        if layers is not None:
            return layers.session_override()
        profile = self.v2_profile if isinstance(self.v2_profile, dict) else {}
        return {key: copy.deepcopy(profile[key]) for key in layers_module.SESSION_PROFILE_KEYS if key in profile}

    @classmethod
    def _load_single(cls, path: Path) -> AppConfig:
        return cls._from_dict(cls._read_mapping(path, required=True))

    @staticmethod
    def _read_mapping(path: Path, *, required: bool = False) -> dict:
        return layers_module.read_yaml_mapping(Path(path), required=required)

    @classmethod
    def _deep_merge(cls, base: dict, override: dict) -> dict:
        result = dict(base)
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = cls._deep_merge(result[key], value)
            else:
                result[key] = value
        return result

    @classmethod
    def _unknown_paths(
        cls, model: Any, data: dict, prefix: str = ""
    ) -> list[str]:
        if not isinstance(data, dict) or not dataclasses.is_dataclass(model):
            return []
        field_names = {item.name for item in dataclasses.fields(model)}
        unknown: list[str] = []
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else key
            if key not in field_names:
                unknown.append(path)
                continue
            nested_model = getattr(model, key)
            if isinstance(value, dict) and dataclasses.is_dataclass(nested_model):
                unknown.extend(cls._unknown_paths(nested_model, value, path))
        return unknown

    @classmethod
    def _from_dict(cls, data: dict) -> AppConfig:
        """Build config from a nested dictionary, ignoring unknown keys."""

        def _build(dc_class, section: dict):
            if not isinstance(section, dict):
                return dc_class()
            # Only pass keys that the dataclass actually has
            valid_fields = {f.name for f in dc_class.__dataclass_fields__.values()}
            filtered = {k: v for k, v in section.items() if k in valid_fields}
            return dc_class(**filtered)

        history_data = data.get("history", {})
        if isinstance(history_data, dict):
            memory_data = _build(HistoryMemoryConfig, history_data.get("memory", {}))
            persistent_data = _build(HistoryPersistentConfig, history_data.get("persistent", {}))
            enabled = history_data.get("enabled", True)
            history_cfg = HistoryConfig(enabled=enabled, memory=memory_data, persistent=persistent_data)
        else:
            history_cfg = HistoryConfig()

        # NEW (OBS-030): ``LoggingConfig.observability`` is itself a nested
        # dataclass, which the generic ``_build`` above does not resolve
        # (same limitation as ``history``, CONTRACTS §10.2). Without this,
        # any config that round-trips through ``save()`` -> ``load()`` would
        # get a plain ``dict`` in place of ``LoggingObservabilityConfig`` and
        # crash on ``validate()`` -- not a hypothetical, several existing
        # save/load-roundtrip tests hit exactly this the moment the field
        # exists at all, so it is resolved correctly here even though the
        # full user-facing settings integration remains OBS-050 scope.
        logging_data = data.get("logging", {})
        if isinstance(logging_data, dict):
            observability_cfg = _build(
                LoggingObservabilityConfig, logging_data.get("observability", {})
            )
            logging_fields = {
                f.name for f in LoggingConfig.__dataclass_fields__.values()
                if f.name != "observability"
            }
            filtered_logging = {
                k: v for k, v in logging_data.items() if k in logging_fields
            }
            logging_cfg = LoggingConfig(observability=observability_cfg, **filtered_logging)
        else:
            logging_cfg = LoggingConfig()

        overlay = _build(OverlayConfig, data.get("overlay", {}))
        overlay.validate()
        cfg = cls(
            server=_build(ServerConfig, data.get("server", {})),
            event_stream=_build(EventStreamConfig, data.get("event_stream", {})),
            session=_build(SessionConfig, data.get("session", {})),
            v2_profile=data.get("v2_profile"),
            dictation_window=_build(
                DictationWindowConfig, data.get("dictation_window", {})
            ),
            audio=_build(AudioConfig, data.get("audio", {})),
            text_injection=_build(TextInjectionConfig, data.get("text_injection", {})),
            hotkey=_build(HotkeyConfig, data.get("hotkey", {})),
            overlay=overlay,
            v2_overlay=V2OverlayConfig.from_legacy(overlay, data.get("v2_overlay")),
            history=history_cfg,
            logging=logging_cfg,
            clipboard=_build(ClipboardConfig, data.get("clipboard", {})),
            feedback=_build(FeedbackConfig, data.get("feedback", {})),
            led=_build(LedConfig, data.get("led", {})),
            feedback_mappings=(
                FeedbackMappingConfig.from_mapping(data["feedback_mappings"])
                if "feedback_mappings" in data
                else default_feedback_mappings()
            ),
        )
        cfg.validate()
        return cfg

    def to_document(self) -> dict:
        """The plain YAML mapping of this configuration (loads again unchanged)."""
        data = self._to_plain_data(dataclasses.asdict(self))
        # asdict produces the dataclass fields, and for a LED call the fields
        # are not the schema: the verb is a key in the file, not a value. The
        # section writes itself instead, so a saved file loads again.
        data["feedback_mappings"] = self.feedback_mappings.to_mapping()
        data["hotkey"]["toggle_key"] = normalize_hotkey_spec(
            self.hotkey.effective_toggle_key
        )
        data["hotkey"].pop("key", None)
        return data

    def save(self, path: Optional[Path] = None) -> None:
        """Explicit complete export of this configuration, atomically."""
        config_path = Path(path) if path else DEFAULT_CONFIG_PATH
        layers_module._atomic_write(config_path, layers_module.dump_yaml(self.to_document()))
        logger.info("Configuration saved to %s", config_path)

    @classmethod
    def _to_plain_data(cls, value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, dict):
            return {key: cls._to_plain_data(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [cls._to_plain_data(item) for item in value]
        return value

    def save_user(self, path: Optional[Path] = None) -> Optional[PersistReceipt]:
        """Persist the user's *changes* to PersistentConfig (layer 3).

        A loaded configuration writes only the leaves that differ from the
        effective configuration this process knows; temporary overrides and
        load fallbacks are never written. Returns a receipt for
        ``revert_user``. An explicit ``path`` (or a configuration that was not
        loaded from layers) is a complete export as before.
        """
        self.validate()
        layers = self.layers
        if path is not None or layers is None:
            self.save(Path(path) if path else getattr(self, "_config_source_path", DEFAULT_USER_CONFIG_PATH))
            return None
        resets, checked = vars(self).pop("_settings_transaction", ((), False))
        return layers.persist(self.to_document(), resets=resets, check_disk=checked)

    def revert_user(self, receipt: Optional[PersistReceipt]) -> None:
        """Undo exactly one ``save_user`` (rollback of a failed transaction)."""
        layers = self.layers
        if isinstance(receipt, PersistReceipt) and layers is not None:
            layers.revert(receipt)


SOUND_SLOTS = (
    "wake_word_sound", "start_sound", "stop_sound", "complete_sound",
    "cancel_sound", "warning_sound", "error_sound", "timeout_tick_sound",
)


def default_local_profile() -> dict:
    """The local part of a default V2 profile (controls; no session values)."""
    from .v2_profile import V2Profile
    profile = AppConfig._to_plain_data(dataclasses.asdict(V2Profile()))
    return {key: value for key, value in profile.items() if key not in layers_module.SESSION_PROFILE_KEYS}
