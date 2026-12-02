"""Host-facing sound projection of the canonical feedback mapping.

This module is the small client building block a later settings host (DSW
``SoundSelectionWidget``, LEFX Config Widget) uses to show and change the sound
part of the feedback configuration. It is deliberately not a dialog, not a
settings adapter and not a persistence layer:

* the **event catalogue** is derived from the client's own canonical model
  (:class:`CanonicalEventType`), the real V2 domain normalizer, the V2 phase
  projection and the schema-2 migration -- it is not a second event authority
  and never mirrors the server's wire list;
* the **draft** (:class:`FeedbackSoundDraft`) edits only ``FeedbackRule.sound``
  and the eight cue -> file slots of :class:`FeedbackConfig`. LED calls, app
  actions, event order and every untouched rule stay the very same objects;
* **sound references** of the widget (``bundled:...`` / ``external:...``) are
  translated to and from the storage format the client already uses (optional
  path relative to the package resources, or absolute). No reference is ever
  used as a file system path before it has been resolved here;
* the **runtime format contract** is checked from the file header only. What
  the editor may offer is restricted to what the runtime ``QSoundEffect``
  demonstrably loads on both Qt multimedia backends (see
  :data:`RUNTIME_SOUND_EXTENSIONS` and :func:`check_sound_file`).

Nothing here plays a sound, creates a Qt object, scans directories or writes a
file. Applying a draft remains the host's job: :meth:`FeedbackSoundDraft.apply_to`
returns a candidate ``AppConfig`` for the existing runtime apply path.

Example (host side, no UI)::

    draft = FeedbackSoundDraft.from_app_config(app.config)
    draft.set_event_sound("server.transcription.completed", volume=0.6)
    draft.set_cue_reference(SoundCueId.COMPLETE, "bundled:debug/complete.wav")
    for issue in draft.issues():
        ...                                   # show, do not raise
    candidate = draft.apply_to(app.config)    # validated deep copy
    app._apply_settings(candidate, frozenset())  # existing V2 apply + persistence

The last line is the same callback the existing local SettingsDialog receives
(``on_apply(candidate, frozenset(policies)) -> bool``); completion is reported
back through its ``complete_apply`` as today.
"""

from __future__ import annotations

import dataclasses
import os
import struct
import sys
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType, SimpleNamespace
from typing import Any, Iterable, Mapping, Optional

from .event_models import CanonicalEventType
from .feedback_mapping import (
    SOUND_ACTIONS,
    FeedbackMappingConfig,
    FeedbackRule,
    LedCall,
    SoundCueId,
    SoundEffect,
    migrate_v2_feedback_mapping,
)

__all__ = [
    "BUNDLED_SOUND_ROOT",
    "CUE_CONFIG_FIELDS",
    "RUNTIME_SOUND_EXTENSIONS",
    "CueFileEntry",
    "DraftIssue",
    "EventSoundEntry",
    "FeedbackEventInfo",
    "FeedbackSoundDraft",
    "SoundCueInfo",
    "SoundDraftError",
    "SoundFileCheck",
    "SoundFileStatus",
    "SoundPathError",
    "check_sound_file",
    "default_cue_value",
    "user_sound_root",
    "feedback_event_catalog",
    "inspect_sound_value",
    "mapping_led_changed",
    "package_resource_root",
    "reference_key",
    "reference_to_stored",
    "resolve_sound_value",
    "sound_cue_catalog",
    "stored_to_reference",
]


# ---------------------------------------------------------------------------
# Paths and references
# ---------------------------------------------------------------------------

BUNDLED_SOUND_ROOT = "assets/feedback_sounds"
"""Package-relative folder that ``bundled:`` references are relative to.

The PyInstaller spec ships ``assets/feedback_sounds/debug`` below the package
root, so ``bundled:debug/start.wav`` and the stored legacy value
``assets/feedback_sounds/debug/start.wav`` name the same file in source and
frozen builds.
"""

RUNTIME_SOUND_EXTENSIONS: tuple[str, ...] = (".wav",)
"""File types the editor may offer. Header content is checked separately."""

_BUNDLED = "bundled:"
_EXTERNAL = "external:"
_USER = "user:"
"""AP-FINAL-CONNECTION-R03 (WP5): ``user:<posix>`` is relative to the client's
``sounds/`` folder. Stable when the data folder (or a portable installation)
moves; can never leave that folder (same segment rule as ``bundled:``)."""

DEFAULT_CUE_SOUND_DIR = "debug"
"""Packaged per-cue defaults: ``assets/feedback_sounds/debug/<cue>.wav``."""


class SoundPathError(ValueError):
    """A stored value or reference cannot be resolved to a permitted path."""


def package_resource_root() -> Path:
    """Package root in a source tree, or inside a PyInstaller extraction.

    The spec installs ``config.yaml`` and the WAVs under ``voice_stt_client/``,
    whereas ``sys._MEIPASS`` itself is the outer extraction directory.
    Independent of the current working directory.
    """
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        return Path(frozen_root) / "voice_stt_client"
    return Path(__file__).resolve().parent.parent


