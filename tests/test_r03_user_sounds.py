"""AP-FINAL-CONNECTION-R03 WP5: user sound folder, movable references, per-cue fallback."""
from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from voice_stt_client.core.feedback_mapping import SoundCueId
from voice_stt_client.core.feedback_sound_editing import (
    SoundPathError, default_cue_value, inspect_sound_value, package_resource_root, reference_to_stored,
    resolve_sound_value, stored_to_reference,
)


def wav(path: Path) -> Path:
    data = b"\0\0" * 80
    fmt = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(data)) + data
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


class UserReferenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "sounds"
        self.file = wav(self.root / "set" / "Ding.wav")

    def tearDown(self):
        self._tmp.cleanup()

    def test_sound_in_user_folder_is_stored_relative(self):
        stored = reference_to_stored("external:" + self.file.as_posix(), user_root=self.root)
        self.assertEqual(stored, "user:set/Ding.wav")
        self.assertEqual(resolve_sound_value(stored, user_root=self.root), self.root / "set" / "Ding.wav")
        self.assertEqual(stored_to_reference(stored, user_root=self.root), "external:" + self.file.as_posix())

    def test_reference_survives_moving_the_data_folder(self):
        stored = reference_to_stored("external:" + self.file.as_posix(), user_root=self.root)
        moved = Path(self._tmp.name) / "elsewhere" / "sounds"
        wav(moved / "set" / "Ding.wav")
        self.assertTrue(inspect_sound_value(stored, user_root=moved).ok)

    def test_user_reference_cannot_leave_the_folder(self):
        for bad in ("user:../x.wav", "user:/abs.wav", "user:a/../../x.wav", "user:C:x.wav", "user:"):
            with self.subTest(bad), self.assertRaises(SoundPathError):
                resolve_sound_value(bad, user_root=self.root)

    def test_external_file_outside_stays_absolute(self):
        outside = wav(Path(self._tmp.name) / "other" / "x.wav")
        stored = reference_to_stored("external:" + outside.as_posix(), user_root=self.root)
        self.assertEqual(Path(stored), outside)

    def test_no_sound_stays_valid(self):
        self.assertIsNone(reference_to_stored(None, user_root=self.root))
        self.assertTrue(inspect_sound_value(None, user_root=self.root).ok)

    def test_packaged_default_exists_for_every_cue(self):
        for cue in SoundCueId:
            with self.subTest(cue):
                self.assertTrue(inspect_sound_value(default_cue_value(cue),
                                                    resource_root=package_resource_root()).ok)

    def test_widget_scans_user_folder_by_default(self):
        from voice_stt_client.core.config import AppConfig, DEFAULT_CONFIG_PATH
        from voice_stt_client.core.feedback_sound_editing import FeedbackSoundDraft, user_sound_root
        options = FeedbackSoundDraft.from_app_config(AppConfig._load_single(DEFAULT_CONFIG_PATH)).widget_options()
        self.assertEqual(options["additional_paths"], (str(user_sound_root()),))
        self.assertTrue(options["recursive"])


class RuntimeFallbackTests(unittest.TestCase):
    """SoundFeedback keeps the configured value but plays the cue default or nothing."""

    def make(self, **sounds):
        from PySide6.QtCore import QCoreApplication
        from voice_stt_client.core.config import FeedbackConfig
        from voice_stt_client.ui.feedback import SoundFeedback
        QCoreApplication.instance() or QCoreApplication([])
        config = FeedbackConfig(**sounds)
        return SoundFeedback(config), config

    def test_missing_file_uses_packaged_default(self):
        feedback, config = self.make(start_sound="C:/does/not/exist/start.wav")
        path, origin = feedback.usable_path(SoundCueId.START)
        self.assertEqual(origin, "default")
        self.assertTrue(path.is_file())
        self.assertEqual(config.start_sound, "C:/does/not/exist/start.wav")   # original kept

    def test_valid_file_is_used(self):
        feedback, _ = self.make(start_sound=default_cue_value(SoundCueId.STOP))
        path, origin = feedback.usable_path(SoundCueId.START)
        self.assertEqual((path.name, origin), ("stop.wav", "configured"))

    def test_unset_cue_stays_silent(self):
        feedback, _ = self.make(start_sound=None)
        self.assertEqual(feedback.usable_path(SoundCueId.START), (None, "unset"))

    def test_removed_file_falls_back_but_keeps_configured_value(self):
        """§67: selected file removed before playback -> default, value kept."""
        with tempfile.TemporaryDirectory() as folder:
            target = wav(Path(folder) / "gone.wav")
            feedback, config = self.make(start_sound=str(target))
            path, origin = feedback.usable_path(SoundCueId.START)
            self.assertEqual(origin, "configured")
            target.unlink()
            fresh, _ = self.make(start_sound=str(target))
            path, origin = fresh.usable_path(SoundCueId.START)
            self.assertEqual(origin, "default")
            self.assertTrue(path.is_file())
            self.assertEqual(config.start_sound, str(target))

    def test_directory_instead_of_file_falls_back(self):
        """§67: directory instead of a file is not a usable sound."""
        with tempfile.TemporaryDirectory() as folder:
            feedback, _ = self.make(start_sound=folder)
            path, origin = feedback.usable_path(SoundCueId.START)
            self.assertEqual(origin, "default")
            self.assertTrue(path.is_file())

    def test_invalid_wav_content_falls_back(self):
        """§67: corrupt/foreign content with a .wav suffix is refused."""
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "broken.wav"
            target.write_bytes(b"this is plain text, not a WAVE file")
            check = inspect_sound_value(str(target))
            self.assertFalse(check.ok)
            feedback, _ = self.make(start_sound=str(target))
            path, origin = feedback.usable_path(SoundCueId.START)
            self.assertEqual(origin, "default")
            self.assertTrue(path.is_file())

    def test_unsupported_extension_falls_back(self):
        """§67: MP3 and other non-runtime formats fall back to the default."""
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "cue.mp3"
            target.write_bytes(b"ID3" + b"\0" * 64)
            check = inspect_sound_value(str(target))
            self.assertFalse(check.ok)
            feedback, _ = self.make(start_sound=str(target))
            path, origin = feedback.usable_path(SoundCueId.START)
            self.assertEqual(origin, "default")
            self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
