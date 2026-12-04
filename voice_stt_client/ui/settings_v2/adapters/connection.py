"""Server connection (AP-04A): ServerConnectionEditor + explicit test/apply.

``target`` shows the configured endpoint (``AppConfig.server.url``). Editing
never changes anything; only the explicit DSW actions do:

* ``test``  -> ``V2CoreBridge.test_server_candidate`` (non-destructive);
* ``apply`` -> ``V2CoreBridge.switch_server`` with the current ApplyContext
  and, if a dictation or result drain is open, an explicit user decision.

A successful switch changes the server origin: the page then rebuilds the
settings lease and sends ``ContextChanged`` to the server-bound adapters.
Unclear outcomes are reported as unknown (the session reads back).
"""
from __future__ import annotations

from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from dynamic_settings_widget import ActionResult, AdapterDescription, KeyMeta, WriteStatus
from dynamic_settings_widget.widgets import ConnectionInputError, compose_url

from voice_stt_client.core.protocol_v2 import WEBSOCKET_PATH
from voice_stt_client.core.settings_integration.coordinator import OutcomeUnclear
from voice_stt_client.core.settings_integration.outcomes import message

from ...connection_presentation import issue_details
from ..catalog import split_server_url
from .base import PageAdapter, chain, rejected

SCHEMES = ("wss", "ws")
PROBE_TEXT = {
    "ready": "Server erreichbar und kompatibel (V2-Anmeldung bestätigt). Noch nichts gewechselt.",
    "invalid_candidate": "Ungültige Serveradresse.",
    "unreachable": "Server nicht erreichbar.",
    "not_live": "Server antwortet, ist aber nicht betriebsbereit (live).",
    "not_ready": "Server ist noch nicht bereit.",
    "protocol_incompatible": "Server spricht ein inkompatibles Protokoll.",
    "session_rejected": "Server lehnt die Sitzung ab (V2-Anmeldung verweigert).",
    "session_limit": "Server hat keine freie Sitzung (Limit erreicht); die bestehende Verbindung bleibt aktiv.",
    "metadata_invalid": "Servermetadaten sind ungültig.",
    "profile_repair_required": "Profilwerte wären auf diesem Server nicht gültig; erst korrigieren.",
    "core_unavailable": "Client-Kern nicht verfügbar.",
    "cancelled": "Test abgebrochen.",
}
# AP-FINAL-CONNECTION-R03 (WP1): the concrete reason an address is refused
# before any network access (safe codes from normalize_server_candidate).
CANDIDATE_TEXT = {
    "tls_required": "Ungültige Serveradresse: außerhalb dieses Rechners ist wss:// (TLS) erforderlich.",
    "invalid_scheme": "Ungültige Serveradresse: nur ws:// (lokal) oder wss:// sind erlaubt.",
    "invalid_port": "Ungültige Serveradresse: Port ungültig.",
    "invalid_host": "Ungültige Serveradresse: Hostname ungültig.",
    "credentials_forbidden": "Ungültige Serveradresse: Zugangsdaten in der Adresse sind nicht erlaubt.",
    "query_or_fragment_forbidden": "Ungültige Serveradresse: Parameter oder Fragmente sind nicht erlaubt.",
    "unsupported_route": "Ungültiger Endpunkt: nur /ws/v2 wird unterstützt.",
    "legacy_endpoint_not_supported": "V1-Endpunkt /ws/transcribe wird von diesem Client nicht unterstützt.",
}


def candidate_text(result, default: str) -> str:
    if getattr(result, "status", None) == "invalid_candidate":
        return CANDIDATE_TEXT.get(getattr(result, "error", None), default)
    return default


SWITCH_TEXT = {
    "switched": "Server gewechselt und gespeichert.",
    "same_server": "Gleicher Server – Verbindung neu aufgebaut.",
    "invalid_candidate": "Ungültige Serveradresse; nichts geändert.",
    "candidate_rejected": "Server abgelehnt (Test fehlgeschlagen); nichts geändert.",
    "profile_repair_required": "Profilwerte wären auf diesem Server nicht gültig; nichts geändert.",
    "apply_context_changed": message("apply_context_changed"),
    "activation_choice_required": message("activation_choice_required"),
    "drain_choice_required": message("drain_choice_required"),
    "drain_pending_retry": "Ergebnisse stehen noch aus; nichts gewechselt. Später erneut übernehmen.",
    "activation_close_rejected": message("activation_close_rejected"),
    "deferred": message("deferred"),
    "settings_busy": message("settings_busy"),
    "server_switch_in_progress": message("server_switch_in_progress"),
    "invalid_choice": "Ungültige Entscheidung; nichts geändert.",
    "rolled_back": "Wechsel fehlgeschlagen und zurückgerollt; der bisherige Server bleibt aktiv.",
    "core_unavailable": message("core_unavailable"),
}
# End states whose effect cannot be stated safely without reading back.
UNCLEAR_SWITCH = {"rollback_failed", "cancelled", "outcome_unknown"}


def candidate_url(value: Any) -> tuple[str, str]:
    """(base_url, route) from the editor value, or ValueError (no request)."""
    if (not isinstance(value, dict) or set(value) != {"address", "endpoint"}
            or not all(isinstance(part, str) for part in value.values())):
        raise ValueError("Bitte eine gültige Serveradresse und einen Endpunkt eingeben.")
    if value["endpoint"] != WEBSOCKET_PATH:
        raise ValueError(f"Dieser Client unterstützt nur den Endpunkt {WEBSOCKET_PATH}.")
    try:
        url = compose_url(value["address"], value["endpoint"], schemes=SCHEMES, default_scheme="wss")
    except ConnectionInputError as error:
        raise ValueError(str(error)) from None
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}", parts.path


