"""AP-FINAL-DELIVERY: one data path resolution for source, installed and portable.

Unit cases use synthetic executables in temporary folders only. The child
process case runs the real config/history/cursor/credential/Qt-settings code
in portable mode against a LOCALAPPDATA that contains legacy bait files, and
proves that nothing outside ``<exe dir>/Data`` is read or written.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from voice_stt_client.core import data_paths as d

ROOT = Path(__file__).resolve().parents[1]


def marker(folder: Path, content) -> Path:
    path = folder / "distribution_variant.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


class VariantMarkerTests(unittest.TestCase):
    def test_no_marker_is_source_unless_frozen(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder) / "distribution_variant.json"
            self.assertEqual(d.read_variant(missing, frozen=False), "source")
            with self.assertRaises(d.DataPathError):
                d.read_variant(missing, frozen=True)

    def test_valid_markers(self):
        with tempfile.TemporaryDirectory() as folder:
            for variant in ("installed", "portable"):
                path = marker(Path(folder), {"schemaVersion": 1, "variant": variant})
                self.assertEqual(d.read_variant(path, frozen=True), variant)

    def test_invalid_markers_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            for content in ("{", {"schemaVersion": 2, "variant": "portable"}, {"schemaVersion": 1, "variant": "source"},
                            {"schemaVersion": 1, "variant": "Portable"}, [], {"schemaVersion": 1}):
                path = marker(Path(folder), content)
                with self.assertRaises(d.DataPathError, msg=repr(content)):
                    d.read_variant(path, frozen=True)

    def test_source_checkout_has_no_marker(self):
        # A marker in the source tree would silently turn every developer run
        # into a "build"; only the build stamps it into the bundle.
        self.assertFalse(d.VARIANT_MARKER.exists())
        self.assertEqual(d.LAYOUT.variant, "source")


class LayoutTests(unittest.TestCase):
    def test_installed_is_exactly_the_established_layout(self):
        env = {"LOCALAPPDATA": r"C:\L"}
        home = Path(r"C:\Users\u")
        installed = d.resolve_layout("installed", environ=env, home=home)
        source = d.resolve_layout("source", environ=env, home=home)
        self.assertEqual(installed.home, home / ".voice-stt" / "client")
        self.assertEqual(installed.config_path, home / ".voice-stt" / "client" / "config.yaml")
        self.assertEqual(installed.legacy_config_path, Path(r"C:\L") / "RealtimeSTT Client" / "config.yaml")
        self.assertEqual(installed.legacy_history_paths, (Path(r"C:\L") / "RealtimeSTT_Client" / "transcript_history.db",))
        self.assertEqual(installed.cursor_path, Path(r"C:\L") / "RealtimeSTT Client" / "event_cursor.json")
        self.assertIsNone(installed.qt_settings_dir)
        self.assertEqual(installed.credential_prefix, "VoiceSTTClient/v2/admin/")
        self.assertEqual({k: v for k, v in vars(installed).items() if k != "variant"},
                         {k: v for k, v in vars(source).items() if k != "variant"})

    def test_installed_keeps_environment_overrides(self):
        layout = d.resolve_layout("installed", environ={"VOICESTT_CLIENT_HOME": r"D:\h", "VOICESTT_CLIENT_CONFIG": r"D:\c.yaml"},
                                  home=Path(r"C:\Users\u"))
        self.assertEqual(layout.home, Path(r"D:\h"))
        self.assertEqual(layout.config_path, Path(r"D:\c.yaml"))
        self.assertEqual(layout.legacy_history_paths, ())
        self.assertEqual(layout.cursor_path, Path(r"D:\h") / "data" / "event_cursor.json")

    def test_portable_lives_beside_the_started_exe_only(self):
        with tempfile.TemporaryDirectory() as folder:
            exe_dir = Path(folder) / "Mein Ordner ü 測試"
            exe_dir.mkdir()
            exe = exe_dir / "umbenannt.exe"
            env = {"VOICESTT_CLIENT_HOME": r"C:\nope", "VOICESTT_CLIENT_CONFIG": r"C:\nope.yaml",
                   "LOCALAPPDATA": r"C:\nope-local"}
            layout = d.resolve_layout("portable", executable=str(exe), environ=env, home=Path(r"C:\nope-home"))
            data = exe_dir.resolve() / "Data"
            self.assertEqual(layout.home, data)
            self.assertEqual(layout.config_path, data / "config.yaml")
            self.assertIsNone(layout.legacy_config_path)
            self.assertEqual(layout.legacy_history_paths, ())
            self.assertEqual(layout.cursor_path, data / "data" / "event_cursor.json")
            self.assertEqual(layout.qt_settings_dir, data / "qt-settings")
            self.assertEqual(layout.credential_prefix, "VoiceSTTClient/v2/portable/admin/")
            self.assertNotIn("nope", repr(layout))
            self.assertFalse(layout.home.exists())  # resolution alone creates nothing

    def test_relative_start_from_foreign_cwd(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "app").mkdir()
            (root / "elsewhere").mkdir()
            previous = Path.cwd()
            os.chdir(root / "app")
            try:
                layout = d.resolve_layout("portable", executable="VoiceSTT-Client-Portable-2.0.0.exe", environ={})
            finally:
                os.chdir(previous)
            self.assertEqual(layout.home, (root / "app").resolve() / "Data")

    def test_moved_exe_follows_its_folder(self):
        first = d.resolve_layout("portable", executable=r"C:\a\x.exe", environ={})
        second = d.resolve_layout("portable", executable=r"E:\stick\y.exe", environ={})
        self.assertEqual(first.home, Path(r"C:\a\Data"))
        self.assertEqual(second.home, Path(r"E:\stick\Data"))

    def test_credential_identities_never_mix(self):
        prefixes = {v: d.resolve_layout(v, executable=r"C:\a\x.exe", environ={}).credential_prefix for v in d.VARIANTS}
        self.assertEqual(prefixes["source"], prefixes["installed"])
        self.assertNotEqual(prefixes["portable"], prefixes["installed"])
        self.assertFalse(prefixes["portable"].startswith(prefixes["installed"]))


class EnsureDataHomeTests(unittest.TestCase):
    def test_creates_and_probes_data(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = d.resolve_layout("portable", executable=str(Path(folder) / "x.exe"), environ={})
            self.assertEqual(d.ensure_data_home(layout), layout.home)
            self.assertTrue(layout.home.is_dir())
            self.assertEqual(list(layout.home.iterdir()), [])  # probe removed

    def test_unusable_location_stops_without_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "Data").write_text("a file blocks the folder", encoding="utf-8")
            layout = d.resolve_layout("portable", executable=str(root / "x.exe"), environ={})
            with self.assertRaises(d.DataPathError) as caught:
                d.ensure_data_home(layout)
            self.assertIn("nicht beschreibbar", str(caught.exception))
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["Data"])

    def test_existing_files_named_like_the_probe_are_never_touched(self):
        # R01-C: a foreign file with the former fixed probe name blocked the
        # probe and was then deleted by the cleanup.
        with tempfile.TemporaryDirectory() as folder:
            layout = d.resolve_layout("portable", executable=str(Path(folder) / "x.exe"), environ={})
            layout.home.mkdir()
            foreign = {".write-probe": "fremder Inhalt", ".write-probe-keep": "auch fremd", "config.yaml": "a: 1\n"}
            for name, text in foreign.items():
                (layout.home / name).write_text(text, encoding="utf-8")
            self.assertEqual(d.ensure_data_home(layout), layout.home)
            self.assertEqual({p.name: p.read_text(encoding="utf-8") for p in layout.home.iterdir()}, foreign)

    def test_failed_probe_reports_and_leaves_existing_data_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = d.resolve_layout("portable", executable=str(Path(folder) / "x.exe"), environ={})
            layout.home.mkdir()
            (layout.home / ".write-probe").write_text("fremder Inhalt", encoding="utf-8")
            (layout.home / "config.yaml").write_text("a: 1\n", encoding="utf-8")
            denied = PermissionError(13, "Zugriff verweigert")
            with patch.object(d.tempfile, "mkstemp", side_effect=denied):
                with self.assertRaises(d.DataPathError) as caught:
                    d.ensure_data_home(layout)
            self.assertIn("nicht beschreibbar", str(caught.exception))
            self.assertIs(caught.exception.__cause__, denied)
            self.assertEqual({p.name: p.read_text(encoding="utf-8") for p in layout.home.iterdir()},
                             {".write-probe": "fremder Inhalt", "config.yaml": "a: 1\n"})

    def test_probe_that_cannot_be_written_removes_only_itself(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = d.resolve_layout("portable", executable=str(Path(folder) / "x.exe"), environ={})
            layout.home.mkdir()
            (layout.home / ".write-probe").write_text("fremder Inhalt", encoding="utf-8")
            with patch.object(d.os, "write", side_effect=OSError(28, "Kein Speicherplatz")):
                with self.assertRaises(d.DataPathError):
                    d.ensure_data_home(layout)
            self.assertEqual([p.name for p in layout.home.iterdir()], [".write-probe"])
            self.assertEqual((layout.home / ".write-probe").read_text(encoding="utf-8"), "fremder Inhalt")

    def test_established_layout_is_not_created_up_front(self):
        with tempfile.TemporaryDirectory() as folder:
            layout = d.resolve_layout("installed", environ={"VOICESTT_CLIENT_HOME": str(Path(folder) / "h")})
            self.assertEqual(d.ensure_data_home(layout), layout.home)
            self.assertFalse(layout.home.exists())


PORTABLE_CHILD = textwrap.dedent(r"""
    import json, os, sys
    from pathlib import Path
    from voice_stt_client.core import data_paths
    exe = Path(sys.argv[1])
    data_paths.LAYOUT = data_paths.resolve_layout("portable", executable=str(exe))
    data_paths.ensure_data_home(data_paths.LAYOUT)
    from voice_stt_client.core.config import AppConfig, DEFAULT_LOG_DIR
    from voice_stt_client.core.history import TranscriptHistoryManager
    from voice_stt_client.core.event_cursor_store import EventCursorStore
    from voice_stt_client.core.credential_store import credential_target
    from voice_stt_client.core.observability.manager import DEFAULT_DB_PATH
    from voice_stt_client.ui.led_feedback import default_state_file as lefx_state
    config = AppConfig.load()
    config.overlay.opacity = 0.42
    config.save_user()
    history = TranscriptHistoryManager(config.history)
    history.add_entry("s", 1, "portable fixture")
    cursor = EventCursorStore()
    cursor.commit(3, endpoint="wss://example.test/v2", server_instance_id="i", protocol_version=2)
    from PySide6.QtCore import QSettings, QCoreApplication
    app = QCoreApplication([])
    app.setOrganizationName("MarcoSudau"); app.setApplicationName("RealtimeSTT Client")
    from voice_stt_client.ui.app_identity import configure_qt_settings_storage
    configure_qt_settings_storage()
    settings = QSettings(); settings.setValue("probe/value", 1); settings.sync()
    print(json.dumps(dict(config=str(config._config_source_path), history=str(history.db_path),
        cursor=str(cursor.path), logs=str(DEFAULT_LOG_DIR), observability=str(DEFAULT_DB_PATH),
        lefx=str(lefx_state()), qt=settings.fileName(), credential=credential_target("https://example.test"),
        opacity=AppConfig.load().overlay.opacity)))
