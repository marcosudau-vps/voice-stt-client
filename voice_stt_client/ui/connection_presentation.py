"""Shared German desktop presentation for the published V2 connection status."""
from voice_stt_client.core.protocol_v2 import PROTOCOL_VERSION
from voice_stt_client.core.v2_transport import RetryActivity

from .overview_state import Indicator, Tone


ISSUES = {
    "network_lost": "Verbindung unterbrochen",
    "connection_timeout": "Zeitlimit beim Verbindungsaufbau",
    "hello_timeout": "Zeitlimit bei der Sitzungsanfrage",
    "http_temporarily_unavailable": "Server vorübergehend nicht verfügbar",
    "server_unavailable": "Server vorübergehend nicht verfügbar",
    "capacity_close": "Server ausgelastet",
    "session_limit_reached": "Sitzungslimit erreicht",
    "protocol_incompatible": "Protokoll inkompatibel",
    "v2_route_unavailable": "V2-Schnittstelle nicht verfügbar",
    "unexpected_http_response": "Unerwartete HTTP-Antwort",
    "invalid_websocket_handshake": "Ungültiger WebSocket-Handshake",
    "invalid_hello": "Sitzungsanfrage ungültig",
    "invalid_local_hello": "Sitzungsprofil ungültig",
    "invalid_server_protocol": "Ungültige Protokollnachricht",
    "session_rejected": "Sitzung abgelehnt",
    "invalid_metadata": "Ungültige Servermetadaten",
    "server_identity_changed": "Serveridentität stimmt nicht überein",
    "http_access_denied": "Serverzugriff verweigert",
    "redirect_forbidden": "Weiterleitung verweigert",
    "tls_verification_failed": "Serverzertifikat ungültig",
    "invalid_endpoint": "Serveradresse ungültig",
    "invalid_http_origin": "Serveradresse ungültig",
    "invalid_proxy": "Proxy-Konfiguration ungültig",
    "legacy_endpoint_requires_migration": "Serverroute ungültig",
    "tls_required": "Sichere Serveradresse erforderlich",
    "profile_repair_required": "Profil muss korrigiert werden",
    "profile_persistence_failed": "Profil konnte nicht gespeichert werden",
    "configuration_command_rejected": "Sitzungseinrichtung abgelehnt",
    "suppression_bootstrap_rejected": "Sitzungspausen abgelehnt",
    "bootstrap_settings_rejected": "Sitzungseinstellungen abgelehnt",
    "bootstrap_configuration_error": "Fehler bei der Sitzungseinrichtung",
    "bootstrap_outcome_unknown": "Sitzungseinrichtung unbestätigt",
    "core_failure": "Client-Kern ausgefallen",
    "bootstrap_service_required": "Sitzungseinrichtung fehlt",
    "endpoint_restore_failed": "Serverwechsel konnte nicht zurückrollen",
}

PHASES = {
    "closed": "Nicht verbunden",
    "connecting": "Verbindung wird aufgebaut",
    "accepting": "Sitzungsannahme läuft",
    "configuring": "Sitzung wird eingerichtet",
    "backoff": "Wiederverbindung läuft",
    "stopping": "Verbindung wird beendet",
    "ready": "Sitzung wird synchronisiert",
    "blocked": "Verbindungsfehler",
}

