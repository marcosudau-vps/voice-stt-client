# AP-FINAL-COMPAT-R01 · Client-Verbindungstest

Der Clientstand für die Portable-EXE ist
`8b57e27f79af7f0d25ec332f321340b8670c37ee` auf
`work/v2-final-delivery`, ausgehend von
`32f11cfabd3ceab651f4ab20aaf74bcc99125564`.

Das Dynamic Settings Widget übergibt die Entwurfsdaten im
`ServerConnectionEditor` in zwei unterschiedlichen Formen. Der reale
Qt-Testknopf schickt die flachen Werte mit Adresse und Endpoint.
Der Anwenden-Pfad schickt einen verschachtelten Payload. Der Adapter baut
aus typgeprüfter Adresse und Endpoint die kanonische Ziel-URL.
Eine mitgesendete Anzeige-URL ist für die Zielauswahl ohne Wirkung.
Das Fehlerverhalten und die Meldungen bleiben über die vorhandene
Verbindungspräsentation vereinheitlicht.

Der gezielte Qt-Nachweis benutzt Klicks auf die tatsächlichen Test- und
Anwenden-Knöpfe. Er belegt die Reproduktion am Ausgangsstand sowie
die Präzision der Fehlermeldungen, den isolierten Test, den Serverwechsel
über Anwenden und die Behandlung überholter Resultate. Die vollständige
Client-Testsuite wurde mit der vorhandenen Überwachung sequenziell
ausgeführt. 1.700 Tests bestanden, ein nativer Input-Test war erwartungsgemäß
übersprungen. Die Portable-EXE hat das gebündelte Widget 1.2.0 beim
tatsächlichen Qt-Klick geprüft. Die separate Transportprüfung im selben
Binärstand hatte einen echten V2-Loopback-Handshake.

Artefakt `VoiceSTT-Client-Portable-2.0.0-dev-8b57e27.exe`, SHA-256
`2f091d02393ee3c31c583ae51f84ba8437ee6ba9aae439f9cc43fe510f103c17`.
Vollständige Nachweise liegen in der Arbeitsakte `06_final_compat`.
Die Gesamtkompatibilität von Server und V1-EXE hat eine eigene Abnahme.
