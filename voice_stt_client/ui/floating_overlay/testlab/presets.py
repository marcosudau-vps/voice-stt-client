"""Demo-only domain presets (NOT part of the neutral component).

These simulate how a later host could project its states onto neutral
``OverlayAppearance`` values. The overlay itself knows none of these names.
Colours are optimized candidates (see ABSCHLUSSBERICHT, "Farbsystem").
"""

from __future__ import annotations

from dataclasses import dataclass

from ..appearance import EFFECT_BREATHE, EFFECT_CONFIRM, EFFECT_GLOW, EFFECT_NONE, EFFECT_SPIN, OverlayAppearance

# Optimized candidate palette (prompt examples in comments)
BLUE_DARK = "#103C85"     # example #103C85
BLUE_LIGHT = "#A9DDF8"    # example #36B9F5 – lighter for contrast to dark orange
GREEN_DARK = "#087A38"    # example #087A38
GREEN_LIGHT = "#9BF0AB"   # example #58EE75 – lighter, same reasoning
ORANGE_DARK = "#B45309"   # example #D97706 – deeper, readable on light blue/green
ORANGE_LIGHT = "#FFC24D"  # example #FFCB55
RED = "#CE2028"
YELLOW = "#FFDD32"
GREY = "#C7CCD2"
WHITE = "#FFFFFF"
DARK = "#202020"

PALETTE = {
    "blau dunkel": BLUE_DARK, "blau hell": BLUE_LIGHT, "grün dunkel": GREEN_DARK, "grün hell": GREEN_LIGHT,
    "orange dunkel": ORANGE_DARK, "orange hell": ORANGE_LIGHT, "rot": RED, "gelb": YELLOW, "grau": GREY,
    "weiß": WHITE, "dunkel": DARK,
}


@dataclass(frozen=True)
class DemoState:
    key: str
    label: str
    group: str
    appearance: OverlayAppearance


def _s(key: str, label: str, group: str, bg: str, fg: str, effect: str = EFFECT_NONE, ext: bool = False) -> DemoState:
    return DemoState(key, label, group, OverlayAppearance(bg, fg, symbol_ext=ext, effect=effect, tooltip=label))


DEMO_STATES: tuple[DemoState, ...] = (
    _s("ww_ready", "Wake Word bereit", "Wake Word", BLUE_DARK, WHITE),
    _s("ww_activation", "Wake Word: wartet auf Sprache", "Wake Word", BLUE_LIGHT, ORANGE_DARK, EFFECT_BREATHE),
    _s("ww_recording", "Wake Word: Aufnahme", "Wake Word", BLUE_LIGHT, ORANGE_LIGHT, EFFECT_GLOW),
    _s("ww_followup", "Wake Word: Followup / wartet wieder", "Wake Word", BLUE_LIGHT, ORANGE_DARK, EFFECT_BREATHE),
    _s("ww_processing", "Wake Word: Verarbeitung ausstehend", "Wake Word", BLUE_DARK, ORANGE_DARK, EFFECT_SPIN),
    _s("ww_confirmed", "Wake Word: wieder betriebsbereit (bestätigt)", "Wake Word", BLUE_DARK, WHITE,
       EFFECT_CONFIRM),
    _s("hk_ready", "Hotkey-only bereit", "Hotkey", GREEN_DARK, WHITE),
    _s("hk_activation", "Hotkey: wartet auf Sprache", "Hotkey", GREEN_LIGHT, ORANGE_DARK, EFFECT_BREATHE),
    _s("hk_recording", "Hotkey: Aufnahme", "Hotkey", GREEN_LIGHT, ORANGE_LIGHT, EFFECT_GLOW),
    _s("hk_followup", "Hotkey: Followup", "Hotkey", GREEN_LIGHT, ORANGE_DARK, EFFECT_BREATHE),
    _s("hk_processing", "Hotkey: Verarbeitung ausstehend", "Hotkey", GREEN_DARK, ORANGE_DARK, EFFECT_SPIN),
    _s("hk_confirmed", "Hotkey: wieder betriebsbereit (bestätigt)", "Hotkey", GREEN_DARK, WHITE, EFFECT_CONFIRM),
    _s("not_ready", "Nicht betriebsbereit / Reconnect", "System", YELLOW, DARK, EFFECT_SPIN),
    _s("fatal", "Fataler Fehler – Neustart erforderlich", "System", RED, WHITE),
    _s("muted", "Bewusst deaktiviert (Mute)", "System", GREY, RED, ext=True),
)

STATES_BY_KEY = {s.key: s for s in DEMO_STATES}
