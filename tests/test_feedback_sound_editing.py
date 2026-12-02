"""AP-04B: sound projection, references, runtime format contract and handover.

Offline only: Qt objects run on the offscreen platform, sound players are fakes
or load-only QSoundEffect instances. Nothing in this module calls play() on a
real backend, scans foreign directories or touches user configuration.
"""

from __future__ import annotations

import dataclasses
import os
import struct
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import yaml

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.activation_mirror import Reduction
from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH, FeedbackConfig
from voice_stt_client.core.event_models import CanonicalEventType as C
from voice_stt_client.core.feedback_mapping import (
    FeedbackMappingConfig,
    FeedbackRule,
    LedVerb,
    SoundCueId,
    SoundEffect,
    migrate_v2_feedback_mapping,
)
from voice_stt_client.core.feedback_reducer import FeedbackEngine
from voice_stt_client.core.feedback_sound_editing import (
    BUNDLED_SOUND_ROOT,
    CUE_CONFIG_FIELDS,
    RUNTIME_SOUND_EXTENSIONS,
    FeedbackSoundDraft,
    SoundDraftError,
    SoundFileStatus,
    SoundPathError,
    check_sound_file,
    feedback_event_catalog,
    inspect_sound_value,
    package_resource_root,
    reference_key,
    reference_to_stored,
    resolve_sound_value,
    sound_cue_catalog,
    stored_to_reference,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "voice_stt_client"
WINDOWS = os.name == "nt"


def packaged_raw() -> dict:
    return yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


def packaged_config() -> AppConfig:
    return AppConfig._load_single(DEFAULT_CONFIG_PATH)


def riff(tag: int, channels: int, rate: int, bits: int, data: bytes, *,
         extensible_sub: int | None = None, extra_chunk: bytes = b"") -> bytes:
    block = channels * bits // 8
    if extensible_sub is None:
        fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * block, block, bits)
    else:
        guid = struct.pack("<IHH", extensible_sub, 0, 0x10) + bytes.fromhex("800000AA00389B71")
        fmt = struct.pack("<HHIIHHHHI", 0xFFFE, channels, rate, rate * block, block, bits, 22, bits, 4) + guid
    body = b"fmt " + struct.pack("<I", len(fmt)) + fmt + extra_chunk
    body += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


WAV_CASES = {
    # name: (bytes, expected status)
    "pcm_s16.wav": (riff(1, 1, 48000, 16, bytes(960)), SoundFileStatus.OK),
    "pcm_u8.wav": (riff(1, 1, 8000, 8, b"\x80" * 800), SoundFileStatus.OK),
    "pcm_s24_stereo.wav": (riff(1, 2, 44100, 24, bytes(1200)), SoundFileStatus.OK),
    "float32.wav": (riff(3, 1, 48000, 32, bytes(960)), SoundFileStatus.OK),
    "extensible_pcm.wav": (riff(0, 1, 48000, 16, bytes(960), extensible_sub=1), SoundFileStatus.OK),
    "list_chunk_first.wav": (riff(1, 1, 48000, 16, bytes(960),
                                  extra_chunk=b"LIST" + struct.pack("<I", 5) + b"INFOx\x00"),
                             SoundFileStatus.OK),
    "six_channels.wav": (riff(1, 6, 48000, 16, bytes(1200)), SoundFileStatus.UNSUPPORTED_FORMAT),
    "adpcm.wav": (riff(2, 1, 48000, 4, bytes(480)), SoundFileStatus.UNSUPPORTED_FORMAT),
    "mulaw.wav": (riff(7, 1, 8000, 8, bytes(480)), SoundFileStatus.UNSUPPORTED_FORMAT),
    "header_only.wav": (riff(1, 1, 48000, 16, b""), SoundFileStatus.UNSUPPORTED_FORMAT),
    "not_riff.wav": (b"ID3\x03" + bytes(400), SoundFileStatus.UNSUPPORTED_FORMAT),
    "empty.wav": (b"", SoundFileStatus.UNSUPPORTED_FORMAT),
    "pcm_named.mp3": (riff(1, 1, 48000, 16, bytes(960)), SoundFileStatus.UNSUPPORTED_FORMAT),
    "clip.ogg": (b"OggS" + bytes(400), SoundFileStatus.UNSUPPORTED_FORMAT),
}


# ---------------------------------------------------------------------------
# 1. Catalogue
# ---------------------------------------------------------------------------


