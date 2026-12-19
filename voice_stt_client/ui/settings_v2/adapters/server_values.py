"""Schema-driven metadata of server keys (session and admin scope).

Labels, limits, defaults and apply policy come from the server schema of the
current ``SettingsUIView``. A key whose schema entry is missing or whose type
does not match the page's expected datatype is *not described* (the adapter
reports ``complete=True``): the session shows it unavailable -- fail closed.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from dynamic_settings_widget import UNSET, KeyMeta
from dynamic_settings_widget.core.datatypes import check_constraints
from voice_stt_client.core.settings_contract import Definition, LIST_ITEMS, UNSET as CONFIG_UNSET, ValueType, cross_field_errors

from voice_stt_client.core.settings_integration.values import (
    is_ms_setting, ms_to_seconds, seconds_constraints, seconds_to_ms, thaw,
)
from voice_stt_client.ui.v2_settings_dialog import LABELS, POLICY_TEXT

from .base import EXTENDED

LOGGER = logging.getLogger(__name__)
STRUCTURED = frozenset(LIST_ITEMS) | {ValueType.STRING_MAP, ValueType.OBJECT}
READ_ONLY = {ValueType.OBJECT, ValueType.OBJECT_LIST}
_FIELD_NAMES = {
    "minItems": "min_items", "maxItems": "max_items", "uniqueItems": "unique_items",
    "minLength": "min_length", "maxLength": "max_length",
    "additionalProperties": "additional_properties",
}


def seconds_projection(definition) -> bool:
    if not is_ms_setting(definition):
        return False
    if not EXTENDED:
        return True  # Preserve the legacy editor; each value still has a round-trip guard.
    bounds = definition.constraints
    # At up to 10**9 seconds, the float spacing is below 0.000001 seconds.
    # Every integer millisecond therefore remains distinguishable at precision 3.
    return all(type(bounds.get(name)) is int and abs(bounds[name]) <= 10**12
               for name in ("min", "max"))


def schema_datatype(definition, *, convert_ms=True) -> str | None:
    if getattr(definition, "secret", False):
        return None
    if convert_ms and seconds_projection(definition):
        return "float"
    constraints = thaw(definition.constraints)
    if definition.type == "string" and (constraints.get("allowedValues") or constraints.get("allowed")):
        return "choice"
    if definition.type == "string_list" and (not isinstance(definition, Definition) or definition.multiple):
        return "multi_choice"
    if definition.type in STRUCTURED:
        return str(definition.type) if EXTENDED else None
    return {"int": "int", "float": "float", "bool": "bool", "string": "string"}.get(definition.type)


def effect_text(definition) -> str:
    policy = str(getattr(definition.apply_policy, "value", definition.apply_policy))
    return POLICY_TEXT.get(policy, policy)


def to_page(definition, value: Any, *, datatype=None) -> Any:
    """Protocol value -> page value (ms -> s, frozen -> plain)."""
    if value is UNSET or value is CONFIG_UNSET:
        return UNSET
    if value is None:
        return None
    if datatype != "int" and seconds_projection(definition):
        return ms_to_seconds(value)
    return thaw(value)


def to_protocol(definition, value: Any, *, datatype=None) -> Any:
    """Page value -> protocol value; exact or ValueError."""
    if value is None and getattr(definition, "nullable", False):
        return None
    if is_ms_setting(definition) and datatype != "int":
        if not seconds_projection(definition):
            if datatype == "float":
                raise ValueError("invalid_seconds")
            return value
        if type(value) not in (int, float):
            raise ValueError("invalid_seconds")
        return seconds_to_ms(value)
    return value


def _structure_constraints(datatype, raw):
    """Translate the server's structural vocabulary to DSW metadata."""
    constraints = {}
    for source, value in raw.items():
        name = _FIELD_NAMES.get(source, source)
        if name == "unit" and datatype in STRUCTURED:
            if not isinstance(value, str):
                raise ValueError("unit")
            continue  # shown in the effect text; DSW's structured editors have no unit slot
        if name == "properties":
            if not isinstance(value, dict):
                raise ValueError("properties")
            translated = {}
            for key, rule in value.items():
                if not isinstance(rule, dict) or rule.keys() - {"type", "constraints", "nullable"}:
                    raise ValueError("properties")
                kind = str(ValueType(rule.get("type")))
                nullable = rule.get("nullable", False)
                nested = rule.get("constraints", {})
                if type(nullable) is not bool or not isinstance(nested, dict):
                    raise ValueError("properties")
                translated[key] = {"datatype": kind, "optional": nullable, **_structure_constraints(kind, nested)}
            value = translated
        elif name in ("items", "keys", "values"):
            kind = LIST_ITEMS.get(datatype) if name == "items" else ValueType.STRING
            if kind is None or not isinstance(value, dict):
                raise ValueError(name)
            value = dict(value)
            if value.pop("type", kind) != kind:
                raise ValueError(name)
            value = _structure_constraints(kind, value)
        constraints[name] = value
    if "properties" in constraints:
        # A properties shape in Config 1.2 describes the complete object.
        constraints.setdefault("required", list(constraints["properties"]))
        constraints.setdefault("additional_properties", False)
    return constraints


