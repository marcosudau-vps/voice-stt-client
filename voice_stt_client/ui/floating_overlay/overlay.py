"""Public facade: :class:`FloatingOverlay` and :func:`create_overlay`.

The overlay owns presentation state and a bounded UI text buffer only. It has
no runtime, network, hotkeys, persistence, threads or own event loop. All
methods must be called from the Qt GUI thread after a ``QApplication`` exists.
"""

from __future__ import annotations

from typing import Iterable

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontDatabase, QFontMetricsF, QGuiApplication, QScreen
from PySide6.QtWidgets import QApplication, QMenu

from . import native
from .appearance import OverlayAppearance
from .circle_window import CircleWindow
from .config import THEME_AUTO, THEME_DARK, InvalidConfigError, OverlayConfig
from .geometry import PanelPlacement, Rect, choose_work_area, clamp_circle_center, place_panel
from .lifecycle import Lifecycle, OpenReason
from .menu import (OVERLAY_ACTION_PREFIX, InvalidMenuError, MenuAction, MenuEntry, MenuSeparator, MenuSubmenu,
                   OverlayLabels, validate_menu)
from .panel_window import PanelWindow
from .qtscheduler import QtScheduler
from .rendering import SymbolRenderer
from .text_view import build_pieces
from .theme import ThemePalette, palette_for
from .transcript import TranscriptBuffer, TranscriptSegment, TranscriptSnapshot, UpdateResult

__all__ = ["FloatingOverlay", "create_overlay", "DEFAULT_APPEARANCE"]

#: Neutral start appearance (dark circle, white symbol) until the host sets one.
DEFAULT_APPEARANCE = OverlayAppearance("#3A3F47", "#FFFFFF")

_ACT_TOGGLE_TEXT = OVERLAY_ACTION_PREFIX + "toggle_text"
_ACT_INTERACT = OVERLAY_ACTION_PREFIX + "interaction"


class _Sink:
    """Adapter so the lifecycle can notify the overlay without a cycle in the API."""

    def __init__(self, overlay: "FloatingOverlay") -> None:
        self._o = overlay

    def lifecycle_visible_changed(self, visible: bool) -> None:
        self._o._on_visible_changed(visible)

    def lifecycle_expanded_changed(self, expanded: bool, animate: bool) -> None:
        self._o._on_expanded_changed(expanded, animate)

    def lifecycle_interactive_changed(self, interactive: bool) -> None:
        self._o._on_interactive_changed(interactive)


