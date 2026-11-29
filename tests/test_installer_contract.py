"""AP-FINAL-DELIVERY: static contract of the NSIS setup and its generator.

The real install/update/uninstall run is ``scripts/qualify_windows_delivery.py``
(isolated Windows profile, evidence in the delivery work file); these cases
pin what must hold for every build without running makensis.
"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import artifact_names, installer

ROOT = Path(__file__).resolve().parents[1]
NSI = installer.NSI_SCRIPT.read_text(encoding="utf-8")


class FileListTests(unittest.TestCase):
    def tree(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name) / "VoiceSTT-Client-2.0.0"
        for relative in ("VoiceSTT-Client-2.0.0.exe", "_internal/base_library.zip",
                         "_internal/PySide6/plugins/platforms/qwindows.dll", "_internal/odd $name/ä b.txt"):
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(b"x")
        return root

    def test_lists_cover_exactly_the_build_and_never_recurse(self):
        root = self.tree()
        install, uninstall, files = installer.render_file_lists(root)
        self.assertEqual(len(files), 4)
        self.assertEqual(install.count("\nFile "), 4)
        self.assertEqual(uninstall.count("\nDelete "), 4)
        self.assertNotIn("/r", uninstall)
        self.assertNotIn("*", uninstall)
        self.assertIn('Delete "$INSTDIR\\_internal\\odd $$name\\ä b.txt"', uninstall)
        self.assertIn('SetOutPath "$INSTDIR\\_internal\\odd $$name"', install)
        rmdirs = [line for line in uninstall.splitlines() if line.startswith("RMDir")]
        self.assertEqual(rmdirs[0], 'RMDir "$INSTDIR\\_internal\\PySide6\\plugins\\platforms"')
        self.assertEqual(rmdirs[-1], 'RMDir "$INSTDIR\\_internal"')
        self.assertEqual(len(rmdirs), 5)

    def test_unsupported_names_are_refused(self):
        root = self.tree()
        with self.assertRaises(installer.InstallerError):
            installer._nsis_text('a"b')
        with self.assertRaises(installer.InstallerError):
            installer.render_file_lists(root / "missing")


class DefinesTests(unittest.TestCase):
    def test_defines_come_from_the_naming_function(self):
        label = artifact_names.BuildLabel("2.0.0", "dev", "a" * 40, None)
        defines = installer.nsis_defines(label, out_file=Path("o.exe"), files_install=Path("i"),
                                         files_uninstall=Path("u"))
        self.assertEqual(defines["APP_EXE"], "VoiceSTT-Client-2.0.0-dev-aaaaaaa.exe")
        self.assertEqual(defines["UNINSTALL_EXE"], "Uninstall-VoiceSTT-Client-2.0.0-dev-aaaaaaa.exe")
        self.assertEqual(defines["SETUP_EXE"], "VoiceSTT-Client-Setup-2.0.0-dev-aaaaaaa")
        self.assertEqual((defines["VERSION_MAJOR"], defines["VERSION_MINOR"], defines["VERSION_PATCH"]), ("2", "0", "0"))
        self.assertEqual(defines["LABEL"], "2.0.0-dev-aaaaaaa")
        for name in defines:
            self.assertIn(f"!ifndef {name}\n", NSI)


class ToolTests(unittest.TestCase):
    def test_makensis_version_is_pinned(self):
        with self.assertRaises(installer.InstallerError):
            installer.verify_makensis(None)
        with self.assertRaises(installer.InstallerError):
            installer.verify_makensis(Path(sys.executable))  # prints no "v3.13"

    def test_nsis_archive_hash_is_verified_before_extraction(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "nsis-3.13.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("nsis-3.13/makensis.exe", b"not the official build")
            destination = Path(folder) / "out"
            with self.assertRaisesRegex(installer.InstallerError, "hash mismatch"):
                installer.extract_nsis(archive, destination)
            self.assertFalse(destination.exists())

    def test_setup_refuses_overwrite_and_foreign_exes(self):
        label = artifact_names.BuildLabel("2.0.0", "dev", "a" * 40, None)
        with tempfile.TemporaryDirectory() as folder, patch.object(installer, "verify_makensis"):
            out = Path(folder)
            onedir = out / "VoiceSTT-Client-2.0.0-dev-aaaaaaa"
            onedir.mkdir()
            (onedir / label.exe_name("app")).write_bytes(b"MZ")
            (onedir / "other.exe").write_bytes(b"MZ")
            with self.assertRaisesRegex(installer.InstallerError, "unexpected EXEs"):
                installer.build_setup(out, label, onedir, Path("makensis.exe"))
            (onedir / "other.exe").unlink()
            (out / label.exe_name("setup")).write_bytes(b"old")
            with self.assertRaisesRegex(installer.InstallerError, "never overwritten"):
                installer.build_setup(out, label, onedir, Path("makensis.exe"))
            self.assertEqual((out / label.exe_name("setup")).read_bytes(), b"old")


class ScriptContractTests(unittest.TestCase):
    def test_minimal_rights_and_per_user_location(self):
        self.assertIn("RequestExecutionLevel user", NSI)
        self.assertIn('InstallDir "$LOCALAPPDATA\\Programs\\Voice STT Client"', NSI)
        self.assertNotIn("HKLM", NSI)
        self.assertIn('!insertmacro MUI_LANGUAGE "German"', NSI)
        self.assertIn("!insertmacro MUI_PAGE_DIRECTORY", NSI)

    def test_one_stable_apps_entry_with_required_values(self):
        self.assertEqual(set(re.findall(r'!define UNINST_KEY "([^"]+)"', NSI)),
                         {"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\VoiceSTTClient"})
        for value in ("DisplayName", "DisplayVersion", "Publisher", "DisplayIcon", "InstallLocation",
                      "UninstallString", "QuietUninstallString", "EstimatedSize", "VersionMajor", "VersionMinor"):
            self.assertRegex(NSI, rf'WriteReg(?:Str|DWORD) HKCU "\$\{{UNINST_KEY\}}" "{value}"')
        self.assertIn('!define PUBLISHER "marcosudau-vps"', NSI)
        self.assertEqual(artifact_names.PUBLISHER, "marcosudau-vps")

    def test_no_forced_termination_and_no_recursive_delete(self):
        lowered = NSI.lower()
        for forbidden in ("taskkill", "killproc", "nsprocess", "rmdir /r", "delete /rebootok", "rmdir /rebootok"):
            self.assertNotIn(forbidden, lowered)
        self.assertIn("FileOpen $R8 \"$R9\" a", NSI)  # locked EXE = running client

    def test_autostart_is_only_followed_never_created(self):
        writes = [line.strip() for line in NSI.splitlines() if '"${RUN_KEY}"' in line and "WriteRegStr" in line]
        self.assertEqual(writes, ['WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" \'"$INSTDIR\\${APP_EXE}"\''])
        block = NSI[NSI.index("; 5. Autostart"):NSI.index("SectionEnd", NSI.index("; 5. Autostart"))]
        self.assertLess(block.index("ReadRegStr $R7"), block.index("WriteRegStr"))
        self.assertIn("Call PointsIntoInstdir", block)
        self.assertIn('${If} ${FileExists} "$SMSTARTUP\\${LINK_NAME}"', block)

    def test_downgrade_is_refused_and_update_reuses_the_old_uninstaller(self):
        self.assertIn("Ein Downgrade auf ${LABEL} wird nicht unterstützt", NSI)
        self.assertIn("SetErrorLevel 3", NSI)
        self.assertIn("/S /UPDATE _?=$INSTDIR", NSI)
        self.assertIn('Delete "$INSTDIR\\$OldUninstaller"', NSI)

    def test_user_data_only_after_explicit_selection_and_confirmation(self):
        section = NSI[NSI.index('Section /o "un.Auch meine Benutzerdaten löschen"'):]
        self.assertIn("MB_DEFBUTTON2", section)
        self.assertIn("${OrIf} ${Silent}", section)
        self.assertIn('ReadEnvStr $0 "VOICESTT_CLIENT_HOME"', section)
        deletes = re.findall(r'^\s*Delete "([^"]+)"', section, re.M)
        self.assertTrue(all(path.startswith(("$2\\", "$LOCALAPPDATA\\RealtimeSTT Client\\")) for path in deletes), deletes)
        self.assertTrue(all("*" not in path or path.rsplit("\\", 1)[1] not in ("*", "*.*") for path in deletes))
        self.assertNotIn("/r", section)

    def test_program_section_waits_for_close_before_any_change(self):
        section = NSI[NSI.index('Section "Programmdateien"'):NSI.index("SectionEnd", NSI.index('Section "Programmdateien"'))]
        self.assertLess(section.index("Call WaitUntilClosed"), section.index("ExecWait"))
        self.assertLess(section.index("ExecWait"), section.index('!include "${FILES_INSTALL}"'))


if __name__ == "__main__":
    unittest.main()