class EventCatalogue(unittest.TestCase):
    def test_catalogue_is_the_canonical_model_in_its_order_with_german_labels(self):
        catalog = feedback_event_catalog()
        self.assertEqual([info.event_id for info in catalog], [item.value for item in C])
        self.assertEqual(len({info.label for info in catalog}), len(catalog))
        for info in catalog:
            self.assertTrue(info.label.strip() and info.group.strip())
            self.assertTrue(info.group.startswith(("Server:", "Client:")))
            self.assertEqual(info.group.startswith("Server:"), info.event_id.startswith("server."))

    def test_v2_emission_matches_the_reducer_contract(self):
        catalog = {info.event_id: info for info in feedback_event_catalog()}
        impulses = {name for name, info in catalog.items() if info.v2_impulse}
        persistent = {name for name, info in catalog.items() if info.v2_persistent}
        self.assertEqual(impulses, {
            C.SERVER_ACTIVATION_STARTED.value, C.SERVER_INPUT_CLOSED.value,
            C.SERVER_RECORDING_STARTED.value, C.SERVER_RECORDING_ENDED.value,
            C.SERVER_TRANSCRIPTION_COMPLETED.value, C.SERVER_TRANSCRIPTION_DISCARDED.value,
            C.SERVER_TRANSCRIPTION_FAILED.value, C.SERVER_TRANSCRIPTION_CANCELLED.value,
            C.CLIENT_DICTATION_TIMEOUT_WARNING.value, C.CLIENT_ACTION_BLOCKED.value,
        })
        self.assertEqual(persistent, {
            C.SERVER_INPUT_IDLE.value, C.SERVER_INPUT_WAITING.value,
            C.SERVER_RECORDING_STARTED.value, C.SERVER_INPUT_FOLLOWUP.value,
            C.SERVER_INPUT_CLOSING.value, C.CLIENT_MICROPHONE_LOST.value,
            C.CLIENT_TRANSPORT_DISCONNECTED.value,
        })
        self.assertTrue(catalog[C.SERVER_WAKE_WORD_DETECTED.value].diagnostic_only)
        self.assertFalse(catalog[C.CLIENT_HOTKEY_ACCEPTED.value].emitted)
        self.assertEqual(catalog[C.SERVER_RECORDING_STARTED.value].led_roles, ("event", "state"))
        self.assertEqual(catalog[C.SERVER_INPUT_IDLE.value].led_roles, ("state",))

    def test_legacy_aliases_are_exactly_what_the_migration_inherits(self):
        catalog = {info.event_id: info for info in feedback_event_catalog()}
        source_rules = {
            event.value: FeedbackRule(sound=SoundEffect(SoundCueId.START, volume=round(0.01 * i, 2)))
            for i, event in enumerate(C)
        }
        aliases = {name: info for name, info in catalog.items() if info.inherits_from}
        for name in aliases:
            source_rules.pop(name)
        migrated = migrate_v2_feedback_mapping(FeedbackMappingConfig(events=source_rules))
        self.assertEqual(set(aliases), {
            C.SERVER_ACTIVATION_STARTED.value, C.SERVER_INPUT_IDLE.value,
            C.SERVER_INPUT_WAITING.value, C.SERVER_INPUT_FOLLOWUP.value,
            C.SERVER_INPUT_CLOSING.value, C.SERVER_INPUT_CLOSED.value,
        })
        for name, info in aliases.items():
            with self.subTest(event=name):
                inherited = migrated.events[name]
                source = migrated.events[info.inherits_from]
                if info.inherited_part == "sound":
                    self.assertEqual(inherited, FeedbackRule(sound=source.sound))
                else:
                    self.assertIsNone(info.inherited_part)
                    self.assertEqual(inherited, source)

    def test_only_impulse_decisions_carry_sound_in_the_real_engine(self):
        from tests.test_v2_feedback import DomainFeedback
        catalog = {info.event_id: info for info in feedback_event_catalog()}
        domain = DomainFeedback()
        domain.setUp()
        decisions = list(domain.last)
        decisions += domain.start()
        decisions += domain.phase("segment_active")
        decisions += domain.send(p.EventType.RECORDING_STARTED)
        decisions += domain.send(p.EventType.RECORDING_ENDED)
        decisions += domain.send(p.EventType.DISCARDED, reason="empty_final")
        decisions += domain.send(p.EventType.ACTIVATION_COMPLETED)
        decisions += domain.send(p.EventType.INPUT_CLOSED, reason="finished", acceptedSegmentCount=0)
        decisions += domain.engine.handle_reduction(Reduction(dataclasses.replace(domain.m.view, audio_available=False)))
        sounding = [d for d in decisions if d.rule.sound is not None]
        self.assertTrue(sounding)
        for decision in decisions:
            if decision.persistent:
                self.assertIsNone(decision.rule.sound)
                self.assertTrue(all(not call.is_event for call in decision.rule.led))
            else:
                self.assertTrue(catalog[decision.event.event_type.value].plays_sound)
        mic_state = tuple(c for c in domain.engine.mapping.rule_for(C.CLIENT_MICROPHONE_LOST).led if not c.is_event)
        self.assertEqual(decisions[-1].rule.led, mic_state)

    def test_cue_catalogue_covers_all_eight_cues_and_runtime_slots(self):
        from PySide6.QtWidgets import QApplication
        from voice_stt_client.ui.feedback import SoundFeedback
        QApplication.instance() or QApplication([])
        self.assertEqual([info.cue for info in sound_cue_catalog()], list(SoundCueId))
        self.assertEqual(len(SoundCueId), 8)
        fields = {f.name for f in dataclasses.fields(FeedbackConfig)}
        values = {name: f"marker-{name}.wav" for name in CUE_CONFIG_FIELDS.values()}
        self.assertTrue(set(values) <= fields)
        feedback = SoundFeedback(FeedbackConfig(sounds_enabled=True, **values))
        self.addCleanup(feedback.deleteLater)
        for cue, name in CUE_CONFIG_FIELDS.items():
            self.assertEqual(feedback._path_for_cue(cue), values[name])


