"""Floating Overlay Widget – neutral PySide6 status circle with a passive text panel.

Public API (see README.md):

* :func:`create_overlay` / :class:`FloatingOverlay` – the component.
* :class:`OverlayConfig` (+ ``FIELD_SPECS``) – typed, validated configuration.
* :class:`OverlayAppearance` + ``EFFECT_*`` – host-controlled look of the circle.
* :class:`MenuAction`, :class:`MenuSeparator`, :class:`MenuSubmenu`, :class:`OverlayLabels` – host menu model.
* :class:`TranscriptSegment`, :class:`TranscriptSnapshot`, :class:`UpdateResult` – text contract.
"""

from ._version import __version__
from .appearance import (EFFECT_BREATHE, EFFECT_CONFIRM, EFFECT_GLOW, EFFECT_NONE, EFFECT_SPIN, EFFECTS,
                         InvalidAppearanceError, OverlayAppearance)
from .config import (ANIMATIONS_FULL, ANIMATIONS_OFF, ANIMATIONS_REDUCED, DIRECTION_LEFT, DIRECTION_RIGHT,
                     FIELD_SPECS, FLOW_CONTINUOUS, FLOW_CURRENT, FLOW_SEGMENTS, THEME_AUTO, THEME_DARK,
                     THEME_LIGHT, FieldSpec, InvalidConfigError, OverlayConfig)
from .menu import InvalidMenuError, MenuAction, MenuSeparator, MenuSubmenu, OverlayLabels
from .overlay import DEFAULT_APPEARANCE, FloatingOverlay, create_overlay
from .transcript import TranscriptSegment, TranscriptSnapshot, UpdateResult

__all__ = [
    "__version__", "create_overlay", "FloatingOverlay", "DEFAULT_APPEARANCE",
    "OverlayConfig", "FieldSpec", "FIELD_SPECS", "InvalidConfigError",
    "OverlayAppearance", "InvalidAppearanceError", "EFFECTS", "EFFECT_NONE", "EFFECT_BREATHE", "EFFECT_GLOW",
    "EFFECT_SPIN", "EFFECT_CONFIRM",
    "MenuAction", "MenuSeparator", "MenuSubmenu", "OverlayLabels", "InvalidMenuError",
    "TranscriptSegment", "TranscriptSnapshot", "UpdateResult",
    "DIRECTION_LEFT", "DIRECTION_RIGHT", "FLOW_CONTINUOUS", "FLOW_SEGMENTS", "FLOW_CURRENT",
    "ANIMATIONS_FULL", "ANIMATIONS_REDUCED", "ANIMATIONS_OFF", "THEME_AUTO", "THEME_LIGHT", "THEME_DARK",
]
