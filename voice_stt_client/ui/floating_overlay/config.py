"""Typed, validated configuration contract of the overlay.

``OverlayConfig`` is an immutable dataclass. Every instance is fully validated
in ``__post_init__``; an invalid value raises :class:`InvalidConfigError` that
lists *all* offending fields. Because instances are frozen and validation
happens before an instance exists, applying a configuration is atomic: either
the whole new configuration is accepted or the widget keeps the old one.

The widget never stores the configuration itself (no settings engine, no
persistence). The host owns persistence and passes a config object in.

``FIELD_SPECS`` documents default, range, unit and meaning of every field and
is used by the README table and by the test lab to build its controls.
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping

__all__ = [
    "ANIMATIONS_FULL", "ANIMATIONS_OFF", "ANIMATIONS_REDUCED", "DIRECTION_LEFT", "DIRECTION_RIGHT",
    "FIELD_SPECS", "FLOW_CONTINUOUS", "FLOW_CURRENT", "FLOW_SEGMENTS", "FieldSpec",
    "InvalidConfigError", "OverlayConfig", "THEME_AUTO", "THEME_DARK", "THEME_LIGHT",
    "normalize_color",
]

DIRECTION_RIGHT = "right"
DIRECTION_LEFT = "left"
FLOW_CONTINUOUS = "continuous"
FLOW_SEGMENTS = "segments"
FLOW_CURRENT = "current"
ANIMATIONS_FULL = "full"
ANIMATIONS_REDUCED = "reduced"
ANIMATIONS_OFF = "off"
THEME_AUTO = "auto"
THEME_LIGHT = "light"
THEME_DARK = "dark"

_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}")


class InvalidConfigError(ValueError):
    """Raised for an invalid configuration. ``errors`` lists one message per field."""

    def __init__(self, errors: list[str] | tuple[str, ...]) -> None:
        self.errors = tuple(errors)
        super().__init__("Ungültige Overlay-Konfiguration: " + "; ".join(self.errors))


def normalize_color(value: object, *, field: str = "color") -> str:
    """Return ``#RRGGBB`` upper-case or raise ``ValueError`` (no silent fallback)."""
    if not isinstance(value, str) or not _HEX_RE.fullmatch(value):
        raise ValueError(f"{field}: Farbe muss '#RRGGBB' sein, erhalten: {value!r}")
    return value.upper()


@dataclass(frozen=True)
class FieldSpec:
    """Documentation and validation data of one configuration field."""

    name: str
    group: str
    kind: str  # "int", "float", "bool", "choice", "color?", "str"
    default: Any
    minimum: float | None = None
    maximum: float | None = None
    unit: str = ""
    choices: tuple[str, ...] = ()
    description: str = ""


_G_GENERAL = "Allgemein"
_G_LAYOUT = "Textlayout"
_G_TYPO = "Typografie"
_G_LOOK = "Darstellung"
_G_BEHAVIOR = "Verhalten"