""")


class PortableChildProcessTests(unittest.TestCase):
    def test_every_store_lands_in_data_and_legacy_bait_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            exe_dir = root / "Portable Ü Test"
            exe_dir.mkdir()
            bait_local = root / "bait-localappdata"
            for relative in ("RealtimeSTT Client/config.yaml", "RealtimeSTT_Client/transcript_history.db",
                             "RealtimeSTT Client/event_cursor.json"):
                (bait_local / relative).parent.mkdir(parents=True, exist_ok=True)
                (bait_local / relative).write_bytes(b"overlay:\n  opacity: 0.11\n" if relative.endswith("yaml") else b"bait")
            bait_home = root / "bait-home"
            before = {p: p.read_bytes() for p in bait_local.rglob("*") if p.is_file()}
            env = {k: v for k, v in os.environ.items() if not k.startswith(("VOICESTT_", "QT_"))}
            env.update(LOCALAPPDATA=str(bait_local), VOICESTT_CLIENT_HOME=str(bait_home),
                       VOICESTT_CLIENT_CONFIG=str(bait_home / "c.yaml"), QT_QPA_PLATFORM="offscreen",
                       USERPROFILE=str(root / "bait-profile"), HOME=str(root / "bait-profile"),
                       PYTHONPATH=str(ROOT))
            foreign_cwd = root / "cwd"
            foreign_cwd.mkdir()
            result = subprocess.run([sys.executable, "-c", PORTABLE_CHILD, str(exe_dir / "renamed.exe")],
                                    cwd=foreign_cwd, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            paths = json.loads(result.stdout.strip().splitlines()[-1])
            data = (exe_dir / "Data").resolve()
            self.assertEqual(paths.pop("opacity"), 0.42)
            self.assertTrue(paths.pop("credential").startswith("VoiceSTTClient/v2/portable/admin/"))
            for name, value in paths.items():
                self.assertTrue(Path(value).resolve().is_relative_to(data), (name, value))
            self.assertTrue((data / "config.yaml").is_file())
            self.assertTrue((data / "data" / "transcript_history.db").is_file())
            self.assertTrue(Path(paths["qt"]).is_file())
            self.assertEqual({p: p.read_bytes() for p in bait_local.rglob("*") if p.is_file()}, before)
            self.assertFalse(bait_home.exists())
            self.assertFalse((root / "bait-profile").exists())
            self.assertEqual(list(foreign_cwd.iterdir()), [])


class DataLayoutProbeTests(unittest.TestCase):
    def test_probe_writes_and_rereads_every_store_in_an_isolated_home(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("VOICESTT_", "QT_"))}
            env.update(VOICESTT_CLIENT_HOME=str(root / "home"), LOCALAPPDATA=str(root / "local"),
                       QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(ROOT))
            runs = []
            for write in (True, False):
                out = root / f"probe-{write}.json"
                command = [sys.executable, "-m", "voice_stt_client", "--verify-data-layout",
                           "--verification-output", str(out)] + (["--verification-write"] if write else [])
                result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                runs.append(json.loads(out.read_text(encoding="utf-8")))
            written, reread = runs
            self.assertEqual(written["variant"], "source")
            self.assertEqual(reread["overlayOpacity"], 0.37)
            self.assertEqual(reread["historyProbeEntries"], 1)
            home = (root / "home").resolve()
            for key in ("configPath", "historyDb", "cursorPath", "logDir"):
                self.assertTrue(Path(reread[key]).resolve().is_relative_to(home), (key, reread[key]))
            self.assertEqual(reread["environmentOverrides"], ["VOICESTT_CLIENT_HOME"])
            # Source/installed keep registry QSettings, which the probe never writes.
            self.assertEqual(reread["qtSettingsFormat"], "NativeFormat")
            self.assertIsNone(reread["qtProbeValue"])


class SourceDefaultsTests(unittest.TestCase):
    def test_source_defaults_unchanged(self):
        from voice_stt_client.core import config
        self.assertEqual(config.DEFAULT_USER_DATA_DIR, d.LAYOUT.home)
        self.assertIsNotNone(config.LEGACY_USER_CONFIG_PATH)
        with patch.dict(os.environ, {"VOICESTT_CLIENT_HOME": "", "LOCALAPPDATA": r"C:\L"}):
            layout = d.resolve_layout("source", home=Path(r"C:\Users\u"))
        self.assertEqual(layout.home, Path(r"C:\Users\u") / ".voice-stt" / "client")


if __name__ == "__main__":
    unittest.main()
