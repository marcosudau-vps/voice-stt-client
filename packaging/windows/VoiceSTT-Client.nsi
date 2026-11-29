; Voice STT Client - Setup (NSIS 3.13, Unicode). AP-FINAL-DELIVERY.
;
; Built only by scripts/installer.py, which passes every name and version via
; /D defines derived from scripts/artifact_names.py and generates the exact
; file lists (FILES_INSTALL / FILES_UNINSTALL) from the onedir build. Nothing
; here invents a version or deletes a folder recursively.
;
; Contract (docs/WINDOWS_DELIVERY.md):
; * per-user installation, no administrator rights (RequestExecutionLevel user),
;   default "$LOCALAPPDATA\Programs\Voice STT Client", directory selectable;
; * one stable Apps entry: HKCU\...\Uninstall\VoiceSTTClient;
; * a new target (page, /S, /D) must be absent or empty, writable and short
;   enough - checked before any change (exit 7);
; * update = new setup over the existing installation: the new build is staged
;   completely in "<dir>.update", then swapped in by two renames; the old build
;   waits in "<dir>.backup" until registration and shortcuts are written, and
;   only then its own uninstaller removes exactly its files (/UPDATE keeps
;   registry, autostart, data). Any failure before that restores the old
;   installation (exit 8; exit 6 if it could not be restored automatically);
; * an incomplete build is never registered and gets no shortcut;
; * the uninstaller verifies every deletion: a file it cannot remove keeps the
;   Apps entry, shortcuts and uninstaller for a repair or a second run (exit 9);
; * downgrade (lower VERSION than installed) is refused;
; * a running client is detected (its EXE is locked) and the user is asked to
;   close it - nothing is ever terminated; an installation that is still in use
;   is not changed (exit 4);
; * autostart is never switched on; an existing own entry follows the new EXE;
; * user data stay unless the user explicitly selects and confirms deletion.

!ifndef PRODUCT_VERSION
  !error "PRODUCT_VERSION missing: build only via scripts/installer.py"
!endif
!ifndef VERSION_MAJOR
  !error "VERSION_MAJOR missing: build only via scripts/installer.py"
!endif
!ifndef VERSION_MINOR
  !error "VERSION_MINOR missing: build only via scripts/installer.py"
!endif
!ifndef VERSION_PATCH
  !error "VERSION_PATCH missing: build only via scripts/installer.py"
!endif
!ifndef LABEL
  !error "LABEL missing: build only via scripts/installer.py"
!endif
!ifndef APP_EXE
  !error "APP_EXE missing: build only via scripts/installer.py"
!endif
!ifndef UNINSTALL_EXE
  !error "UNINSTALL_EXE missing: build only via scripts/installer.py"
!endif
!ifndef SETUP_OUTFILE
  !error "SETUP_OUTFILE missing: build only via scripts/installer.py"
!endif
!ifndef ICON_FILE
  !error "ICON_FILE missing: build only via scripts/installer.py"
!endif
!ifndef FILES_INSTALL
  !error "FILES_INSTALL missing: build only via scripts/installer.py"
!endif
!ifndef FILES_UNINSTALL
  !error "FILES_UNINSTALL missing: build only via scripts/installer.py"
!endif
!ifndef PROVENANCE
  !error "PROVENANCE missing: build only via scripts/installer.py"
!endif
!ifndef SETUP_EXE
  !error "SETUP_EXE missing: build only via scripts/installer.py"
!endif
!ifndef LONGEST_PATH
  !error "LONGEST_PATH missing: build only via scripts/installer.py"
!endif
!ifndef PAYLOAD_KB
  !error "PAYLOAD_KB missing: build only via scripts/installer.py"
!endif

Unicode true
ManifestDPIAware true
RequestExecutionLevel user
SetCompressor /SOLID lzma
CRCCheck on
ShowInstDetails show
ShowUninstDetails show

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"

!define PRODUCT_NAME "Voice STT Client"
!define PUBLISHER "marcosudau-vps"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\VoiceSTTClient"
!define RUN_KEY "Software\Microsoft\Windows\CurrentVersion\Run"
!define RUN_VALUE "Voice STT Client"
!define LINK_NAME "Voice STT Client.lnk"
; Qt metadata of the client (QSettings organisation/application, ui/application.py).
!define QT_SETTINGS_KEY "Software\MarcoSudau\RealtimeSTT Client"
; Staging and backup folders of an update, next to the installation folder.
!define STAGING_SUFFIX ".update"
!define BACKUP_SUFFIX ".backup"
; Longest file path: folder + "\" + longest relative path + staging suffix < MAX_PATH (260).
!define PATH_LIMIT 259

Name "${PRODUCT_NAME}"
Caption "${PRODUCT_NAME} ${LABEL} - Setup"
UninstallCaption "${PRODUCT_NAME} ${LABEL} - Deinstallation"
OutFile "${SETUP_OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\Voice STT Client"
BrandingText "${PRODUCT_NAME} ${LABEL}"

