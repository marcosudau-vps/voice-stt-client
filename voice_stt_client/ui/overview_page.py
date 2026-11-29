"""Overview rendering. The page consumes display data and owns its info dialog."""
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QScrollArea, QSizePolicy, QStyle, QToolButton, QVBoxLayout, QWidget,
)

from .overview_state import Indicator, OverviewState, Tone


DARK_TONES = {
    Tone.NEUTRAL: "#b6c5d5", Tone.SUCCESS: "#79e3a8", Tone.WARNING: "#ffd27b",
    Tone.ERROR: "#ffa7ad", Tone.ACTIVE: "#9bccff",
}
LIGHT_TONES = {
    Tone.NEUTRAL: "#425770", Tone.SUCCESS: "#146641", Tone.WARNING: "#794900",
    Tone.ERROR: "#a82437", Tone.ACTIVE: "#1e5e9c",
}
MARKS = {Tone.NEUTRAL: "○", Tone.SUCCESS: "✓", Tone.WARNING: "◷", Tone.ERROR: "!", Tone.ACTIVE: "●"}


def text_label(text: str = "", *, extra_size: int = 0, bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    font = label.font()
    font.setPointSizeF(font.pointSizeF() + extra_size)
    font.setBold(bold)
    label.setFont(font)
    return label


class StatusCard(QFrame):
    def __init__(self, name: str, *, large: bool = False):
        super().__init__()
        self.setObjectName("overviewCard")
        self.setAccessibleName(name)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(6)

        caption = text_label(name, bold=True)
        caption.setObjectName("overviewCaption")
        layout.addWidget(caption)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.mark = text_label(extra_size=6 if large else 2, bold=True)
        self.mark.setMinimumWidth(16)
        self.mark.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.title = text_label(extra_size=9 if large else 3, bold=True)
        title_row.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignTop)
        title_row.addWidget(self.title, 1)
        layout.addLayout(title_row)

        self.detail = text_label()
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.detail)
        self.secondary = text_label()
        layout.addWidget(self.secondary)
        layout.addStretch(1)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

    def render(self, value: Indicator, colors: dict[Tone, str], *, detail: str | None = None,
               secondary: str = "", secondary_tone: Tone | None = None) -> None:
        color = colors[value.tone]
        self.mark.setText(MARKS[value.tone])
        self.mark.setStyleSheet(f"color: {color};")
        self.title.setStyleSheet(f"color: {color};")
        self.title.setText(value.title)
        self.detail.setText(value.detail if detail is None else detail)
        self.detail.setVisible(bool(self.detail.text()))
        self.secondary.setText(secondary)
        self.secondary.setStyleSheet(f"color: {colors[secondary_tone]};" if secondary_tone else "")
        self.secondary.setVisible(bool(secondary))


class BuildInformationDialog(QDialog):
    def __init__(self, state: OverviewState, parent: QWidget):
        super().__init__(parent)
        self.setWindowTitle("Versions- und Build-Informationen")
        root = QVBoxLayout(self)
        root.setContentsMargins(19, 16, 19, 14)
        root.setSpacing(12)
        for title, value in (("Client", state.client), ("Server", state.server)):
            root.addWidget(text_label(title, extra_size=2, bold=True))
            fields = QFormLayout()
            timestamp = value.built_at.isoformat(sep=" ", timespec="seconds") if value.built_at else None
            for name, field in (("Version", value.version), ("Commit", value.commit),
                                ("Build-Zeit", timestamp), ("Protokoll", value.protocol)):
                label = text_label(str(field) if field is not None else "Nicht verfügbar")
                label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                fields.addRow(name, label)
            root.addLayout(fields)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        root.addWidget(buttons)


class OverviewPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = OverviewState()
        self._info = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        root.addWidget(scroll)
        contents = QWidget(scroll)
        contents.setObjectName("overviewContents")
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(22, 18, 22, 20)
        layout.setSpacing(15)
        scroll.setWidget(contents)

        heading = QHBoxLayout()
        heading.addWidget(text_label("Übersicht", extra_size=13, bold=True))
        heading.addStretch(1)
        self.info_button = QToolButton(contents)
        self.info_button.setAutoRaise(True)
        self.info_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxInformation))
        self.info_button.setToolTip("Versions- und Build-Informationen")
        self.info_button.setAccessibleName(self.info_button.toolTip())
        self.info_button.clicked.connect(self._show_build_info)
        heading.addWidget(self.info_button)
        layout.addLayout(heading)

        main = QGridLayout()
        main.setHorizontalSpacing(12)
        main.setColumnStretch(0, 1)
        main.setColumnStretch(1, 1)
        self.connection = StatusCard("Serververbindung", large=True)
        self.dictation = StatusCard("Diktat", large=True)
        main.addWidget(self.connection, 0, 0)
        main.addWidget(self.dictation, 0, 1)
        layout.addLayout(main)

        self.problem = text_label()
        self.problem.setObjectName("overviewProblem")
        layout.addWidget(self.problem)

        layout.addWidget(text_label("Eingabe & Auslöser", extra_size=2, bold=True))
        inputs = QHBoxLayout()
        inputs.setSpacing(12)
        self.microphone = StatusCard("Mikrofon")
        self.manual = StatusCard("Manueller Start")
        self.wake = StatusCard("Wake Word")
        for card in (self.microphone, self.manual, self.wake):
            inputs.addWidget(card, 1)
        layout.addLayout(inputs)

        layout.addWidget(text_label("Spracherkennung", extra_size=2, bold=True))
        models = QHBoxLayout()
        models.setSpacing(12)
        self.final_model = StatusCard("Final")
        self.realtime_model = StatusCard("Realtime")
        models.addWidget(self.final_model, 1)
        models.addWidget(self.realtime_model, 1)
        layout.addLayout(models)
        layout.addStretch(1)
        self._apply_colors()

    @property
    def state(self) -> OverviewState:
        return self._state

    def set_state(self, state: OverviewState) -> None:
        if state == self._state:
            return
        identity_changed = (state.client, state.server) != (self._state.client, self._state.server)
        self._state = state
        if identity_changed and self._info is not None:
            self._info.close()
        self._render()

    def _apply_colors(self) -> None:
        dark = self.palette().color(QPalette.ColorRole.Window).lightness() < 128
        self._colors = DARK_TONES if dark else LIGHT_TONES
        surface, card, border, caption = (
            ("#101a29", "#19283a", "#34475f", "#bdcce0") if dark else
            ("#edf2f8", "#ffffff", "#cad6e4", "#3d536e")
        )
        foreground = "#eef4ff" if dark else "#182940"
        self.setStyleSheet(f"""
            QWidget#overviewContents {{ background: {surface}; }}
            QFrame#overviewCard {{ background: {card}; border: 1px solid {border}; border-radius: 11px; }}
            QFrame#overviewCard QLabel {{ background: transparent; }}
            QLabel {{ color: {foreground}; }}
            QLabel#overviewCaption {{ color: {caption}; }}
        """)
        self._render()

    def _render(self) -> None:
        state = self._state
        admission = state.admission
        secondary = ("Sitzungsstatus nicht bestätigt" if admission.tone == Tone.NEUTRAL
                     else admission.title)
        self.connection.render(state.transport, self._colors,
                               detail=state.transport.detail or "Serveradresse nicht verfügbar",
                               secondary=secondary, secondary_tone=admission.tone)
        pending = (f"Ergebnisverarbeitung im Hintergrund · {state.pending_results}"
                   if state.pending_results else "")
        self.dictation.render(state.dictation, self._colors, secondary=pending)
        for name in ("microphone", "manual", "wake", "final_model", "realtime_model"):
            getattr(self, name).render(getattr(state, name), self._colors)
        self.problem.setText(f"ⓘ  {state.problem}" if state.problem else "")
        problem_tone = Tone.ERROR if state.transport.tone == Tone.ERROR else Tone.WARNING
        self.problem.setStyleSheet(f"color: {self._colors[problem_tone]}; padding: 2px 4px;")
        self.problem.setVisible(bool(state.problem))

    def _show_build_info(self) -> None:
        if self._info is None:
            self._info = BuildInformationDialog(self._state, self)
            self._info.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            self._info.finished.connect(self._clear_info)
        self._info.show()
        self._info.raise_()
        self._info.activateWindow()

    def _clear_info(self, _result: int) -> None:
        self._info = None

    def hideEvent(self, event) -> None:
        if self._info is not None:
            self._info.close()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and hasattr(self, "_colors"):
            self._apply_colors()
