"""AP-04C_02A test support (no test cases): fake host, Qt child runner, pumping.

Qt page cases run each in a fresh project-venv process, exactly like the
established ``tests.test_v2_settings_ui.QtSurface`` pattern: long headless
suites leave native GUI state behind, so a page case never shares a
QApplication with legacy fixtures.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import gc
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest

CHILD_FLAG = "VOICE_STT_SETTINGS_PAGE_CHILD"
ROOT = Path(__file__).resolve().parents[1]
IN_CHILD = os.environ.get(CHILD_FLAG) == "1"


class ChildQtCase(unittest.TestCase):
    """Runs every test method in its own offscreen child process."""

    child_timeout = 90

    def __init__(self, methodName="runTest"):
        super().__init__(methodName)
        if not IN_CHILD:
            setattr(self, methodName, self._run_isolated)

    @staticmethod
    def child_test_name(module: str, qualname: str, method: str) -> str:
        """Dotted name the child resolves from the repository root.

        ``python -m unittest discover -s tests`` (the CI command) imports the
        test modules top-level (``test_settings_integration_page``), a run by
        name imports them as ``tests.test_settings_integration_page``; the
        child always runs from the repository root, so it needs the package form.
        """
        return f"tests.{module.rsplit('.', 1)[-1]}.{qualname}.{method}"

    def _run_isolated(self):
        environment = dict(os.environ, **{CHILD_FLAG: "1"}, QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1")
        name = self.child_test_name(type(self).__module__, type(self).__qualname__, self._testMethodName)
        child = subprocess.run([sys.executable, "-X", "faulthandler", "-m", "unittest", name, "-v"],
                               cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=self.child_timeout)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertIn("Ran 1 test", child.stderr)

    @classmethod
    def setUpClass(cls):
        if not IN_CHILD:
            return
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.qapp = QApplication.instance() or QApplication([])

    def pump(self, condition=None, timeout=8.0, message="Qt condition timed out"):
        from PySide6.QtCore import QCoreApplication, QEvent
        deadline = time.monotonic() + timeout
        while True:
            self.qapp.processEvents()
            if condition is not None and condition():
                break
            if condition is None and time.monotonic() > deadline:
                break
            if time.monotonic() > deadline:
                self.fail(message)
            time.sleep(0.003)
        self.qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def settle(self, seconds=0.2):
        self.pump(None, timeout=seconds)


class CoreLoop:
    """The existing core services on their own asyncio thread (like the app)."""

    def __init__(self, **runtime_kwargs):
        from tests.test_v2_settings_ui import runtime
        gc.collect()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        data = asyncio.run_coroutine_threadsafe(runtime(**runtime_kwargs), self.loop).result(10)
        self.ui, self.socket, self.http, self.backend, self.saved, self._cleanup = data
        self.leases = []
        self.persist_fails = False

    def new_lease(self):
        """Like ``V2Runtime.settings_ui_session``: a fresh lease on the same services."""
        from dataclasses import asdict
        from voice_stt_client.core.settings_ui_service import SettingsUISession
        ui = self.ui
        lease = SettingsUISession(ui.settings, ui.controls, ui.mirror, credential_store=ui.store,
                                  persist_profile=self._persist,
                                  wait_timeout=0.5)
        self.leases.append(lease)
        return lease

    def _persist(self, candidate):
        from dataclasses import asdict
        if self.persist_fails:
            raise OSError("synthetic persistence failure")
        self.saved.append(asdict(candidate))

    def open_activation(self):
        """An open foreground dictation (as in tests.test_v2_settings_ui.CoreActions)."""
        from voice_stt_client.core import protocol_v2 as p
        from voice_stt_client.core.activation_mirror import ActivationView, InputView
        from tests.test_v2_settings_ui import A

        def change():
            mirror = self.ui.mirror.mirror
            mirror.input = InputView(p.InputPhase.WAITING_FIRST_SPEECH, A)
            mirror.activations[A] = ActivationView(A)
        self.call(change)
        return A

    def bridge(self, parent=None):
        from voice_stt_client.ui.v2_settings_bridge import V2SettingsBridge
        return V2SettingsBridge(self.loop, self.new_lease, parent)

    def call(self, fn):
        async def run():
            return fn()
        return asyncio.run_coroutine_threadsafe(run(), self.loop).result(5)

    def close(self):
        try:
            asyncio.run_coroutine_threadsafe(self._cleanup(), self.loop).result(5)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            self.loop.close()


class FakeHost:
    """SettingsHostPort double: in-memory AppConfig, recorded calls, real settings bridge."""

    def __init__(self, config=None, core: CoreLoop | None = None):
        from voice_stt_client.core.config import AppConfig
        from voice_stt_client.core.settings_integration.host_port import HostCapabilities
        self.capabilities = HostCapabilities(diagnostics_status=False, missing=("test host",))
        self.config = config or AppConfig()
        self.core = core
        self.calls: list[tuple] = []
        self.apply_mode = "ok"       # ok | refuse | fail | hold
        self.apply_error = ""
        self.held = []
        self.probe_result = None
        self.switch_result = None
        self.switch_context = None
        self.devices = [{"index": 1, "name": "Mic A"}, {"index": 4, "name": "Mic B"}]
        self.history_entries = []
        self.reinsert_ok = True
        self.suggestion = "Ctrl+Alt+F9"

    # configuration
    def current_config(self):
        return deepcopy(self.config)

    def apply_local(self, candidate, policies, done):
        from PySide6.QtCore import QTimer
        from voice_stt_client.core.settings_integration.host_port import LocalApplyOutcome
        self.calls.append(("apply_local", frozenset(policies)))
        if self.apply_mode == "refuse":
            self.apply_error = "Eine Änderung wird noch angewendet."
            return False
        if self.apply_mode == "fail":
            self.apply_error = "synthetic apply failure"
            QTimer.singleShot(0, lambda: done(LocalApplyOutcome(False, "local_apply_failed", None,
                                                                self.apply_error)))
            return True
        if self.apply_mode == "hold":
            self.held.append((candidate, done))
            return True
        self.config = deepcopy(candidate)
        QTimer.singleShot(0, lambda: done(LocalApplyOutcome(True, "applied", deepcopy(candidate))))
        return True

    def release(self, success=True):
        from voice_stt_client.core.settings_integration.host_port import LocalApplyOutcome
        candidate, done = self.held.pop(0)
        if success:
            self.config = deepcopy(candidate)
        done(LocalApplyOutcome(success, "applied" if success else "local_apply_failed",
                               deepcopy(candidate) if success else None))

    def last_apply_error(self):
        return self.apply_error

    def settings_bridge(self, parent=None):
        self.calls.append(("settings_bridge",))
        return None if self.core is None else self.core.bridge(parent)

    # AP-04A
    def server_switch_context(self):
        return self.switch_context

    def test_server_candidate(self, base_url, route, done):
        from PySide6.QtCore import QTimer
        self.calls.append(("test_server_candidate", base_url, route))
        if self.probe_result is None:
            return False
        result = self.probe_result
        QTimer.singleShot(0, lambda: done(result))
        return True

    def switch_server(self, base_url, route, *, context, choice, drain_choice, done):
        from PySide6.QtCore import QTimer
        self.calls.append(("switch_server", base_url, route, choice, drain_choice))
        if self.switch_result is None:
            return False
        result = self.switch_result
        if getattr(result, "status", "") == "switched":
            self.config.server.url = base_url.replace("https://", "wss://").replace("http://", "ws://") + route
        QTimer.singleShot(0, lambda: done(result))
        return True

    def reconnect_server(self, done):
        from PySide6.QtCore import QTimer
        self.calls.append(("reconnect_server",))
        QTimer.singleShot(0, lambda: done(type("R", (), {"success": True, "status": "reconnecting"})()))
        return True

    # devices / history / diagnostics
    def request_audio_devices(self, done):
        from PySide6.QtCore import QTimer
        devices = list(self.devices)
        QTimer.singleShot(0, lambda: done(devices))
        return True

    def microphone_test(self, device, sample_rate, done):
        from PySide6.QtCore import QTimer
        from voice_stt_client.core.settings_integration.host_port import MicrophoneTestOutcome
        self.calls.append(("microphone_test", device, sample_rate))
        QTimer.singleShot(0, lambda: done(MicrophoneTestOutcome(True, "RMS 12.0, Peak 3.00 %", 12.0, 3.0)))
        return True

    def reconnect_led_device(self):
        self.calls.append(("reconnect_led_device",))
        return True

    def request_history(self, limit, done):
        from PySide6.QtCore import QTimer
        entries = list(self.history_entries)
        QTimer.singleShot(0, lambda: done(entries))
        return True

    def reinsert_history_entry(self, entry_id, done):
        self.calls.append(("reinsert", entry_id))
        done("command_sent" if self.reinsert_ok else "failed")
        return True

    def delete_history_entry(self, entry_id, done):
        self.calls.append(("delete", entry_id))
        self.history_entries = [e for e in self.history_entries if getattr(e, "id", None) != entry_id]
        done(True)
        return True

    def clear_history(self, done):
        self.calls.append(("clear_history",))
        count = len(self.history_entries)
        self.history_entries = []
        done(count)
        return True

    def clear_diagnostics(self, done):
        self.calls.append(("clear_diagnostics",))
        done(True, "Diagnosehistorie gelöscht (Testhost).")
        return True

    def hotkey_suggestion(self, excluded):
        return self.suggestion


def accept_decision(choice=None, drain="wait"):
    """Decision provider double: answers every activation/drain question."""
    from voice_stt_client.core.settings_ui_service import ApplyChoice
    calls = []

    def provider(context, callback):
        calls.append(context)
        callback(provider.answer)
    provider.calls = calls
    provider.answer = (choice or ApplyChoice.CANCEL, drain)
    return provider