VIProductVersion "${VERSION_MAJOR}.${VERSION_MINOR}.${VERSION_PATCH}.0"
VIFileVersion "${VERSION_MAJOR}.${VERSION_MINOR}.${VERSION_PATCH}.0"
VIAddVersionKey /LANG=0 "ProductName" "${PRODUCT_NAME}"
VIAddVersionKey /LANG=0 "ProductVersion" "${LABEL}"
VIAddVersionKey /LANG=0 "FileVersion" "${PRODUCT_VERSION}"
VIAddVersionKey /LANG=0 "CompanyName" "${PUBLISHER}"
VIAddVersionKey /LANG=0 "FileDescription" "Voice STT Client Setup"
VIAddVersionKey /LANG=0 "InternalName" "${SETUP_EXE}"
VIAddVersionKey /LANG=0 "OriginalFilename" "${SETUP_EXE}.exe"
VIAddVersionKey /LANG=0 "Comments" "${PROVENANCE}"
VIAddVersionKey /LANG=0 "LegalCopyright" "${PUBLISHER}"

!define MUI_ICON "${ICON_FILE}"
!define MUI_UNICON "${ICON_FILE}"
!define MUI_ABORTWARNING
!define MUI_UNABORTWARNING
!define MUI_COMPONENTSPAGE_NODESC

Var IsUpdate
Var OldDir
Var OldExe
Var OldUninstaller
Var OldLabel
Var UpdateMode
; Values of the installed build, to restore its registration after a failure.
Var OldMajor
Var OldMinor
Var OldPatch
Var OldSize
Var OldDesktop
Var OldRun
; Transaction state of this setup run (see RollBack).
Var Phase          ; 0 nothing changed, 1 fresh files, 2 staging, 3 old moved, 4 new in place, 5 committed
Var Target
Var Staging
Var Backup
Var CreatedDir     ; 1: the fresh target folder did not exist before
Var RegWritten     ; 1: Apps registration written by this run
Var LinksWritten   ; 1: shortcuts written by this run
Var StartupFollowed
Var ExitCode
Var Failed         ; files the generated delete list could not remove
Var Given          ; the folder given with /D=, as typed

!define MUI_WELCOMEPAGE_TITLE "Willkommen beim Setup von ${PRODUCT_NAME}"
!define MUI_WELCOMEPAGE_TEXT "Dieses Setup installiert ${PRODUCT_NAME} ${LABEL} für Ihr Windows-Benutzerkonto. Administratorrechte sind nicht erforderlich.$\r$\n$\r$\nIhre Einstellungen und Ihr Verlauf bleiben bei Installation, Update und Deinstallation erhalten.$\r$\n$\r$\nKlicken Sie auf „Weiter“, um fortzufahren."
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipDirectoryOnUpdate
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE VerifyInstallDirectory
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "${PRODUCT_NAME} jetzt starten"
!define MUI_FINISHPAGE_RUN_NOTCHECKED
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_COMPONENTS
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "German"

; ---------------------------------------------------------------- helpers
; Waits until $R9 (an EXE path) is no longer locked by a running client.
!macro WAIT_UNTIL_CLOSED PREFIX
Function ${PREFIX}WaitUntilClosed
  ${If} $R9 == ""
    Return
  ${EndIf}
  ${IfNot} ${FileExists} "$R9"
    Return
  ${EndIf}
  retry:
    ClearErrors
    FileOpen $R8 "$R9" a
    ${IfNot} ${Errors}
      FileClose $R8
      Return
    ${EndIf}
    ${If} ${Silent}
      SetErrorLevel 4
      Quit
    ${EndIf}
    MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "${PRODUCT_NAME} wird gerade ausgeführt.$\r$\n$\r$\nBitte beenden Sie die Anwendung über das Tray-Symbol (Menü „Beenden“) und klicken Sie dann auf „Wiederholen“.$\r$\n$\r$\n„Abbrechen“ beendet den Vorgang ohne Änderungen. Die Anwendung wird nicht zwangsweise beendet." IDRETRY retry
    SetErrorLevel 4
    Quit
FunctionEnd
!macroend
!insertmacro WAIT_UNTIL_CLOSED ""
!insertmacro WAIT_UNTIL_CLOSED "un."

; $R7 = registry value text; sets $R6 = 1 when it starts with $INSTDIR\ (quoted or not).
!macro POINTS_INTO_INSTDIR PREFIX
Function ${PREFIX}PointsIntoInstdir
  StrCpy $R6 0
  StrCpy $R5 $R7 1
  ${If} $R5 == '"'
    StrCpy $R7 $R7 "" 1
  ${EndIf}
  StrLen $R4 "$INSTDIR\"
  StrCpy $R5 $R7 $R4
  ${If} $R5 == "$INSTDIR\"
    StrCpy $R6 1
  ${EndIf}
FunctionEnd
!macroend
!insertmacro POINTS_INTO_INSTDIR ""
!insertmacro POINTS_INTO_INSTDIR "un."

; ---------------------------------------------------------------- installer
; Stops the setup: message (not silent), restore of the previous state, exit code.
!macro FAIL CODE TEXT
  StrCpy $ExitCode ${CODE}
  DetailPrint "Abbruch (Code ${CODE})."
  ${IfNot} ${Silent}
    MessageBox MB_OK|MB_ICONSTOP "${TEXT}"
  ${EndIf}
  Call RollBack
  SetErrorLevel $ExitCode
  Abort
!macroend

; Removes exactly this build's files from $INSTDIR, then its empty folders;
; $Failed counts the files that are still there afterwards.
Function CleanNewFiles
  StrCpy $Failed 0
  !include "${FILES_UNINSTALL}"
  Delete "$INSTDIR\${UNINSTALL_EXE}"
  IfFileExists "$INSTDIR\${UNINSTALL_EXE}" 0 +2
  IntOp $Failed $Failed + 1
FunctionEnd

