# AP-CV2-020 – V2-Transportübergabe

AP-CV2-030 ergänzt die [Mirroranbindung und Resync-API](protocol-v2-mirror.md).
`V2MirrorConnection` installiert die Projektion vor dem Transportstart;
`domain_ready` sperrt Activationcommands während Resync auch unmittelbar vor
dem Senden. `on_protocol_fault(binding)` erlaubt dem angeschlossenen Mirror
Snapshotklärung malformed Events, und `reconnect(binding, reason)` schließt
kontrolliert ausschließlich die aktuelle Session. Bestehende Aufrufer ohne
Adapter behalten ihre bisherige Protokollfehlerbehandlung.

Stand nach AP-FINAL-CONNECTION-R01. `voice_stt_client.core.v2_transport.V2STTSession` ist der
headless V2-Transport; `stt_session.STTSession` bleibt bis CV2-100 der bisherige
App-Pfad. Die separate Klasse verhindert einen halben Protokollwechsel im
fertigen Core. CV2-030/040/050/070 verwenden die hier beschriebenen Interfaces,
CV2-100 komponiert sie mit App/CoreBridge. Kein früheres V1-Testkriterium entfällt.

## Konstruktion, Endpoint und Prozessidentität

`V2TransportConfig` ist immutable. Default:
`wss://stt.voice.marcosudau.com/ws/v2`. Eine explizite URL bleibt unverändert;
Legacypfade erzeugen vor jedem Socketopen `BLOCKED` mit
`legacy_endpoint_requires_migration`, ungültige URLs `invalid_endpoint`.
Die Runtime überträgt die bekannte V1-Route auf /ws/v2 und erhält den Host. Ein expliziter Serverwechsel setzt die V2-Route und eine bestätigte Adresse voraus. Controllereinstellungen bleiben lokal zugänglich, wenn für das Ziel kein ausführbarer Versuch möglich ist.

`CLIENT_RUN_ID` entsteht beim Modulimport genau einmal im Prozess; alle
Transportinstanzen und Reconnects teilen diese UUIDv4. Jeder Socketopen erhöht
`generation`; Server-Session-ID kommt allein aus validiertem `hello.accepted`.
`SessionBinding(generation, accepted)` hat redigierten repr und wird für alle
generationgebundenen Audio-/Command-/Mirrorcallbacks benutzt. Nach Verlust ist
die alte Bindingidentität ungültig, auch wenn ein Aufrufer sie noch besitzt.

## Lifecycle und Bootstrap

Alle Methoden und synchronen Callbacks gehören auf denselben asyncio-Coreloop.
`await run()` besitzt Connect-, Receive- und Bootstrap-Tasks. `await stop()` ist
idempotent und unterbricht auch Connect/Bootstrap/Backoff; Close ist begrenzt und
bricht bei Timeout den darunterliegenden Transport ab. Kein Thread-/Qt-Zugriff.

Reihenfolge:

1. CONNECTING → öffentliche V2-Metadaten und Profil prüfen → gleichbleibendes Upgrade-Ziel → ACCEPTING → Hello mit beiden Suppressionbits `true`. Das vollständige Profil bestimmt die Trigger und die Wake-Word-Auswahl.
2. Validiertes `hello.accepted` → CONFIGURING → `on_accepted(binding)` mit
   initialem Snapshot und getrenntem LogAccess. Der Empfänger läuft anschließend.
3. Injiziertes `bootstrap(session, binding)` meldet Audioavailability und
   erforderliche Settings über `bootstrap_command`. Zulässig sind nur
   `audio_availability.set`, `session_settings.patch`, `session.snapshot.request`.
   Eine fehlende Implementierung beendet den Runner mit Core-Diagnose. Eine konkrete Ablehnung führt zu einem Retry mit neuer Sitzung.
4. Transport bestätigt zuletzt die gewünschte Suppressionmaske per Command.
   Der angeschlossene Mirror bestätigt anschließend den vollständigen Snapshot. Erst danach erreicht die Runtime READY und gibt Nutzercommands und PCM frei.

