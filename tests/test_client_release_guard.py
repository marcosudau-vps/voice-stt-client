from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

from scripts.client_release_guard import VERSION, candidate_files, pypi_states, sha256


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class ClientReleaseGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.files = {
            "setup": self.root / f"VoiceSTT-Client-Setup-{VERSION}.exe",
            "portable": self.root / f"VoiceSTT-Client-Portable-{VERSION}.exe",
            "wheel": self.root / f"voice_stt_client-{VERSION}-py3-none-any.whl",
            "sdist": self.root / f"voice_stt_client-{VERSION}.tar.gz",
        }
        for kind, path in self.files.items():
            path.write_bytes(kind.encode())

    def test_candidate_has_exact_four_release_named_products(self):
        self.assertEqual(candidate_files(self.root), self.files)
        (self.root / "build-info.json").write_text("{}")  # provenance file is not a product
        self.assertEqual(candidate_files(self.root), self.files)
        (self.root / "extra.exe").write_bytes(b"other")
        with self.assertRaises(ValueError):
            candidate_files(self.root)

    def test_dev_legacy_or_missing_executables_are_refused(self):
        for replacement in (f"VoiceSTT-Client-Portable-{VERSION}-dev-abcdef1.exe", "voice-stt-client.exe",
                            f"voice-stt-client-v{VERSION}-windows-x64.exe", f"VoiceSTT-Client-{VERSION}.exe"):
            with self.subTest(replacement=replacement):
                folder = tempfile.TemporaryDirectory()
                self.addCleanup(folder.cleanup)
                root = Path(folder.name)
                for kind, path in self.files.items():
                    name = replacement if kind == "portable" else path.name
                    (root / name).write_bytes(kind.encode())
                with self.assertRaises(ValueError):
                    candidate_files(root)
        self.files["setup"].unlink()
        with self.assertRaises(ValueError):
            candidate_files(self.root)

    def test_absent_and_match(self):
        def absent(_request, timeout):
            raise urllib.error.HTTPError("url", 404, "missing", {}, None)

        dist = {kind: self.files[kind] for kind in ("wheel", "sdist")}
        self.assertEqual(set(pypi_states(dist, fetch=absent).values()), {"ABSENT"})
        payload = {"urls": [{"filename": p.name, "digests": {"sha256": sha256(p)}} for p in dist.values()]}
        self.assertEqual(
            set(pypi_states(dist, fetch=lambda *_a, **_k: FakeResponse(json.dumps(payload).encode())).values()),
            {"MATCH"},
        )

    def test_conflict_and_unexpected_file_stop(self):
        dist = {kind: self.files[kind] for kind in ("wheel", "sdist")}
        payload = {"urls": [{"filename": self.files["wheel"].name, "digests": {"sha256": "0" * 64}}]}
        with self.assertRaisesRegex(ValueError, "conflict"):
            pypi_states(dist, fetch=lambda *_a, **_k: FakeResponse(json.dumps(payload).encode()))
        payload["urls"][0]["filename"] = "unexpected.whl"
        with self.assertRaisesRegex(ValueError, "unexpected"):
            pypi_states(dist, fetch=lambda *_a, **_k: FakeResponse(json.dumps(payload).encode()))


if __name__ == "__main__":
    unittest.main()