_SPECS: tuple[FieldSpec, ...] = (
    # --- Allgemein ---------------------------------------------------------
    FieldSpec("circle_diameter", _G_GENERAL, "int", 80, 40, 160, "px (logisch)",
              description="Durchmesser des Statuskreises (Münzgröße als Orientierung)."),
    FieldSpec("expand_direction", _G_GENERAL, "choice", DIRECTION_RIGHT,
              choices=(DIRECTION_RIGHT, DIRECTION_LEFT),
              description="Bevorzugte Ausklapprichtung des Textbereichs."),
    FieldSpec("auto_flip", _G_GENERAL, "bool", True,
              description="Bei Platzmangel auf die Gegenseite ausweichen."),
    FieldSpec("panel_gap", _G_GENERAL, "int", 8, 0, 48, "px (logisch)",
              description="Abstand zwischen Kreis und Textbereich."),
    FieldSpec("screen_margin", _G_GENERAL, "int", 8, 0, 64, "px (logisch)",
              description="Mindestabstand des Textbereichs zum Rand der Arbeitsfläche."),
    # --- Textlayout --------------------------------------------------------
    FieldSpec("panel_width", _G_LAYOUT, "int", 400, 180, 1000, "px (logisch)",
              description="Gewünschte Breite des Textbereichs; die Arbeitsfläche begrenzt sie."),
    FieldSpec("visible_lines", _G_LAYOUT, "int", 4, 1, 12, "Zeilen",
              description="Höhe des festen Text-Viewports in Zeilen."),
    FieldSpec("text_flow", _G_LAYOUT, "choice", FLOW_CONTINUOUS,
              choices=(FLOW_CONTINUOUS, FLOW_SEGMENTS, FLOW_CURRENT),
              description="fortlaufend / segmentweise (Absätze) / nur aktuelles Segment."),
    FieldSpec("line_spacing", _G_LAYOUT, "float", 1.25, 1.0, 2.0, "Faktor",
              description="Zeilenhöhe relativ zur Schrift-Zeilenhöhe."),
    FieldSpec("padding", _G_LAYOUT, "int", 14, 4, 40, "px (logisch)",
              description="Innenabstand des Textbereichs."),
    # --- Typografie --------------------------------------------------------
    FieldSpec("font_family", _G_TYPO, "str", "",
              description="Schriftfamilie; leer = Systemschrift."),
    FieldSpec("font_size_pt", _G_TYPO, "float", 14.0, 8.0, 36.0, "pt",
              description="Schriftgröße in Punkten (folgt der System-DPI)."),
    FieldSpec("current_weight", _G_TYPO, "int", 600, 100, 900, "Gewicht",
              description="Schriftstärke des aktuellen Segments (600 = Semibold)."),
    FieldSpec("older_weight", _G_TYPO, "int", 400, 100, 900, "Gewicht",
              description="Schriftstärke älterer Segmente (400 = Regular)."),
    FieldSpec("text_color", _G_TYPO, "color?", None,
              description="Textfarbe '#RRGGBB'; None = automatisch aus dem Theme."),
    # --- Darstellung -------------------------------------------------------
    FieldSpec("older_text_opacity", _G_LOOK, "float", 0.30, 0.0, 1.0, "Anteil",
              description="Deckkraft des Textes am oberen Viewport-Rand (sanfter Fade nach oben)."),
    FieldSpec("panel_color", _G_LOOK, "color?", None,
              description="Hintergrundfarbe des Textbereichs; None = automatisch aus dem Theme."),
    FieldSpec("panel_opacity", _G_LOOK, "float", 0.88, 0.0, 1.0, "Anteil",
              description="Deckkraft des Texthintergrunds (Textdeckkraft unabhängig)."),
    FieldSpec("animations", _G_LOOK, "choice", ANIMATIONS_FULL,
              choices=(ANIMATIONS_FULL, ANIMATIONS_REDUCED, ANIMATIONS_OFF),
              description="Animationen vollständig / reduziert / aus (Information bleibt erhalten)."),
    FieldSpec("theme", _G_LOOK, "choice", THEME_AUTO, choices=(THEME_AUTO, THEME_LIGHT, THEME_DARK),
              description="auto folgt dem System-Hell/Dunkel-Modus."),
    # --- Verhalten ---------------------------------------------------------
    FieldSpec("auto_open", _G_BEHAVIOR, "bool", True,
              description="Textbereich bei erstem Echtzeittext einer Sitzung automatisch öffnen."),
    FieldSpec("auto_close", _G_BEHAVIOR, "bool", True,
              description="Geöffneten Textbereich nach bestätigtem Diktatabschluss und Nachlaufzeit schließen."),
    FieldSpec("linger_s", _G_BEHAVIOR, "float", 5.0, 0.0, 60.0, "s",
              description="Nachlaufzeit nach Host-bestätigtem Sitzungsabschluss."),
    FieldSpec("interaction_timeout_s", _G_BEHAVIOR, "float", 5.0, 1.0, 30.0, "s",
              description="Countdown nach Verlassen des Textbereichs im Interaktionsmodus."),
    FieldSpec("max_segments", _G_BEHAVIOR, "int", 50, 1, 500, "Segmente",
              description="Begrenzter Anzeige-/Scrollpuffer."),
    FieldSpec("max_chars", _G_BEHAVIOR, "int", 20000, 200, 200000, "Zeichen",
              description="Zusätzliche Zeichengrenze des Puffers (Speichergrenze)."),
)

