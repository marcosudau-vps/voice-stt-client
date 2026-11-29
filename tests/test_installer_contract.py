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
        # R01-B: every deletion is verified and counted.
        lines = uninstall.splitlines()
        for index, line in enumerate(lines):
            if line.startswith("Delete "):
                target = line[len("Delete "):]
                self.assertEqual(lines[index + 1:index + 3], [f"IfFileExists {target} 0 +2", "IntOp $Failed $Failed + 1"])
        self.assertEqual(installer.longest_path(files), len("_internal\\PySide6\\plugins\\platforms\\qwindows.dll"))
        # Required space as NSIS counts File: per file, rounded up to whole KB.
        self.assertEqual(installer.payload_kb(root), 4)
        self.assertNotIn("/r", uninstall)
        self.assertNotIn("*", uninstall)
        self.assertIn('Delete "$INSTDIR\\_internal\\odd $$name\\ä b.txt"', uninstall)
        self.assertIn('SetOutPath "$INSTDIR\\_internal\\odd $$name"', install)
        rmdirs = [line for line in uninstall.splitlines() if line.startswith("RMDir")]
        self.assertEqual(rmdirs[0], 'RMDir "$INSTDIR\\_internal\\PySide6\\plugins\\platforms"')
        self.assertEqual(rmdirs[-1], 'RMDir "$INSTDIR\\_internal"')
        self.assertEqual(len(rmdirs), 5)

    def test_required_space_rounds_up_per_file(self):
        root = self.tree()
        (root / "big.bin").write_bytes(b"x" * 1025)
        self.assertEqual(installer.payload_kb(root), 6)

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
                                         files_uninstall=Path("u"), longest=89, payload=186775)
        self.assertEqual(defines["LONGEST_PATH"], "89")
        self.assertEqual(defines["PAYLOAD_KB"], "186775")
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
        # The follow-up write, and the rollback that puts back exactly the
        # user's previous own value after a failed update (R01-B).
        self.assertEqual(writes, ['WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" "$OldRun"'] * 2
                         + ['WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" \'"$INSTDIR\\${APP_EXE}"\''])
        rollback = NSI[NSI.index("Function RollBack"):NSI.index("FunctionEnd", NSI.index("Function RollBack"))]
        self.assertEqual(rollback.count('WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" "$OldRun"'), 2)
        self.assertEqual(len(re.findall(r'\$\{If\} \$OldRun != ""\n\s+WriteRegStr HKCU "\$\{RUN_KEY\}" "\$\{RUN_VALUE\}" "\$OldRun"',
                                        rollback)), 2)
        follow = NSI[NSI.index("; Autostart: never switched on"):]
        self.assertIn("StrCpy $OldRun $R7", follow)
        self.assertIn('StrCpy $OldRun ""', follow)      # a foreign entry is never restored by us
        block = NSI[NSI.index("; Autostart: never switched on"):NSI.index("SectionEnd", NSI.index("; Autostart: never switched on"))]
        self.assertLess(block.index("ReadRegStr $R7"), block.index("WriteRegStr"))
        self.assertIn("Call PointsIntoInstdir", block)
        self.assertIn('${If} ${FileExists} "$SMSTARTUP\\${LINK_NAME}"', block)

    def test_downgrade_is_refused_and_update_reuses_the_old_uninstaller(self):
        self.assertIn("Ein Downgrade auf ${LABEL} wird nicht unterstützt", NSI)
        self.assertIn("SetErrorLevel 3", NSI)
        # The old build's own uninstaller cleans only its backup folder (R01-B).
        self.assertEqual(re.findall(r"ExecWait '([^']+)'", NSI), ['"$Backup\\$OldUninstaller" /S /UPDATE _?=$Backup'])
        self.assertIn('Delete "$Backup\\$OldUninstaller"', NSI)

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
        stage = block(NSI, "Function StageUpdate")
        self.assertLess(stage.index("Call WaitUntilClosed"), stage.index("Call ExtractFiles"))
        self.assertNotIn("ExecWait", stage)


