"""Fixed text viewport: newest text at the bottom, older text fades upwards.

* Plain text only (``QTextCursor.insertText``) – no HTML interpretation.
* Incremental document sync: only the changed tail is rewritten, evicted
  segments are removed from the front. Selection cursors therefore keep
  their place, and the reading position is anchored to the text under the
  viewport top while the user reads/selects (no jumps).
* Passive display always follows the live end.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Sequence

from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QLinearGradient, QTextBlockFormat, QTextCharFormat,
                           QTextCursor, QTextOption)
from PySide6.QtWidgets import QFrame, QGraphicsOpacityEffect, QTextEdit, QWidget

from .config import FLOW_CONTINUOUS, FLOW_CURRENT, FLOW_SEGMENTS
from .transcript import DisplayEntry

__all__ = ["Piece", "TextView", "FadeContainer", "build_pieces", "u16len"]


def u16len(s: str) -> int:
    """Length in UTF-16 code units (= QTextDocument positions)."""
    return len(s.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Piece:
    key: tuple[str, str]
    sep: str    # "", " " or "\n" (paragraph)
    text: str   # in-block line breaks as U+2028
    current: bool

    @property
    def length(self) -> int:
        return u16len(self.sep) + u16len(self.text)


def build_pieces(entries: Sequence[DisplayEntry], flow: str) -> list[Piece]:
    if flow == FLOW_CURRENT:
        entries = list(entries[-1:])
    pieces: list[Piece] = []
    prev_session = None
    for i, e in enumerate(entries):
        text = e.text.replace("\n", " ")
        if i == 0:
            sep = ""
        elif flow == FLOW_SEGMENTS or e.key[0] != prev_session:
            sep = "\n"  # paragraph per segment / per session
        else:
            sep = "" if pieces[-1].text.endswith(" ") or text.startswith(" ") else " "
        pieces.append(Piece(e.key, sep, text, e.current))
        prev_session = e.key[0]
    return pieces


def _weight(value: int) -> QFont.Weight:
    return QFont.Weight(max(100, min(900, int(round(value / 100.0)) * 100)))


class TextView(QTextEdit):
    """Read-only text view; interaction flags are switched by the panel."""

    followChanged = Signal(bool)
    pointerPressed = Signal()
    pointerReleased = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("FloatingOverlayText")
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setAcceptRichText(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.viewport().setAutoFillBackground(False)
        self.setAutoFillBackground(False)
        self.setStyleSheet("QTextEdit { background: transparent; border: none; }")
        self.viewport().installEventFilter(self)
        self.document().setDocumentMargin(0)
        self._pieces: list[Piece] = []
        self._follow = True
        self._interactive = False
        self._pressed = False
        self._programmatic = 0
        self._font = QFont()
        self._line_px = 20
        self._text_color = QColor("#FFFFFF")
        self._current_weight = 600
        self._older_weight = 400
        self._older_alpha = 0.82
        self.sync_count = 0
        self.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self.verticalScrollBar().rangeChanged.connect(self._on_range_changed)

    # -- style ------------------------------------------------------------
    def configure(self, font: QFont, line_px: int, text_color: QColor, current_weight: int,
                  older_weight: int) -> None:
        changed = (font != self._font or line_px != self._line_px or text_color != self._text_color
                   or current_weight != self._current_weight or older_weight != self._older_weight)
        self._font, self._line_px, self._text_color = QFont(font), line_px, QColor(text_color)
        self._current_weight, self._older_weight = current_weight, older_weight
        if changed:
            self.document().setDefaultFont(font)
            self.setFont(font)
            pieces, self._pieces = self._pieces, []
            self._rebuild(pieces)

    @property
    def line_px(self) -> int:
        return self._line_px

    def _block_format(self) -> QTextBlockFormat:
        bf = QTextBlockFormat()
        bf.setLineHeight(float(self._line_px), QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        return bf

    def _char_format(self, current: bool) -> QTextCharFormat:
        f = QTextCharFormat()
        f.setFont(self._font, QTextCharFormat.FontPropertiesInheritanceBehavior.FontPropertiesAll)
        f.setFontWeight(int(_weight(self._current_weight if current else self._older_weight).value))
        c = QColor(self._text_color)
        c.setAlphaF(c.alphaF() * (1.0 if current else self._older_alpha))
        f.setForeground(QBrush(c))
        return f

    # -- interaction ------------------------------------------------------
    def set_interactive(self, on: bool) -> None:
        self._interactive = on
        if on:
            self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                         | Qt.TextInteractionFlag.TextSelectableByKeyboard)
            self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        else:
            self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.viewport().unsetCursor()
            self.clear_selection()
            self._pressed = False
            self.jump_to_live()

    @property
    def interactive(self) -> bool:
        return self._interactive

    @property
    def follow(self) -> bool:
        return self._follow

    def clear_selection(self) -> None:
        c = self.textCursor()
        if c.hasSelection():
            c.clearSelection()
            self.setTextCursor(c)

    def has_selection(self) -> bool:
        return self.textCursor().hasSelection()

    def jump_to_live(self) -> None:
        self._set_follow(True)
        self._scroll_to(self.verticalScrollBar().maximum())

    def _set_follow(self, on: bool) -> None:
        if on != self._follow:
            self._follow = on
            self.followChanged.emit(on)

    def _scroll_to(self, value: int) -> None:
        self._programmatic += 1
        try:
            self.verticalScrollBar().setValue(value)
        finally:
            self._programmatic -= 1

    def _on_range_changed(self, _lo: int, hi: int) -> None:
        # Layout may finish after a sync (lazy layout): keep following the live end.
        if not self.keeps_position():
            self._scroll_to(hi)

    def _on_scroll(self, value: int) -> None:
        if self._programmatic or not self._interactive:
            return
        self._set_follow(value >= self.verticalScrollBar().maximum() - 1)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.viewport():
            et = event.type()
            if et == QEvent.Type.MouseButtonPress:
                self._pressed = True
                self.pointerPressed.emit()
            elif et == QEvent.Type.MouseButtonRelease:
                self._pressed = False
                self.pointerReleased.emit()
        return super().eventFilter(obj, event)

    # -- content ----------------------------------------------------------
    def content_height(self) -> int:
        return int(math.ceil(self.document().documentLayout().documentSize().height()))

    def plain_text(self) -> str:
        return self.document().toPlainText()

    def raw_text(self) -> str:
        """Text incl. U+2029 (paragraph) / U+2028 (line) separators."""
        return self.document().toRawText()

    @property
    def pieces(self) -> tuple[Piece, ...]:
        return tuple(self._pieces)

    def keeps_position(self) -> bool:
        """True while the user reads/selects away from the live end."""
        return self._interactive and (not self._follow or self._pressed or self.has_selection())

    def set_pieces(self, pieces: list[Piece]) -> None:
        if pieces == self._pieces:
            return
        keep = self.keeps_position()
        anchor = anchor_y = None
        if keep:
            top = self.cursorForPosition(QPoint(0, 0))
            anchor = top.position()
            anchor_y = self.cursorRect(top).top()
        removed_front, rebuilt = self._sync(pieces)
        self.sync_count += 1
        size_cb = getattr(self.parent(), "content_changed", None)
        if size_cb is not None:
            size_cb()
        sb = self.verticalScrollBar()
        if not keep or rebuilt:
            if rebuilt and keep:
                self._set_follow(True)
            self._scroll_to(sb.maximum())
            return
        assert anchor is not None and anchor_y is not None
        new_anchor = anchor - removed_front
        if new_anchor < 0:
            self._scroll_to(0)  # anchor evicted → defined fallback: oldest retained text
            return
        c = QTextCursor(self.document())
        c.setPosition(min(new_anchor, max(0, self.document().characterCount() - 1)))
        self._scroll_to(sb.value() + (self.cursorRect(c).top() - anchor_y))

    def _rebuild(self, pieces: list[Piece]) -> None:
        self._programmatic += 1
        try:
            self._sync(pieces, force_rebuild=True)
        finally:
            self._programmatic -= 1
        size_cb = getattr(self.parent(), "content_changed", None)
        if size_cb is not None:
            size_cb()
        self._scroll_to(self.verticalScrollBar().maximum())

    def _sync(self, pieces: list[Piece], force_rebuild: bool = False) -> tuple[int, bool]:
        """Apply ``pieces`` to the document. Returns (removed front length, full rebuild)."""
        old = self._pieces
        doc = self.document()
        cur = QTextCursor(doc)
        cur.beginEditBlock()
        removed_front = 0
        rebuilt = False
        d = None
        if old and pieces and not force_rebuild:
            keys = [p.key for p in old]
            if pieces[0].key in keys:
                d = keys.index(pieces[0].key)
        if d is None:
            rebuilt = bool(old) or force_rebuild
            cur.select(QTextCursor.SelectionType.Document)
            cur.removeSelectedText()
            cur.setBlockFormat(self._block_format())
            cur.setBlockCharFormat(self._char_format(False))
            old = []
            m = 0
            pos = 0
        else:
            if d > 0:
                removed_front = sum(p.length for p in old[:d]) + u16len(old[d].sep)
                cur.setPosition(0)
                cur.setPosition(removed_front, QTextCursor.MoveMode.KeepAnchor)
                cur.removeSelectedText()
                old = [replace(old[d], sep="")] + old[d + 1:]
            m = 0
            while m < min(len(old), len(pieces)) and old[m] == pieces[m]:
                m += 1
            pos = sum(p.length for p in old[:m])
            cur.setPosition(pos)
            cur.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            cur.removeSelectedText()
        cur.setPosition(pos)
        for p in pieces[m:]:
            fmt = self._char_format(p.current)
            if p.sep:
                cur.insertText(p.sep, fmt)
            if p.sep == "\n":
                cur.setBlockFormat(self._block_format())
            cur.insertText(p.text, fmt)
        cur.endEditBlock()
        self._pieces = list(pieces)
        return removed_front, rebuilt


class FadeContainer(QWidget):
    """Fixed-height viewport; the text view is bottom-anchored inside it and a
    vertical opacity mask fades older lines towards the top edge."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.view = TextView(self)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(1.0)
        self.setGraphicsEffect(self._effect)
        self._top_opacity = 0.3
        self._lines = 4

    def set_fade(self, top_opacity: float, lines: int) -> None:
        self._top_opacity = top_opacity
        self._lines = lines
        self._update_mask()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_mask()
        self.content_changed()

    def _update_mask(self) -> None:
        h = max(1, self.height())
        line = self.view.line_px
        if self._lines <= 1 or self._top_opacity >= 0.999:
            self._effect.setOpacityMask(QBrush(QColor(0, 0, 0, 255)))
            return
        g = QLinearGradient(0, 0, 0, h)
        g.setColorAt(0.0, QColor(0, 0, 0, int(round(255 * self._top_opacity))))
        full_from = max(0.05, min(1.0, (h - line) / h))
        g.setColorAt(full_from, QColor(0, 0, 0, 255))
        g.setColorAt(1.0, QColor(0, 0, 0, 255))
        self._effect.setOpacityMask(QBrush(g))

    def content_changed(self) -> None:
        h = self.height()
        if self.view.width() != self.width():
            self.view.setGeometry(0, self.view.y(), self.width(), max(1, self.view.height()))
        content = self.view.content_height()
        vh = max(1, min(h, content)) if content > 0 else 1
        if self.view.height() != vh or self.view.y() != h - vh:
            self.view.setGeometry(0, h - vh, self.width(), vh)
