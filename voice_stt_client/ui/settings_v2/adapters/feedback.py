"""Feedback tab: one shared candidate for sound (AP-04B) and LED (LEFX).

Keys: ``sounds_enabled``, ``cue.<cue>`` (SoundSelectionWidget references),
``event_sounds`` (canonical JSON ``{event_id: {cue, volume, action} | null}``)
and ``led_rules`` (canonical JSON of the LEFX ``FeedbackDocument.led_rules``).

All drafts of the tab that are submitted together arrive in one ``write`` and
become *one* AppConfig candidate and *one* host apply. The sound part and the
LED part carry separate revisions (``feedback_candidate.signatures``): a draft
started on an older sound state cannot overwrite a newer one (CONFLICT), and
neither editor's snapshot can overwrite the other's part because the
candidate only applies differences to the current configuration.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from dynamic_settings_widget import AdapterDescription, KeyMeta, WriteResult, WriteStatus

from lefx.config_widget import FeedbackDocument

from voice_stt_client.core.feedback_mapping import FeedbackMappingConfig, SoundCueId
from voice_stt_client.core.feedback_sound_editing import FeedbackSoundDraft, SoundDraftError
from voice_stt_client.core.settings_integration.feedback_candidate import (
    KEEP, build_candidate, event_sound_projection, signatures, sound_issues,
)
from voice_stt_client.core.settings_integration.host_port import LocalApplyOutcome
from voice_stt_client.core.settings_integration.outcomes import message
from voice_stt_client.core.settings_integration.values import canonical_json, parse_canonical_json
from voice_stt_client.core.settings_metadata import ApplyPolicy

from .base import PageAdapter, rejected

CUE_KEYS = {f"cue.{cue.value}": cue for cue in SoundCueId}
SOUND_KEYS = ("sounds_enabled", *CUE_KEYS, "event_sounds")
LED_KEYS = ("led_rules",)
STATUS_KEY = "status"


def led_rules_of(config) -> dict:
    return FeedbackDocument(config.feedback_mappings.to_mapping()).led_rules()


def led_mapping_from(config, rules: dict) -> FeedbackMappingConfig:
    section = FeedbackDocument(config.feedback_mappings.to_mapping()).with_led_rules(rules)
    return FeedbackMappingConfig.from_mapping(section)


class FeedbackAdapter(PageAdapter):
    def __init__(self, coordinator, host, *, on_config_applied: Optional[Callable[[Any], None]] = None):
        super().__init__("feedback", coordinator)
        self.host = host
        self.on_config_applied = on_config_applied
        self._config = None
        self._status = ""

    # -- GUI thread ---------------------------------------------------------------
    def refresh(self, config, *, emit: bool = True) -> None:
        signature = signatures(config)
        draft = FeedbackSoundDraft.from_app_config(config)
        reports = [self.make_report("sounds_enabled", effective=config.feedback.sounds_enabled,
                                    authority=signature["sound"])]
        for key, cue in CUE_KEYS.items():
            entry = draft.cue_file(cue)
            used = len(entry.used_by)
            reports.append(self.make_report(
                key, effective=entry.reference, authority=signature["sound"],
                message_text=f"Wird von {used} Ereignis(sen) gespielt." if used else "Derzeit von keinem Ereignis gespielt."))
        reports.append(self.make_report("event_sounds", effective=canonical_json(event_sound_projection(config)),
                                        authority=signature["sound"]))
        reports.append(self.make_report("led_rules", effective=canonical_json(led_rules_of(config)),
                                        authority=signature["led"]))
        reports.append(self.make_report(STATUS_KEY, effective=self._status or "Keine Probleme gemeldet."))
        with self.lock:
            self._config = config
        self.publish(reports, emit=emit)

    def set_status(self, text: str) -> None:
        self._status = text
        self.publish([self.make_report(STATUS_KEY, effective=text)])

    # -- worker threads --------------------------------------------------------------
    def describe(self):
        keys = {"sounds_enabled": KeyMeta("bool", writable=True), "event_sounds": KeyMeta("string", writable=True),
                "led_rules": KeyMeta("string", writable=True), STATUS_KEY: KeyMeta("string", writable=False)}
        keys.update({key: KeyMeta("string", writable=True, constraints={"optional": True}) for key in CUE_KEYS})
        return AdapterDescription(keys=keys, complete=True)

    def _parse(self, changes) -> dict:
        parsed: dict[str, Any] = {"sounds_enabled": KEEP, "cue_references": {}, "event_sounds": None, "led_rules": None}
        for change in changes:
            if change.key == "sounds_enabled":
                parsed["sounds_enabled"] = change.value
            elif change.key in CUE_KEYS:
                parsed["cue_references"][CUE_KEYS[change.key].value] = change.value
            elif change.key == "event_sounds":
                value = parse_canonical_json(change.value)
                if not isinstance(value, dict):
                    raise ValueError("event_sounds")
                parsed["event_sounds"] = value
            elif change.key == "led_rules":
                value = parse_canonical_json(change.value)
                if not isinstance(value, dict):
                    raise ValueError("led_rules")
                parsed["led_rules"] = value
            else:
                raise KeyError(change.key)
        return parsed

    def _candidate(self, config, parsed, *, check_files: bool):
        led_mapping = led_mapping_from(config, parsed["led_rules"]) if parsed["led_rules"] is not None else None
        candidate, led_changed = build_candidate(
            config, sounds_enabled=parsed["sounds_enabled"], cue_references=parsed["cue_references"],
            event_sounds=parsed["event_sounds"], led_mapping=led_mapping)
        if check_files:
            errors = [issue for issue in sound_issues(candidate, check_files=True) if issue.severity == "error"]
            if errors:
                raise SoundDraftError(errors[0].message)
        return candidate, led_changed

    def write(self, changes):
        if any(c.key not in (*SOUND_KEYS, *LED_KEYS) for c in changes):
            return rejected(changes, message("unsupported_key"))
        conflicts = self.check_revisions(changes)
        if conflicts:
            return [WriteResult(c.key, WriteStatus.CONFLICT if c.key in conflicts else WriteStatus.REJECTED,
                                message("stale_revision") if c.key in conflicts
                                else "Zusammen mit einem Konflikt eingereicht – nichts übernommen.",
                                self.current(c.key)) for c in changes]
        try:
            parsed = self._parse(changes)
        except (KeyError, ValueError, TypeError):
            return rejected(changes, "Ungültiger Feedbackwert (Format).")
        with self.lock:
            snapshot = self._config
        if snapshot is None:
            return rejected(changes, message("core_unavailable"), WriteStatus.FAILED)
        try:
            # Validation and WAV header checks of new selections: worker thread.
            self._candidate(snapshot, parsed, check_files=True)
        except (SoundDraftError, ValueError, TypeError) as error:
            text = str(error) if isinstance(error, SoundDraftError) else "Ungültige Feedbackzuordnung."
            return rejected(changes, text)
        bases = {c.key: c.base_revision for c in changes}
        return self.submit("feedback.apply", [c.key for c in changes],
                           lambda completion: self._start_apply(completion, parsed, bases))

    # -- GUI thread (job) ------------------------------------------------------------------
    def _start_apply(self, completion, parsed, bases) -> None:
        keys = list(bases)
        config = self.host.current_config()
        # The configuration may have changed since the worker check: re-bind.
        self.refresh(config)
        stale = [k for k, base in bases.items() if base is not None and self.revision(k) != base]
        if stale:
            completion.resolve([WriteResult(k, WriteStatus.CONFLICT if k in stale else WriteStatus.REJECTED,
                                            message("stale_revision"), self.current(k)) for k in keys])
            return
        try:
            candidate, _ = self._candidate(config, parsed, check_files=False)
        except (SoundDraftError, ValueError, TypeError) as error:
            text = str(error) if isinstance(error, SoundDraftError) else "Ungültige Feedbackzuordnung."
            completion.resolve([WriteResult(k, WriteStatus.REJECTED, text, self.current(k)) for k in keys])
            return
        if candidate.feedback == config.feedback and candidate.feedback_mappings == config.feedback_mappings:
            completion.resolve([WriteResult(k, WriteStatus.APPLIED, "Unverändert.", self.current(k)) for k in keys])
            return

        def done(outcome: LocalApplyOutcome) -> None:
            config_now = outcome.config if outcome.success and outcome.config is not None else self.host.current_config()
            self.refresh(config_now)
            if self.on_config_applied is not None:
                self.on_config_applied(config_now)
            if outcome.success:
                led_pending = outcome.status == "applied_led_restart_failed"
                text = message(outcome.status) if led_pending else "Feedback übernommen."
                self.set_status(text)
                completion.resolve([WriteResult(k, WriteStatus.PENDING if led_pending and k in LED_KEYS
                                                else WriteStatus.APPLIED, text, self.current(k)) for k in keys])
            else:
                unknown = outcome.status == "outcome_unknown"
                text = message(outcome.status) + (f" {outcome.message}" if outcome.message else "")
                self.set_status(text)
                completion.resolve([WriteResult(k, WriteStatus.UNKNOWN if unknown else WriteStatus.REJECTED, text, self.current(k)) for k in keys])

        if not self.host.apply_local(candidate, frozenset({ApplyPolicy.IMMEDIATE}), done):
            reason = self.host.last_apply_error() or message("core_unavailable")
            completion.resolve([WriteResult(k, WriteStatus.FAILED, reason, self.current(k)) for k in keys])
