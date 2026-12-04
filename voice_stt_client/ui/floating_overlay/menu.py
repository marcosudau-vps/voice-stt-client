"""Host action interface: a typed, declarative context-menu model.

The host passes the *same* entries it uses for its tray menu (action id,
label, order, separators, enabled/checked, submenus). The overlay only renders
them and reports the chosen ``action_id`` via ``actionTriggered``; it never
implements host actions itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Union

__all__ = [
    "MenuAction", "MenuEntry", "MenuSeparator", "MenuSubmenu", "OVERLAY_ACTION_PREFIX",
    "InvalidMenuError", "OverlayLabels", "validate_menu",
]

#: Prefix reserved for the overlay's own entries; host ids must not use it.
OVERLAY_ACTION_PREFIX = "overlay."
_ID_RE = re.compile(r"[A-Za-z0-9_.:\-]{1,80}")
_MAX_DEPTH = 4
_MAX_ENTRIES = 200


class InvalidMenuError(ValueError):
    """Invalid menu model; the previous menu stays active."""


@dataclass(frozen=True)
class MenuAction:
    action_id: str
    label: str
    enabled: bool = True
    checkable: bool = False
    checked: bool = False


@dataclass(frozen=True)
class MenuSeparator:
    pass


@dataclass(frozen=True)
class MenuSubmenu:
    label: str
    items: tuple["MenuEntry", ...] = field(default_factory=tuple)
    enabled: bool = True


MenuEntry = Union[MenuAction, MenuSeparator, MenuSubmenu]


@dataclass(frozen=True)
class OverlayLabels:
    """Labels of the overlay's own menu entries (host may localize)."""

    show_text: str = "Textanzeige einblenden"
    hide_text: str = "Textanzeige ausblenden"
    start_interaction: str = "Text lesen und markieren"
    end_interaction: str = "Lesemodus beenden"
    copy: str = "Kopieren"
    select_all: str = "Alles auswählen"
    jump_live: str = "Zum neuesten Text"

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip() or len(v) > 80:
                raise InvalidMenuError(f"OverlayLabels.{name}: nichtleerer Text (max. 80) erwartet")


def validate_menu(entries: Iterable[MenuEntry]) -> tuple[MenuEntry, ...]:
    """Validate a menu model and return it as tuple. Raises ``InvalidMenuError``."""
    seen: set[str] = set()
    count = 0

    def walk(items: Iterable[MenuEntry], depth: int) -> tuple[MenuEntry, ...]:
        nonlocal count
        if depth > _MAX_DEPTH:
            raise InvalidMenuError(f"Menü zu tief verschachtelt (max. {_MAX_DEPTH})")
        out: list[MenuEntry] = []
        for item in items:
            count += 1
            if count > _MAX_ENTRIES:
                raise InvalidMenuError(f"zu viele Menüeinträge (max. {_MAX_ENTRIES})")
            if isinstance(item, MenuSeparator):
                out.append(item)
            elif isinstance(item, MenuAction):
                if not isinstance(item.action_id, str) or not _ID_RE.fullmatch(item.action_id):
                    raise InvalidMenuError(f"ungültige action_id {item.action_id!r}")
                if item.action_id.startswith(OVERLAY_ACTION_PREFIX):
                    raise InvalidMenuError(f"action_id-Präfix '{OVERLAY_ACTION_PREFIX}' ist reserviert")
                if item.action_id in seen:
                    raise InvalidMenuError(f"doppelte action_id {item.action_id!r}")
                seen.add(item.action_id)
                _check_label(item.label)
                for flag in ("enabled", "checkable", "checked"):
                    if not isinstance(getattr(item, flag), bool):
                        raise InvalidMenuError(f"{item.action_id}.{flag}: bool erwartet")
                if item.checked and not item.checkable:
                    raise InvalidMenuError(f"{item.action_id}: checked ohne checkable")
                out.append(item)
            elif isinstance(item, MenuSubmenu):
                _check_label(item.label)
                if not isinstance(item.enabled, bool):
                    raise InvalidMenuError(f"Submenü {item.label!r}: enabled muss bool sein")
                out.append(MenuSubmenu(item.label, walk(item.items, depth + 1), item.enabled))
            else:
                raise InvalidMenuError(f"unbekannter Menüeintrag {item!r}")
        return tuple(out)

    if isinstance(entries, (str, bytes)):
        raise InvalidMenuError("Menü muss eine Folge von Einträgen sein")
    return walk(entries, 1)


def _check_label(label: object) -> None:
    if not isinstance(label, str) or not label.strip() or len(label) > 120 or "\n" in label:
        raise InvalidMenuError(f"ungültiges Label {label!r}")
