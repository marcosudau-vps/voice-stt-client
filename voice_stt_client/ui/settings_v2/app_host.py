"""``SettingsHostPort`` over the existing V2DesktopApplication / V2CoreBridge.

Only existing behaviour is used; no client file is modified. Where the
application has no public completion hook yet, the port observes the
existing signals (``command_completed``, ``history_received``,
``audio_devices_received``) with queued connections made *after* the
application's own slots, so the application has already adopted the result
when the page reads it. The missing hooks are documented as integration
diff proposals (evidence ``integration/hook_proposals.diff``):

* ``apply_settings_candidate(candidate, policies)`` as a public alias of the
  established ``_apply_settings`` on_apply callback plus the completion signal
  ``settings_apply_completed(success, config, status)`` (today: observed via
  ``command_completed('apply_runtime_config')``);
* the result signal ``diagnostics_history_cleared(str)`` for
  ``clear_diagnostics_history`` (today the text only goes to the legacy dialog).

The port detects these hooks: once the application provides them they are
used and the observation fallback is not connected.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import QObject, Qt, QTimer

from voice_stt_client.core.settings_integration.host_port import (
    HostCapabilities, LocalApplyOutcome, MicrophoneTestOutcome,
)

MIC_SECONDS = 3


class V2ApplicationHostPort(QObject):
    APPLY_HOOK, APPLY_SIGNAL, DIAGNOSTICS_SIGNAL = (
        "apply_settings_candidate", "settings_apply_completed", "diagnostics_history_cleared")

    def __init__(self, app, parent: QObject | None = None):
        super().__init__(parent)
        self.app = app
        self.bridge = app.bridge
        self._apply_done: Optional[Callable[[LocalApplyOutcome], None]] = None
        self._command_done: dict[str, list[Callable[[Any], None]]] = {}
        self._history_done: list[Callable] = []
        self._devices_done: list[Callable] = []
        self._diagnostics_done: list[Callable[[str], None]] = []
        queued = Qt.ConnectionType.QueuedConnection
        self.public_apply = callable(getattr(app, self.APPLY_HOOK, None)) and hasattr(app, self.APPLY_SIGNAL)
        self.diagnostics_signal = hasattr(app, self.DIAGNOSTICS_SIGNAL)
        if self.public_apply:
            getattr(app, self.APPLY_SIGNAL).connect(self._on_apply_completed, queued)
        if self.diagnostics_signal:
            getattr(app, self.DIAGNOSTICS_SIGNAL).connect(self._on_diagnostics_cleared, queued)
        missing = []
        if not self.public_apply:
            missing.append("public apply_settings_candidate + settings_apply_completed "
                           "(observed via command_completed)")
        if not self.diagnostics_signal:
            missing.append("diagnostics_history_cleared result signal")
        self.capabilities = HostCapabilities(diagnostics_status=self.diagnostics_signal, missing=tuple(missing))
        self.bridge.command_completed.connect(self._on_command_completed, queued)
        self.bridge.history_received.connect(self._on_history, queued)
        self.bridge.audio_devices_received.connect(self._on_devices, queued)

    # -- configuration -------------------------------------------------------------
    def current_config(self):
        return deepcopy(self.app.config)

    def apply_local(self, candidate, policies, done) -> bool:
        if self._apply_done is not None:
            self.app.last_apply_error = "Eine Änderung wird noch angewendet."
            return False
        if self.public_apply:
            started = getattr(self.app, self.APPLY_HOOK)(candidate, policies)
        else:
            # Established on_apply callback of the local settings dialog (until the hook exists).
            started = self.app._apply_settings(candidate, policies)
        if not started:
            return False
        self._apply_done = done
        return True

    def last_apply_error(self) -> str:
        return str(getattr(self.app, "last_apply_error", "") or "")

    def settings_bridge(self, parent=None):
        return self.bridge.settings_bridge(parent)

    # -- AP-04A ------------------------------------------------------------------------
    def server_switch_context(self):
        return self.bridge.server_switch_context()

    def test_server_candidate(self, base_url, route, done) -> bool:
        if not self.bridge.test_server_candidate(base_url, route):
            return False
        self._command_done.setdefault("test_server_candidate", []).append(done)
        return True

    def switch_server(self, base_url, route, *, context, choice, drain_choice, done) -> bool:
        if not self.bridge.switch_server(base_url, route, context=context, choice=choice, drain_choice=drain_choice):
            return False
        self._command_done.setdefault("switch_server", []).append(done)
        return True

    def reconnect_server(self, done) -> bool:
        if not self.bridge.reconnect_server():
            return False
        self._command_done.setdefault("reconnect_server", []).append(done)
        return True

    # -- devices / history / diagnostics ---------------------------------------------------
    def request_audio_devices(self, done) -> bool:
        if not self.bridge.request_audio_devices():
            return False
        self._devices_done.append(done)
        return True

    def microphone_test(self, device, sample_rate, done) -> bool:
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError:
            return False
        try:
            recording = sd.rec(int(MIC_SECONDS * sample_rate), samplerate=sample_rate, channels=1, dtype="int16",
                               device=device)
        except Exception as exc:  # noqa: BLE001 -- device errors are user information
            QTimer.singleShot(0, lambda: done(MicrophoneTestOutcome(False, f"Mikrofontest konnte nicht starten: "
                                                                         f"{type(exc).__name__}")))
            return True

        def finish() -> None:
            try:
                sd.stop()
                values = recording[:, 0].astype(np.float64)
                rms = float(np.sqrt(np.mean(values * values)))
                peak = float(np.max(np.abs(values)) / 32767 * 100)
                done(MicrophoneTestOutcome(True, f"RMS {rms:.1f}, Peak {peak:.2f} %", rms, peak))
            except Exception as exc:  # noqa: BLE001
                done(MicrophoneTestOutcome(False, f"Mikrofontest fehlgeschlagen: {type(exc).__name__}"))

        QTimer.singleShot(MIC_SECONDS * 1000, finish)
        return True

    def reconnect_led_device(self) -> bool:
        self.app.reconnect_device()
        return True

    def request_history(self, limit, done) -> bool:
        if not self.bridge.request_history(limit):
            return False
        self._history_done.append(done)
        return True

    def reinsert_history_entry(self, entry_id) -> bool:
        return bool(self.bridge.reinsert_entry(entry_id))

    def delete_history_entry(self, entry_id) -> bool:
        return bool(self.bridge.delete_history_entry(entry_id))

    def clear_history(self) -> bool:
        return bool(self.bridge.clear_history())

    def clear_diagnostics(self, done) -> bool:
        if self.diagnostics_signal:
            self._diagnostics_done.append(done)
            self.app.clear_diagnostics_history()
            return True
        self.app.clear_diagnostics_history()
        done("Löschen der Diagnosehistorie ausgeführt; die Ergebnisanzahl meldet die Anwendung derzeit nur "
             "an den bisherigen Dialog (Hook-Vorschlag).")
        return True

    def hotkey_suggestion(self, excluded: Sequence[str]) -> Optional[str]:
        from voice_stt_client.ui.hotkeys import find_available_hotkey
        try:
            return find_available_hotkey(set(excluded))
        except OSError:
            return None

    # -- observed results (queued, after the application's own slots) -----------------------
    def _on_apply_completed(self, success, config, status) -> None:
        if self._apply_done is None:
            return
        done, self._apply_done = self._apply_done, None
        done(LocalApplyOutcome(bool(success), str(status), deepcopy(config) if success else None,
                               "" if success else self.last_apply_error()))

    def _on_diagnostics_cleared(self, text) -> None:
        callbacks, self._diagnostics_done = self._diagnostics_done, []
        for done in callbacks:
            done(str(text))

    def _on_command_completed(self, name, result) -> None:
        if name == "apply_runtime_config" and self._apply_done is not None and not self.public_apply:
            done, self._apply_done = self._apply_done, None
            success = bool(getattr(result, "success", False))
            done(LocalApplyOutcome(success, str(getattr(result, "status", "unknown")),
                                   deepcopy(self.app.config) if success else None,
                                   "" if success else self.last_apply_error()))
            return
        callbacks = self._command_done.get(name)
        if callbacks:
            callbacks.pop(0)(result)

    def _on_history(self, entries) -> None:
        callbacks, self._history_done = self._history_done, []
        for done in callbacks:
            done(entries)

    def _on_devices(self, devices) -> None:
        callbacks, self._devices_done = self._devices_done, []
        for done in callbacks:
            done(devices)