def _constraints(definition, datatype, *, choices_list, convert_ms):
    raw = thaw(definition.constraints)
    optional = isinstance(definition, Definition) and definition.nullable
    constraints = {"optional": optional}
    if datatype in STRUCTURED:
        constraints.update(_structure_constraints(datatype, raw))
    elif datatype == "float" and convert_ms and seconds_projection(definition):
        constraints.update(seconds_constraints(raw), unit="s", precision=3, step=0.1)
    elif datatype in ("int", "float"):
        constraints.update({name: raw[name] for name in ("min", "max", "step", "unit") if name in raw})
    elif datatype in ("string", "path"):
        constraints.update({_FIELD_NAMES.get(name, name): raw[name]
                            for name in ("minLength", "maxLength", "pattern") if name in raw})
    elif datatype in ("choice", "multi_choice"):
        if datatype == "multi_choice":
            constraints.update({_FIELD_NAMES[name]: raw[name] for name in ("minItems", "maxItems") if name in raw})
        allowed = raw.get("allowedValues", raw.get("allowed"))
        if allowed and choices_list is None:
            constraints["choices"] = allowed
    if check_constraints(datatype, constraints)[1]:
        raise ValueError("constraints")
    return constraints


def key_meta(definition, expected: str, *, writable: bool, permission: Optional[str] = None,
             default: Any = UNSET, choices_list: Optional[str] = None, extra: str = "",
             operations=None, local=False) -> Optional[KeyMeta]:
    datatype = schema_datatype(definition, convert_ms=not local and expected != "int")
    if datatype is None or not local and datatype != expected:
        return None
    if local:
        datatype = expected
    key = definition.address.id if isinstance(definition, Definition) else definition.key
    try:
        constraints = _constraints(definition, datatype, choices_list=choices_list, convert_ms=not local)
    except (TypeError, ValueError):
        LOGGER.warning("DSW: nicht unterstützte oder ungültige Grenzen für %s", key)
        return None
    description = definition.description or ""
    if extra:
        description = f"{description} {extra}".strip()
    label = getattr(definition, "label", "") or LABELS.get(key, key)
    effect = effect_text(definition)
    if datatype in STRUCTURED and (unit := definition.constraints.get("unit")):
        effect = " · ".join(filter(None, (effect, unit)))
    return KeyMeta(datatype, label, description, writable=writable and datatype not in READ_ONLY,
                   permission=permission, constraints=constraints, choices_list=choices_list,
                   default=default, effect=effect, **({"operations": operations or {}} if EXTENDED else {}))


def less_than_conflict(schema: Mapping, bundle: Mapping) -> bool:
    """Shared-candidate check of the schema's ``lessThanKeys`` relations."""
    return next(cross_field_errors(schema, bundle), None) is not None


def code_default(definition):
    return definition.default if isinstance(definition, Definition) else definition.default_value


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
