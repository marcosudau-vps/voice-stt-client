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