Das Bootstrapinterface ist eine explizite Grenze, keine behauptete fertige
Settings-/Audiointegration. CV2-040/070 liefern tatsächliche Services; ein
Settings-Patch darf nicht allein aus einem Timeout als wirksam gelten. Der
Bootstrapservice muss seine benötigten Snapshot-/requested/effective-Prüfungen
abschließen, bevor er zurückkehrt. `bootstrap_command` prüft den Ack, wartet
aber nicht auf einen separaten Snapshot. CV2-030 liefert dessen Korrelation.

Callbacks laufen synchron in Empfangsreihenfolge und dürfen weder blockieren
noch einen Command auf dem Empfängertask awaiten. `on_message(binding, message)`
liefert `Event` (inklusive `UnknownEvent`) und `Snapshot`; fremde Sessions und
alte Bindings werden verworfen. Snapshotreplays werden erneut geliefert.
`on_lost(binding)` kommt genau einmal nach Task-/Socketcleanup; es ist die
Invalidierungsgrenze für den späteren Mirror und Logkoordinator.

## Commands und Mirrorübergabe

`await request(kind, binding=optional, **fields)` gibt `CommandCompletion` zurück:
immutable Originalcommand, typisierter Ack, Generation, `projectable` und
`AckAdvice`. Der Transport erzeugt die ID selbst; externe Envelope-/IDvorgaben
sind verboten. `on_completion(completion)` publiziert vor Auflösung des Pending
Future. Der fachliche Aufrufer behandelt die Advice, ohne automatischen
Ersatzcommand: SERVER_STATE/PHASE/CLOSING, SNAPSHOT, CLIENT_ERROR,
TRIGGER_UNAVAILABLE, AUDIO_UNAVAILABLE, SETTINGS_CONFLICT oder SETTINGS_ERRORS.
Fehlerdetails bleiben im typisierten Ack. `closing_input` sperrt weitere
Refreshs derselben Activation lokal. Clientfehler werden kompakt diagnostiziert.

Der Commandtracker hält Session, Generation, ID, einmal serialisiertes JSON
und Future. Höchstens 16 angenommene Aufrufer einschließlich Domainwaitern;
weitere werden mit `CommandCapacity` abgelehnt. Gleiche Commandtypen serialisieren
ihre Mutationen, verschiedene Domains dürfen gleichzeitig Pending haben.
Pro Ackwartezeit 5 s. Reguläre Commands und Bootstrap-Lesecommands erlauben maximal einen Retry mit denselben JSONbytes. Eine Bootstrap-Mutation wird je logischem Auftrag einmal gesendet. Timeout/Cancellation/
Sendverlust invalidieren den Socket vor neuer Mutation; ein unbekanntes Ergebnis
kann bereits wirksam sein. Neue Session übernimmt keine Pending-/Commandqueue.

`projectable=false` bei Ackversion unter bereits beobachteter Stateversion oder
Settingsrevision. Ein solcher Ack bestätigt nur Pending; seine Phase/Payload
darf der Mirror nicht anwenden. Unbekannte/duplizierte/späte Acks werden nicht
publiziert. Bei eventlosen erfolgreichen Commands kann der Mirror den
unveränderten Originalpayload ausschließlich versionsgesichert projizieren,
alternativ einen Snapshot anfordern. Events führen nicht zu Ackpending-Verlust.
Die State-/Settings-Watermarks sind Guards, kein ActivationMirror.

## Audio, Fehler und Diagnose

`send_audio(pcm, sample_rate, channels=1, frames=None, binding=optional)` liefert
`False` vor READY/bei alter Binding; sonst validiertes bestehendes
uint32LE/JSON/PCM16LE-Format. Keine Queue in dieser Klasse: der begrenzte
Capture-/Sendadapter ist CV2-040. Fehler/Timeout sperren die Verbindung.
Keine ready/start/stop/Domainping-Nachrichten. WebSocketbibliothek übernimmt
Ping/Pong (20 s Interval/Timeout); lange Finalinferenz hat keinen lokalen Timer.

`TransportStatus` veröffentlicht Phase, klassifizierte Ursache, letzte Evidenz,
Retry-Aktivität und Backoff. `RuntimeView` fügt Scope und betriebliche Bereitschaft
hinzu. Tray, Overlay, Übersicht und Einstellungen verwenden diese Publikation.
Ein konkreter Fehler bleibt bei allgemeinen Folgefehlern bis zur Bestätigung
des betroffenen Prüfschritts, neuer konkreter Evidenz oder Zielkorrektur rot.

