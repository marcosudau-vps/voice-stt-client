"""Pure geometry / placement logic (no Qt) – fully unit-testable.

All values are logical pixels in the global desktop coordinate system that Qt
reports (``QScreen.availableGeometry()``: work area *excluding* the taskbar).
Coordinates may be negative (monitors left of / above the primary one).
``Rect`` uses an *exclusive* right/bottom edge (``x + w``), unlike ``QRect``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "PanelPlacement", "Rect", "SIDE_LEFT", "SIDE_RIGHT", "choose_work_area", "clamp_circle_center",
    "place_panel",
]

SIDE_RIGHT = "right"
SIDE_LEFT = "left"


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:  # exclusive
        return self.x + self.w

    @property
    def bottom(self) -> int:  # exclusive
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    def contains_point(self, px: float, py: float) -> bool:
        return self.x <= px < self.right and self.y <= py < self.bottom

    def contains_rect(self, o: "Rect") -> bool:
        return self.x <= o.x and self.y <= o.y and o.right <= self.right and o.bottom <= self.bottom

    def intersection_area(self, o: "Rect") -> int:
        w = min(self.right, o.right) - max(self.x, o.x)
        h = min(self.bottom, o.bottom) - max(self.y, o.y)
        return w * h if w > 0 and h > 0 else 0

    def intersects(self, o: "Rect") -> bool:
        return self.intersection_area(o) > 0

    def distance_sq_to_point(self, px: float, py: float) -> float:
        dx = max(self.x - px, 0.0, px - self.right)
        dy = max(self.y - py, 0.0, py - self.bottom)
        return dx * dx + dy * dy


@dataclass(frozen=True)
class PanelPlacement:
    rect: Rect
    side: str
    flipped: bool  # placed on the non-preferred side
    width_limited: bool  # narrower than the configured width
    height_limited: bool


def choose_work_area(cx: float, cy: float, work_areas: Sequence[Rect]) -> Rect:
    """Work area that contains the point, else the nearest one."""
    if not work_areas:
        raise ValueError("mindestens eine Arbeitsfläche erforderlich")
    for area in work_areas:
        if area.contains_point(cx, cy):
            return area
    return min(work_areas, key=lambda a: a.distance_sq_to_point(cx, cy))


def _clamp(v: float, lo: float, hi: float) -> float:
    if hi < lo:  # area smaller than object: centre it
        return (lo + hi) / 2
    return max(lo, min(hi, v))


def clamp_circle_center(cx: float, cy: float, diameter: int,
                        work_areas: Sequence[Rect]) -> tuple[int, int]:
    """Keep the whole circle reachable inside one work area.

    A circle whose centre lies on a monitor is clamped into that monitor's
    work area (also covers the taskbar region). A position on a removed /
    non-existing monitor (e.g. invalid stored position, negative coordinates
    of a disconnected screen) is moved into the nearest work area.
    """
    area = choose_work_area(cx, cy, work_areas)
    r = diameter / 2
    nx = _clamp(cx, area.x + r, area.right - r)
    ny = _clamp(cy, area.y + r, area.bottom - r)
    return int(round(nx)), int(round(ny))


def place_panel(circle: Rect, area: Rect, width: int, height: int, *, gap: int, margin: int,
                preferred: str, auto_flip: bool) -> PanelPlacement:
    """Place the text panel beside the circle without ever covering it.

    Rules (documented in the README):
    1. Preferred side if the configured width + gap + margin fits.
    2. Else (``auto_flip``) the mirrored side if it fits.
    3. Else (``auto_flip``) the side with more usable space, width limited to it.
    4. Without ``auto_flip``: always the preferred side, width limited to it.
    The panel is vertically centred on the circle and kept inside the work
    area. The circle itself is never moved by this function.
    """
    if preferred not in (SIDE_RIGHT, SIDE_LEFT):
        raise ValueError(f"preferred muss 'right' oder 'left' sein: {preferred!r}")
    space = {
        SIDE_RIGHT: (area.right - margin) - (circle.right + gap),
        SIDE_LEFT: (circle.x - gap) - (area.x + margin),
    }
    other = SIDE_LEFT if preferred == SIDE_RIGHT else SIDE_RIGHT
    if space[preferred] >= width:
        side = preferred
    elif auto_flip and space[other] >= width:
        side = other
    elif auto_flip:
        side = preferred if space[preferred] >= space[other] else other
    else:
        side = preferred
    w = max(1, min(width, space[side]))
    max_h = max(1, area.h - 2 * margin)
    h = min(height, max_h)
    x = circle.right + gap if side == SIDE_RIGHT else circle.x - gap - w
    y = int(round(_clamp(circle.cy - h / 2, area.y + margin, area.bottom - margin - h)))
    return PanelPlacement(Rect(int(x), y, int(w), int(h)), side, side != preferred, w < width, h < height)
