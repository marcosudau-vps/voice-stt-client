"""Configuration layers and targeted persistence (AP-FINAL-CONNECTION-R03, WP6).

Priority, lowest first::

    1  internal defaults          dataclass defaults in core/config.py
    2  packaged defaults          voice_stt_client/config.yaml
    3  PersistentConfig           <major home>/config.yaml (the only file written)
    4  environment override       file named by VOICESTT_CLIENT_CONFIG (temporary)
    5  CLI override               --config file and --server-url (temporary)

``EffectiveConfig`` is the validated merge of all layers. It is never written
as a whole. ``persist()`` computes the *change set* between the effective
configuration last known to this process (``baseline``) and the candidate the
caller wants, applies exactly those leaves to PersistentConfig, validates the
result and writes it atomically. Unchanged values, temporary overrides and
load fallbacks are therefore never persisted. A changed leaf that a temporary
override covers is *released* for the rest of this process: the explicit user
decision wins until the next start (§32).

Server-bound session values (``v2_profile.manual|wake_word|wake_word_ids|
desired_settings``) are not part of the client configuration; they live in
URL-bound server profiles (core/server_profiles.py). PersistentConfig ignores
them; from a temporary override they are a temporary session wish.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import io
import logging
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Callable, Optional

import yaml

logger = logging.getLogger(__name__)

CONFIG_SCHEMA_VERSION = 1
SCHEMA_KEY = "config_schema_version"
SESSION_PROFILE_KEYS = ("manual", "wake_word", "wake_word_ids", "desired_settings")
# Derived values: never a user decision, never persisted.
DERIVED_PATHS = frozenset({("server", "health_url")})
LAYER_LABELS = {
    "default": "Interner Standard",
    "packaged": "Mitgelieferter Standard",
    "persistent": "Gespeicherte Benutzereinstellung",
    "env": "Umgebungsvariable VOICESTT_CLIENT_CONFIG (temporär)",
    "cli": "Kommandozeile (temporär)",
    "user": "Ausdrückliche Benutzeränderung (nur diese Sitzung überlagert)",
}
# Ordered schema migrations: {from_version: callable(mapping) -> mapping}.
MIGRATIONS: dict[int, Callable[[dict], dict]] = {}


class ConfigPersistenceError(RuntimeError):
    """Safe code; the persistent file is unchanged when this is raised."""

    def __init__(self, code: str, path: Optional[Path] = None):
        super().__init__(code)
        self.code, self.path = code, path


@dataclass(frozen=True)
class OverrideLayer:
    source: str           # "env" | "cli"
    label: str            # e.g. the file name or "--server-url"
    data: dict


@dataclass(frozen=True)
class LoadFallback:
    path: tuple
    reason: str


@dataclass(frozen=True)
class PersistReceipt:
    path: Path
    existed: bool
    old_bytes: Optional[bytes]
    old_persistent: dict
    old_released: frozenset
    old_baseline: dict
    changes: tuple
    old_fallbacks: tuple = ()


def deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def leaf_paths(data: Any, prefix: tuple = ()) -> dict:
    """``{path tuple: value}`` for every non-mapping leaf (lists, {} are leaves)."""
    if isinstance(data, dict) and data:
        out = {}
        for key, value in data.items():
            out.update(leaf_paths(value, prefix + (key,)))
        return out
    return {prefix: data} if prefix else {}


def get_path(data: Any, path: tuple, default: Any = None) -> Any:
    node = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def has_path(data: Any, path: tuple) -> bool:
    marker = object()
    return get_path(data, path, marker) is not marker


def set_path(data: dict, path: tuple, value: Any) -> None:
    node = data
    for key in path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[path[-1]] = deepcopy(value)


def remove_path(data: dict, path: tuple) -> bool:
    """Remove one leaf; mappings left empty by the removal are removed too.

    Otherwise an emptied ``{}`` would itself count as a leaf (and e.g. keep
    a released override visible for its whole section).
    """
    parent = get_path(data, path[:-1]) if len(path) > 1 else data
    if isinstance(parent, dict) and path[-1] in parent:
        del parent[path[-1]]
        for depth in range(len(path) - 1, 0, -1):
            node = get_path(data, path[:depth])
            if isinstance(node, dict) and not node:
                remove_parent = get_path(data, path[:depth - 1]) if depth > 1 else data
                del remove_parent[path[depth - 1]]
            else:
                break
        return True
    return False


def changes_between(old: dict, new: dict) -> dict:
    """Changed leaves of ``new`` relative to ``old``.

    A leaf that disappeared from a mapping still present in ``new`` replaces
    that whole mapping, so a removal is persisted as well.
    """
    left, right = leaf_paths(old), leaf_paths(new)
    changed = {path: deepcopy(value) for path, value in right.items() if path not in left or left[path] != value}
    for path in left:
        if path in right:
            continue
        for depth in range(len(path) - 1, 0, -1):
            parent = path[:depth]
            value = get_path(new, parent)
            if isinstance(value, dict):
                changed = {p: v for p, v in changed.items() if p[:depth] != parent}
                changed[parent] = deepcopy(value)
                break
        else:
            if path[:1] and has_path(new, path[:1]):
                changed[path[:1]] = deepcopy(new[path[0]])
    return changed


def is_session_path(path: tuple) -> bool:
    return len(path) >= 2 and path[0] == "v2_profile" and path[1] in SESSION_PROFILE_KEYS


def strip_session(data: dict) -> dict:
    """A mapping without server-bound session values."""
    profile = data.get("v2_profile") if isinstance(data, dict) else None
    if not isinstance(profile, dict):
        return data
    stripped = dict(data)
    stripped["v2_profile"] = {k: v for k, v in profile.items() if k not in SESSION_PROFILE_KEYS}
    return stripped


def read_yaml_mapping(path: Path, *, required: bool) -> dict:
    if not path.exists():
        if required:
            raise FileNotFoundError(f"Configuration file not found: {path}")
        logger.info("No config file at %s, using defaults.", path)
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
    except Exception as exc:
        if required:
            raise ValueError(f"Could not load configuration from {path}") from exc
        logger.exception("Failed to load config from %s, using defaults.", path)
        return {}
    if not isinstance(raw, dict):
        if required:
            raise ValueError(f"Configuration root in {path} must be a mapping")
        logger.warning("Config root in %s is not a mapping.", path)
        return {}
    return raw


def _atomic_write(path: Path, write: Callable[[Any], None], mode: str = "w") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Optional[Path] = None
    try:
        kwargs = {"encoding": "utf-8"} if "b" not in mode else {}
        with tempfile.NamedTemporaryFile(mode, dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                         delete=False, **kwargs) as handle:
            temporary = Path(handle.name)
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def dump_yaml(data: dict) -> Callable[[Any], None]:
    return lambda handle: yaml.safe_dump(data, handle, default_flow_style=False, allow_unicode=True,
                                         sort_keys=False)


def _fingerprint(content: bytes | None) -> bytes | None:
    return hashlib.sha256(content).digest() if content is not None else None


def migrate_schema(data: dict, path: Path) -> tuple[dict, bool]:
    """(mapping, writable). Unversioned files are version 1; newer ones read-only."""
    version = data.get(SCHEMA_KEY, CONFIG_SCHEMA_VERSION)
    if type(version) is not int or version < 1:
        logger.warning("Ignoring invalid %s in %s", SCHEMA_KEY, path)
        version = CONFIG_SCHEMA_VERSION
    if version > CONFIG_SCHEMA_VERSION:
        logger.warning("%s has configuration schema %s (> %s); it is used read-only.", path, version,
                       CONFIG_SCHEMA_VERSION)
        return data, False
    migrated = dict(data)
    while version < CONFIG_SCHEMA_VERSION:
        migrated = MIGRATIONS[version](migrated)
        version += 1
    if SCHEMA_KEY in migrated:
        migrated[SCHEMA_KEY] = CONFIG_SCHEMA_VERSION
    return migrated, True


class ConfigLayers:
    """Shared by every copy of one loaded configuration.

    ``deepcopy`` of an AppConfig keeps this instance, so the Qt and core
    copies persist through the same state and lock.
    """

    def __init__(self, *, packaged: dict, persistent_path: Path, persistent: dict, writable: bool = True,
                 overrides: tuple = (), fallbacks: tuple = (), builder: Callable[[dict], Any],
                 plain: Callable[[Any], dict], local_profile: Callable[[], dict]):
        self.packaged = deepcopy(packaged)
        self.persistent_path = Path(persistent_path)
        self.persistent = deepcopy(persistent)
        self.writable = writable
        self.overrides = tuple(overrides)
        self.fallbacks = tuple(fallbacks)
        self.released: frozenset = frozenset()
        self.read_only_reason: Optional[str] = None if writable else "config_schema_newer"
        self._build, self._plain, self._local_profile = builder, plain, local_profile
        self._lock = threading.RLock()
        self.baseline: dict = {}
        try:
            self._disk_fingerprint = _fingerprint(self.persistent_path.read_bytes())
        except FileNotFoundError:
            self._disk_fingerprint = None
        except OSError:
            self._disk_fingerprint = b"unreadable"

    def __deepcopy__(self, memo):
        return self

    def __copy__(self):
        return self

    # -- composition -----------------------------------------------------------------
    def _override_data(self, released=None) -> list:
        layers = []
        released = self.released if released is None else released
        for layer in self.overrides:
            data = deepcopy(layer.data)
            for path in released:
                remove_path(data, path)
            layers.append((layer.source, layer.label, data))
        return layers

    def _clean_persistent(self, persistent: dict) -> dict:
        """PersistentConfig without session values and without load fallbacks."""
        cleaned = strip_session(deepcopy(persistent))
        for fallback in self.fallbacks:
            remove_path(cleaned, fallback.path)
        cleaned.pop(SCHEMA_KEY, None)
        return cleaned

    def persistent_mapping(self) -> dict:
        """Layers 1-3 as seen by this process (what a restart without overrides uses)."""
        return deep_merge(self.packaged, self._clean_persistent(self.persistent))

    def supplied_mapping(self) -> dict:
        """User-supplied values (persistent + active overrides), no packaged defaults."""
        merged = self._clean_persistent(self.persistent)
        for _, _, data in self._override_data():
            merged = deep_merge(merged, data)
        return merged

    def override_paths(self) -> dict:
        """Active override leaves -> (source, label) of the highest layer."""
        result = {}
        for source, label, data in self._override_data():
            for path in leaf_paths(data):
                result[path] = (source, label)
        return result

    def _overridden(self, path: tuple, overrides: dict) -> Optional[tuple]:
        for depth in range(len(path), 0, -1):
            if path[:depth] in overrides:
                return overrides[path[:depth]]
        for other, value in overrides.items():
            if other[:len(path)] == path:
                return value
        return None

    def source_of(self, path: tuple) -> str:
        hit = self._overridden(tuple(path), self.override_paths())
        if hit:
            return hit[0]
        path = tuple(path)
        if any(path[:depth] in self.released for depth in range(1, len(path) + 1)):
            return "user" if has_path(self._clean_persistent(self.persistent), path) else "persistent"
        if has_path(self._clean_persistent(self.persistent), path):
            return "persistent"
        if has_path(self.packaged, path) and get_path(self.packaged, path) is not None:
            return "packaged"
        return "default"

    def value_in(self, source: str, path: tuple) -> Any:
        """The value one layer supplies for ``path`` (None if absent)."""
        if source == "persistent":
            return deepcopy(get_path(self._clean_persistent(self.persistent), tuple(path)))
        if source == "packaged":
            return deepcopy(get_path(self.packaged, tuple(path)))
        data: dict = {}
        for layer_source, _, layer in self._override_data():
            if layer_source == source:
                data = deep_merge(data, layer)
        return deepcopy(get_path(data, tuple(path)))

    def session_override(self) -> dict:
        """Temporary server-session wish from env/CLI layers (never persisted)."""
        wish = {}
        for _, _, data in self._override_data():
            profile = data.get("v2_profile")
            if isinstance(profile, dict):
                for key in SESSION_PROFILE_KEYS:
                    if key in profile:
                        wish[key] = deepcopy(profile[key])
        return wish

    def release(self, paths) -> None:
        with self._lock:
            self.released = self.released | {tuple(path) for path in paths}

    # -- persistence -------------------------------------------------------------------
    def resolve_resets(self, paths) -> dict:
        """Preview the existing layer resolution with these overrides removed."""
        with self._lock:
            persistent = self._clean_persistent(self.persistent)
            for path in paths:
                remove_path(persistent, path)
            merged = deep_merge(self.packaged, persistent)
            for _, _, data in self._override_data(self.released.difference(paths)):
                merged = deep_merge(merged, data)
            return self._plain(self._build(merged))

    def disk_matches(self) -> bool:
        with self._lock:
            try:
                fingerprint = _fingerprint(self.persistent_path.read_bytes())
            except FileNotFoundError:
                fingerprint = None
            except OSError:
                return False
            return fingerprint == self._disk_fingerprint

    def persist(self, candidate_plain: dict, *, resets=(), check_disk=False) -> PersistReceipt:
        """Apply the candidate's change set to PersistentConfig, atomically."""
        with self._lock:
            changes = {}
            for leaf, value in changes_between(self.baseline, candidate_plain).items():
                if leaf[:1] == (SCHEMA_KEY,) or leaf in DERIVED_PATHS or is_session_path(leaf):
                    continue
                if leaf == ("v2_profile",):
                    # A whole profile mapping as one change: only its local part.
                    if not isinstance(value, dict):
                        continue
                    value = {k: v for k, v in value.items() if k not in SESSION_PROFILE_KEYS}
                    if not value:
                        continue
                if leaf == ("server",) and isinstance(value, dict):
                    value = {k: v for k, v in value.items() if k != "health_url"}
                changes[leaf] = value
            path = self.persistent_path
            existed = path.exists()
            old_bytes = path.read_bytes() if existed else None
            if check_disk and _fingerprint(old_bytes) != self._disk_fingerprint:
                raise ConfigPersistenceError("stale_revision", path)
            resets = frozenset(resets)
            for leaf in resets:
                changes.pop(leaf, None)
            removals = {leaf for leaf in resets if has_path(self.persistent, leaf)}
            reset_effects = removals | (resets & self.released)
            receipt = PersistReceipt(path, existed, old_bytes, deepcopy(self.persistent), self.released,
                                     deepcopy(self.baseline), tuple(sorted(changes.keys() | reset_effects)),
                                     self.fallbacks)
            if not receipt.changes:
                return receipt
            if not self.writable:
                raise ConfigPersistenceError(self.read_only_reason or "config_schema_newer", path)
            persistent = deepcopy(self.persistent) if (existed or self.persistent) else self.default_document()
            for leaf, value in changes.items():
                set_path(persistent, leaf, value)
            for leaf in removals:
                remove_path(persistent, leaf)
            persistent[SCHEMA_KEY] = CONFIG_SCHEMA_VERSION
            # Validation on save: the persistent layer (with unchanged load
            # fallbacks still applied) must be a valid configuration by itself.
            trial = strip_session(deepcopy(persistent))
            for fallback in self.fallbacks:
                if not any(fallback.path[:len(c)] == c for c in changes):
                    remove_path(trial, fallback.path)
            trial.pop(SCHEMA_KEY, None)
            try:
                self._build(deep_merge(self.packaged, trial))
            except (ValueError, TypeError) as exc:
                raise ConfigPersistenceError("persistent_config_invalid", path) from exc
            if changes or removals:
                content = io.StringIO(newline=os.linesep)
                dump_yaml(persistent)(content)
                serialized = content.getvalue().encode("utf-8")
                try:
                    _atomic_write(path, lambda handle: handle.write(serialized), "wb")
                except OSError as exc:
                    raise ConfigPersistenceError("config_write_failed", path) from exc
                self._disk_fingerprint = _fingerprint(serialized)
            overrides = self.override_paths()
            released = set(self.released)
            for leaf in changes:
                if self._overridden(leaf, overrides):
                    released.add(leaf)
            if changes or removals:
                self.persistent = persistent
            self.released = frozenset(released) - resets
            self.fallbacks = tuple(f for f in self.fallbacks
                                   if not any(f.path[:len(c)] == c for c in changes.keys() | removals))
            baseline = deepcopy(self.baseline)
            for leaf, value in changes.items():
                set_path(baseline, leaf, value)
            for leaf in resets:
                set_path(baseline, leaf, get_path(candidate_plain, leaf))
            self.baseline = baseline
            logger.info("Configuration saved to %s (%d changed setting(s))", path, len(changes))
            return receipt

    def revert(self, receipt: PersistReceipt) -> None:
        """Restore the exact persistent file and layer state before ``receipt``."""
        with self._lock:
            if receipt.changes:
                if receipt.existed:
                    _atomic_write(receipt.path, lambda handle: handle.write(receipt.old_bytes), "wb")
                elif receipt.path.exists():
                    receipt.path.unlink()
            self.persistent = deepcopy(receipt.old_persistent)
            self.released = receipt.old_released
            self.baseline = deepcopy(receipt.old_baseline)
            self.fallbacks = receipt.old_fallbacks
            self._disk_fingerprint = _fingerprint(receipt.old_bytes)

    def default_document(self) -> dict:
        """Complete PersistentConfig of layers 1+2 (no overrides, no session profile)."""
        document = self._plain(self._build(deepcopy(self.packaged)))
        logging_section = document.get("logging")
        if isinstance(logging_section, dict):
            # Derived per variant/major at load; an absolute path would pin a
            # moved portable application to its old folder.
            logging_section.pop("log_dir", None)
        server = document.get("server")
        if isinstance(server, dict):
            server.pop("health_url", None)
        if not isinstance(document.get("v2_profile"), dict):
            document["v2_profile"] = self._local_profile()
        document = strip_session(document)
        # V1-only sections have no meaning for V2 (no automatic V1 import).
        document.pop("session", None)
        document.pop("dictation_window", None)
        return {SCHEMA_KEY: CONFIG_SCHEMA_VERSION, **document}

    def ensure_default_file(self) -> bool:
        """Create the complete default PersistentConfig if no file exists.

        Exclusive creation: an existing (even damaged) file is never replaced.
        Returns True when a file was created.
        """
        with self._lock:
            path = self.persistent_path
            if path.exists():
                return False
            document = self.default_document()
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary: Optional[Path] = None
            try:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                                 suffix=".tmp", delete=False) as handle:
                    temporary = Path(handle.name)
                    dump_yaml(document)(handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(temporary, path)   # fails if the target appeared meanwhile
                except FileExistsError:
                    return False
                except OSError:
                    if path.exists():
                        return False
                    os.replace(temporary, path)
                    temporary = None
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()
            self.persistent = document
            logger.info("Default configuration created at %s", path)
            return True

    def describe(self) -> dict:
        return {"persistentPath": str(self.persistent_path),
                "overrides": [{"source": layer.source, "label": layer.label} for layer in self.overrides],
                "released": sorted(".".join(map(str, path)) for path in self.released),
                "fallbacks": [{"path": ".".join(map(str, f.path)), "reason": f.reason} for f in self.fallbacks],
                "writable": self.writable, "readOnlyReason": self.read_only_reason}
