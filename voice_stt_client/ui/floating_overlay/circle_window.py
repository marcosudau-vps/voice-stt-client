"""The status circle: its own frameless, non-activating native top-level window."""

from __future__ import annotations

import html
import math

from PySide6.QtCore import QElapsedTimer, QPoint, QPointF, QRectF, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QMouseEvent, QPainter, QPen,
                           QRadialGradient)
from PySide6.QtWidgets import QApplication, QWidget

from .appearance import EFFECT_CONFIRM, EFFECT_NONE, OverlayAppearance
from .config import ANIMATIONS_FULL
from .effects import EffectFrame, effect_duration_ms, frame_interval_ms, sample_effect, transition_ms
from .rendering import SYMBOL_SCALE, SymbolRenderer
from .theme import ThemePalette, blend

__all__ = ["CircleWindow", "OVERLAY_WINDOW_FLAGS", "WINDOW_PAD"]

#: Transparent safety margin around the circle (alpha 0 → click-through).
WINDOW_PAD = 2

OVERLAY_WINDOW_FLAGS = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                        | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                        | Qt.WindowType.NoDropShadowWindowHint)


def _qcolor(hex_color: str, alpha: float = 1.0) -> QColor:
    c = QColor(hex_color)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


def tooltip_html(text: str) -> str:
    """Force plain-text rendering of host tooltips (no HTML injection)."""
    if not text:
        return ""
    return "<qt>" + html.escape(text).replace("\n", "<br/>") + "</qt>"


