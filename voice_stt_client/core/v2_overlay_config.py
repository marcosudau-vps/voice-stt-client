"""Client-owned preferences for the released floating overlay."""

from dataclasses import dataclass, field
import re


@dataclass(frozen=True)
class Preference:
    label: str
    kind: str
    default: object
    minimum: float | None = None
    maximum: float | None = None
    unit: str = ''
    choices: tuple[str, ...] = ()
    description: str = ''

    def accepts(self, value):
        if self.kind == 'bool':
            return type(value) is bool
        if self.kind == 'int':
            return type(value) is int and self.minimum <= value <= self.maximum
        if self.kind == 'float':
            return type(value) in (int, float) and self.minimum <= value <= self.maximum
        if self.kind == 'choice':
            return value in self.choices
        if self.kind == 'color?':
            return value is None or isinstance(value, str) and re.fullmatch(r'#[0-9A-Fa-f]{6}', value) is not None
        return isinstance(value, str) and len(value) <= 200 and not any(c in value for c in '\r\n\x00')


# Persisted UI schema, qualified against Floating Overlay Widget 0.1.1.
# The headless application can read and validate it without loading Qt.
OVERLAY_PREFERENCES = {
    'circle_diameter': Preference('Kreisdurchmesser', 'int', 80, 40, 160, 'px (logisch)'),
    'expand_direction': Preference('Ausklappseite', 'choice', 'right', choices=('right', 'left')),
    'auto_flip': Preference('Bei Platzmangel ausweichen', 'bool', True,
                            description='Verwendet bei Platzmangel die andere Seite des Statuskreises.'),
    'panel_gap': Preference('Abstand zum Kreis', 'int', 8, 0, 48, 'px (logisch)'),
    'screen_margin': Preference('Bildschirmrandabstand', 'int', 8, 0, 64, 'px (logisch)'),
    'panel_width': Preference('Textbreite', 'int', 400, 180, 1000, 'px (logisch)'),
    'visible_lines': Preference('Sichtbare Zeilen', 'int', 4, 1, 12, 'Zeilen'),
    'text_flow': Preference('Textfluss', 'choice', 'continuous', choices=('continuous', 'segments', 'current')),
    'line_spacing': Preference('Zeilenabstand', 'float', 1.25, 1.0, 2.0, 'Faktor'),
    'padding': Preference('Innenabstand', 'int', 14, 4, 40, 'px (logisch)'),
    'font_family': Preference('Schriftfamilie', 'str', '', description='Leer verwendet die Systemschrift.'),
    'font_size_pt': Preference('Schriftgröße', 'float', 14.0, 8.0, 36.0, 'pt'),
    'current_weight': Preference('Schriftstärke aktuell', 'int', 600, 100, 900, 'Gewicht'),
    'older_weight': Preference('Schriftstärke älterer Texte', 'int', 400, 100, 900, 'Gewicht'),
    'text_color': Preference('Textfarbe', 'color?', None, description='Leer verwendet die Farbe des Farbschemas.'),
    'older_text_opacity': Preference('Deckkraft älterer Texte', 'float', 0.30, 0.0, 1.0, 'Anteil'),
    'panel_color': Preference('Hintergrundfarbe', 'color?', None,
                              description='Leer verwendet die Hintergrundfarbe des Farbschemas.'),
    'panel_opacity': Preference('Hintergrunddeckkraft', 'float', 0.88, 0.0, 1.0, 'Anteil'),
    'animations': Preference('Animationen', 'choice', 'full', choices=('full', 'reduced', 'off')),
    'theme': Preference('Farbschema', 'choice', 'auto', choices=('auto', 'light', 'dark')),
    'auto_open': Preference('Automatisch ausklappen', 'bool', True,
                             description='Öffnet die Textfläche beim ersten Text einer neuen Sitzung.'),
    'auto_close': Preference('Automatisch einklappen', 'bool', True,
                              description='Schließt eine automatisch geöffnete Textfläche nach dem Nachlauf.'),
    'linger_s': Preference('Nachlaufzeit', 'float', 5.0, 0.0, 60.0, 's'),
    'interaction_timeout_s': Preference('Lesemodus nach Verlassen beenden', 'float', 5.0, 1.0, 30.0, 's'),
    'max_segments': Preference('Segmentpuffer', 'int', 50, 1, 500, 'Segmente'),
    'max_chars': Preference('Zeichenpuffer', 'int', 20000, 200, 200000, 'Zeichen'),
}


def _defaults() -> dict:
    return {name: spec.default for name, spec in OVERLAY_PREFERENCES.items()}


@dataclass
class V2OverlayConfig:
    visible: bool = True
    show_realtime_text: bool = True
    expanded: bool = False
    center: tuple[int, int] | None = None
    appearance: dict = field(default_factory=_defaults)

    def validate(self) -> None:
        for name in ('visible', 'show_realtime_text', 'expanded'):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f'v2_overlay.{name} must be a boolean')
        if self.center is not None and (not isinstance(self.center, (list, tuple))
                or len(self.center) != 2 or any(type(coord) is not int for coord in self.center)
                or any(not -(2**31) <= coord < 2**31 for coord in self.center)):
            raise ValueError('v2_overlay.center must be a pair of Qt screen coordinates')
        if not isinstance(self.appearance, dict) or self.appearance.keys() != OVERLAY_PREFERENCES.keys():
            raise ValueError('v2_overlay.appearance must contain the supported properties')
        for key, value in self.appearance.items():
            if not OVERLAY_PREFERENCES[key].accepts(value):
                raise ValueError(f'v2_overlay.appearance.{key} has an invalid value')

    @classmethod
    def from_legacy(cls, legacy, raw=None):
        """Migrate V1 customizations while keeping the qualified V2 factory defaults."""
        if raw is not None:
            if not isinstance(raw, dict):
                raise ValueError('v2_overlay must be a mapping')
            appearance = raw.get('appearance', {})
            if not isinstance(appearance, dict):
                raise ValueError('v2_overlay.appearance must be a mapping')
            values = dict(raw, appearance={**_defaults(), **appearance})
            if isinstance(values.get('center'), list):
                values['center'] = tuple(values['center'])
            return cls(**values)

        defaults = type(legacy)()
        config = cls(visible=legacy.enabled, show_realtime_text=legacy.show_realtime_text)
        for old, new, value in (
            ('width', 'panel_width', min(1000, max(180, legacy.width))),
            ('max_height', 'visible_lines', min(12, max(1, round(legacy.max_height / 30)))),
            ('opacity', 'panel_opacity', legacy.opacity),
            ('fade_after', 'linger_s', min(60, legacy.fade_after)),
            ('font_size', 'font_size_pt', min(36, max(8, legacy.font_size))),
            ('font_family', 'font_family', legacy.font_family or ''),
            ('background_color', 'panel_color', legacy.background_color),
            ('text_color', 'text_color', legacy.text_color),
        ):
            if getattr(legacy, old) != getattr(defaults, old):
                config.appearance[new] = value
        return config
