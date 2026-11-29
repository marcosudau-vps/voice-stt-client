"""Hidden qualification probe: where does this exact build keep its data?

``--verify-data-layout --verification-output OUT [--verification-write]``
resolves the layout exactly like a normal start (marker, Data folder check,
layered configuration) and reports every persistent location. With
``--verification-write`` it also writes one recognisable value per store
(user configuration, history; Qt settings only as portable INI) so a later start, a replaced or
moved EXE can prove that the data persisted. It never starts the tray, the
network, hotkeys or LED output, and it never shows a dialog.
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

EXIT_DATA_PATH_ERROR = 8
PROBE_OPACITY = 0.37
PROBE_SESSION = "data-layout-probe"
PROBE_TEXT = "Persistenzprobe der Windows-Auslieferung"
PROBE_SETTING = "qualification/dataLayoutProbe"


def _write(output: Path | None, result: dict) -> None:
    if output is not None:
        Path(output).write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_data_layout_probe(output: Path | None, *, write: bool = False) -> int:
    from voice_stt_client.core import data_paths
    layout = data_paths.LAYOUT
    result = dict(result="FAIL", variant=layout.variant, executable=str(Path(sys.executable).resolve()),
                  cwd=str(Path.cwd()), dataHome=str(layout.home), credentialPrefix=layout.credential_prefix)
    try:
        data_paths.ensure_data_home(layout)
    except data_paths.DataPathError as exc:
        result.update(result="DATA_PATH_ERROR", error=str(exc), dataHomeExists=layout.home.exists())
        _write(output, result)
        return EXIT_DATA_PATH_ERROR

    from voice_stt_client.core.config import AppConfig, DEFAULT_USER_CONFIG_PATH
    from voice_stt_client.core.event_cursor_store import EventCursorStore
    from voice_stt_client.core.history import TranscriptHistoryManager
    from voice_stt_client.core.observability.manager import DEFAULT_DB_PATH
    from voice_stt_client.ui.led_feedback import default_state_file
    from PySide6.QtCore import QCoreApplication, QSettings
    from voice_stt_client.ui.app_identity import configure_qt_settings_storage

    config = AppConfig.load()
    # The probe entry is short; a private copy of the history settings stores it
    # anyway. The user's history settings themselves are never changed.
    history_settings = copy.deepcopy(config.history)
    history_settings.persistent.store_all = True
    history = TranscriptHistoryManager(history_settings)
    application = QCoreApplication.instance() or QCoreApplication([])
    application.setOrganizationName("MarcoSudau")
    application.setApplicationName("RealtimeSTT Client")
    configure_qt_settings_storage(layout)
    settings = QSettings()
    if write:
        config.overlay.opacity = PROBE_OPACITY
        config.save_user()
        history.add_entry(PROBE_SESSION, len(history.get_persistent_entries()) + 1,
                          PROBE_TEXT + " " + layout.variant)
        if layout.qt_settings_dir is not None:
            # Only the portable INI in Data; the registry of a real Windows
            # profile is never written by a qualification probe.
            settings.setValue(PROBE_SETTING, layout.variant)
            settings.sync()
    reloaded = AppConfig.load()
    entries = [entry for entry in TranscriptHistoryManager(reloaded.history).get_persistent_entries()
               if entry.text.startswith(PROBE_TEXT)]
    result.update(
        result="PASS",
        configPath=str(DEFAULT_USER_CONFIG_PATH), configExists=DEFAULT_USER_CONFIG_PATH.is_file(),
        configSource=str(getattr(reloaded, "_config_source_path", "")), overlayOpacity=reloaded.overlay.opacity,
        historyDb=str(history.db_path), historyProbeEntries=len(entries),
        cursorPath=str(EventCursorStore().path), logDir=str(reloaded.logging.log_dir),
        observabilityDb=str(DEFAULT_DB_PATH), lefxState=str(default_state_file()),
        qtSettings=settings.fileName(), qtSettingsFormat=settings.format().name,
        qtProbeValue=settings.value(PROBE_SETTING), wrote=write,
        environmentOverrides=sorted(name for name in ("VOICESTT_CLIENT_HOME", "VOICESTT_CLIENT_CONFIG")
                                    if os.environ.get(name)))
    _write(output, result)
    return 0
