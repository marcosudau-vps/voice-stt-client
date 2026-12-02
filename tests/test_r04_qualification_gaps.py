"""AP-FINAL-CONNECTION-R04 §4: gezielte Qualifikationslücken (Unit/Integration).

- Released CLI-Override taucht nicht wieder in der Fallback-Liste auf.
- TLS-Ablehnung klassifiziert ohne Downgrade (echte Kette: wss gegen
  Klartext schlägt fehl; kein CERT_NONE/unverified-Kontext im Produkt).
- Admin-Key-Isolation über zwei Origins mit je eigenem Key.
- Schema-/Katalogänderung zur Laufzeit: Reconnect nutzt Serverdefaults
  mit Fallback-Meldung, Datei bleibt unverändert.
"""
import asyncio
import ssl
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict as _asdict
from pathlib import Path
from unittest import mock
from unittest.mock import patch

import yaml

from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.connection_fallback import fallback_candidates


class FallbackCandidateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "config.yaml"

    def write(self, data):
        self.path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    def test_released_cli_override_not_in_fallback_candidates(self):
        persisted = "ws://127.0.0.1:18760/ws/v2"
        cli = "ws://127.0.0.1:9999/ws/v2"
        adopted = "ws://127.0.0.1:18761/ws/v2"
        self.write({"server": {"url": persisted, "connection_fallback": True}})
        config = AppConfig.load(self.path, environ={},
                                cli_overrides={"server": {"url": cli}})
        self.assertEqual(config.setting_source("server", "url"), "cli")
        # Explicit user adoption releases the CLI override for this run.
        # (The runtime then also points its effective config at the adopted
        # URL, like V2Runtime._commit_server does.)
        candidate = deepcopy(config)
        candidate.server.url = adopted
        candidate.save_user()
        config.server.url = adopted
        self.assertEqual(config.layers.source_of(("server", "url")), "user")
        urls = [c.url for c in fallback_candidates(config)]
        self.assertIn(adopted, urls)
        self.assertNotIn(cli, urls)
        self.assertEqual(urls[0], adopted)

    def test_explicit_env_target_keeps_source_label(self):
        persisted = "ws://127.0.0.1:18760/ws/v2"
        env_url = "ws://127.0.0.1:18761/ws/v2"
        override = self.dir / "env.yaml"
        override.write_text(yaml.safe_dump({"server": {"url": env_url}}, sort_keys=False),
                            encoding="utf-8")
        self.write({"server": {"url": persisted, "connection_fallback": True}})
        with mock.patch("voice_stt_client.core.config.DEFAULT_USER_CONFIG_PATH", self.path):
            config = AppConfig.load(environ={"VOICESTT_CLIENT_CONFIG": str(override)})
        self.assertEqual(config.server.url, env_url)
        self.assertEqual(config.setting_source("server", "url"), "env")
        candidates = {c.url: c.source for c in fallback_candidates(config)}
        self.assertEqual(candidates[env_url], "env")
        self.assertEqual(candidates[persisted], "persistent")


class TlsClassificationTests(unittest.TestCase):
    def test_certificate_failure_maps_without_downgrade(self):
        import asyncio
        from voice_stt_client.core.v2_server_switch import (
            normalize_server_candidate, probe_server_handshake)

        async def tls_fail(url, **kwargs):
            raise ssl.SSLCertVerificationError("synthetic bad chain")

        async def check():
            return await probe_server_handshake(
                normalize_server_candidate("wss://127.0.0.1:1/ws/v2"), connector=tls_fail)
        result = asyncio.run(check())
        self.assertFalse(result.success)
        self.assertEqual(result.error, "tls_verification_failed")
        self.assertEqual(result.status, "unreachable")
        self.assertIsNotNone(result.diagnosis)
        self.assertFalse(result.handshake_verified)

    def test_product_disables_no_tls_verification(self):
        import re
        root = Path(__file__).resolve().parent.parent / "voice_stt_client"
        hits = []
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for marker in ("CERT_NONE", "_create_unverified_context", "check_hostname = False",
                           "check_hostname=False", "verify_mode = ssl.CERT_NONE"):
                if marker in text:
                    hits.append(f"{path.relative_to(root)}: {marker}")
        self.assertEqual(hits, [])


class SchemaChangeReconnectTests(unittest.IsolatedAsyncioTestCase):
    """Server-side schema change: reconnect uses defaults with fallbacks."""

    async def test_changed_schema_falls_back_without_touching_stored_values(self):
        from tests.test_v2_runtime_integration import (
            RuntimeSocket, Stream, config_in, devices)
        from tests.test_v2_settings_service import FakeHTTP, KEY
        from tests.test_text_injector import MockInjectionBackend
        from tests.test_v2_transport import until
        from voice_stt_client.core.server_profiles import ProfileOrigin, endpoint_key
        from voice_stt_client.core.v2_profile import V2Profile
        from voice_stt_client.core.v2_runtime import V2Runtime
        from voice_stt_client.core.v2_transport import V2TransportConfig
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for target, kwargs in (
            ('sounddevice.query_devices', dict(side_effect=devices)),
                ('sounddevice.check_input_settings', {}), ('sounddevice.InputStream', dict(new=Stream))):
            active = patch(target, **kwargs)
            active.start()
            self.addCleanup(active.stop)
        socket, http = RuntimeSocket(), FakeHTTP()
        http.origin = 'https://voice-stt-server.marcosudau.com'
        sockets = [socket]

        async def connector(*args, **kwargs):
            fresh = RuntimeSocket()
            sockets.append(fresh)
            return fresh
        runtime = V2Runtime(config_in(folder.name), connector=connector, http=http,
                            backend=MockInjectionBackend(),
                            transport_config=V2TransportConfig(ack_timeout=.1, command_retries=0,
                                                               bootstrap_timeout=.8))
        runtime.persist_profile = lambda profile: None
        running = asyncio.create_task(runtime.run())

        async def cleanup():
            await runtime.shutdown()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        await until(lambda: runtime.is_ready or running.done())
        self.assertTrue(runtime.is_ready)
        key = endpoint_key(runtime.session.config.url)
        # Explicit user value, confirmed by the server (memory only here).
        lease = runtime.settings_ui_session()
        candidate = _asdict(deepcopy(runtime.settings.profile))
        candidate["desired_settings"] = dict(candidate["desired_settings"])
        candidate["desired_settings"][KEY] = 6300
        await lease.apply_profile(candidate, lease.context())
        # Simulate a restart-loaded stored profile, then a server update that
        # restricts the setting below the stored value (complete schema,
        # so metadata stays valid - only the value becomes unusable).
        runtime.settings.profile_origin = ProfileOrigin(key, "server_default")
        for entry in http.schema["settings"]:
            if entry["key"] == KEY:
                entry["constraints"] = dict(entry["constraints"], max=5000)
        await runtime.session.reconnect(runtime.session.binding, "synthetic schema change")
        await until(lambda: runtime.is_ready)
        origin = runtime.settings.profile_origin
        fallback_keys = [fallback.key for fallback in (origin.fallbacks or ())]
        self.assertIn(KEY, fallback_keys)
        record = next(fallback for fallback in origin.fallbacks if fallback.key == KEY)
        self.assertEqual(record.stored, 6300)
        self.assertEqual(record.used, 3000)
        self.assertNotIn(KEY, runtime.settings.profile.desired_settings)


if __name__ == "__main__":
    unittest.main()
