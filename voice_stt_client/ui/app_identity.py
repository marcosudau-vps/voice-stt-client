"""Static application identity for Qt: icon and per-variant settings storage."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtGui import QIcon

from voice_stt_client.core.data_paths import LAYOUT, DataLayout
from voice_stt_client.core.feedback_sound_editing import package_resource_root

ICON_RELATIVE = Path("assets") / "icons" / "VoiceSTT.ico"


def application_icon_path() -> Path:
    return package_resource_root() / ICON_RELATIVE


def application_icon() -> QIcon:
    """The released chrome-microphone icon (all ten embedded sizes)."""
    path = application_icon_path()
    icon = QIcon(str(path))
    if icon.isNull():
        raise RuntimeError(f"Application icon missing: {path}")
    return icon


def configure_qt_settings_storage(layout: DataLayout = LAYOUT) -> None:
    """Qt metadata (window geometry, log view, credential flags) is INI in the
    ``qt-settings`` category folder of the major home for every variant
    (AP-FINAL-CONNECTION-R03); the registry is no longer used."""
    layout.qt_settings_dir.mkdir(parents=True, exist_ok=True)
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(layout.qt_settings_dir))
