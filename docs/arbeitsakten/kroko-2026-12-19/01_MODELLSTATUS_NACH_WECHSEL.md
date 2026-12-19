# Modellanzeige nach dem Windows-Wechsel

Windows-Portable f939273, VPS-Testinstanz 180a813: Der Bedienversuch vom
19.12. speicherte Pro-32L fuer Final und Realtime gemeinsam (PUT 200,
Audit-Ereignis models.switched, 20:57:29 UTC). Der anschliessende oeffentliche
Health-Status bestaetigte dieselbe Auswahl, sttReady=true, loaded=false.
Die Umschaltung war gespeichert, aber der Inferenz-Worker wurde dabei nicht
dauerhaft geladen (reloaded=false). Kein serverseitiger Rueckfall auf Pro-16L.

Die Uebersicht bezog ihre Modellansicht einmal pro Verbindung aus /health.
Nach bestaetigtem Wechsel oder ausdruecklichem Laden/Entladen liest der
Client /health fuer dieselbe Verbindung einmal erneut, ohne Admin-Schluessel,
Polling, Neuverbindung oder Mutation. Vor dem neuen Ergebnis wird die alte
Anzeige entwertet; spaete Antworten koennen weder neuere Abfragen derselben
Verbindung noch andere Verbindungen ueberschreiben. Die Uebersicht
unterscheidet „Konfiguriert“ von „Beim letzten Abruf geladen“. Im Dialog
wird die gespeicherte Auswahl bei noch nicht geladenem Worker so benannt.

Keine Server- oder Lizenzlogik geaendert. Keine Fernaktivierung, kein Push,
Merge oder Deployment in diesem Folgeauftrag.