SOURCE_TEXT = {
    "default": "interne Standardadresse",
    "packaged": "mitgelieferte Konfiguration",
    "persistent": "gespeicherte Benutzereinstellung",
    "user": "ausdrückliche Benutzeränderung (gespeichert)",
    "env": "Umgebungsvariable VOICESTT_CLIENT_CONFIG (nur diese Laufzeit)",
    "cli": "Kommandozeile (nur diese Laufzeit)",
}


def config_source_text(config) -> str:
    """Where the effective address comes from, and what is stored (no secrets)."""
    try:
        source = config.setting_source("server", "url")
    except Exception:
        source = "default"
    parts = [f"Adresse aus: {SOURCE_TEXT.get(source, source)}"]
    layers = getattr(config, "layers", None)
    if layers is not None and source in ("env", "cli"):
        stored = layers.value_in("persistent", ("server", "url"))
        parts.append(f"gespeichert bleibt: {stored}" if stored else "keine Adresse gespeichert")
    path = getattr(config, "_config_source_path", None)
    if path:
        parts.append(f"Konfigurationsdatei: {path}")
    parts.append("Connection Fallback: " + ("ein" if config.server.connection_fallback else "aus"))
    return " · ".join(parts)


class ConnectionAdapter(PageAdapter):
    def __init__(self, coordinator, host, *, decide: Callable, on_switched: Optional[Callable[[Any], None]] = None):
        super().__init__("connection", coordinator)
        self.host = host
        self._runtime_context = None
        self.decide = decide
        self.on_switched = on_switched

    def runtime_context_changed(self, context):
        with self.lock:
            self._runtime_context = context

    def refresh(self, config, *, emit: bool = True) -> None:
        self.publish([self.make_report("target", effective=split_server_url(config.server.url)),
                      self.make_report("source", effective=config_source_text(config))], emit=emit)

    def describe(self):
        return AdapterDescription(keys={"target": KeyMeta("connection", writable=True),
                                        "source": KeyMeta("string", writable=False)}, complete=True)

    def write(self, changes):
        # Only the explicit actions change the connection.
        return rejected(changes, "Verbindung wird nur über „Übernehmen“ gewechselt.", WriteStatus.REJECTED)

    def invoke(self, action, params):
        if action not in ("test", "apply"):
            return super().invoke(action, params)
        # The editor's Test action carries the candidate directly. Its URL
        # caption is redundant. Explicit Apply carries the submitted value.
        value = params.get("value")
        if action == "test":
            value = ({key: params[key] for key in ("address", "endpoint")}
                     if set(params) == {"address", "endpoint", "url"} else None)
        try:
            base, route = candidate_url(value)
        except ValueError as error:
            return ActionResult(False, str(error) or "Ungültige Serveradresse.")
        with self.lock:
            expected = self._runtime_context

        def start(completion):
            if action == "test":
                self._start_test(completion, base, route)
            elif expected != self._runtime_context:
                completion.resolve(ActionResult(False, message("apply_context_changed")))
            else:
                self._start_switch(completion, base, route)

        future = self.coordinator.submit(f"connection.{action}", start)
        return chain(future, lambda result: result)

    # -- GUI thread (jobs) ---------------------------------------------------------------
    def _start_test(self, completion, base: str, route: str) -> None:
        def done(result) -> None:
            status = getattr(result, "status", "core_unavailable")
            text = candidate_text(result, PROBE_TEXT.get(status, "Test fehlgeschlagen."))
            diagnosis = getattr(result, "diagnosis", None)
            if diagnosis is not None:
                text = issue_details(diagnosis)
            repairs = getattr(result, "repairs", ())
            if repairs:
                text += " Nicht übertragbar: " + ", ".join(str(r) for r in repairs)
            completion.resolve(ActionResult(bool(getattr(result, "success", False)), text))

        if not self.host.test_server_candidate(base, route, done):
            completion.resolve(ActionResult(False, message("core_unavailable")))

    def _start_switch(self, completion, base: str, route: str) -> None:
        context = self.host.server_switch_context()
        if context is None:
            completion.resolve(ActionResult(False, message("not_connected")))
            return

        def run(plan) -> None:
            if not completion.active:
                return
            if plan is None:
                completion.resolve(ActionResult(False, message("decision_cancelled")))
                return
            choice, drain = plan

            def done(result) -> None:
                status = getattr(result, "status", "core_unavailable")
                if status in UNCLEAR_SWITCH:
                    completion.fail(OutcomeUnclear("connection_changed"))
                    return
                success = bool(getattr(result, "success", False))
                if success:
                    self.refresh(self.host.current_config())
                    if self.on_switched is not None:
                        self.on_switched(result)
                completion.resolve(ActionResult(success, candidate_text(
                    result, SWITCH_TEXT.get(status, "Wechsel nicht durchgeführt."))))

            if not self.host.switch_server(base, route, context=context, choice=choice, drain_choice=drain, done=done):
                completion.resolve(ActionResult(False, message("core_unavailable")))

        if context.activation_id or context.drain_ids:
            self.decide(context, run)
        else:
            run((None, None))