DETAILS = {
    "http_unavailable": "Server nicht erreichbar",
    "http_timeout": "Zeitlimit für die HTTP-Anfrage erreicht",
    "http_worker_busy": "Verbindungsprüfung ist ausgelastet",
    "http_tls_verification_failed": "TLS-Zertifikatsprüfung fehlgeschlagen",
    "no_common_protocol_version": "Keine gemeinsame Protokollversion",
    "invalid_requested_session": "Angeforderte Sitzungseinstellungen sind ungültig",
    "session_limit_reached": "Der Server hat keine weitere Sitzung frei",
    "activation_trigger_required": "Mindestens eine Triggerquelle aktivieren",
    "wake_word_selection_required": "Mindestens ein Wake Word auswählen",
    "wake_word_selection_not_allowed": "Wake-Word-Auswahl bei deaktiviertem Trigger",
    "wake_word_unavailable": "Angefordertes Wake Word ist nicht verfügbar",
    "activation_wake_word_unavailable": "Kein Wake-Word-Profil für die Auslösung verfügbar",
    "invalid_http_protocol": "Protokollversion fehlt oder ist ungültig",
    "invalid_http_json": "Antwort enthält kein gültiges JSON",
    "invalid_http_shape": "Antwort hat ein unerwartetes Format",
    "invalid_schema": "V2-Einstellungsschema ist ungültig",
    "incomplete_schema": "V2-Einstellungsschema ist unvollständig",
    "invalid_trigger_profile": "Trigger- oder Hotkey-Konfiguration ist ungültig",
    "migration_values_need_repair": "Profil enthält ungeklärte Werte aus einer früheren Version",
    "unreadable_profile": "Profilformat ist ungültig oder wird nicht unterstützt",
    "wake_selection_unavailable": "Wake-Word-Auswahl ist hier nicht verfügbar",
    "settings_revision_conflict": "Server meldet einen Konflikt der Einstellungsrevision",
    "session_settings_rejected": "Server hat die gewünschten Sitzungseinstellungen abgelehnt",
    "internal_error": "Server meldet einen internen Fehler beim Einrichten der Sitzung",
}


def connection_indicator(view):
    if view is None:
        return Indicator("Client startet", tone=Tone.WARNING)
    issue = view.connection_issue
    if view.ready and issue is None:
        return Indicator("Verbunden", tone=Tone.SUCCESS)
    if issue:
        title = ISSUES.get(issue.code, "Verbindungsfehler" if view.connection_error else "Verbindung unterbrochen")
        return Indicator(title, retry_text(view), Tone.ERROR if view.connection_error else Tone.WARNING)
    phase = "stopping" if view.closing else view.transport
    return Indicator(PHASES.get(phase, "Verbindung unbestätigt"),
                     tone=Tone.NEUTRAL if phase in ("closed", "stopping") else Tone.WARNING)


def retry_text(view, *, compact=False):
    status = view.connection
    if status is not None and status.retry == RetryActivity.WAITING:
        if compact or status.retry_delay is None:
            return "Wird erneut versucht"
        return f"Nächster Versuch nach {status.retry_delay:.1f} s"
    if status is not None and status.retry == RetryActivity.ATTEMPTING:
        return "Verbindungsversuch läuft"
    return ""


def connection_tooltip(view):
    title = connection_indicator(view).title
    parts = [f"Voice STT Client – {title}"]
    if view is not None:
        retry = retry_text(view, compact=True)
        if retry:
            parts.append(retry)
        if view.connection_issue and view.connection_issue.settings_action:
            parts.append("Einstellungen prüfen")
    # Every component is a bounded client-owned string (Win32 limit: 127 UTF-16 characters).
    return "\n".join(parts)


def issue_details(issue):
    parts = [ISSUES.get(issue.code, "Verbindungsproblem")]
    if issue.route:
        parts.append(issue.route)
    if issue.http_status is not None:
        parts.append(f"HTTP {issue.http_status}")
    if issue.close_code is not None:
        parts.append(f"WebSocket {issue.close_code}")
    if issue.code == "protocol_incompatible" or issue.server_protocols:
        reported = ", ".join(map(str, issue.server_protocols)) or "unbekannt"
        parts.append(f"Protokoll · Client {PROTOCOL_VERSION} · Server {reported}")
    identity = " · ".join(filter(None, (issue.server.version, issue.server.commit)))
    if identity:
        parts.append(f"Serverbuild {identity}")
    reasons = [DETAILS.get(part, part) for part in (issue.refusal_reason, issue.detail) if part]
    reasons.extend(f"{DETAILS.get(code, code)} ({field})" for field, code in issue.refusal_errors)
    if reasons:
        parts.append(", ".join(reasons))
    return " · ".join(parts)
