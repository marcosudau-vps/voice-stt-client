"""Temporary settings page. Stage 2 can put its own widget in this slot."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget


class SettingsPanel(QWidget):
    legacy_settings_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 26, 28, 26)
        layout.setSpacing(12)

        heading = QLabel("Einstellungen", self)
        font = heading.font()
        font.setPointSizeF(font.pointSizeF() + 12)
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)

        explanation = QLabel(
            "Die Einstellungsseite befindet sich im Übergang. "
            "Alle Einstellungen sind weiterhin im bisherigen Dialog verfügbar.", self)
        explanation.setWordWrap(True)
        explanation.setMaximumWidth(540)
        layout.addWidget(explanation)

        self.open_button = QPushButton("Bisherige Einstellungen öffnen", self)
        self.open_button.clicked.connect(self.legacy_settings_requested)
        layout.addWidget(self.open_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
