<#
  AP-FINAL-DELIVERY: real Setup/Update/Uninstall/Portable test inside a
  disposable Windows Sandbox (no network, no host profile). Started only by
  scripts/qualify_windows_delivery.py, which maps
    C:\QualIn  (read-only): setup EXEs, portable EXE, manifest.json
    C:\QualOut (writable):  results.json, screens\*.png, logs
  Every check is recorded; a failing check never stops the run, so the
  evidence shows the complete picture. Windows PowerShell 5.1 syntax.
#>
param([string]$In = 'C:\QualIn', [string]$Out = 'C:\QualOut')

$ErrorActionPreference = 'Continue'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing, UIAutomationClient, UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class SandboxWin {
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
}
"@
$manifest = Get-Content -Raw -Encoding UTF8 (Join-Path $In 'manifest.json') | ConvertFrom-Json
New-Item -ItemType Directory -Force -Path (Join-Path $Out 'screens') | Out-Null
$results = [ordered]@{ started = (Get-Date).ToUniversalTime().ToString('o'); checks = @(); facts = [ordered]@{} }
$shell = New-Object -ComObject WScript.Shell
$UninstKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\VoiceSTTClient'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$InstDir = Join-Path $env:LOCALAPPDATA 'Programs\Voice STT Client'
$DataDir = Join-Path $env:USERPROFILE '.voice-stt\client'
$StartLnk = Join-Path ([Environment]::GetFolderPath('Programs')) 'Voice STT Client.lnk'
$DesktopLnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Voice STT Client.lnk'
$Foreign = 'C:\Fremder Arbeitsordner'
New-Item -ItemType Directory -Force -Path $Foreign | Out-Null

function Save-Results {
    $results.finished = (Get-Date).ToUniversalTime().ToString('o')
    $results | ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 (Join-Path $Out 'results.json')
}
function Check([string]$id, [bool]$ok, $detail) {
    $results.checks += [ordered]@{ id = $id; ok = $ok; detail = "$detail" }
    Add-Content -Encoding UTF8 (Join-Path $Out 'progress.log') ("{0} {1} {2}" -f $(if ($ok) {'PASS'} else {'FAIL'}), $id, $detail)
    Save-Results
}
function Fact([string]$id, $value) { $results.facts[$id] = $value; Save-Results }
function Shot([string]$name) {
    Start-Sleep -Milliseconds 700
    $b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
    $bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size)
    $bmp.Save((Join-Path $Out "screens\$name.png"), [System.Drawing.Imaging.ImageFormat]::Png)
    $g.Dispose(); $bmp.Dispose()
}
function Wait-Window($proc, [int]$seconds = 30) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        $proc.Refresh()
        if ($proc.HasExited) { return $false }
        if ($proc.MainWindowHandle -ne 0) { return $true }
        Start-Sleep -Milliseconds 300
    }
    return $false
}
function Keys($proc, [string]$keys, [string]$shot) {
    [void]$shell.AppActivate($proc.Id)
    Start-Sleep -Milliseconds 900
    if ($shot) { Shot $shot }
    [void]$shell.AppActivate($proc.Id)
    $shell.SendKeys($keys)
    Start-Sleep -Milliseconds 1500
}
# Presses a wizard button once the expected page is shown: a blind {ENTER} lands on
# whichever button holds the focus, which is timing dependent. NSIS controls appear
# in UI Automation as panes, so the button is found by its text and clicked by
# BM_CLICK on its window handle.
function Press($proc, [string]$button, [string]$shot, [string]$marker, [int]$seconds = 60) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        $proc.Refresh()
        if ($proc.HasExited) { return $false }
        if ($proc.MainWindowHandle -ne 0) {
            try {
                $win = [System.Windows.Automation.AutomationElement]::FromHandle($proc.MainWindowHandle)
                $all = @($win.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition))
                $onPage = (-not $marker) -or @($all | Where-Object { $_.Current.Name -like "*$marker*" }).Count -gt 0
                $target = $all | Where-Object { $_.Current.Name.Replace('&', '').Trim() -eq $button -and $_.Current.IsEnabled -and $_.Current.NativeWindowHandle -ne 0 } | Select-Object -First 1
                if ($onPage -and $target) {
                    $script:PageText = (@($all | ForEach-Object { $_.Current.Name }) -join ' | ')
                    [void]$shell.AppActivate($proc.Id)
                    Start-Sleep -Milliseconds 900
                    if ($shot) { Shot $shot }
                    [void][SandboxWin]::PostMessage([IntPtr]$target.Current.NativeWindowHandle, 0x00F5, [IntPtr]::Zero, [IntPtr]::Zero)
                    Start-Sleep -Milliseconds 1500
                    return $true
                }
            } catch { }
        }
        Start-Sleep -Milliseconds 500
    }
    return $false
}
function Run-Silent([string]$exe, [string[]]$arguments) {
    $p = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru -Wait -WorkingDirectory $Foreign
    return $p.ExitCode
}
function Reg-Values { if (Test-Path $UninstKey) { Get-ItemProperty $UninstKey } else { $null } }
function Lnk-Target([string]$path) { if (Test-Path $path) { $shell.CreateShortcut($path).TargetPath } else { $null } }
function Apps-Entries {
    $roots = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall',
             'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'
    @($roots | Where-Object { Test-Path $_ } | ForEach-Object { Get-ChildItem $_ } |
      ForEach-Object { Get-ItemProperty $_.PSPath } | Where-Object { $_.DisplayName -eq 'Voice STT Client' }).Count
}
function Root-Exes { @(Get-ChildItem -Path $InstDir -Filter *.exe -File -ErrorAction SilentlyContinue | ForEach-Object Name) }
function File-List([string]$dir) { @(Get-ChildItem -Path $dir -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName.Substring($dir.Length) } | Sort-Object) }
function Hash([string]$path) { if (Test-Path $path) { (Get-FileHash -Algorithm SHA256 $path).Hash } else { $null } }
function Version-Info([string]$path) {
    $v = (Get-Item $path).VersionInfo
    [ordered]@{ file = (Split-Path $path -Leaf); ProductName = $v.ProductName; ProductVersion = $v.ProductVersion;
                FileVersion = $v.FileVersion; FileVersionRaw = "$($v.FileMajorPart).$($v.FileMinorPart).$($v.FileBuildPart).$($v.FilePrivatePart)";
                CompanyName = $v.CompanyName; FileDescription = $v.FileDescription; OriginalFilename = $v.OriginalFilename;
                Comments = $v.Comments }
}
function Probe([string]$exe, [string]$name, [switch]$Write, [string]$cwd = $Foreign) {
    $json = Join-Path $Out "$name.json"
    $arguments = @('--verify-data-layout', '--verification-output', "`"$json`"")
    if ($Write) { $arguments += '--verification-write' }
    $p = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru -Wait -WorkingDirectory $cwd
    $data = $null
    if (Test-Path $json) { $data = Get-Content -Raw -Encoding UTF8 $json | ConvertFrom-Json }
    return @{ exit = $p.ExitCode; data = $data }
}
function Gui-Probe([string]$exe, [string]$name) {
    $json = Join-Path $Out "$name.json"
    $env:QT_QPA_PLATFORM = 'offscreen'
    $p = Start-Process -FilePath $exe -ArgumentList @('--verify-gui-runtime', '--verification-output', "`"$json`"") -PassThru -Wait -WorkingDirectory $Foreign
    Remove-Item Env:QT_QPA_PLATFORM
    $data = $null
    if (Test-Path $json) { $data = Get-Content -Raw -Encoding UTF8 $json | ConvertFrom-Json }
    return @{ exit = $p.ExitCode; data = $data }
}
function Wait-Gone([string]$key, [int]$seconds = 90) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline -and (Test-Path $key)) { Start-Sleep -Milliseconds 500 }
    return -not (Test-Path $key)
}

