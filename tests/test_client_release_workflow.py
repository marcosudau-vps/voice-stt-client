from __future__ import annotations

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


class ClientReleaseWorkflowTests(unittest.TestCase):
    def test_workflow_yaml_and_dsw_build_and_publication_gates(self):
        def parse(name):
            path = ROOT / ".github/workflows" / name
            return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

        ci = parse("ci.yml")
        steps = ci["jobs"]["test-and-build"]["steps"]
        install = next(step for step in steps if step.get("name") == "Install dependencies")
        self.assertLess(install["run"].index("install_ui_wheels.py"), install["run"].index("requirements-dev.txt"))
        self.assertNotIn("VOICE_STT_DSW_WHEEL_URL", install["env"])
        self.assertIn("VOICE_STT_ICON_ENGINE_WHEEL_URL", install["env"])
        self.assertNotIn("VOICE_STT_OVERLAY_WHEEL_URL", install["env"])
        self.assertIn("pip check", install["run"])

        release = parse("release.yml")
        preflight = release["jobs"]["preflight"]["steps"]
        public_check = next(i for i, step in enumerate(preflight) if "--public-check" in step.get("run", ""))
        prepare_bundle = next(i for i, step in enumerate(preflight) if "candidate --dir candidate" in step.get("run", ""))
        self.assertLess(public_check, prepare_bundle)
        self.assertIn("--expected-commit", preflight[prepare_bundle]["run"])

    def test_ci_builds_versioned_release_products_with_pinned_nsis(self):
        from scripts import installer
        text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn(installer.NSIS_URL, text)
        self.assertIn("scripts/installer.py --extract-nsis", text)
        self.assertIn("scripts/build.py --clean --release --installer --makensis", text)
        self.assertIn('VoiceSTT-Client-Setup-$version.exe', text)
        self.assertIn('VoiceSTT-Client-Portable-$version.exe', text)
        self.assertIn("client_release_guard.py candidate --dir candidate", text)
        release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn('"candidate/VoiceSTT-Client-Setup-${version}.exe"', release)
        self.assertIn("assert len(files)==4", release)
        self.assertNotIn("mv ", release)

    def test_tag_last_and_no_tag_push_trigger(self):
        text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("  push:\n", text)
        self.assertLess(text.index("  preflight:"), text.index("  publish-pypi:"))
        self.assertLess(text.index("  publish-pypi:"), text.index("  tag:"))
        self.assertLess(text.index("  tag:"), text.index("  github-release:"))
        self.assertIn("needs: [preflight, publish-pypi]", text)
        self.assertIn("needs: [preflight, tag]", text)
        self.assertLess(text.index("Verify both remote PyPI hashes"), text.index("git tag -a"))
        self.assertIn("source_commit: ${{ steps.identity.outputs.source_commit }}", text)
        self.assertIn("run-id: '${{ inputs.candidate_run_id }}'", text)
        self.assertIn("python scripts/client_release_guard.py verify --dir release", text)


if __name__ == "__main__":
    unittest.main()
