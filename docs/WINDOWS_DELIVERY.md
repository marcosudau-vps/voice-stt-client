# Windows-Auslieferung: Setup, Portable, Datenpfade (AP-FINAL-DELIVERY)

Verbindlicher Vertrag für alle Windows-Builds des Clients. Quelle der Wahrheit
für Namen ist `scripts/artifact_names.py`, für Datenpfade
`voice_stt_client/core/data_paths.py`, für das Setup
`packaging/windows/VoiceSTT-Client.nsi` mit `scripts/installer.py`.

## 1. Dateinamen (gilt für jeden Build)

| Artefakt | Name |
|---|---|
| onedir-Haupt-EXE (Setup-Inhalt) | `VoiceSTT-Client-<VERSION><Suffix>.exe` |
| Setup | `VoiceSTT-Client-Setup-<VERSION><Suffix>.exe` |
| Portable (onefile) | `VoiceSTT-Client-Portable-<VERSION><Suffix>.exe` |
| Deinstallationsprogramm | `Uninstall-VoiceSTT-Client-<VERSION><Suffix>.exe` |

`<VERSION>` stammt ausschließlich aus `VERSION` (validiert, z. B. `2.0.0`).
`<Suffix>`:

- leer nur mit `build.py --release` und sauberem, exaktem 40-Hex-Commit
  (`setup.py identity()`); sonst wird der Build abgelehnt;
- `-dev-<7 Hex>` für einen sauberen Commit;
- `-dev-<7 Hex>-dirty-<UTC-Build-ID>` bei geänderten Produktquellen
  (`clientCommit` bleibt `unknown`, es wird nie ein sauberer Commit behauptet);
- `-unknown-<UTC-Build-ID>` ohne Git-Identität.

Jeder Build landet in `dist/<VERSION><Suffix>/` (oder `dist-*/…`):
`onedir/VoiceSTT-Client-<…>.exe` mit `onedir/_internal/` (kurzer Ordnername
wegen MAX_PATH), daneben `VoiceSTT-Client-Portable-<…>.exe` und mit
`--installer` `VoiceSTT-Client-Setup-<…>.exe`. Gebaut wird ohne geerbtes
`PYTHONPATH` (sonst gelangen fremde Pakete in die Analyse). Ein
vorhandener Ordner wird nie wiederverwendet oder überschrieben; `--clean`
entfernt nur den PyInstaller-Arbeitsordner `build/`. Jeder Build schreibt
`build-info.json` (Identität, Modus, Provenienz, Werkzeugversionen) und
`SHA256SUMS.txt` über alle erzeugten Dateien.

## 2. Windows-Dateimetadaten

Numerische FileVersion/ProductVersion = SemVer aus `VERSION` (`2.0.0.0`).
Text: `ProductName` „Voice STT Client“, `CompanyName`/Publisher
`marcosudau-vps` (bestehende Projektidentität), `FileDescription` je Artefakt,
`OriginalFilename` = tatsächlicher Dateiname, `ProductVersion` = vollständiges
Build-Label (mit dev-/dirty-Suffix), `Comments` = Provenienz (Commit bzw.
Basis + Build-ID). Das Icon `voice_stt_client/assets/icons/VoiceSTT.ico`
(SHA256 `fe5923437115097f91e0b6a99026ab280d2873d78f44e33f6f9810dca5fad5d5`,
16/20/24/32/40/48/64/96/128/256) steckt in beiden Client-EXEs, im Setup und im
Deinstallationsprogramm und ist Fenster-/Taskleistensymbol. Der Tray-Kreis und
das Floating Overlay bleiben unverändert.

## 3. Varianten und Datenpfade

Die Variante entscheidet allein der vom Build eingebettete Marker
`voice_stt_client/distribution_variant.json` (`installed` = onedir/Setup,
`portable` = onefile). Quellcode und Wheel haben keinen Marker (`source`); ein
gefrorener Build ohne gültigen Marker startet nicht.

