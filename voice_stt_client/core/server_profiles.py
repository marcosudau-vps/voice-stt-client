"""Server-bound client session profiles (AP-FINAL-CONNECTION-R03, WP7).

One file per normalized V2 endpoint below ``<major home>/server_profiles``.
A profile holds the complete server-bound session set of this client
(triggers, wake selection, session settings incl. dictation timing) plus
metadata. It never contains credentials, admin values or local hotkeys.

Rules (§36-45):
* The key is the normalized endpoint (scheme, host case/IDNA, default port,
  trailing slash, exact ``/ws/v2``); different hosts are different profiles,
  even when they reach the same server.
* Connecting to an unknown server writes nothing; the server defaults apply.
* A profile is written only after an explicit user change was confirmed by
  the server (see V2Runtime), atomically and only for that endpoint.
* Loading validates format, schema version and endpoint. A stored profile is
  validated against the *current* server by ``resolve_session_profile``;
  unusable values fall back per parameter (or per dependent group) without
  touching the stored original. The fallbacks are reported, never hidden.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Optional

import yaml

from . import protocol_v2 as p
from .settings_service import NA_KEYS, SettingsError, session_preference, validate_wake_preference
from .settings_contract import Definition, cross_field_errors

logger = logging.getLogger(__name__)

PROFILE_SCHEMA_VERSION = 2
PROFILE_SESSION_KEYS = ("manual", "wake_word", "wake_word_ids", "desired_settings")
MAX_PROFILE_BYTES = 256 * 1024

#: Marker for an explicit reset-to-default wish (AP-FINAL-CONNECTION-R04,
#: RR-001). A reset is confirmed only when the authoritative requested value
#: equals the schema default; it is never taken from a mutated profile.
PROFILE_RESET = object()

#: Trigger fields are one validated unit (admission-confirmed together).
TRIGGER_FIELDS = ("manual", "wake_word", "wake_word_ids")


def pending_field(name) -> str | tuple:
    """Canonical pending-field form: trigger names plain, session settings
    as ``('desired', name)`` (same convention as the former change sets)."""
    return ("desired", name) if isinstance(name, str) and name not in TRIGGER_FIELDS else name


@dataclass(frozen=True)
class ProfileWish:
    """One explicit, immutable user wish (AP-FINAL-CONNECTION-R04, RR-001).

    ``revision`` is a monotonic per-runtime counter; equality of key sets is
    never identity of changes. ``value`` is frozen (or PROFILE_RESET).
    """
    revision: int
    field: Any
    value: Any


@dataclass(frozen=True)
class ConfirmationReceipt:
    """Exactly the server-confirmed changes of one apply (RR-001).

    Built synchronously from the verified apply record plus the pending
    wishes — never by re-reading a possibly mutated profile. ``changes``
    carries the confirmed values (authoritative snapshot for NA_KEYS
    settings, immutable wish values for the admission-confirmed trigger
    triple). Only revisions contained here may be persisted and cleared.
    """
    key: str
    generation: int
    session_id: str | None
    settings_revision: int
    changes: tuple


class ServerProfileError(RuntimeError):
    def __init__(self, code: str, path: Optional[Path] = None):
        super().__init__(code)
        self.code, self.path = code, path


def endpoint_key(url: str) -> str:
    """Normalized endpoint URL; raises SettingsError for an invalid one."""
    from .v2_server_switch import normalize_server_candidate
    return normalize_server_candidate(url).url


def profile_filename(normalized_url: str) -> str:
    from urllib.parse import urlsplit
    parts = urlsplit(normalized_url)
    host = re.sub(r"[^a-z0-9.-]", "_", (parts.hostname or "server").lower()).strip(".") or "server"
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    digest = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()[:12]
    return f"{parts.scheme}-{host[:80]}-{port}-{digest}.yaml"


def default_session() -> dict:
    """Server-default session intent of this client (nothing user-chosen)."""
    return {"manual": True, "wake_word": False, "wake_word_ids": None, "desired_settings": {}}


def session_part(profile) -> dict:
    data = profile if isinstance(profile, Mapping) else profile.__dict__
    return {key: deepcopy(data.get(key, default_session()[key])) for key in PROFILE_SESSION_KEYS}


def _valid_session(data) -> bool:
    return (isinstance(data, Mapping) and type(data.get("manual")) is bool and type(data.get("wake_word")) is bool
            and (data.get("wake_word_ids") is None or isinstance(data["wake_word_ids"], list)
                 and all(isinstance(x, str) and x.strip() for x in data["wake_word_ids"]))
            and isinstance(data.get("desired_settings"), Mapping)
            and all(isinstance(k, str) for k in data["desired_settings"]))


@dataclass(frozen=True)
class StoredProfile:
    url: str
    path: Path
    session: Mapping
    updated_at: Optional[str] = None
    server: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class ProfileLoad:
    """Outcome of loading the profile of one endpoint."""
    url: str
    status: str          # "stored" | "unknown" | "invalid" | "unreadable" | "newer_schema"
    profile: Optional[StoredProfile] = None
    path: Optional[Path] = None


class ServerProfileStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def path_for(self, url: str) -> Path:
        return self.directory / profile_filename(endpoint_key(url))

    def load(self, url: str) -> ProfileLoad:
        try:
            key = endpoint_key(url)
        except SettingsError:
            return ProfileLoad(str(url), "invalid")
        path = self.directory / profile_filename(key)
        if not path.exists():
            return ProfileLoad(key, "unknown", path=path)
        try:
            if path.stat().st_size > MAX_PROFILE_BYTES:
                raise ValueError("too large")
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            logger.warning("Server profile %s is unreadable; server defaults are used.", path.name)
            return ProfileLoad(key, "unreadable", path=path)
        if not isinstance(raw, dict):
            return ProfileLoad(key, "invalid", path=path)
        version = raw.get("profile_schema_version")
        if type(version) is not int or version < 1:
            return ProfileLoad(key, "invalid", path=path)
        if version > PROFILE_SCHEMA_VERSION:
            logger.warning("Server profile %s uses a newer schema; server defaults are used.", path.name)
            return ProfileLoad(key, "newer_schema", path=path)
        try:
            stored_url = endpoint_key(raw.get("server_url"))
        except (SettingsError, TypeError):
            stored_url = None
        session = raw.get("session")
        if stored_url != key or not _valid_session(session):
            logger.warning("Server profile %s does not match its endpoint or format.", path.name)
            return ProfileLoad(key, "invalid", path=path)
        session.setdefault("wake_word_ids", None)
        server = raw.get("server") if isinstance(raw.get("server"), dict) else {}
        updated = raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None
        return ProfileLoad(key, "stored", StoredProfile(key, path, p._freeze(deepcopy(session)), updated,
                                                        p._freeze(deepcopy(server))), path)

    def save(self, url: str, session: Mapping, *, server: Optional[Mapping] = None) -> Path:
        key = endpoint_key(url)
        if not _valid_session(session):
            raise ServerProfileError("invalid_session_profile")
        data = {
            "profile_schema_version": PROFILE_SCHEMA_VERSION,
            "server_url": key,
            "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "server": {k: v for k, v in dict(server or {}).items()
                       if k in ("serverVersion", "serverCommit", "protocolVersion") and isinstance(v, (str, int))},
            "session": {
                "manual": bool(session["manual"]),
                "wake_word": bool(session["wake_word"]),
                **({"wake_word_ids": list(session["wake_word_ids"])}
                   if session.get("wake_word_ids") is not None else {}),
                "desired_settings": p._thaw(deepcopy(dict(session["desired_settings"]))),
            },
        }
        path = self.directory / profile_filename(key)
        temporary: Optional[Path] = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.directory, prefix=f".{path.name}.",
                                             suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        except OSError as exc:
            raise ServerProfileError("server_profile_write_failed", path) from exc
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        logger.info("Server profile saved (%s)", path.name)
        return path


@dataclass(frozen=True)
class ProfileOrigin:
    """Where the session part of the active profile came from.

    source: ``server_default`` (unknown server, nothing stored), ``stored``
    (this endpoint's profile file), ``override`` (temporary ENV/CLI wish or an
    in-memory configuration), ``user`` (explicit change, not yet confirmed).
    ``stored`` keeps the original stored values; ``fallbacks`` lists values
    the current server could not use (the file is never changed for them).
    """
    url: Optional[str]
    source: str
    stored: Optional[Mapping] = None
    updated_at: Optional[str] = None
    load_status: Optional[str] = None
    fallbacks: tuple = ()

    @property
    def lenient(self) -> bool:
        return self.source in ("server_default", "stored")

    def as_view(self) -> dict:
        return {"url": self.url, "source": self.source, "updatedAt": self.updated_at,
                "loadStatus": self.load_status, "fallbacks": [f.as_dict() for f in self.fallbacks]}


@dataclass(frozen=True)
class ProfileFallback:
    key: str
    stored: Any
    used: Any
    reason: str

    def as_dict(self):
        return {"key": self.key, "stored": self.stored, "used": self.used, "reason": self.reason}


def resolve_session_profile(session: Mapping, schema: Mapping, requested: Mapping, catalog) -> tuple[dict, tuple]:
    """Validate a *stored* session set against the current server.

    Returns ``(usable session set, fallbacks)``. The input is not modified.
    Single values fall back to the server default; dependent groups
    (trigger/wake selection, ``lessThanKeys`` pairs) fall back together.
    """
    used = {key: deepcopy(p._thaw(session.get(key, default_session()[key]))) for key in PROFILE_SESSION_KEYS}
    fallbacks: list[ProfileFallback] = []
    desired = dict(used["desired_settings"])
    typed = any(isinstance(definition, Definition) for definition in schema.values())
    defaults = requested if typed else {key: p._thaw(value.default_value) for key, value in schema.items()
                                       if value.scope == "session"}
    for key in list(desired):
        value = desired[key]
        reason = None
        definition = schema.get(key)
        if definition is None:
            reason = "unknown_key"
        elif typed:
            reason = (definition.validation_error(value) if session_preference(definition, key)
                      else "not_a_session_preference")
        elif key not in NA_KEYS:
            reason = "not_a_session_preference"
        else:
            try:
                schema[key].validate(value)
            except SettingsError as error:
                reason = error.code
        if reason:
            default = defaults.get(key)
            fallbacks.append(ProfileFallback(key, value, default, reason))
            del desired[key]
    bundle = dict(defaults)
    bundle.update(desired)
    for key, other in cross_field_errors(schema, bundle):
        for member in (key, other):
            if member in desired:
                default = defaults.get(member)
                fallbacks.append(ProfileFallback(member, desired.pop(member), default, "cross_field_conflict"))
                bundle[member] = default
    used["desired_settings"] = desired
    # Trigger/wake group: falls back as one group.
    trigger_reason = None
    if not (used["manual"] or used["wake_word"]):
        trigger_reason = "invalid_trigger_profile"
    elif catalog is None:
        trigger_reason = "catalog_unavailable" if used["wake_word"] else None
    else:
        try:
            if not used["wake_word"] and used["wake_word_ids"]:
                try:
                    validate_wake_preference(catalog, used["wake_word_ids"], True, requested)
                except SettingsError as error:
                    fallbacks.append(ProfileFallback("wakeWord.selection", used["wake_word_ids"], [], error.code))
            ids = validate_wake_preference(catalog, used["wake_word_ids"], used["wake_word"], requested)
            if used["wake_word"] and used["wake_word_ids"] is not None:
                used["wake_word_ids"] = list(ids)
        except (SettingsError, ValueError) as error:
            trigger_reason = getattr(error, "code", "wake_selection_unavailable")
    if trigger_reason:
        stored = {k: used[k] for k in ("manual", "wake_word", "wake_word_ids")}
        default = {k: default_session()[k] for k in ("manual", "wake_word", "wake_word_ids")}
        fallbacks.append(ProfileFallback("trigger", stored, default, trigger_reason))
        used.update(deepcopy(default))
    return used, tuple(fallbacks)


def server_default_session(schema: Mapping) -> dict:
    """Persistence starts with no explicit Config wishes."""
    session = default_session()
    if schema and not any(isinstance(definition, Definition) for definition in schema.values()):
        session["desired_settings"] = {key: p._thaw(schema[key].default_value) for key in NA_KEYS if key in schema}
    return session
