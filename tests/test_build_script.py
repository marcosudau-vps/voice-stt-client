from __future__ import annotations

import unittest
from unittest.mock import patch

from scripts import build


class BuildScriptTests(unittest.TestCase):
    def test_inherited_pythonpath_never_reaches_the_analysis(self):
        stamps = dict(version=build.Path("v"), identity=build.Path("i"), variant=build.Path("m"))
        with patch.dict(build.os.environ, {"PYTHONPATH": "C:/fremde/pakete"}):
            env = build.pyinstaller_environment(stamps, "portable", "X")
        self.assertEqual(env["PYTHONPATH"], str(build.REPO_ROOT / "scripts" / "pyinstaller_site"))

    def test_release_build_requires_qualified_python_patch(self) -> None:
        build.verify_build_python((3, 12, 10))

        with self.assertRaisesRegex(build.BuildError, "require Python 3.12.10"):
            build.verify_build_python((3, 12, 14))

    def test_spec_installs_platform_hook_before_application_imports(self) -> None:
        spec_text = build.SPEC_FILE.read_text(encoding="utf-8")
        self.assertIn(
            'runtime_hooks=[str(ROOT / "scripts" / "pyinstaller_runtime_platform.py")]',
            spec_text,
        )

    def test_spec_prevents_python_runtime_from_shadowing_qt_runtime(self) -> None:
        spec_text = build.SPEC_FILE.read_text(encoding="utf-8")
        self.assertIn('name == "ucrtbase.dll"', spec_text)
        self.assertIn('name.startswith("api-ms-win-")', spec_text)
        self.assertIn('name in {"icuuc.dll", "icuin.dll"}', spec_text)
        self.assertIn('name.startswith("icudt")', spec_text)
        self.assertIn('root_runtime_names = {"vcruntime140.dll", "vcruntime140_1.dll"}', spec_text)
        self.assertIn('str(PYSIDE_DIR / runtime_name)', spec_text)

    def test_build_path_excludes_unrelated_process_directories(self) -> None:
        path_parts = build.sanitized_build_path().split(build.os.pathsep)
        self.assertIn(str(build.Path(build.sys.executable).resolve().parent), path_parts)
        self.assertIn(str(build.Path(build.sys.base_prefix).resolve()), path_parts)
        self.assertTrue(any(part.lower().endswith("windows\\system32") for part in path_parts))
        self.assertFalse(any("poppler" in part.lower() for part in path_parts))

    def test_pyinstaller_bootstrap_fixes_platform_before_import(self) -> None:
        events: list[tuple[str, object]] = []

        class FakePlatform:
            system = staticmethod(lambda: "blocked")
            machine = staticmethod(lambda: "blocked")
            win32_ver = staticmethod(lambda *args, **kwargs: ("blocked", "", "", ""))
            _get_machine_win32 = staticmethod(lambda: "blocked")

            class _Processor:
                get = staticmethod(lambda: "blocked")

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            del globals, locals, level
            if name == "platform":
                return FakePlatform
            if name == "PyInstaller.__main__":
                events.append(
                    (
                        "platform",
                        (
                            FakePlatform.system(),
                            FakePlatform.machine(),
                            FakePlatform.win32_ver("ignored"),
                            FakePlatform._get_machine_win32(),
                            FakePlatform._Processor.get(),
                        ),
                    )
                )
                return type("FakePyInstaller", (), {"run": lambda: events.append(("run", True))})
            return __import__(name, fromlist=fromlist)

        namespace = {"__builtins__": {"__import__": fake_import}}
        exec(build.PYINSTALLER_BOOTSTRAP, namespace)

        self.assertEqual(
            events,
            [
                (
                    "platform",
                    (
                        "Windows",
                        "AMD64",
                        ("11", "", "", "Multiprocessor Free"),
                        "AMD64",
                        "AMD64",
                    ),
                ),
                ("run", True),
            ],
        )

    def _isolated_build(self, run_side_effect, **kwargs):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = build.Path(folder.name)
        identity = {"schemaVersion": 1, "version": "1.2.3", "clientCommit": "a" * 40,
                    "sourceCommit": "a" * 40, "sourceDirty": False}
        with (
            patch.object(build, "read_version", return_value="1.2.3"),
            patch.object(build, "source_identity", return_value=identity),
            patch.object(build, "DIST_DIR", root / "dist"),
            patch.object(build, "BUILD_DIR", root / "build"),
            patch.object(build, "run", side_effect=run_side_effect) as run_command,
        ):
            result = build.build(**kwargs)
        return root, result, run_command

    @staticmethod
    def _fake_pyinstaller(calls):
        def fake(command, *, env):
            calls.append((list(command), dict(env)))
            out = build.Path(command[command.index("--distpath") + 1])
            stem = env["VOICE_STT_EXE_NAME"]
            exe = out / "onedir" / f"{stem}.exe" if env["VOICE_STT_BUILD_KIND"] == "onedir" else out / f"{stem}.exe"
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_bytes(b"MZ")
        return fake

    def test_build_invokes_bootstrap_instead_of_module_entrypoint(self) -> None:
        import json
        calls = []
        seen = {}

        def check_stamp(command, *, env):
            identity_path = build.Path(env["VOICE_STT_BUILD_IDENTITY_FILE"])
            self.assertEqual(identity_path.name, "build_identity.json")
            self.assertNotEqual(identity_path.parent, build.BUILD_DIR)
            self.assertTrue(identity_path.is_file())
            self.assertEqual(identity_path.parent, build.Path(env["VOICE_STT_VERSION_FILE"]).parent)
            variant = json.loads(build.Path(env["VOICE_STT_VARIANT_FILE"]).read_text(encoding="utf-8"))
            seen[env["VOICE_STT_BUILD_KIND"]] = (variant, env["VOICE_STT_EXE_NAME"],
                                                 build.Path(env["VOICE_STT_VERSION_FILE"]).read_text(encoding="utf-8"))
            self._fake_pyinstaller(calls)(command, env=env)

        root, artifacts, _ = self._isolated_build(check_stamp, smoke_test=False)
        self.assertEqual(len(calls), 2)
        for command, environment in calls:
            self.assertFalse(build.Path(environment["VOICE_STT_BUILD_IDENTITY_FILE"]).exists())
            self.assertEqual(command[1:3], ["-c", build.PYINSTALLER_BOOTSTRAP])
            self.assertNotIn("-m", command)
            self.assertEqual(environment["PYTHONPATH"], str(build.REPO_ROOT / "scripts" / "pyinstaller_site"))
        self.assertEqual(seen["onedir"][0], {"schemaVersion": 1, "variant": "installed"})
        self.assertEqual(seen["portable"][0], {"schemaVersion": 1, "variant": "portable"})
        self.assertEqual(seen["onedir"][1], "VoiceSTT-Client-1.2.3-dev-aaaaaaa")
        self.assertEqual(seen["portable"][1], "VoiceSTT-Client-Portable-1.2.3-dev-aaaaaaa")
        self.assertIn("OriginalFilename', 'VoiceSTT-Client-Portable-1.2.3-dev-aaaaaaa.exe'", seen["portable"][2])
        out = root / "dist" / "1.2.3-dev-aaaaaaa"
        self.assertEqual(artifacts["app"],
                         out / "onedir" / "VoiceSTT-Client-1.2.3-dev-aaaaaaa.exe")
        self.assertEqual(artifacts["portable"], out / "VoiceSTT-Client-Portable-1.2.3-dev-aaaaaaa.exe")
        info = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
        self.assertEqual((info["label"], info["mode"]), ("1.2.3-dev-aaaaaaa", "dev"))
        self.assertIn("VoiceSTT-Client-Portable-1.2.3-dev-aaaaaaa.exe", (out / "SHA256SUMS.txt").read_text())

    def test_existing_build_output_is_never_overwritten(self) -> None:
        calls = []
        root, _, _ = self._isolated_build(self._fake_pyinstaller(calls), smoke_test=False)
        info = root / "dist" / "1.2.3-dev-aaaaaaa" / "build-info.json"
        before = info.read_bytes()
        with (
            patch.object(build, "read_version", return_value="1.2.3"),
            patch.object(build, "source_identity", return_value={
                "schemaVersion": 1, "version": "1.2.3", "clientCommit": "a" * 40,
                "sourceCommit": "a" * 40, "sourceDirty": False}),
            patch.object(build, "DIST_DIR", root / "dist"),
            patch.object(build, "run", side_effect=AssertionError("must not run")),
        ):
            with self.assertRaisesRegex(build.BuildError, "never overwritten"):
                build.build(smoke_test=False)
        self.assertEqual(info.read_bytes(), before)

    def test_release_mode_refuses_dirty_sources(self) -> None:
        with (
            patch.object(build, "read_version", return_value="1.2.3"),
            patch.object(build, "source_identity", return_value={
                "schemaVersion": 1, "version": "1.2.3", "clientCommit": "unknown",
                "sourceCommit": "a" * 40, "sourceDirty": True}),
            patch.object(build, "run", side_effect=AssertionError("must not run")),
        ):
            with self.assertRaisesRegex(build.BuildError, "clean, exact client commit"):
                build.build(smoke_test=False, release=True)

    def test_clean_removes_only_the_work_folder(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = build.Path(folder)
            with patch.object(build, "REPO_ROOT", root), patch.object(build, "BUILD_DIR", root / "build"):
                (root / "build").mkdir()
                (root / "dist" / "1.0.0").mkdir(parents=True)
                build.clean_outputs()
                self.assertFalse((root / "build").exists())
                self.assertTrue((root / "dist" / "1.0.0").is_dir())
                with self.assertRaises(build.BuildError):
                    build._validated_output_dir(root / "dist")

    def test_frozen_smoke_checks_version_and_gui_runtime(self) -> None:
        import json
        calls, commands = [], []
        icon = build.sha256_file(build.ICON_FILE)

        def smoke(command, folder, env, **kwargs):
            commands.append(list(command))
            if "--verification-output" in command:
                exe = build.Path(command[0])
                portable = "Portable" in exe.name
                build.Path(command[-1]).write_text(json.dumps({
                    "result": "PASS", "buildIdentity": {"clientCommit": "a" * 40},
                    "distribution": {"variant": "portable" if portable else "installed", "iconSha256": icon,
                                     "iconSizes": [16, 20, 24, 32, 40, 48, 64, 96, 128, 256],
                                     "dataHome": str(exe.resolve().parent / "Data")}}))
            self.assertNotEqual(build.Path(folder), build.REPO_ROOT)
            return type("Completed", (), {"returncode": 0, "stdout": ""})()

        with (
            patch.object(build, "verify_frozen_feedback_assets"),
            patch.object(build, "run_frozen_smoke", side_effect=smoke),
        ):
            _, artifacts, _ = self._isolated_build(self._fake_pyinstaller(calls), smoke_test=True)
        self.assertEqual(
            [c[:2] for c in commands],
            [[str(artifacts["app"]), "--version"], [str(artifacts["app"]), "--verify-gui-runtime"],
             [str(artifacts["portable"]), "--version"], [str(artifacts["portable"]), "--verify-gui-runtime"]],
        )

    def test_probe_verification_rejects_wrong_identity_variant_and_icon(self) -> None:
        import copy
        from scripts import artifact_names
        label = artifact_names.BuildLabel("1.2.3", "dev", "a" * 40, None)
        exe = build.Path(build.tempfile.gettempdir()) / "no-such-dir-voice-stt" / "x.exe"
        good = {"result": "PASS", "buildIdentity": {"clientCommit": "a" * 40},
                "distribution": {"variant": "portable", "iconSha256": build.sha256_file(build.ICON_FILE),
                                 "iconSizes": [16, 20, 24, 32, 40, 48, 64, 96, 128, 256],
                                 "dataHome": str(exe.resolve().parent / "Data")}}
        build.verify_probe(good, kind="portable", label=label, exe_path=exe)
        for path, value in ((("buildIdentity", "clientCommit"), "b" * 40), (("distribution", "variant"), "installed"),
                            (("distribution", "iconSha256"), "0" * 64), (("distribution", "iconSizes"), [16, 32]),
                            (("distribution", "dataHome"), "C:/elsewhere/Data")):
            bad = copy.deepcopy(good)
            bad[path[0]][path[1]] = value
            with self.assertRaises(build.BuildError, msg=path):
                build.verify_probe(bad, kind="portable", label=label, exe_path=exe)
        dirty = artifact_names.BuildLabel("1.2.3", "dirty", "a" * 40, "20261129T120000Z")
        with self.assertRaisesRegex(build.BuildError, "must not claim a clean commit"):
            build.verify_probe(good, kind="portable", label=dirty, exe_path=exe)

    def test_smoke_timeout_kills_bootloader_tree_before_cleanup(self) -> None:
        from unittest.mock import MagicMock
        process = MagicMock(pid=12345)
        process.communicate.side_effect = [build.subprocess.TimeoutExpired(['owned.exe'], 60), ('', None)]
        process.poll.return_value = None
        with (patch.object(build.subprocess, 'Popen', return_value=process),
              patch.object(build.subprocess, 'run') as terminate):
            with self.assertRaisesRegex(build.BuildError, 'Frozen smoke timed out'):
                build.run_frozen_smoke(['owned.exe', '--verify-gui-runtime'], 'owned-folder', {})
        terminate.assert_called_once_with(['taskkill', '/PID', '12345', '/T', '/F'],
            capture_output=True, check=False, creationflags=build.subprocess.CREATE_NO_WINDOW)
        process.kill.assert_called_once()
        self.assertEqual(process.communicate.call_args_list[-1].kwargs, {'timeout': 10})

    def test_real_timeout_releases_temporary_cwd(self) -> None:
        # A real parent/child tree, including inherited cwd/pipe handles. If
        # either survives, Windows refuses TemporaryDirectory cleanup.
        script = ('import subprocess,sys,time; '
            'subprocess.Popen([sys.executable,"-c","import time;time.sleep(20)"]); '
            'time.sleep(20)')
        with build.tempfile.TemporaryDirectory(prefix='owned-smoke-timeout-') as folder:
            with self.assertRaisesRegex(build.BuildError, 'Frozen smoke timed out'):
                build.run_frozen_smoke([build.sys.executable, '-c', script], folder,
                    build.os.environ.copy(), timeout=.5)
        self.assertFalse(build.Path(folder).exists())

    def test_feedback_archive_check_rejects_missing_sound(self) -> None:
        with patch("PyInstaller.archive.readers.CArchiveReader") as reader:
            reader.return_value.toc = {"voice_stt_client\\config.yaml": (0,)}
            with self.assertRaises(build.BuildError):
                build.verify_frozen_feedback_assets(build.Path("portable.exe"))

    def test_expected_assets_include_variant_marker_and_icon(self) -> None:
        expected = build.expected_package_assets()
        self.assertIn("voice_stt_client/distribution_variant.json", expected)
        self.assertIn("voice_stt_client/assets/icons/VoiceSTT.ico", expected)
        self.assertIn("voice_stt_client/ui/settings_v2/resources/catalog_bindings.json", expected)

    def test_spec_names_nothing_itself_and_embeds_icon(self) -> None:
        spec_text = build.SPEC_FILE.read_text(encoding="utf-8")
        self.assertNotIn('name="voice-stt-client"', spec_text)
        self.assertIn('icon=str(APP_ICON)', spec_text)
        self.assertIn('(variant_file, "voice_stt_client")', spec_text)
        self.assertIn("COLLECT(", spec_text)
        self.assertIn(f'ONEDIR_FOLDER = "{build.ONEDIR_FOLDER}"', spec_text)


if __name__ == "__main__":
    unittest.main()
