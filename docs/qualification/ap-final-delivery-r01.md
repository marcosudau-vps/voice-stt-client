# Qualifikation AP-FINAL-DELIVERY R01 (Nachbesserung R01-A/B/C)

- Stand: 2026-11-29
- Ausgang: abgenommener Kandidat `0edbc5b` (Produktbuild `800bfe7`, siehe [ap-final-delivery.md](ap-final-delivery.md), unverändert)
- Produkt-Build-Commit: `b2b3f8c1a0d9c676d70cadd09481a350f2bb75fe`
- Version: `2.0.0` aus `VERSION`, nicht angehoben

Umfang ausschließlich:
- **R01-A:** Admin-Lease-Bindung und Ergebnisbestätigung;
- **R01-B:** Installer-Fehlerpfade;
- **R01-C:** Portable-Schreibprobe.

Vertrag: [WINDOWS_DELIVERY.md](../WINDOWS_DELIVERY.md). Die Rohnachweise liegen
außerhalb von Git in `arbeitsdateien/01_final_delivery/nachweise/r01/` und
`nachweise/sb-b2b3f8c/`, der Bericht in `07_r01_nachbesserung.md`.

## Commits

| Commit | Inhalt |
|---|---|
| `bfa57f0` | R01-C: eindeutige, exklusiv erzeugte Schreibprobe; nur die eigene Datei wird entfernt |
| `3f8c777` | R01-A: Prüfung von Lease, Epoch, Key, Origin, Generation und Sitzung vor jeder authentifizierten Anfrage und nach jeder Antwort. Nach 401/403 keine weitere Anfrage; kein automatischer Folge-GET. `lanes_match` nach Serververtrag `e95858e3`. |
| `b2b3f8c` | R01-B: gemeinsame Zielprüfung für Seite und `/S /D`, Staging-Update mit phasengenauem Rollback, Exitcodes 3–9, geprüfte Deinstallation, Sandbox-Fälle R1–R8 |

## Gebaute Artefakte (`build.py --clean --installer`, Label `2.0.0-dev-b2b3f8c`)

| Artefakt | Bytes | SHA256 |
|---|---|---|
| `VoiceSTT-Client-Setup-2.0.0-dev-b2b3f8c.exe` | 56354785 | `3fb0a7007cb7664f977498a948aaa010c6585210a9edc477060859b745fc55b7` |
| `VoiceSTT-Client-Portable-2.0.0-dev-b2b3f8c.exe` | 78978126 | `99304cc3f0140d9aff90a5fea558aeba70fed75910692f2465e25a033983ea12` |
| `onedir/VoiceSTT-Client-2.0.0-dev-b2b3f8c.exe` (+ `_internal`, 327 Dateien) | 8580458 | `7fc7e964eab349c31b41416cb0e9b413ad17e285df73b82af086ee2bb1b11949` |
| `voice_stt_client-2.0.0-py3-none-any.whl` | 1525004 | `87e7af703f2c991988c065ac3ee24bfe49d5a501ff227851c4dcdcf3e90eac2d` |
| `voice_stt_client-2.0.0.tar.gz` | 1465172 | `97204a078834ef9686369bc444cf112ff6e9487b52aaaeb999a6a1fb21dbfe91` |

Die Werkzeuge sind dieselben wie für `800bfe7`: Python 3.12.10, PyInstaller 6.21.0, PySide6 6.12.0, NSIS 3.13 und unveränderte Bibliotheks-Wheels.

## Ergebnisse

| Prüfung | Ergebnis |
|---|---|
| Neue Regressionstests | 19: R01-A 8, R01-B 8, R01-C 3 |
| Gezielte Regressionen (Admin/Modelle, Settings-UI, Datenpfade, Build/Namen/Guard/Workflow/Installer, Release) | 262 OK |
| Vollsuite mit AP-04C_03-Watchdog auf sauberem `b2b3f8c` | 1684 Tests OK (1 übersprungen), 529 s; HEAD, Checkout und reales Profil unverändert |
| Wheel/sdist: Guard-Identität, `twine check --strict`, `pip check`, sdist→Wheel, `--target`-Installation, Namespace, GUI-Probe | grün; Release-Guard lehnt Dev-Namen erwartungsgemäß ab |
| Host: PE/ICO, onedir, Portable inkl. EXE-Austausch gegen 800bfe7 und Schreibschutz | 30/30 |
| Windows Sandbox ohne Netzwerk: alle bisherigen Fälle, Update mit Fremddatei im Programmordner, fremde `.write-probe` im schreibgeschützten Portable-`Data`, angezeigter Speicherbedarf, R1–R8 (siehe unten) | 81/81 |

Sandbox-Fehlerpfade (R01-B):
- R1: stilles Setup in einen nicht leeren Fremdordner, auf eine Datei, ein ungültiges Laufwerk oder einen zu langen Pfad → Exitcode 7, nichts geändert.
- R2: Schreibfehler bei der Erstinstallation → Exitcode 8, zurückgerollt.
- R4: Schreibfehler im Staging beim Upgrade → Exitcode 8; die alte Version bleibt und startet.
- R5: gesperrte Datei der installierten Version → Exitcode 4.
- R6: Deinstallation mit gesperrter Datei → Exitcode 9; Registrierung, Startmenü und Deinstallationsprogramm bleiben.
- R7: Reparatur → Exitcode 0.
- R8: erneute Deinstallation vollständig, Nutzerdaten erhalten.

## Offene Punkte und Grenzen

Die Punkte aus [ap-final-delivery.md](ap-final-delivery.md) gelten weiter: Signatur, Release-Namen nur in CI, Admin nur offline qualifiziert.

Außerhalb von R01 weiterhin offen:
- echte Anwenderregression mit Diktat, Audio, Hotkeys und LED;
- autorisierte Bezugsstellen der UI-Wheels;
- tatsächlicher Release-CI-Lauf.

Die Dev-Builds sind keine Release-Freigabe.
