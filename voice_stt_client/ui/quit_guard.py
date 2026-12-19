"""Ask before "Beenden" drops a language change that exists only in memory."""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QMessageBox

KEEP_LABEL = "Weiter warten"
DISCARD_LABEL = "Ohne Änderung beenden"
RECHECK_MS = 200


def confirm_quit(parent, unsaved: Callable[[], Optional[tuple]]) -> bool:
    """True if the app may quit.

    ``unsaved`` returns the core's (wished, stored) pair, or None. It is asked
    again while the question is open: once the change is stored, the question
    closes itself and the requested quit goes on.
    """
    wish = unsaved()
    if wish is None:
        return True
    wished, stored = wish
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Änderung nicht gespeichert")
    box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)      # opened from the tray
    box.setText(f"Die neue Transkriptionssprache „{wished}“ ist noch nicht gespeichert." if wished
                else "Die Rückkehr zur Server-Transkriptionssprache ist noch nicht gespeichert.")
    previous = f"„{stored}“" if stored else "die bisherige Voreinstellung"
    box.setInformativeText("Gespeichert wird die Änderung erst, wenn der Server sie bestätigt hat. "
                           f"Beim Beenden geht sie verloren; danach gilt wieder {previous}.")
    keep = box.addButton(KEEP_LABEL, QMessageBox.ButtonRole.RejectRole)
    discard = box.addButton(DISCARD_LABEL, QMessageBox.ButtonRole.DestructiveRole)
    box.setDefaultButton(keep)
    box.setEscapeButton(keep)
    timer = QTimer(box)
    timer.timeout.connect(lambda: unsaved() is None and box.done(0))
    timer.start(RECHECK_MS)
    QTimer.singleShot(0, box.activateWindow)
    box.exec()
    timer.stop()
    clicked = box.clickedButton()           # None if the question closed itself
    box.deleteLater()
    if clicked == keep:
        return False
    return clicked == discard or unsaved() is None