def user_sound_root() -> Path:
    """The ``sounds/`` folder of the active data layout (created at start)."""
    from .data_paths import runtime_layout
    return runtime_layout().sounds_dir


def default_cue_value(cue) -> str:
    """Stored value of the packaged default sound for one cue."""
    value = getattr(cue, "value", cue)
    return f"{BUNDLED_SOUND_ROOT}/{DEFAULT_CUE_SOUND_DIR}/{value}.wav"


def _user_relative(path: Path, user_root: Path) -> Optional[str]:
    """Relative POSIX path of ``path`` below ``user_root``; None when outside."""
    try:
        base = Path(os.path.normcase(os.path.realpath(user_root)))
        target = Path(os.path.normcase(os.path.realpath(path)))
        relative = target.relative_to(base)
    except (OSError, ValueError):
        return None
    # Keep the file name's own spelling (normcase lowers it on Windows).
    original = Path(os.path.realpath(path))
    parts = original.parts[-len(relative.parts):] if relative.parts else ()
    text = "/".join(parts)
    return text if _valid_bundled_relative(text) else None


def _valid_bundled_relative(relative: str) -> bool:
    # Same rule as SoundSelectionWidget._valid_reference: plain POSIX segments.
    return bool(relative) and "\0" not in relative and not (
        ":" in relative
        or "\\" in relative
        or set(relative.split("/")) & {"", ".", ".."}
    )


def _external_path(raw: str) -> Path:
    if not raw or "\0" in raw:
        raise SoundPathError("external-Referenz ohne Pfad")
    path = Path(raw)
    if not path.is_absolute():
        raise SoundPathError("external-Referenz muss einen absoluten Pfad nennen")
    return path


def resolve_sound_value(
    value: Optional[str], *, resource_root: Path | None = None, user_root: Path | None = None
) -> Optional[Path]:
    """Resolve a stored cue value or a widget reference to a file path.

    ``None`` and ``""`` mean "no sound" and return ``None``. Accepted forms:

    * ``bundled:<posix>`` -> below ``<resource_root>/assets/feedback_sounds``;
    * ``external:<absolute>`` -> that absolute path;
    * ``user:<posix>`` -> below the client's ``sounds/`` folder (``user_root``);
    * an absolute path (``~`` is expanded, as before) -> unchanged;
    * a relative path -> below ``resource_root`` (package resources, also when
      frozen), never below the current working directory.

    Rejected with :class:`SoundPathError`: drive- or root-relative Windows paths
    (``C:x.wav``, ``\\x.wav``), relative paths containing ``:`` (alternate data
    streams, unknown schemes), relative paths escaping the resource root, and
    NUL bytes. The file itself is not touched.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise SoundPathError("Soundwert muss Text oder leer sein")
    if "\0" in value or not value.strip():
        raise SoundPathError("Soundwert ist kein gültiger Pfad")
    if value.startswith(_BUNDLED):
        relative = value[len(_BUNDLED):]
        if not _valid_bundled_relative(relative):
            raise SoundPathError("Ungültige bundled-Referenz")
        root = resource_root or package_resource_root()
        return root.joinpath(*BUNDLED_SOUND_ROOT.split("/"), *relative.split("/"))
    if value.startswith(_EXTERNAL):
        return _external_path(value[len(_EXTERNAL):])
    if value.startswith(_USER):
        relative = value[len(_USER):]
        if not _valid_bundled_relative(relative):
            raise SoundPathError("Ungültige user-Referenz (verlässt den Soundordner)")
        root = user_root or user_sound_root()
        return Path(root).joinpath(*relative.split("/"))
    try:
        path = Path(value).expanduser()
    except RuntimeError as exc:  # home directory cannot be determined
        raise SoundPathError("Benutzerverzeichnis für ~ nicht bestimmbar") from exc
    if path.is_absolute():
        return path
    if path.anchor or ":" in value:
        raise SoundPathError(
            "Relativer Soundpfad mit Laufwerk, Wurzel oder ':' ist nicht eindeutig"
        )
    normalized = os.path.normpath(value)
    if normalized == ".." or normalized.startswith(".." + os.sep) or normalized.startswith("../"):
        raise SoundPathError("Relativer Soundpfad verlässt den Ressourcenordner")
    return (resource_root or package_resource_root()) / path


def stored_to_reference(
    value: Optional[str], *, resource_root: Path | None = None, user_root: Path | None = None
) -> Optional[str]:
    """Widget reference for a stored cue value (read direction, no migration).

    A relative value below :data:`BUNDLED_SOUND_ROOT` becomes ``bundled:``;
    everything else that resolves becomes ``external:<absolute>``. Values that
    already are references are returned unchanged after validation.
    """
    if value is None or value == "":
        return None
    path = resolve_sound_value(value, resource_root=resource_root, user_root=user_root)
    if value.startswith((_BUNDLED, _EXTERNAL)):
        return value
    if value.startswith(_USER):
        # The widget lists the sounds/ folder (additional_paths) as external.
        return _EXTERNAL + Path(os.path.normpath(path)).as_posix()
    if not Path(value).expanduser().is_absolute():
        relative = PurePosixPath(os.path.normpath(value).replace("\\", "/"))
        try:
            inner = relative.relative_to(BUNDLED_SOUND_ROOT).as_posix()
        except ValueError:
            inner = ""
        if _valid_bundled_relative(inner):
            return _BUNDLED + inner
    absolute = Path(os.path.normpath(path))
    if not absolute.is_absolute():
        raise SoundPathError("Ressourcenordner ist nicht absolut")
    return _EXTERNAL + absolute.as_posix()


def reference_to_stored(reference: Optional[str], *, user_root: Path | None = None) -> Optional[str]:
    """Storage value for a widget reference (write direction).

    ``bundled:x`` -> ``assets/feedback_sounds/x`` (the existing relative form),
    ``external:/abs`` -> the native absolute path, except below the client's
    ``sounds/`` folder -> ``user:<relative>`` (movable), ``None`` -> ``None``. Only
    :data:`RUNTIME_SOUND_EXTENSIONS` are accepted.
    """
    if reference is None:
        return None
    if not isinstance(reference, str):
        raise SoundPathError("Soundreferenz muss Text oder None sein")
    if reference.startswith(_BUNDLED):
        relative = reference[len(_BUNDLED):]
        if not _valid_bundled_relative(relative):
            raise SoundPathError("Ungültige bundled-Referenz")
        stored = f"{BUNDLED_SOUND_ROOT}/{relative}"
        suffix = PurePosixPath(relative).suffix
    elif reference.startswith(_EXTERNAL):
        path = _external_path(reference[len(_EXTERNAL):])
        relative = _user_relative(path, user_root or user_sound_root())
        stored = _USER + relative if relative else str(path)
        suffix = path.suffix
    else:
        raise SoundPathError("Soundreferenz muss mit bundled: oder external: beginnen")
    if suffix.casefold() not in RUNTIME_SOUND_EXTENSIONS:
        raise SoundPathError(
            "Dateiformat wird von der Laufzeit nicht abgespielt; erlaubt: "
            + ", ".join(RUNTIME_SOUND_EXTENSIONS)
        )
    return stored


def reference_key(reference: Optional[str]) -> Optional[str]:
    """Comparison key matching SoundSelectionWidget's own normalization."""
    if isinstance(reference, str) and reference.startswith(_EXTERNAL):
        path = Path(reference[len(_EXTERNAL):])
        if path.is_absolute():
            return _EXTERNAL + os.path.normcase(os.path.normpath(path))
    return reference


