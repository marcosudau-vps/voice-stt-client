"""AP-FINAL-CONNECTION-R04 §3: temporary V2 handshake probe.

Fake-connector classification tests (no network) plus the same-endpoint
shortcut through the real runtime (no extra session slot). Deterministic;
timeouts are tiny and only guard the wait, never synchronize logic.
"""
import asyncio
import ssl
import tempfile
import unittest
from copy import deepcopy
from types import SimpleNamespace

from websockets.exceptions import ConnectionClosed, InvalidStatus

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.v2_server_switch import (
    normalize_server_candidate,
    probe_server_handshake,
)
from tests.test_v2_protocol import FIXTURES

URL = "ws://127.0.0.1:18760/ws/v2"


def accepted_frame():
    hello = deepcopy(FIXTURES["helloAccepted"])
    hello["sessionId"] = hello["snapshot"]["sessionId"] = hello["logAccess"]["sessionId"] = p.new_id()
    return hello


def refused_frame(reason, rtype="session.rejected"):
    return {"type": rtype, "reason": reason, "serverVersion": "2.0.0",
            "serverCommit": "a" * 40, "supportedProtocolVersions": [2], "errors": []}


class FakeWS:
    def __init__(self, inbox=(), recv_error=None):
        self.inbox = list(inbox)
        self.recv_error = recv_error
        self.sent = []
        self.closed = False
        self.close_calls = 0

    async def send(self, wire):
        self.sent.append(wire)

    async def recv(self):
        if self.recv_error is not None:
            raise self.recv_error
        return self.inbox.pop(0)

    async def close(self):
        self.close_calls += 1
        self.closed = True


def connector_for(ws, seen=None):
    async def connect(url, **kwargs):
        if seen is not None:
            seen.append((url, kwargs))
        return ws
    return connect


def close_error(code):
    from tests.test_v2_transport import close_error as real_close_error
    return real_close_error(code)


class HandshakeProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_accepted_proves_admission_and_closes(self):
        ws = FakeWS(inbox=[accepted_frame()])
        seen = []
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws, seen))
        self.assertTrue(result.success)
        self.assertEqual(result.status, "ready")
        self.assertTrue(result.handshake_verified)
        self.assertTrue(ws.closed)
        self.assertEqual(seen[0][0], URL)
        import json as _json
        hello = p.parse_client_message(_json.loads(ws.sent[0]))
        self.assertTrue(hello.payload["runtimeSuppression"]["manual"])
        self.assertTrue(hello.payload["runtimeSuppression"]["wakeWord"])

    async def test_capacity_refusal_is_session_limit(self):
        ws = FakeWS(inbox=[refused_frame("session_limit_reached")])
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws))
        self.assertFalse(result.success)
        self.assertEqual(result.status, "session_limit")
        self.assertEqual(result.diagnosis.code, "session_limit_reached")
        self.assertTrue(ws.closed)

    async def test_generic_refusal_is_session_rejected(self):
        ws = FakeWS(inbox=[refused_frame("invalid_requested_session")])
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws))
        self.assertEqual(result.status, "session_rejected")
        self.assertTrue(ws.closed)

    async def test_protocol_incompatible(self):
        ws = FakeWS(inbox=[refused_frame("version_not_supported", "protocol.incompatible")])
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws))
        self.assertEqual(result.status, "protocol_incompatible")
        self.assertTrue(ws.closed)

    async def test_close_4409_is_session_rejected(self):
        ws = FakeWS(recv_error=close_error(4409))
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws))
        self.assertEqual(result.status, "session_rejected")
        self.assertTrue(ws.closed)

    async def test_close_1013_is_session_limit(self):
        ws = FakeWS(recv_error=close_error(1013))
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws))
        self.assertEqual(result.status, "session_limit")

    async def test_refused_tcp_is_unreachable_with_diagnosis(self):
        async def refused(url, **kwargs):
            raise ConnectionRefusedError(111, "refused")
        result = await probe_server_handshake(normalize_server_candidate(URL), connector=refused)
        self.assertEqual(result.status, "unreachable")
        self.assertEqual(result.diagnosis.code, "connection_refused")

    async def test_tls_failure_maps(self):
        async def tls(url, **kwargs):
            raise ssl.SSLCertVerificationError("bad cert")
        result = await probe_server_handshake(normalize_server_candidate(URL), connector=tls)
        self.assertEqual(result.error, "tls_verification_failed")

    async def test_upgrade_http_error(self):
        response = SimpleNamespace(status_code=404)
        async def bad(url, **kwargs):
            raise InvalidStatus(response)
        result = await probe_server_handshake(normalize_server_candidate(URL), connector=bad)
        self.assertEqual(result.status, "unreachable")
        self.assertIsNotNone(result.diagnosis)

    async def test_recv_timeout_is_hello_timeout(self):
        async def hanging(url, **kwargs):
            class Hang(FakeWS):
                async def recv(self):
                    await asyncio.sleep(60)
            return Hang()
        result = await probe_server_handshake(
            normalize_server_candidate(URL), connector=hanging,
            connect_timeout=0.2, admission_timeout=0.2, close_timeout=0.2)
        self.assertEqual(result.error, "hello_timeout")

    async def test_unexpected_message(self):
        from tests.test_v2_protocol import FIXTURES as _F
        ws = FakeWS(inbox=[deepcopy(_F["snapshot"])])
        result = await probe_server_handshake(normalize_server_candidate(URL),
                                              connector=connector_for(ws))
        self.assertEqual(result.error, "unexpected_handshake_message")
        self.assertTrue(ws.closed)

    async def test_cancel_still_closes(self):
        blocker = asyncio.Event()

        class Blocking(FakeWS):
            async def recv(self):
                await blocker.wait()
                return accepted_frame()
        ws = Blocking()
        task = asyncio.create_task(probe_server_handshake(
            normalize_server_candidate(URL), connector=connector_for(ws),
            connect_timeout=5, admission_timeout=5, close_timeout=1))
        await asyncio.sleep(0.1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(ws.closed)


class SameEndpointShortcutTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_same_endpoint_verifies_without_new_slot(self):
        from unittest.mock import patch
        from tests.test_v2_runtime_integration import RuntimeSocket, config_in
        from tests.test_v2_settings_service import FakeHTTP
        from tests.test_v2_runtime_integration import Stream, devices
        from tests.test_text_injector import MockInjectionBackend
        from voice_stt_client.core.v2_runtime import V2Runtime
        from voice_stt_client.core.v2_transport import V2TransportConfig
        from tests.test_v2_transport import until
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

        async def connector(*args, **kwargs):
            return socket
        runtime = V2Runtime(config_in(folder.name), connector=connector, http=http,
                            backend=MockInjectionBackend(),
                            transport_config=V2TransportConfig(ack_timeout=.1, command_retries=0,
                                                               bootstrap_timeout=.8))
        running = asyncio.create_task(runtime.run())

        async def cleanup():
            await runtime.shutdown()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        await until(lambda: runtime.is_ready or running.done())
        self.assertTrue(runtime.is_ready)
        hellos_before = sum(1 for wire in socket.sent
                            if isinstance(wire, str) and '"hello"' in wire)
        probe = await runtime.test_server_candidate(runtime.session.config.url, "/ws/v2")
        self.assertTrue(probe.success)
        self.assertTrue(probe.handshake_verified)
        hellos_after = sum(1 for wire in socket.sent
                           if isinstance(wire, str) and '"hello"' in wire)
        self.assertEqual(hellos_before, hellos_after)


if __name__ == "__main__":
    unittest.main()