; Exactly the files of this build into $INSTDIR (generated list), then its
; uninstaller. The error flag reports any file that was not written.
Function ExtractFiles
  ClearErrors
  !include "${FILES_INSTALL}"
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\${UNINSTALL_EXE}"
FunctionEnd

; $R0 = "" when $INSTDIR may receive a new installation, otherwise the reason.
; $R3 = state before the check (-1 missing, 0 empty). Nothing remains changed.
Function CheckNewTarget
  StrCpy $R0 ""
  StrLen $R1 "$INSTDIR"
  IntOp $R1 $R1 + ${LONGEST_PATH}
  StrLen $R2 "${STAGING_SUFFIX}"
  IntOp $R1 $R1 + $R2
  IntOp $R1 $R1 + 1
  ${If} $R1 > ${PATH_LIMIT}
    StrCpy $R0 "Der Ordnerpfad „$INSTDIR“ ist zu lang für die Programmdateien.$\r$\n$\r$\nBitte wählen Sie einen kürzeren Pfad, z. B. den vorgeschlagenen."
    Return
  ${EndIf}
  ${DirState} "$INSTDIR" $R3
  ${If} $R3 == 1
    StrCpy $R0 "Der Ordner „$INSTDIR“ ist nicht leer.$\r$\n$\r$\nBitte wählen Sie einen leeren oder neuen Ordner, damit bei einer Deinstallation nur eigene Dateien entfernt werden."
    Return
  ${EndIf}
  ${If} $R3 == -1
  ${AndIf} ${FileExists} "$INSTDIR"
    StrCpy $R0 "„$INSTDIR“ ist eine Datei und kein Ordner.$\r$\n$\r$\nBitte wählen Sie einen leeren oder neuen Ordner."
    Return
  ${EndIf}
  ClearErrors
  CreateDirectory "$INSTDIR"
  ClearErrors
  GetTempFileName $R2 "$INSTDIR"
  ${If} ${Errors}
  ${OrIf} $R2 == ""
    StrCpy $R0 "In „$INSTDIR“ kann nicht geschrieben werden.$\r$\n$\r$\nDieses Setup arbeitet ohne Administratorrechte. Bitte wählen Sie einen Ordner in Ihrem Benutzerprofil, z. B. den vorgeschlagenen."
  ${Else}
    Delete "$R2"
  ${EndIf}
  ${If} $R3 == -1
    RMDir "$INSTDIR"
  ${EndIf}
FunctionEnd

; Fresh installation: exactly the files of this build into the checked folder.
Function InstallFresh
  Call CheckNewTarget
  ${If} $R0 != ""
    !insertmacro FAIL 7 "$R0$\r$\n$\r$\nEs wurde nichts geändert."
  ${EndIf}
  StrCpy $CreatedDir 0
  ${If} $R3 == -1
    StrCpy $CreatedDir 1
  ${EndIf}
  StrCpy $Target $INSTDIR
  StrCpy $Phase 1
  Call ExtractFiles
  ${If} ${Errors}
  ${OrIfNot} ${FileExists} "$INSTDIR\${APP_EXE}"
  ${OrIfNot} ${FileExists} "$INSTDIR\${UNINSTALL_EXE}"
    !insertmacro FAIL 8 "Die Programmdateien konnten nicht vollständig geschrieben werden.$\r$\n$\r$\nDie bereits geschriebenen Dateien werden wieder entfernt; es wird nichts registriert."
  ${EndIf}
  SetOutPath "$TEMP"
FunctionEnd

