"""AP-04C_02A: native GUI smoke of the productive settings page.

Starts the real settings page (DSW 1.2.0 panel, AP-04B sound editor, LEFX
3.0.5 LED configurator) against the real client settings services
(SettingsUISession / SettingsService / V2ControlService / V2SettingsBridge)
on deterministic fakes at the domain boundaries only: socket + HTTP of the
server (``tests.test_v2_settings_ui.runtime``), the credential vault and the
host port (in-memory AppConfig copy of the packaged defaults, recorded
device/history/diagnostics actions). No production server, no real
credential store, no hotkeys, no hardware, no user configuration.

Usage (from the repository root, project venv)::

    .venv\\Scripts\\python scripts\\settings_integration_smoke.py --interactive
    .venv\\Scripts\\python scripts\\settings_integration_smoke.py --screenshots <folder>

``--screenshots`` walks both areas (Client/Server, AP-FINAL-CONNECTION-R03) with representative sub tabs and
states (locked/unlocked admin, draft, pending, error, sound and LED
embedding), saves PNGs plus ``smoke_summary.json`` and exits 0 only when
every step succeeded.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SECRET = "smoke-synthetic-admin-key"


def build(app):
    from types import SimpleNamespace
    from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH
    from voice_stt_client.ui.settings_v2 import create_settings_page
    from tests.test_settings_integration_support import CoreLoop, FakeHost, accept_decision

    core = CoreLoop()
    host = FakeHost(AppConfig._load_single(DEFAULT_CONFIG_PATH), core=core)
    host.history_entries = [
        SimpleNamespace(id="h1", timestamp="2026-11-27 09:14", text="Synthetischer Verlaufseintrag eins",
                        attempts=(SimpleNamespace(status="inserted"),)),
        SimpleNamespace(id="h2", timestamp="2026-11-27 09:20", text="Synthetischer Verlaufseintrag zwei",
                        attempts=()),
    ]
    page = create_settings_page(host, decision_provider=accept_decision(), confirm=lambda text: True)
    page.setWindowTitle("Voice STT – Einstellungen (AP-04C_02A Smoke, Fakes)")
    page.resize(1280, 880)
    page.show()
    page.activate()
    return core, host, page


def pump(app, condition=None, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition is not None and condition():
            app.processEvents()
            return True
        time.sleep(0.005)
    return condition is None


def run_screenshots(app, folder: Path) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    core, host, page = build(app)
    session = page.session
    summary: dict = {"steps": [], "ok": True}

    def step(name, ok, **facts):
        summary["steps"].append(dict(name=name, ok=bool(ok), **facts))
        if not ok:
            summary["ok"] = False
        print(("OK  " if ok else "FAIL"), name, facts or "")

    def shot(index, name, target, note=""):
        navigated = page.navigate_to(target)
        pump(app, timeout=0.35)
        path = folder / f"{index:02d}_{name}.png"
        saved = page.grab().save(str(path))
        step(f"screenshot {path.name}", navigated and saved, target=target, note=note)

    def state(element_id):
        current = session.state(element_id)
        return dict(status=current.status.name, message=current.message[:120])

    def submit():
        report = page.apply()
        pump(app, lambda: report.finished, timeout=15)
        return report

    try:
        step("lease loaded", pump(app, lambda: page.lease.view is not None and page.coordinator.idle, 15))
        pump(app, timeout=0.3)

        # 1 Verbindung: draft of a new target (explicit apply only, nothing sent).
        session.edit("connection.target", {"address": "wss://staging.example.test", "endpoint": "/ws/v2"})
        shot(1, "verbindung_entwurf", "tab.connection", "Entwurf eines neuen Ziels, nur expliziter Apply")
        step("connection draft", state("connection.target")["status"] == "MODIFIED", **state("connection.target"))
        session.discard("connection.target")

        # 2 Allgemein: hotkey draft + duplicate hotkey error.
        primary = session.state("control.primary_key").display
        session.edit("control.secondary_key", primary)
        report = submit()
        shot(2, "hotkeys_fehler", "tab.hotkeys", "doppelt belegter Hotkey abgelehnt")
        step("duplicate hotkey rejected", not report.ok and not core.saved, summary=report.summary())
        session.discard_all()

        # 3/4 Session: applied wish (seconds <-> exact ms) and wake word tab.
        session.edit("session.activation.followupTimeoutMs", 5.7)
        report = submit()
        step("session wish saved as exact ms", report.ok and core.saved
             and core.saved[-1]["desired_settings"]["activation.followupTimeoutMs"] == 5700, summary=report.summary())
        session.edit("session.activation.initialSpeechTimeoutMs", 20.0)
        shot(3, "session_diktatsteuerung", "session.timing", "übernommen + offener Entwurf")
        session.discard_all()
        shot(4, "session_wakeword", "session.wake", "Katalogauswahl, Laufzeitpausen nur lesbar")

        # 5 Geräte & Audio.
        shot(5, "geraete_audio", "tab.audio", "dynamische Geräteliste, Mikrofontest, LED-Gerät")

        # 6 Erscheinungsbild: local apply error (host refuses) -> visible error.
        host.apply_mode = "fail"
        session.edit("local.v2_overlay.appearance.panel_opacity", 0.55)
        report = submit()
        shot(6, "erscheinungsbild_fehler", "tab.appearance", "lokale Übernahme fehlgeschlagen, Entwurf bleibt")
        step("local apply failure not applied", report.results["local.v2_overlay.appearance.panel_opacity"].status.name == "REJECTED"
             and host.config.v2_overlay.appearance["panel_opacity"] != 0.55, **state("local.v2_overlay.appearance.panel_opacity"))
        host.apply_mode = "ok"
        session.discard_all()

        # 7/8 Feedback: sound embedding (draft) and LED embedding (LEFX).
        projection = json.loads(session.state("feedback.event_sounds").display)
        event_id = next(key for key, value in projection.items() if value is not None)
        projection[event_id] = dict(projection[event_id], volume=0.4)
        session.edit("feedback.event_sounds", json.dumps(projection, sort_keys=True))
        shot(7, "feedback_akustisch", "feedback.sound", "AP-04B Cue-Auswahl + Ereignistabelle, Entwurf")
        session.discard_all()
        shot(8, "feedback_visuell", "feedback.visual", "LEFX 3.0.5 LedFeedbackConfigurator eingebettet")
        step("lefx configurator embedded", page._lefx_catalogue is not None or page._custom_configurator is not None)

        # 9 Verlauf.
        page.history.refresh_history()
        pump(app, lambda: page.history.history_entries, 3)
        shot(9, "verlauf", "tab.history", "bestehender Verlauf über Hostport")

        # 10 Logging & Diagnose: APP_RESTART value -> pending until restart.
        current = session.state("local.logging.observability.store_enabled").display
        session.edit("local.logging.observability.store_enabled", not current)
        report = submit()
        shot(10, "diagnose_pending", "tab.diagnostics", "Neustart-Policy: angenommen, noch nicht wirksam")
        step("restart policy pending", report.results["local.logging.observability.store_enabled"].status.name
             == "PENDING", **state("local.logging.observability.store_enabled"))

        # 11/12/13 Administration: locked, unlocked, later facets.
        shot(11, "admin_gesperrt", "tab.admin", "gemeinsame Admin-Freigabe gesperrt")
        step("admin locked", not page.admin_granted())
        session.authenticate("admin.protected", {"key": SECRET})
        pump(app, page.admin_granted, 10)
        step("admin unlocked after confirmed verify", page.admin_granted())
        session.edit("admin.activation.followupTimeoutMs", 3.5)
        shot(12, "admin_entsperrt_entwurf", "admin.timing", "entsperrt, Serverdefault-Entwurf")
        session.discard_all()
        shot(13, "admin_spaeter", "admin.later", "noch freizugebende Facetten ehrlich gekennzeichnet")

        # 14-17 AP-FINAL-CONNECTION-R03: source, fallback toggle, server profile, sounds folder.
        source = str(session.state("info.config_source").display)
        step("configuration source shown", "Adresse aus:" in source, text=source[:160])
        session.edit("local.server.connection_fallback", True)
        report = submit()
        shot(14, "r03_verbindung_quelle_fallback", "connection.behavior", "Konfigurationsquelle, Fallback-Schalter")
        step("fallback toggle applied locally", report.ok and host.config.server.connection_fallback is True,
             summary=report.summary())
        shot(15, "r03_sitzung_serverprofil", "session.trigger", "aktives Serverprofil, serverseitige Trigger")
        step("server profile identified", "Server:" in str(session.state("info.profile_status").display),
             text=str(session.state("info.profile_status").display)[:160])
        from unittest import mock
        opened = []
        with mock.patch("PySide6.QtGui.QDesktopServices.openUrl",
                        side_effect=lambda url: opened.append(url.toLocalFile()) or True):
            started = session.trigger("action.open_sounds_folder")
            pump(app, lambda: not session.action_state("action.open_sounds_folder").busy, 5)
        shot(16, "r03_feedback_soundordner", "feedback.sound.cues", "Soundordner öffnen, eigene Sounds")
        step("sounds folder opened", started and len(opened) == 1, folder=opened[:1])
        shot(17, "r03_bereiche_client", "tab.connection", "Hauptbereiche Client / Server")

        texts = [repr(session.values()), repr(page.lease.view), repr(core.http.calls)]
        step("no secret in state", all(SECRET not in text for text in texts))
    finally:
        page.shutdown()
        pump(app, timeout=0.1)
        core.close()
    (folder / "smoke_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("SMOKE", "OK" if summary["ok"] else "FAILED", len(summary["steps"]), "steps")
    return 0 if summary["ok"] else 1


def run_interactive(app) -> int:
    core, host, page = build(app)
    print("Einstellungsseite läuft mit Fakes an den fachlichen Grenzen. Admin-Key: beliebiger Text "
          "(Fake-Server prüft nur die Form). Fenster schließen beendet.")
    page.closed.connect(app.quit)
    try:
        return app.exec()
    finally:
        if not page.closed:
            page.shutdown()
        core.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--interactive", action="store_true")
    group.add_argument("--screenshots", type=Path)
    args = parser.parse_args(argv)
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv[:1])
    if args.screenshots is not None:
        return run_screenshots(app, args.screenshots)
    return run_interactive(app)


if __name__ == "__main__":
    sys.exit(main())
