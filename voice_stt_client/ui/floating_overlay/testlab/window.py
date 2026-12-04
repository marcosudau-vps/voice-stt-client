"""Test lab main window. Uses ONLY the public overlay API on the real component."""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPlainTextEdit, QPushButton,
                               QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget)

from .. import (EFFECTS, FIELD_SPECS, InvalidAppearanceError, InvalidConfigError, MenuAction, MenuSeparator,
                MenuSubmenu, OverlayAppearance, OverlayConfig, create_overlay)
from .._version import __version__
from .presets import DEMO_STATES, STATES_BY_KEY
from .simulator import SCENARIOS, TranscriptSimulator

DEMO_MENU = (
    MenuAction("host.main_window", "Hauptfenster öffnen"),
    MenuAction("host.settings", "Einstellungen…"),
    MenuAction("host.logs", "Logs anzeigen"),
    MenuSeparator(),
    MenuSubmenu("Modus", (MenuAction("host.mode_ww", "Wake Word + Hotkey", checkable=True, checked=True),
                          MenuAction("host.mode_hk", "Nur Hotkey", checkable=True))),
    MenuAction("host.mute", "Stummschalten", checkable=True),
    MenuSeparator(),
    MenuAction("host.quit", "Beenden"),
)


class TestLabWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Floating Overlay Widget – Testlabor " + __version__)
        self.resize(1380, 900)
        self._target_procs: list[subprocess.Popen] = []
        self._muted = False
        self._mode = "ww"
        self.overlay = create_overlay(OverlayConfig(), appearance=STATES_BY_KEY["ww_ready"].appearance,
                                      menu=DEMO_MENU)
        self.sim = TranscriptSimulator(self.overlay, self)
        self.sim.stateRequested.connect(self.apply_state)
        self.sim.log.connect(self.log)
        self._wire_signals()

        controls = QWidget()
        col = QVBoxLayout(controls)
        col.addWidget(self._states_box())
        col.addWidget(self._lifecycle_box())
        col.addWidget(self._simulation_box())
        col.addWidget(self._focus_box())
        col.addWidget(self._appearance_box())
        col.addStretch(1)
        left = QScrollArea()
        left.setWidget(controls)
        left.setWidgetResizable(True)

        cfg_scroll = QScrollArea()
        cfg_scroll.setWidget(self._config_box())
        cfg_scroll.setWidgetResizable(True)

        right = QWidget()
        rcol = QVBoxLayout(right)
        rcol.addWidget(cfg_scroll, 3)
        self.diag = QLabel()
        self.diag.setWordWrap(True)
        self.diag.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rcol.addWidget(self.diag)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(400)
        rcol.addWidget(self.log_view, 2)

        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([700, 680])
        self.setCentralWidget(split)

        # local (application) shortcuts only – the component registers no global hotkeys
        for seq, fn in (("Ctrl+Alt+V", self.overlay.toggle_visibility), ("Ctrl+Alt+E", self.overlay.toggle_expanded),
                        ("Ctrl+Alt+I", self._toggle_interaction)):
            QShortcut(QKeySequence(seq), self, activated=fn)

        self._diag_timer = QTimer(self)
        self._diag_timer.timeout.connect(self.refresh_diag)
        self._diag_timer.start(1000)
        self.overlay.show()
        self.refresh_diag()
        self.log("Testlabor gestartet – Overlay sichtbar. Lokale Kürzel: Strg+Alt+V/E/I (nur im Testlabor).")

    # ------------------------------------------------------------ helpers
    def log(self, text: str) -> None:
        self.log_view.appendPlainText(f"{datetime.now():%H:%M:%S}  {text}")

    def refresh_diag(self) -> None:
        d = self.overlay.diagnostics()
        self.diag.setText("Diagnose: " + ", ".join(f"{k}={v}" for k, v in d.items())
                          + f" | Position {self.overlay.position().x()},{self.overlay.position().y()}")

    def _wire_signals(self) -> None:
        ov = self.overlay
        ov.actionTriggered.connect(self._on_host_action)
        ov.positionChanged.connect(lambda p: self.log(f"positionChanged → {p.x()}, {p.y()} (Host würde speichern)"))
        ov.circleClicked.connect(lambda: self.log("circleClicked"))
        ov.visibilityChanged.connect(lambda v: self.log(f"visibilityChanged → {v}"))
        ov.expandedChanged.connect(lambda e: self.log(f"expandedChanged → {e} ({ov.open_reason()})"))
        ov.interactionChanged.connect(lambda i: self.log(f"interactionChanged → {i}"))

    def _on_host_action(self, action_id: str) -> None:
        self.log(f"actionTriggered → {action_id} (simulierte Hostaktion)")
        if action_id == "host.main_window":
            self.showNormal()
            self.raise_()
        elif action_id == "host.settings":
            self.log("Host würde den Einstellungsdialog öffnen (nicht Teil der Komponente).")
        elif action_id == "host.logs":
            self.log("Host würde das Log öffnen.")
        elif action_id == "host.quit":
            self.log("Host würde jetzt beenden (im Testlabor nur simuliert).")
        elif action_id in ("host.mode_ww", "host.mode_hk"):
            self._mode = "ww" if action_id == "host.mode_ww" else "hk"
            self.sim.mode = self._mode
            self._update_menu()
            self.apply_state(f"{self._mode}_ready")
        elif action_id == "host.mute":
            self._muted = not self._muted
            self._update_menu()
            self.apply_state("muted" if self._muted else f"{self._mode}_ready")

    def _update_menu(self) -> None:
        ww = self._mode == "ww"
        self.overlay.set_menu((
            DEMO_MENU[0], DEMO_MENU[1], DEMO_MENU[2], MenuSeparator(),
            MenuSubmenu("Modus", (MenuAction("host.mode_ww", "Wake Word + Hotkey", checkable=True, checked=ww),
                                  MenuAction("host.mode_hk", "Nur Hotkey", checkable=True, checked=not ww))),
            MenuAction("host.mute", "Stummschalten", checkable=True, checked=self._muted),
            MenuSeparator(), DEMO_MENU[-1]))

    def apply_state(self, key: str) -> None:
        st = STATES_BY_KEY.get(key)
        if st is None:
            return
        if self._muted and key != "muted":
            return  # priority in the simulated host: deliberately disabled wins over dictation phases
        changed = self.overlay.set_appearance(st.appearance)
        if changed:
            self.log(f"Zustand: {st.label}")

    def _toggle_interaction(self) -> None:
        if self.overlay.is_interactive():
            self.overlay.exit_interaction()
        else:
            self.overlay.enter_interaction()

    # ------------------------------------------------------------- boxes
    def _states_box(self) -> QGroupBox:
        box = QGroupBox("Demo-Zustände (Host-Presets, außerhalb der Komponente)")
        grid = QGridLayout(box)
        groups = {}
        for st in DEMO_STATES:
            groups.setdefault(st.group, []).append(st)
        for col, (group, states) in enumerate(groups.items()):
            grid.addWidget(QLabel(f"<b>{group}</b>"), 0, col)
            for row, st in enumerate(states, start=1):
                b = QPushButton(st.label.replace("Wake Word: ", "").replace("Hotkey: ", ""))
                b.setToolTip(f"{st.label}\n{st.appearance}")
                b.clicked.connect(lambda _=False, k=st.key: self._manual_state(k))
                grid.addWidget(b, row, col)
        rec = QPushButton("Recovery-Szenario: Reconnect → bestätigt bereit")
        rec.clicked.connect(self._recovery)
        grid.addWidget(rec, 8, 0, 1, 3)
        return box

    def _manual_state(self, key: str) -> None:
        if key == "muted":
            self._muted = True
        elif self._muted:
            self._muted = False
        self._update_menu()
        self.apply_state(key)

    def _recovery(self) -> None:
        self._muted = False
        self.apply_state("not_ready")
        self.log("Simuliert: Verbindung verloren, Self-Healing läuft …")
        QTimer.singleShot(2500, self, lambda: (self.apply_state(f"{self._mode}_confirmed"),
                                               self.log("Host bestätigt Betriebsbereitschaft → positive Rückmeldung")))
        QTimer.singleShot(5000, self, lambda: self.apply_state(f"{self._mode}_ready"))

    def _lifecycle_box(self) -> QGroupBox:
        box = QGroupBox("Sichtbarkeit · Ausklappen · Interaktion (öffentliche API)")
        grid = QGridLayout(box)
        ov = self.overlay
        buttons = [("show()", ov.show), ("hide()", ov.hide), ("toggle_visibility()", ov.toggle_visibility),
                   ("expand()", ov.expand), ("collapse()", ov.collapse), ("toggle_expanded()", ov.toggle_expanded),
                   ("enter_interaction()", ov.enter_interaction), ("exit_interaction()", ov.exit_interaction),
                   ("clear_transcript()", ov.clear_transcript)]
        for i, (label, fn) in enumerate(buttons):
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, f=fn: f())
            grid.addWidget(b, i // 3, i % 3)
        pos = QPushButton("Position: Mitte Hauptmonitor")
        pos.clicked.connect(self._center_overlay)
        grid.addWidget(pos, 3, 0)
        bad = QPushButton("Ungültige Position (-99999, 99999)")
        bad.clicked.connect(lambda: self.log(f"set_position → {self.overlay.set_position(QPoint(-99999, 99999))}"))
        grid.addWidget(bad, 3, 1)
        edge = QPushButton("Position: rechter Rand (Ausweichen)")
        edge.clicked.connect(self._right_edge)
        grid.addWidget(edge, 3, 2)
        return box

    def _center_overlay(self) -> None:
        g = self.screen().availableGeometry()
        self.overlay.set_position(g.center())

    def _right_edge(self) -> None:
        g = self.screen().availableGeometry()
        self.overlay.set_position(QPoint(g.right() - 60, g.center().y()))
        self.overlay.expand()

    def _simulation_box(self) -> QGroupBox:
        box = QGroupBox("Simulierte Live-Transkription")
        form = QFormLayout(box)
        self.scenario = QComboBox()
        self.scenario.addItems(list(SCENARIOS))
        form.addRow("Szenario", self.scenario)
        speed = QSpinBox()
        speed.setRange(10, 1000)
        speed.setValue(120)
        speed.setSuffix(" ms/Wort")
        speed.valueChanged.connect(self.sim.set_interval)
        form.addRow("Tempo", speed)
        states = QCheckBox("Zustände (Farben) mitsimulieren")
        states.setChecked(True)
        states.toggled.connect(lambda v: setattr(self.sim, "simulate_states", v))
        form.addRow(states)
        row = QHBoxLayout()
        for label, fn in (("Start / neue Sitzung", lambda: self.sim.start(self.scenario.currentText())),
                          ("Ende (Host bestätigt)", lambda: self.sim.stop(finish=True)),
                          ("1000 Updates (Burst)", self._burst)):
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, f=fn: f())
            row.addWidget(b)
        form.addRow(row)
        return box

    def _burst(self) -> None:
        elapsed = self.sim.burst(1000)
        self.log(f"1000 Updates in {elapsed * 1000:.0f} ms verarbeitet; Diagnose: {self.overlay.diagnostics()}")

    def _focus_box(self) -> QGroupBox:
        box = QGroupBox("Fokus- / Click-through-Test mit unabhängigem Fenster")
        lay = QVBoxLayout(box)
        lay.addWidget(QLabel("1. Zielfenster starten (eigener Prozess) und Overlay darüber ziehen.\n"
                             "2. Im Zielfenster tippen; ‚Auto-Open in 3 s‘ auslösen und weitertippen.\n"
                             "3. Klicken/Scrollen auf dem passiven Text erreicht das Zielfenster."))
        row = QHBoxLayout()
        start = QPushButton("Zielfenster starten")
        start.clicked.connect(self._start_target)
        delayed = QPushButton("Auto-Open in 3 s")
        delayed.clicked.connect(lambda: QTimer.singleShot(3000, self, lambda: self.sim.start(
            self.scenario.currentText())))
        row.addWidget(start)
        row.addWidget(delayed)
        lay.addLayout(row)
        return box

    def _start_target(self) -> None:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--target-app"]
        else:
            cmd = [sys.executable, "-m", "voice_stt_client.ui.floating_overlay.testlab.target_app"]
        proc = subprocess.Popen(cmd)  # separate, independent process
        self._target_procs.append(proc)
        self.log(f"Zielfenster gestartet (PID {proc.pid})")

    def _appearance_box(self) -> QGroupBox:
        box = QGroupBox("Freie Darstellung (neutraler Vertrag)")
        form = QFormLayout(box)
        self.bg = QLineEdit("#103C85")
        self.fg = QLineEdit("#FFFFFF")
        self.ext = QCheckBox("Symbolerweiterung")
        self.effect = QComboBox()
        self.effect.addItems(list(EFFECTS))
        self.tip = QLineEdit("Freier Tooltip <b>bleibt Klartext</b>")
        apply = QPushButton("Anwenden")
        apply.clicked.connect(self._apply_custom)
        for label, w in (("Hintergrund", self.bg), ("Symbol", self.fg), ("", self.ext), ("Effekt", self.effect),
                         ("Tooltip", self.tip), ("", apply)):
            form.addRow(label, w)
        return box

    def _apply_custom(self) -> None:
        try:
            a = OverlayAppearance(self.bg.text().strip(), self.fg.text().strip(), self.ext.isChecked(),
                                  self.effect.currentText(), self.tip.text())
        except InvalidAppearanceError as exc:
            self.log(f"Abgelehnt: {exc}")
            return
        self.overlay.set_appearance(a)

    def _config_box(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        boxes: dict[str, QFormLayout] = {}
        self._cfg_widgets: dict[str, QWidget] = {}
        cfg = self.overlay.config
        for spec in FIELD_SPECS.values():
            if spec.group not in boxes:
                gb = QGroupBox(f"Konfiguration – {spec.group}")
                boxes[spec.group] = QFormLayout(gb)
                lay.addWidget(gb)
            value = getattr(cfg, spec.name)
            if spec.kind == "bool":
                ed = QCheckBox()
                ed.setChecked(value)
                ed.toggled.connect(self._config_changed)
            elif spec.kind == "int":
                ed = QSpinBox()
                ed.setRange(int(spec.minimum) - 5, int(spec.maximum) + 5)  # allow trying invalid values
                ed.setValue(value)
                ed.setSuffix(f" {spec.unit}")
                ed.valueChanged.connect(self._config_changed)
            elif spec.kind == "float":
                ed = QDoubleSpinBox()
                ed.setDecimals(2)
                ed.setSingleStep(0.05 if spec.maximum <= 2 else 0.5)
                ed.setRange(float(spec.minimum) - 1, float(spec.maximum) + 1)
                ed.setValue(value)
                ed.setSuffix(f" {spec.unit}")
                ed.valueChanged.connect(self._config_changed)
            elif spec.kind == "choice":
                ed = QComboBox()
                ed.addItems(list(spec.choices))
                ed.setCurrentText(value)
                ed.currentTextChanged.connect(self._config_changed)
            else:
                ed = QLineEdit("" if value is None else str(value))
                ed.setPlaceholderText("auto" if spec.kind == "color?" else "Systemschrift")
                ed.editingFinished.connect(self._config_changed)
            ed.setToolTip(spec.description)
            label = QLabel(spec.name)
            label.setToolTip(spec.description)
            boxes[spec.group].addRow(label, ed)
            self._cfg_widgets[spec.name] = ed
        self.cfg_status = QLabel("Konfiguration gültig")
        self.cfg_status.setWordWrap(True)
        lay.addWidget(self.cfg_status)
        return w

    def _config_changed(self, *_args) -> None:
        values = {}
        for name, ed in self._cfg_widgets.items():
            spec = FIELD_SPECS[name]
            if isinstance(ed, QCheckBox):
                values[name] = ed.isChecked()
            elif isinstance(ed, (QSpinBox, QDoubleSpinBox)):
                values[name] = ed.value()
            elif isinstance(ed, QComboBox):
                values[name] = ed.currentText()
            else:
                text = ed.text().strip()
                values[name] = (text or None) if spec.kind == "color?" else text
        try:
            cfg = OverlayConfig.from_mapping(values)
        except InvalidConfigError as exc:
            self.cfg_status.setText("Abgelehnt (alte Konfiguration bleibt aktiv): " + "; ".join(exc.errors))
            self.cfg_status.setStyleSheet("color: #C0392B")
            return
        self.overlay.set_config(cfg)
        self.cfg_status.setText("Konfiguration gültig und live angewendet")
        self.cfg_status.setStyleSheet("")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._diag_timer.stop()
        self.sim.stop(finish=False)
        self.overlay.dispose()
        for p in self._target_procs:
            if p.poll() is None:
                p.terminate()
        super().closeEvent(event)