# ---------------------------------------------------------------------------
# Runtime format contract
# ---------------------------------------------------------------------------


class SoundFileStatus(str, Enum):
    UNSET = "unset"
    OK = "ok"
    INVALID_PATH = "invalid_path"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    UNSUPPORTED_FORMAT = "unsupported_format"


@dataclass(frozen=True)
class SoundFileCheck:
    status: SoundFileStatus
    path: Optional[Path] = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in (SoundFileStatus.OK, SoundFileStatus.UNSET)


_PCM, _FLOAT, _EXTENSIBLE = 0x0001, 0x0003, 0xFFFE
# KSDATAFORMAT_SUBTYPE_* = {0000xxxx-0000-0010-8000-00AA00389B71}: everything
# after the 16-bit format code that occupies the low half of Data1.
_GUID_TAIL = struct.pack("<HHH", 0x0000, 0x0000, 0x0010) + bytes.fromhex("800000AA00389B71")
_SUPPORTED_BITS = {_PCM: (8, 16, 24, 32), _FLOAT: (32, 64)}
_MAX_CHUNKS = 64


def _wav_problem(handle) -> Optional[str]:
    header = handle.read(12)
    if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        return "keine RIFF/WAVE-Datei"
    fmt: Optional[tuple[int, int, int, int]] = None
    for _ in range(_MAX_CHUNKS):
        chunk = handle.read(8)
        if len(chunk) < 8:
            return "kein data-Abschnitt"
        name, size = chunk[:4], struct.unpack("<I", chunk[4:])[0]
        if name == b"fmt ":
            body = handle.read(min(size, 64))
            if len(body) < 16:
                return "fmt-Abschnitt unvollständig"
            tag, channels, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            if tag == _EXTENSIBLE:
                if len(body) < 40 or body[26:40] != _GUID_TAIL:
                    return "WAVE_FORMAT_EXTENSIBLE ohne PCM/Float-Unterformat"
                tag = struct.unpack("<H", body[24:26])[0]
            fmt = (tag, channels, rate, bits)
            remaining = size - len(body)
            handle.seek(remaining + (size & 1), os.SEEK_CUR)
        elif name == b"data":
            if fmt is None:
                return "data vor fmt"
            tag, channels, rate, bits = fmt
            if bits not in _SUPPORTED_BITS.get(tag, ()):
                return f"Kodierung {tag:#06x}/{bits} bit wird nicht garantiert"
            if not 1 <= channels <= 2:
                return f"{channels} Kanäle werden nicht unterstützt (1–2)"
            if not 8000 <= rate <= 192000:
                return f"Abtastrate {rate} Hz wird nicht unterstützt"
            if size == 0:
                return "keine Audiodaten"
            return None
        else:
            handle.seek(size + (size & 1), os.SEEK_CUR)
    return "zu viele RIFF-Abschnitte vor den Audiodaten"


