"""Explicit CANCEL/FINISH/DEFER decision before destroying an open dictation.

Reuses the existing ``ApplyDecisionDialog`` (default: no decision; closing
never grants destruction). Non-blocking: the dialog is opened window-modal
and the callback receives ``(choice, drain)`` or ``None``.
"""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtWidgets import QWidget

from voice_stt_client.ui.v2_settings_dialog import ApplyDecisionDialog

Plan = Optional[tuple]
DecisionProvider = Callable[[object, Callable[[Plan], None]], None]


class DialogDecisionProvider:
    def __init__(self, parent: QWidget):
        self._parent = parent
        self.current: Optional[ApplyDecisionDialog] = None

    def __call__(self, context, callback: Callable[[Plan], None]) -> None:
        if self.current is not None:
            self.current.reject()
        dialog = ApplyDecisionDialog(context, self._parent)
        self.current = dialog

        def finished(_result) -> None:
            if self.current is dialog:
                self.current = None
            callback(dialog.plan())
            dialog.deleteLater()

        dialog.finished.connect(finished)
        dialog.open()

    def cancel(self) -> None:
        if self.current is not None:
            self.current.reject()
