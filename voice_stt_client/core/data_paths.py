"""Single resolution of the client's persistent locations (AP-FINAL-DELIVERY).

Three distribution variants exist; only an explicit marker embedded by the
build decides between them -- never the file name, the cwd or a folder that
happens to exist:

``source``    no marker (checkout, wheel). Exactly the established layout.
``installed`` marker ``installed`` (Setup/onedir). Exactly the established
              layout too: the program folder is never a data location.
``portable``  marker ``portable`` (onefile). Everything lives in ``Data``
              beside the started executable (``sys.executable``, not the cwd
              or PyInstaller's extraction folder). No environment override,
              no ``%LOCALAPPDATA%`` legacy lookup and no fallback anywhere.

Established layout (``source``/``installed``): ``VOICESTT_CLIENT_HOME`` or
``~/.voice-stt/client``; config override ``VOICESTT_CLIENT_CONFIG``; the old
``%LOCALAPPDATA%`` locations remain read-compatible fallbacks; Qt metadata in
the native per-user registry; Credential Manager targets ``VoiceSTTClient/v2/
admin/...``. Portable uses an INI file in ``Data`` for Qt metadata and its own
Credential Manager namespace, so the two modes never share or mix secrets.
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


class DataPathError(RuntimeError):
    """The data location cannot be used; the client must stop, not fall back."""


@dataclass(frozen=True)
class DataLayout:
    variant: str
    home: Path
    config_path: Path
    legacy_config_path: Optional[Path]
    legacy_history_paths: tuple[Path, ...]
    cursor_path: Path
    qt_settings_dir: Optional[Path]
    credential_prefix: str

    @property
    def portable(self) -> bool:
        return self.variant == "portable"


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
                   environ: Optional[Mapping[str, str]] = None, home: Optional[Path] = None) -> DataLayout:
    """Pure resolution; it creates and probes nothing (see ``ensure_data_home``)."""
    if variant not in VARIANTS:
        raise DataPathError(f"Unbekannte Variante: {variant!r}")
    environ = os.environ if environ is None else environ
    prefix = CREDENTIAL_PREFIXES[variant]
    if variant == "portable":
        exe = Path(executable if executable is not None else sys.executable)
        # absolute() + resolve(): a relative start or a foreign cwd still
        # yields the folder of the file that was actually started.
        data = Path(os.path.abspath(exe)).resolve().parent / PORTABLE_DATA_DIR
        return DataLayout(variant, data, data / "config.yaml", None, (), data / "data" / "event_cursor.json",
                          data / "qt-settings", prefix)
    user_home = Path(home) if home is not None else Path.home()
    configured_home = environ.get("VOICESTT_CLIENT_HOME")
    client_home = Path(configured_home or (user_home / ".voice-stt" / "client")).expanduser()
    configured_config = environ.get("VOICESTT_CLIENT_CONFIG")
    config_path = Path(configured_config).expanduser() if configured_config else client_home / "config.yaml"
    local_app_data = environ.get("LOCALAPPDATA")
    # Unchanged historical fallback, including its package-folder form when
    # LOCALAPPDATA is unset.
    legacy_config = Path(local_app_data or PACKAGE_DIR) / "RealtimeSTT Client" / "config.yaml"
    if configured_home:
        legacy_history: tuple[Path, ...] = ()
        cursor = client_home / "data" / "event_cursor.json"
    else:
        legacy_history = ((Path(local_app_data) / "RealtimeSTT_Client" / "transcript_history.db",)
                          if local_app_data else (user_home / ".realtimestt_client" / "transcript_history.db",))
        cursor = Path(local_app_data or (user_home / "AppData" / "Local")) / "RealtimeSTT Client" / "event_cursor.json"
    return DataLayout(variant, client_home, config_path, legacy_config, legacy_history, cursor, None, prefix)


def ensure_data_home(layout: DataLayout) -> Path:
    """Create the portable ``Data`` folder and prove it writable, or stop.

    The established layout keeps its own lazy creation; only portable needs an
    up-front decision because there is deliberately no other place to go.
    """
    if not layout.portable:
        return layout.home
    created: Optional[str] = None
    try:
        layout.home.mkdir(parents=True, exist_ok=True)
        # A unique, exclusively created probe: existing files are never opened,
        # overwritten or removed, only the file this call created itself.
        handle, created = tempfile.mkstemp(prefix=".write-probe-", suffix=".tmp", dir=layout.home)
        try:
            os.write(handle, b"ok")
        finally:
            os.close(handle)
        os.unlink(created)
        created = None
    except OSError as exc:
        if created is not None:
            try:
                os.unlink(created)
            except OSError:
                pass
        raise DataPathError(
            f"Der portable Datenordner ist nicht beschreibbar: {layout.home}\n"
            "Bitte die EXE in einen beschreibbaren Ordner verschieben. Es wird kein anderer Speicherort verwendet."
        ) from exc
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
    return resolve_layout(LAYOUT.variant)


LAYOUT = current_layout()