; Update: stage the new build completely, then swap it in by two renames.
Function StageUpdate
  ; Nothing is changed while the installed client is still running.
  StrCpy $R9 "$INSTDIR\$OldExe"
  Call WaitUntilClosed
  StrCpy $Target $INSTDIR
  StrCpy $Staging "$INSTDIR${STAGING_SUFFIX}"
  StrCpy $Backup "$INSTDIR${BACKUP_SUFFIX}"
  StrLen $R1 "$Staging"
  IntOp $R1 $R1 + ${LONGEST_PATH}
  IntOp $R1 $R1 + 1
  ${If} $R1 > ${PATH_LIMIT}
    !insertmacro FAIL 7 "Der Installationspfad „$Target“ ist zu lang für ein sicheres Update.$\r$\n$\r$\nEs wurde nichts geändert."
  ${EndIf}
  ${If} ${FileExists} "$Backup"
    !insertmacro FAIL 7 "Ein früheres, nicht abgeschlossenes Update hat „$Backup“ hinterlassen.$\r$\n$\r$\nDarin kann die vorherige Installation liegen; das Setup löscht ihn nicht. Bitte prüfen und entfernen Sie den Ordner und starten Sie das Setup erneut.$\r$\n$\r$\nEs wurde nichts geändert."
  ${EndIf}
  ${DirState} "$Staging" $R1
  ${If} $R1 == -1
  ${AndIf} ${FileExists} "$Staging"
    !insertmacro FAIL 7 "„$Staging“ ist eine Datei; das Update kann seine Dateien nicht bereitstellen.$\r$\n$\r$\nEs wurde nichts geändert."
  ${EndIf}
  ${If} $R1 == 1
    ; Leftovers of an interrupted run of this build are removed by its list only.
    StrCpy $INSTDIR $Staging
    Call CleanNewFiles
    RMDir "$INSTDIR"
    StrCpy $INSTDIR $Target
    ${DirState} "$Staging" $R1
    ${If} $R1 == 1
      !insertmacro FAIL 7 "Der Ordner „$Staging“ enthält fremde Dateien; das Setup löscht sie nicht.$\r$\n$\r$\nBitte prüfen und entfernen Sie den Ordner und starten Sie das Setup erneut.$\r$\n$\r$\nEs wurde nichts geändert."
    ${EndIf}
  ${EndIf}
  CreateDirectory "$Staging"
  ${DirState} "$Staging" $R1
  ${If} $R1 != 0
    !insertmacro FAIL 7 "Neben „$Target“ kann nicht geschrieben werden; das Update kann seine Dateien nicht bereitstellen.$\r$\n$\r$\nEs wurde nichts geändert."
  ${EndIf}
  DetailPrint "Stelle ${LABEL} bereit (die installierte Version $OldLabel bleibt bis zum Abschluss unverändert) ..."
  StrCpy $Phase 2
  StrCpy $INSTDIR $Staging
  Call ExtractFiles
  ${If} ${Errors}
  ${OrIfNot} ${FileExists} "$INSTDIR\${APP_EXE}"
  ${OrIfNot} ${FileExists} "$INSTDIR\${UNINSTALL_EXE}"
    !insertmacro FAIL 8 "Die neuen Programmdateien konnten nicht vollständig geschrieben werden.$\r$\n$\r$\nDie installierte Version $OldLabel bleibt unverändert erhalten."
  ${EndIf}
  ; Release the working folder before the renames.
  SetOutPath "$TEMP"
  StrCpy $INSTDIR $Target
  ClearErrors
  Rename "$Target" "$Backup"
  ${If} ${Errors}
    !insertmacro FAIL 4 "Die installierte Version $OldLabel ist noch in Benutzung (eine ihrer Dateien ist geöffnet).$\r$\n$\r$\nBitte schließen Sie ${PRODUCT_NAME} und alle Programme, die Dateien aus „$Target“ verwenden, und starten Sie das Setup erneut. Es wurde nichts geändert."
  ${EndIf}
  StrCpy $Phase 3
  ClearErrors
  Rename "$Staging" "$Target"
  ${If} ${Errors}
    !insertmacro FAIL 8 "Die neue Version konnte nicht an ihren Platz verschoben werden.$\r$\n$\r$\nDie installierte Version $OldLabel wird wiederhergestellt."
  ${EndIf}
  StrCpy $Phase 4
FunctionEnd

; After the commit: the old build's own uninstaller removes exactly its files
; from the backup folder. Foreign top-level items move back next to the new
; build; anything else stays in the backup folder and is reported, never deleted.
Function RemoveBackup
  DetailPrint "Entferne die Programmdateien von $OldLabel (Daten bleiben erhalten) ..."
  ClearErrors
  ExecWait '"$Backup\$OldUninstaller" /S /UPDATE _?=$Backup' $0
  ${If} ${Errors}
  ${OrIf} $0 != 0
    DetailPrint "Das Deinstallationsprogramm von $OldLabel meldete Code $0."
  ${EndIf}
  Delete "$Backup\$OldUninstaller"
  ClearErrors
  FindFirst $R1 $R2 "$Backup\*.*"
  ${DoUntil} ${Errors}
    ${If} $R2 != "."
    ${AndIf} $R2 != ".."
    ${AndIfNot} ${FileExists} "$Target\$R2"
      Rename "$Backup\$R2" "$Target\$R2"
    ${EndIf}
    ClearErrors
    FindNext $R1 $R2
  ${Loop}
  FindClose $R1
  RMDir "$Backup"
  ${If} ${FileExists} "$Backup"
    DetailPrint "Restdateien bleiben in $Backup."
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONINFORMATION "${PRODUCT_NAME} ${LABEL} ist installiert.$\r$\n$\r$\nEinige Dateien aus der vorherigen Installation konnten nicht entfernt oder zurückverschoben werden. Sie bleiben unverändert in „$Backup“ und können dort geprüft und gelöscht werden."
    ${EndIf}
  ${EndIf}
FunctionEnd