| Speicher | Installed / Quelle (unverändert) | Portable |
|---|---|---|
| Basis | `VOICESTT_CLIENT_HOME` oder `%USERPROFILE%\.voice-stt\client` | `<EXE-Ordner>\Data` |
| Einstellungen | `<Basis>\config.yaml` (`VOICESTT_CLIENT_CONFIG`, Altpfad `%LOCALAPPDATA%\RealtimeSTT Client\config.yaml` nur lesend als Rückfall) | `Data\config.yaml` |
| Verlauf | `<Basis>\data\transcript_history.db` (Altpfad `%LOCALAPPDATA%\RealtimeSTT_Client\…` falls vorhanden) | `Data\data\transcript_history.db` |
| Event-Cursor | `%LOCALAPPDATA%\RealtimeSTT Client\event_cursor.json` bzw. `<Basis>\data\` mit `VOICESTT_CLIENT_HOME` | `Data\data\event_cursor.json` |
| Logs | `<Basis>\logs\client.log*`, `logs\observability\*.jsonl` | `Data\logs\…` |
| Diagnose | `<Basis>\observability.sqlite3` | `Data\observability.sqlite3` |
| LED-Zustand | `<Basis>\lefx\background_state.json` | `Data\lefx\…` |
| Qt-Metadaten (Fenster, Logansicht, Credential-Flags) | Registry `HKCU\Software\MarcoSudau\RealtimeSTT Client` | `Data\qt-settings\MarcoSudau\RealtimeSTT Client.ini` |
| Admin-Key | Windows-Anmeldeinformationsverwaltung `VoiceSTTClient/v2/admin/<sha256(origin)>` | `VoiceSTTClient/v2/portable/admin/<sha256(origin)>` |

Portable: `Data` liegt neben `sys.executable` (nicht cwd, nicht `_MEIPASS`);
eine umbenannte oder verschobene EXE nimmt ihren `Data`-Ordner mit.
Umgebungsvariablen und `%LOCALAPPDATA%` werden nicht gelesen, es gibt keinen
Rückfall. Ist `Data` nicht anlegbar oder nicht beschreibbar, bricht der Start mit
einer Meldung ab (Exitcode 8). Benutzerdefinierte Sounds sind absolute Pfade in
`config.yaml`; sie werden nicht kopiert.

**Portabilitätsgrenze:** Der Admin-Key ist über DPAPI an Windows-Benutzer und
Rechner gebunden. Auf einem anderen Rechner/Benutzer muss er neu eingegeben
werden; er wird nie unverschlüsselt in `Data` abgelegt. Installed und Portable
sehen gegenseitig keine Keys. Beide Varianten teilen den Single-Instance-Mutex
(nie zwei Clients mit denselben globalen Hotkeys gleichzeitig).

**Autostart:** Der Client hat keine eigene Autostart-Funktion. Das Setup
schaltet keinen Autostart ein. Existiert ein eigener Eintrag
`HKCU\…\Run\Voice STT Client` mit Ziel im Installationsordner oder eine
Verknüpfung `Autostart\Voice STT Client.lnk`, zeigt sie nach einem Update auf
die neue EXE; die Deinstallation entfernt beide. Für Portable gibt es keinen
Autostart-Mechanismus.

## 4. Setup (NSIS 3.13)

- Werkzeug: offizielles `nsis-3.13.zip` (SourceForge), SHA256
  `ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8`;
  `scripts/installer.py --extract-nsis` prüft vor dem Entpacken,
  `makensis /VERSION` muss `v3.13` liefern.
- Bau: `python scripts/build.py [--release] --installer --makensis <Pfad>`.
- **Pro Benutzer, ohne Administratorrechte** (`RequestExecutionLevel user`),
  Standardordner `%LOCALAPPDATA%\Programs\Voice STT Client`, frei wählbar
  (muss fehlen oder leer, beschreibbar und kurz genug sein). Dieselbe Prüfung
  läuft auf der Verzeichnisseite und vor jeder Änderung auch bei `/S` und
  `/D=…`; ein ungeeignetes Ziel (nicht leer, Datei, nicht beschreibbar,
  ungültig, zu lang) bricht ohne Änderung ab (Exitcode 7). NSIS selbst ersetzt
  ein unbrauchbares `/D=` (Datei, fehlendes Laufwerk, relativer Pfad,
  Laufwerkswurzel) stillschweigend durch den Standardordner; eine stille
  Erstinstallation erkennt das und bricht ebenfalls mit Exitcode 7 ab, statt
  woanders zu installieren. Begründung: Der Client ist eine
  Benutzeranwendung (Tray, globale Hotkeys, Daten im Benutzerprofil); eine
  systemweite Installation würde Adminrechte erfordern, ohne Nutzen zu bringen.
- Startmenü `Voice STT Client.lnk`, optional Desktop-Verknüpfung (Wahl wird
  beim Update übernommen), Abschlussseite „jetzt starten“ (nicht vorausgewählt).
- Apps-Eintrag `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\VoiceSTTClient`
  (stabil über Versionen): DisplayName, DisplayVersion (= Build-Label),
  Publisher, DisplayIcon, InstallLocation, UninstallString,
  QuietUninstallString, EstimatedSize, VersionMajor/Minor/Patch, NoModify,
  NoRepair sowie BuildLabel/MainExe/UninstallerExe/DesktopShortcut.
- Installiert werden exakt die Dateien des onedir-Builds (generierte Liste).
  Apps-Eintrag und Verknüpfungen entstehen erst, wenn alle Dateien und das
  Deinstallationsprogramm geschrieben sind. Ein Schreib- oder Extraktionsfehler
  entfernt die bereits geschriebenen eigenen Dateien wieder und registriert
  nichts (Exitcode 8).

## 5. Update, Downgrade, laufende Anwendung

- Update = neues Setup starten. Es bleibt im bisherigen Ordner und ändert die
  installierte Version erst, wenn die neue vollständig bereitsteht:
  1. Die neue Version wird vollständig in `<Ordner>.update` geschrieben; die
     installierte bleibt unberührt.
  2. Zwei Umbenennungen tauschen die Versionen: `<Ordner>` wird zu
     `<Ordner>.backup`, `<Ordner>.update` wird zu `<Ordner>`. Ist eine Datei der
     installierten Version geöffnet, scheitert schon der erste Schritt; es
     bleibt alles unverändert (Exitcode 4).
  3. Apps-Eintrag, Autostart-Nachführung und Verknüpfungen werden geschrieben
     und geprüft. Scheitert davor etwas, stellt das Setup die vorherige
     Installation samt Registrierung und Verknüpfungen wieder her (Exitcode 8;
     Exitcode 6 und Hinweis mit Ordnerangabe, falls das automatisch nicht
     gelang – das Setup löscht dann nichts).
  4. Erst danach entfernt das Deinstallationsprogramm der vorherigen Version mit
     `/S /UPDATE` exakt deren Dateien aus `<Ordner>.backup` (Registrierung,
     Autostart und Benutzerdaten bleiben). Fremde Dateien aus dem alten
     Programmordner werden zurückverschoben; was nicht zurück kann, bleibt in
     `<Ordner>.backup` und wird gemeldet, nie gelöscht. Alte EXEs bleiben nicht zurück.
- Ein liegengebliebenes `<Ordner>.backup` oder ein nicht leeres
  `<Ordner>.update` wird nie angetastet, auch nicht Dateien mit den Namen des
  neuen Builds: Das Setup bricht mit Hinweis ab (Exitcode 7). Ein leeres,
  beschreibbares `<Ordner>.update` wird wie ein neu angelegtes verwendet.
- Gleiche Version erneut: Rückfrage „reparieren“. Niedrigere VERSION als
  installiert: **abgelehnt** (Exitcode 3) – zuerst deinstallieren (Daten bleiben).
- Fehlt das Deinstallationsprogramm der installierten Version, bricht das Setup
  ohne Änderung ab (Exitcode 5).
- Laufender Client (EXE gesperrt): Aufforderung, über das Tray-Menü zu beenden,
  mit „Wiederholen“/„Abbrechen“; nie zwangsweises Beenden. Abbruch ändert
  nichts (Exitcode 4, auch im Silent-Modus).

## 6. Deinstallation

Jede Löschung wird geprüft. Bleibt eine Programmdatei zurück (z. B. weil sie
geöffnet ist), meldet das Deinstallationsprogramm das deutlich und beendet sich
mit Exitcode 9. Apps-Eintrag, Verknüpfungen und Deinstallationsprogramm bleiben
dann erhalten: Eine erneute Deinstallation oder ein erneutes Setup (Reparatur)
ist möglich. Exitcodes liefert nur ein Aufruf mit `_?=<Ordner>`; der normale
Aufruf startet eine Kopie und kehrt sofort zurück (NSIS-Verhalten).

Exitcodes von Setup und Deinstallation: 0 Erfolg, 3 Downgrade abgelehnt,
4 Anwendung bzw. Programmdatei in Benutzung (nichts geändert), 5
Deinstallationsprogramm der installierten Version fehlt, 6 vorherige
Installation nicht automatisch wiederherstellbar (Hinweis mit Ordnern, nichts
gelöscht), 7 ungeeignetes Ziel oder Reste eines unterbrochenen Updates (nichts
geändert), 8 Schreib-, Extraktions- oder Registrierungsfehler (vorheriger Stand
wiederhergestellt), 9 Deinstallation unvollständig (Registrierung erhalten).

Entfernt die gelisteten Programmdateien, leere Programmordner,
Startmenü-/Desktop-/Autostart-Verknüpfung, den eigenen Run-Wert (nur wenn er in
den Installationsordner zeigt) und den Apps-Eintrag. Benutzerdaten bleiben
standardmäßig erhalten. Optional (Komponente „Auch meine Benutzerdaten löschen“,
nicht vorausgewählt, nie im Silent-/Update-Modus) und nach einer zweiten
Bestätigung mit Pfadangabe werden nur die bekannten eigenen Dateien gelöscht:
`%USERPROFILE%\.voice-stt\client\{config.yaml, data\transcript_history.db*,
data\event_cursor.json, observability.sqlite3*, logs\client.log*,
logs\observability\observability-*.jsonl, lefx\background_state.json}`,
`%LOCALAPPDATA%\RealtimeSTT Client\event_cursor.json` und der Qt-Schlüssel
`HKCU\Software\MarcoSudau\RealtimeSTT Client`. Ordner werden nur entfernt, wenn
sie danach leer sind; fremde Dateien (z. B. eigene Config-Sicherungen) bleiben.
Ist `VOICESTT_CLIENT_HOME`/`VOICESTT_CLIENT_CONFIG` gesetzt, wird nichts
gelöscht (Pfad nicht eindeutig). Ein gespeicherter Admin-Key bleibt in der
Windows-Anmeldeinformationsverwaltung (manuell entfernbar). Alte
`%LOCALAPPDATA%`-Dateien früherer Clients werden nicht angetastet.

## 7. Signatur und SmartScreen

Die EXEs sind nicht codesigniert (keine kostenpflichtige Signatur). Windows
SmartScreen kann beim ersten Start „Der Computer wurde durch Windows geschützt“
anzeigen; „Weitere Informationen → Trotzdem ausführen“ ist dann eine bewusste
Nutzerentscheidung. Es gibt keine Umgehung.

## 8. CI/Release

`ci.yml` lädt NSIS 3.13 von der offiziellen Adresse, prüft den Hash, baut mit
`--release --installer`, staged exakt Setup, Portable, Wheel und sdist nach
`candidate/` und prüft sie mit `client_release_guard.py candidate`.
`release.yml` übernimmt diese Bytes ohne Umbenennung und ohne Neubau.