def check_sound_file(path: Path) -> SoundFileCheck:
    """Header-only check of one file against the runtime ``QSoundEffect`` contract.

    Supported: RIFF/WAVE, PCM 8/16/24/32 bit or IEEE float 32/64 bit (also as
    WAVE_FORMAT_EXTENSIBLE), 1–2 channels, 8–192 kHz, non-empty data. MP3,
    OGG, ADPCM and µ-law are refused even where one Qt backend happens to
    decode them, because the other does not or Qt does not document them.
    Reads at most a few hundred header bytes; never decodes or plays.
    """
    if path.suffix.casefold() not in RUNTIME_SOUND_EXTENSIONS:
        return SoundFileCheck(
            SoundFileStatus.UNSUPPORTED_FORMAT, path,
            f"Dateityp {path.suffix or '(ohne Endung)'} wird von der Laufzeit nicht garantiert abgespielt.",
        )
    try:
        if not path.is_file():
            return SoundFileCheck(SoundFileStatus.MISSING, path, "Sounddatei nicht gefunden.")
        with path.open("rb") as handle:
            problem = _wav_problem(handle)
    except OSError:
        return SoundFileCheck(SoundFileStatus.UNREADABLE, path, "Sounddatei kann nicht gelesen werden.")
    if problem is not None:
        return SoundFileCheck(
            SoundFileStatus.UNSUPPORTED_FORMAT, path,
            f"Sounddatei wird von der Laufzeit nicht unterstützt: {problem}.",
        )
    return SoundFileCheck(SoundFileStatus.OK, path)


def inspect_sound_value(
    value: Optional[str], *, resource_root: Path | None = None, user_root: Path | None = None
) -> SoundFileCheck:
    """Resolve a stored value or reference and check the one file it names."""
    try:
        path = resolve_sound_value(value, resource_root=resource_root, user_root=user_root)
    except SoundPathError as exc:
        return SoundFileCheck(SoundFileStatus.INVALID_PATH, None, f"Ungültiger Soundpfad: {exc}.")
    if path is None:
        return SoundFileCheck(SoundFileStatus.UNSET)
    return check_sound_file(path)


# ---------------------------------------------------------------------------
# Event and cue catalogue (derived, not declared)
# ---------------------------------------------------------------------------