FIELD_SPECS: dict[str, FieldSpec] = {s.name: s for s in _SPECS}


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: object) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)) and math.isfinite(float(v))


def _check(spec: FieldSpec, value: object) -> tuple[object, str | None]:
    """Return (normalized value, error message or None)."""
    n = spec.name
    if spec.kind == "bool":
        return value, None if isinstance(value, bool) else f"{n}: bool erwartet, erhalten {value!r}"
    if spec.kind == "int":
        if not _is_int(value):
            return value, f"{n}: Ganzzahl erwartet, erhalten {value!r}"
    elif spec.kind == "float":
        if not _is_number(value):
            return value, f"{n}: endliche Zahl erwartet, erhalten {value!r}"
        value = float(value)  # type: ignore[arg-type]
    elif spec.kind == "choice":
        if value not in spec.choices:
            return value, f"{n}: erlaubt sind {', '.join(spec.choices)}, erhalten {value!r}"
        return value, None
    elif spec.kind == "color?":
        if value is None:
            return None, None
        try:
            return normalize_color(value, field=n), None
        except ValueError as exc:
            return value, str(exc)
    elif spec.kind == "str":
        if not isinstance(value, str) or len(value) > 200 or any(c in value for c in "\r\n\x00"):
            return value, f"{n}: einzeilige Zeichenkette (max. 200 Zeichen) erwartet, erhalten {value!r}"
        return value.strip(), None
    if spec.minimum is not None and value < spec.minimum:  # type: ignore[operator]
        return value, f"{n}: Minimum {spec.minimum} {spec.unit}, erhalten {value!r}"
    if spec.maximum is not None and value > spec.maximum:  # type: ignore[operator]
        return value, f"{n}: Maximum {spec.maximum} {spec.unit}, erhalten {value!r}"
    return value, None


@dataclass(frozen=True)
class OverlayConfig:
    """Immutable, validated overlay configuration (see ``FIELD_SPECS``)."""

    circle_diameter: int = 80
    expand_direction: str = DIRECTION_RIGHT
    auto_flip: bool = True
    panel_gap: int = 8
    screen_margin: int = 8
    panel_width: int = 400
    visible_lines: int = 4
    text_flow: str = FLOW_CONTINUOUS
    line_spacing: float = 1.25
    padding: int = 14
    font_family: str = ""
    font_size_pt: float = 14.0
    current_weight: int = 600
    older_weight: int = 400
    text_color: str | None = None
    older_text_opacity: float = 0.30
    panel_color: str | None = None
    panel_opacity: float = 0.88
    animations: str = ANIMATIONS_FULL
    theme: str = THEME_AUTO
    auto_open: bool = True
    auto_close: bool = True
    linger_s: float = 5.0
    interaction_timeout_s: float = 5.0
    max_segments: int = 50
    max_chars: int = 20000

    def __post_init__(self) -> None:
        errors: list[str] = []
        for f in dataclasses.fields(self):
            value, err = _check(FIELD_SPECS[f.name], getattr(self, f.name))
            if err:
                errors.append(err)
            else:
                object.__setattr__(self, f.name, value)
        if errors:
            raise InvalidConfigError(errors)

    # -- convenience -------------------------------------------------------
    def with_changes(self, **changes: Any) -> "OverlayConfig":
        """Return a new validated config; raises ``InvalidConfigError`` (self unchanged)."""
        unknown = [k for k in changes if k not in FIELD_SPECS]
        if unknown:
            raise InvalidConfigError([f"{k}: unbekanntes Feld" for k in unknown])
        return dataclasses.replace(self, **changes)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "OverlayConfig":
        """Build from a mapping (e.g. host settings). Unknown keys are rejected."""
        if not isinstance(data, Mapping):
            raise InvalidConfigError([f"Mapping erwartet, erhalten {type(data).__name__}"])
        return cls().with_changes(**dict(data))

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @property
    def linger_ms(self) -> int:
        return int(round(self.linger_s * 1000))

    @property
    def interaction_timeout_ms(self) -> int:
        return int(round(self.interaction_timeout_s * 1000))
