"""The text panel: a *separate* native top-level window.

Passive (default): ``Qt.WindowTransparentForInput`` (→ ``WS_EX_TRANSPARENT``
on Windows) + ``WindowDoesNotAcceptFocus`` (→ ``WS_EX_NOACTIVATE``): every
click and wheel event goes natively to the window below, no focus change.
Interactive: both flags are removed *in place* (same HWND, no re-creation, no
activation). Only an explicit click into the text may activate it.
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QPoint, QRect, QRectF, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QMenu, QToolButton, QWidget

from .circle_window import OVERLAY_WINDOW_FLAGS
from .config import ANIMATIONS_FULL, ANIMATIONS_OFF
from .effects import panel_close_ms, panel_open_ms
from .geometry import SIDE_RIGHT
from .menu import OverlayLabels
from .text_view import FadeContainer, Piece
from .theme import ThemePalette

__all__ = ["PanelWindow"]

_SLIDE_PX = 14.0


def _qcolor(hex_color: str, alpha: float = 1.0) -> QColor:
    c = QColor(hex_color)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


class _Sheet(QWidget):
    """Painted card (background + hairline) that carries the text viewport."""

    def __init__(self, panel: "PanelWindow") -> None:
        super().__init__(panel)
        self._panel = panel
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.fade = FadeContainer(self)
        self.live_button = QToolButton(self)
        self.live_button.setText("↓")
        self.live_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.live_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.live_button.hide()

    def paintEvent(self, _event) -> None:  # noqa: N802
        panel = self._panel
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = panel.corner_radius()
        path = QPainterPath()
        path.addRoundedRect(r, radius, radius)
        p.fillPath(path, _qcolor(panel.panel_color, panel.panel_opacity))
        if panel.interactive:
            pen = QPen(_qcolor(panel.palette_theme.accent, 0.85), 1.4)
        else:
            pen = QPen(_qcolor(panel.palette_theme.hairline, panel.palette_theme.hairline_alpha), 1.0)
        p.setPen(pen)
        p.drawPath(path)
        p.end()


class PanelWindow(QWidget):
    hoverEntered = Signal()
    hoverLeft = Signal()
    pointerPressed = Signal()
    pointerReleased = Signal(bool)  # inside
    menuOpened = Signal()
    menuClosed = Signal(bool)       # pointer inside panel
    endInteractionRequested = Signal()
    closeFinished = Signal()

    def __init__(self, palette: ThemePalette, labels: OverlayLabels) -> None:
        super().__init__(None, OVERLAY_WINDOW_FLAGS | Qt.WindowType.WindowTransparentForInput)
        self.setObjectName("FloatingOverlayPanel")
        self.setWindowTitle("Floating Overlay Text")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.palette_theme = palette
        self.labels = labels
        self.panel_color = palette.panel
        self.panel_opacity = 0.88
        self.interactive = False
        self._side = SIDE_RIGHT
        self._padding = 14
        self._mode = ANIMATIONS_FULL
        self._progress = 0.0
        self._target = 0.0
        self._sheet = _Sheet(self)
        self.view = self._sheet.fade.view
        self.view.customContextMenuRequested.connect(self._show_text_menu)
        self.view.followChanged.connect(self._update_live_button)
        self.view.pointerPressed.connect(self.pointerPressed)
        self.view.pointerReleased.connect(lambda: self.pointerReleased.emit(self.pointer_inside()))
        self._sheet.live_button.clicked.connect(self.view.jump_to_live)
        self._anim = QVariantAnimation(self)
        self._anim.valueChanged.connect(self._apply_progress)
        self._anim.finished.connect(self._on_anim_finished)
        self._menu: QMenu | None = None

    # -- style / layout ---------------------------------------------------
    def set_style(self, *, palette: ThemePalette, panel_color: str, panel_opacity: float, text_color: str,
                  font: QFont, line_px: int, current_weight: int, older_weight: int,
                  top_opacity: float, lines: int, padding: int, mode: str) -> None:
        self.palette_theme = palette
        self.panel_color = panel_color
        self.panel_opacity = panel_opacity
        self._padding = padding
        self._mode = mode
        self.view.configure(font, line_px, QColor(text_color), current_weight, older_weight)
        self._sheet.fade.set_fade(top_opacity if not self.interactive else max(top_opacity, 0.55), lines)
        self._top_opacity, self._lines = top_opacity, lines
        b = self._sheet.live_button
        b.setStyleSheet(
            "QToolButton { border: none; border-radius: 10px; padding: 0px;"
            f" background: rgba({_rgba(palette.accent, 0.9)}); color: white; font-weight: 600; }}")
        self._layout_sheet()
        self._sheet.update()

    @staticmethod
    def panel_height(lines: int, line_px: int, padding: int) -> int:
        return lines * line_px + 2 * padding

    def corner_radius(self) -> float:
        return min(16.0, self.height() / 2.0)

    def set_panel_geometry(self, rect: QRect, side: str) -> None:
        self._side = side
        if self.geometry() != rect:
            self.setGeometry(rect)
        self._layout_sheet()

    def _layout_sheet(self) -> None:
        w, h = self.width(), self.height()
        offset = self._slide_offset()
        self._sheet.setGeometry(int(round(offset)), 0, w, h)
        pad = self._padding
        fade_h = max(1, h - 2 * pad)
        self._sheet.fade.setGeometry(pad, pad, max(1, w - 2 * pad), fade_h)
        self._sheet.fade.content_changed()
        b = self._sheet.live_button
        b.setFixedSize(20, 20)
        b.move(w - pad // 2 - 20, h - pad // 2 - 20)

    def _slide_offset(self) -> float:
        if self._mode != ANIMATIONS_FULL:
            return 0.0
        eased = QEasingCurve(QEasingCurve.Type.OutCubic).valueForProgress(self._progress)
        toward_circle = -1.0 if self._side == SIDE_RIGHT else 1.0
        return (1.0 - eased) * _SLIDE_PX * toward_circle

    # -- content ----------------------------------------------------------
    def set_pieces(self, pieces: list[Piece]) -> None:
        self.view.set_pieces(pieces)
        self._update_live_button()

    # -- open / close animation -------------------------------------------
    @property
    def progress(self) -> float:
        return self._progress

    def animation_active(self) -> bool:
        return self._anim.state() == QVariantAnimation.State.Running

    def open_panel(self, animate: bool) -> None:
        self._target = 1.0
        if not self.isVisible():
            self._progress = 0.0 if animate and self._mode != ANIMATIONS_OFF else 1.0
            self._apply_progress(self._progress)
            self.show()
            self._layout_sheet()
            if not self.view.keeps_position():
                self.view.jump_to_live()  # hidden widgets are not laid out: settle on open
        self._run(1.0, panel_open_ms(self._mode) if animate else 0, QEasingCurve.Type.OutCubic)

    def close_panel(self, animate: bool) -> None:
        self._target = 0.0
        if not self.isVisible():
            self._anim.stop()
            self._progress = 0.0
            return
        self._run(0.0, panel_close_ms(self._mode) if animate else 0, QEasingCurve.Type.InCubic)

    def _run(self, target: float, full_ms: int, curve: QEasingCurve.Type) -> None:
        self._anim.stop()
        distance = abs(target - self._progress)
        duration = int(round(full_ms * distance))
        if duration <= 0:
            self._apply_progress(target)
            self._on_anim_finished()
            return
        # continue from the current progress: no jump when reversing mid-way
        self._anim.setStartValue(float(self._progress))
        self._anim.setEndValue(float(target))
        self._anim.setDuration(duration)
        self._anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.Linear if curve is None else curve))
        self._anim.start()

    def _apply_progress(self, value) -> None:
        self._progress = float(value)
        self.setWindowOpacity(max(0.0, min(1.0, self._progress)))
        if self._mode == ANIMATIONS_FULL:
            self._sheet.move(int(round(self._slide_offset())), 0)

    def _on_anim_finished(self) -> None:
        if self._target <= 0.0 and self._progress <= 0.0:
            self.hide()
            self.closeFinished.emit()

    def stop_all(self) -> None:
        self._anim.stop()

    # -- interaction ------------------------------------------------------
    def set_interactive(self, on: bool) -> None:
        if on == self.interactive:
            return
        self.interactive = on
        handle = self.windowHandle()
        if handle is not None:
            handle.setFlag(Qt.WindowType.WindowTransparentForInput, not on)
            handle.setFlag(Qt.WindowType.WindowDoesNotAcceptFocus, not on)
        else:  # not yet created: apply via widget flags
            self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, not on)
            self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, not on)
        self.view.set_interactive(on)
        self._sheet.fade.set_fade(max(self._top_opacity, 0.55) if on else self._top_opacity, self._lines)
        if not on and self._menu is not None:
            self._menu.close()
        self._update_live_button()
        self._sheet.update()

    def input_transparent(self) -> bool:
        handle = self.windowHandle()
        if handle is not None:
            return bool(handle.flags() & Qt.WindowType.WindowTransparentForInput)
        return bool(self.windowFlags() & Qt.WindowType.WindowTransparentForInput)

    def pointer_inside(self) -> bool:
        return self.isVisible() and self.frameGeometry().contains(QCursor.pos())

    def _update_live_button(self, *_args) -> None:
        show = self.interactive and not self.view.follow
        self._sheet.live_button.setVisible(show)

    def enterEvent(self, event) -> None:  # noqa: N802
        super().enterEvent(event)
        if self.interactive:
            self.hoverEntered.emit()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        # Ignore spurious leaves (children, own popup menu, drag): verify geometry.
        if self.interactive and self._menu is None and not self.pointer_inside():
            self.hoverLeft.emit()

    def _show_text_menu(self, pos: QPoint) -> None:
        if not self.interactive or self._menu is not None:
            return
        menu = QMenu(self)
        a_copy = menu.addAction(self.labels.copy)
        a_copy.setEnabled(self.view.has_selection())
        a_all = menu.addAction(self.labels.select_all)
        a_live = menu.addAction(self.labels.jump_live)
        menu.addSeparator()
        a_end = menu.addAction(self.labels.end_interaction)
        handlers = {a_copy: self.view.copy, a_all: self.view.selectAll, a_live: self.view.jump_to_live,
                    a_end: self.endInteractionRequested.emit}
        self._menu = menu

        def closed() -> None:
            if self._menu is menu:
                self._menu = None
                menu.deleteLater()
                self.menuClosed.emit(self.pointer_inside())

        menu.aboutToHide.connect(closed)
        menu.triggered.connect(lambda action: handlers.get(action, lambda: None)())
        self.menuOpened.emit()
        menu.popup(self.view.viewport().mapToGlobal(pos))  # non-blocking, no nested event loop

    def close_menu(self) -> None:
        if self._menu is not None:
            self._menu.close()


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"{c.red()}, {c.green()}, {c.blue()}, {int(round(alpha * 255))}"