; Restores the state before this run, depending on $Phase. Idempotent.
Function RollBack
  StrCpy $R8 0
  SetOutPath "$TEMP"
  ${If} $Phase == 1
    StrCpy $INSTDIR $Target
    Call CleanNewFiles
    ${If} $CreatedDir == 1
      RMDir "$INSTDIR"
    ${EndIf}
    ${If} $RegWritten == 1
      DeleteRegKey HKCU "${UNINST_KEY}"
      ${If} $OldRun != ""
        WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" "$OldRun"
      ${EndIf}
    ${EndIf}
    ${If} $LinksWritten == 1
      Delete "$SMPROGRAMS\${LINK_NAME}"
      Delete "$DESKTOP\${LINK_NAME}"
    ${EndIf}
  ${ElseIf} $Phase >= 2
  ${AndIf} $Phase <= 4
    ${If} $Phase == 4
      ClearErrors
      Rename "$Target" "$Staging"
      ${If} ${Errors}
        StrCpy $R8 1
      ${EndIf}
    ${EndIf}
    ${If} $Phase >= 3
    ${AndIf} $R8 == 0
      ClearErrors
      Rename "$Backup" "$Target"
      ${If} ${Errors}
        StrCpy $R8 1
      ${EndIf}
    ${EndIf}
    ${If} $R8 == 0
      StrCpy $INSTDIR $Staging
      Call CleanNewFiles
      RMDir "$INSTDIR"
    ${EndIf}
    StrCpy $INSTDIR $Target
    ${If} $RegWritten == 1
      ; The registration of the installed build, as it was before this run.
      WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "$OldLabel"
      WriteRegStr HKCU "${UNINST_KEY}" "BuildLabel" "$OldLabel"
      WriteRegStr HKCU "${UNINST_KEY}" "MainExe" "$OldExe"
      WriteRegStr HKCU "${UNINST_KEY}" "UninstallerExe" "$OldUninstaller"
      WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$Target\$OldExe,0"
      WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$Target\$OldUninstaller"'
      WriteRegStr HKCU "${UNINST_KEY}" "QuietUninstallString" '"$Target\$OldUninstaller" /S'
      WriteRegDWORD HKCU "${UNINST_KEY}" "VersionMajor" $OldMajor
      WriteRegDWORD HKCU "${UNINST_KEY}" "VersionMinor" $OldMinor
      WriteRegDWORD HKCU "${UNINST_KEY}" "VersionPatch" $OldPatch
      WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" $OldSize
      WriteRegDWORD HKCU "${UNINST_KEY}" "DesktopShortcut" $OldDesktop
      ${If} $OldRun != ""
        WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" "$OldRun"
      ${EndIf}
    ${EndIf}
    ${If} $LinksWritten == 1
      CreateShortCut "$SMPROGRAMS\${LINK_NAME}" "$Target\$OldExe" "" "$Target\$OldExe" 0 SW_SHOWNORMAL "" "${PRODUCT_NAME}"
      ${If} $OldDesktop == 1
        CreateShortCut "$DESKTOP\${LINK_NAME}" "$Target\$OldExe" "" "$Target\$OldExe" 0 SW_SHOWNORMAL "" "${PRODUCT_NAME}"
      ${Else}
        Delete "$DESKTOP\${LINK_NAME}"
      ${EndIf}
      ${If} $StartupFollowed == 1
        CreateShortCut "$SMSTARTUP\${LINK_NAME}" "$Target\$OldExe" "" "$Target\$OldExe" 0
      ${EndIf}
    ${EndIf}
    ${If} $R8 == 1
      StrCpy $ExitCode 6
      DetailPrint "Die vorherige Installation konnte nicht automatisch wiederhergestellt werden."
      ${IfNot} ${Silent}
        MessageBox MB_OK|MB_ICONSTOP "Die vorherige Installation konnte nicht automatisch wiederhergestellt werden.$\r$\n$\r$\nIhre Programmdateien liegen unverändert in „$Backup“ bzw. „$Target“; das Setup löscht davon nichts. Benutzerdaten sind nicht betroffen. Bitte starten Sie das Setup erneut oder wenden Sie sich an den Support."
      ${EndIf}
    ${EndIf}
  ${EndIf}
  StrCpy $Phase 0
FunctionEnd

Section "Programmdateien" SecProgram
  SectionIn RO
  ; The files are written by ExtractFiles, outside the section: the required
  ; space shown on the components page is declared here.
  AddSize ${PAYLOAD_KB}
  StrCpy $Phase 0
  ${If} $IsUpdate == 1
    Call StageUpdate
  ${Else}
    Call InstallFresh
  ${EndIf}
SectionEnd

Section /o "Desktop-Verknüpfung" SecDesktop
  ; Created together with the other shortcuts in "-Abschluss", after the checks.
  DetailPrint "Desktop-Verknüpfung ausgewählt."
SectionEnd

; Writes the shortcuts of the new build; errors flag on failure.
Function WriteLinks
  StrCpy $LinksWritten 1
  CreateShortCut "$SMPROGRAMS\${LINK_NAME}" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0 SW_SHOWNORMAL "" "${PRODUCT_NAME}"
  ${IfNot} ${FileExists} "$SMPROGRAMS\${LINK_NAME}"
    SetErrors
  ${EndIf}
  ${If} ${SectionIsSelected} ${SecDesktop}
    CreateShortCut "$DESKTOP\${LINK_NAME}" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0 SW_SHOWNORMAL "" "${PRODUCT_NAME}"
    ${IfNot} ${FileExists} "$DESKTOP\${LINK_NAME}"
      SetErrors
    ${EndIf}
  ${EndIf}
  ${If} $StartupFollowed == 1
    CreateShortCut "$SMSTARTUP\${LINK_NAME}" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  ${EndIf}
FunctionEnd

