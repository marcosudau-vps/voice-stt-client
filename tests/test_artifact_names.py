"""AP-FINAL-DELIVERY §5: one deterministic naming function for every client EXE."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import unittest

from scripts import artifact_names as names
from voice_stt_client.core.version import __version__, read_version

ROOT = Path(__file__).resolve().parents[1]
A, B = "a83f291" + "0" * 33, "b1c2d3e" + "f" * 33


def identity(commit=A, *, dirty=False, source=None, version="2.0.0"):
    return {"schemaVersion": 1, "version": version, "clientCommit": "unknown" if dirty else commit,
            "sourceCommit": source or commit, "sourceDirty": dirty}


class NamingTests(unittest.TestCase):
    def test_release_names(self):
        label = names.build_label(identity(), release=True)
        self.assertEqual(label.exe_name("app"), "VoiceSTT-Client-2.0.0.exe")
        self.assertEqual(label.exe_name("setup"), "VoiceSTT-Client-Setup-2.0.0.exe")
        self.assertEqual(label.exe_name("portable"), "VoiceSTT-Client-Portable-2.0.0.exe")
        self.assertEqual(label.exe_name("uninstall"), "Uninstall-VoiceSTT-Client-2.0.0.exe")

    def test_two_dev_identities_with_the_same_version_never_collide(self):
        first, second = names.build_label(identity(A)), names.build_label(identity(B))
        self.assertEqual(first.exe_name("portable"), "VoiceSTT-Client-Portable-2.0.0-dev-a83f291.exe")
        self.assertEqual(second.exe_name("portable"), "VoiceSTT-Client-Portable-2.0.0-dev-b1c2d3e.exe")
        for kind in names.KINDS:
            self.assertNotEqual(first.exe_name(kind), second.exe_name(kind))
        self.assertNotEqual(names.output_dir(Path("dist"), first), names.output_dir(Path("dist"), second))
        # Deterministic: the same identity always yields the same names.
        self.assertEqual(names.build_label(identity(A)), first)

    def test_dirty_and_unknown_are_marked_and_unique(self):
        dirty = names.build_label(identity(A, dirty=True), build_id="20261129T101500Z")
        self.assertEqual(dirty.exe_name("setup"), "VoiceSTT-Client-Setup-2.0.0-dev-a83f291-dirty-20261129T101500Z.exe")
        again = names.build_label(identity(A, dirty=True), build_id="20261129T101501Z")
        self.assertNotEqual(dirty.exe_name("setup"), again.exe_name("setup"))
        unknown = names.build_label({"version": "2.0.0", "clientCommit": "unknown", "sourceCommit": "unknown",
                                     "sourceDirty": None}, build_id="20261129T101500Z")
        self.assertEqual(unknown.exe_name("app"), "VoiceSTT-Client-2.0.0-unknown-20261129T101500Z.exe")
        self.assertIn("geänderte Quellen", dirty.provenance())
        self.assertNotIn("Commit " + A, dirty.provenance())
        generated = names.build_label(identity(A, dirty=True))
        self.assertRegex(generated.build_id, r"^\d{8}T\d{6}Z$")

    def test_release_mode_never_names_unqualified_states(self):
        for state in (identity(A, dirty=True), {"version": "2.0.0", "clientCommit": "unknown",
                                                 "sourceCommit": "unknown", "sourceDirty": None},
                      identity(A) | {"sourceCommit": B}, identity("abc")):
            with self.assertRaises(names.NamingError, msg=state):
                names.build_label(state, release=True)

    def test_invalid_inputs(self):
        with self.assertRaises(names.NamingError):
            names.build_label(identity(version="2.0"))
        with self.assertRaises(names.NamingError):
            names.build_label(identity(A, dirty=True), build_id="now")
        with self.assertRaises(names.NamingError):
            names.build_label(identity()).exe_name("installer")

    def test_parse_round_trip(self):
        for label in (names.build_label(identity(), release=True), names.build_label(identity(B)),
                      names.build_label(identity(A, dirty=True), build_id="20261129T101500Z")):
            for kind in names.KINDS:
                parsed = names.parse_exe_name(label.exe_name(kind))
                self.assertEqual((parsed["kind"], parsed["version"], parsed["suffix"]), (kind, "2.0.0", label.suffix))
        for wrong in ("voice-stt-client.exe", "VoiceSTT-Client.exe", "VoiceSTT-Client-2.0.0-dev-XYZ.exe",
                      "VoiceSTT-Client-Portable-2.0.exe"):
            self.assertIsNone(names.parse_exe_name(wrong), wrong)

    def test_version_comes_only_from_the_version_file(self):
        self.assertEqual(read_version(ROOT / "VERSION"), __version__)
        self.assertNotIn("2.0.0", (ROOT / "scripts" / "artifact_names.py").read_text(encoding="utf-8")
                         .split('"""', 2)[2])

    def test_utc_build_id(self):
        moment = datetime(2026, 11, 29, 10, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(names.utc_build_id(moment), "20261129T101500Z")

    def test_no_unversioned_generic_exe_name_remains_in_build_paths(self):
        for relative in ("scripts/build.py", "scripts/release.py", "scripts/client_release_guard.py",
                         "voice-stt-client.spec", ".github/workflows/ci.yml", ".github/workflows/release.yml"):
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn("voice-stt-client.exe", text, relative)
            self.assertNotIn("windows-x64.exe", text, relative)


if __name__ == "__main__":
    unittest.main()
