"""Schema-driven metadata of server keys (session and admin scope).

Labels, limits, defaults and apply policy come from the server schema of the
current ``SettingsUIView``. A key whose schema entry is missing or whose type
does not match the page's expected datatype is *not described* (the adapter
reports ``complete=True``): the session shows it unavailable -- fail closed.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from dynamic_settings_widget import UNSET, KeyMeta

from voice_stt_client.core.settings_integration.values import (
    is_ms_setting, ms_to_seconds, seconds_constraints, seconds_to_ms, thaw,
)
from voice_stt_client.ui.v2_settings_dialog import LABELS, POLICY_TEXT


def schema_datatype(definition) -> str:
    if is_ms_setting(definition):
        return "float"
    constraints = thaw(definition.constraints)
    if definition.type == "string" and (constraints.get("allowedValues") or constraints.get("allowed")):
        return "choice"
    return {"int": "int", "float": "float", "bool": "bool", "string": "string",
            "string_list": "multi_choice"}[definition.type]


def effect_text(definition) -> str:
    policy = str(getattr(definition.apply_policy, "value", definition.apply_policy))
    return POLICY_TEXT.get(policy, policy)


def to_page(definition, value: Any) -> Any:
    """Protocol value -> page value (ms -> s, frozen -> plain)."""
    if value is None or value is UNSET:
        return UNSET if value is UNSET else None
    if is_ms_setting(definition):
        return ms_to_seconds(value)
    return thaw(value)


def to_protocol(definition, value: Any) -> Any:
    """Page value -> protocol value; exact or ValueError."""
    if is_ms_setting(definition):
        if type(value) not in (int, float):
            raise ValueError("invalid_seconds")
        return seconds_to_ms(value)
    if definition.type == "float" and type(value) is int:
        return float(value)
    return value


def key_meta(definition, expected: str, *, writable: bool, permission: Optional[str] = None,
             default: Any = UNSET, choices_list: Optional[str] = None, extra: str = "") -> Optional[KeyMeta]:
    datatype = schema_datatype(definition)
    if datatype != expected:
        return None
    raw = thaw(definition.constraints)
    constraints: dict[str, Any] = {}
    if is_ms_setting(definition):
        constraints.update(seconds_constraints(raw), unit="s", precision=3, step=0.1)
    elif datatype in ("int", "float"):
        for name in ("min", "max"):
            if name in raw:
                constraints[name] = raw[name]
        if datatype == "int":
            constraints["step"] = 1
    elif datatype == "multi_choice" and raw.get("minItems"):
        constraints["min_items"] = raw["minItems"]
    description = definition.description or ""
    if extra:
        description = f"{description} {extra}".strip()
    return KeyMeta(datatype, LABELS.get(definition.key, definition.key), description, writable=writable,
                   permission=permission, constraints=constraints, choices_list=choices_list,
                   default=default, effect=effect_text(definition))


def less_than_conflict(schema: Mapping, bundle: Mapping) -> bool:
    """Shared-candidate check of the schema's ``lessThanKeys`` relations."""
    for key, value in bundle.items():
        definition = schema.get(key)
        if definition is None:
            continue
        for other in thaw(definition.constraints).get("lessThanKeys", ()):
            if other in bundle and value >= bundle[other]:
                return True
    return False


def describe_value(value: Any) -> str:
    if value is None or value is UNSET:
        return "—"
    if isinstance(value, bool):
        return "Ja" if value else "Nein"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, list):
        return ", ".join(map(str, value)) or "(leer)"
    return str(value)