_C = CanonicalEventType
_EVENT_TEXT: Mapping[CanonicalEventType, tuple[str, str]] = MappingProxyType({
    _C.SERVER_WAKE_WORD_DETECTED: ("Server: Diktat", "Wake-Word erkannt"),
    _C.SERVER_ACTIVATION_STARTED: ("Server: Diktat", "Aktivierung gestartet"),
    _C.SERVER_INPUT_CLOSED: ("Server: Diktat", "Eingabe beendet"),
    _C.SERVER_INPUT_IDLE: ("Server: Diktat", "Eingabe im Leerlauf"),
    _C.SERVER_INPUT_WAITING: ("Server: Diktat", "Wartet auf Sprache"),
    _C.SERVER_INPUT_FOLLOWUP: ("Server: Diktat", "Wartet auf Folgesprache"),
    _C.SERVER_INPUT_CLOSING: ("Server: Diktat", "Eingabe wird abgeschlossen"),
    _C.SERVER_RECORDING_STARTED: ("Server: Diktat", "Aufnahme gestartet"),
    _C.SERVER_RECORDING_ENDED: ("Server: Diktat", "Aufnahme beendet"),
    _C.SERVER_TRANSCRIPTION_STARTED: ("Server: Diktat", "Transkription gestartet"),
    _C.SERVER_TRANSCRIPTION_COMPLETED: ("Server: Diktat", "Transkription abgeschlossen"),
    _C.SERVER_TRANSCRIPTION_DISCARDED: ("Server: Diktat", "Transkription verworfen"),
    _C.SERVER_TRANSCRIPTION_FAILED: ("Server: Diktat", "Transkription fehlgeschlagen"),
    _C.SERVER_TRANSCRIPTION_CANCELLED: ("Server: Diktat", "Diktat abgebrochen"),
    _C.SERVER_TRANSCRIPTION_REJECTED: ("Server: Diktat", "Transkription abgelehnt"),
    _C.CLIENT_HOTKEY_ACCEPTED: ("Client: Bedienung", "Hotkey angenommen"),
    _C.CLIENT_ACTION_BLOCKED: ("Client: Bedienung", "Aktion blockiert"),
    _C.CLIENT_DICTATION_INTERRUPTED: ("Client: Bedienung", "Diktat unterbrochen"),
    _C.CLIENT_DICTATION_TIMEOUT_WARNING: ("Client: Bedienung", "Zeitlimit-Warnung"),
    _C.CLIENT_DICTATION_TIMEOUT_WARNING_CLEARED: ("Client: Bedienung", "Zeitlimit-Warnung aufgehoben"),
    _C.CLIENT_TRANSPORT_DISCONNECTED: ("Client: Verbindung", "Verbindung getrennt"),
    _C.CLIENT_EVENT_STREAM_CONNECTING: ("Client: Verbindung", "Ereignisstrom verbindet"),
    _C.CLIENT_EVENT_STREAM_REPLAYING: ("Client: Verbindung", "Ereignisstrom holt nach"),
    _C.CLIENT_EVENT_STREAM_LIVE: ("Client: Verbindung", "Ereignisstrom live"),
    _C.CLIENT_EVENT_STREAM_DEGRADED: ("Client: Verbindung", "Ereignisstrom eingeschränkt"),
    _C.CLIENT_MICROPHONE_LOST: ("Client: Mikrofon", "Mikrofon nicht verfügbar"),
    _C.CLIENT_MICROPHONE_RECOVERED: ("Client: Mikrofon", "Mikrofon wieder verfügbar"),
    _C.CLIENT_INJECTION_ACCEPTED: ("Client: Texteinfügung", "Texteinfügung angenommen"),
    _C.CLIENT_INJECTION_SUCCEEDED: ("Client: Texteinfügung", "Text eingefügt"),
    _C.CLIENT_INJECTION_FAILED: ("Client: Texteinfügung", "Texteinfügung fehlgeschlagen"),
    _C.CLIENT_TTS_STARTED: ("Client: Sprachausgabe", "Sprachausgabe gestartet"),
    _C.CLIENT_TTS_STOPPED: ("Client: Sprachausgabe", "Sprachausgabe beendet"),
    _C.CLIENT_TTS_FAILED: ("Client: Sprachausgabe", "Sprachausgabe fehlgeschlagen"),
    _C.CLIENT_LED_UNAVAILABLE: ("Client: Selbstauskunft", "LED-Ring nicht verfügbar"),
    _C.CLIENT_SOUND_FAILED: ("Client: Selbstauskunft", "Soundausgabe fehlgeschlagen"),
    _C.CLIENT_CONFIGURATION_INVALID: ("Client: Selbstauskunft", "Konfiguration ungültig"),
    _C.CLIENT_LIFECYCLE_STARTED: ("Client: Lebenszyklus", "Client gestartet"),
    _C.CLIENT_LIFECYCLE_STOPPING: ("Client: Lebenszyklus", "Client wird beendet"),
})
"""German presentation only. Identity and order come from CanonicalEventType."""

_CUE_TEXT: Mapping[SoundCueId, str] = MappingProxyType({
    SoundCueId.WAKE_WORD: "Aktivierung",
    SoundCueId.START: "Aufnahmestart",
    SoundCueId.STOP: "Aufnahmeende",
    SoundCueId.COMPLETE: "Abgeschlossen",
    SoundCueId.CANCEL: "Abbruch",
    SoundCueId.WARNING: "Warnung",
    SoundCueId.ERROR: "Fehler",
    SoundCueId.TIMEOUT_TICK: "Zeitlimit-Ticken",
})

CUE_CONFIG_FIELDS: Mapping[SoundCueId, str] = MappingProxyType(
    {cue: f"{cue.value}_sound" for cue in SoundCueId}
)
"""cue -> FeedbackConfig field; the naming rule SoundFeedback._path_for_cue uses."""

_AVAILABILITY_PROJECTION = (
    CanonicalEventType.CLIENT_MICROPHONE_LOST,
    CanonicalEventType.CLIENT_TRANSPORT_DISCONNECTED,
)
"""Rules FeedbackEngine._v2_project substitutes while audio/mirror is unavailable."""


@dataclass(frozen=True)
class FeedbackEventInfo:
    """What the V2 runtime actually does with the rule of one canonical event.

    ``v2_impulse``: emitted as a one-shot decision (real domain normalizer).
    Only these decisions carry ``rule.sound``; persistent projections strip it.
    ``v2_persistent``: used as the lasting phase/availability projection
    (state LED calls and app action, never sound).
    ``inherits_from``: schema-2 migration fills this event from that event when
    the mapping does not name it (``inherited_part`` "sound" = only the sound).
    """

    event_id: str
    label: str
    group: str
    v2_impulse: bool
    v2_persistent: bool
    inherits_from: Optional[str] = None
    inherited_part: Optional[str] = None
    diagnostic_only: bool = False

    @property
    def emitted(self) -> bool:
        return self.v2_impulse or self.v2_persistent

    @property
    def plays_sound(self) -> bool:
        return self.v2_impulse

    @property
    def led_roles(self) -> tuple[str, ...]:
        return tuple(
            role for role, active in (("event", self.v2_impulse), ("state", self.v2_persistent))
            if active
        )