$v1 = $manifest.v1; $v2 = $manifest.v2
$setup1 = Join-Path $In $v1.setup; $setup2 = Join-Path $In $v2.setup
Fact 'environment' ([ordered]@{ os = [Environment]::OSVersion.VersionString; user = $env:USERNAME; profile = $env:USERPROFILE;
                                  localAppData = $env:LOCALAPPDATA; network = (Test-Connection -Count 1 -Quiet 1.1.1.1) })
Fact 'setupVersionInfo' @((Version-Info $setup1), (Version-Info $setup2))

# --- S1 seed existing user data (loopback server, null LED sink) -------------------------------
New-Item -ItemType Directory -Force -Path (Join-Path $DataDir 'data') | Out-Null
$seed = "server:`n  url: ws://127.0.0.1:9/ws/v2`n  health_url: http://127.0.0.1:9/health`nled:`n  sink: 'null'`noverlay:`n  opacity: 0.61`n"
[IO.File]::WriteAllText((Join-Path $DataDir 'config.yaml'), $seed, (New-Object System.Text.UTF8Encoding $false))
Set-Content -Encoding UTF8 (Join-Path $DataDir 'config - Kopie.yaml') 'fremde Sicherung des Nutzers'
$seedHash = Hash (Join-Path $DataDir 'config.yaml')
Check 'S1.no_autostart_before' (-not ((Get-ItemProperty $RunKey -ErrorAction SilentlyContinue).'Voice STT Client')) 'kein Run-Wert vorhanden'