; Registration, shortcuts and autostart only for a complete build in place.
Section "-Abschluss"
  ClearErrors
  StrCpy $RegWritten 1
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "${PRODUCT_NAME}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${LABEL}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "${PUBLISHER}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE},0"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\${UNINSTALL_EXE}"'
  WriteRegStr HKCU "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\${UNINSTALL_EXE}" /S'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "VersionMajor" ${VERSION_MAJOR}
  WriteRegDWORD HKCU "${UNINST_KEY}" "VersionMinor" ${VERSION_MINOR}
  WriteRegDWORD HKCU "${UNINST_KEY}" "VersionPatch" ${VERSION_PATCH}
  WriteRegStr HKCU "${UNINST_KEY}" "BuildLabel" "${LABEL}"
  WriteRegStr HKCU "${UNINST_KEY}" "MainExe" "${APP_EXE}"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallerExe" "${UNINSTALL_EXE}"
  ${If} ${SectionIsSelected} ${SecDesktop}
    WriteRegDWORD HKCU "${UNINST_KEY}" "DesktopShortcut" 1
  ${Else}
    WriteRegDWORD HKCU "${UNINST_KEY}" "DesktopShortcut" 0
  ${EndIf}
  ${If} ${Errors}
    !insertmacro FAIL 8 "Der Apps-Eintrag konnte nicht geschrieben werden.$\r$\n$\r$\nDer vorherige Zustand wird wiederhergestellt."
  ${EndIf}
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0
  WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" "$0"
  ; Autostart: never switched on here; an existing own entry follows the EXE.
  ClearErrors
  ReadRegStr $R7 HKCU "${RUN_KEY}" "${RUN_VALUE}"
  StrCpy $OldRun $R7
  ${If} $R7 != ""
    Call PointsIntoInstdir
    ${If} $R6 == 1
      ClearErrors
      WriteRegStr HKCU "${RUN_KEY}" "${RUN_VALUE}" '"$INSTDIR\${APP_EXE}"'
      ${If} ${Errors}
        !insertmacro FAIL 8 "Der vorhandene Autostart-Eintrag konnte nicht aktualisiert werden.$\r$\n$\r$\nDer vorherige Zustand wird wiederhergestellt."
      ${EndIf}
      DetailPrint "Vorhandener Autostart-Eintrag auf ${APP_EXE} aktualisiert."
    ${Else}
      StrCpy $OldRun ""
    ${EndIf}
  ${EndIf}
  StrCpy $StartupFollowed 0
  ${If} ${FileExists} "$SMSTARTUP\${LINK_NAME}"
    StrCpy $StartupFollowed 1
  ${EndIf}
  ClearErrors
  Call WriteLinks
  ${If} ${Errors}
    !insertmacro FAIL 8 "Die Verknüpfungen konnten nicht angelegt werden.$\r$\n$\r$\nDer vorherige Zustand wird wiederhergestellt."
  ${EndIf}
  ${If} $StartupFollowed == 1
    DetailPrint "Vorhandene Autostart-Verknüpfung auf ${APP_EXE} aktualisiert."
  ${EndIf}
  ; Commit: from here on the new build is the installation.
  StrCpy $Phase 5
  ${If} $IsUpdate == 1
    Call RemoveBackup
    ; The old uninstaller removes "its" shortcuts by their stable names.
    ClearErrors
    Call WriteLinks
    ${If} ${Errors}
      StrCpy $ExitCode 8
      ${IfNot} ${Silent}
        MessageBox MB_OK|MB_ICONSTOP "${PRODUCT_NAME} ${LABEL} ist installiert, aber eine Verknüpfung konnte nicht angelegt werden.$\r$\n$\r$\nBitte führen Sie das Setup erneut aus (Reparatur)."
      ${EndIf}
      SetErrorLevel 8
      Abort
    ${EndIf}
  ${EndIf}
SectionEnd

; NSIS silently replaces an unusable /D=... (a file, a missing drive, a
; relative path, a drive root) by the default folder before .onInit, and
; $CMDLINE no longer shows it. The raw command line still does: $Given.
Function GivenTarget
  StrCpy $Given ""
  System::Call 'kernel32::GetCommandLineW() t .r0'
  StrLen $1 $0
  StrCpy $2 0
  ${DoWhile} $2 < $1
    StrCpy $3 $0 4 $2
    ${If} $3 S== " /D="
      IntOp $2 $2 + 4
      StrCpy $Given $0 "" $2
      ${Break}
    ${EndIf}
    IntOp $2 $2 + 1
  ${Loop}
  ${DoWhile} $Given != ""
    StrCpy $3 $Given 1 -1
    ${If} $3 == " "
    ${OrIf} $3 == "\"
      StrCpy $Given $Given -1
    ${Else}
      ${Break}
    ${EndIf}
  ${Loop}
FunctionEnd

