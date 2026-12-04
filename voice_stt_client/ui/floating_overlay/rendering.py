"""Circle composition on top of the Dynamic Icon Engine's static render base.

Only the engine's public, static contract is used:
``GraphicSet.load_default()`` and ``IconRenderer.render_image(IconAppearance(...),
size, background_opacity=...)`` with the engine's default graphic set (no
``CircleProfile``; engine 0.2.0 keeps this path unchanged). The engine's
``IconController`` is deliberately *not* used (known re-entrancy defect in
engine 0.1.0; the static contract suffices).

The engine renders a square; the overlay composes it circularly: the symbol
(rendered with ``background_opacity=0``) sits centred in a square inscribed in
the circle, so the symbol is never clipped. The circle background, rim
effects and the optional contrast contour are the overlay's own UI layers.
The contour is derived from the same engine mask (rendered in a contour
colour) – no new graphic, no copy of engine code.
"""

from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QPointF
from PySide6.QtGui import QImage, QPainter

from dynamic_icon_engine import GraphicSet, IconAppearance, IconRenderer

from .theme import needs_symbol_contour, symbol_contour_alpha, symbol_contour_color

__all__ = ["SYMBOL_SCALE", "SymbolRenderer"]

#: Edge length of the engine square relative to the circle diameter.
#: 0.66 < 1/sqrt(2): the square (and thus the symbol) stays inside the circle.
SYMBOL_SCALE = 0.66
_CACHE_LIMIT = 24


class SymbolRenderer:
    """Bounded cache of composed symbol images (device pixels, premultiplied)."""

    def __init__(self, graphic_set: GraphicSet | None = None) -> None:
        self._graphic_set = graphic_set if graphic_set is not None else GraphicSet.load_default()
        # Only a tiny prepared size; render_image() works with any size.
        self._engine = IconRenderer(self._graphic_set, sizes=(32,), max_cached_icons=0)
        self._cache: OrderedDict[tuple, QImage] = OrderedDict()
        self.render_count = 0

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def has_symbol_ext(self) -> bool:
        return self._graphic_set.has_symbol_ext

    def clear(self) -> None:
        self._cache.clear()
        self._engine.clear_cache()

    @staticmethod
    def symbol_px(diameter: float, dpr: float) -> int:
        return max(8, int(round(diameter * SYMBOL_SCALE * dpr)))

    def symbol_image(self, background: str, symbol: str, symbol_ext: bool, size_px: int,
                     contour: bool = True) -> QImage:
        use_contour = contour and needs_symbol_contour(symbol, background)
        key = (background if use_contour else "", symbol, symbol_ext, size_px, use_contour)
        img = self._cache.get(key)
        if img is not None:
            self._cache.move_to_end(key)
            return img
        appearance = IconAppearance(background, symbol, symbol_ext=symbol_ext)
        fg = self._engine.render_image(appearance, size_px, background_opacity=0.0)
        self.render_count += 1
        if use_contour:
            outline = self._engine.render_image(
                IconAppearance(background, symbol_contour_color(symbol), symbol_ext=symbol_ext),
                size_px, background_opacity=0.0)
            fmt = QImage.Format.Format_ARGB32_Premultiplied
            ring = QImage(size_px, size_px, fmt)
            ring.fill(0)
            p = QPainter(ring)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            o = max(1.0, size_px * 0.016)
            for dx, dy in ((-o, 0), (o, 0), (0, -o), (0, o), (-o * .7, -o * .7), (o * .7, -o * .7),
                           (-o * .7, o * .7), (o * .7, o * .7)):
                p.drawImage(QPointF(dx, dy), outline)
            p.end()
            img = QImage(size_px, size_px, fmt)
            img.fill(0)
            p = QPainter(img)
            p.setOpacity(symbol_contour_alpha(symbol, background))
            p.drawImage(0, 0, ring)
            p.setOpacity(1.0)
            p.drawImage(0, 0, fg)
            p.end()
        else:
            img = fg
        self._cache[key] = img
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.popitem(last=False)
        return img