# --- S2 interactive first installation with screenshots ----------------------------------------
$p = Start-Process -FilePath $setup1 -PassThru -WorkingDirectory $Foreign
$pages = [ordered]@{}
if (Wait-Window $p 40) {
    $pages.willkommen = Press $p 'Weiter >' 'install-01-willkommen' 'Willkommen beim Setup'
    $pages.zielordner = Press $p 'Weiter >' 'install-02-zielordner' 'Zielverzeichnis'
    $pages.komponenten = Press $p 'Installieren' 'install-03-komponenten' 'Komponenten'
    $componentsText = $script:PageText
    $deadline = (Get-Date).AddSeconds(180)
    while (-not (Test-Path $UninstKey) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
    $pages.fertig = Press $p 'Fertigstellen' 'install-04-fertig' '' 120
}
Fact 'interactiveInstallPages' $pages
# The components page shows the space the build needs (182.4 MB for 800bfe7), never 0.0 KB.
Check 'S2.required_space_shown' ($componentsText -match 'Benötigter Speicher: [1-9][0-9]*[.,][0-9] MB') (($componentsText -split ' \| ') -match 'Speicher')
$p.WaitForExit(60000) | Out-Null
Check 'S2.interactive_exit' ($p.HasExited -and $p.ExitCode -eq 0) "exit=$($p.ExitCode)"
$r = Reg-Values
$exe1 = Join-Path $InstDir $v1.app
Check 'S2.main_exe' (Test-Path $exe1) $exe1
Check 'S2.uninstaller' (Test-Path (Join-Path $InstDir $v1.uninstall)) $v1.uninstall
Check 'S2.root_exes' (((Root-Exes) -join '|') -eq ((@($v1.app, $v1.uninstall) | Sort-Object) -join '|')) ((Root-Exes) -join ', ')
Check 'S2.reg_display' ($r.DisplayName -eq 'Voice STT Client' -and $r.DisplayVersion -eq $v1.label -and $r.Publisher -eq 'marcosudau-vps') "$($r.DisplayName) / $($r.DisplayVersion) / $($r.Publisher)"
Check 'S2.reg_paths' ($r.InstallLocation -eq $InstDir -and $r.DisplayIcon -eq "$exe1,0" -and $r.UninstallString -eq "`"$(Join-Path $InstDir $v1.uninstall)`"") "$($r.InstallLocation) | $($r.DisplayIcon) | $($r.UninstallString)"
Check 'S2.reg_size' ($r.EstimatedSize -gt 10000) "EstimatedSize=$($r.EstimatedSize) KB"
Check 'S2.reg_version' ($r.VersionMajor -eq $v1.major -and $r.VersionMinor -eq $v1.minor -and $r.VersionPatch -eq $v1.patch) "$($r.VersionMajor).$($r.VersionMinor).$($r.VersionPatch)"
Check 'S2.start_menu' ((Lnk-Target $StartLnk) -eq $exe1) (Lnk-Target $StartLnk)
Check 'S2.no_desktop_by_default' (-not (Test-Path $DesktopLnk)) $DesktopLnk
Check 'S2.no_autostart_created' (-not ((Get-ItemProperty $RunKey -ErrorAction SilentlyContinue).'Voice STT Client')) 'Run-Wert nicht angelegt'
Check 'S2.single_apps_entry' ((Apps-Entries) -eq 1) "entries=$(Apps-Entries)"
Check 'S2.user_data_untouched' ((Hash (Join-Path $DataDir 'config.yaml')) -eq $seedHash) 'config.yaml unverändert'
Fact 'installedVersionInfo' @((Version-Info $exe1), (Version-Info (Join-Path $InstDir $v1.uninstall)))
Fact 'registryAfterInstall' ($r | Select-Object DisplayName, DisplayVersion, Publisher, DisplayIcon, InstallLocation, UninstallString, QuietUninstallString, EstimatedSize, VersionMajor, VersionMinor, VersionPatch, BuildLabel, MainExe, UninstallerExe, DesktopShortcut, NoModify, NoRepair)
$icon = [System.Drawing.Icon]::ExtractAssociatedIcon($exe1)
$icon.ToBitmap().Save((Join-Path $Out 'screens\installed-exe-icon.png'), [System.Drawing.Imaging.ImageFormat]::Png)
Start-Process 'ms-settings:appsfeatures'
Start-Sleep -Seconds 8
Shot 'apps-installierte-apps'
Get-Process SystemSettings -ErrorAction SilentlyContinue | Stop-Process -Force
$app = (New-Object -ComObject Shell.Application).Namespace($InstDir).ParseName($v1.app)
$app.InvokeVerb('properties')
Start-Sleep -Seconds 3
# Select the "Details" tab by UI Automation (tab order differs between files) and
# move the dialog into view before the screenshot.
$props = $null
$deadline = (Get-Date).AddSeconds(15)
while (-not $props -and (Get-Date) -lt $deadline) {
    $props = [System.Windows.Automation.AutomationElement]::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children,
        [System.Windows.Automation.Condition]::TrueCondition) | Where-Object { $_.Current.Name -like 'Eigenschaften von VoiceSTT-Client*' } | Select-Object -First 1
    if (-not $props) { Start-Sleep -Milliseconds 500 }
}
if ($props) {
    [void][SandboxWin]::SetWindowPos([IntPtr]$props.Current.NativeWindowHandle, [IntPtr]::Zero, 60, 60, 0, 0, 0x0001)
    # Tab order of an EXE property sheet: Allgemein, Kompatibilität, Digitale Signaturen,
    # Sicherheit, Details, Vorgängerversionen.
    [void]$shell.AppActivate($props.Current.Name)
    Start-Sleep -Milliseconds 700
    $shell.SendKeys('^{TAB}^{TAB}^{TAB}^{TAB}')
    Start-Sleep -Seconds 1
    Shot 'exe-eigenschaften-details'
    $props.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Close()
}
# The property sheet's list exposes no UIA names; the screenshot shows the tab and
# the same values are checked from VersionInfo below.
Check 'S2.properties_dialog' ([bool]$props) 'Explorer-Eigenschaften geöffnet, Screenshot Registerkarte Details'
$vi = (Get-Item $exe1).VersionInfo
Check 'S2.version_info' ($vi.ProductName -eq 'Voice STT Client' -and $vi.ProductVersion -eq $v1.label -and $vi.CompanyName -eq 'marcosudau-vps' -and $vi.LegalCopyright -eq 'marcosudau-vps' -and $vi.OriginalFilename -eq $v1.app -and $vi.FileMajorPart -eq $v1.major -and $vi.FileMinorPart -eq $v1.minor -and $vi.FileBuildPart -eq $v1.patch) "$($vi.ProductName) | $($vi.ProductVersion) | $($vi.CompanyName) | $($vi.LegalCopyright) | $($vi.OriginalFilename)"

# --- S3 installed smokes from a foreign cwd -------------------------------------------------------
$before = File-List $InstDir
$g = Gui-Probe $exe1 'installed-gui-probe'
Check 'S3.gui_probe' ($g.exit -eq 0 -and $g.data.result -eq 'PASS' -and $g.data.distribution.variant -eq 'installed') "exit=$($g.exit) variant=$($g.data.distribution.variant)"
$d = Probe $exe1 'installed-data-layout' -Write
Check 'S3.data_layout' ($d.exit -eq 0 -and $d.data.variant -eq 'installed' -and $d.data.dataHome -eq $DataDir -and $d.data.overlayOpacity -eq 0.37) "home=$($d.data.dataHome) opacity=$($d.data.overlayOpacity)"
Check 'S3.no_writes_in_program_dir' (((File-List $InstDir) -join '|') -eq ($before -join '|')) 'Programmordner unverändert'
$historyHash = Hash (Join-Path $DataDir 'data\transcript_history.db')
$configHash = Hash (Join-Path $DataDir 'config.yaml')

# --- S4 real start of the installed client (offline sandbox) --------------------------------------
$app1 = Start-Process -FilePath $exe1 -PassThru -WorkingDirectory $Foreign
Start-Sleep -Seconds 15
Shot 'installed-client-laeuft'
Check 'S4.client_running' (-not $app1.HasExited) "pid=$($app1.Id)"
Check 'S4.logs_in_profile' (Test-Path (Join-Path $DataDir 'logs\client.log')) (Join-Path $DataDir 'logs\client.log')
Check 'S4.no_writes_in_program_dir' (((File-List $InstDir) -join '|') -eq ($before -join '|')) 'Programmordner unverändert'

# --- S5 update while running: refused, nothing changed --------------------------------------------
$code = Run-Silent $setup2 @('/S')
$r = Reg-Values
Check 'S5.running_detected' ($code -eq 4 -and $r.DisplayVersion -eq $v1.label -and (Test-Path $exe1)) "exit=$code version=$($r.DisplayVersion)"
Stop-Process -Id $app1.Id -Force   # harness cleanup only; the setup never terminates the client
Start-Sleep -Seconds 2

# --- S6/S7 existing own autostart, update to the fixture version ----------------------------------
New-ItemProperty -Path $RunKey -Name 'Voice STT Client' -Value "`"$exe1`"" -PropertyType String -Force | Out-Null
# A file the user put into the program folder survives the staged update (R01-B).
$note = Join-Path $InstDir 'eigene-notiz.txt'
Set-Content -Encoding UTF8 $note 'Notiz des Nutzers im Programmordner'
$noteHash = Hash $note
$code = Run-Silent $setup2 @('/S')
$r = Reg-Values
$exe2 = Join-Path $InstDir $v2.app
Check 'S7.update_exit' ($code -eq 0) "exit=$code"
Check 'S7.old_exe_removed' (-not (Test-Path $exe1) -and -not (Test-Path (Join-Path $InstDir $v1.uninstall))) ((Root-Exes) -join ', ')
Check 'S7.root_exes' (((Root-Exes) -join '|') -eq ((@($v2.app, $v2.uninstall) | Sort-Object) -join '|')) ((Root-Exes) -join ', ')
Check 'S7.registry_updated' ($r.DisplayVersion -eq $v2.label -and $r.DisplayIcon -eq "$exe2,0" -and $r.VersionPatch -eq $v2.patch -and $r.MainExe -eq $v2.app) "$($r.DisplayVersion) $($r.DisplayIcon)"
Check 'S7.single_apps_entry' ((Apps-Entries) -eq 1) "entries=$(Apps-Entries)"
Check 'S7.start_menu_follows' ((Lnk-Target $StartLnk) -eq $exe2) (Lnk-Target $StartLnk)
Check 'S7.autostart_follows' (((Get-ItemProperty $RunKey).'Voice STT Client') -eq "`"$exe2`"") ((Get-ItemProperty $RunKey).'Voice STT Client')
Check 'S7.user_data_kept' ((Hash (Join-Path $DataDir 'config.yaml')) -eq $configHash -and (Hash (Join-Path $DataDir 'data\transcript_history.db')) -eq $historyHash) 'config.yaml/Verlauf unverändert'
$d = Probe $exe2 'updated-data-layout'
Check 'S7.data_visible_after_update' ($d.exit -eq 0 -and $d.data.historyProbeEntries -eq 1 -and $d.data.overlayOpacity -eq 0.37) "entries=$($d.data.historyProbeEntries)"
Check 'S7.no_leftover_files' (@(File-List $InstDir | Where-Object { $_ -like "*$($v1.label)*" }).Count -eq 0) 'keine Dateien der alten Version'
Check 'S7.foreign_file_kept' ((Hash $note) -eq $noteHash) 'eigene-notiz.txt unverändert im Programmordner'
Check 'S7.no_staging_or_backup' (-not (Test-Path "$InstDir.update") -and -not (Test-Path "$InstDir.backup")) 'kein .update/.backup'
Remove-Item -LiteralPath $note   # harness: S10 checks the complete removal of the program folder

# --- S8 downgrade refused ---------------------------------------------------------------------------
$code = Run-Silent $setup1 @('/S')
$r = Reg-Values
Check 'S8.downgrade_refused' ($code -eq 3 -and $r.DisplayVersion -eq $v2.label -and (Test-Path $exe2)) "exit=$code version=$($r.DisplayVersion)"

# --- S9 reinstall same version with desktop shortcut -----------------------------------------------
$code = Run-Silent $setup2 @('/S', '/DESKTOP')
$r = Reg-Values
Check 'S9.reinstall' ($code -eq 0 -and (Lnk-Target $DesktopLnk) -eq $exe2 -and $r.DesktopShortcut -eq 1 -and (Apps-Entries) -eq 1) "exit=$code desktop=$(Lnk-Target $DesktopLnk)"

# --- S10 silent uninstall keeps user data ----------------------------------------------------------
$quiet = $r.QuietUninstallString
Start-Process -FilePath 'cmd.exe' -ArgumentList @('/c', $quiet) -Wait -WorkingDirectory $Foreign | Out-Null
$gone = Wait-Gone $UninstKey
Start-Sleep -Seconds 3
Check 'S10.registry_removed' $gone 'Apps-Eintrag entfernt'
Check 'S10.program_dir_removed' (-not (Test-Path $InstDir)) $InstDir
Check 'S10.shortcuts_removed' (-not (Test-Path $StartLnk) -and -not (Test-Path $DesktopLnk)) 'Startmenü/Desktop entfernt'
Check 'S10.autostart_removed' (-not ((Get-ItemProperty $RunKey -ErrorAction SilentlyContinue).'Voice STT Client')) 'Run-Wert entfernt'
Check 'S10.user_data_kept' ((Hash (Join-Path $DataDir 'config.yaml')) -eq $configHash -and (Test-Path (Join-Path $DataDir 'data\transcript_history.db')) -and (Test-Path (Join-Path $DataDir 'config - Kopie.yaml'))) 'Daten erhalten'
Check 'S10.no_apps_entry' ((Apps-Entries) -eq 0) "entries=$(Apps-Entries)"
Fact 'desktopAfterUninstall' ((Get-ChildItem -Name ([Environment]::GetFolderPath('Desktop'))) -join ' | ')

# --- S11 install again, interactive uninstall with explicit data deletion --------------------------
$code = Run-Silent $setup2 @('/S')
Check 'S11.install_again' ($code -eq 0) "exit=$code"
# A fresh installation after an uninstall does not inherit the earlier desktop choice.
Check 'S11.no_desktop_without_choice' (-not (Test-Path $DesktopLnk) -and (Reg-Values).DesktopShortcut -eq 0) "lnk=$(Test-Path $DesktopLnk) DesktopShortcut=$((Reg-Values).DesktopShortcut)"
Fact 'desktopAfterFreshInstall' ((Get-ChildItem -Name ([Environment]::GetFolderPath('Desktop'))) -join ' | ')
$u = Start-Process -FilePath (Join-Path $InstDir $v2.uninstall) -ArgumentList @('/DELETEUSERDATA') -PassThru -WorkingDirectory $Foreign
$deadline = (Get-Date).AddSeconds(40)
$child = $null
while ((Get-Date) -lt $deadline -and -not $child) {
    $child = Get-Process | Where-Object { $_.MainWindowTitle -like 'Voice STT Client*Deinstallation*' } | Select-Object -First 1
    Start-Sleep -Milliseconds 500
}
if ($child) {
    Keys $child '{ENTER}' 'uninstall-01-bestaetigen'
    Keys $child '{ENTER}' 'uninstall-02-komponenten-daten'
    Start-Sleep -Seconds 2
    Shot 'uninstall-03-loeschbestaetigung'
    [void]$shell.AppActivate($child.Id)
    $shell.SendKeys('j')
    Start-Sleep -Seconds 4
    Shot 'uninstall-04-hinweis-fremddateien'
    [void]$shell.AppActivate($child.Id)
    $shell.SendKeys('{ENTER}')
    Start-Sleep -Seconds 2
    Keys $child '{ENTER}' 'uninstall-05-fertig'
    $child.Refresh()
    if (-not $child.HasExited) { [void]$child.CloseMainWindow() }
}
Wait-Gone $UninstKey 60 | Out-Null
Start-Sleep -Seconds 2
Check 'S11.known_data_deleted' (-not (Test-Path (Join-Path $DataDir 'config.yaml')) -and -not (Test-Path (Join-Path $DataDir 'data\transcript_history.db')) -and -not (Test-Path (Join-Path $DataDir 'logs\client.log'))) 'eigene Dateien gelöscht'
Check 'S11.foreign_file_kept' (Test-Path (Join-Path $DataDir 'config - Kopie.yaml')) 'fremde Datei erhalten'
Check 'S11.qt_key_removed' (-not (Test-Path 'HKCU:\Software\MarcoSudau\RealtimeSTT Client')) 'Qt-Registryschlüssel entfernt'
Check 'S11.uninstalled' (-not (Test-Path $InstDir) -and -not (Test-Path $UninstKey)) 'deinstalliert'
Fact 'dataDirAfterDeletion' (File-List $DataDir)

# --- S12 portable: empty folder, Data, real start, no profile access -----------------------------
$portableDir = 'C:\Portable Prüfung ü'
New-Item -ItemType Directory -Force -Path $portableDir | Out-Null
$portable = Join-Path $portableDir $manifest.portable
Copy-Item (Join-Path $In $manifest.portable) $portable
$profileBefore = File-List $env:USERPROFILE
$d = Probe $portable 'portable-first-start' -Write
Check 'S12.portable_data_created' ($d.exit -eq 0 -and $d.data.variant -eq 'portable' -and $d.data.dataHome -eq (Join-Path $portableDir 'Data') -and (Test-Path (Join-Path $portableDir 'Data\config.yaml'))) "home=$($d.data.dataHome)"
[IO.File]::WriteAllText((Join-Path $portableDir 'Data\config.yaml'), $seed, (New-Object System.Text.UTF8Encoding $false))
$pp = Start-Process -FilePath $portable -PassThru -WorkingDirectory $Foreign
Start-Sleep -Seconds 15
Shot 'portable-client-laeuft'
Check 'S12.portable_running' (-not $pp.HasExited) "pid=$($pp.Id)"
Check 'S12.portable_logs_in_data' (Test-Path (Join-Path $portableDir 'Data\logs\client.log')) 'Data\logs\client.log'
Stop-Process -Id $pp.Id -Force   # harness cleanup
Start-Sleep -Seconds 2
$profileNew = @(File-List $env:USERPROFILE | Where-Object { $profileBefore -notcontains $_ } | Where-Object { $_ -notlike '\AppData\Local\Temp\*' -and $_ -notlike '\AppData\Local\Microsoft\*' -and $_ -notlike '\AppData\Roaming\Microsoft\*' -and $_ -notlike '\NTUSER*' -and $_ -notlike '\AppData\Local\Packages\*' })
Check 'S12.no_profile_files' ($profileNew.Count -eq 0) ($profileNew -join ', ')
Check 'S12.no_qt_registry' (-not (Test-Path 'HKCU:\Software\MarcoSudau\RealtimeSTT Client')) 'kein Registry-Schlüssel'
Check 'S12.no_appdata_cursor' (-not (Test-Path (Join-Path $env:LOCALAPPDATA 'RealtimeSTT Client'))) 'kein %LOCALAPPDATA%-Ordner'
$g = Gui-Probe $portable 'portable-gui-probe'
Check 'S12.portable_gui_probe' ($g.exit -eq 0 -and $g.data.result -eq 'PASS' -and $g.data.distribution.variant -eq 'portable') "exit=$($g.exit)"
# R01-C: a foreign file named like the former fixed write probe stays untouched.
$foreignProbe = Join-Path $portableDir 'Data\.write-probe'
Set-Content -Encoding UTF8 $foreignProbe 'fremde Datei mit dem Namen der alten Schreibprobe'
$probeHash = Hash $foreignProbe
$dataBefore = (File-List (Join-Path $portableDir 'Data')) -join '|'
$d = Probe $portable 'portable-foreign-probe-file'
$dataAfter = (File-List (Join-Path $portableDir 'Data') | Where-Object { $_ -notlike '\logs\*' }) -join '|'
Check 'S12.foreign_probe_file_kept' ($d.exit -eq 0 -and (Hash $foreignProbe) -eq $probeHash -and $dataAfter -eq (($dataBefore -split '\|' | Where-Object { $_ -notlike '\logs\*' }) -join '|')) "exit=$($d.exit)"

# --- S13 portable in a write-protected folder: clear message, exit 8, no fallback -----------------
$locked = 'C:\Schreibgeschuetzt'
New-Item -ItemType Directory -Force -Path $locked | Out-Null
Copy-Item (Join-Path $In $manifest.portable) (Join-Path $locked $manifest.portable)
& icacls.exe $locked /deny "$($env:USERNAME):(OI)(CI)(WD,AD)" | Out-Null
$lp = Start-Process -FilePath (Join-Path $locked $manifest.portable) -PassThru -WorkingDirectory $Foreign
Start-Sleep -Seconds 8
Shot 'portable-schreibgeschuetzt-meldung'
[void]$shell.AppActivate($lp.Id)
$shell.SendKeys('{ENTER}')
$lp.WaitForExit(30000) | Out-Null
Check 'S13.readonly_exit' ($lp.HasExited -and $lp.ExitCode -eq 8 -and -not (Test-Path (Join-Path $locked 'Data'))) "exit=$($lp.ExitCode)"
Check 'S13.no_fallback' (-not (Test-Path (Join-Path $env:LOCALAPPDATA 'RealtimeSTT Client')) -and -not (Test-Path (Join-Path $DataDir 'config.yaml'))) 'kein Ausweichen'
& icacls.exe $locked /remove:d "$($env:USERNAME)" | Out-Null

# The R01-B error paths run last: they install, seed user data and use the
# installed client, which S12/S13 must not find.
# --- R1 silent installation into unsuitable targets: refused before any change (R01-B) -----------
$fremd = 'C:\Fremdes Ziel'
New-Item -ItemType Directory -Force -Path $fremd | Out-Null
Set-Content -Encoding UTF8 (Join-Path $fremd 'eigene-notiz.txt') 'fremde Datei im Zielordner'
$fremdList = (File-List $fremd) -join '|'
$fremdHash = Hash (Join-Path $fremd 'eigene-notiz.txt')
function Fremd-Unchanged { ((File-List $fremd) -join '|') -eq $fremdList -and (Hash (Join-Path $fremd 'eigene-notiz.txt')) -eq $fremdHash }
function Nothing-Registered { -not (Test-Path $UninstKey) -and -not (Test-Path $StartLnk) -and -not (Test-Path $DesktopLnk) }
$code = Run-Silent $setup1 @('/S', "/D=$fremd")
Check 'R1.silent_nonempty_refused' ($code -eq 7 -and (Fremd-Unchanged) -and (Nothing-Registered)) "exit=$code"
$code = Run-Silent $setup1 @('/S', "/D=$(Join-Path $fremd 'eigene-notiz.txt')")
Check 'R1.silent_file_target_refused' ($code -eq 7 -and (Fremd-Unchanged) -and (Nothing-Registered)) "exit=$code"
$code = Run-Silent $setup1 @('/S', '/D=Q:\Kein Laufwerk\Voice STT Client')
Check 'R1.silent_invalid_path_refused' ($code -eq 7 -and (Nothing-Registered)) "exit=$code"
$long = 'C:\' + ('L' * 200)
$code = Run-Silent $setup1 @('/S', "/D=$long")
Check 'R1.silent_too_long_refused' ($code -eq 7 -and -not (Test-Path $long) -and (Nothing-Registered)) "exit=$code"
Fact 'r1ForeignTarget' (File-List $fremd)

# --- R2 fresh installation with a write failure: own files removed, nothing registered ----------
$aclTarget = 'C:\Ziel ohne Schreibrecht in Unterordnern'
New-Item -ItemType Directory -Force -Path $aclTarget | Out-Null
& icacls.exe $aclTarget /deny "$($env:USERNAME):(CI)(IO)(WD)" | Out-Null
$code = Run-Silent $setup1 @('/S', "/D=$aclTarget")
$left = @(Get-ChildItem -LiteralPath $aclTarget -Recurse -Force -ErrorAction SilentlyContinue)
Check 'R2.write_failure_exit' ($code -eq 8) "exit=$code"
Check 'R2.rolled_back' ((Test-Path $aclTarget) -and $left.Count -eq 0 -and (Nothing-Registered)) "verbleibend=$($left.Count)"
& icacls.exe $aclTarget /remove:d "$($env:USERNAME)" | Out-Null

# --- R3 baseline for the update/uninstall error paths: v1 silently, with user data --------------
[IO.File]::WriteAllText((Join-Path $DataDir 'config.yaml'), $seed, (New-Object System.Text.UTF8Encoding $false))
$dataHash = Hash (Join-Path $DataDir 'config.yaml')
$code = Run-Silent $setup1 @('/S')
$baseline = (File-List $InstDir) -join '|'
Check 'R3.install' ($code -eq 0 -and (Reg-Values).DisplayVersion -eq $v1.label -and (Test-Path $exe1) -and (Lnk-Target $StartLnk) -eq $exe1) "exit=$code"
$staging = "$InstDir.update"; $backup = "$InstDir.backup"
function Old-Intact {
    $rv = Reg-Values
    ((File-List $InstDir) -join '|') -eq $baseline -and $rv.DisplayVersion -eq $v1.label -and $rv.MainExe -eq $v1.app -and
        $rv.UninstallString -eq "`"$(Join-Path $InstDir $v1.uninstall)`"" -and (Lnk-Target $StartLnk) -eq $exe1 -and
        (Hash (Join-Path $DataDir 'config.yaml')) -eq $dataHash
}

# --- R4 update with a write failure while staging: the installed version stays unchanged --------
New-Item -ItemType Directory -Force -Path $staging | Out-Null
& icacls.exe $staging /deny "$($env:USERNAME):(CI)(IO)(WD)" | Out-Null
$code = Run-Silent $setup2 @('/S')
Check 'R4.update_write_failure_exit' ($code -eq 8) "exit=$code"
Check 'R4.old_installation_kept' (Old-Intact) "version=$((Reg-Values).DisplayVersion)"
Check 'R4.staging_removed' (-not (Test-Path $staging) -and -not (Test-Path $backup)) 'kein .update/.backup'
if (Test-Path $staging) { & icacls.exe $staging /remove:d "$($env:USERNAME)" | Out-Null }
$d = Probe $exe1 'r4-old-version-probe'
Check 'R4.old_version_runs' ($d.exit -eq 0 -and $d.data.variant -eq 'installed') "exit=$($d.exit)"

# --- R9 update with a non-empty <dir>.update left behind (NACHABNAHME_R01): refused, nothing in it
#     is touched - neither files with the new build's names nor a foreign file ----------------------
function Staging-State { @(Get-ChildItem -LiteralPath $staging -Recurse -Force -File -ErrorAction SilentlyContinue |
    Sort-Object FullName | ForEach-Object { "$($_.FullName.Substring($staging.Length))=$($_.Length)=$(Hash $_.FullName)" }) -join '|' }
function Reg-Snapshot { $rv = Reg-Values; if ($rv) { @($rv.PSObject.Properties | Where-Object { $_.Name -notlike 'PS*' } |
    Sort-Object Name | ForEach-Object { "$($_.Name)=$($_.Value)" }) -join '|' } else { '' } }
$prefill = [ordered]@{
    '_internal\base_library.zip' = 'fremder Inhalt unter dem Namen einer Datei des neuen Builds'
    $v2.app                      = 'fremder Inhalt unter dem Namen der neuen EXE'
    $v2.uninstall                = 'fremder Inhalt unter dem Namen des neuen Deinstallationsprogramms'
    'fremde-notiz.txt'           = 'fremde Datei, die kein Build kennt'
}
foreach ($rel in $prefill.Keys) {
    $path = Join-Path $staging $rel
    New-Item -ItemType Directory -Force -Path (Split-Path $path) | Out-Null
    [IO.File]::WriteAllText($path, $prefill[$rel], (New-Object System.Text.UTF8Encoding $false))
}
$stagingBefore = Staging-State; $regBefore = Reg-Snapshot
$code = Run-Silent $setup2 @('/S')
Check 'R9.prefilled_staging_refused' ($code -eq 7) "exit=$code"
Check 'R9.staging_bytes_unchanged' ((Staging-State) -eq $stagingBefore -and @(Get-ChildItem -LiteralPath $staging -Recurse -Force -File).Count -eq $prefill.Count) (Staging-State)
Check 'R9.old_installation_kept' ((Old-Intact) -and (Reg-Snapshot) -eq $regBefore -and -not (Test-Path $backup)) "version=$((Reg-Values).DisplayVersion)"
Fact 'r9PrefilledStaging' (Staging-State)
# Test cleanup of the files this script wrote, so that R5 starts from the R3 baseline.
Remove-Item -LiteralPath $staging -Recurse -Force

# --- R5 update while an installed file is open: refused, nothing changed -------------------------
$lockedFile = Get-ChildItem -LiteralPath (Join-Path $InstDir '_internal') -Recurse -File | Sort-Object FullName | Select-Object -First 1
$handle = [IO.File]::Open($lockedFile.FullName, 'Open', 'Read', 'Read')
$code = Run-Silent $setup2 @('/S')
Check 'R5.locked_resource_refused' ($code -eq 4) "exit=$code datei=$($lockedFile.Name)"
Check 'R5.old_installation_kept' (Old-Intact) "version=$((Reg-Values).DisplayVersion)"
Check 'R5.no_staging_or_backup' (-not (Test-Path $staging) -and -not (Test-Path $backup)) 'kein .update/.backup'
$handle.Close()

# --- R6 uninstall while an installed file is open: reported, registration and uninstaller kept ---
$handle = [IO.File]::Open($lockedFile.FullName, 'Open', 'Read', 'Read')
$code = Run-Silent (Join-Path $InstDir $v1.uninstall) @('/S', "_?=$InstDir")
$handle.Close()
Check 'R6.partial_uninstall_exit' ($code -eq 9) "exit=$code"
Check 'R6.registration_kept' ((Test-Path $UninstKey) -and (Reg-Values).DisplayVersion -eq $v1.label -and (Lnk-Target $StartLnk) -eq $exe1 -and (Test-Path (Join-Path $InstDir $v1.uninstall)) -and (Test-Path $lockedFile.FullName)) 'Apps-Eintrag, Startmenü, Deinstallationsprogramm erhalten'
Check 'R6.user_data_kept' ((Hash (Join-Path $DataDir 'config.yaml')) -eq $dataHash) 'config.yaml unverändert'
Fact 'r6ProgramDirAfterPartialUninstall' (File-List $InstDir)

# --- R7 repair by running the same setup again ------------------------------------------------------
$code = Run-Silent $setup1 @('/S')
Check 'R7.repair' ($code -eq 0 -and (Old-Intact) -and -not (Test-Path $staging) -and -not (Test-Path $backup)) "exit=$code"
$d = Probe $exe1 'r7-repaired-probe'
Check 'R7.repaired_runs' ($d.exit -eq 0 -and $d.data.variant -eq 'installed') "exit=$($d.exit)"

# --- R8 the second uninstall completes -------------------------------------------------------------
Start-Process -FilePath 'cmd.exe' -ArgumentList @('/c', (Reg-Values).QuietUninstallString) -Wait -WorkingDirectory $Foreign | Out-Null
$gone = Wait-Gone $UninstKey
Start-Sleep -Seconds 3
Check 'R8.uninstalled' ($gone -and -not (Test-Path $InstDir) -and (Nothing-Registered) -and (Apps-Entries) -eq 0) 'vollständig entfernt'
Check 'R8.user_data_kept' ((Hash (Join-Path $DataDir 'config.yaml')) -eq $dataHash) 'config.yaml unverändert'

$results.summary = [ordered]@{ total = $results.checks.Count; failed = @($results.checks | Where-Object { -not $_.ok }).Count }
Save-Results
Set-Content -Encoding UTF8 (Join-Path $Out 'done.json') (@{ done = $true; failed = $results.summary.failed } | ConvertTo-Json)
Start-Sleep -Seconds 2
Stop-Computer -Force
