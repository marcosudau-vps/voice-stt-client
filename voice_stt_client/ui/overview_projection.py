"""Read-only projection from the published runtime and feedback ports."""
from dataclasses import dataclass

from voice_stt_client.core.activation_mirror import MirrorState
from voice_stt_client.core.protocol_v2 import InputPhase
from voice_stt_client.core.server_metadata import BuildIdentity, ModelEvidence, ModelHealth, ModelLane
from voice_stt_client.core.v2_feedback import FeedbackSnapshot
from voice_stt_client.core.v2_runtime import RuntimeView

from .overview_state import Indicator, OverviewState, Tone


TRANSPORT = {
    "closed": Indicator("Nicht verbunden"),
    "connecting": Indicator("Verbindung wird aufgebaut", tone=Tone.WARNING),
    "accepting": Indicator("Verbunden", tone=Tone.SUCCESS),
    "configuring": Indicator("Verbunden", tone=Tone.SUCCESS),
    "ready": Indicator("Verbunden", tone=Tone.SUCCESS),
    "backoff": Indicator("Wiederverbindung läuft", tone=Tone.WARNING),
    "blocked": Indicator("Verbindungsfehler", tone=Tone.ERROR),
    "stopping": Indicator("Verbindung wird beendet", tone=Tone.WARNING),
}
PHASES = {
    InputPhase.WAITING_FIRST_SPEECH: Indicator(
        "Wartet auf Sprache", "Diktat geöffnet. Sprechen, um die Aufnahme zu beginnen.", Tone.ACTIVE),
    InputPhase.SEGMENT_ACTIVE: Indicator(
        "Aufnahme läuft", "Gesprochene Sprache wird erfasst.", Tone.ACTIVE),
    InputPhase.FOLLOWUP_WAIT: Indicator(
        "Wartet auf Folgeeingabe", "Weitersprechen, um das Diktat fortzusetzen.", Tone.ACTIVE),
    InputPhase.CLOSING_INPUT: Indicator(
        "Diktat wird geschlossen", "Die Eingabe wird abgeschlossen.", Tone.WARNING),
}
IDLE_TEXT = {
    (False, False): "Zurzeit ist kein Startauslöser bereit.",
    (True, False): "Bereit für den manuellen Start.",
    (False, True): "Bereit für ein Wake Word.",
    (True, True): "Bereit für Wake Word oder manuellen Start.",
}
REASONS = {
    "network_lost": "Die Verbindung wurde unterbrochen.",
    "server_restart": "Der Server startet neu.",
    "session_limit_reached": "Der Server hat zurzeit keine Kapazität für eine neue Sitzung.",
    "capacity_close": "Der Server meldet vorübergehend ausgelastete Kapazität.",
    "hello_timeout": "Der Server hat auf die Sitzungsanfrage nicht geantwortet.",
    "repeated_hello_timeout": "Der Server hat wiederholt auf die Sitzungsanfrage nicht geantwortet.",
    "invalid_endpoint": "Die gebundene Serveradresse ist ungültig.",
    "legacy_endpoint_requires_migration": "Die gebundene Serveradresse verwendet eine ältere Route.",
    "protocol_incompatible": "Client und Server verwenden inkompatible Protokollversionen.",
    "invalid_server_protocol": "Die Serverantwort entspricht dem V2-Protokoll nicht.",
    "tls_verification_failed": "Das Serverzertifikat konnte nicht verifiziert werden.",
    "settings_preflight_failed": "Die Sitzungsvorbereitung ist fehlgeschlagen.",
    "session_configuration_rejected": "Der Server hat die Sitzungskonfiguration abgelehnt.",
    "invalid_websocket_handshake": "Der WebSocket-Verbindungsaufbau ist fehlgeschlagen.",
    "close_4400": "Der Server hat eine Protokollnachricht abgelehnt.",
    "close_4406": "Der Server unterstützt die angefragte Protokollversion nicht.",
    "close_4409": "Der Server hat die Sitzung abgelehnt.",
}
DIAGNOSTICS = {
    "incomplete": "Der Server meldet unvollständige Diktatergebnisse.",
    "injection_failed": "Ein Ergebnis konnte nicht eingefügt werden.",
    "history_unavailable": "Der Transkriptverlauf ist vorübergehend nicht verfügbar.",
    "log_unavailable": "Das Live-Log des Servers ist nicht verfügbar.",
}