@dataclass(frozen=True)
class SoundCueInfo:
    cue: SoundCueId
    label: str
    config_field: str


class _ProbePayload(dict):
    def __missing__(self, key: str) -> Any:
        return 1 if key.endswith(("UnixMs", "Ms", "Count", "Sequence")) else "probe"


def _domain_impulse_events() -> frozenset[CanonicalEventType]:
    """Ask the real V2 domain normalizer which canonical events it can emit.

    Each protocol event type is offered once with a synthetic, schema-free
    payload. The wire names only drive the client's own normalizer; the result
    is the client's canonical vocabulary, so the catalogue cannot drift from it.
    """
    from . import protocol_v2 as p
    from .event_normalizer import EventNormalizer

    normalizer = EventNormalizer()
    found: set[CanonicalEventType] = set()
    for wire_type in p.EventType:
        probe = SimpleNamespace(
            type=wire_type, payload=_ProbePayload(reason="finished"),
            eventId="probe", sessionId="probe", eventSeq=1,
        )
        event = normalizer.normalize_domain(probe, generation=1)
        if event is not None:
            found.add(event.event_type)
    return frozenset(found)


def _migration_facts() -> tuple[dict[str, tuple[str, Optional[str]]], frozenset[str]]:
    """Aliases and diagnostic-only events, read from the real schema-2 migration."""
    report = migrate_v2_feedback_mapping(FeedbackMappingConfig(events={})).migration_report
    known = {item.value for item in CanonicalEventType}
    aliases: dict[str, tuple[str, Optional[str]]] = {}
    diagnostic: set[str] = set()
    for line in report:
        kind, _, rest = line.partition(":")
        if kind == "inherited":
            target, _, source = rest.partition("<-")
            part = None
            if target not in known:
                target, _, part = target.rpartition(".")
                source = source.rpartition(".")[0] if source.endswith("." + part) else source
            aliases[target] = (source, part)
        elif kind == "retained" and rest.endswith(":diagnostic-only-in-v2"):
            diagnostic.add(rest.rsplit(":", 1)[0])
    return aliases, frozenset(diagnostic)


@lru_cache(maxsize=1)
def feedback_event_catalog() -> tuple[FeedbackEventInfo, ...]:
    """Every canonical feedback event, in ``CanonicalEventType`` order."""
    from .v2_feedback import PHASE_KEYS

    impulses = _domain_impulse_events()
    persistent = frozenset(PHASE_KEYS.values()) | frozenset(_AVAILABILITY_PROJECTION)
    aliases, diagnostic = _migration_facts()
    catalog = []
    for event in CanonicalEventType:
        group, label = _EVENT_TEXT[event]
        source, part = aliases.get(event.value, (None, None))
        catalog.append(FeedbackEventInfo(
            event_id=event.value, label=label, group=group,
            v2_impulse=event in impulses, v2_persistent=event in persistent,
            inherits_from=source, inherited_part=part,
            diagnostic_only=event.value in diagnostic,
        ))
    return tuple(catalog)


@lru_cache(maxsize=1)
def sound_cue_catalog() -> tuple[SoundCueInfo, ...]:
    return tuple(SoundCueInfo(cue, _CUE_TEXT[cue], CUE_CONFIG_FIELDS[cue]) for cue in SoundCueId)


def mapping_led_changed(old: FeedbackMappingConfig, new: FeedbackMappingConfig) -> bool:
    """Whether any LED call differs between two mappings (sound/app ignored).

    Integration point for the host apply: the existing V2 completion rebuilds
    the LED port whenever ``feedback_mappings`` differ at all, which a
    sound-only edit does not require.
    """
    names = dict.fromkeys((*old.events, *new.events))
    return any(
        old.events.get(name, FeedbackRule()).led != new.events.get(name, FeedbackRule()).led
        for name in names
    )


def _event_info(event_id: str) -> FeedbackEventInfo:
    for info in feedback_event_catalog():
        if info.event_id == event_id:
            return info
    raise SoundDraftError(f"Unbekanntes Feedback-Ereignis: {event_id!r}")


# ---------------------------------------------------------------------------
# Draft
# ---------------------------------------------------------------------------


class SoundDraftError(ValueError):
    """An edit was refused; the draft is unchanged."""


_KEEP: Any = object()


@dataclass(frozen=True)
class EventSoundEntry:
    info: FeedbackEventInfo
    configured: bool
    sound: Optional[SoundEffect]
    led: tuple[LedCall, ...]
    app_action: Optional[str]
    inherited: bool


@dataclass(frozen=True)
class CueFileEntry:
    info: SoundCueInfo
    stored: Optional[str]
    reference: Optional[str]
    used_by: tuple[str, ...]
    """Events whose *playing* sound uses this cue: one file change affects all."""


