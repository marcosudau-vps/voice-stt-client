"""Client error codes -> honest write outcomes and safe German messages.

Every code below is a *safe* machine-readable code of the existing services
(SettingsError, CredentialError, CommandFailure, ServerSwitchResult). The
mapping never invents success: only an explicit readback may turn a failure
into PENDING, and an unclear outcome is UNKNOWN (the session then rereads).
No text here contains a value, URL, key or exception string.
"""
from __future__ import annotations

from enum import StrEnum


class Outcome(StrEnum):
    APPLIED = "applied"
    PENDING = "pending"
    REJECTED = "rejected"
    DENIED = "denied"
    CONFLICT = "conflict"
    FAILED = "failed"      # certainly not executed
    UNKNOWN = "unknown"    # outcome unclear -> readback


# Failures that happen before any mutation (validation / precondition).
_REJECTED = {
    "invalid_profile", "duplicate_control_hotkey", "profile_repair_required", "unsupported_profile_repair",
    "profile_repair_value_required", "catalog_unavailable", "not_individually_startable",
    "read_only_runtime_authority", "wrong_scope", "unknown_key", "invalid_type", "out_of_range",
    "value_not_allowed", "too_few_items", "cross_field_conflict", "wake_selection_required",
    "wake_selection_not_canonical", "wake_selection_unavailable", "wake_selection_no_common_backend",
    "wake_word_selection_not_allowed", "invalid_batch", "unsupported_operation",
    "invalid_wake_backend", "server_settings_rejected", "session_settings_rejected",
    "activation_choice_required", "drain_choice_required", "invalid_choice", "trigger_required",
    "hotkey_registration_failed", "profile_persistence_failed", "profile_persistence_required",
    "settings_metadata_required", "empty_settings_patch", "invalid_seconds", "invalid_value",
    "decision_cancelled", "v2_settings_required", "local_apply_failed", "unsupported_key",
    "activation_close_rejected", "deferred", "invalid_config_request", "native_batch_unsupported",
    # AP-FINAL-DELIVERY engine/model facet: refused before or by the server, unchanged.
    "model_not_in_catalog", "model_unavailable", "model_shared_required", "kroko_single_identity",
    "models_switch_rejected", "models_lifecycle_rejected", "models_lifecycle_busy", "models_unload_busy",
    "models_already_loaded", "models_already_unloaded",
}
_DENIED = {"admin_unauthorized", "admin_disabled", "admin_check_required", "admin_key_required",
           "admin_required", "admin_connection_required", "admin_state_unconfirmed", "admin_key_invalid",
           "admin_key_not_allowed", "public_undo_scope_unconfirmed", "config_read_only"}
_CONFLICT = {"settings_revision_conflict", "apply_context_changed", "stale_revision", "models_changed_concurrently",
             "persistent_config_changed"}
_FAILED = {"dialog_closed", "core_unavailable", "settings_busy", "server_switch_in_progress",
           "server_origin_changed", "http_unavailable", "http_timeout", "http_worker_busy",
           "credential_store_unavailable", "lease_unavailable", "coordinator_closed", "not_connected",
           "models_read_failed", "models_reconcile_required", "local_apply_unavailable"}
_UNKNOWN = {"http_outcome_unknown", "server_patch_not_confirmed", "settings_not_confirmed",
            "settings_operation_failed", "connection_changed", "server_persistence_failed",
            "settings_snapshot_timeout", "timeout", "invalid_server_patch_response", "outcome_unknown",
            "models_outcome_unknown", "models_switch_failed", "models_lifecycle_failed", "models_load_failed",
            "models_unload_failed", "models_not_confirmed", "models_readback_required", "invalid_models_response"}

