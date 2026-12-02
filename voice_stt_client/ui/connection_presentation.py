"""Shared German desktop presentation for the published V2 connection status."""
from voice_stt_client.core.protocol_v2 import PROTOCOL_VERSION
from voice_stt_client.core.v2_transport import RetryActivity

from .overview_state import Indicator, Tone


ISSUES = {
    "network_lost": "Verbindung unterbrochen",
    # AP-FINAL-CONNECTION-R03 (WP1): network classes while connecting.
    "dns_resolution_failed": "Servername nicht auflösbar (DNS)",
    "connection_refused": "Verbindung abgelehnt",
    "network_unreachable": "Netzwerk nicht erreichbar",
    "host_unreachable": "Server nicht erreichbar",
    "connection_reset": "Verbindung vom Gegenüber zurückgesetzt",
    "tls_handshake_failed": "TLS-Verbindungsaufbau fehlgeschlagen",
    "config_persistence_failed": "Einstellungen konnten nicht gespeichert werden",
    "server_profile_failed": "Serverprofil konnte nicht gespeichert werden",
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

# Status-specific titles: a 502 is a gateway problem, never a protocol (V1) one.
HTTP_TITLES = {
    401: "Anmeldung erforderlich (HTTP 401)",
    403: "Zugriff verweigert (HTTP 403)",
    404: "V2-Route nicht gefunden (HTTP 404)",
    405: "Methode an der V2-Route nicht erlaubt (HTTP 405)",
    408: "Zeitlimit der Anfrage (HTTP 408)",
    429: "Zu viele Anfragen (HTTP 429)",
    500: "Interner Serverfehler (HTTP 500)",
    502: "Gateway-Fehler (HTTP 502)",
    503: "Dienst nicht verfügbar (HTTP 503)",
    504: "Gateway-Zeitüberschreitung (HTTP 504)",
}
HTTP_EXPLANATIONS = {
    401: "Der Server oder ein vorgeschalteter Proxy verlangt eine Anmeldung.",
    403: "Der Server oder ein vorgeschalteter Proxy verweigert den Zugriff.",
    404: "Unter dieser Adresse gibt es keine V2-Schnittstelle (Route oder Proxy-Konfiguration prüfen).",
    405: "Die Route existiert, akzeptiert diese Anfrage aber nicht (Proxy-Konfiguration prüfen).",
    429: "Der Server begrenzt die Anfragen; der Client wartet länger.",
    500: "Der Server meldet einen internen Fehler.",
    502: "Der vorgeschaltete Proxy erhält vom V2-Server keine gültige Antwort. "
         "Das ist kein Protokollkonflikt; der V2-Server ist nicht erreichbar oder nicht gestartet.",
    503: "Der Server ist vorübergehend nicht verfügbar (Wartung oder Überlast).",
    504: "Der vorgeschaltete Proxy hat zu lange auf den V2-Server gewartet.",
}
CLOSE_TITLES = {
    1006: "Verbindung ohne Abschluss getrennt (WebSocket 1006)",
    1011: "Server meldet internen Fehler (WebSocket 1011)",
    1013: "Server ausgelastet (WebSocket 1013)",
    4400: "Sitzungsanfrage ungültig (WebSocket 4400)",
    4406: "Protokoll inkompatibel (WebSocket 4406)",
    4408: "Zeitlimit bei der Sitzungsanfrage (WebSocket 4408)",
    4409: "Sitzung abgelehnt (WebSocket 4409)",
}
CLOSE_EXPLANATIONS = {
    1006: "Die Verbindung wurde ohne WebSocket-Abschluss beendet (Netzwerk, Proxy oder Serverneustart).",
}
CHECKS = {
    "endpoint": "Serveradresse",
    "metadata": "HTTP-Prüfung der Servermetadaten",
    "profile": "Sitzungsprofil",
    "upgrade": "WebSocket-Verbindungsaufbau",
    "hello": "Sitzungsanfrage (Hello)",
    "bootstrap": "Sitzungseinrichtung",
    "stream": "Laufende Verbindung",
    "core": "Client-Kern",
}
NETWORK_EXPLANATIONS = {
    "dns_resolution_failed": "Der Servername konnte nicht in eine Adresse aufgelöst werden (DNS, Tippfehler, offline).",
    "connection_refused": "Der Server ist erreichbar, aber auf diesem Port nimmt niemand Verbindungen an.",
    "network_unreachable": "Es gibt keine Netzwerkverbindung zu diesem Ziel.",
    "host_unreachable": "Der Server ist im Netzwerk nicht erreichbar.",
    "connection_reset": "Die Verbindung wurde von der Gegenseite oder einem Proxy zurückgesetzt.",
    "connection_timeout": "Der Server hat nicht rechtzeitig geantwortet.",
    "tls_verification_failed": "Das Serverzertifikat ist nicht vertrauenswürdig oder passt nicht zur Adresse.",
    "tls_handshake_failed": "Die verschlüsselte Verbindung konnte nicht aufgebaut werden.",
    "protocol_incompatible": "Client und Server haben keine gemeinsame Protokollversion.",
    "session_limit_reached": "Der Server hat keine weitere Sitzung frei.",
    "session_rejected": "Der Server hat die angeforderte Sitzung abgelehnt.",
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


def issue_title(issue, default="Verbindungsproblem"):
    """One title for overview, settings status, tray and test dialog."""
    if issue.http_status in HTTP_TITLES and issue.code in (
            "http_temporarily_unavailable", "v2_route_unavailable", "http_access_denied", "unexpected_http_response"):
        return HTTP_TITLES[issue.http_status]
    if issue.code in ISSUES:
        return ISSUES[issue.code]
    if issue.close_code in CLOSE_TITLES:
        return CLOSE_TITLES[issue.close_code]
    return default


def issue_explanation(issue):
    if issue.http_status in HTTP_EXPLANATIONS:
        return HTTP_EXPLANATIONS[issue.http_status]
    if issue.code in NETWORK_EXPLANATIONS:
        return NETWORK_EXPLANATIONS[issue.code]
    if issue.close_code in CLOSE_EXPLANATIONS:
        return CLOSE_EXPLANATIONS[issue.close_code]
    return ""


def connection_indicator(view):
    if view is None:
        return Indicator("Client startet", tone=Tone.WARNING)
    issue = view.connection_issue
    if view.ready and issue is None:
        fallback = getattr(view, "fallback", None)
        if fallback and fallback.get("state") == "active" and fallback.get("active"):
            from voice_stt_client.core.connection_fallback import presentation_text
            return Indicator(presentation_text(fallback, True), tone=Tone.WARNING)
        return Indicator("Verbunden", tone=Tone.SUCCESS)
    if issue:
        title = issue_title(issue, "Verbindungsfehler" if view.connection_error else "Verbindung unterbrochen")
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
    parts = [issue_title(issue)]
    if issue.route:
        parts.append(issue.route)
    if issue.http_status is not None and f"HTTP {issue.http_status}" not in parts[0]:
        parts.append(f"HTTP {issue.http_status}")
    if issue.close_code is not None and f"WebSocket {issue.close_code}" not in parts[0]:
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
