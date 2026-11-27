"""Exact value conversion between client authorities and the settings page.

* Millisecond protocol values (schema ``constraints.unit == "ms"``, type int)
  are shown in seconds. The way back uses the client's existing exact
  ``seconds_to_ms``: a value that is not an exact integer number of
  milliseconds is rejected, never rounded.
* Frozen V2 projections (tuples/MappingProxy) become plain JSON values.
* Structured feedback values travel as canonical JSON text, so equality is
  textual and stable.
"""
from __future__ import annotations

import json
import math
from typing import Any, Mapping

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.v2_profile import seconds_to_ms

__all__ = [
    "AUDIO_SYSTEM_DEFAULT", "canonical_json", "from_audio_choice", "is_ms_setting",
    "ms_to_seconds", "parse_canonical_json", "seconds_constraints", "seconds_to_ms",
    "thaw", "to_audio_choice",
]

AUDIO_SYSTEM_DEFAULT = "system-default"


def thaw(value: Any) -> Any:
    """Plain JSON copy of a frozen V2 projection value."""
    return p._thaw(value)


def is_ms_setting(definition) -> bool:
    """A server schema entry the page shows in seconds (int milliseconds)."""
    return definition.type == "int" and thaw(definition.constraints).get("unit") == "ms"


def ms_to_seconds(value: Any) -> Any:
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError("millisecond value must be an integer")
    seconds = value / 1000
    # Guard the round trip; for |ms| < 2**53 this always holds.
    if seconds_to_ms(seconds) != value:
        raise ValueError("value cannot be shown exactly in seconds")
    return seconds


def seconds_constraints(constraints: Mapping) -> dict:
    """Schema limits of a ms setting, converted (never invented) to seconds."""
    raw = thaw(constraints)
    result = {}
    for name in ("min", "max"):
        if name in raw:
            result[name] = ms_to_seconds(int(raw[name]))
    return result


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def parse_canonical_json(text: Any) -> Any:
    if not isinstance(text, str):
        raise ValueError("structured value must be JSON text")
    return json.loads(text)


def to_audio_choice(device: Any) -> str:
    if device is None:
        return AUDIO_SYSTEM_DEFAULT
    if type(device) is not int:
        raise ValueError("audio device must be an index or None")
    return str(device)


def from_audio_choice(value: Any) -> int | None:
    if value == AUDIO_SYSTEM_DEFAULT:
        return None
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    raise ValueError("unknown audio device choice")


def finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)
