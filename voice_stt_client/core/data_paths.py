"""Single resolution and initialization of the client's persistent locations.

AP-FINAL-CONNECTION-R03 (major-version data layout). Three distribution
variants exist; only an explicit marker embedded by the build decides between
them -- never the file name, the cwd or a folder that happens to exist:

``source``    no marker (checkout, wheel).
``installed`` marker ``installed`` (Setup/onedir). The program folder is never
              a data location.
``portable``  marker ``portable`` (onefile). Everything lives in ``Data``
              beside the started executable (``sys.executable``, not the cwd
              or PyInstaller's extraction folder). No environment override and
              no fallback anywhere.

Client root (``source``/``installed``): ``VOICESTT_CLIENT_HOME`` or
``~/.voice-stt/client``. The application data of one major version lives in
``<root>/v<major>`` -- the major is derived from the actual application
version (``VERSION``), never hard-coded. The published V1 executable keeps
using the unversioned root itself; V2 neither reads nor writes there.

Every persistent file has exactly one category folder below the major home::

    config.yaml            persistent user configuration (layer 3)
    data/                  transcript_history.db, event_cursor.json
    logs/                  client.log*, observability.sqlite3 (+WAL/SHM), JSONL
    sounds/                user feedback sounds (scanned recursively)
    qt-settings/           Qt metadata (INI): window geometry, log view, flags
    server_profiles/       server-bound client session profiles

``VOICESTT_CLIENT_CONFIG`` names a *temporary* override file (configuration
layer 4); it is never the persistence target. Credential Manager targets stay
``VoiceSTTClient/v2/admin/...`` (portable: its own namespace).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

PACKAGE_DIR = Path(__file__).resolve().parent.parent
VARIANT_MARKER = PACKAGE_DIR / "distribution_variant.json"
VARIANTS = ("source", "installed", "portable")
MARKED_VARIANTS = ("installed", "portable")
PORTABLE_DATA_DIR = "Data"
CREDENTIAL_PREFIXES = {"source": "VoiceSTTClient/v2/admin/", "installed": "VoiceSTTClient/v2/admin/",
                       "portable": "VoiceSTTClient/v2/portable/admin/"}
HOME_ENV = "VOICESTT_CLIENT_HOME"
CONFIG_ENV = "VOICESTT_CLIENT_CONFIG"
ENVIRONMENT_VARIABLES = {
    HOME_ENV: "Übergeordnetes Clientverzeichnis (source/installed); der Major-Ordner v<major> wird angehängt.",
    CONFIG_ENV: "Temporäre Override-Konfigurationsdatei (Ebene 4, source/installed); wird nie beschrieben.",
}
# Category folders created on every regular start (empty folders are wanted).
SUBDIRECTORIES = ("data", "logs", "sounds", "qt-settings", "server_profiles")


class DataPathError(RuntimeError):
    """The data location cannot be used; the client must stop, not fall back."""

    def __init__(self, message: str, path: Optional[Path] = None):
        super().__init__(message)
        self.path = path


def client_major(version: Optional[str] = None) -> int:
    """Major version of the running application (``2.0.0`` -> ``2``)."""
    if version is None:
        from .version import __version__ as version
    try:
        major = int(str(version).split(".", 1)[0])
    except (TypeError, ValueError):
        raise DataPathError(f"Anwendungsversion ohne gültige Major-Version: {version!r}") from None
    if major < 1:
        raise DataPathError(f"Anwendungsversion ohne gültige Major-Version: {version!r}")
    return major


@dataclass(frozen=True)
class DataLayout:
    variant: str
    major: int
    root: Path
    home: Path
    config_path: Path
    runtime_config_path: Optional[Path]
    credential_prefix: str

    @property
    def portable(self) -> bool:
        return self.variant == "portable"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def sounds_dir(self) -> Path:
        return self.home / "sounds"

    @property
    def qt_settings_dir(self) -> Path:
        return self.home / "qt-settings"

    @property
    def server_profiles_dir(self) -> Path:
        return self.home / "server_profiles"

    @property
    def history_path(self) -> Path:
        return self.data_dir / "transcript_history.db"

    @property
    def cursor_path(self) -> Path:
        return self.data_dir / "event_cursor.json"

    @property
    def observability_db(self) -> Path:
        return self.logs_dir / "observability.sqlite3"

    @property
    def directories(self) -> tuple[Path, ...]:
        return (self.home, *(self.home / name for name in SUBDIRECTORIES))

    def inventory(self) -> dict:
        """Category -> path of every persistent location (documentation/probes)."""
        return {"variant": self.variant, "major": self.major, "root": str(self.root), "home": str(self.home),
                "config": str(self.config_path), "data": str(self.data_dir), "logs": str(self.logs_dir),
                "sounds": str(self.sounds_dir), "qtSettings": str(self.qt_settings_dir),
                "serverProfiles": str(self.server_profiles_dir), "history": str(self.history_path),
                "eventCursor": str(self.cursor_path), "observability": str(self.observability_db),
                "runtimeConfigOverride": str(self.runtime_config_path) if self.runtime_config_path else None,
                "credentialPrefix": self.credential_prefix}


def read_variant(marker: Path = VARIANT_MARKER, *, frozen: Optional[bool] = None) -> str:
    """The embedded variant; a frozen build without a valid marker fails closed."""
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if not marker.is_file():
        if frozen:
            raise DataPathError("Der Build enthält keinen Variantenmarker (installed/portable).")
        return "source"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DataPathError("Der Variantenmarker ist nicht lesbar.") from exc
    variant = data.get("variant") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("schemaVersion") != 1 or variant not in MARKED_VARIANTS:
        raise DataPathError("Der Variantenmarker ist ungültig.")
    return variant


def resolve_layout(variant: str, *, executable: Optional[str] = None,
                   environ: Optional[Mapping[str, str]] = None, home: Optional[Path] = None,
                   major: Optional[int] = None) -> DataLayout:
    """Pure resolution; it creates and probes nothing (see ``initialize_data_layout``)."""
    if variant not in VARIANTS:
        raise DataPathError(f"Unbekannte Variante: {variant!r}")
    major = client_major() if major is None else major
    if type(major) is not int or major < 1:
        raise DataPathError(f"Ungültige Major-Version: {major!r}")
    environ = os.environ if environ is None else environ
    prefix = CREDENTIAL_PREFIXES[variant]
    if variant == "portable":
        exe = Path(executable if executable is not None else sys.executable)
        # absolute() + resolve(): a relative start or a foreign cwd still
        # yields the folder of the file that was actually started.
        data = Path(os.path.abspath(exe)).resolve().parent / PORTABLE_DATA_DIR
        return DataLayout(variant, major, data, data, data / "config.yaml", None, prefix)
    user_home = Path(home) if home is not None else Path.home()
    configured_root = environ.get(HOME_ENV)
    root = Path(configured_root or (user_home / ".voice-stt" / "client")).expanduser()
    major_home = root / f"v{major}"
    configured_config = environ.get(CONFIG_ENV)
    override = Path(configured_config).expanduser() if configured_config else None
    return DataLayout(variant, major, root, major_home, major_home / "config.yaml", override, prefix)


def _probe_writable(folder: Path) -> None:
    # A unique, exclusively created probe: existing files are never opened,
    # overwritten or removed, only the file this call created itself.
    created: Optional[str] = None
    try:
        handle, created = tempfile.mkstemp(prefix=".write-probe-", suffix=".tmp", dir=folder)
        try:
            os.write(handle, b"ok")
        finally:
            os.close(handle)
    finally:
        if created is not None:
            try:
                os.unlink(created)
            except OSError:
                pass


def initialize_data_layout(layout: DataLayout) -> tuple[Path, ...]:
    """Create the major home and every category folder, prove them writable.

    Idempotent: existing folders and files are never touched. Raises
    ``DataPathError`` naming the affected path; there is no fallback to any
    other (V1 or foreign) location. Returns the folders that were created.
    """
    created: list[Path] = []
    for folder in layout.directories:
        try:
            if folder.exists() and not folder.is_dir():
                raise DataPathError(f"Der Datenpfad ist kein Ordner: {folder}", folder)
            if not folder.exists():
                folder.mkdir(parents=True, exist_ok=True)
                created.append(folder)
            _probe_writable(folder)
        except DataPathError:
            raise
        except OSError as exc:
            hint = ("Bitte die EXE in einen beschreibbaren Ordner verschieben. " if layout.portable else "")
            raise DataPathError(
                f"Der Datenordner ist nicht beschreibbar oder nicht anlegbar: {folder}\n"
                f"{hint}Es wird kein anderer Speicherort verwendet.", folder) from exc
    return tuple(created)


def ensure_data_home(layout: DataLayout) -> Path:
    """Compatibility entry point: the complete initialization of ``layout``."""
    initialize_data_layout(layout)
    return layout.home


def current_layout() -> DataLayout:
    return resolve_layout(read_variant())


def runtime_layout() -> DataLayout:
    """The layout for a store opened now.

    Portable is fixed for the process (it depends only on the started EXE);
    the established layout re-reads the environment, exactly as the stores did
    before (a ``VOICESTT_CLIENT_HOME`` set after import still applies).
    """
    if LAYOUT.portable:
        return LAYOUT
    return resolve_layout(LAYOUT.variant, major=LAYOUT.major)


LAYOUT = current_layout()
