# AP-FINAL-CONNECTION-R03 – Verbindungsdiagnostik, Konfiguration und Profile

Der Clientstand für die Portable-EXE ist
`c5f5450765e47563dce25d9d1afa94072803967b` auf
`feat/ap-final-connection-r03`, ausgehend von
`f72aad398c2936ec16449f2c28934917e5c53b6e` (`work/v2-final-delivery`).

Die Übersicht zeigt die Verbindungs­diagnose mit Titel, fehl­geschlagener
Prüfung, konfigurierter/versuchter Adresse und Fallback-Status; die letzte
Ursache bleibt während Reconnect sichtbar. Der Kandidatentest prüft nicht
destruktiv (keine Sitzung), die Übernahme persistiert erst nach bestätigter
Verbindung. Daten liegen unter `client/v<major>/` bzw. portabel in `Data/`;
die Konfigurations­hierarchie speichert nur Änderungs­mengen; Sitzungs­profile
sind URL-gebunden und werden nur bestätigt gespeichert; der optionale
Fallback (default aus) wechselt nur die Verbindung und persistiert nie
automatisch. Der Einstellungs­dialog trennt Client und Server (Sitzung/
Administration) und zeigt Quelle, Profil­herkunft und Fallback-Status.

Die vollständige Client-Testsuite wurde sequenziell ausgeführt: 1.783 Tests,
kein Fehler, ein vor­bestehender nativer Skip. Reale lokale V2-Verbindungs­tests
gegen Server 870da33: 56 protokollierte Supervisor-Schritte plus 10 Schritte
Zwei-Profil-Matrix (A/B/A/B), alle ok. Die Frozen-Proben der Portable-EXE
gegen den lokalen Server (GUI-Runtime, Data-Layout, Verschiebe­probe)
bestanden. Ein dokumentiertes Neben­läufigkeits­risiko in der Profil­bestätigung
(RR-001, transientes Fenster, selbst­heilend) bleibt als Draft-Begründung
offen; die manuelle Anwender­abnahme (Hardware, Produktiv­server, Portable
andernorts) ist getrennt.

Artefakt `VoiceSTT-Client-Portable-2.0.0-dev-c5f5450.exe`, SHA-256
`d004076e44beca0f99ee6f7c347d1f8876bde22366f1a00ba2d2ee67ba4e2e8a`.
Vollständige Nachweise liegen in der Arbeitsakte
`07_connection_config_architecture` neben dem Checkout.
