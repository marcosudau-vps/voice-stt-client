# R05 – Abschlussqualifikation (2026-12-02)

Produktcommit `e588826eee9c53a64b189930cde0a0ddc5e659c4`, Branch `feat/ap-final-connection-r03`.
Basis `work/v2-final-delivery` bei `f72aad3`, PR #19 bleibt Draft.

**Lokale technische Qualifikation: PASS. Cloud-CI: REVIEW REQUIRED (Operatorblocker).**
Kein Merge, keine Releasefreigabe. Anwenderabnahme erst nach der vom Nutzer
gewünschten technischen Freigabe; keine echte Hardwareabnahme behauptet.

- RR-001-A/B: Korrektur `e588826`, gezielte Kontrollgruppe 209/209.
  Bestätigte ältere Receipts bleiben speicherbar trotz neuer unbestätigter
  Wünsche; Cancellation hält Transaktions-Lock bis zum realen Schreibende.
  ApplyIntent hält exakte Revisionen, Defaults und Reset-Werte vor dem
  Wire-Apply fest; Triggergruppe gemeinsam; explizite Sessionfelder.
- Vollsuite: 1841 ausgeführt, 1840 bestanden, 1 vorbestehender
  Skip, 0 Fehler; 623.09 s, alle sechs Gruppen vollständig,
  gleicher sauberer HEAD, echtes Profil unverändert.
  `nachweise/suite-e588826/result.json`.
- Real: 62/62 protokollierte Schritte auf Servercommit
  `870da3398abfa061e0b48a7ea80199300fdf599d`, p1/p2/p5/p4/p4env/p4tls/p6;
  tatsächliche V2-GUI und getrennte URL-Profile (Loopback-Aliase desselben
  lokalen Servers), zusätzlicher Loopback-Netzguard, DNS-.invalid simuliert,
  keine öffentliche Sitzung, echtes Profil unverändert.
  `nachweise/real-server-e588826/summary.json`.
- Portable `2.0.0-dev-e588826`, SHA-256 `9d896df374f7d93e5d5a5e00bad2f254fba04fb810b60be5fa5b923d95a32aa7`, 79333666 Bytes.
  Clean build, Frozen-GUI mit echter lokaler Admission und Snapshot,
  Data-Layout und Umzug bestanden; Mikrofon, Hotkeys, hörbare Soundprobe
  nicht ausgeführt. Vorläufer-Builds unverändert.
  `nachweise/exe-e588826/summary.json`, `artefakte/portable-2.0.0-dev-e588826/`.
- CI: alle drei exakten UI-Wheels lokal frisch offline installiert, Hashes
  korrekt, pip check des Entwicklungsvenvs grün, PyPI je HTTP 404,
  fehlende URL-Secrets. Zwei Wheels proprietär. Keine Freigabe zur
  Veröffentlichung oder Einrichtung neuer Credentials; private autorisierte
  Quelle erforderlich. `nachweise/R05-CI/` und
  `uebergabe/R04/unabhaengige_abnahme/R05_CI_OPERATOR.md`.

R04-Ergebnisse unten sind historisch, nicht der aktuelle Produktstand.
Noch ausstehend: Cloud-CI, Nutzerentscheidung zur privaten Paketquelle,
Anwenderabnahme (danach), ausdrückliche Paketübernahme. Keine Änderung an
main, V1 oder VPS.

---

## Historischer Stand vor R05 (R03/R04)

# AP-FINAL-CONNECTION-R03/R04 – Verbindungsdiagnostik, Konfiguration und Profile

Der Clientstand für die Portable-EXE ist
`91a0face1aee50b4cf0be8302aae38e721bebea9` auf
`feat/ap-final-connection-r03`, ausgehend von
`f72aad398c2936ec16449f2c28934917e5c53b6e` (`work/v2-final-delivery`).

Die Übersicht zeigt die Verbindungs­diagnose mit Titel, fehl­geschlagener
Prüfung, konfigurierter/versuchter Adresse und Fallback-Status; die letzte
Ursache bleibt während Reconnect sichtbar. Der Kandidatentest beweist die
V2-Anmeldung auf einem Throwaway-Socket (gleicher bereiter Endpoint nutzt
die Live-Bindung, kein neuer Slot). Daten liegen unter `client/v<major>/`
bzw. portabel in `Data/`; die Konfigurations­hierarchie speichert nur
Änderungs­mengen; Sitzungs­profile sind URL-gebunden und werden nur aus
revisions­gebundenen Bestätigungs-Receipts gespeichert (RR-001-Fix);
der optionale Fallback (default aus) wechselt nur die Verbindung und
persistiert nie automatisch. Der Einstellungs­dialog trennt Client und
Server (Sitzung/Administration) und zeigt Quelle, Profil­herkunft und
Fallback-Status.

Die vollständige Client-Testsuite wurde sequenziell ausgeführt: 1.829 Tests,
kein Fehler, ein vor­bestehender nativer Skip. Reale lokale V2-Verbindungs­tests
gegen Server 870da33: 56 protokollierte Supervisor-Schritte plus 10 Schritte
Zwei-Profil-Matrix plus 16 Schritte Fallback-/Offline-Szenarien (ENV, TLS,
Offline-Settings). Die Frozen-Proben der Portable-EXE gegen den lokalen
Server (GUI-Runtime, Data-Layout, Verschiebe­probe, eigener Sound in
verschobener Portable) bestanden. Ein dokumentierter p4exhausted-Vorfall
(eine temporäre Produktiv-Sitzung durch Testdesign) führte zum Entfernen
der Phase; Erschöpfung bleibt per Unit abgedeckt. Die CI ist rot als reiner
Operator-Blocker (private Widgets nicht auf PyPI, Wheel-URL-Secrets
fehlen) — kein Produktfehler. Die manuelle Anwender­abnahme (Hardware,
Produktiv­server, Portable andernorts) ist getrennt.

Artefakt `VoiceSTT-Client-Portable-2.0.0-dev-91a0fac.exe`, SHA-256
`1c47435664a977aa00ec29b809de8c5528bd587ffef1302db11e453cecc0e60b`
(R03-Anwender-Testbuild `2.0.0-dev-c5f5450` bleibt erhalten).
Vollständige Nachweise liegen in der Arbeitsakte
`07_connection_config_architecture` neben dem Checkout.
