# AP-FINAL-CONNECTION-R01 · READY_FOR_REVIEW

Der sauber gebaute Kandidat `2.0.0-dev-9431e36` stammt aus
`9431e366c8b749a8daa9ffd9d4b06d457d6c8f36`. Die lokale Arbeitsakte liegt in
`../arbeitsdateien/02_connection_recovery`. Ihr Abschlussbericht enthält
Dateiliste, Fehler- und Retry-Matrix, Buildinfo, Screenshots, Prüfsummen,
Vollsuite sowie Patch und Bundles.

Transport, Runtime und Desktop verwenden denselben zentralen Verbindungsstatus.
Konkrete Fehler bleiben während automatischer Wiederverbindung sichtbar.
Die Freigabe von PCM und Nutzercommands folgt erst nach bestätigtem Bootstrap
und Mirror-Snapshot. Serverwechsel und Rollback aus einem V1-Profil mit rotem
Preflight sowie Wiederherstellung nach wiederholter Ablehnung sind deterministisch
geprüft.

Die vollständige Windows-Clientsuite umfasst 1.694 Testfälle mit 1.693
bestandenen Tests und einem erwarteten nativen Overlay-Skip im Offscreen-Lauf.
Ergänzend liefen native Onedir- und Portable-Smokes mit Qt Windows gegen eine
kontrollierte Loopback-Gegenstelle. Die Host-Lieferprüfung bestand 30/30
Prüfungen und Windows Sandbox 84/84. Wheel und aus sdist rekonstruiertes Wheel
wurden in isolierten Profilen geprüft. Die drei Prüfsummenmanifeste der
Vorlieferung stimmen vollständig überein.

Der Watchdog blieb aktiv. Nach nativen Zugriffsverletzungen beim Stackdump
wurde die Vollsuite gruppenweise sequenziell qualifiziert. Der Ergebnisindex
ordnet die Logs dem Buildcommit oder dem produktcodegleichen Vorläufer
`3c6dadf` zu. Zwischen beiden steht ausschließlich die Korrektur der alten
TLS-Testerwartung.

Die vier öffentlichen GETs bestätigen Protokoll 2 und Serverbuild 2.0.0 am
vorgegebenen Referenzziel. Die gemeinsame Anwenderqualifikation mit Diktat
und realem Audio bleibt der anschließenden Release-Qualifikation vorbehalten.