; Installer callbacks follow the sections so that ${SecDesktop} is defined.
Function .onInit
  StrCpy $IsUpdate 0
  StrCpy $Phase 0
  StrCpy $RegWritten 0
  StrCpy $LinksWritten 0
  StrCpy $StartupFollowed 0
  StrCpy $CreatedDir 0
  StrCpy $ExitCode ""
  ; /DESKTOP pre-selects the optional desktop shortcut (also for /S).
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} $R0 "/DESKTOP" $R1
  ${IfNot} ${Errors}
    SectionSetFlags ${SecDesktop} ${SF_SELECTED}
  ${EndIf}
  ReadRegStr $OldDir HKCU "${UNINST_KEY}" "InstallLocation"
  ReadRegStr $OldExe HKCU "${UNINST_KEY}" "MainExe"
  ReadRegStr $OldUninstaller HKCU "${UNINST_KEY}" "UninstallerExe"
  ReadRegStr $OldLabel HKCU "${UNINST_KEY}" "BuildLabel"
  ${If} $OldDir == ""
    ; A silent fresh installation never falls back to another folder than /D=.
    Call GivenTarget
    ${If} ${Silent}
    ${AndIf} $Given != ""
    ${AndIf} $Given != $INSTDIR
      SetErrorLevel 7
      Quit
    ${EndIf}
    Return
  ${EndIf}
  ReadRegDWORD $0 HKCU "${UNINST_KEY}" "VersionMajor"
  ReadRegDWORD $1 HKCU "${UNINST_KEY}" "VersionMinor"
  ReadRegDWORD $2 HKCU "${UNINST_KEY}" "VersionPatch"
  ; Downgrade policy: a lower VERSION than the installed one is refused.
  StrCpy $3 0
  ${If} $0 > ${VERSION_MAJOR}
    StrCpy $3 1
  ${ElseIf} $0 == ${VERSION_MAJOR}
    ${If} $1 > ${VERSION_MINOR}
      StrCpy $3 1
    ${ElseIf} $1 == ${VERSION_MINOR}
    ${AndIf} $2 > ${VERSION_PATCH}
      StrCpy $3 1
    ${EndIf}
  ${EndIf}
  ${If} $3 == 1
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Es ist bereits eine neuere Version installiert ($OldLabel).$\r$\n$\r$\nEin Downgrade auf ${LABEL} wird nicht unterstützt. Deinstallieren Sie zuerst die vorhandene Version (Ihre Daten bleiben dabei erhalten) und starten Sie dieses Setup dann erneut."
    ${EndIf}
    SetErrorLevel 3
    Quit
  ${EndIf}
  ${IfNot} ${FileExists} "$OldDir\$OldUninstaller"
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Die vorhandene Installation in „$OldDir“ ist unvollständig (Deinstallationsprogramm fehlt).$\r$\n$\r$\nEin Update ist so nicht sicher möglich. Bitte entfernen Sie den Eintrag über Windows-Einstellungen → Apps oder wenden Sie sich an den Support."
    ${EndIf}
    SetErrorLevel 5
    Quit
  ${EndIf}
  StrCpy $IsUpdate 1
  StrCpy $INSTDIR $OldDir
  StrCpy $OldMajor $0
  StrCpy $OldMinor $1
  StrCpy $OldPatch $2
  ReadRegDWORD $OldSize HKCU "${UNINST_KEY}" "EstimatedSize"
  ; Keep the user's previous desktop shortcut choice.
  ReadRegDWORD $4 HKCU "${UNINST_KEY}" "DesktopShortcut"
  StrCpy $OldDesktop 0
  ${If} $4 == 1
    StrCpy $OldDesktop 1
    SectionSetFlags ${SecDesktop} ${SF_SELECTED}
  ${EndIf}
  ${IfNot} ${Silent}
    ${If} $OldLabel == "${LABEL}"
      MessageBox MB_YESNO|MB_ICONQUESTION "${PRODUCT_NAME} ${LABEL} ist bereits in „$OldDir“ installiert.$\r$\n$\r$\nSoll diese Version erneut installiert (repariert) werden?" IDYES +2
      Quit
    ${Else}
      MessageBox MB_OKCANCEL|MB_ICONINFORMATION "${PRODUCT_NAME} $OldLabel wird auf ${LABEL} aktualisiert.$\r$\n$\r$\nInstallationsordner: $OldDir$\r$\nIhre Einstellungen und Ihr Verlauf bleiben erhalten." IDOK +2
      Quit
    ${EndIf}
  ${EndIf}
FunctionEnd

Function SkipDirectoryOnUpdate
  ; An update stays in the existing folder; a new location needs an uninstall first.
  ${If} $IsUpdate == 1
    Abort
  ${EndIf}
FunctionEnd

Function VerifyInstallDirectory
  ; The same rules as before any change in a silent installation (InstallFresh).
  Call CheckNewTarget
  ${If} $R0 != ""
    MessageBox MB_OK|MB_ICONEXCLAMATION "$R0"
    Abort
  ${EndIf}
FunctionEnd

; Extraction errors abort the installation without passing a FAIL check.
Function .onInstFailed
  ${If} $ExitCode == ""
    StrCpy $ExitCode 8
  ${EndIf}
  Call RollBack
  SetErrorLevel $ExitCode
FunctionEnd

; ---------------------------------------------------------------- uninstaller

Section "un.Programm entfernen" UnSecProgram
  SectionIn RO
  ; This uninstaller belongs to exactly this build and waits for its EXE.
  StrCpy $R9 "$INSTDIR\${APP_EXE}"
  Call un.WaitUntilClosed
  ; Exactly the files this build installed (generated list), no recursion;
  ; every file still present afterwards is counted in $Failed.
  StrCpy $Failed 0
  !include "${FILES_UNINSTALL}"
  ${If} $Failed > 0
    ; Apps entry, shortcuts and this uninstaller stay for a repair or a second run.
    DetailPrint "$Failed Programmdatei(en) konnten nicht entfernt werden."
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "$Failed Programmdatei(en) in „$INSTDIR“ konnten nicht entfernt werden (vermutlich noch geöffnet).$\r$\n$\r$\nDer Apps-Eintrag, die Verknüpfungen und das Deinstallationsprogramm bleiben erhalten. Bitte schließen Sie ${PRODUCT_NAME} und alle Programme, die Dateien aus diesem Ordner verwenden, und führen Sie die Deinstallation erneut aus – oder installieren Sie das Setup erneut (Reparatur)."
    ${EndIf}
    SetErrorLevel 9
    Abort
  ${EndIf}
  Delete "$SMPROGRAMS\${LINK_NAME}"
  Delete "$DESKTOP\${LINK_NAME}"
  ${If} $UpdateMode == 1
    ; The new setup re-creates shortcuts, registration and the autostart path.
    Return
  ${EndIf}
  ReadRegStr $R7 HKCU "${RUN_KEY}" "${RUN_VALUE}"
  ${If} $R7 != ""
    Call un.PointsIntoInstdir
    ${If} $R6 == 1
      DeleteRegValue HKCU "${RUN_KEY}" "${RUN_VALUE}"
    ${EndIf}
  ${EndIf}
  Delete "$SMSTARTUP\${LINK_NAME}"
  DeleteRegKey HKCU "${UNINST_KEY}"
  ClearErrors
  ReadRegStr $R7 HKCU "${UNINST_KEY}" "InstallLocation"
  ${If} ${FileExists} "$SMPROGRAMS\${LINK_NAME}"
  ${OrIf} ${FileExists} "$DESKTOP\${LINK_NAME}"
  ${OrIf} ${FileExists} "$SMSTARTUP\${LINK_NAME}"
  ${OrIf} $R7 != ""
    DetailPrint "Verknüpfungen oder Apps-Eintrag konnten nicht entfernt werden."
    ${IfNot} ${Silent}
      MessageBox MB_OK|MB_ICONSTOP "Die Programmdateien wurden entfernt, aber Verknüpfungen oder der Apps-Eintrag konnten nicht entfernt werden.$\r$\n$\r$\nDas Deinstallationsprogramm bleibt erhalten; bitte führen Sie die Deinstallation erneut aus."
    ${EndIf}
    SetErrorLevel 9
    Abort
  ${EndIf}
  Delete "$INSTDIR\${UNINSTALL_EXE}"
  RMDir "$INSTDIR"
