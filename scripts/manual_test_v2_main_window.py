r"""Native Windows Qt demo and screenshot probe with no real runtime or devices.

Run from the repository root:
    .\venv\Scripts\python.exe -m scripts.manual_test_v2_main_window
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

from PySide6.QtCore import QSettings, Qt, QTimer, qVersion
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QToolButton

from tests.test_obs050_ui import FakeManager, FakeService, view as log_record
from tests.test_v2_final_overlay import PreferenceBridge
from tests.test_ui_application import FakeBridge, FakeGuard, FakeHotkeyBackend, FakeLedFeedback
from tests.test_v2_main_window import ENDPOINT, demo_runtime
from voice_stt_client.core.activation_mirror import ActivationView, FinalResult, InputView, SegmentView
from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.protocol_v2 import InputPhase
from voice_stt_client.core.version import __commit__
from voice_stt_client.ui.main_window import MainPage, PAGE_LABELS
from voice_stt_client.ui.overview_page import BuildInformationDialog, DARK_TONES, LIGHT_TONES
from voice_stt_client.ui.settings_v2.editors import EventSoundsEditor, LefxRulesEditor
from voice_stt_client.ui.v2_application import V2DesktopApplication


SCENES = ("idle", "aufnahme", "reconnect", "fehler", "logs", "einstellungen")


def set_theme(app, theme):
    palette = app.style().standardPalette()
    dark = theme == "dark"
    for role, light_color, dark_color in (
        ("Window", "#f3f5f8", "#141d2b"), ("WindowText", "#172738", "#e9f1fb"),
        ("Base", "#ffffff", "#192637"), ("AlternateBase", "#edf2f8", "#22344b"),
        ("Text", "#172738", "#e9f1fb"), ("Button", "#f3f5f8", "#233449"),
        ("ButtonText", "#172738", "#e9f1fb"), ("Highlight", "#2468a5", "#478aca"),
        ("HighlightedText", "#ffffff", "#ffffff"), ("ToolTipBase", "#f7fafc", "#253650"),
        ("ToolTipText", "#172738", "#edf3fc"), ("Link", "#2468a5", "#9bccff"),
        ("PlaceholderText", "#425770", "#b6c5d5"), ("Light", "#ffffff", "#435871"),
        ("Midlight", "#e3e9f0", "#31485f"), ("Mid", "#c6d1dd", "#2c3c51"),
        ("Dark", "#9dafc6", "#141d2b"), ("Shadow", "#879db7", "#101a29"),
    ):
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(dark_color if dark else light_color))
    app.setPalette(palette)


def luminance(color):
    rgb = (QColor(color).redF(), QColor(color).greenF(), QColor(color).blueF())
    linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4 for value in rgb]
    return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722), strict=True))


def contrast(foreground, background):
    high, low = sorted((luminance(foreground), luminance(background)), reverse=True)
    return round((high + .05) / (low + .05), 2)


def wait(app, predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("Qt-Zustand nicht innerhalb der Probe erreicht")


def stage(desktop, bridge, scene, generation):
    ready = demo_runtime(generation=generation, session=f"demo-{generation}", selected=("jarvis", "computer"))
    if scene in ("reconnect", "fehler"):
        ready = replace(ready, transport="backoff" if scene == "reconnect" else "blocked",
                        reason="network_lost" if scene == "reconnect" else "tls_verification_failed",
                        ready=False, session_id=None)
    if scene == "aufnahme":
        ready = demo_runtime(InputPhase.SEGMENT_ACTIVE, generation=generation, session=f"demo-{generation}")
    bridge.snapshot_changed.emit(ready)
    if scene == "logs":
        desktop.tray.logs_action.trigger()
    elif scene == "einstellungen":
        desktop.tray.settings_action.trigger()
    else:
        desktop.open_action.trigger()
    return ready


def make_desktop(app, folder, *, overlay=False, theme=None):
    config = AppConfig()
    config.server.url = ENDPOINT
    config.hotkey.toggle_key = "Ctrl+F8"
    config._config_source_path = Path(folder) / "demo.yaml"
    if theme is not None:
        config.v2_overlay.appearance["theme"] = theme
    messages = (
        ("INFO", "client.app.started", "Demo-Client gestartet"),
        ("INFO", "client.stt_transport.connected", "Synthetische Sitzung zugelassen"),
        ("INFO", "server.input.idle", "Manueller Start und Wake Word bereit"),
        ("INFO", "server.recording.started", "Demo-Aufnahme geöffnet"),
        ("WARNING", "client.stt_transport.disconnected", "Unterbrechung im Demo-Szenario"),
        ("INFO", "client.stt_transport.connected", "Demo-Sitzung wieder verbunden"),
    )
    service = FakeService([log_record(index, level=level, type=event, message=text,
                                     session_id="demo-session", details={"Beispiel": text})
                           for index, (level, event, text) in enumerate(messages, 1)])
    service.raw = {"profile": "synthetic", "type": "dummy.diagnostic"}
    bridge = PreferenceBridge() if overlay else FakeBridge()
    backend, guard = FakeHotkeyBackend(), FakeGuard()
    settings = QSettings(str(Path(folder) / "dummy.ini"), QSettings.Format.IniFormat)
    with patch("voice_stt_client.ui.logs.log_page.QSettings", return_value=settings):
        desktop = V2DesktopApplication(app, config, guard, bridge=bridge, hotkey_backend=backend,
                                       led_feedback=FakeLedFeedback(), observability_manager=FakeManager(service))
    return desktop, bridge, service, backend, guard


def demo_overlay_transcript(desktop, bridge, view):
    activation_id = view.mirror.input.activation_id
    if activation_id is None:
        return
    segment = SegmentView(activation_id, "demo-segment", 1, preview="So erscheint der erste Zwischentext.")
    activation = ActivationView(activation_id, 1)
    mirror = replace(view.mirror, activations={activation_id: activation},
                     segments={segment.segment_id: segment})
    bridge.snapshot_changed.emit(replace(view, mirror=mirror, publication=1))

    def revise():
        revised = replace(segment, preview="So erscheint der erste Zwischentext im Voice STT Client.")
        bridge.snapshot_changed.emit(replace(view, mirror=replace(mirror, segments={segment.segment_id: revised}),
                                             publication=2))

    def complete():
        final = FinalResult(view.session_id, activation_id, segment.segment_id, 1,
                            "So erscheint das bestätigte Transkript im Voice STT Client.", "demo-final", 3)
        finished = replace(activation, input_closed=True, status="completed", accepted_count=1, terminal_count=1)
        completed = replace(mirror, input=InputView(), activations={activation_id: finished},
                            segments={segment.segment_id: replace(segment, status="completed", preview=None)})
        bridge.snapshot_changed.emit(replace(view, mirror=completed, publication=3, confirmed_finals=(final,)))

    QTimer.singleShot(1200, desktop, revise)
    QTimer.singleShot(3200, desktop, complete)


def capture(app, desktop, bridge, service, folder, theme):
    folder.mkdir(parents=True, exist_ok=True)
    window, overview, logs = desktop.main_window, desktop.overview_page, desktop.log_page
    result = {}

    def save(widget, name):
        app.processEvents()
        pixmap = widget.grab()
        assert pixmap.save(str(folder / f"{name}.png"))
        result[name] = {"width_px": pixmap.width(), "height_px": pixmap.height()}

    expected = {
        "idle": ("Verbunden", "Leerlauf"),
        "aufnahme": ("Verbunden", "Aufnahme läuft"),
        "reconnect": ("Wiederverbindung läuft", "Nicht bereit"),
        "fehler": ("Verbindungsfehler", "Nicht bereit"),
    }
    size = app.primaryScreen().availableGeometry().size()
    window.resize(min(size.width() - 28, 1030), min(size.height() - 56, 655))
    for generation, scene in enumerate(SCENES, 1):
        stage(desktop, bridge, scene, generation)
        if scene in expected:
            wait(app, lambda: (overview.connection.title.text(), overview.dictation.title.text()) == expected[scene])
        elif scene == "logs":
            assert window.current_page == MainPage.LOGS
            wait(app, lambda: logs.model.rowCount() >= 6)
            logs.table.setCurrentIndex(logs.model.index(0, 0))
            wait(app, lambda: bool(service.raw_calls))
            app.processEvents()
        else:
            assert window.current_page == MainPage.SETTINGS
            assert desktop.settings_page.isVisible()
        save(window, scene)
        if scene == "idle":
            card_image = overview.connection.grab().toImage()
            measured = card_image.pixelColor(card_image.width() - 12, card_image.height() // 2).name()
            assert measured == ("#19283a" if theme == "dark" else "#ffffff"), measured
            result["rendered_card_background"] = measured
    desktop.show_main_window()
    overview.info_button.click()
    dialog = overview.findChild(BuildInformationDialog)
    assert dialog.isVisible()
    save(dialog, "build-informationen")
    dialog.accept()

    window.resize(window.minimumSize())
    for page_id in MainPage:
        window.open_page(page_id)
        app.processEvents()
        assert window.size() == window.minimumSize()
        navigation = window._tabs
        assert [navigation.tabText(i) for i in range(navigation.count())] == list(PAGE_LABELS.values())
        assert all(navigation.rect().contains(navigation.tabRect(i)) for i in range(navigation.count()))
        assert not any(button.isVisible() for button in navigation.findChildren(QToolButton))
        save(window, f"minimum-{page_id}")
    desktop.show_logs()
    wait(app, lambda: logs.model.rowCount() >= 6)
    logs.table.setCurrentIndex(logs.model.index(0, 0))
    assert logs.table.height() >= 105 and logs.detail.height() >= 210 and logs.detail.width() >= 240
    save(window, "minimum-logs")

    q = len(service.queries)
    window.close()
    assert not window.isVisible()
    assert not logs._live_timer.isActive() and not logs._health_timer.isActive()
    desktop.tray.tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
    assert window.isVisible() and window.current_page == MainPage.OVERVIEW
    assert len(service.queries) == q
    desktop.tray.settings_action.trigger()
    page = desktop.settings_page
    assert page.isVisible()
    window.resize(min(size.width() - 28, 1030), min(size.height() - 56, 655))
    for key, name, cls in (("feedback.event_sounds", "feedback-akustisch", EventSoundsEditor),
                           ("feedback.led_rules", "feedback-visuell", LefxRulesEditor)):
        assert page.navigate_to(key)
        wait(app, lambda: any(w.isVisible() for w in page.findChildren(cls)))
        save(window, name)
    page.logs_requested.emit()
    assert window.current_page == MainPage.LOGS and desktop.log_window is None
    assert desktop.settings_dialog is None
    result["windowDevicePixelRatio"] = window.devicePixelRatio()
    result["logicalDpi"] = window.logicalDpiX()

    dark = theme == "dark"
    colors = DARK_TONES if dark else LIGHT_TONES
    ratios = {str(tone): contrast(color, "#19283a" if dark else "#ffffff") for tone, color in colors.items()}
    for severity in ("warning", "error"):
        ratios[f"{severity}_on_surface"] = contrast(colors[severity], "#101a29" if dark else "#edf2f8")
    ratios["foreground_on_surface"] = contrast("#eef4ff" if dark else "#182940", "#101a29" if dark else "#edf2f8")
    ratios["foreground_on_card"] = contrast("#eef4ff" if dark else "#182940", "#19283a" if dark else "#ffffff")
    ratios["caption_on_card"] = contrast("#bdcce0" if dark else "#3d536e", "#19283a" if dark else "#ffffff")
    assert min(ratios.values()) >= 4.5
    result.update(minimum_log_detail=[logs.detail.width(), logs.detail.height()], contrast=ratios)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", choices=("light", "dark"), help="Palette override for visual tests")
    parser.add_argument("--state", choices=SCENES, default="idle")
    parser.add_argument("--overlay", action="store_true", help="Show the V2 overlay with simulated input")
    parser.add_argument("--screenshots", type=Path, help="Take all screenshots and exit")
    args = parser.parse_args()
    app = QApplication(["voice-stt-client-demo", "-platform", "windows"])
    app.setApplicationName("Voice STT Client AP-04C Demo")
    app.setOrganizationName("Voice STT Demo")
    if args.theme is not None:
        app.setStyle("Fusion")
        set_theme(app, args.theme)
    effective = "dark" if app.palette().color(QPalette.ColorRole.Window).lightness() < 128 else "light"
    scheme = app.styleHints().colorScheme()
    if args.theme is None and scheme is not Qt.ColorScheme.Unknown:
        assert effective == ("dark" if scheme == Qt.ColorScheme.Dark else "light")
    with TemporaryDirectory(prefix="voice-stt-ap04c-dummy-") as folder:
        desktop, bridge, service, backend, guard = make_desktop(app, folder, overlay=args.overlay, theme=args.theme)
        try:
            if args.screenshots is None:
                desktop.main_window.closed.connect(app.quit)
                view = stage(desktop, bridge, args.state, 1)
                if args.overlay:
                    desktop.overlay.start()
                    demo_overlay_transcript(desktop, bridge, view)
                return app.exec()
            assert app.platformName() == "windows"
            result = capture(app, desktop, bridge, service, args.screenshots, effective)
        finally:
            desktop.shutdown()
        assert not desktop.main_window.isVisible() and guard.released == 1
        assert not backend.registered and "start" not in bridge.calls
        result.update(platform=app.platformName(), qt=qVersion(), theme=effective, themeOverride=args.theme,
                      systemColorScheme=scheme.name, head=__commit__)
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