MESSAGES = {
    "admin_key_required": "Bitte einen Admin-Key eingeben oder den gespeicherten Key laden.",
    "admin_unauthorized": "Der Admin-Key fehlt oder ist falsch (401).",
    "admin_disabled": "Remoteverwaltung ist auf diesem Server deaktiviert (403).",
    "admin_check_required": "Admin-Freigabe fehlt oder ist abgelaufen. Key erneut prüfen.",
    "settings_revision_conflict": "Die Serverrevision wurde geändert (409). Neu laden und bewusst erneut anwenden.",
    "stale_revision": "Der Wert wurde inzwischen geändert. Neu laden und bewusst erneut anwenden.",
    "server_settings_rejected": "Der Server hat die Werte abgelehnt (422). Keine Teiländerung.",
    "server_persistence_failed": "Der Server konnte die Änderung nicht speichern (500). Serverwerte werden neu gelesen.",
    "credential_store_unavailable": "Windows-Anmeldeinformationsverwaltung nicht verfügbar. Key bleibt höchstens im Prozessspeicher; kein Klartextfallback.",
    "http_outcome_unknown": "Die Antwort fehlt. Der Ausgang ist unklar; Werte werden neu gelesen.",
    "config_outcome_unknown": "Die Config-Antwort fehlt. Der Ausgang ist unklar. Werte vor erneutem Anwenden prüfen.",
    "settings_readback_unconfirmed": "Die Änderung wurde gesendet. Der Rücklesestand konnte nicht bestätigt werden.",
    "admin_state_unconfirmed": "Die Admin-Abmeldung wurde nicht bestätigt. Admin-Zugriffe bleiben gesperrt.",
    "admin_key_not_allowed": "Für einen öffentlichen Aufruf ist kein Admin-Key zulässig.",
    "public_undo_scope_unconfirmed": "Die letzte Transaktion ist nicht vollständig als eigene Session-Änderung bestätigt.",
    "native_batch_unsupported": "Diese lokalen Änderungen benötigen eigene Übernahmen.",
    "persistent_config_changed": "Die Konfigurationsdatei wurde inzwischen geändert. Werte neu laden.",
    "config_read_only": "Die lokale Konfiguration ist schreibgeschützt.",
    "local_apply_unavailable": "Der lokale Übernahmepfad ist momentan nicht verfügbar.",
    "admin_connection_required": "Für die Admin-Freigabe ist eine betriebsbereite Verbindung erforderlich.",
    "apply_context_changed": "Diktat oder Verbindung hat sich geändert. Erneut prüfen und entscheiden.",
    "connection_changed": "Die Verbindung wurde während der Anfrage geändert. Werte werden neu gelesen.",
    "server_origin_changed": "Der Server wurde gewechselt. Werte und Rechte werden für den neuen Server neu geladen.",
    "drain_pending_retry": "Profil gespeichert. Ergebnisse stehen noch aus; die neue Verbindung folgt erst nach erneutem Anwenden.",
    "profile_persistence_failed": "Lokale Einstellungen konnten nicht gespeichert werden. Nichts übernommen.",
    "profile_persistence_required": "Die Anwendung hat die lokale Profilverwaltung nicht angeschlossen.",
    "catalog_unavailable": "Wake-Word-Katalog fehlt oder ist veraltet. Neu laden.",
    "profile_repair_required": "Das migrierte Profil benötigt eine bestätigte Korrektur. Offene Werte prüfen und Korrektur bestätigen.",
    "duplicate_control_hotkey": "Eine Tastenkombination ist mehrfach belegt. Bitte unterschiedliche Hotkeys wählen.",
    "hotkey_registration_failed": "Der Hotkey konnte nicht registriert werden; die bisherigen Hotkeys bleiben aktiv.",
    "cross_field_conflict": "Vorwarnung muss kleiner sein als beide Watchdog-Zeiten (gemeinsamer Kandidat).",
    "out_of_range": "Wert außerhalb der vom Server gemeldeten Grenzen.",
    "invalid_type": "Ungültiger Werttyp.",
    "value_not_allowed": "Wert ist nicht zulässig.",
    "invalid_seconds": "Zeitwert muss exakt in Millisekunden darstellbar sein (höchstens drei Nachkommastellen).",
    "not_individually_startable": "Nur über den Admin-Serverdefault änderbar.",
    "read_only_runtime_authority": "Laufzeitpausen werden über die Hotkeys gesteuert, nicht hier gespeichert.",
    "trigger_required": "Mindestens eine Triggerquelle (manuell oder Wake Word) muss aktiv bleiben.",
    "wake_selection_required": "Mit aktivem Wake Word muss mindestens ein Wake Word gewählt sein.",
    "wake_word_selection_not_allowed": "Eine neue Wake-Auswahl benötigt einen aktivierten Wake-Trigger.",
    "wake_selection_unavailable": "Ein gewähltes Wake Word ist derzeit nicht verfügbar. Bitte abwählen.",
    "wake_selection_not_canonical": "Ein gewähltes Wake Word fehlt im Serverkatalog. Bitte abwählen.",
    "wake_selection_no_common_backend": "Die gewählten Wake Words haben kein gemeinsames Backend.",
    "activation_choice_required": "Ein offenes Diktat erfordert eine ausdrückliche Entscheidung.",
    "drain_choice_required": "Ausstehende Ergebnisse erfordern eine ausdrückliche Entscheidung.",
    "decision_cancelled": "Nicht übernommen – keine Entscheidung getroffen.",
    "activation_close_rejected": "Das offene Diktat konnte nicht wie gewählt beendet werden. Nichts verbunden.",
    "settings_busy": "Eine andere Einstellungsänderung läuft noch. Bitte erneut versuchen.",
    "server_switch_in_progress": "Ein Serverwechsel läuft. Bitte danach erneut versuchen.",
    "core_unavailable": "Der Client-Kern ist nicht verfügbar.",
    "applied_led_restart_failed": "Gespeichert. Die LED-Ausgabe konnte nicht neu initialisiert werden.",
    "outcome_unknown": "Der Ausgang konnte nicht bestätigt werden. Einstellungen vor einer erneuten Änderung prüfen.",
    "apply_choice_required": "Ein Diktat oder dessen Ergebnis steht noch aus. Verbindung anschließend erneut herstellen.",
    "dialog_closed": "Die Einstellungssitzung wurde beendet.",
    "lease_unavailable": "Keine Einstellungssitzung verfügbar (Kern nicht bereit).",
    "coordinator_closed": "Die Einstellungsseite wurde geschlossen; nichts übermittelt.",
    "timeout": "Zeitüberschreitung – der Ausgang ist unklar; Werte werden neu gelesen.",
    "settings_operation_failed": "Unerwarteter Fehler; der Ausgang ist unklar. Werte werden neu gelesen.",
    "server_patch_not_confirmed": "Die Serveränderung wurde nicht bestätigt. Werte werden neu gelesen.",
    "settings_not_confirmed": "Die Sessionänderung wurde nicht bestätigt. Werte werden neu gelesen.",
    "settings_snapshot_timeout": "Der Server hat den neuen Stand nicht rechtzeitig bestätigt.",
    "local_apply_failed": "Lokale Einstellungen konnten nicht übernommen werden; der vorherige Stand bleibt aktiv.",
    "v2_settings_required": "Diese Änderung gehört zu Profil/Server und wird dort übernommen.",
    "not_connected": "Keine betriebsbereite Verbindung.",
    "unsupported_key": "Dieser Wert ist im Client nicht unterstützt (fail closed).",
    "http_unavailable": "Server nicht erreichbar; nichts geändert.",
    "http_timeout": "Server antwortet nicht; nichts geändert.",
    "deferred": "Vorgemerkt – nichts geändert.",
    "model_not_in_catalog": "Das gewählte Modell fehlt im aktuellen Serverkatalog. Modellstatus neu lesen.",
    "model_unavailable": "Das gewählte Modell ist auf dem Server derzeit nicht verfügbar (Validierung/Lizenz). Nichts geändert.",
    "model_shared_required": "Final und Realtime sind identisch – dafür „Realtime nutzt das Hauptmodell“ aktivieren.",
    "kroko_single_identity": "Kroko erlaubt nur ein gemeinsames Modell für Final und Realtime (Hauptmodell teilen).",
    "models_switch_rejected": "Der Server hat den Modellwechsel abgelehnt (400). Nichts geändert.",
    "models_lifecycle_rejected": "Der Server hat die Lifecycle-Einstellung abgelehnt (400). Nichts geändert.",
    "models_lifecycle_busy": "Modelle werden gerade geladen oder entladen. Später erneut versuchen.",
    "models_unload_busy": "Entladen abgelehnt (409): Audio ist aktiv oder Transkriptionen laufen. Nichts geändert.",
    "models_already_loaded": "Die Modelle sind bereits geladen.",
    "models_already_unloaded": "Die Modelle sind bereits entladen; sie werden bei Bedarf geladen.",
    "models_changed_concurrently": "Die serverweite Modellkonfiguration wurde inzwischen geändert. Neu gelesen – bitte bewusst erneut entscheiden.",
    "models_read_failed": "Der Modellstatus konnte nicht gelesen werden. Nichts geändert.",
    "models_reconcile_required": "Ein früherer Modellvorgang ist unbestätigt. Erst „Modellstatus neu lesen“, dann erneut entscheiden.",
    "models_outcome_unknown": "Keine Antwort vom Server. Der Ausgang ist unklar; vor weiteren Aktionen Modellstatus neu lesen.",
    "models_switch_failed": "Der Modellwechsel ist auf dem Server fehlgeschlagen. Ausgang unklar; Modellstatus neu lesen.",
    "models_lifecycle_failed": "Die Lifecycle-Änderung ist fehlgeschlagen. Ausgang unklar; Modellstatus neu lesen.",
    "models_load_failed": "Das Laden ist fehlgeschlagen. Ausgang unklar; Modellstatus neu lesen.",
    "models_unload_failed": "Das Entladen ist fehlgeschlagen. Ausgang unklar; Modellstatus neu lesen.",
    "models_not_confirmed": "Der Server hat den gewünschten Stand nicht bestätigt. Vor weiteren Aktionen Modellstatus neu lesen.",
    "models_readback_required": "Die Änderung wurde gesendet, aber nicht zurückgelesen. Vor weiteren Aktionen Modellstatus neu lesen.",
    "invalid_models_response": "Unerwartete Modellantwort des Servers (fail closed). Nichts übernommen.",
    "empty_settings_patch": "Keine Änderung gegenüber dem Serverstand.",
}


def classify(code: str | None) -> Outcome:
    if code in _DENIED:
        return Outcome.DENIED
    if code in _CONFLICT:
        return Outcome.CONFLICT
    if code in _FAILED:
        return Outcome.FAILED
    if code in _REJECTED:
        return Outcome.REJECTED
    if code == "drain_pending_retry":
        return Outcome.PENDING
    return Outcome.UNKNOWN


def message(code: str | None, fallback: str = "Einstellung konnte nicht übernommen werden.") -> str:
    if not code:
        return fallback
    text = MESSAGES.get(code)
    if text is not None:
        return text
    # Only codes from client services reach here; they are identifier-like.
    safe = code if code.replace("_", "").isalnum() and len(code) <= 64 else "unbekannt"
    return f"{fallback} ({safe})"