| Evidenz | Anzeige und Verhalten |
| --- | --- |
| DNS, TCP, Timeout, 1006, wiederholtes 4408 | Gelb mit fortlaufendem Backoff |
| 408, 429, 5xx, 1011, 1013, Sitzungslimit | Gelb mit Backoff. Bei 429, 1013 und Sitzungslimit mindestens 10 s |
| `protocol.incompatible`, 4406 oder explizit abweichende Version in V2-Metadaten | Rot mit Backoff und gemeldeten Versionen |
| 404/405 an erforderlicher Route, unerwartete Antwort | Rot mit Backoff. Versionsangabe nur mit separater Evidenz |
| 4400, 4409, ungültiger Handshake/Frame/Metadaten, konkrete Bootstrap-Ablehnung | Rot mit Backoff |
| 401/403, TLS-Zertifikatsprüfung, Weiterleitung | Rot mit sicherem Backoff |
| Ungültiges Profil oder lokales Ziel | Rot. Profilprüfung kann nach Korrektur fortfahren. Nicht ausführbare Ziele warten auf Korrektur |
| Fataler Core-Fehler, bewusster Stopp | Letzterer endet ohne Fehler. Beide beenden den Retry |

`protocol.incompatible` und `session.rejected` gehören zur Vor-Session-Phase.
Die Diagnose publiziert ausschließlich geprüfte Versionen, Identität und
allowlist-basierte Reason-/Error-Codes und Felder. Das optionale `/api/v2/info`
ergänzt die weiterhin erforderliche Validierung von Settings-Schema,
Server-Settings und Wake-Katalog. Probe und Preflight teilen HTTP-Klassifikation
und Metadatenprüfung. Der Client folgt bei V2-GETs und Upgrades keiner Weiterleitung.

Der exponentielle Backoff bleibt bei .5–30 s mit ±30 % Jitter und wird
bei bestätigter Bereitschaft zurückgesetzt. Connect 15 s, Admission 30 s,
Bootstrap 30 s und Close 3 s sind konfigurierbare Bounds. Der explizite
Serverwechsel hat seine eigene Deadline und Rollback. Ein Retry verwendet
eine neue Session, wenn die Wirkung einer Bootstrap-Mutation unklar ist.
Der laufende Mirror kann eine fehlerhafte Nachricht nach Admission wie bisher
per Snapshot klären.

Observability erfasst die strukturierten Fehlerdaten im bestehenden
`client.v2.transport_state`-Ereignis. Rohdaten, Secrets und Session-Token bleiben
außerhalb dieser Diagnose. Der konfigurierte, versuchte und letztlich bestätigte
Endpoint werden in der Übersicht getrennt ausgewiesen.

## Reproduktion des frühen Serverchecks

`scripts/check_v2_server_transport.py --server-root <bytegleicher Export> --server-repository <Servergit>`
wird mit der Client-Projektvenv ausgeführt. Benötigt im Prüfhost FastAPI,
Uvicorn und Halo, ohne zusätzliche Produktabhängigkeit. Serverquellen stammen
aus `ada13b011e1d3829f78e7f389e3b927795a2b3be`; alle geladenen Pythondateien
werden gegen die Gitblobbytes geprüft. Ein Windows-Archiveexport kann CRLF
enthalten; Exportdateien bei Bedarf über `git show <SHA>:<Pfad>` bytegleich
bereitstellen. Keine vorhandenen Server-Worktrees ändern.

Echte Loopback-TCP-/WebSocketverbindung, unveränderte FastAPI-App, Admission,
Controller/Ledger/Replay/Projektionen. Gepinnte `GateAwareRecorder` und
`AutoScheduler` ersetzen Hardware/Modelle; ein benannter Clientbootstrapadapter
ersetzt noch offene Audio-/Settingsservices. Tempdatenroot, Port 0, begrenzte
Readiness und Cleanup. Die finale Prozess-/Qt-/Hardwarequalifikation bleibt
CV2-100/IV2-010/020.