SectionEnd

Section /o "un.Auch meine Benutzerdaten löschen" UnSecData
  ${If} $UpdateMode == 1
  ${OrIf} ${Silent}
    Return
  ${EndIf}
  ReadEnvStr $0 "VOICESTT_CLIENT_HOME"
  ReadEnvStr $1 "VOICESTT_CLIENT_CONFIG"
  ${If} $0 != ""
  ${OrIf} $1 != ""
    MessageBox MB_OK|MB_ICONINFORMATION "Ihr Datenordner ist über VOICESTT_CLIENT_HOME/VOICESTT_CLIENT_CONFIG umgeleitet.$\r$\nDa der Speicherort nicht eindeutig ist, werden keine Benutzerdaten gelöscht."
    Return
  ${EndIf}
  StrCpy $2 "$PROFILE\.voice-stt\client"
  MessageBox MB_YESNO|MB_ICONEXCLAMATION|MB_DEFBUTTON2 "Folgende Benutzerdaten von ${PRODUCT_NAME} werden endgültig gelöscht:$\r$\n$\r$\n$2$\r$\n  • Einstellungen (config.yaml)$\r$\n  • Verlauf (data\transcript_history.db)$\r$\n  • Diagnose- und Logdateien, LED-Zustand$\r$\n$LOCALAPPDATA\RealtimeSTT Client\event_cursor.json$\r$\nFensterpositionen/Ansichten in der Registry (HKCU\${QT_SETTINGS_KEY})$\r$\n$\r$\nAndere Dateien in diesen Ordnern sowie ein gespeicherter Admin-Key in der Windows-Anmeldeinformationsverwaltung bleiben erhalten.$\r$\n$\r$\nWirklich löschen?" IDYES +2
  Return
  Delete "$2\config.yaml"
  Delete "$2\.config.yaml.*.tmp"
  Delete "$2\data\transcript_history.db"
  Delete "$2\data\transcript_history.db-journal"
  Delete "$2\data\transcript_history.db-wal"
  Delete "$2\data\transcript_history.db-shm"
  Delete "$2\data\event_cursor.json"
  Delete "$2\data\.event_cursor.json.*.tmp"
  Delete "$2\observability.sqlite3"
  Delete "$2\observability.sqlite3-journal"
  Delete "$2\observability.sqlite3-wal"
  Delete "$2\observability.sqlite3-shm"
  Delete "$2\logs\client.log"
  Delete "$2\logs\client.log.*"
  Delete "$2\logs\observability\observability-*.jsonl"
  Delete "$2\lefx\background_state.json"
  RMDir "$2\logs\observability"
  RMDir "$2\logs"
  RMDir "$2\data"
  RMDir "$2\lefx"
  RMDir "$2"
  RMDir "$PROFILE\.voice-stt"
  Delete "$LOCALAPPDATA\RealtimeSTT Client\event_cursor.json"
  Delete "$LOCALAPPDATA\RealtimeSTT Client\.event_cursor.json.*.tmp"
  RMDir "$LOCALAPPDATA\RealtimeSTT Client"
  DeleteRegKey HKCU "${QT_SETTINGS_KEY}"
  ${If} ${FileExists} "$2\*.*"
    MessageBox MB_OK|MB_ICONINFORMATION "Benutzerdaten gelöscht. Nicht von ${PRODUCT_NAME} angelegte Dateien in „$2“ wurden nicht angetastet."
  ${EndIf}
SectionEnd

; Uninstaller callback after its sections so that ${UnSecData} is defined.
Function un.onInit
  StrCpy $UpdateMode 0
  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/UPDATE" $1
  ${IfNot} ${Errors}
    StrCpy $UpdateMode 1
  ${EndIf}
  ; /DELETEUSERDATA only pre-selects the data component of the interactive
  ; uninstaller; the explicit confirmation still follows, silent never deletes.
  ClearErrors
  ${GetOptions} $0 "/DELETEUSERDATA" $1
  ${IfNot} ${Errors}
    SectionSetFlags ${UnSecData} ${SF_SELECTED}
  ${EndIf}
FunctionEnd
