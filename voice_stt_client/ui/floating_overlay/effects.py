"""Neutral circle effects as pure functions of elapsed time (deterministic).

All effects live *inside* the circle (rim ring / arc / soft inner glow), so
they never enlarge the hit area or cover other windows. Every effect has a
full, a reduced and an "off" variant; "off" is static but keeps the
information (each effect stays distinguishable by its static ring style).

``frame_interval_ms`` returns ``None`` for static frames → no timer at all.
Values are sampled from monotonic elapsed time, never from counted ticks.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .appearance import EFFECT_BREATHE, EFFECT_CONFIRM, EFFECT_GLOW, EFFECT_NONE, EFFECT_SPIN
from .config import ANIMATIONS_FULL, ANIMATIONS_OFF, ANIMATIONS_REDUCED

__all__ = ["EffectFrame", "effect_duration_ms", "frame_interval_ms", "sample_effect",
           "transition_ms", "panel_open_ms", "panel_close_ms"]


@dataclass(frozen=True)
class EffectFrame:
    ring_alpha: float = 0.0       # rim ring opacity (0 = no ring)
    ring_width: float = 0.0       # relative to diameter
    arc_start_deg: float = 0.0    # for arcs: start angle (clockwise from 12 o'clock)
    arc_span_deg: float = 360.0   # 360 = full ring
    dashed: bool = False          # static "busy" indicator when animations are off
    tail: bool = False            # arc with fading tail (spinner) instead of a solid arc
    glow_alpha: float = 0.0       # soft inner glow
    finished: bool = False        # one-shot effects: done → static


_NONE = EffectFrame()

# period / frame interval per (effect, mode)
_BREATHE_PERIOD = {ANIMATIONS_FULL: 2800, ANIMATIONS_REDUCED: 3600}
_GLOW_PERIOD = 2400
_SPIN_PERIOD = {ANIMATIONS_FULL: 1400, ANIMATIONS_REDUCED: 2800}
_INTERVAL = {ANIMATIONS_FULL: 33, ANIMATIONS_REDUCED: 66}
_CONFIRM = {ANIMATIONS_FULL: 1200, ANIMATIONS_REDUCED: 700, ANIMATIONS_OFF: 1400}


def _cos01(t_ms: float, period: float) -> float:
    """0 → 1 → 0 smooth over one period."""
    return 0.5 - 0.5 * math.cos(2 * math.pi * (t_ms % period) / period)


def _ease_out_cubic(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 3


def frame_interval_ms(effect: str, mode: str) -> int | None:
    if effect == EFFECT_NONE or mode == ANIMATIONS_OFF:
        return None
    if effect == EFFECT_GLOW and mode == ANIMATIONS_REDUCED:
        return None
    return _INTERVAL[mode]


def effect_duration_ms(effect: str, mode: str) -> int | None:
    """Total duration of one-shot effects (``None`` = continuous/static)."""
    return _CONFIRM[mode] if effect == EFFECT_CONFIRM else None


def sample_effect(effect: str, mode: str, elapsed_ms: float) -> EffectFrame:
    t = max(0.0, float(elapsed_ms))
    if effect == EFFECT_NONE:
        return _NONE
    if effect == EFFECT_BREATHE:
        if mode == ANIMATIONS_OFF:
            return EffectFrame(ring_alpha=0.55, ring_width=0.035)
        lo, hi = (0.22, 0.75) if mode == ANIMATIONS_FULL else (0.38, 0.62)
        return EffectFrame(ring_alpha=lo + (hi - lo) * _cos01(t, _BREATHE_PERIOD[mode]), ring_width=0.035)
    if effect == EFFECT_GLOW:
        if mode == ANIMATIONS_FULL:
            return EffectFrame(ring_alpha=0.92, ring_width=0.05, glow_alpha=0.10 + 0.10 * _cos01(t, _GLOW_PERIOD))
        return EffectFrame(ring_alpha=0.92, ring_width=0.05, glow_alpha=0.14)
    if effect == EFFECT_SPIN:
        if mode == ANIMATIONS_OFF:
            return EffectFrame(ring_alpha=0.85, ring_width=0.04, dashed=True)
        period = _SPIN_PERIOD[mode]
        return EffectFrame(ring_alpha=0.9, ring_width=0.045, arc_start_deg=360.0 * (t % period) / period,
                           arc_span_deg=110.0, tail=True)
    if effect == EFFECT_CONFIRM:
        total = _CONFIRM[mode]
        if t >= total:
            return EffectFrame(finished=True)
        if mode == ANIMATIONS_OFF:
            return EffectFrame(ring_alpha=0.9, ring_width=0.05)
        if mode == ANIMATIONS_REDUCED:
            return EffectFrame(ring_alpha=0.9 * math.sin(math.pi * t / total), ring_width=0.05)
        sweep = 700.0
        if t < sweep:
            return EffectFrame(ring_alpha=0.95, ring_width=0.05, arc_start_deg=0.0,
                               arc_span_deg=max(1.0, 360.0 * _ease_out_cubic(t / sweep)))
        fade = (t - sweep) / (total - sweep)
        return EffectFrame(ring_alpha=0.95 * (1 - _ease_out_cubic(fade)), ring_width=0.05,
                           glow_alpha=0.12 * (1 - fade))
    raise ValueError(f"unbekannter Effekt {effect!r}")


def transition_ms(mode: str) -> int:
    """Colour cross-fade between two appearances."""
    return {ANIMATIONS_FULL: 220, ANIMATIONS_REDUCED: 120, ANIMATIONS_OFF: 0}[mode]


def panel_open_ms(mode: str) -> int:
    return {ANIMATIONS_FULL: 240, ANIMATIONS_REDUCED: 140, ANIMATIONS_OFF: 0}[mode]


def panel_close_ms(mode: str) -> int:
    return {ANIMATIONS_FULL: 180, ANIMATIONS_REDUCED: 120, ANIMATIONS_OFF: 0}[mode]
