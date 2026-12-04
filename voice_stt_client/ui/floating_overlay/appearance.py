"""Host-controlled presentation parameters of the status circle.

The overlay is domain-neutral: the host maps its own states to an
``OverlayAppearance`` (colours, extension layer, a neutral effect identifier
and an optional tooltip). The overlay knows nothing about what a state means.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import normalize_color

__all__ = [
    "EFFECTS", "EFFECT_BREATHE", "EFFECT_CONFIRM", "EFFECT_GLOW", "EFFECT_NONE", "EFFECT_SPIN",
    "InvalidAppearanceError", "OverlayAppearance",
]

#: No effect: static circle, no timer.
EFFECT_NONE = "none"
#: Calm, slowly breathing rim ring (e.g. "waiting").
EFFECT_BREATHE = "breathe"
#: Steady bright rim ring with a very soft inner glow (e.g. "active").
EFFECT_GLOW = "glow"
#: Rotating rim arc (e.g. "busy / working on it").
EFFECT_SPIN = "spin"
#: One-shot positive acknowledgement: ring sweep that fades out, then static.
EFFECT_CONFIRM = "confirm"

EFFECTS: tuple[str, ...] = (EFFECT_NONE, EFFECT_BREATHE, EFFECT_GLOW, EFFECT_SPIN, EFFECT_CONFIRM)

_MAX_TOOLTIP = 500


class InvalidAppearanceError(ValueError):
    """Raised for invalid appearance data; the previous appearance stays active."""


@dataclass(frozen=True)
class OverlayAppearance:
    """Look of the status circle.

    ``background_color`` / ``symbol_color``: ``#RRGGBB`` (normalized upper-case).
    ``symbol_ext``: show the optional diagonal extension of the graphic set.
    ``effect``: one of :data:`EFFECTS`.
    ``tooltip``: optional plain-text status description (rendered as plain text).
    """

    background_color: str
    symbol_color: str
    symbol_ext: bool = False
    effect: str = EFFECT_NONE
    tooltip: str = ""

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "background_color",
                               normalize_color(self.background_color, field="background_color"))
            object.__setattr__(self, "symbol_color", normalize_color(self.symbol_color, field="symbol_color"))
        except ValueError as exc:
            raise InvalidAppearanceError(str(exc)) from None
        if not isinstance(self.symbol_ext, bool):
            raise InvalidAppearanceError(f"symbol_ext: bool erwartet, erhalten {self.symbol_ext!r}")
        if self.effect not in EFFECTS:
            raise InvalidAppearanceError(f"effect: erlaubt sind {', '.join(EFFECTS)}, erhalten {self.effect!r}")
        if not isinstance(self.tooltip, str):
            raise InvalidAppearanceError(f"tooltip: str erwartet, erhalten {self.tooltip!r}")
        if len(self.tooltip) > _MAX_TOOLTIP:
            object.__setattr__(self, "tooltip", self.tooltip[:_MAX_TOOLTIP - 1] + "…")