@dataclass(frozen=True)
class ClientOverviewInputs:
    identity: BuildIdentity = BuildIdentity()
    registered_primary: str | None = None
    configured_manual: bool | None = None
    configured_wake: bool | None = None


def _model(lane: ModelLane, report: ModelHealth) -> Indicator:
    if lane.engine is None and lane.model is None:
        return Indicator("Nicht bestätigt")
    confirmed = report.evidence == ModelEvidence.CONFIRMED
    title = "Beim Verbinden geladen" if confirmed else "Konfiguriert"
    detail = f"Engine: {lane.engine or 'Nicht bestätigt'}\nModell: {lane.model or 'Nicht bestätigt'}"
    if lane.shared_with_final:
        detail += "\nGemeinsam mit Final"
    return Indicator(title, detail, Tone.SUCCESS if confirmed else Tone.NEUTRAL)


def _configured(value: bool | None, detail: str = "") -> Indicator:
    return Indicator({True: "Konfiguriert", False: "Deaktiviert", None: "Nicht bestätigt"}[value], detail)


def project_overview(view: RuntimeView | None, client: ClientOverviewInputs,
                     feedback: FeedbackSnapshot | None = None) -> OverviewState:
    if view is None:
        return OverviewState(client=client.identity, manual=_configured(client.configured_manual),
                             wake=_configured(client.configured_wake))

    mirror, scope = view.mirror, view.scope
    admitted = scope is not None and view.transport in ("configuring", "ready") and not view.closing
    metadata = view.server_metadata
    if not admitted or metadata is None or metadata.scope != scope:
        metadata = None
    identity = metadata.identity if metadata else BuildIdentity()
    models = metadata.models if metadata else None
    matched = admitted and (mirror.generation, mirror.session_id) == (view.generation, view.session_id)
    ready = bool(matched and view.ready and mirror.operations_ready and not mirror.snapshot_pending)
    if ready:
        admission = Indicator("Sitzung bereit", tone=Tone.SUCCESS)
    elif matched and (mirror.snapshot_pending or mirror.state in (MirrorState.RESYNCING, MirrorState.RECONNECT_REQUIRED)):
        admission = Indicator("Wird synchronisiert", tone=Tone.WARNING)
    elif admitted:
        admission = Indicator("Zugelassen · noch nicht bereit", tone=Tone.WARNING)
    elif view.transport == "accepting":
        admission = Indicator("Sitzungsannahme läuft", tone=Tone.WARNING)
    else:
        admission = Indicator("Nicht bestätigt")

    primary = view.controls.primary_key
    hotkey = ""
    if primary and view.controls.enabled:
        registered = primary == client.registered_primary
        hotkey = f"{primary} · " + ("registriert" if registered else "Registrierung nicht bestätigt")
    elif primary:
        hotkey = f"{primary} · Hotkeys deaktiviert"
    manual = _configured(client.configured_manual, hotkey)
    wake = _configured(client.configured_wake)
    microphone_detail = view.microphone_name if ready else None
    if view.microphone_default:
        microphone_detail = (f"{microphone_detail} · Systemstandard"
                             if microphone_detail else "Systemstandard")
    elif not microphone_detail:
        microphone_detail = "Gerätename nicht bestätigt"

    if view.microphone_muted:
        microphone = Indicator("Stummgeschaltet", microphone_detail, Tone.WARNING)
    elif ready and mirror.audio_available:
        microphone = Indicator("Verfügbar", microphone_detail, Tone.SUCCESS)
    elif ready:
        microphone = Indicator("Nicht verfügbar", microphone_detail, Tone.WARNING)
    else:
        microphone = Indicator("Nicht bestätigt", microphone_detail)

    phase = mirror.input.phase if ready else None
    pending = 0
    if ready:
        pending = sum(a.input_closed and a.status == "draining" for a in mirror.activations.values())
        configured = mirror.trigger.get("configured", {})
        effective = mirror.trigger.get("effective", {})
        suppressed = mirror.trigger.get("suppressed", {})
        manual_available = bool(configured.get('manual') and not suppressed.get('manual')
                                and mirror.manual_available and not view.microphone_muted)
        if not configured.get("manual"):
            manual = _configured(False, hotkey)
        elif suppressed.get("manual"):
            manual = Indicator("Pausiert", hotkey, Tone.WARNING)
        elif manual_available:
            manual = Indicator("Bereit", hotkey or "Start über das Tray-Menü", Tone.SUCCESS)
        else:
            manual = Indicator("Diktat läuft" if phase != InputPhase.IDLE else "Nicht bereit", hotkey)

        selected = mirror.effective_settings.get("wakeWord.selection", ())
        available = mirror.capabilities.get("availableWakeWordIds", ())
        names = dict(metadata.wake_names) if metadata else {}
        useable_words = tuple(word for word in selected if word in available)
        selected_text = " · ".join(names.get(word, word) for word in useable_words)
        missing = " · ".join(names.get(word, word) for word in selected if word not in available)
        wake_detail = "\n".join(part for part in (
            selected_text, f"Nicht verfügbar: {missing}" if missing else "") if part)
        wake_available = bool(configured.get("wakeWord") and not suppressed.get("wakeWord")
                              and effective.get("wakeWord") and useable_words and mirror.audio_available
                              and not view.microphone_muted and phase == InputPhase.IDLE)
        if not configured.get("wakeWord"):
            wake = _configured(False)
        elif suppressed.get("wakeWord"):
            wake = Indicator("Pausiert", wake_detail, Tone.WARNING)
        elif not useable_words:
            wake = Indicator("Nicht verfügbar", wake_detail, Tone.WARNING)
        elif wake_available:
            wake = Indicator("Aktiv", wake_detail, Tone.SUCCESS)
        else:
            wake = Indicator("Nicht bereit", wake_detail)

        if phase == InputPhase.IDLE:
            dictation = Indicator("Leerlauf", IDLE_TEXT[manual_available, wake_available],
                                  Tone.SUCCESS if manual_available or wake_available else Tone.NEUTRAL)
        else:
            dictation = PHASES[phase]
    else:
        dictation = Indicator("Nicht bereit", "Diktatstatus wird nach Sitzungsfreigabe angezeigt.")

    transport = TRANSPORT.get(view.transport, Indicator("Nicht bestätigt"))
    problem = REASONS.get(view.reason) if view.transport in ("backoff", "blocked") else None
    if view.transport == "blocked" and problem is None:
        problem = "Der Verbindungsaufbau konnte nicht abgeschlossen werden."
    if view.recovery_required and view.transport in ("closed", "blocked"):
        transport = TRANSPORT["blocked"]
        problem = "Der bisherige Server konnte nach dem Wechsel nicht wiederhergestellt werden."
    if (ready and problem is None and feedback is not None
            and (feedback.generation, feedback.session_id) == (view.generation, view.session_id)):
        problem = next((text for code, text in DIAGNOSTICS.items() if code in feedback.diagnostics), None)

    return OverviewState(transport, admission, view.endpoint, dictation, pending, microphone, manual, wake,
                         _model(models.final, models) if models else Indicator(
                             "Nicht bestätigt" if admitted else "Nicht verfügbar"),
                         _model(models.realtime, models) if models else Indicator(
                             "Nicht bestätigt" if admitted else "Nicht verfügbar"),
                         client.identity, identity, problem)
