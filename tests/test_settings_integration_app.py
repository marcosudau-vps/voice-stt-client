"""AP-04C_02A: settings page on the real V2DesktopApplication / V2CoreBridge.

The production composition of AP-04A tests (``tests.test_v2_server_switch``)
is reused unchanged: V2Runtime with transport, mirror, settings, media,
controls and results; only network, audio device, Win32 injection and the
credential vault are fakes. The page talks to the application exclusively
through ``V2ApplicationHostPort`` (no MainWindow, no private dialogs).
Every case runs in its own offscreen child process; files live in a temp
folder, the real Windows Credential Manager is never touched.
"""
from __future__ import annotations

from copy import deepcopy
import tempfile
import unittest
from unittest.mock import patch

from tests.test_settings_integration_support import IN_CHILD, ChildQtCase, accept_decision


class AppHostCase(ChildQtCase):
    def setUp(self):
        if not IN_CHILD:
            return
        from dynamic_settings import Status, WriteStatus
        from voice_stt_client.core.credential_store import CredentialStore
        from voice_stt_client.core.v2_runtime import V2Runtime
        from voice_stt_client.ui.settings_v2 import V2ApplicationHostPort, create_settings_page
        from voice_stt_client.ui.v2_application import V2DesktopApplication
        from voice_stt_client.ui.v2_core_bridge import V2CoreBridge
        from tests.test_text_injector import MockInjectionBackend
        from tests.test_ui_application import FakeGuard, FakeHotkeyBackend, FakeLedFeedback
        from tests.test_v2_runtime_integration import Stream, config_in, devices
        from tests.test_v2_server_switch import FakeVault, World

        self.Status, self.WriteStatus = Status, WriteStatus
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.vault = FakeVault()
        for target, kwargs in (
                ("sounddevice.query_devices", dict(side_effect=devices)),
                ("sounddevice.check_input_settings", {}), ("sounddevice.InputStream", dict(new=Stream)),
                ("voice_stt_client.core.settings_ui_service.CredentialStore",
                 dict(new=lambda backend=None: CredentialStore(self.vault)))):
            active = patch(target, **kwargs)
            active.start()
            self.addCleanup(active.stop)
        self.world = World()
        config = config_in(self.folder.name)
        self.runtime = None

        def factory(cfg):
            self.runtime = V2Runtime(cfg, connector=self.world.connector, http=self.world.http_factory(cfg.server.url),
                                     http_factory=self.world.http_factory, backend=MockInjectionBackend(),
                                     switch_timeout=5)
            return self.runtime

        self.bridge = V2CoreBridge(config, runtime_factory=factory)
        self.desktop = V2DesktopApplication(self.qapp, config, FakeGuard(), bridge=self.bridge,
                                            hotkey_backend=FakeHotkeyBackend(), led_feedback=FakeLedFeedback())
        self.assertTrue(self.desktop.start())
        self.pump(lambda: self.desktop._runtime_ready and self.runtime.media._gate, timeout=15)
        self.host = V2ApplicationHostPort(self.desktop)
        self.decisions = accept_decision()
        self.page = create_settings_page(self.host, decision_provider=self.decisions, confirm=lambda text: True)
        self.page.resize(1200, 860)
        self.page.show()
        self.page.activate()
        self.session = self.page.session
        self.pump(lambda: self.page.lease.view is not None and self.page.coordinator.idle, timeout=15)
        self.settle(0.2)

    def tearDown(self):
        if not IN_CHILD:
            return
        self.page.shutdown()
        self.page.deleteLater()
        self.settle(0.05)
        self.desktop.shutdown()
        self.settle(0.1)

    def submit(self):
        report = self.page.apply()
        self.pump(lambda: report.finished, timeout=20, message="submit did not finish")
        self.settle(0.05)
        return report

    def path(self):
        return self.desktop.config._config_source_path


class AppHostTests(AppHostCase):
    def test_local_apply_uses_the_established_transaction_and_persists(self):
        from voice_stt_client.core.config import AppConfig
        wanted = not self.desktop.config.overlay.enabled
        self.session.edit("local.overlay.enabled", wanted)
        report = self.submit()
        self.assertIs(report.results["local.overlay.enabled"].status, self.WriteStatus.APPLIED, report.summary())
        self.assertEqual(self.desktop.config.overlay.enabled, wanted)
        self.assertEqual(AppConfig.load(self.path()).overlay.enabled, wanted)
        self.assertIs(self.session.state("local.overlay.enabled").status, self.Status.CLEAN)

    def test_busy_local_transaction_is_not_executed(self):
        original = self.desktop.config.overlay.opacity
        self.desktop._pending_config = object()   # another local apply holds the slot
        try:
            self.session.edit("local.overlay.opacity", 0.42)
            report = self.submit()
        finally:
            self.desktop._pending_config = None
        result = report.results["local.overlay.opacity"]
        self.assertIs(result.status, self.WriteStatus.FAILED)
        self.assertIn("noch angewendet", result.message)
        self.assertEqual(self.desktop.config.overlay.opacity, original)

    def test_profile_apply_reaches_the_runtime_and_the_config_file(self):
        from voice_stt_client.core.config import AppConfig
        self.session.edit("control.secondary_key", "Ctrl+Shift+F11")
        report = self.submit()
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(self.runtime.settings.profile.controls["secondary_key"], "Ctrl+Shift+F11")
        self.assertEqual(AppConfig.load(self.path()).v2_profile["controls"]["secondary_key"], "Ctrl+Shift+F11")

    def test_audio_devices_come_from_the_real_bridge(self):
        source = self.session.choices_source(self.session.element("local.audio.device"))
        found = []
        self.pump(lambda: found.append(self.session.options(source)) or (found[-1] and len(found[-1]) > 1))
        self.assertIn("synthetic PCM", [o.label for o in found[-1]])

    def test_probe_then_explicit_switch_rebuilds_the_lease_on_the_new_origin(self):
        from tests.test_v2_server_switch import ORIGIN_A, ORIGIN_B, URL_B
        self.assertEqual(self.page.lease.view.origin, ORIGIN_A)
        target = {"address": "wss://b.voice-stt.test:8443", "endpoint": "/ws/v2"}
        self.session.edit("connection.target", target)
        probe = []
        self.assertTrue(self.session.run_element_action("connection.target", "test", {"value": target}, probe.append))
        self.pump(lambda: probe, timeout=15)
        self.assertTrue(probe[0].ok, probe[0].message)
        self.assertEqual(self.desktop.config.server.url, "wss://stt.voice.marcosudau.com/ws/v2")
        self.assertTrue(self.session.submit_explicit("connection.target"))
        self.pump(lambda: self.desktop.config.server.url == URL_B, timeout=20)
        self.pump(lambda: self.page.lease.view is not None and self.page.lease.view.origin == ORIGIN_B, timeout=20)
        self.pump(lambda: self.session.state("connection.target").status is self.Status.CLEAN, timeout=10)
        self.assertEqual(self.session.state("connection.target").display, target)

    def test_settings_lease_is_bound_to_the_real_runtime(self):
        view = self.page.lease.view
        self.assertTrue(view.schema)
        self.assertIsNotNone(view.settings)
        self.assertEqual(self.session.state("session.activation.followupTimeoutMs").status, self.Status.CLEAN)


if __name__ == "__main__":
    unittest.main()