class FloatingOverlay(QObject):
    """Floating status circle with a passive, click-through text panel.

    Signals (all emitted synchronously in the GUI thread):

    * ``actionTriggered(str)`` – host menu action id chosen in the context menu.
    * ``positionChanged(QPoint)`` – circle centre after a user drag or after the
      overlay had to move it to stay reachable (screen removed, DPI change …).
      The host may persist it; the overlay does not.
    * ``circleClicked()`` – single click without drag (no own behaviour).
    * ``visibilityChanged(bool)``, ``expandedChanged(bool)``, ``interactionChanged(bool)``.
    """

    actionTriggered = Signal(str)
    positionChanged = Signal(QPoint)
    circleClicked = Signal()
    visibilityChanged = Signal(bool)
    expandedChanged = Signal(bool)
    interactionChanged = Signal(bool)

    def __init__(self, config: OverlayConfig | None = None, *, appearance: OverlayAppearance | None = None,
                 menu: Iterable[MenuEntry] = (), labels: OverlayLabels | None = None,
                 position: QPoint | tuple[int, int] | None = None, parent: QObject | None = None) -> None:
        app = QApplication.instance()
        if app is None or not isinstance(app, QApplication):
            raise RuntimeError("FloatingOverlay benötigt eine bestehende QApplication")
        if QThread.currentThread() is not app.thread():
            raise RuntimeError("FloatingOverlay nur im GUI-Thread verwenden")
        super().__init__(parent)
        self._config = config if config is not None else OverlayConfig()
        if not isinstance(self._config, OverlayConfig):
            raise InvalidConfigError([f"OverlayConfig erwartet, erhalten {type(config).__name__}"])
        self._labels = labels or OverlayLabels()
        self._menu_entries: tuple[MenuEntry, ...] = validate_menu(menu)
        self._appearance = appearance or DEFAULT_APPEARANCE
        if not isinstance(self._appearance, OverlayAppearance):
            raise TypeError("appearance: OverlayAppearance erwartet")
        self._disposed = False
        self._placement: PanelPlacement | None = None
        self._circle_menu: QMenu | None = None
        self._prev_foreground = 0
        self._palette = self._resolve_palette()

        self._renderer = SymbolRenderer()
        self._buffer = TranscriptBuffer(self._config.max_segments, self._config.max_chars)
        self._scheduler = QtScheduler(self)
        # Coalescing: the buffer is updated synchronously, the viewport once per
        # event-loop pass (a dirty flag, never a growing queue).
        self._sync_pending = False
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(0)
        self._sync_timer.timeout.connect(self.flush)
        self._lifecycle = Lifecycle(self._scheduler, _Sink(self))
        self._circle = CircleWindow(self._renderer, self._palette)
        self._panel = PanelWindow(self._palette, self._labels)

        c = self._circle
        c.dragMoved.connect(self._on_drag_moved)
        c.dragFinished.connect(self._on_drag_finished)
        c.clicked.connect(self._on_circle_clicked)
        c.doubleClicked.connect(self._on_circle_double_clicked)
        c.contextRequested.connect(self._show_circle_menu)
        p = self._panel
        lc = self._lifecycle
        p.hoverEntered.connect(lc.pointer_entered)
        p.hoverLeft.connect(lc.pointer_left)
        p.pointerPressed.connect(lc.pointer_pressed)
        p.pointerReleased.connect(lambda inside: lc.pointer_released(inside=inside))
        p.menuOpened.connect(lc.menu_opened)
        p.menuClosed.connect(lambda inside: lc.menu_closed(pointer_inside=inside))
        p.endInteractionRequested.connect(self.exit_interaction)

        self._app = app
        self._screen_conns: list[tuple[object, object]] = []
        self._connected_screens: set[int] = set()
        self._connect_screens()
        hints = QGuiApplication.styleHints()
        hints.colorSchemeChanged.connect(self._on_color_scheme_changed)

        self._apply_config(self._config, initial=True)
        self._circle.set_appearance(self._appearance)
        if position is None:
            self._center = self._default_center()
        else:
            self._center = self._to_point(position)
        self._center = self._clamped(self._center)
        self._circle.move_center(self._center)

    # ------------------------------------------------------------------ API
    # visibility
    def show(self) -> bool:
        """Show the overlay (circle; text panel if expanded). Returns True on change."""
        if self._disposed:
            return False
        return self._lifecycle.show()

    def hide(self) -> bool:
        """Hide everything; ends interaction and stops all timers/animations."""
        if self._disposed:
            return False
        return self._lifecycle.hide()

    def toggle_visibility(self) -> bool:
        return self.hide() if self.is_visible() else self.show()

    def is_visible(self) -> bool:
        return not self._disposed and self._lifecycle.visible

    # expansion
    def expand(self) -> bool:
        """Manually open the text panel (stays open until closed)."""
        if self._disposed:
            return False
        return self._lifecycle.expand()

    def collapse(self) -> bool:
        if self._disposed:
            return False
        return self._lifecycle.collapse()

    def toggle_expanded(self) -> bool:
        if self._disposed:
            return False
        return self._lifecycle.toggle_expanded()

    def is_expanded(self) -> bool:
        return not self._disposed and self._lifecycle.expanded

    def open_reason(self) -> str | None:
        r = self._lifecycle.open_reason if not self._disposed else None
        return r.value if r else None

    # interaction
    def enter_interaction(self) -> bool:
        """Explicit read/select mode (host action / overlay menu). Opens the panel if needed."""
        if self._disposed:
            return False
        if not self._lifecycle.visible:
            return False
        fg = native.foreground_window()
        if fg not in self._own_hwnds():
            self._prev_foreground = fg
        self._ensure_layout()
        entered = self._lifecycle.enter_interaction(pointer_inside=self._panel_contains_cursor())
        if not self._disposed and not self._lifecycle.interactive:
            self._prev_foreground = 0  # superseded synchronously (e.g. hide in a slot): nothing to restore
        return entered

    def exit_interaction(self) -> bool:
        if self._disposed:
            return False
        return self._lifecycle.exit_interaction()

    def is_interactive(self) -> bool:
        return not self._disposed and self._lifecycle.interactive

    # appearance / config / menu
    def set_appearance(self, appearance: OverlayAppearance) -> bool:
        """Apply a new look. Returns False if identical (no restart of effects)."""
        if self._disposed:
            return False
        if not isinstance(appearance, OverlayAppearance):
            raise TypeError("appearance: OverlayAppearance erwartet")
        self._appearance = appearance
        return self._circle.set_appearance(appearance)

    @property
    def appearance(self) -> OverlayAppearance:
        return self._appearance

    @property
    def config(self) -> OverlayConfig:
        return self._config

    def set_config(self, config: OverlayConfig) -> None:
        """Apply a validated config atomically. Non-``OverlayConfig`` → InvalidConfigError."""
        if self._disposed:
            return
        if not isinstance(config, OverlayConfig):
            raise InvalidConfigError([f"OverlayConfig erwartet, erhalten {type(config).__name__}"])
        self._apply_config(config)

    def set_menu(self, entries: Iterable[MenuEntry]) -> None:
        """Set host menu entries (same model as the tray menu). Raises InvalidMenuError."""
        if self._disposed:
            return
        self._menu_entries = validate_menu(entries)

    @property
    def menu_entries(self) -> tuple[MenuEntry, ...]:
        return self._menu_entries

    def set_labels(self, labels: OverlayLabels) -> None:
        if not isinstance(labels, OverlayLabels):
            raise InvalidMenuError("OverlayLabels erwartet")
        self._labels = labels
        self._panel.labels = labels

    # position
    def set_position(self, center: QPoint | tuple[int, int]) -> QPoint:
        """Place the circle centre (global logical px). Returns the actually used,
        reachable position (may differ if the stored one is off-screen)."""
        if self._disposed:
            return QPoint(self._center)
        self._center = self._clamped(self._to_point(center))
        self._circle.move_center(self._center)
        self._relayout_panel()
        return QPoint(self._center)

    def position(self) -> QPoint:
        return QPoint(self._center)

    # transcript
    def begin_session(self, session_id: str) -> bool:
        """Host confirms the start of real-time transcription of a new session."""
        if self._disposed:
            return False
        if not self._buffer.begin_session(session_id):
            return False
        self._lifecycle.session_started()
        self._sync_text()
        return True

    def update_segment(self, session_id: str, segment_id: str, text: str, *, revision: int | None = None,
                       final: bool = False) -> UpdateResult:
        """Replace (provisional) or confirm (``final=True``) one segment."""
        if self._disposed:
            return UpdateResult.STALE
        segment = TranscriptSegment(segment_id, text, revision, final)
        before = self._buffer.session_id
        result = self._buffer.update(session_id, segment)
        if self._buffer.session_id != before:
            self._lifecycle.session_started()
        if result is UpdateResult.APPLIED:
            self._sync_text()
            if self._buffer.has_text() and session_id == self._buffer.session_id and text.strip():
                self._lifecycle.session_text()
        return result

    def apply_snapshot(self, snapshot: TranscriptSnapshot) -> UpdateResult:
        if self._disposed:
            return UpdateResult.STALE
        before = self._buffer.session_id
        result = self._buffer.apply_snapshot(snapshot)
        if self._buffer.session_id != before:
            self._lifecycle.session_started()
        if result is UpdateResult.APPLIED:
            self._sync_text()
            if any(s.text.strip() for s in snapshot.segments):
                self._lifecycle.session_text()
        return result

    def finish_session(self, session_id: str) -> bool:
        """Host confirms completion incl. processing → linger countdown may start."""
        if self._disposed or session_id != self._buffer.session_id:
            return False
        if not self._lifecycle.session_active:
            return False
        self._lifecycle.session_finished()
        return True

    def clear_transcript(self) -> None:
        if self._disposed:
            return
        self._buffer.clear()
        self._sync_text()

    def transcript_text(self) -> str:
        """Plain text currently held by the viewport (for tests / diagnostics)."""
        if self._disposed:
            return ""
        self.flush()
        return self._panel.view.plain_text()

    def flush(self) -> None:
        """Apply pending text updates to the viewport now.

        Normally not needed: text updates are coalesced and applied in the next
        event-loop pass automatically (bounded work for bursts of updates).
        """
        if self._disposed or not self._sync_pending:
            return
        self._sync_pending = False
        self._sync_timer.stop()
        self._panel.set_pieces(build_pieces(self._buffer.entries(), self._config.text_flow))

    # lifecycle / diagnostics
    def diagnostics(self) -> dict:
        timers = sorted(self._scheduler.active_names()) if not self._disposed else []
        if not self._disposed:
            if self._circle.animation_active():
                timers.append("circle_animation")
            if self._panel.animation_active():
                timers.append("panel_animation")
            if self._sync_timer.isActive():
                timers.append("text_sync")
        return {
            "disposed": self._disposed,
            "visible": self.is_visible(),
            "expanded": self.is_expanded(),
            "open_reason": self.open_reason(),
            "interactive": self.is_interactive(),
            "active_timers": timers,
            "segments": self._buffer.segment_count,
            "chars": self._buffer.char_count,
            "symbol_cache": self._renderer.cache_size,
            "panel_side": self._placement.side if self._placement else None,
            "panel_input_transparent": (self._panel.input_transparent() if not self._disposed else None),
        }

    @property
    def is_disposed(self) -> bool:
        return self._disposed

    def dispose(self) -> None:
        """Stop all timers/animations, close windows, disconnect. Idempotent.

        Does not quit the QApplication or touch host windows.
        """
        if self._disposed:
            return
        # Mark first: API calls from slots of the final interactionChanged(False)
        # (or a nested dispose) are no-ops; the teardown below runs exactly once.
        self._disposed = True
        self._lifecycle.dispose()
        self._scheduler.dispose()
        self._sync_timer.stop()
        self._sync_pending = False
        if self._circle_menu is not None:
            self._circle_menu.close()
        self._panel.close_menu()
        self._circle.stop_all()
        self._panel.stop_all()
        for sig, slot in self._screen_conns:
            try:
                sig.disconnect(slot)  # type: ignore[attr-defined]
            except (RuntimeError, TypeError):
                pass
        self._screen_conns.clear()
        try:
            QGuiApplication.styleHints().colorSchemeChanged.disconnect(self._on_color_scheme_changed)
        except (RuntimeError, TypeError):
            pass
        for w in (self._circle, self._panel):
            w.hide()
            w.deleteLater()
        self._renderer.clear()
        self.blockSignals(True)

    # ---------------------------------------------------------- internals
    def _own_hwnds(self) -> set[int]:
        out = set()
        for w in (self._circle, self._panel):
            if w.windowHandle() is not None:
                out.add(int(w.winId()))
        return out

    def native_handles(self) -> dict[str, int]:
        """HWNDs of the two native surfaces (diagnostics / native tests)."""
        return {"circle": int(self._circle.winId()), "panel": int(self._panel.winId())}

    def _panel_contains_cursor(self) -> bool:
        return self._panel.isVisible() and self._panel.frameGeometry().contains(QCursor.pos())

    @staticmethod
    def _to_point(p: QPoint | tuple[int, int]) -> QPoint:
        if isinstance(p, QPoint):
            return QPoint(p)
        x, y = p
        return QPoint(int(x), int(y))

    def _work_areas(self) -> list[Rect]:
        out = []
        for s in QGuiApplication.screens():
            g = s.availableGeometry()
            out.append(Rect(g.x(), g.y(), g.width(), g.height()))
        return out or [Rect(0, 0, 1280, 720)]

    def _default_center(self) -> QPoint:
        screen = QGuiApplication.primaryScreen()
        g = screen.availableGeometry() if screen else QRect(0, 0, 1280, 720)
        r = self._config.circle_diameter // 2
        return QPoint(g.right() - r - 48, g.bottom() - r - 96)

    def _clamped(self, c: QPoint) -> QPoint:
        x, y = clamp_circle_center(c.x(), c.y(), self._config.circle_diameter, self._work_areas())
        return QPoint(x, y)

    def _resolve_palette(self) -> ThemePalette:
        theme = self._config.theme
        if theme == THEME_AUTO:
            scheme = QGuiApplication.styleHints().colorScheme()
            if scheme == Qt.ColorScheme.Unknown:
                dark = QGuiApplication.palette().window().color().lightness() < 128
            else:
                dark = scheme == Qt.ColorScheme.Dark
        else:
            dark = theme == THEME_DARK
        return palette_for(dark)

    def _on_color_scheme_changed(self, *_args) -> None:
        if not self._disposed and self._config.theme == THEME_AUTO:
            self._apply_style()

    def _font(self) -> QFont:
        cfg = self._config
        font = QFont(cfg.font_family) if cfg.font_family else QFontDatabase.systemFont(
            QFontDatabase.SystemFont.GeneralFont)
        font.setPointSizeF(cfg.font_size_pt)
        font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
        return font

    def line_px(self) -> int:
        fm = QFontMetricsF(self._font())
        return max(1, int(round(fm.lineSpacing() * self._config.line_spacing)))

    def _apply_config(self, cfg: OverlayConfig, *, initial: bool = False) -> None:
        old = self._config
        self._config = cfg
        self._lifecycle.configure(auto_open=cfg.auto_open, auto_close=cfg.auto_close,
                                  linger_ms=cfg.linger_ms, interaction_ms=cfg.interaction_timeout_ms)
        self._buffer.set_limits(cfg.max_segments, cfg.max_chars)
        self._circle.set_animation_mode(cfg.animations)
        if initial or cfg.circle_diameter != old.circle_diameter:
            self._circle.set_diameter(cfg.circle_diameter)
        self._apply_style()
        if not initial:
            moved = False
            if cfg.circle_diameter != old.circle_diameter:
                new_center = self._clamped(self._center)
                self._circle.move_center(new_center)
                if new_center != self._center:
                    self._center = new_center
                    moved = True
            self._sync_text(immediate=True)
            self._relayout_panel()
            if moved and not self._disposed:  # signal last: slots see the finished state
                self.positionChanged.emit(QPoint(self._center))

    def _apply_style(self) -> None:
        cfg = self._config
        self._palette = self._resolve_palette()
        self._circle.set_palette_theme(self._palette)
        text = cfg.text_color or self._palette.text
        panel = cfg.panel_color or self._palette.panel
        self._panel.set_style(palette=self._palette, panel_color=panel, panel_opacity=cfg.panel_opacity,
                              text_color=text, font=self._font(), line_px=self.line_px(),
                              current_weight=cfg.current_weight, older_weight=cfg.older_weight,
                              top_opacity=cfg.older_text_opacity, lines=cfg.visible_lines,
                              padding=cfg.padding, mode=cfg.animations)
        self._relayout_panel()

    def _ensure_layout(self) -> None:
        if self._placement is None:
            self._relayout_panel()

    def _relayout_panel(self) -> None:
        if self._disposed:
            return
        cfg = self._config
        x, y, d = self._circle.circle_rect_global()
        circle = Rect(x, y, d, d)
        area = choose_work_area(circle.cx, circle.cy, self._work_areas())
        height = PanelWindow.panel_height(cfg.visible_lines, self.line_px(), cfg.padding)
        placement = place_panel(circle, area, cfg.panel_width, height, gap=cfg.panel_gap,
                                margin=cfg.screen_margin, preferred=cfg.expand_direction,
                                auto_flip=cfg.auto_flip)
        self._placement = placement
        r = placement.rect
        self._panel.set_panel_geometry(QRect(r.x, r.y, r.w, r.h), placement.side)

    @property
    def placement(self) -> PanelPlacement | None:
        return self._placement

    def _sync_text(self, immediate: bool = False) -> None:
        if self._disposed:
            return
        self._sync_pending = True
        if immediate:
            self.flush()
        elif not self._sync_timer.isActive():
            self._sync_timer.start()

    # -- lifecycle sink ---------------------------------------------------
    def _on_visible_changed(self, visible: bool) -> None:
        if visible:
            self._center = self._clamped(self._center)
            self._circle.move_center(self._center)
            self._circle.show()
            if self._lifecycle.notified_expanded:  # a pending expansion is published separately
                self._relayout_panel()
                self._panel.open_panel(animate=False)
        else:
            if self._circle_menu is not None:
                self._circle_menu.close()
            self._panel.close_panel(animate=False)
            self._circle.hide()
        self.visibilityChanged.emit(visible)

    def _on_expanded_changed(self, expanded: bool, animate: bool) -> None:
        # Reported (not current) visibility: during a hide the panel is closed here
        # already, so a show from a nested slot cannot leave a collapsed panel open.
        if self._lifecycle.notified_visible and not self._disposed:
            if expanded:
                self.flush()
                self._relayout_panel()
                self._panel.open_panel(animate)
            else:
                self._panel.close_panel(animate)
        self.expandedChanged.emit(expanded)

    def _on_interactive_changed(self, interactive: bool) -> None:
        self.flush()
        self._panel.set_interactive(interactive)
        self._circle.set_interactive_hint(interactive)
        if not interactive and self._prev_foreground:
            prev, self._prev_foreground = self._prev_foreground, 0
            native.restore_foreground(prev, self._own_hwnds())
        self.interactionChanged.emit(interactive)

    # -- circle input -----------------------------------------------------
    def _on_drag_moved(self, center: QPoint) -> None:
        if self._disposed:
            return
        self._center = QPoint(center)
        self._circle.move_center(center)
        if self._lifecycle.expanded:
            self._relayout_panel()

    def _on_drag_finished(self, center: QPoint) -> None:
        if self._disposed:
            return
        self._center = self._clamped(center)
        self._circle.move_center(self._center)
        self._relayout_panel()
        self.positionChanged.emit(QPoint(self._center))

    def _on_circle_clicked(self) -> None:
        if not self._disposed:
            self.circleClicked.emit()

    def _on_circle_double_clicked(self) -> None:
        if not self._disposed:
            self.toggle_expanded()

    # -- context menu -----------------------------------------------------
    def build_circle_menu(self) -> QMenu:
        """Build the circle context menu from the host model + overlay entries."""
        menu = QMenu()
        menu.setObjectName("FloatingOverlayMenu")
        self._populate(menu, self._menu_entries)
        if self._menu_entries:
            menu.addSeparator()
        lb = self._labels
        t = menu.addAction(lb.hide_text if self._lifecycle.expanded else lb.show_text)
        t.setData(_ACT_TOGGLE_TEXT)
        i = menu.addAction(lb.end_interaction if self._lifecycle.interactive else lb.start_interaction)
        i.setData(_ACT_INTERACT)
        return menu

    def _populate(self, menu: QMenu, entries: tuple[MenuEntry, ...]) -> None:
        for e in entries:
            if isinstance(e, MenuSeparator):
                menu.addSeparator()
            elif isinstance(e, MenuAction):
                a = menu.addAction(e.label)
                a.setData(e.action_id)
                a.setEnabled(e.enabled)
                a.setCheckable(e.checkable)
                a.setChecked(e.checked)
            elif isinstance(e, MenuSubmenu):
                sub = menu.addMenu(e.label)
                sub.setEnabled(e.enabled)
                self._populate(sub, e.items)

    def _show_circle_menu(self, global_pos: QPoint) -> None:
        if self._disposed or self._circle_menu is not None:
            return
        menu = self.build_circle_menu()
        self._circle_menu = menu
        self._lifecycle.menu_opened()

        def closed() -> None:
            if self._circle_menu is menu:
                self._circle_menu = None
                menu.deleteLater()
                if not self._disposed:
                    self._lifecycle.menu_closed(pointer_inside=self._panel_contains_cursor())

        menu.aboutToHide.connect(closed)
        menu.triggered.connect(self._on_menu_action)
        menu.popup(global_pos)  # non-blocking: no nested event loop

    def _on_menu_action(self, action) -> None:
        if self._disposed:
            return
        action_id = action.data()
        if action_id == _ACT_TOGGLE_TEXT:
            self.toggle_expanded()
        elif action_id == _ACT_INTERACT:
            if self._lifecycle.interactive:
                self.exit_interaction()
            else:
                self.enter_interaction()
        elif isinstance(action_id, str) and action_id:
            self.actionTriggered.emit(action_id)

    # -- screens ----------------------------------------------------------
    def _connect_screens(self) -> None:
        app = self._app
        for sig in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
            sig.connect(self._on_screens_changed)
            self._screen_conns.append((sig, self._on_screens_changed))
        for s in QGuiApplication.screens():
            self._connect_screen(s)

    def _connect_screen(self, s: QScreen) -> None:
        if id(s) in self._connected_screens:
            return
        self._connected_screens.add(id(s))
        for sig in (s.availableGeometryChanged, s.geometryChanged, s.logicalDotsPerInchChanged):
            sig.connect(self._on_screens_changed)
            self._screen_conns.append((sig, self._on_screens_changed))

    def _on_screens_changed(self, *args) -> None:
        if self._disposed:
            return
        if args and isinstance(args[0], QScreen) and args[0] in QGuiApplication.screens():
            self._connect_screen(args[0])
        new_center = self._clamped(self._center)
        self._circle.move_center(new_center)
        moved = new_center != self._center
        self._center = new_center
        self._apply_style()  # font metrics may change with the logical DPI; also re-places the panel
        if moved and not self._disposed:  # signal last: slots see the finished state
            self.positionChanged.emit(QPoint(self._center))


def create_overlay(config: OverlayConfig | None = None, **kwargs) -> FloatingOverlay:
    """Factory: ``create_overlay(OverlayConfig(...), appearance=..., menu=..., position=...)``."""
    return FloatingOverlay(config, **kwargs)
