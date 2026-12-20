# Bedienabnahme der Modellansicht und Text in der Fussleiste

Marco bestaetigte am 20.12.2026 um 10:08 MEZ: Beide Modellzeilen zeigen
nach dem Wechsel ohne Neuverbindung das neue Modell. Geprueft wurde die
Portable von c38ded7bfcf7ff4e57a5603b1f398f42e7593a65, SHA-256
792a954b2e56f8431dbb97cd00ec2cd124b6bae044c3f2c81eb02b089b1023bd,
am VPS-Teststand 180a8131488b74d02cbb4eda35669af507432889 mit DSW 2.1.0.
Ein erneuter Live-/Final-Test ist fuer die Anzeige nicht erforderlich.

Der Screenshot zeigt den bestaetigten Modellwechsel auf Pro-16L, aber
in der DSW-Fussleiste die generische Meldung fuer PENDING. Der Worker
war dabei nicht geladen. Jetzt rendert die VoiceSTT-Seite nur fuer diesen
bestaetigten Fall die konkrete Modellmeldung auch in der Fussleiste.
Echte ausstehende oder fehlgeschlagene andere Einstellungen bleiben in
der Sammelmeldung. Weder die Auswahl- und Readback-Semantik noch das
Laden bei Bedarf, die Modellkarten oder die DSW-Version wurden geaendert.
