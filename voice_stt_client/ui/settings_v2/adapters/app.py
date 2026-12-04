"""Application actions of the page that run through host ports.

Each action is one coordinator job (GUI thread) and reports the actual
outcome of the host operation; nothing is simulated.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from dynamic_settings_widget import ActionResult

from voice_stt_client.core.settings_integration.host_port import MicrophoneTestOutcome
from voice_stt_client.core.settings_integration.outcomes import message
from voice_stt_client.core.settings_integration.values import from_audio_choice

from .base import PageAdapter, chain


class AppActionsAdapter(PageAdapter):
    ACTIONS = ("reload", "reconnect_server", "history_clear", "microphone_test", "led_reconnect",
               "clear_diagnostics")

    def __init__(self, coordinator, host, lease, *, on_history_changed: Optional[Callable[[], None]] = None):
        super().__init__("app", coordinator)
        self.host, self.lease = host, lease
        self.on_history_changed = on_history_changed

    def invoke(self, action, params):
        if action not in self.ACTIONS:
            return super().invoke(action, params)
        if action == "reload":
            return chain(self.lease.request("load", name="app.reload"),
                         lambda reply: ActionResult(reply.error is None, "Serverwerte neu geladen." if reply.error is None
                                                    else message(reply.error)))
        start = getattr(self, "_start_" + action)
        future = self.coordinator.submit(f"app.{action}", lambda completion: start(completion, dict(params)))
        return chain(future, lambda result: result)

    # -- GUI thread (jobs) -----------------------------------------------------------------
    def _start_reconnect_server(self, completion, params) -> None:
        def done(result):
            code = getattr(result, "status", "settings_operation_failed")
            success = bool(getattr(result, "success", False))
            completion.resolve(ActionResult(success, "Vorherige Verbindung beendet; neuer Verbindungsaufbau läuft."
                                            if success else message(code)))

        if not self.host.reconnect_server(done):
            completion.resolve(ActionResult(False, message("core_unavailable")))

    def _start_history_clear(self, completion, params) -> None:
        def done(count):
            if count is not None and self.on_history_changed is not None:
                self.on_history_changed()
            text = "Verlaufslöschung konnte nicht bestätigt werden." if count is None else f"{count} Einträge gelöscht."
            completion.resolve(ActionResult(count is not None, text))

        if not self.host.clear_history(done):
            completion.resolve(ActionResult(False, message("core_unavailable")))

    def _start_microphone_test(self, completion, params) -> None:
        try:
            device = from_audio_choice(params.get("device"))
            rate = int(params.get("sample_rate"))
        except (TypeError, ValueError):
            completion.resolve(ActionResult(False, "Gerät oder Samplerate ungültig."))
            return

        def done(outcome: MicrophoneTestOutcome) -> None:
            completion.resolve(ActionResult(outcome.ok, outcome.message))

        if not self.host.microphone_test(device, rate, done):
            completion.resolve(ActionResult(False, "Mikrofontest nicht verfügbar."))

    def _start_led_reconnect(self, completion, params) -> None:
        ok = self.host.reconnect_led_device()
        completion.resolve(ActionResult(ok, "LED-Ausgabe neu initialisiert." if ok else "LED-Ausgabe konnte nicht neu initialisiert werden."))

    def _start_clear_diagnostics(self, completion, params) -> None:
        if not self.host.clear_diagnostics(lambda ok, text: completion.resolve(ActionResult(ok, text))):
            completion.resolve(ActionResult(False, "Diagnosehistorie nicht verfügbar."))


def history_job(coordinator, name: str, call: Callable[[], Any]):
    """Small helper for the history element: one GUI job around a host call."""
    return coordinator.submit(name, lambda completion: completion.resolve(call()))
