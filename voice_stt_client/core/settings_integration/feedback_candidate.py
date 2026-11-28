"""One shared feedback candidate for sound (AP-04B) and LED (LEFX) edits.

Both editors of the Feedback tab work on the *same* domain candidate, built
from the authoritative AppConfig at apply time:

* sound: ``FeedbackSoundDraft`` (AP-04B) changes only ``FeedbackRule.sound``,
  the cue -> file slots and ``sounds_enabled``;
* LED: the LEFX ``FeedbackDocument`` produces a section whose ``led`` values
  are merged here rule by rule -- only a rule whose LED calls actually differ
  is replaced (``dataclasses.replace(rule, led=...)``), every other rule stays
  the identical object with its sound/app parts, order and spelling.

Only changes relative to the *current* configuration are applied, so neither
editor's stale snapshot can overwrite the other's work; the page additionally
binds every write to the revision its draft started from (``signatures``).
There is no new persistence structure: the result is a validated AppConfig
candidate for the existing local apply path.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
from pathlib import Path
from typing import Any, Mapping, Optional

from voice_stt_client.core.feedback_mapping import (
    FeedbackMappingConfig, FeedbackRule, SoundCueId,
)
from voice_stt_client.core.feedback_sound_editing import (
    CUE_CONFIG_FIELDS, FeedbackSoundDraft, SoundDraftError, feedback_event_catalog, mapping_led_changed,
)

from .values import canonical_json

KEEP: Any = object()
SOUND_FIELDS = ("cue", "volume", "action")


def event_sound_projection(config) -> dict[str, Optional[dict]]:
    """{event_id: {cue, volume, action} | None} for every canonical event."""
    draft = FeedbackSoundDraft.from_app_config(config)
    result: dict[str, Optional[dict]] = {}
    for entry in draft.events():
        sound = entry.sound
        result[entry.info.event_id] = None if sound is None else {
            "cue": sound.cue.value, "volume": float(sound.volume), "action": sound.action}
    return result


def led_projection(mapping: FeedbackMappingConfig) -> dict[str, Any]:
    """LED part of each rule in the file spelling (what LEFX reads)."""
    return {name: rule.to_mapping()["led"] for name, rule in mapping.events.items() if rule.led}


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def signatures(config) -> dict[str, str]:
    """Independent change signatures of the sound part and the LED part."""
    feedback = config.feedback
    sound = {
        "enabled": feedback.sounds_enabled,
        "cues": {cue.value: getattr(feedback, field) for cue, field in CUE_CONFIG_FIELDS.items()},
        "events": event_sound_projection(config),
    }
    return {"sound": _digest(sound), "led": _digest(led_projection(config.feedback_mappings))}


def merge_led(mapping: FeedbackMappingConfig, led_mapping: FeedbackMappingConfig) -> FeedbackMappingConfig:
    """Take only LED calls from ``led_mapping``; everything else from ``mapping``."""
    names = list(mapping.events) + [name for name in led_mapping.events if name not in mapping.events]
    events: dict[str, FeedbackRule] = {}
    for name in names:
        rule = mapping.events.get(name)
        new_led = led_mapping.events[name].led if name in led_mapping.events else ()
        if rule is None:
            if new_led:
                events[name] = FeedbackRule(led=new_led)
            continue
        events[name] = rule if rule.led == new_led else replace(rule, led=new_led)
    merged = FeedbackMappingConfig(mapping.schema_version, events, mapping.migration_report)
    merged.validate()
    return merged


def build_candidate(config, *, sounds_enabled: Any = KEEP, cue_references: Mapping[str, Optional[str]] = (),
                    event_sounds: Optional[Mapping[str, Optional[Mapping]]] = None,
                    led_mapping: Optional[FeedbackMappingConfig] = None,
                    resource_root: Path | None = None):
    """(validated AppConfig candidate, led_changed) from the current config.

    Raises ``SoundDraftError``/``ValueError`` with nothing changed.
    """
    draft = FeedbackSoundDraft.from_app_config(config, resource_root=resource_root)
    if sounds_enabled is not KEEP:
        draft.set_sounds_enabled(sounds_enabled)
    for cue, reference in dict(cue_references).items():
        try:
            cue_id = SoundCueId(cue)
        except ValueError:
            raise SoundDraftError(f"Unbekannter Sound-Cue: {cue!r}") from None
        draft.set_cue_reference(cue_id, reference)
    if event_sounds is not None:
        current = event_sound_projection(config)
        for event_id, wanted in dict(event_sounds).items():
            if event_id not in current:
                raise SoundDraftError(f"Unbekanntes Feedback-Ereignis: {event_id!r}")
            if wanted == current[event_id]:
                continue
            if wanted is None:
                draft.clear_event_sound(event_id)
                continue
            if not isinstance(wanted, Mapping) or set(wanted) != set(SOUND_FIELDS):
                raise SoundDraftError("Sound benötigt genau cue, volume und action.")
            draft.set_event_sound(event_id, cue=wanted["cue"], volume=wanted["volume"], action=wanted["action"])
    mapping = draft.build_mapping()
    if led_mapping is not None:
        mapping = merge_led(mapping, led_mapping)
    candidate = deepcopy(config)
    candidate.feedback = draft.build_feedback()
    candidate.feedback_mappings = mapping
    candidate.validate()
    return candidate, mapping_led_changed(config.feedback_mappings, mapping)


def sound_issues(candidate, *, check_files: bool = True):
    """AP-04B diagnostics of a candidate (header checks: call off the GUI thread)."""
    return FeedbackSoundDraft.from_app_config(candidate).issues(check_files=check_files)


def event_rows() -> tuple[dict, ...]:
    """Presentation facts of the 38 canonical events (no values)."""
    return tuple(dict(event_id=info.event_id, label=info.label, group=info.group,
                      plays_sound=info.plays_sound, persistent=info.v2_persistent,
                      diagnostic_only=info.diagnostic_only, inherits_from=info.inherits_from)
                 for info in feedback_event_catalog())