@dataclass(frozen=True)
class DraftIssue:
    severity: str  # "error" | "warning" | "info"
    code: str
    message: str
    event_id: Optional[str] = None
    cue: Optional[SoundCueId] = None


class FeedbackSoundDraft:
    """Lossless sound-only editing projection of an existing client mapping.

    Holds copies; the source configuration objects are never mutated. Every
    rule that is not edited stays the identical frozen ``FeedbackRule``; an
    edited rule is ``dataclasses.replace(rule, sound=...)`` so its LED tuple
    (single or list spelling), app action and position stay as they were.
    """

    def __init__(self, mapping: FeedbackMappingConfig, feedback, *,
                 resource_root: Path | None = None) -> None:
        mapping.validate()
        feedback.validate()
        self._schema_version = mapping.schema_version
        self._report = tuple(mapping.migration_report)
        self._inherited = frozenset(
            line[len("inherited:"):].partition("<-")[0]
            for line in self._report if line.startswith("inherited:")
        )
        self._original_events = dict(mapping.events)
        self._events = dict(mapping.events)
        self._original_feedback = dataclasses.replace(feedback)
        self._feedback = dataclasses.replace(feedback)
        self._root = resource_root

    @classmethod
    def from_app_config(cls, config, *, resource_root: Path | None = None) -> "FeedbackSoundDraft":
        return cls(config.feedback_mappings, config.feedback, resource_root=resource_root)

    # -- read ---------------------------------------------------------------

    def event(self, event_id: str) -> EventSoundEntry:
        info = _event_info(event_id)
        rule = self._events.get(event_id)
        effective = rule or FeedbackRule()
        return EventSoundEntry(
            info=info,
            configured=rule is not None,
            sound=effective.sound,
            led=effective.led,
            app_action=effective.app.action.value if effective.app else None,
            inherited=event_id in self._inherited and rule is self._original_events.get(event_id),
        )

    def events(self) -> tuple[EventSoundEntry, ...]:
        return tuple(self.event(info.event_id) for info in feedback_event_catalog())

    def cue_file(self, cue: SoundCueId) -> CueFileEntry:
        if not isinstance(cue, SoundCueId):
            raise SoundDraftError(f"Unbekannter Sound-Cue: {cue!r}")
        info = next(item for item in sound_cue_catalog() if item.cue is cue)
        stored = getattr(self._feedback, info.config_field)
        try:
            reference = stored_to_reference(stored, resource_root=self._root)
        except SoundPathError:
            reference = None
        used_by = tuple(
            entry.info.event_id for entry in self.events()
            if entry.sound is not None and entry.sound.cue is cue
            and entry.sound.action == "play" and entry.info.plays_sound
        )
        return CueFileEntry(info, stored, reference, used_by)

    def cue_files(self) -> tuple[CueFileEntry, ...]:
        return tuple(self.cue_file(cue) for cue in SoundCueId)

    def check_cue_file(self, cue: SoundCueId) -> SoundFileCheck:
        """Header check of exactly the one configured file (on request only)."""
        stored = getattr(self._feedback, CUE_CONFIG_FIELDS[cue])
        return inspect_sound_value(stored, resource_root=self._root)

    @property
    def sounds_enabled(self) -> bool:
        return self._feedback.sounds_enabled

    @property
    def modified(self) -> bool:
        return bool(self.changed_events() or self.changed_cues()
                    or self._feedback.sounds_enabled != self._original_feedback.sounds_enabled)

    def changed_events(self) -> tuple[str, ...]:
        return tuple(
            name for name in self._events
            if self._events[name] is not self._original_events.get(name)
            and self._events[name] != self._original_events.get(name)
        )

    def changed_cues(self) -> tuple[SoundCueId, ...]:
        return tuple(
            cue for cue, name in CUE_CONFIG_FIELDS.items()
            if getattr(self._feedback, name) != getattr(self._original_feedback, name)
        )

    # -- edit ---------------------------------------------------------------

    def set_event_sound(self, event_id: str, *, cue: Any = _KEEP, volume: Any = _KEEP,
                        action: Any = _KEEP) -> EventSoundEntry:
        """Set or change cue/volume/action of one event; omitted parts are kept."""
        _event_info(event_id)
        rule = self._events.get(event_id)
        current = rule.sound if rule is not None else None
        if current is None and cue is _KEEP:
            raise SoundDraftError("Für einen neuen Sound muss ein Cue gewählt werden.")
        try:
            new_cue = current.cue if cue is _KEEP else SoundCueId(cue)
        except ValueError as exc:
            raise SoundDraftError(f"Unbekannter Sound-Cue: {cue!r}") from exc
        new_volume = (current.volume if current else 1.0) if volume is _KEEP else volume
        new_action = (current.action if current else "play") if action is _KEEP else action
        if new_action not in SOUND_ACTIONS:
            raise SoundDraftError(f"Soundaktion muss eine von {list(SOUND_ACTIONS)} sein.")
        effect = SoundEffect(cue=new_cue, volume=new_volume, action=new_action)
        try:
            effect.validate()
        except ValueError as exc:
            raise SoundDraftError("Lautstärke muss zwischen 0.0 und 1.0 liegen.") from exc
        if current == effect:
            return self.event(event_id)
        self._store(event_id, dataclasses.replace(rule, sound=effect) if rule is not None
                    else FeedbackRule(sound=effect))
        return self.event(event_id)

    def clear_event_sound(self, event_id: str) -> EventSoundEntry:
        """Remove only the sound of one event; LED/app stay, the rule stays."""
        _event_info(event_id)
        rule = self._events.get(event_id)
        if rule is not None and rule.sound is not None:
            self._store(event_id, dataclasses.replace(rule, sound=None))
        return self.event(event_id)

    def set_cue_reference(self, cue: SoundCueId, reference: Optional[str]) -> CueFileEntry:
        """Bind a cue to a SoundSelectionWidget reference (or ``None``: silent).

        Affects every event that plays this cue (``CueFileEntry.used_by``).
        Selecting the reference the cue already has keeps the stored spelling.
        """
        entry = self.cue_file(cue)
        if reference_key(reference) == reference_key(entry.reference) and (
            reference is not None or entry.stored in (None, "")
        ):
            return entry
        try:
            stored = reference_to_stored(reference)
        except SoundPathError as exc:
            raise SoundDraftError(str(exc)) from exc
        self._feedback = dataclasses.replace(self._feedback, **{entry.info.config_field: stored})
        return self.cue_file(cue)

    def set_sounds_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise SoundDraftError("sounds_enabled muss true oder false sein.")
        self._feedback = dataclasses.replace(self._feedback, sounds_enabled=enabled)

    def revert(self) -> None:
        self._events = dict(self._original_events)
        self._feedback = dataclasses.replace(self._original_feedback)

    def _store(self, event_id: str, rule: FeedbackRule) -> None:
        original = self._original_events.get(event_id)
        # Back to the original value: restore the original object as well.
        self._events[event_id] = original if original == rule else rule

    # -- validate / hand over -------------------------------------------------

    def issues(self, *, check_files: bool = True) -> tuple[DraftIssue, ...]:
        """Diagnostics for the host; never raises, never blocks the build."""
        found: list[DraftIssue] = []
        for entry in self.events():
            if entry.sound is not None and not entry.info.plays_sound:
                found.append(DraftIssue(
                    "info", "sound_inactive_in_v2",
                    f"{entry.info.label}: Sound wird im V2-Betrieb nicht abgespielt.",
                    event_id=entry.info.event_id))
        if check_files:
            for cue_entry in self.cue_files():
                if not cue_entry.used_by:
                    continue
                check = self.check_cue_file(cue_entry.info.cue)
                if check.status is SoundFileStatus.UNSET:
                    found.append(DraftIssue(
                        "info", "cue_unset",
                        f"{cue_entry.info.label}: keine Datei zugeordnet, Ereignisse bleiben still.",
                        cue=cue_entry.info.cue))
                elif not check.ok:
                    severity = ("error" if check.status in (
                        SoundFileStatus.INVALID_PATH, SoundFileStatus.UNSUPPORTED_FORMAT)
                        else "warning")
                    found.append(DraftIssue(
                        severity, check.status.value,
                        f"{cue_entry.info.label}: {check.message}", cue=cue_entry.info.cue))
        return tuple(found)

    def build_mapping(self) -> FeedbackMappingConfig:
        built = FeedbackMappingConfig(self._schema_version, dict(self._events), self._report)
        built.validate()
        return built

    def build_feedback(self):
        built = dataclasses.replace(self._feedback)
        built.validate()
        return built

    def apply_to(self, config):
        """Validated deep copy of ``config`` with only the two feedback parts replaced.

        Hand the result to the existing runtime apply path; persistence and
        the actual runtime switch stay there.
        """
        candidate = deepcopy(config)
        candidate.feedback = self.build_feedback()
        candidate.feedback_mappings = self.build_mapping()
        candidate.validate()
        return candidate

    def widget_options(self, *, additional_paths: Optional[Iterable[str]] = None,
                       volume: float | None = None) -> dict[str, Any]:
        """Constructor/configure() options for SoundSelectionWidget.

        The packaged folder and (AP-FINAL-CONNECTION-R03) the client's own
        ``sounds/`` folder are scanned recursively unless the host passes
        explicit ``additional_paths``; only runtime-playable extensions are listed.
        """
        if additional_paths is None:
            additional_paths = (str(user_sound_root()),)
        options: dict[str, Any] = {
            "bundled_path": BUNDLED_SOUND_ROOT,
            "resource_root": str(self._root or package_resource_root()),
            "additional_paths": tuple(additional_paths),
            "env_variable": None,
            "recursive": True,
            "extensions": RUNTIME_SOUND_EXTENSIONS,
            "allow_none": True,
            "auto_play": False,
        }
        if volume is not None:
            options["volume"] = volume
        return options
