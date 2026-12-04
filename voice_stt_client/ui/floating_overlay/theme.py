"""Colour helpers and light/dark theme palettes (pure, no Qt).

Contrast figures are WCAG 2.x relative-luminance contrast ratios. For
non-text graphics WCAG 1.4.11 asks for >= 3:1.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "ThemePalette", "DARK", "LIGHT", "blend", "contrast_ratio", "hex_to_rgb", "needs_symbol_contour",
    "relative_luminance", "rgb_to_hex", "symbol_contour_alpha", "symbol_contour_color", "palette_for",
]

#: Below this symbol/background contrast the overlay adds a soft contour
#: (built from the engine's own symbol mask) around the symbol.
CONTOUR_THRESHOLD = 3.0


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    v = value.lstrip("#")
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def rgb_to_hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{max(0, min(255, int(round(c)))):02X}" for c in rgb)


def blend(a: str, b: str, t: float) -> str:
    """Linear sRGB blend from ``a`` (t=0) to ``b`` (t=1)."""
    ra, rb = hex_to_rgb(a), hex_to_rgb(b)
    return rgb_to_hex(tuple(x + (y - x) * t for x, y in zip(ra, rb)))  # type: ignore[arg-type]


def relative_luminance(value: str) -> float:
    def lin(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in hex_to_rgb(value))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    la, lb = relative_luminance(a), relative_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def needs_symbol_contour(symbol: str, background: str) -> bool:
    return contrast_ratio(symbol, background) < CONTOUR_THRESHOLD


#: Contour opacity range; the smallest opacity that reaches the target contrast is used.
CONTOUR_MIN_ALPHA = 0.35
CONTOUR_MAX_ALPHA = 0.9
CONTOUR_TARGET = 3.2


def symbol_contour_alpha(symbol: str, background: str) -> float:
    """Smallest contour opacity giving >= CONTOUR_TARGET symbol/edge contrast (capped)."""
    color = symbol_contour_color(symbol)
    alpha = CONTOUR_MIN_ALPHA
    while alpha < CONTOUR_MAX_ALPHA and contrast_ratio(symbol, blend(background, color, alpha)) < CONTOUR_TARGET:
        alpha = round(alpha + 0.05, 2)
    return min(alpha, CONTOUR_MAX_ALPHA)


def symbol_contour_color(symbol: str) -> str:
    """Dark or light contour, whichever separates better from the symbol."""
    dark, light = "#1B1B1F", "#FFFFFF"
    return dark if contrast_ratio(symbol, dark) >= contrast_ratio(symbol, light) else light


@dataclass(frozen=True)
class ThemePalette:
    name: str
    panel: str          # text panel background
    text: str           # text colour
    hairline: str       # outline of circle and panel (#RRGGBB)
    hairline_alpha: float
    accent: str         # interaction mode accent
    desktop_reference: str  # typical desktop/background colour of this theme (for contrast proofs)


DARK = ThemePalette("dark", panel="#16181D", text="#F2F4F8", hairline="#FFFFFF", hairline_alpha=0.20,
                    accent="#7AB8FF", desktop_reference="#202020")
LIGHT = ThemePalette("light", panel="#FAFAFC", text="#15171C", hairline="#000000", hairline_alpha=0.22,
                     accent="#1F6FEB", desktop_reference="#F3F3F3")


def palette_for(dark: bool) -> ThemePalette:
    return DARK if dark else LIGHT