# ---------------------------------------------------------------------------
# 2. Draft: lossless projection, targeted edits
# ---------------------------------------------------------------------------


class DraftProjection(unittest.TestCase):
    def setUp(self):
        self.config = packaged_config()
        self.original = deepcopy(self.config)
        self.draft = FeedbackSoundDraft.from_app_config(self.config)

    def test_unchanged_roundtrip_of_the_original_v2_mapping(self):
        mapping = self.draft.build_mapping()
        self.assertEqual(mapping, self.config.feedback_mappings)
        self.assertEqual(list(mapping.events), list(self.config.feedback_mappings.events))
        self.assertEqual(mapping.to_mapping(), self.config.feedback_mappings.to_mapping())
        self.assertEqual(mapping.migration_report, self.config.feedback_mappings.migration_report)
        for name, rule in mapping.events.items():
            self.assertIs(rule, self.config.feedback_mappings.events[name])
        self.assertEqual(self.draft.build_feedback(), self.config.feedback)
        self.assertFalse(self.draft.modified)
        candidate = self.draft.apply_to(self.config)
        self.assertEqual(candidate, self.original)
        self.assertIsNot(candidate, self.config)
        self.assertEqual(self.config, self.original)  # source untouched

    def test_unchanged_candidate_survives_the_existing_save_and_load(self):
        candidate = self.draft.apply_to(self.config)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "isolated-user.yaml"
            candidate.save(path)
            reloaded = AppConfig._load_single(path)
        self.assertEqual(reloaded.feedback_mappings.to_mapping(), candidate.feedback_mappings.to_mapping())
        self.assertEqual(reloaded.feedback, candidate.feedback)

    def test_targeted_sound_change_keeps_led_app_opaque_parts_and_order(self):
        events_before = list(self.config.feedback_mappings.events)
        raw_before = self.config.feedback_mappings.to_mapping()
        name = C.CLIENT_DICTATION_TIMEOUT_WARNING.value
        before = self.config.feedback_mappings.events[name]
        entry = self.draft.set_event_sound(name, volume=0.4)
        self.assertEqual(entry.sound, SoundEffect(SoundCueId.TIMEOUT_TICK, 0.4))
        after = self.draft.build_mapping()
        self.assertIs(after.events[name].led, before.led)
        self.assertEqual(dict(after.events[name].led[0].config)["colors"], ["#00C066", "#FFE000", "#FF0000"])
        self.assertEqual(after.events[name].app, before.app)
        self.assertEqual(list(after.events), events_before)
        raw_after = after.to_mapping()
        for key, value in raw_before["events"].items():
            if key != name:
                self.assertEqual(raw_after["events"][key], value)
        self.assertEqual(raw_after["events"][name]["led"], raw_before["events"][name]["led"])
        self.assertEqual(raw_after["events"][name]["sound"], {"cue": "timeout_tick", "volume": 0.4})
        self.assertEqual(self.draft.changed_events(), (name,))
        self.assertEqual(self.draft.changed_cues(), ())

    def test_single_and_list_led_spelling_survive_a_sound_change(self):
        single = C.SERVER_RECORDING_STARTED.value
        several = C.SERVER_TRANSCRIPTION_COMPLETED.value
        self.draft.set_event_sound(single, cue="complete")
        self.draft.set_event_sound(several, cue="start", volume=0.25)
        raw = self.draft.build_mapping().to_mapping()["events"]
        self.assertEqual(raw[single]["led"], {"set_state": "listening"})
        self.assertEqual(raw[several]["led"], [
            {"emit_event": "success_event", "config": {"duration_ms": 700}},
            {"set_state": "ready_state"},
        ])
        self.assertEqual(raw[several]["app"], {"action": "indicator.success"})

    def test_null_and_absent_rules_from_raw_yaml(self):
        raw = {"schema_version": 2, "events": {
            C.CLIENT_EVENT_STREAM_LIVE.value: None,
            C.SERVER_RECORDING_STARTED.value: {"led": [{"set_state": "listening"}], "sound": {"cue": "start"}},
        }}
        mapping = FeedbackMappingConfig.from_mapping(raw)
        draft = FeedbackSoundDraft(mapping, FeedbackConfig())
        draft.clear_event_sound(C.CLIENT_EVENT_STREAM_LIVE.value)
        self.assertIs(draft.build_mapping().events[C.CLIENT_EVENT_STREAM_LIVE.value],
                      mapping.events[C.CLIENT_EVENT_STREAM_LIVE.value])
        absent = C.CLIENT_TTS_FAILED.value
        self.assertFalse(draft.event(absent).configured)
        draft.clear_event_sound(absent)
        self.assertNotIn(absent, draft.build_mapping().events)
        draft.set_event_sound(absent, cue="error", volume=0.5)
        built = draft.build_mapping()
        self.assertEqual(list(built.events)[-1], absent)
        self.assertEqual(built.events[absent], FeedbackRule(sound=SoundEffect(SoundCueId.ERROR, 0.5)))
        draft.clear_event_sound(C.SERVER_RECORDING_STARTED.value)
        rule = draft.build_mapping().events[C.SERVER_RECORDING_STARTED.value]
        self.assertIsNone(rule.sound)
        self.assertEqual(rule.led, mapping.events[C.SERVER_RECORDING_STARTED.value].led)

    def test_volume_action_and_validation(self):
        name = C.SERVER_RECORDING_ENDED.value
        self.draft.set_event_sound(name, action="stop")
        self.assertEqual(self.draft.event(name).sound, SoundEffect(SoundCueId.STOP, 1.0, "stop"))
        self.assertEqual(self.draft.build_mapping().to_mapping()["events"][name]["sound"],
                         {"cue": "stop", "volume": 1.0, "action": "stop"})
        snapshot = self.draft.build_mapping()
        for kwargs in ({"volume": 1.5}, {"volume": -0.1}, {"volume": float("nan")}, {"volume": True},
                       {"volume": "0.5"}, {"action": "pause"}, {"cue": "beep"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(SoundDraftError):
                self.draft.set_event_sound(name, **kwargs)
        self.assertEqual(self.draft.build_mapping(), snapshot)
        with self.assertRaises(SoundDraftError):
            self.draft.set_event_sound("server.unknown.event", cue="start")
        with self.assertRaises(SoundDraftError):
            self.draft.set_event_sound(C.CLIENT_EVENT_STREAM_LIVE.value, volume=0.5)  # no cue yet

    def test_returning_to_the_original_value_restores_identity(self):
        name = C.SERVER_TRANSCRIPTION_FAILED.value
        original = self.config.feedback_mappings.events[name]
        self.draft.set_event_sound(name, volume=0.3)
        self.assertTrue(self.draft.modified)
        self.draft.set_event_sound(name, volume=1.0)
        self.assertIs(self.draft.build_mapping().events[name], original)
        self.assertFalse(self.draft.modified)
        self.draft.set_event_sound(name, cue="warning")
        self.draft.revert()
        self.assertEqual(self.draft.build_mapping().to_mapping(), self.config.feedback_mappings.to_mapping())

    def test_entries_report_inheritance_and_shared_cues(self):
        activation = self.draft.event(C.SERVER_ACTIVATION_STARTED.value)
        self.assertTrue(activation.inherited)
        self.assertEqual(activation.info.inherits_from, C.CLIENT_HOTKEY_ACCEPTED.value)
        self.assertFalse(self.draft.event(C.SERVER_RECORDING_ENDED.value).inherited)
        stop = self.draft.cue_file(SoundCueId.STOP)
        self.assertEqual(stop.used_by, (C.SERVER_INPUT_CLOSED.value, C.SERVER_RECORDING_ENDED.value))
        self.assertEqual(stop.reference, "bundled:debug/stop.wav")
        # Editing the alias source no longer reaches the materialised alias.
        self.draft.set_event_sound(C.CLIENT_HOTKEY_ACCEPTED.value, volume=0.2)
        self.assertEqual(self.draft.event(C.SERVER_ACTIVATION_STARTED.value).sound.volume, 1.0)

    def test_draft_feeds_the_existing_engine_reconfiguration(self):
        engine = FeedbackEngine(self.config.feedback_mappings)
        self.draft.set_event_sound(C.SERVER_TRANSCRIPTION_COMPLETED.value, volume=0.6)
        mapping = self.draft.build_mapping()
        engine.reconfigure_mapping(mapping)
        self.assertEqual(engine.mapping.rule_for(C.SERVER_TRANSCRIPTION_COMPLETED).sound.volume, 0.6)
        self.assertEqual(mapping.led_targets(), self.config.feedback_mappings.led_targets())
        candidate = self.draft.apply_to(self.config)
        self.assertEqual(candidate.led, self.config.led)
        self.assertEqual(candidate.server, self.config.server)
        self.assertEqual(candidate.v2_profile, self.config.v2_profile)

    def test_sound_only_edits_are_distinguishable_from_led_changes(self):
        from voice_stt_client.core.feedback_sound_editing import mapping_led_changed
        original = self.config.feedback_mappings
        self.draft.set_event_sound(C.SERVER_RECORDING_STARTED.value, cue="error", volume=0.2)
        self.draft.set_event_sound(C.CLIENT_TTS_FAILED.value, cue="error")
        edited = self.draft.build_mapping()
        self.assertNotEqual(edited, original)
        self.assertFalse(mapping_led_changed(original, edited))
        led_edit = dict(edited.events)
        name = C.SERVER_RECORDING_STARTED.value
        led_edit[name] = dataclasses.replace(led_edit[name], led=())
        self.assertTrue(mapping_led_changed(original, FeedbackMappingConfig(2, led_edit)))

    def test_issues_are_diagnostics_not_exceptions(self):
        issues = self.draft.issues()
        self.assertTrue(all(i.severity == "info" for i in issues), issues)
        self.assertIn(C.CLIENT_HOTKEY_ACCEPTED.value,
                      {i.event_id for i in issues if i.code == "sound_inactive_in_v2"})
        broken = FeedbackSoundDraft(self.config.feedback_mappings, dataclasses.replace(
            self.config.feedback, stop_sound="../escape.wav", complete_sound="missing/complete.wav",
            start_sound=None))
        codes = {(i.cue, i.code, i.severity) for i in broken.issues() if i.cue}
        self.assertIn((SoundCueId.STOP, "invalid_path", "error"), codes)
        self.assertIn((SoundCueId.COMPLETE, "missing", "warning"), codes)
        self.assertIn((SoundCueId.START, "cue_unset", "info"), codes)
        broken.build_feedback()  # still hands over; the runtime tolerates it


# ---------------------------------------------------------------------------
# 3. References and safe resolution
# ---------------------------------------------------------------------------


class ReferencesAndResolution(unittest.TestCase):
    def test_all_packaged_cue_values_translate_to_bundled_and_back(self):
        config = packaged_config()
        for cue, name in CUE_CONFIG_FIELDS.items():
            stored = getattr(config.feedback, name)
            with self.subTest(cue=cue):
                reference = stored_to_reference(stored)
                self.assertEqual(reference, f"bundled:debug/{cue.value}.wav")
                self.assertEqual(reference_to_stored(reference), stored)
                self.assertEqual(resolve_sound_value(reference), resolve_sound_value(stored))
                self.assertTrue(resolve_sound_value(reference).is_file())

    def test_relative_values_never_depend_on_the_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            elsewhere = Path(directory) / "cwd"
            (root / "assets").mkdir(parents=True)
            elsewhere.mkdir()
            (elsewhere / "assets").mkdir()
            previous = os.getcwd()
            os.chdir(elsewhere)
            try:
                self.assertEqual(resolve_sound_value("assets/cue.wav", resource_root=root),
                                 root / "assets" / "cue.wav")
                self.assertEqual(resolve_sound_value("bundled:x/y.wav", resource_root=root),
                                 root / "assets" / "feedback_sounds" / "x" / "y.wav")
            finally:
                os.chdir(previous)

    def test_none_absolute_user_and_frozen_root(self):
        self.assertIsNone(resolve_sound_value(None))
        self.assertIsNone(resolve_sound_value(""))
        self.assertIsNone(stored_to_reference(None))
        self.assertIsNone(reference_to_stored(None))
        with tempfile.TemporaryDirectory() as directory:
            absolute = Path(directory) / "cue.wav"
            self.assertEqual(resolve_sound_value(str(absolute), resource_root=Path("ignored")), absolute)
            self.assertEqual(stored_to_reference(str(absolute)), "external:" + absolute.as_posix())
            self.assertEqual(Path(reference_to_stored("external:" + absolute.as_posix())), absolute)
            self.assertEqual(resolve_sound_value("~/cue.wav"), Path("~/cue.wav").expanduser())
            frozen = Path(directory) / "meipass"
            asset = frozen / "voice_stt_client" / "assets" / "feedback_sounds" / "debug" / "start.wav"
            asset.parent.mkdir(parents=True)
            asset.write_bytes(riff(1, 1, 48000, 16, bytes(960)))
            with mock.patch.object(sys, "_MEIPASS", str(frozen), create=True):
                self.assertEqual(package_resource_root(), frozen / "voice_stt_client")
                self.assertEqual(resolve_sound_value("bundled:debug/start.wav"), asset)
                self.assertEqual(resolve_sound_value("assets/feedback_sounds/debug/start.wav"), asset)
                self.assertEqual(inspect_sound_value("bundled:debug/start.wav").status, SoundFileStatus.OK)
                draft = FeedbackSoundDraft(default_mapping(), FeedbackConfig(start_sound="assets/feedback_sounds/debug/start.wav"))
                self.assertEqual(draft.cue_file(SoundCueId.START).reference, "bundled:debug/start.wav")
                self.assertEqual(draft.widget_options()["resource_root"], str(frozen / "voice_stt_client"))

    def test_invalid_values_are_refused_before_touching_the_file_system(self):
        invalid = ["../escape.wav", "assets/../../escape.wav", "..", "foo:bar.wav", "bad\0.wav", "   ",
                   "bundled:../x.wav", "bundled:a\\b.wav", "bundled:", "bundled:/abs.wav", "bundled:a//b.wav",
                   "bundled:C:/x.wav", "external:relative.wav", "external:"]
        if WINDOWS:
            invalid += ["C:drive-relative.wav", "\\rooted.wav", "/rooted.wav"]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(SoundPathError):
                    resolve_sound_value(value, resource_root=Path("Z:/never") if WINDOWS else Path("/never"))
                self.assertEqual(inspect_sound_value(value).status, SoundFileStatus.INVALID_PATH)
        for reference in ("relative.wav", "file:/x.wav", "bundled:debug/start.mp3",
                          "bundled:debug/start.ogg", "external:" + str(Path(tempfile.gettempdir(), "x.mp3"))):
            with self.subTest(reference=reference), self.assertRaises(SoundPathError):
                reference_to_stored(reference)

    def test_legacy_relative_path_outside_the_sound_folder_stays_readable(self):
        draft = FeedbackSoundDraft(default_mapping(), FeedbackConfig(error_sound="resources/legacy.wav"))
        entry = draft.cue_file(SoundCueId.ERROR)
        self.assertEqual(entry.stored, "resources/legacy.wav")
        self.assertEqual(entry.reference, "external:" + (package_resource_root() / "resources" / "legacy.wav").as_posix())
        draft.set_cue_reference(SoundCueId.ERROR, entry.reference)  # same file selected again
        self.assertEqual(draft.build_feedback().error_sound, "resources/legacy.wav")
        self.assertEqual(draft.changed_cues(), ())

    def test_cue_file_edits_translate_without_silent_rewrites(self):
        with tempfile.TemporaryDirectory() as directory:
            native = str(Path(directory) / "Custom.wav")
            draft = FeedbackSoundDraft(default_mapping(), FeedbackConfig(warning_sound=native, cancel_sound=None))
            # The widget may report another case on Windows; the key still matches.
            spelled = "external:" + (Path(native).as_posix().upper() if WINDOWS else Path(native).as_posix())
            self.assertEqual(reference_key(spelled), reference_key(draft.cue_file(SoundCueId.WARNING).reference))
            draft.set_cue_reference(SoundCueId.WARNING, spelled)
            self.assertEqual(draft.build_feedback().warning_sound, native)
            draft.set_cue_reference(SoundCueId.CANCEL, None)
            self.assertFalse(draft.modified)
            draft.set_cue_reference(SoundCueId.CANCEL, "bundled:debug/cancel.wav")
            self.assertEqual(draft.build_feedback().cancel_sound, "assets/feedback_sounds/debug/cancel.wav")
            draft.set_cue_reference(SoundCueId.WARNING, None)
            self.assertIsNone(draft.build_feedback().warning_sound)
            self.assertEqual(set(draft.changed_cues()), {SoundCueId.CANCEL, SoundCueId.WARNING})
            before = draft.build_feedback()
            for bad in ("bundled:../x.wav", "external:x.wav", "bundled:debug/x.mp3", 42):
                with self.subTest(bad=bad), self.assertRaises(SoundDraftError):
                    draft.set_cue_reference(SoundCueId.CANCEL, bad)
            self.assertEqual(draft.build_feedback(), before)
            # Mapping is untouched by file edits.
            self.assertEqual(draft.changed_events(), ())

    def test_widget_options_only_offer_runtime_playable_files(self):
        options = FeedbackSoundDraft(default_mapping(), FeedbackConfig()).widget_options(volume=0.5)
        self.assertEqual(options["extensions"], RUNTIME_SOUND_EXTENSIONS)
        self.assertEqual(options["bundled_path"], BUNDLED_SOUND_ROOT)
        self.assertTrue(Path(options["resource_root"]).is_absolute())
        # AP-FINAL-CONNECTION-R03 (WP5): the client's own sounds/ folder is scanned.
        from voice_stt_client.core.feedback_sound_editing import user_sound_root
        self.assertEqual(options["additional_paths"], (str(user_sound_root()),))
        self.assertIsNone(options["env_variable"])
        self.assertFalse(options["auto_play"])
        self.assertEqual(options["volume"], 0.5)


def default_mapping() -> FeedbackMappingConfig:
    return FeedbackMappingConfig.from_mapping(packaged_raw()["feedback_mappings"])


# ---------------------------------------------------------------------------
# 4. Runtime format contract
# ---------------------------------------------------------------------------


class RuntimeFormatContract(unittest.TestCase):
    def test_header_check_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, (payload, expected) in WAV_CASES.items():
                path = Path(directory) / name
                path.write_bytes(payload)
                with self.subTest(case=name):
                    self.assertEqual(check_sound_file(path).status, expected)
            self.assertEqual(check_sound_file(Path(directory) / "absent.wav").status, SoundFileStatus.MISSING)
            folder = Path(directory) / "folder.wav"
            folder.mkdir()
            self.assertEqual(check_sound_file(folder).status, SoundFileStatus.MISSING)

    def test_every_bundled_asset_satisfies_the_contract(self):
        assets = sorted((PACKAGE_ROOT / "assets" / "feedback_sounds").rglob("*.wav"))
        self.assertEqual(len(assets), 8)
        for path in assets:
            with self.subTest(asset=path.name):
                self.assertEqual(check_sound_file(path).status, SoundFileStatus.OK)

    def test_accepted_files_are_loaded_by_the_runtime_qsoundeffect(self):
        """Load-only cross-check against the actual Qt class; play() is never called."""
        import time
        from PySide6.QtCore import QCoreApplication, QUrl
        from PySide6.QtMultimedia import QMediaDevices, QSoundEffect
        from PySide6.QtWidgets import QApplication
        QApplication.instance() or QApplication([])
        if not QMediaDevices.audioOutputs():
            self.skipTest("no audio output device to back QSoundEffect loading")
        with tempfile.TemporaryDirectory() as directory:
            for name, (payload, expected) in WAV_CASES.items():
                if expected is not SoundFileStatus.OK:
                    continue
                path = Path(directory) / name
                path.write_bytes(payload)
                effect = QSoundEffect()
                with mock.patch.object(effect, "play", side_effect=AssertionError("play() must not run")):
                    effect.setSource(QUrl.fromLocalFile(str(path)))
                    deadline = time.monotonic() + 5
                    while effect.status() not in (QSoundEffect.Status.Ready, QSoundEffect.Status.Error) \
                            and time.monotonic() < deadline:
                        QCoreApplication.processEvents()
                        time.sleep(0.01)
                    with self.subTest(case=name):
                        self.assertEqual(effect.status(), QSoundEffect.Status.Ready)
                effect.setSource(QUrl())
                effect.deleteLater()
                QCoreApplication.processEvents()


# ---------------------------------------------------------------------------
# 5. Runtime player integration (fakes)
# ---------------------------------------------------------------------------


class RuntimePlayerIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.application = QApplication.instance() or QApplication([])

    def factory(self):
        from tests.test_feedback_ui import FakeSoundEffect
        players = []

        def make(parent):
            player = FakeSoundEffect(parent)
            players.append(player)
            return player
        return players, make

    def test_invalid_stored_path_is_a_reported_failure_not_a_crash(self):
        from voice_stt_client.ui.feedback import SoundFeedback, resolve_sound_asset
        players, make = self.factory()
        feedback = SoundFeedback(FeedbackConfig(sounds_enabled=True, start_sound="../../escape.wav",
                                                stop_sound="bundled:../x.wav"), effect_factory=make)
        self.addCleanup(feedback.deleteLater)
        failures = []
        feedback.failure.connect(failures.append)
        # WP5: an unusable stored value never escapes; the cue plays its default.
        self.assertTrue(feedback.play(SoundEffect(SoundCueId.START)))
        self.assertTrue(feedback.play(SoundEffect(SoundCueId.START)))
        self.assertTrue(feedback.play(SoundEffect(SoundCueId.STOP)))
        self.assertEqual(failures, ["fallback:start", "fallback:stop"])
        self.assertEqual([player.source_value.toLocalFile().rsplit("/", 1)[-1] for player in players],
                         ["start.wav", "stop.wav"])
        self.assertEqual(feedback.config.start_sound, "../../escape.wav")
        with self.assertRaises(ValueError):
            resolve_sound_asset("../escape.wav")

    def test_widget_reference_stored_by_a_host_still_resolves_correctly(self):
        from voice_stt_client.ui.feedback import SoundFeedback
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset = root / "assets" / "feedback_sounds" / "x" / "cue.wav"
            asset.parent.mkdir(parents=True)
            asset.write_bytes(riff(1, 1, 48000, 16, bytes(960)))
            players, make = self.factory()
            feedback = SoundFeedback(FeedbackConfig(sounds_enabled=True, complete_sound="bundled:x/cue.wav"),
                                     effect_factory=make, resource_root=root)
            self.addCleanup(feedback.deleteLater)
            self.assertTrue(feedback.play(SoundEffect(SoundCueId.COMPLETE, 0.3)))
            self.assertEqual(Path(players[0].source().toLocalFile()), asset.resolve())
            self.assertEqual(players[0].volume, 0.3)

    def test_drafting_and_diagnostics_never_create_or_play_players(self):
        from voice_stt_client.ui.feedback import SoundFeedback
        config = packaged_config()
        players, make = self.factory()
        feedback = SoundFeedback(config.feedback, effect_factory=make)
        self.addCleanup(feedback.deleteLater)
        draft = FeedbackSoundDraft.from_app_config(config)
        draft.events(); draft.cue_files(); draft.issues(); draft.widget_options()
        draft.set_event_sound(C.SERVER_RECORDING_STARTED.value, volume=0.5)
        feedback.apply_config(draft.build_feedback())
        self.assertEqual(players, [])

    def test_draft_volume_and_stop_reach_the_player_once_through_v2_output(self):
        from tests.test_v2_feedback import DomainFeedback
        from voice_stt_client.ui.feedback import SoundFeedback, V2FeedbackOutput
        config = packaged_config()
        draft = FeedbackSoundDraft.from_app_config(config)
        draft.set_event_sound(C.SERVER_INPUT_CLOSED.value, volume=0.4)
        draft.set_event_sound(C.SERVER_ACTIVATION_STARTED.value, cue="timeout_tick", volume=0.7)
        draft.set_event_sound(C.SERVER_TRANSCRIPTION_CANCELLED.value, cue="timeout_tick", action="stop")
        candidate = draft.apply_to(config)

        players, make = self.factory()
        sound = SoundFeedback(candidate.feedback, effect_factory=make)
        noop = SimpleNamespace(update_feedback_decision=lambda d: None,
                               apply_feedback_snapshot=lambda s: None, show_feedback=lambda m: None)
        output = V2FeedbackOutput(tray=noop, overlay=noop, sound=sound,
                                  led=SimpleNamespace(submit=lambda calls, **kw: None))
        self.addCleanup(output.close)
        self.addCleanup(sound.deleteLater)
        domain = DomainFeedback()
        domain.setUp()
        domain.engine.reconfigure_mapping(candidate.feedback_mappings)

        def apply(decisions):
            for decision in decisions:
                output.apply(decision)

        started = domain.start(source="wake_word")
        apply(started); apply(started)
        tick = sound._effects[SoundCueId.TIMEOUT_TICK]
        self.assertEqual((tick.play_count, tick.volume), (1, 0.7))
        apply(domain.send(p.EventType.ACTIVATION_COMPLETED))
        closing = domain.send(p.EventType.INPUT_CLOSED, reason="timed_out", acceptedSegmentCount=0)
        apply(closing); apply(closing)
        apply(domain.engine.handle_reduction(domain.reduction))
        stop = sound._effects[SoundCueId.STOP]
        self.assertEqual((stop.play_count, stop.volume), (1, 0.4))
        self.assertEqual(tick.stop_count, 1)  # any other cue ends the tick, as before

        # A stale (older revision) replay of the first decisions stays silent.
        apply(started)
        self.assertEqual((tick.play_count, stop.play_count), (1, 1))

        # Explicit stop action of the edited rule stops only that cue's player.
        self.assertTrue(sound.play(draft.build_mapping().rule_for(C.SERVER_TRANSCRIPTION_CANCELLED).sound))
        self.assertEqual((tick.stop_count, stop.stop_count), (2, 0))


if __name__ == "__main__":
    unittest.main()
