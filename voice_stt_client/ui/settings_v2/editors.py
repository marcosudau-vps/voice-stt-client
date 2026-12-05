"""Page-specific DSW editors and elements (registered in the type registry).

* ``event_sounds``  -- AP-04B event -> sound table (value: canonical JSON).
  Preview only on an explicit click; no autoplay.
* ``lefx_rules``    -- the LEFX ``LedFeedbackConfigurator`` (3.0.5) without
  its own apply buttons; the page's apply bar submits it together with the
  sound drafts as one feedback candidate.
* ``history_table`` -- recent history entries with refresh / reinsert /
  delete through the host port.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from dynamic_settings_widget import ElementWidget, ValueEditor
from dynamic_settings_widget.widgets import HotkeyEditor
from voice_stt_client.ui.hotkeys import hotkey_suggestion_pool, probe_hotkey_availability

from voice_stt_client.core.feedback_mapping import SOUND_ACTIONS, SoundCueId
from voice_stt_client.core.settings_integration.feedback_candidate import event_rows
from voice_stt_client.core.settings_integration.values import canonical_json, parse_canonical_json

CUE_LABELS = {
    SoundCueId.WAKE_WORD: "Wake Word", SoundCueId.START: "Start", SoundCueId.STOP: "Stopp",
    SoundCueId.COMPLETE: "Abschluss", SoundCueId.CANCEL: "Abbruch", SoundCueId.WARNING: "Warnung",
    SoundCueId.ERROR: "Fehler", SoundCueId.TIMEOUT_TICK: "Timeout-Ticken",
}
ACTION_LABELS = {"play": "Abspielen", "stop": "Stoppen"}


class ClientHotkeyEditor(HotkeyEditor):
    """Client-specific native checks for automatic suggestions."""

    def __init__(self, parent=None, *, availability=None):
        self._checking_suggestion = False
        self._availability = availability or probe_hotkey_availability
        super().__init__(parent, suggestions=hotkey_suggestion_pool())
        self.add_conflict_checker(self._native_conflict)

    def _native_conflict(self, candidate):
        if self._checking_suggestion and not self._availability(candidate):
            return "Windows oder andere Anwendung"
        return None

    def suggest(self):
        self._checking_suggestion = True
        try:
            return super().suggest()
        finally:
            self._checking_suggestion = False


class EventSoundsEditor(ValueEditor):
    """Table of all canonical feedback events with cue, volume and action."""

    COLUMNS = ("Ereignis", "Cue", "Lautstärke", "Aktion", "")

    def __init__(self, parent: QWidget | None = None, *, preview: Optional[Callable[[str, float], str]] = None):
        super().__init__(parent)
        self._preview = preview
        self._rows = event_rows()
        self._value: dict[str, Any] = {row["event_id"]: None for row in self._rows}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(len(self._rows), len(self.COLUMNS), self)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(320)
        self.table.setAccessibleName("Sound je Ereignis")
        self._widgets: dict[str, tuple[QComboBox, QDoubleSpinBox, QComboBox]] = {}
        for index, row in enumerate(self._rows):
            label = row["label"] + ("" if row["plays_sound"] else " (in V2 ohne Ton)")
            item = QTableWidgetItem(label)
            item.setToolTip(f"{row['event_id']} · {row['group']}")
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(index, 0, item)
            cue = QComboBox(self.table)
            cue.addItem("— kein Ton —", None)
            for cue_id in SoundCueId:
                cue.addItem(CUE_LABELS.get(cue_id, cue_id.value), cue_id.value)
            volume = QDoubleSpinBox(self.table)
            volume.setRange(0.0, 1.0)
            volume.setSingleStep(0.05)
            volume.setDecimals(2)
            action = QComboBox(self.table)
            for name in SOUND_ACTIONS:
                action.addItem(ACTION_LABELS.get(name, name), name)
            play = QToolButton(self.table)
            play.setText("▶")
            play.setToolTip("Vorhören (nur auf Klick)")
            play.setAccessibleName(f"{row['label']} vorhören")
            play.clicked.connect(lambda _=False, e=row["event_id"]: self._play(e))
            for column, widget in ((1, cue), (2, volume), (3, action), (4, play)):
                self.table.setCellWidget(index, column, widget)
            cue.currentIndexChanged.connect(lambda _=0, e=row["event_id"]: self._edited(e))
            volume.valueChanged.connect(lambda _=0.0, e=row["event_id"]: self._edited(e))
            action.currentIndexChanged.connect(lambda _=0, e=row["event_id"]: self._edited(e))
            self._widgets[row["event_id"]] = (cue, volume, action)
        layout.addWidget(self.table)
        self.result = QLabel("", self)
        self.result.setWordWrap(True)
        layout.addWidget(self.result)
        self._render()

    def value(self) -> str:
        return canonical_json(self._value)

    def _apply_value(self, value: Any) -> None:
        if value is None:
            return
        parsed = parse_canonical_json(value)
        if not isinstance(parsed, dict):
            raise ValueError("Ereignis-Sounds: Objekt erwartet")
        self._value = {row["event_id"]: parsed.get(row["event_id"]) for row in self._rows}
        self._render()

    def _render(self) -> None:
        with self._programmatic():
            for event_id, (cue, volume, action) in self._widgets.items():
                sound = self._value.get(event_id)
                cue.setCurrentIndex(max(0, cue.findData(sound["cue"] if sound else None)))
                volume.setValue(float(sound["volume"]) if sound else 1.0)
                action.setCurrentIndex(max(0, action.findData(sound["action"] if sound else "play")))
                volume.setEnabled(sound is not None and not self._read_only)
                action.setEnabled(sound is not None and not self._read_only)

    def _edited(self, event_id: str) -> None:
        if self._silent:
            return
        cue, volume, action = self._widgets[event_id]
        if cue.currentData() is None:
            self._value[event_id] = None
        else:
            self._value[event_id] = {"cue": cue.currentData(), "volume": round(volume.value(), 2),
                                     "action": action.currentData()}
        self._render()
        self._user_changed()

    def _play(self, event_id: str) -> None:
        sound = self._value.get(event_id)
        if sound is None or self._preview is None:
            self.result.setText("Kein Ton zugeordnet.")
            return
        self.result.setText(self._preview(sound["cue"], float(sound["volume"])))

    def _apply_read_only(self, read_only: bool) -> None:
        for cue, volume, action in self._widgets.values():
            cue.setEnabled(not read_only)
        self._render()


class LefxRulesEditor(ValueEditor):
    """LEFX LED mapping editor bound to one JSON string value."""

    def __init__(self, parent: QWidget | None = None, *, configurator_factory: Callable[[QWidget], Any] | None = None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._rules: dict = {}
        self.configurator = None
        error = ""
        if configurator_factory is not None:
            try:
                self.configurator = configurator_factory(self)
            except Exception as exc:  # noqa: BLE001 -- show, never crash the page
                error = f"LEFX-Editor nicht verfügbar: {type(exc).__name__}"
        if self.configurator is None:
            label = QLabel(error or "LEFX-Editor nicht verfügbar.", self)
            label.setWordWrap(True)
            layout.addWidget(label)
        else:
            self.configurator.setMinimumHeight(360)
            layout.addWidget(self.configurator)
            self.configurator.draft_changed.connect(lambda _value: self._user_changed())

    def value(self) -> str:
        if self.configurator is None:
            return canonical_json(self._rules)
        return canonical_json(self.configurator.value())

    def _apply_value(self, value: Any) -> None:
        if value is None:
            return
        parsed = parse_canonical_json(value)
        if not isinstance(parsed, dict):
            raise ValueError("LED-Regeln: Objekt erwartet")
        self._rules = parsed
        if self.configurator is not None and canonical_json(self.configurator.value()) != canonical_json(parsed):
            self.configurator.set_value(parsed)

    def input_error(self) -> str:
        if self.configurator is None:
            return ""
        errors = self.configurator.validate()
        return str(errors[0]) if errors else ""

    def _apply_read_only(self, read_only: bool) -> None:
        if self.configurator is not None:
            self.configurator.set_read_only(read_only or self.configurator is None)
        else:
            self.setEnabled(False)


class HistoryElement(ElementWidget):
    """Recent history entries; every action goes through the host port."""

    def __init__(self, context, services):
        super().__init__(context)
        self.services = services
        self._entries: list = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel(self.element.title, self)
        layout.addWidget(title)
        self.table = QTableWidget(0, 3, self)
        self.table.setHorizontalHeaderLabels(("Zeit", "Text", "Status"))
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(220)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.refresh_button = QPushButton("Aktualisieren", self)
        self.reinsert_button = QPushButton("Erneut einfügen", self)
        self.delete_button = QPushButton("Eintrag löschen", self)
        for button in (self.refresh_button, self.reinsert_button, self.delete_button):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.refresh_button.clicked.connect(self.request_refresh)
        self.reinsert_button.clicked.connect(self._reinsert)
        self.delete_button.clicked.connect(self._delete)
        services.history_listeners.append(self.set_entries)
        if services.history_entries is not None:
            self.set_entries(services.history_entries)

    def request_refresh(self) -> None:
        self.status.setText("Verlauf wird geladen …" if self.services.refresh_history() else
                            "Verlauf nicht verfügbar.")

    def set_entries(self, entries) -> None:
        if entries is None:
            self.status.setText("Verlauf konnte nicht geladen werden.")
            return
        self._entries = list(entries)
        self.table.setRowCount(len(self._entries))
        for row, entry in enumerate(self._entries):
            attempts = getattr(entry, "attempts", ())
            values = (str(getattr(entry, "timestamp", "")), str(getattr(entry, "text", "")),
                      attempts[-1].status if attempts else "ohne Einfügeversuch")
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(Qt.ItemDataRole.UserRole, getattr(entry, "id", None))
                self.table.setItem(row, column, item)
        self.status.setText(f"{len(self._entries)} Einträge." if self._entries else "Keine Einträge.")

    def _selected(self) -> Optional[str]:
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else None

    def _reinsert(self) -> None:
        entry_id = self._selected()
        if entry_id is None:
            self.status.setText("Bitte einen Eintrag wählen.")
            return
        def finished(status):
            text = {
                "command_sent": "Einfügebefehl an Windows gesendet.",
                "entry_not_found": "Verlaufseintrag wurde nicht gefunden.",
                "skipped": "Einfügen übersprungen. Bitte Zielanwendung prüfen.",
                "outcome_unknown": "Ergebnis des Einfügeversuchs konnte nicht bestätigt werden.",
            }.get(status, "Erneutes Einfügen fehlgeschlagen.")
            self.status.setText(text)

        self.status.setText("Einfügeversuch läuft …")
        if not self.services.reinsert(entry_id, finished):
            self.status.setText("Einfügeversuch bereits aktiv oder derzeit nicht verfügbar.")

    def _delete(self) -> None:
        entry_id = self._selected()
        if entry_id is None:
            self.status.setText("Bitte einen Eintrag wählen.")
            return
        if not self.services.confirm("Ausgewählten Verlaufseintrag löschen?"):
            return
        self.status.setText("Eintrag wird gelöscht …")
        if not self.services.delete(entry_id, lambda ok: self.status.setText(
                "Eintrag gelöscht." if ok else "Eintrag konnte nicht gelöscht werden.")):
            self.status.setText("Löschen nicht verfügbar.")

    def apply_access(self, access) -> None:
        for button in (self.refresh_button, self.reinsert_button, self.delete_button):
            button.setEnabled(access.editable)


def confirm_box(parent: QWidget, text: str) -> bool:
    return QMessageBox.question(parent, "Bestätigen", text) == QMessageBox.StandardButton.Yes