class CircleWindow(QWidget):
    dragStarted = Signal()
    dragMoved = Signal(QPoint)       # new circle centre (global, logical)
    dragFinished = Signal(QPoint)
    clicked = Signal()
    doubleClicked = Signal()
    contextRequested = Signal(QPoint)  # global position

    def __init__(self, renderer: SymbolRenderer, palette: ThemePalette) -> None:
        super().__init__(None, OVERLAY_WINDOW_FLAGS)
        self.setObjectName("FloatingOverlayCircle")
        self.setWindowTitle("Floating Overlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(False)
        self._renderer = renderer
        self._palette = palette
        self._diameter = 80
        self._mode = ANIMATIONS_FULL
        self._appearance: OverlayAppearance | None = None
        self._previous: OverlayAppearance | None = None
        self._interactive = False
        self._hover = False
        self._press_global: QPointF | None = None
        self._press_center = QPoint()
        self._dragging = False
        self._clock = QElapsedTimer()
        self._clock.start()
        self._effect_started = 0
        self._effect_done = True
        self._effect_timer = QTimer(self)
        self._effect_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._effect_timer.timeout.connect(self._on_effect_tick)
        self._fade = QVariantAnimation(self)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.valueChanged.connect(lambda _v: self.update())
        self._fade.finished.connect(self._on_fade_finished)
        self._apply_size()

    # -- configuration ----------------------------------------------------
    @property
    def diameter(self) -> int:
        return self._diameter

    def set_diameter(self, diameter: int) -> None:
        if diameter != self._diameter:
            c = self.center()
            self._diameter = diameter
            self._apply_size()
            self.move_center(c)

    def _apply_size(self) -> None:
        side = self._diameter + 2 * WINDOW_PAD
        self.setFixedSize(side, side)
        self.update()

    def set_palette_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def set_animation_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        self._fade.stop()
        self._previous = None
        self._restart_effect(keep_phase=True)
        self.update()

    def set_interactive_hint(self, on: bool) -> None:
        if on != self._interactive:
            self._interactive = on
            self.update()

    def set_appearance(self, appearance: OverlayAppearance) -> bool:
        if appearance == self._appearance:
            return False
        old = self._appearance
        self._appearance = appearance
        self.setToolTip(tooltip_html(appearance.tooltip))
        visual_change = old is None or (old.background_color, old.symbol_color, old.symbol_ext) != (
            appearance.background_color, appearance.symbol_color, appearance.symbol_ext)
        if visual_change and old is not None and transition_ms(self._mode) > 0 and self.isVisible():
            self._previous = old
            self._fade.stop()
            self._fade.setDuration(transition_ms(self._mode))
            self._fade.start()
        elif visual_change:
            self._fade.stop()
            self._previous = None
        if old is None or old.effect != appearance.effect:
            self._restart_effect(keep_phase=False)
        self.update()
        return True

    @property
    def appearance(self) -> OverlayAppearance | None:
        return self._appearance

    # -- geometry ---------------------------------------------------------
    def center(self) -> QPoint:
        g = self.geometry()
        return QPoint(g.x() + g.width() // 2, g.y() + g.height() // 2)

    def move_center(self, c: QPoint) -> None:
        side = self.width()
        self.move(c.x() - side // 2, c.y() - side // 2)

    def circle_rect_global(self) -> tuple[int, int, int]:
        """(x, y, diameter) of the visible circle in global logical coordinates."""
        g = self.geometry()
        return g.x() + WINDOW_PAD, g.y() + WINDOW_PAD, self._diameter

    # -- effects ----------------------------------------------------------
    def _effect(self) -> str:
        if self._appearance is None or self._effect_done:
            return EFFECT_NONE
        return self._appearance.effect

    def _restart_effect(self, *, keep_phase: bool) -> None:
        self._effect_timer.stop()
        if not keep_phase:
            self._effect_started = self._clock.elapsed()
        effect = self._appearance.effect if self._appearance else EFFECT_NONE
        self._effect_done = effect == EFFECT_NONE
        self._schedule_effect()

    def _schedule_effect(self) -> None:
        effect = self._effect()
        if effect == EFFECT_NONE or not self.isVisible():
            self._effect_timer.stop()
            return
        interval = frame_interval_ms(effect, self._mode)
        duration = effect_duration_ms(effect, self._mode)
        if interval is not None:
            self._effect_timer.setSingleShot(False)
            self._effect_timer.start(interval)
        elif duration is not None:  # static one-shot (animations off): end after duration
            remaining = duration - (self._clock.elapsed() - self._effect_started)
            self._effect_timer.setSingleShot(True)
            self._effect_timer.start(max(0, int(remaining)))
        else:
            self._effect_timer.stop()

    def _on_effect_tick(self) -> None:
        effect = self._effect()
        duration = effect_duration_ms(effect, self._mode)
        if duration is not None and self._clock.elapsed() - self._effect_started >= duration:
            self._effect_done = True
            self._effect_timer.stop()
        self.update()

    def current_frame(self) -> EffectFrame:
        effect = self._effect()
        if effect == EFFECT_NONE:
            return EffectFrame()
        frame = sample_effect(effect, self._mode, self._clock.elapsed() - self._effect_started)
        return EffectFrame() if frame.finished else frame

    def _on_fade_finished(self) -> None:
        self._previous = None
        self.update()

    def animation_active(self) -> bool:
        return self._effect_timer.isActive() or self._fade.state() == QVariantAnimation.State.Running

    def stop_all(self) -> None:
        self._effect_timer.stop()
        self._fade.stop()
        self._previous = None

    # -- Qt events --------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._schedule_effect()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._effect_timer.stop()
        self._fade.stop()
        self._previous = None
        if self._appearance and self._appearance.effect == EFFECT_CONFIRM:
            self._effect_done = True  # a one-shot is not replayed later
        self._hover = False

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()

    def mousePressEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._press_global = e.globalPosition()
            self._press_center = self.center()
            self._dragging = False
            e.accept()
        else:
            e.ignore()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if self._press_global is None or not (e.buttons() & Qt.MouseButton.LeftButton):
            return
        delta = e.globalPosition() - self._press_global
        if not self._dragging and delta.manhattanLength() >= QApplication.startDragDistance():
            self._dragging = True
            self.dragStarted.emit()
        if self._dragging:
            c = self._press_center + QPoint(int(round(delta.x())), int(round(delta.y())))
            self.dragMoved.emit(c)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if e.button() != Qt.MouseButton.LeftButton or self._press_global is None:
            return
        was_drag = self._dragging
        self._press_global = None
        self._dragging = False
        if was_drag:
            self.dragFinished.emit(self.center())
        elif self.rect().contains(e.position().toPoint()):
            self.clicked.emit()

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self._press_global = None
            self._dragging = False
            self.doubleClicked.emit()

    def contextMenuEvent(self, e) -> None:  # noqa: N802
        self.contextRequested.emit(e.globalPos())

    @property
    def dragging(self) -> bool:
        return self._dragging

    # -- painting ---------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802
        a = self._appearance
        if a is None:
            return
        d = float(self._diameter)
        c = QRectF(WINDOW_PAD, WINDOW_PAD, d, d)
        center = c.center()
        dpr = self.devicePixelRatioF()
        t = float(self._fade.currentValue() or 0.0) if self._previous is not None else 1.0
        prev = self._previous
        bg = blend(prev.background_color, a.background_color, t) if prev else a.background_color
        sym_col = blend(prev.symbol_color, a.symbol_color, t) if prev else a.symbol_color

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_qcolor(bg))
        p.drawEllipse(c)

        frame = self.current_frame()
        if frame.glow_alpha > 0:
            g = QRadialGradient(center, d / 2)
            g.setColorAt(0.0, _qcolor(sym_col, 0.0))
            g.setColorAt(0.62, _qcolor(sym_col, 0.0))
            g.setColorAt(1.0, _qcolor(sym_col, frame.glow_alpha))
            p.setBrush(QBrush(g))
            p.drawEllipse(c)

        size_px = SymbolRenderer.symbol_px(d, dpr)
        box = d * SYMBOL_SCALE
        top_left = QPointF(center.x() - box / 2, center.y() - box / 2)
        if prev is not None and t < 1.0:
            old = self._renderer.symbol_image(prev.background_color, prev.symbol_color, prev.symbol_ext, size_px)
            old.setDevicePixelRatio(dpr)
            p.setOpacity(1.0 - t)
            p.drawImage(top_left, old)
        img = self._renderer.symbol_image(a.background_color, a.symbol_color, a.symbol_ext, size_px)
        img.setDevicePixelRatio(dpr)
        p.setOpacity(t if prev is not None else 1.0)
        p.drawImage(top_left, img)
        p.setOpacity(1.0)

        if frame.ring_alpha > 0.003:
            self._paint_ring(p, c, frame, sym_col)

        # hairline: separates the circle from any desktop background
        if self._interactive:
            pen = QPen(_qcolor(self._palette.accent, 0.95), 1.6)
        else:
            alpha = self._palette.hairline_alpha * (1.6 if self._hover else 1.0)
            pen = QPen(_qcolor(self._palette.hairline, alpha), 1.0)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        hw = pen.widthF() / 2
        p.drawEllipse(c.adjusted(hw, hw, -hw, -hw))
        p.end()

    def _paint_ring(self, p: QPainter, c: QRectF, frame: EffectFrame, color: str) -> None:
        d = c.width()
        w = max(1.5, d * frame.ring_width)
        inset = w / 2 + max(1.5, d * 0.035)
        r = c.adjusted(inset, inset, -inset, -inset)
        if frame.dashed:
            pen = QPen(_qcolor(color, frame.ring_alpha), w)
            circumference = math.pi * r.width()
            seg = circumference / 24.0 / w
            pen.setDashPattern([seg, seg])
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(r)
            return
        if frame.arc_span_deg >= 359.9 or not frame.tail:
            if frame.arc_span_deg < 359.9:
                pen = QPen(_qcolor(color, frame.ring_alpha), w)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawArc(r, int(round((90.0 - frame.arc_start_deg) * 16)), -int(round(frame.arc_span_deg * 16)))
                return
            pen = QPen(_qcolor(color, frame.ring_alpha), w)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(r)
            return
        # Arc moving clockwise; head = start + span, tail fades out.
        head_qt = 90.0 - (frame.arc_start_deg + frame.arc_span_deg)
        grad = QConicalGradient(r.center(), head_qt)
        frac = frame.arc_span_deg / 360.0
        grad.setColorAt(0.0, _qcolor(color, frame.ring_alpha))
        grad.setColorAt(min(0.999, frac), _qcolor(color, 0.0))
        grad.setColorAt(1.0, _qcolor(color, 0.0))
        pen = QPen(QBrush(grad), w)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        start16 = int(round((90.0 - frame.arc_start_deg) * 16))
        span16 = -int(round(frame.arc_span_deg * 16))
        p.drawArc(r, start16, span16)