def block(text, start, end=None):
    """Body from ``start`` to its FunctionEnd/SectionEnd."""
    begin = text.index(start)
    if end is None:
        end = "SectionEnd" if start.startswith("Section") else "FunctionEnd"
    return text[begin:text.index(end, begin)]


class ErrorPathContractTests(unittest.TestCase):
    """R01-B: errors are detected, reported non-zero and never leave a half state."""

    def test_silent_and_page_targets_share_one_preflight_before_any_change(self):
        check = block(NSI, "Function CheckNewTarget")
        for rule in ('${DirState} "$INSTDIR" $R3', "${If} $R3 == 1", '${FileExists} "$INSTDIR"',
                     'GetTempFileName $R2 "$INSTDIR"', "${LONGEST_PATH}", "${PATH_LIMIT}"):
            self.assertIn(rule, check)
        self.assertNotIn("FileOpen", check)       # unique probe, never a fixed name
        self.assertIn("Call CheckNewTarget", block(NSI, "Function VerifyInstallDirectory"))
        fresh = block(NSI, "Function InstallFresh")
        self.assertLess(fresh.index("Call CheckNewTarget"), fresh.index("!insertmacro FAIL 7"))
        self.assertLess(fresh.index("!insertmacro FAIL 7"), fresh.index("Call ExtractFiles"))
        program = block(NSI, 'Section "Programmdateien"')
        self.assertIn("Call InstallFresh", program)
        self.assertIn("Call StageUpdate", program)
        self.assertEqual(NSI.count('!include "${FILES_INSTALL}"'), 1)
        self.assertIn('!include "${FILES_INSTALL}"', block(NSI, "Function ExtractFiles"))

    def test_silent_install_refuses_a_replaced_d_target(self):
        # NSIS replaces an unusable /D= by InstallDir before .onInit (found in
        # the sandbox dry run); the raw command line still carries it.
        given = block(NSI, "Function GivenTarget")
        self.assertIn("System::Call 'kernel32::GetCommandLineW() t .r0'", given)
        self.assertIn('${If} $3 S== " /D="', given)
        init = block(NSI, "Function .onInit")
        fresh = init[init.index('${If} $OldDir == ""'):init.index("${EndIf}\n  ReadRegDWORD $0")]
        order = ["Call GivenTarget", "${If} ${Silent}", '${AndIf} $Given != ""', "${AndIf} $Given != $INSTDIR",
                 "SetErrorLevel 7", "Quit", "Return"]
        positions = [fresh.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))

    def test_update_stages_completely_and_swaps_by_rename(self):
        stage = block(NSI, "Function StageUpdate")
        order = ['${If} ${FileExists} "$Backup"', "Call ExtractFiles", '${OrIfNot} ${FileExists} "$INSTDIR\\${APP_EXE}"',
                 'SetOutPath "$TEMP"', 'Rename "$Target" "$Backup"', "StrCpy $Phase 3",
                 'Rename "$Staging" "$Target"', "StrCpy $Phase 4"]
        positions = [stage.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("!insertmacro FAIL 4", stage)
        for forbidden in ("DeleteRegKey", "WriteRegStr", "CreateShortCut", "RMDir /r"):
            self.assertNotIn(forbidden, stage)

    def test_existing_staging_folder_is_refused_untouched(self):
        # NACHABNAHME_R01: a non-empty <dir>.update has no proof of ownership, so
        # even files with this build's names in it must stay (exit 7, like .backup).
        stage = block(NSI, "Function StageUpdate")
        check = stage[stage.index('${DirState} "$Staging" $R1'):stage.index('CreateDirectory "$Staging"')]
        self.assertIn("${If} $R1 == 1\n", check)
        self.assertIn("!insertmacro FAIL 7", check[check.index("${If} $R1 == 1\n"):])
        for forbidden in ("CleanNewFiles", "Delete", "RMDir", "Rename", "StrCpy $INSTDIR", "StrCpy $Phase"):
            self.assertNotIn(forbidden, check)
        self.assertLess(stage.index('${If} ${FileExists} "$Backup"'), stage.index('${DirState} "$Staging" $R1'))
        self.assertNotIn("Call CleanNewFiles", stage)
        # Before the first change $Phase is 0, so the rollback of exit 7 touches nothing.
        self.assertLess(stage.index("!insertmacro FAIL 7", stage.index('${DirState} "$Staging" $R1')),
                        stage.index("StrCpy $Phase 2"))

    def test_registration_and_shortcuts_only_after_a_complete_build(self):
        program = block(NSI, 'Section "Programmdateien"')
        # The components page keeps showing the required space of the build.
        self.assertIn("AddSize ${PAYLOAD_KB}", program)
        for forbidden in ("WriteReg", "CreateShortCut"):
            self.assertNotIn(forbidden, program)
            self.assertNotIn(forbidden, block(NSI, "Function InstallFresh"))
        finish = block(NSI, 'Section "-Abschluss"')
        self.assertLess(finish.index('WriteRegStr HKCU "${UNINST_KEY}" "DisplayName"'), finish.index("${If} ${Errors}"))
        self.assertLess(finish.index("Call WriteLinks"), finish.index("StrCpy $Phase 5"))
        self.assertLess(finish.index("StrCpy $Phase 5"), finish.index("Call RemoveBackup"))
        self.assertEqual(finish.count("!insertmacro FAIL 8"), 3)
        self.assertNotIn("CreateShortCut", block(NSI, 'Section /o "Desktop-Verknüpfung"'))

    def test_every_failure_rolls_back_and_sets_a_nonzero_code(self):
        start = NSI.index("!macro FAIL CODE TEXT")
        fail = NSI[start:NSI.index("!macroend", start)]
        self.assertLess(fail.index("Call RollBack"), fail.index("SetErrorLevel $ExitCode"))
        self.assertLess(fail.index("SetErrorLevel $ExitCode"), fail.index("Abort"))
        failed = block(NSI, "Function .onInstFailed")
        self.assertIn("StrCpy $ExitCode 8", failed)
        self.assertIn("Call RollBack", failed)
        rollback = block(NSI, "Function RollBack")
        for step in ('Rename "$Target" "$Staging"', 'Rename "$Backup" "$Target"', "Call CleanNewFiles",
                     'WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "$OldLabel"', "StrCpy $ExitCode 6",
                     "StrCpy $Phase 0"):
            self.assertIn(step, rollback)
        self.assertNotIn("RMDir /r", rollback)
        for code in (4, 7, 8):
            self.assertIn(f"!insertmacro FAIL {code} ", NSI)

    def test_backup_cleanup_never_deletes_foreign_files(self):
        cleanup = block(NSI, "Function RemoveBackup")
        self.assertIn('Rename "$Backup\\$R2" "$Target\\$R2"', cleanup)
        self.assertIn('${AndIfNot} ${FileExists} "$Target\\$R2"', cleanup)
        self.assertEqual(re.findall(r"^\s*(Delete|RMDir) (.+)$", cleanup, re.M),
                         [("Delete", '"$Backup\\$OldUninstaller"'), ("RMDir", '"$Backup"')])

    def test_partial_uninstall_keeps_registration_shortcuts_and_uninstaller(self):
        section = block(NSI, 'Section "un.Programm entfernen"')
        order = ['StrCpy $R9 "$INSTDIR\\${APP_EXE}"', "StrCpy $Failed 0", '!include "${FILES_UNINSTALL}"',
                 "${If} $Failed > 0", "SetErrorLevel 9", 'Delete "$SMPROGRAMS\\${LINK_NAME}"',
                 'DeleteRegKey HKCU "${UNINST_KEY}"', 'ReadRegStr $R7 HKCU "${UNINST_KEY}" "InstallLocation"',
                 'Delete "$INSTDIR\\${UNINSTALL_EXE}"']
        positions = [section.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(section.count("SetErrorLevel 9"), 2)
        self.assertEqual(section.count("Abort"), 2)


if __name__ == "__main__":
    unittest.main()
