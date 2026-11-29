# Qualifikation AP-FINAL-DELIVERY (Client V2, Windows-Auslieferung)

- Stand: 2026-11-29
- Basis: `e3e01d46` (integrierter Tray-/Overlay-Kandidat)
- Produkt-Build-Commit: `800bfe77acfe96e1446e7a15d21b242779765c4c`
- Version: `2.0.0` aus `VERSION`, nicht angehoben

Vertrag: [WINDOWS_DELIVERY.md](../WINDOWS_DELIVERY.md). Die Rohnachweise
(Logs, JSON, Screenshots) liegen außerhalb von Git in der Arbeitsakte
`arbeitsdateien/01_final_delivery/` des Workspaces.

## Gebaute Artefakte (`build.py --clean --installer`, Label `2.0.0-dev-800bfe7`)

| Artefakt | Bytes | SHA256 |
|---|---|---|
| `VoiceSTT-Client-Setup-2.0.0-dev-800bfe7.exe` | 56347916 | `4c2628025e8ae76395e898bbb22d79ea74a3bad42ca01c42692d80e8d3ff0457` |
| `VoiceSTT-Client-Portable-2.0.0-dev-800bfe7.exe` | 78975390 | `32cfbd1c9d00ec4e59b89acfeaf3e9a4ea4dc5f12b5377d7a75523aa17799230` |
| `onedir/VoiceSTT-Client-2.0.0-dev-800bfe7.exe` (+ `_internal`, 327 Dateien) | 8579236 | `381f99289b1088f978f0369ff30c017b094b620169cce92d0262ee5b2e753625` |
| `voice_stt_client-2.0.0-py3-none-any.whl` | 1524281 | `15494e331b75b06397866e790e485ebce5ee8fb65cd324ffbc0a921fd993a5e9` |
| `voice_stt_client-2.0.0.tar.gz` | 1464379 | `651636402e222d85ccd73300cb6ca33e309fc59a510d2d8291c324fbc3d4acf3` |

Werkzeuge:
- Python 3.12.10, PyInstaller 6.21.0, PySide6 6.12.0
- NSIS 3.13: offizielles `nsis-3.13.zip`, SHA256 `ba63dffc…b3d8`, `makensis /VERSION` = `v3.13`
- Bibliotheken aus dem AP-FINAL-UI-Wheelhouse, unverändert: DSW 1.2.0, Dynamic Icon Engine 0.2.0, Floating Overlay 0.1.1, LEFX 3.0.5

## Ergebnisse

| Prüfung | Ergebnis |
|---|---|
| Vollsuite (AP-04C_03-Watchdog, bereinigte Git-/Qt-/Python-Overrides, Scratch-`VOICESTT_CLIENT_HOME`) auf `800bfe7` | 1665 Tests OK (1 übersprungen), 526 s; HEAD und Checkout unverändert, reales Profil unverändert |
| Vollsuite vorher auf `b8a7cc8` | 1664 Tests OK (1 übersprungen) |
| Gezielte Regressionen: Admin/Modelle, Datenpfade, Build/Namen/Guard/Workflow/Installer, Release, App-Verdrahtung | grün |
| Wheel/sdist: Guard-Identität (sauberer Commit), `twine check --strict`, `pip check`, sdist→Wheel-Neubau, `--target`-Installation, Namespace, GUI-Probe (Variante `source`) | grün |
| Release-Guard mit Dev-Namen | erwartungsgemäß abgelehnt (nur Release-Namen) |
| Host: PE-Metadaten und Icon (10 Größen) aller EXEs; onedir ohne Schreibzugriff neben der EXE; Portable aus Ordner mit Leer- und Unicode-Zeichen, fremdem cwd, Neustart, Umbenennen, Verschieben, relativem Start, EXE-Austausch (älterer Build), schreibgeschütztem Ordner (Exitcode 8); reales Profil und Registry unverändert | 30/30 |
| Windows Sandbox ohne Netzwerk: interaktive Installation (Screenshots), Apps-Eintrag, Startmenü, Explorer-Details, VersionInfo, echter Start, laufende App (Exitcode 4), Update auf Test-Fixture 2.0.1 mit Autostart-Nachführung, Downgrade (Exitcode 3), Reparatur mit `/DESKTOP`, stille Deinstallation mit Datenerhalt, frische Installation ohne Desktop-Übernahme, interaktive Deinstallation mit Datenlöschung (fremde Datei bleibt), Portable mit echtem Start ohne Profil-/Registry-/AppData-Schreibzugriffe, schreibgeschützter Ordner mit Meldung (Exitcode 8) | 56/56 |

Die Test-Fixture 2.0.1 ist ein Setup aus einer Kopie des onedir-Builds mit
umbenannter Haupt-EXE. Die EXE darin meldet weiterhin 2.0.0. Die Fixture ist
kein Lieferartefakt; die produktive `VERSION` wurde nicht geändert.

## Offene Punkte und Grenzen

- **Signatur:** Die EXEs sind nicht signiert. SmartScreen kann warnen; es gibt keine Umgehung.
- **Release-Namen:** Der Kandidat trägt Dev-Namen. Release-Namen entstehen nur mit `build.py --release` in CI (`ci.yml`). Es wurde nichts veröffentlicht, kein Tag gesetzt und kein Workflow ausgelöst.
- **Admin:** Die Modellsteuerung ist nur mit Fake-Transport und offline qualifiziert. Gegen einen echten Server liefen keine Admin-Mutationen (gemäß Auftrag).
- **Pfadlängen:** Der längste onedir-Pfad ist 89 Zeichen lang, relativ zum Installationsordner. Bei Zielordnern mit mehr als etwa 170 Zeichen greift `MAX_PATH`. Der Standardordner `%LOCALAPPDATA%\Programs\Voice STT Client` hat etwa 60–70 Zeichen.
- **Datei `SHA256SUMS.txt`:** Sie hat Windows-Zeilenenden (CRLF). Unter Git Bash vor `sha256sum -c` die `\r` entfernen.
- **Historisches Werkzeug:** `scripts/qualify_v2_real.py` prüft weiterhin die historische AP-IV2-020-Onefile-EXE `dist/voice-stt-client.exe`. Das ist kein Gate für die neuen Builds.
