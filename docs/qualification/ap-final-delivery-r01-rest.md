# Qualifikation AP-FINAL-DELIVERY R01-Restbefund (Staging-Ordner)

- Stand: 2026-11-29
- Ausgang: Kandidat `10c466d` (Produktbuild `b2b3f8c`, siehe [ap-final-delivery-r01.md](ap-final-delivery-r01.md), unverändert)
- Produkt-Build-Commit: `18b0654d2c5f5de67c8a0651c295400a1eb2d590`
- Version: `2.0.0` aus `VERSION`, nicht angehoben

Umfang ausschließlich der Restbefund aus der Nachabnahme R01 (R01-B,
`StageUpdate`). Vorher wurden in einem schon vorhandenen, nicht leeren
`<Ordner>.update` alle Dateien gelöscht, deren Namen in der Dateiliste des
neuen Builds stehen. Erst danach prüfte das Setup auf fremde Dateien. So
konnte eine fremde Datei wie `_internal\base_library.zip` verloren gehen,
obwohl das Setup anschließend mit Exitcode 7 abbrach.

Jetzt wird ein nicht leeres `<Ordner>.update` wie `<Ordner>.backup`
unverändert abgelehnt: Exitcode 7, Phase 0, keine Rückabwicklung, keine
Löschung. Ein leeres, beschreibbares `<Ordner>.update` wird wie bisher
verwendet.

Vertrag: [WINDOWS_DELIVERY.md](../WINDOWS_DELIVERY.md), Abschnitt 5. Die Rohnachweise
liegen außerhalb von Git in `arbeitsdateien/01_final_delivery/nachweise/r01b/`
und `nachweise/sb-18b0654/`, der Bericht in `08_r01_restbefund.md`.

## Commit

| Commit | Inhalt |
|---|---|
| `18b0654` | `StageUpdate` lehnt ein nicht leeres Staging-Verzeichnis unverändert ab; Vertragstest; Sandbox-Fall R9; Doku-Satz in `WINDOWS_DELIVERY.md` |

## Gebaute Artefakte (`build.py --clean --installer`, Label `2.0.0-dev-18b0654`)

| Artefakt | Bytes | SHA256 |
|---|---|---|
| `VoiceSTT-Client-Setup-2.0.0-dev-18b0654.exe` | 56352568 | `4f11cdc1230d211b49e9140f8568ee4cccdd51c8730e3672ce286a4ccada5e98` |
| `VoiceSTT-Client-Portable-2.0.0-dev-18b0654.exe` | 78977930 | `4c148c0132fbd81e90882872547080820d63fbc613e78a6ad6c41463e5af0a79` |
| `onedir/VoiceSTT-Client-2.0.0-dev-18b0654.exe` (+ `_internal`, 327 Dateien) | 8580458 | `c53ff132dfcc1fc2b3f3bfaf8be02aea625d15f1c853e8b252f079a11ecc40e6` |
| `voice_stt_client-2.0.0-py3-none-any.whl` | 1525003 | `5f416e80aec0eb816b2e999611e24b4215bb3c26f6a3c1c96ca09bc119436a6e` |
| `voice_stt_client-2.0.0.tar.gz` | 1465164 | `ec3222227c70018f8205a901d75c3a64a6f605a7dde90c5688f7bf7de9ef96af` |

Die Werkzeuge sind dieselben wie für `b2b3f8c`. Die Client-Quellen sind
gegenüber `b2b3f8c` unverändert: Geändert haben sich nur das Setup-Skript,
ein Satz der Doku, ein Vertragstest und das Sandbox-Skript.

## Ergebnisse

| Prüfung | Ergebnis |
|---|---|
| Neuer Vertragstest `test_existing_staging_folder_is_refused_untouched` | schlägt auf dem alten `.nsi` fehl (findet `CleanNewFiles`), grün auf `18b0654` |
| Gezielte Installer-/Build-Tests (Installer-Vertrag, Artefaktnamen, Build, Qualifikationsskript, Release-Guard, Release-Workflow) | 56 OK |
| Produktbuild auf sauberem `18b0654` | Exit 0; HEAD und Arbeitsbaum unverändert |
| Wheel/sdist und Distributionsprüfungen | grün; Release-Guard lehnt Dev-Namen erwartungsgemäß ab |
| Host: PE/ICO, onedir, Portable inkl. EXE-Austausch gegen `b2b3f8c` | 30/30 |
| Windows Sandbox ohne Netzwerk: alle bisherigen Fälle und neu R9 | 84/84 |

Sandbox-Fall R9 (zwischen R4 und R5, gegen die installierte Version aus R3):
- `<Ordner>.update` wird vorbelegt mit fremdem Inhalt unter
  `_internal\base_library.zip`, unter dem Namen der neuen EXE, unter dem Namen
  des neuen Deinstallationsprogramms und mit `fremde-notiz.txt`;
- das stille Update-Setup endet mit Exitcode 7;
- alle vier Dateien bleiben bytegleich (Name, Länge, SHA256), es kommt keine
  Datei hinzu;
- die alte Installation bleibt unverändert, ebenso alle Werte des Apps-Eintrags
  und die Verknüpfung; es entsteht kein `.backup`.

Nicht erneut qualifiziert, weil unverändert: die Client-Komponenten, die
R01-A/C-Pfade und die Vollsuite (Auftrag der Nachabnahme). Ihre Nachweise
gelten aus [ap-final-delivery-r01.md](ap-final-delivery-r01.md).

## Offene Punkte und Grenzen

Weiterhin offen, wie in [ap-final-delivery-r01.md](ap-final-delivery-r01.md):
- echte Anwenderregression mit Diktat, Audio, Hotkeys und LED;
- autorisierte Bezugsstellen der UI-Wheels;
- tatsächlicher Release-CI-Lauf;
- Signatur.

Die Dev-Builds sind keine Release-Freigabe.
