"""Qt-owned host port for the embedded V2 settings page."""
from __future__ import annotations

from copy import deepcopy
from typing import Sequence

from PySide6.QtCore import QObject, QTimer

from voice_stt_client.core.settings_integration.host_port import (
    HostCapabilities, LocalApplyOutcome, MicrophoneTestOutcome,
)
from voice_stt_client.core.settings_integration.local_config import LocalConfig

MIC_SECONDS = 3


class V2ApplicationHostPort(QObject):
    def __init__(self, app, parent: QObject | None = None):
        super().__init__(parent)
        self.app = app
        self.bridge = app.bridge
        self.local_config = LocalConfig(self)
        self.capabilities = HostCapabilities(diagnostics_status=True)
        self._apply_done = None
        self._diagnostics_done = None
        self._devices_pending = self._history_pending = self._reinsert_pending = False
        self._mic_finish = None
        self._mic_timer = QTimer(self)
        self._mic_timer.setSingleShot(True)
        self._mic_timer.timeout.connect(self._finish_microphone_test)
        app.settings_apply_completed.connect(self._on_apply_completed)
        app.diagnostics_history_cleared.connect(self._on_diagnostics_cleared)

    def current_config(self):
        return deepcopy(self.app.config)

    def apply_local(self, candidate, policies, done) -> bool:
        if self._apply_done is not None or not self.app.apply_settings_candidate(candidate, policies):
            return False
        self._apply_done = done
        return True

    def last_apply_error(self) -> str:
        return self.app.last_apply_error

    def settings_bridge(self, parent=None):
        return self.bridge.settings_bridge(parent)

    def server_switch_context(self):
        return self.bridge.server_switch_context()

    def test_server_candidate(self, base_url, route, done) -> bool:
        return self.bridge.test_server_candidate(base_url, route, done=done)

    def switch_server(self, base_url, route, *, context, choice, drain_choice, done) -> bool:
        return self.bridge.switch_server(base_url, route, context=context, choice=choice,
                                         drain_choice=drain_choice, done=done)

    def reconnect_server(self, done) -> bool:
        return self.bridge.reconnect_server(done=done)

    def request_audio_devices(self, done) -> bool:
        if self._devices_pending:
            return False

        def received(result):
            self._devices_pending = False
            if isinstance(result, tuple):
                done(result)

        self._devices_pending = True
        if not self.bridge.request_audio_devices(done=received):
            self._devices_pending = False
            return False
        return True

    def microphone_test(self, device, sample_rate, done) -> bool:
        def record(reply):
            self._record_microphone(device, sample_rate, lambda outcome: (
                None if reply.done() else reply.set_result(outcome)))

        def completed(result):
            if isinstance(result, MicrophoneTestOutcome):
                done(result)
            elif result.status == "microphone_busy":
                done(MicrophoneTestOutcome(False, "Mikrofon wird vom Client verwendet. "
                                           "Vor dem Test die Aufnahme über Stummschaltung stoppen."))
            else:
                done(MicrophoneTestOutcome(False, "Mikrofontest konnte nicht abgeschlossen werden."))

        return self.bridge.microphone_test(record, done=completed)

    def _record_microphone(self, device, sample_rate, done) -> None:
        try:
            import numpy as np
            import sounddevice as sd
            recording = sd.rec(int(MIC_SECONDS * sample_rate), samplerate=sample_rate, channels=1,
                               dtype="int16", device=device)
        except Exception as error:
            result = MicrophoneTestOutcome(False, f"Mikrofontest konnte nicht starten: {type(error).__name__}")
            QTimer.singleShot(0, self, lambda: done(result))
            return

        def finish(cancelled):
            try:
                sd.stop()
                if cancelled:
                    outcome = MicrophoneTestOutcome(False, "Mikrofontest wurde beendet.")
                else:
                    values = recording[:, 0].astype(np.float64)
                    rms = float(np.sqrt(np.mean(values * values)))
                    peak = float(np.max(np.abs(values)) / 32768 * 100)
                    outcome = MicrophoneTestOutcome(True, f"RMS {rms:.1f}, Peak {peak:.2f} %", rms, peak)
            except Exception as error:
                outcome = MicrophoneTestOutcome(False, f"Mikrofontest fehlgeschlagen: {type(error).__name__}")
            done(outcome)

        self._mic_finish = finish
        self._mic_timer.start(MIC_SECONDS * 1000)

    def _finish_microphone_test(self, cancelled=False) -> None:
        self._mic_timer.stop()
        finish, self._mic_finish = self._mic_finish, None
        if finish is not None:
            finish(cancelled)

    def reconnect_led_device(self) -> bool:
        return self.app.reconnect_device()

    def request_history(self, limit, done) -> bool:
        if self._history_pending:
            return False

        def received(result):
            self._history_pending = False
            done(result if isinstance(result, tuple) else None)

        self._history_pending = True
        if not self.bridge.request_history(limit, done=received):
            self._history_pending = False
            return False
        return True

    def reinsert_history_entry(self, entry_id, done) -> bool:
        if self._reinsert_pending:
            return False

        def received(result):
            self._reinsert_pending = False
            done(result.status)

        self._reinsert_pending = True
        if not self.bridge.reinsert_entry(entry_id, done=received):
            self._reinsert_pending = False
            return False
        return True

    def delete_history_entry(self, entry_id, done) -> bool:
        return self.bridge.delete_history_entry(entry_id, done=lambda result: done(result is True))

    def clear_history(self, done) -> bool:
        return self.bridge.clear_history(done=lambda result: done(result if type(result) is int else None))

    def clear_diagnostics(self, done) -> bool:
        if self._diagnostics_done is not None:
            return False
        if not self.app.clear_diagnostics_history():
            return False
        self._diagnostics_done = done
        return True

    def hotkey_suggestion(self, excluded: Sequence[str]) -> str | None:
        from voice_stt_client.ui.hotkeys import find_available_hotkey
        try:
            return find_available_hotkey(set(excluded))
        except OSError:
            return None

    def _on_apply_completed(self, success, config, status) -> None:
        done, self._apply_done = self._apply_done, None
        if done is not None:
            done(LocalApplyOutcome(success, status, config, self.last_apply_error() if not success else ""))

    def _on_diagnostics_cleared(self, ok, text) -> None:
        done, self._diagnostics_done = self._diagnostics_done, None
        if done is not None:
            done(ok, text)

    def shutdown(self) -> None:
        self._finish_microphone_test(cancelled=True)
        self._apply_done = self._diagnostics_done = None
