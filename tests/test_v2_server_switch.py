"""AP-04A: V2 server candidate test and explicit runtime server switch.

The production core is composed exactly as in the desktop (V2Runtime with
transport, mirror, settings, media, controls, results, feedback, queue).
Only the network (HTTP per origin, WebSocket per endpoint), audio device and
Win32 injection boundaries are fake. No production server, no real dictation,
no global hotkeys; every profile/config/history lives in a temp folder.
"""
import asyncio
from copy import deepcopy
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.config import AppConfig
from voice_stt_client.core.credential_store import CredentialStore
from voice_stt_client.core.settings_service import HttpResponse, SettingsError, SettingsHTTP
from voice_stt_client.core.settings_ui_service import ApplyChoice
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_runtime import V2Runtime, v2_endpoint
from voice_stt_client.core.v2_server_switch import (
    ServerProbeResult, ServerSwitchResult, normalize_server_candidate, same_endpoint)
from voice_stt_client.core.v2_transport import V2TransportConfig, V2TransportState
from tests.test_v2_settings_service import FakeHTTP, KEY, catalog_body
from tests.test_v2_runtime_integration import RuntimeSocket, Stream, config_in, devices
from tests.test_v2_mirror import A, B
from tests.test_v2_transport import close_error
from tests.test_text_injector import MockInjectionBackend


URL_A = 'wss://voice-stt-server.marcosudau.com/ws/v2'  # AP-FINAL-CONNECTION-R03: new default (WP10)
URL_B = 'wss://b.voice-stt.test:8443/ws/v2'
ORIGIN_A, ORIGIN_B = 'https://voice-stt-server.marcosudau.com', 'https://b.voice-stt.test:8443'
SECRET = 'synthetic-admin-key-A'
COMMIT_A, COMMIT_B = 'a' * 40, 'b' * 40
INSTANCE_B = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'


async def until(condition, timeout=4):
    async def poll():
        while not condition():
            await asyncio.sleep(.005)
    await asyncio.wait_for(poll(), timeout)


class ServerHTTP(FakeHTTP):
    """One origin's public/admin HTTP surface, recording key *presence* only."""
    def __init__(self, origin, commit, *, catalog_revision=1):
        super().__init__()
        self.origin = origin
        self.schema['serverCommit'] = self.server['serverCommit'] = commit
        self.catalog = catalog_body(catalog_revision)
        self.health = dict(ok=True, ready=True, sttReady=True, activeSessions=0)
        self.health_status = 200
        self.info = dict(schemaVersion=1, protocolVersion=2, serverVersion=self.schema['serverVersion'],
                         serverCommit=commit, identityStatus='complete', serverInstanceId=INSTANCE_B if commit == COMMIT_B else p.new_id())
        self.down = False
        self.delay = 0
        self.admin_requests = []
        # Presented key values (synthetic test sentinels only, never real
        # credentials) to prove cross-origin isolation per key, not just
        # per-request presence.
        self.admin_keys = []

    async def request(self, method, path, *, body=None, admin_key=None):
        if admin_key is not None:
            self.admin_requests.append((method, path))
            self.admin_keys.append(admin_key)
        if self.down:
            raise SettingsError('http_unavailable')
        if self.delay:
            await asyncio.sleep(self.delay)
        if path == '/health':
            self.calls.append((method, path, None))
            return HttpResponse(self.health_status, deepcopy(self.health) if self.health_status == 200 else {})
        if path == '/api/v2/info':
            self.calls.append((method, path, None))
            return HttpResponse(404, {}) if self.info is None else HttpResponse(200, deepcopy(self.info))
        return await super().request(method, path, body=body, admin_key=admin_key)


class ServerSocket(RuntimeSocket):
    def __init__(self, commit, **kwargs):
        super().__init__(**kwargs)
        self.commit = commit

    def push(self, value):
        if isinstance(value, dict) and value.get('type') in ('hello.accepted', 'session.snapshot'):
            # Hello and every snapshot carry the same server identity.
            value = deepcopy(value)
            value['serverCommit'] = self.commit
            if 'snapshot' in value:
                value['snapshot']['serverCommit'] = self.commit
        super().push(value)


class FakeServer:
    def __init__(self, url, origin, commit, **kwargs):
        self.url, self.commit = url, commit
        self.http = ServerHTTP(origin, commit, **kwargs)
        self.sockets = []
        self.mode = 'ok'
        self.hello_commit = commit
        self.socket_hook = None

    def connect(self):
        if self.mode == 'down':
            raise OSError('synthetic connection refused')
        socket = ServerSocket(self.hello_commit)
        if self.mode == 'silent':
            socket.send = self._silent(socket)
        elif self.mode == 'close_4400':
            socket.hook = None
            original = socket.send
            async def reject(wire):
                if isinstance(wire, str) and json.loads(wire)['type'] == 'hello':
                    socket.inbox.put_nowait(close_error(4400))
                    return
                await original(wire)
            socket.send = reject
        if self.socket_hook:
            socket.hook = self.socket_hook(socket)
        self.sockets.append(socket)
        return socket

    @staticmethod
    def _silent(socket):
        async def send(wire):
            socket.sent.append(wire)  # Never admits; recv waits.
        return send

    @property
    def live(self):
        return [s for s in self.sockets if not s.closed]


class World:
    def __init__(self):
        self.a = FakeServer(URL_A, ORIGIN_A, COMMIT_A)
        self.b = FakeServer(URL_B, ORIGIN_B, COMMIT_B, catalog_revision=7)
        self.servers = {URL_A: self.a, URL_B: self.b}
        self.http_created = []

    async def connector(self, url, **kwargs):
        server = self.servers.get(url)
        if server is None:
            raise OSError('synthetic unknown host')
        return server.connect()

    def http_factory(self, url):
        self.http_created.append(url)
        server = self.servers.get(url)
        if server is None:
            http = ServerHTTP(SettingsHTTP(url).origin, 'unknown')
            http.down = True
            return http
        return server.http


class FakeVault:
    def __init__(self):
        self.calls = []
        self.values = {}
    def read(self, target):
        self.calls.append(('read', target)); return self.values.get(target)
    def write(self, target, key):
        self.calls.append(('write', target)); self.values[target] = key
    def delete(self, target):
        self.calls.append(('delete', target)); self.values.pop(target, None)


class Harness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        for target, kwargs in (
            ('sounddevice.query_devices', dict(side_effect=devices)),
            ('sounddevice.check_input_settings', {}), ('sounddevice.InputStream', dict(new=Stream))):
            active = patch(target, **kwargs)
            active.start(); self.addCleanup(active.stop)
        self.world = World()

    def runtime(self, config=None, profile=None, **kwargs):
        config = config or config_in(self.folder.name, profile)
        backend = MockInjectionBackend()
        url = config.server.url
        runtime = V2Runtime(config, connector=self.world.connector, http=self.world.http_factory(url),
            backend=backend, http_factory=self.world.http_factory,
            transport_config=V2TransportConfig(url=url, ack_timeout=.1, command_retries=0, bootstrap_timeout=.8),
            **dict(dict(switch_timeout=2, switch_wait_timeout=.5, probe_timeout=1), **kwargs))
        return runtime, backend

    async def start(self, config=None, profile=None, **kwargs):
        runtime, backend = self.runtime(config, profile, **kwargs)
        running = asyncio.create_task(runtime.run())
        async def cleanup():
            await runtime.shutdown()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        await until(lambda: runtime.is_ready or running.done())
        if running.done():
            await running
        await until(lambda: runtime.media._gate)
        self.running = running
        return runtime, backend

    def persisted(self):
        return AppConfig.load(Path(self.folder.name) / 'config.yaml')

    def socket_a(self):
        return self.world.a.sockets[-1]

    async def open_input(self, runtime, aid=A):
        socket = self.world.servers[runtime.session.config.url].sockets[-1]
        socket.start_activation(aid)
        await until(lambda: runtime.mirror.mirror.view.input.activation_id == aid)
        return socket


class Candidate(unittest.TestCase):
    def test_normalization_matrix(self):
        valid = {
            'wss://Example.COM:443/': 'wss://example.com/ws/v2',
            'wss://example.com/ws/v2': 'wss://example.com/ws/v2',
            ' wss://example.com:8443 ': 'wss://example.com:8443/ws/v2',
            'ws://127.0.0.1:8000': 'ws://127.0.0.1:8000/ws/v2',
            'ws://localhost:80/': 'ws://localhost/ws/v2',
            'ws://[::1]:9000/ws/v2': 'ws://[::1]:9000/ws/v2',
            'wss://bücher.example:8443': 'wss://xn--bcher-kva.example:8443/ws/v2',
        }
        for raw, url in valid.items():
            with self.subTest(raw=raw):
                candidate = normalize_server_candidate(raw)
                self.assertEqual(candidate.url, url)
                self.assertEqual(candidate.health_url, candidate.origin + '/health')
                self.assertEqual(SettingsHTTP(candidate.url).origin, candidate.origin)
        invalid = {
            'ws://example.com': 'tls_required', 'http://example.com': 'invalid_scheme',
            'https://example.com': 'invalid_scheme', 'wss://user:pw@example.com': 'credentials_forbidden',
            'wss://example.com/?token=x': 'query_or_fragment_forbidden', 'wss://example.com/#f': 'query_or_fragment_forbidden',
            'wss://example.com/ws/transcribe': 'legacy_endpoint_not_supported', 'wss://example.com/api': 'unsupported_route',
            'wss://example.com:0': 'invalid_port', 'wss://example.com:70000': 'invalid_port',
            'wss://example.com:x': 'invalid_port', 'wss:///ws/v2': 'invalid_host', '': 'invalid_candidate',
            'wss://exa mple.com': 'invalid_candidate', 'wss://a..b': 'invalid_host',
        }
        for raw, code in invalid.items():
            with self.subTest(raw=raw), self.assertRaises(SettingsError) as caught:
                normalize_server_candidate(raw)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn('token', str(caught.exception))
        for route, code in (('/ws/transcribe', 'legacy_endpoint_not_supported'), ('/ws/v3', 'unsupported_route'),
                            ('ws/v2', 'unsupported_route')):
            with self.subTest(route=route), self.assertRaises(SettingsError) as caught:
                normalize_server_candidate('wss://example.com', route)
            self.assertEqual(caught.exception.code, code)
        self.assertTrue(same_endpoint('wss://VOICE-STT-Server.marcosudau.com:443/ws/v2', URL_A))
        self.assertFalse(same_endpoint(URL_A, URL_B))

    def test_probe_routes_are_get_only_and_keyless(self):
        http = SettingsHTTP(URL_B)
        async def check():
            for method, kwargs in (('PATCH', {}), ('POST', {}), ('GET', dict(admin_key=SECRET))):
                with self.assertRaises(SettingsError) as caught:
                    await http.request(method, '/health', **kwargs)
                self.assertEqual(caught.exception.code, 'unsupported_http_route')
        asyncio.run(check())


class Probe(Harness):
    def unchanged(self, runtime, before):
        self.assertEqual((runtime.session.generation, runtime.session.config.url, runtime.settings.http.origin,
                          runtime.config.server.url, runtime.settings.catalog.revision), before)
        self.assertTrue(runtime.is_ready)
        self.assertEqual(self.persisted().server.url if Path(self.folder.name, 'config.yaml').exists() else URL_A, URL_A)

    def state(self, runtime):
        return (runtime.session.generation, runtime.session.config.url, runtime.settings.http.origin,
                runtime.config.server.url, runtime.settings.catalog.revision)

    async def test_ready_probe_reports_identity_liveness_readiness_without_side_effects(self):
        r, _ = await self.start()
        before = self.state(r)
        result = await r.test_server_candidate('wss://B.voice-stt.test:8443')
        self.assertIsInstance(result, ServerProbeResult)
        self.assertTrue(result.success, result)
        self.assertEqual((result.status, result.candidate, result.origin), ('ready', URL_B, ORIGIN_B))
        self.assertEqual((result.live, result.healthy, result.ready), (True, True, True))
        self.assertEqual(dict(result.identity), dict(protocolVersion=2, serverVersion=self.world.b.http.schema['serverVersion'],
            serverCommit=COMMIT_B, serverInstanceId=INSTANCE_B, identityStatus='complete'))
        self.assertEqual((result.catalog_revision, result.repairs, result.same_endpoint, result.handshake_verified),
                         (7, (), False, True))
        # One throwaway WebSocket for the admission proof (closed afterwards),
        # no admin key, no write: otherwise only idempotent public GETs.
        self.assertEqual(len(self.world.b.sockets), 1)
        self.assertEqual(self.world.b.live, [])
        self.assertTrue(self.world.b.sockets[0].closed)
        self.assertEqual(self.world.b.http.admin_requests, [])
        self.assertEqual({method for method, _, _ in self.world.b.http.calls}, {'GET'})
        self.assertNotIn(SECRET, repr(result))
        self.unchanged(r, before)

    async def test_failed_probes_leave_session_and_configuration_unchanged(self):
        r, _ = await self.start()
        before = self.state(r)
        b = self.world.b.http
        cases = []
        def case(name, status, error, setup, teardown):
            cases.append((name, status, error, setup, teardown))
        case('unreachable', 'unreachable', 'http_unavailable', lambda: setattr(b, 'down', True), lambda: setattr(b, 'down', False))
        case('health_503', 'not_live', 'health_http_503', lambda: setattr(b, 'health_status', 503), lambda: setattr(b, 'health_status', 200))
        case('not_ready', 'not_ready', 'server_not_ready', lambda: b.health.update(ready=False), lambda: b.health.update(ready=True))
        case('stt_not_ready', 'not_ready', 'server_not_ready', lambda: b.health.update(sttReady=False), lambda: b.health.update(sttReady=True))
        case('unhealthy', 'not_ready', 'server_unhealthy', lambda: b.health.update(ok=False), lambda: b.health.update(ok=True))
        case('bad_health', 'not_live', 'invalid_health', lambda: b.health.update(ready='yes'), lambda: b.health.update(ready=True))
        case('protocol', 'protocol_incompatible', 'protocol_incompatible',
             lambda: b.schema.update(protocolVersion=3), lambda: b.schema.update(protocolVersion=2))
        case('info_protocol', 'protocol_incompatible', 'protocol_incompatible',
             lambda: b.info.update(protocolVersion=1), lambda: b.info.update(protocolVersion=2))
        case('identity', 'metadata_invalid', 'server_identity_changed',
             lambda: b.info.update(serverCommit='other'), lambda: b.info.update(serverCommit=COMMIT_B))
        case('schema', 'metadata_invalid', 'incomplete_schema',
             lambda: setattr(b, 'saved', b.schema.update(settings=b.schema['settings'][:1]) or deepcopy(self.world.a.http.schema['settings'])),
             lambda: b.schema.update(settings=b.saved))
        case('timeout', 'unreachable', 'probe_timeout', lambda: setattr(b, 'delay', 1.5), lambda: setattr(b, 'delay', 0))
        for name, status, error, setup, teardown in cases:
            with self.subTest(case=name):
                setup()
                try:
                    result = await r.test_server_candidate(URL_B)
                finally:
                    teardown()
                self.assertFalse(result.success)
                self.assertEqual((result.status, result.error), (status, error))
                self.assertEqual(self.world.b.sockets, [])
                self.unchanged(r, before)
        invalid = await r.test_server_candidate('ws://b.voice-stt.test')
        self.assertEqual((invalid.success, invalid.status, invalid.error), (False, 'invalid_candidate', 'tls_required'))
        # A server without the optional info route stays testable; identity from schema.
        b.info = None
        result = await r.test_server_candidate(URL_B)
        self.assertTrue(result.success)
        self.assertIsNone(result.identity['serverInstanceId'])
        self.assertEqual(result.identity['serverCommit'], COMMIT_B)

    async def test_foreign_profile_values_are_not_transferred_to_b(self):
        """AP-FINAL-CONNECTION-R03 (WP7): A's session values never reach B.

        Before R03 A's profile was carried to B and the probe listed the
        values B cannot accept. Now an unknown B gets its server defaults;
        A's values stay untouched and nothing is stored for B.
        """
        r, _ = await self.start(profile=V2Profile(manual=True, wake_word=True, wake_word_ids=['hey_jarvis'],
                                                  desired_settings={KEY: 4000}))
        b = self.world.b.http
        b.catalog['wakeWords'] = [w for w in b.catalog['wakeWords'] if w['id'] != 'hey_jarvis']
        for entry in b.schema['settings']:
            if entry['key'] == KEY:
                entry['constraints'] = dict(entry['constraints'], max=3000)
        profile = deepcopy(r.settings.profile)
        result = await r.test_server_candidate(URL_B)
        self.assertEqual((result.success, result.status, result.live, result.ready), (True, 'ready', True, True))
        self.assertEqual(result.profile_source, 'server_default')
        self.assertFalse(result.repairs)
        self.assertEqual(r.settings.profile, profile)
        self.assertEqual(r.session.config.url, URL_A)
        # Exactly one throwaway admission socket, closed again afterwards.
        self.assertEqual(len(self.world.b.sockets), 1)
        self.assertEqual(self.world.b.live, [])
        self.assertTrue(self.world.b.sockets[0].closed)


class Switch(Harness):
    async def test_a_to_b_rebinds_everything_persists_and_reopens_on_b(self):
        r, _ = await self.start()
        old_binding, old_http, generation = r.session.binding, r.settings.http, r.session.generation
        result = await r.switch_server('wss://b.voice-stt.test:8443/', context=r.server_switch_context())
        self.assertIsInstance(result, ServerSwitchResult)
        self.assertEqual((result.success, result.status, result.error), (True, 'switched', None), result)
        self.assertEqual((result.connected_url, result.persisted_url), (URL_B, URL_B))
        self.assertEqual(result.identity['serverCommit'], COMMIT_B)
        self.assertTrue(r.is_ready)
        self.assertGreater(r.session.generation, generation)
        self.assertIsNot(r.session.binding, old_binding)
        self.assertEqual((r.session.config.url, r.settings.http.origin), (URL_B, ORIGIN_B))
        self.assertIsNot(r.settings.http, old_http)
        self.assertEqual(r.settings.catalog.revision, 7)
        self.assertEqual(r.logs._server_config.url, URL_B)
        self.assertEqual(self.world.a.live, [])
        self.assertEqual(len(self.world.b.live), 1)
        self.assertEqual((r.config.server.url, r.config.server.health_url), (URL_B, ORIGIN_B + '/health'))
        persisted = self.persisted()
        self.assertEqual((persisted.server.url, persisted.server.health_url), (URL_B, ORIGIN_B + '/health'))
        # Session values live in the server profile, never in config.yaml (WP7).
        self.assertNotIn('manual', persisted.v2_profile or {})
        # Other local preferences survive unchanged.
        self.assertEqual(persisted.overlay, r.config.overlay)
        self.assertEqual(persisted.history.persistent.db_path, r.config.history.persistent.db_path)
        # Old origin is not contacted any more by session settings.
        calls_a = len(self.world.a.http.calls)
        await r.settings.apply_session()
        self.assertEqual(len(self.world.a.http.calls), calls_a)
        # A dictation works on B.
        await until(lambda: r.media._gate)
        self.assertTrue((await r.primary_dictation_action()).success)
        self.assertEqual(self.world.b.live[0].activation_count, 1)
        await r.shutdown(); await self.running
        # Reopen: a new runtime from the persisted file starts on B.
        reopened = AppConfig.load(Path(self.folder.name) / 'config.yaml')
        r2, _ = await self.start(config=reopened)
        self.assertEqual(r2.session.config.url, URL_B)
        self.assertTrue(r2.is_ready)
        # Probe socket (closed) + session socket of r, session socket of r2.
        self.assertEqual(len(self.world.b.sockets), 3)
        self.assertEqual(len(self.world.b.live), 1)

    async def test_same_server_is_plain_reconnect(self):
        r, _ = await self.start()
        generation = r.session.generation
        result = await r.switch_server('wss://VOICE-STT-Server.marcosudau.com:443', context=r.server_switch_context())
        self.assertEqual((result.success, result.status), (True, 'same_server'))
        await until(lambda: r.is_ready and r.session.generation > generation)
        self.assertEqual(r.session.config.url, URL_A)
        self.assertEqual(self.world.b.sockets, [])
        self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
        # Open input: same guard as reconnect_server, no silent destruction.
        await self.open_input(r)
        blocked = await r.switch_server(URL_A, context=r.server_switch_context())
        self.assertEqual((blocked.success, blocked.status), (False, 'apply_choice_required'))
        self.assertEqual(r.mirror.mirror.view.input.activation_id, A)
        # The existing reconnect keeps working.
        self.assertEqual((await r.reconnect_server()).status, 'apply_choice_required')

    async def test_open_input_requires_bound_decision_then_cancel(self):
        r, _ = await self.start()
        socket = await self.open_input(r)
        stale = await r.switch_server(URL_B)
        self.assertEqual(stale.status, 'apply_context_changed')
        context = r.server_switch_context()
        self.assertEqual(context.activation_id, A)
        required = await r.switch_server(URL_B, context=context)
        self.assertEqual((required.status, required.context), ('activation_choice_required', context))
        deferred = await r.switch_server(URL_B, context=context, choice=ApplyChoice.DEFER)
        self.assertEqual(deferred.status, 'deferred')
        invalid = await r.switch_server(URL_B, context=context, choice='explode')
        self.assertEqual(invalid.status, 'invalid_choice')
        for result in (stale, required, deferred, invalid):
            self.assertFalse(result.success)
        self.assertEqual((r.session.config.url, r.mirror.mirror.view.input.activation_id), (URL_A, A))
        # Guard rejections happen before any session: only closed probe sockets.
        self.assertEqual(self.world.b.live, [])
        self.assertTrue(all(socket.closed for socket in self.world.b.sockets))
        self.assertEqual(r.controls.pause_view.desired_manual, False)
        result = await r.switch_server(URL_B, context=context, choice='cancel', drain_choice='discard')
        self.assertEqual(result.status, 'switched', result)
        actions = [(c['action'], c.get('activationId')) for c in socket.commands if c['type'] == p.CommandType.ACTIVATION]
        self.assertEqual(actions, [('cancel', A)])
        # Desired run pauses are restored for B, not left suppressed.
        self.assertEqual((r.controls.pause_view.desired_manual, r.controls.pause_view.desired_wake_word), (False, False))
        await until(lambda: dict(r.mirror.mirror.view.trigger['suppressed']) == dict(manual=False, wakeWord=False))

    async def test_finish_waits_for_actual_final_injected_exactly_once(self):
        r, backend = await self.start()
        socket = await self.open_input(r)
        socket.emit_event(p.EventType.RECORDING_STARTED)
        context = r.server_switch_context()
        task = asyncio.create_task(r.switch_server(URL_B, context=context, choice=ApplyChoice.FINISH, drain_choice='wait'))
        await until(lambda: any(c.get('action') == 'finish' for c in socket.commands))
        await asyncio.sleep(.05)
        self.assertFalse(task.done())
        # No session on B yet: only the closed admission-probe socket.
        self.assertEqual(self.world.b.live, [])
        self.assertTrue(all(socket.closed for socket in self.world.b.sockets))
        final = socket.emit_event(p.EventType.COMPLETED, text='synthetic final A')
        socket.emit_event(p.EventType.ACTIVATION_COMPLETED, acceptedSegmentCount=1, terminalSegmentCount=1)
        result = await task
        self.assertEqual(result.status, 'switched', result)
        await until(lambda: len(backend.set_calls) == 1)
        # A replayed old final cannot reach the new binding or inject again.
        socket.push(final.to_mapping())
        await asyncio.sleep(.05)
        self.assertEqual(len(backend.set_calls), 1)
        self.assertEqual(len(r.get_recent_entries()), 1)

    async def test_open_drain_requires_choice_wait_times_out_then_discard(self):
        r, backend = await self.start()
        socket = await self.open_input(r)
        socket.emit_event(p.EventType.RECORDING_STARTED)
        socket.finish()
        await until(lambda: r.server_switch_context().drain_ids == (A,))
        context = r.server_switch_context()
        required = await r.switch_server(URL_B, context=context)
        self.assertEqual(required.status, 'drain_choice_required')
        waited = await r.switch_server(URL_B, context=context, drain_choice='wait')
        self.assertEqual((waited.success, waited.status), (False, 'drain_pending_retry'))
        self.assertEqual(r.session.config.url, URL_A)
        self.assertTrue(r.is_ready)
        await until(lambda: r.controls.pause_view.confirmed_manual is False)
        # Drain guard happens before any session: only closed probe sockets.
        self.assertEqual(self.world.b.live, [])
        self.assertTrue(all(socket.closed for socket in self.world.b.sockets))
        result = await r.switch_server(URL_B, context=r.server_switch_context(), drain_choice='discard')
        self.assertEqual(result.status, 'switched')
        self.assertEqual(backend.set_calls, [])

    async def test_parallel_and_stale_requests_are_rejected(self):
        r, _ = await self.start()
        self.world.b.http.delay = .1
        context = r.server_switch_context()
        first = asyncio.create_task(r.switch_server(URL_B, context=context))
        await asyncio.sleep(0)
        second = await r.switch_server(URL_B, context=context)
        self.assertEqual(second.status, 'server_switch_in_progress')
        self.assertEqual((await r.reconnect_server()).status, 'server_switch_in_progress')
        candidate = deepcopy(r.config); candidate.overlay.enabled = not candidate.overlay.enabled
        self.assertEqual((await r.apply_runtime_config(candidate)).status, 'server_switch_in_progress')
        r.persist_profile = lambda profile: None
        with self.assertRaises(SettingsError) as caught:
            await r._persist(r.settings.profile)
        self.assertEqual(caught.exception.code, 'server_switch_in_progress')
        self.assertEqual((await first).status, 'switched')
        self.assertEqual(r.session.config.url, URL_B)
        # A context captured on A is stale for the B connection.
        back = await r.switch_server(URL_A, context=context)
        self.assertEqual(back.status, 'apply_context_changed')
        # A stale local config candidate (built on A) cannot silently revert B.
        old = deepcopy(r.config); old.server.url = URL_A
        self.assertEqual((await r.apply_runtime_config(old)).status, 'v2_settings_required')
        self.assertEqual(self.persisted().server.url, URL_B)

    async def test_admin_lease_catalog_and_credentials_are_origin_bound(self):
        r, _ = await self.start()
        vault = FakeVault()
        lease = r.settings_ui_session()
        lease.store = CredentialStore(vault)
        await lease.load()
        view = await lease.verify(SECRET, remember=True)
        self.assertTrue(view.admin_verified)
        self.assertEqual(self.world.a.http.admin_requests, [('PATCH', '/api/v2/settings/server')])
        self.assertEqual(r.settings.catalog.revision, 1)
        result = await r.switch_server(URL_B, context=r.server_switch_context())
        self.assertEqual(result.status, 'switched')
        self.assertFalse(lease.active)
        self.assertIsNone(lease._key)
        with self.assertRaises(SettingsError) as caught:
            await lease.patch_server({'wakeWord.cooldownMs': 1})
        self.assertEqual(caught.exception.code, 'dialog_closed')
        # Even a direct call bound to A's origin never reaches B with A's key.
        with self.assertRaises(SettingsError) as caught:
            await r.settings.verify_admin(SECRET, origin=ORIGIN_A)
        self.assertEqual(caught.exception.code, 'server_origin_changed')
        self.assertEqual(self.world.b.http.admin_requests, [])
        # B's catalog/revision/schema were loaded from B; old cache dropped.
        self.assertEqual(r.settings.catalog.revision, 7)
        self.assertEqual(r.settings.server_revision, self.world.b.http.server['settingsRevision'])
        # The saved A credential is not deleted; a fresh B lease does not see it.
        self.assertNotIn('delete', [call for call, _ in vault.calls])
        fresh = r.settings_ui_session()
        fresh.store = CredentialStore(vault)
        view = await fresh.load_credential()
        self.assertEqual((view.origin, view.credential_saved, view.admin_verified), (ORIGIN_B, False, False))
        self.assertEqual(len(vault.values), 1)
        # A distinct B key is verified and used only on B; A's key never
        # reaches B and vice versa (per-origin credentials, per-key proof).
        secret_b = 'synthetic-b-admin-key'
        view = await fresh.verify(secret_b, remember=True)
        self.assertTrue(view.admin_verified)
        self.assertEqual(self.world.a.http.admin_keys, [SECRET])
        self.assertEqual(self.world.b.http.admin_keys, [secret_b])
        self.assertNotIn(SECRET, self.world.b.http.admin_keys)
        self.assertNotIn(secret_b, self.world.a.http.admin_keys)
        self.assertEqual(len(vault.values), 2)

    async def test_admin_transaction_in_flight_finishes_on_old_origin_before_rebind(self):
        r, _ = await self.start()
        lease = r.settings_ui_session()
        lease.store = CredentialStore(FakeVault())
        await lease.load()
        gate = asyncio.Event()
        async def hold(method, path):
            if method == 'PATCH':
                await gate.wait()
        self.world.a.http.hook = hold
        verify = asyncio.create_task(lease.verify(SECRET))
        await until(lambda: any(c[0] == 'PATCH' for c in self.world.a.http.calls))
        switch = asyncio.create_task(r.switch_server(URL_B, context=r.server_switch_context()))
        await asyncio.sleep(.1)
        self.assertEqual(r.session.config.url, URL_A)  # rebind waits for the admin lock
        gate.set()
        outcomes = await asyncio.gather(verify, switch, return_exceptions=True)
        self.assertEqual(outcomes[1].status, 'switched')
        self.assertEqual(self.world.b.http.admin_requests, [])

    async def test_audit_record_is_secret_and_endpoint_free(self):
        from voice_stt_client.core.observability.ingress import ObservabilityIngress
        ingress = ObservabilityIngress(instance_id='ap04a-switch-audit', level='DEBUG')
        r, _ = await self.start(observability=ingress)
        lease = r.settings_ui_session()
        lease.store = CredentialStore(FakeVault())
        await lease.load()
        await lease.verify(SECRET)
        self.world.b.mode = 'down'
        failed = await r.switch_server(URL_B, context=r.server_switch_context())
        self.world.b.mode = 'ok'
        switched = await r.switch_server(URL_B, context=r.server_switch_context())
        # The unreachable target is rejected by the admission probe before
        # any switch begins (no rollback needed for a switch that never ran).
        self.assertEqual((failed.status, switched.status), ('candidate_rejected', 'switched'))
        records = [x for x in ingress.drain(4096, 0.0) if x.type == 'client.connection.server_switch']
        self.assertEqual([(x.details['status'], x.details['success']) for x in records],
                         [('candidate_rejected', False), ('switched', True)])
        self.assertEqual({x.channel for x in records}, {'audit'})
        text = repr([dict(x.details) for x in records])
        for forbidden in (SECRET, 'voice-stt.test', 'marcosudau', 'wss://'):
            self.assertNotIn(forbidden, text)


class Failure(Harness):
    async def assert_rolled_back(self, r, result, error):
        self.assertEqual((result.success, result.status, result.error), (False, 'rolled_back', error), result)
        self.assertIsNone(result.rollback_error)
        self.assertEqual((result.connected_url, result.persisted_url), (URL_A, URL_A))
        self.assertTrue(r.is_ready)
        self.assertEqual((r.session.config.url, r.settings.http.origin, r.config.server.url), (URL_A, ORIGIN_A, URL_A))
        self.assertEqual(r.logs._server_config.url, URL_A)
        self.assertEqual(r.settings.catalog.revision, 1)
        self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
        self.assertEqual(len(self.world.a.live), 1)
        self.assertEqual(self.world.b.live, [])
        await until(lambda: r.media._gate)
        self.assertTrue((await r.primary_dictation_action()).success)

    async def test_failure_at_each_phase_rolls_back_to_a(self):
        phases = {
            'hello_identity_changed': (lambda b: setattr(b, 'hello_commit', 'commit-other'), 'server_identity_changed'),
            # Unknown bootstrap outcome recycles the socket: transport BACKOFF.
            'bootstrap_lost': (lambda b: setattr(b, 'socket_hook', lambda s: self.drop_suppression(s)), 'bootstrap_outcome_unknown'),
            'preflight_metadata': (self.fail_metadata_after_probe, 'invalid_metadata'),
        }
        for name, (setup, error) in phases.items():
            with self.subTest(phase=name):
                self.world = World()
                setup(self.world.b)
                r, _ = await self.start()
                profile = deepcopy(r.settings.profile)
                result = await r.switch_server(URL_B, context=r.server_switch_context())
                await self.assert_rolled_back(r, result, error)
                self.assertEqual(r.settings.profile, profile)
                await r.shutdown(); await self.running

    async def test_probe_rejects_unadmittable_target_before_any_switch(self):
        """R04 §3: the admission probe rejects before a switch/rollback begins."""
        phases = {
            'connect_refused': (lambda b: setattr(b, 'mode', 'down'), 'network_lost'),
            # NOTE: the World fake raises a generic OSError (→ network_lost);
            # a real refused TCP handshake classifies as connection_refused
            # (see the handshake unit tests and the real-server p3 phase).
            'handshake_close_4400': (lambda b: setattr(b, 'mode', 'close_4400'), 'invalid_hello'),
            'admission_timeout': (lambda b: setattr(b, 'mode', 'silent'), 'hello_timeout'),
        }
        for name, (setup, error) in phases.items():
            with self.subTest(phase=name):
                self.world = World()
                setup(self.world.b)
                r, _ = await self.start()
                before = (r.session.generation, r.session.config.url, r.settings.http.origin,
                          r.config.server.url, r.settings.catalog.revision)
                result = await r.switch_server(URL_B, context=r.server_switch_context())
                self.assertEqual((result.success, result.status, result.error),
                                 (False, 'candidate_rejected', error), result)
                self.assertIsNone(result.rollback_error)
                self.assertEqual((r.session.generation, r.session.config.url, r.settings.http.origin,
                                  r.config.server.url, r.settings.catalog.revision), before)
                self.assertTrue(r.is_ready)
                self.assertEqual(len(self.world.a.live), 1)
                self.assertEqual(self.world.b.live, [])
                self.assertTrue(all(socket.closed for socket in self.world.b.sockets))
                self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
                await r.shutdown(); await self.running

    @staticmethod
    def fail_metadata_after_probe(server):
        reads = []
        async def hook(method, path):
            if path.endswith('wake-words'):
                reads.append(path)
                if len(reads) > 1:  # The probe passed; the apply preflight fails.
                    raise SettingsError('invalid_catalog')
        server.http.hook = hook

    @staticmethod
    def drop_suppression(socket):
        async def hook(command):
            if command['type'] == p.CommandType.SUPPRESSION:
                socket.drop = p.CommandType.SUPPRESSION
        return hook

    async def test_persistence_failure_after_admission_rolls_back(self):
        r, _ = await self.start()
        with patch.object(AppConfig, 'save_user', side_effect=OSError('synthetic disk failure')):
            result = await r.switch_server(URL_B, context=r.server_switch_context())
        await self.assert_rolled_back(r, result, 'persistence_failed')
        self.assertEqual(len(self.world.b.sockets), 2)
        self.assertTrue(all(socket.closed for socket in self.world.b.sockets))

    async def test_rollback_failure_is_reported_and_reconnect_continues(self):
        r, _ = await self.start()
        active, state = self.fail_for(r.logs, 'update_config', lambda s: s.url == URL_A,
                                      'synthetic event-stream restore failure')
        with active, patch.object(AppConfig, 'save_user', side_effect=OSError('synthetic disk failure')):
            result = await r.switch_server(URL_B, context=r.server_switch_context())
        self.assertEqual((result.success, result.status, result.error, result.rollback_error),
                         (False, 'rollback_failed', 'persistence_failed', 'endpoint_restore_failed'))
        self.assertEqual((result.connected_url, result.persisted_url), (None, URL_A))
        self.assertFalse(r.is_ready)
        self.assertIsNotNone(r._restore_pending)
        self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
        # While the restore stays broken, explicit retries report honestly.
        with active:
            again = await r.reconnect_server()
            self.assertEqual((again.success, again.status), (False, 'endpoint_restore_failed'))
            again = await r.switch_server(URL_B, context=r.server_switch_context())
            self.assertEqual((again.success, again.status, again.rollback_error),
                             (False, 'rollback_failed', 'endpoint_restore_failed'))
            self.assertTrue(r._runner.done())
        # Recovery needs one explicit reconnect (the transport stays stopped
        # while the restore is broken; nothing claims a half-bound session).
        state['on'] = False
        recovered = await r.reconnect_server()
        self.assertTrue(recovered.success, recovered)
        await until(lambda: r.is_ready, timeout=8)
        self.assertEqual(r.session.config.url, URL_A)
        self.assertIsNone(r._restore_pending)

    async def test_unconnected_source_switches_and_failed_target_reports_honestly(self):
        self.world.a.mode = 'down'
        r, _ = self.runtime()
        running = asyncio.create_task(r.run())
        async def cleanup():
            await r.shutdown()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        await until(lambda: r.session.status.state == V2TransportState.BACKOFF)
        context = r.server_switch_context()
        await until(lambda: r.session.generation > context.generation, timeout=4)  # backoff advanced
        result = await r.switch_server(URL_B, context=context)
        self.assertEqual(result.status, 'switched', result)
        self.assertTrue(r.is_ready)
        self.assertEqual(self.persisted().server.url, URL_B)

    async def test_legacy_profile_from_red_preflight_rolls_back_then_switches_atomically(self):
        source, target = self.world.a, self.world.b
        source.http.info = None
        source.http.overrides["/api/v2/settings/schema"] = HttpResponse(404, {})
        target.mode = "close_4400"
        config = config_in(self.folder.name)
        configured = URL_A.replace("/ws/v2", "/ws/transcribe")
        config.server.url = configured
        config.v2_profile = None
        config._v2_migration_source = {"session": {"mode": "hotkey", "wake_words": ""}}
        runtime = V2Runtime(config, connector=self.world.connector, http=source.http,
            http_factory=self.world.http_factory, backend=MockInjectionBackend(),
            transport_config=V2TransportConfig(url=v2_endpoint(configured), backoff_initial=.05),
            switch_timeout=1)
        running = asyncio.create_task(runtime.run())
        self.addAsyncCleanup(runtime.shutdown)
        await until(lambda: runtime.session.status.state == V2TransportState.BACKOFF)
        view = runtime.get_snapshot()
        self.assertEqual((view.configured_endpoint, view.attempted_endpoint, view.confirmed_endpoint),
                         (configured, URL_A, None))
        self.assertEqual(view.connection_issue.code, "v2_route_unavailable")
        self.assertTrue(view.connection_error)
        lease = runtime.settings_ui_session()
        self.assertFalse(lease.view().connected_ready)
        self.assertTrue(lease.active)
        result = await runtime.switch_server(URL_B, context=runtime.server_switch_context())
        self.assertEqual((result.status, result.error, result.rollback_error),
                         ("candidate_rejected", "invalid_hello", None))
        self.assertEqual((result.connected_url, result.persisted_url), (None, configured))
        self.assertEqual((result.connected_url, result.persisted_url), (None, configured))
        self.assertFalse(Path(self.folder.name, "config.yaml").exists())
        self.assertFalse(runtime._runner.done())
        self.assertTrue(lease.active)
        target.mode = "ok"
        result = await runtime.switch_server(URL_B, context=runtime.server_switch_context())
        self.assertEqual(result.status, "switched", result)
        view = runtime.get_snapshot()
        self.assertEqual((view.configured_endpoint, view.attempted_endpoint, view.confirmed_endpoint),
                         (URL_B, URL_B, URL_B))
        self.assertIsNone(view.connection_issue)
        self.assertEqual(self.persisted().server.url, URL_B)
        self.assertFalse(lease.active)
        self.assertTrue(all(socket.closed for socket in target.sockets[:-1]))
        await runtime.shutdown()
        await running

    async def test_offline_profile_repair_restarts_hello_and_reaches_runtime_ready(self):
        config = config_in(self.folder.name, V2Profile(wake_word=True, wake_word_ids=["not-installed"]))
        runtime, _ = self.runtime(config)
        runtime.persist_profile = lambda _: None
        running = asyncio.create_task(runtime.run())
        self.addAsyncCleanup(runtime.shutdown)
        await until(lambda: runtime.session.status.state == V2TransportState.BACKOFF)
        self.assertEqual(runtime.get_snapshot().connection_issue.code, "profile_repair_required")
        self.assertEqual(self.world.a.sockets, [])
        lease = runtime.settings_ui_session()
        profile = asdict(runtime.settings.profile)
        profile.update(wake_word=False, wake_word_ids=[])
        await lease.apply_profile(profile, lease.context())
        await until(lambda: runtime.is_ready)
        self.assertIsNone(runtime.get_snapshot().connection_issue)
        self.assertEqual(runtime.get_snapshot().confirmed_endpoint, URL_A)
        await runtime.shutdown()
        await running

    async def test_internal_core_failure_claims_no_retry(self):
        runtime, _ = self.runtime()
        async def unexpected(*args, **kwargs):
            raise RuntimeError("synthetic-secret")
        runtime.session._connector = unexpected
        await asyncio.wait_for(runtime.run(), 4)
        view = runtime.get_snapshot()
        self.assertTrue(view.connection_error)
        self.assertEqual(view.connection_issue.code, "core_failure")
        self.assertEqual(view.connection.retry, "idle")
        self.assertIsNone(view.connection.retry_delay)
        self.assertNotIn("synthetic-secret", repr(view))

    async def test_unreadable_profile_remains_visible_without_connecting_or_claiming_retry(self):
        config = config_in(self.folder.name)
        config.v2_profile = {"schema_version": 999}
        runtime, _ = self.runtime(config)
        running = asyncio.create_task(runtime.run())
        self.addAsyncCleanup(runtime.shutdown)
        await until(lambda: runtime.session.status.state == V2TransportState.BLOCKED)
        view = runtime.get_snapshot()
        self.assertTrue(view.connection_error)
        self.assertEqual(view.connection_issue.detail, "unreadable_profile")
        self.assertEqual(view.connection.retry, "idle")
        self.assertFalse(view.controls.enabled)
        self.assertEqual(self.world.a.http.calls, [])
        self.assertEqual(self.world.a.sockets, [])
        self.assertFalse(runtime.settings_ui_session().view().connected_ready)
        self.assertEqual(runtime.config.v2_profile, {"schema_version": 999})
        await runtime.shutdown()
        await running

    # -- R01: operational exceptions inside the rebind/rollback path ---------

    @staticmethod
    def fail_for(owner, name, matches, message):
        """Patch an async endpoint-binding method to raise for one endpoint."""
        original = getattr(owner, name)
        state = dict(on=True)
        async def fault(target, *args):
            if state['on'] and matches(target):
                raise OSError(message)
            return await original(target, *args)
        return patch.object(owner, name, side_effect=fault), state

    def assert_single_workers(self):
        names = [t.get_name() for t in asyncio.all_tasks() if not t.done()]
        for name in ('v2-runtime-transport', 'v2-media-lifecycle', 'v2-receive'):
            self.assertEqual(names.count(name), 1, name)

    async def test_rebind_error_on_b_rolls_back_to_a(self):
        # Reviewer reproduction R01 (review_ap04a_rebind_fault.py): A was
        # already stopped when binding B raised; the error left the switch.
        faults = {
            'event_stream': lambda r: self.fail_for(r.logs, 'update_config', lambda s: s.url == URL_B,
                                                    'synthetic event-stream rebind failure'),
            'settings_origin': lambda r: self.fail_for(r.settings, 'rebind_origin', lambda h: h.origin == ORIGIN_B,
                                                       'synthetic settings rebind failure'),
        }
        for name, fault in faults.items():
            with self.subTest(fault=name):
                self.world = World()
                r, _ = await self.start()
                profile = deepcopy(r.settings.profile)
                active, _state = fault(r)
                with active:
                    result = await r.switch_server(URL_B, context=r.server_switch_context())
                await self.assert_rolled_back(r, result, 'endpoint_rebind_failed')
                self.assertEqual(r.settings.profile, profile)
                self.assertIsNone(r._restore_pending)
                # Only the closed admission-probe socket: the session socket
                # was never opened (rebind failed first).
                self.assertEqual(len(self.world.b.sockets), 1)
                self.assertEqual(self.world.b.live, [])
                self.assertEqual(self.world.b.http.admin_requests, [])
                self.assert_single_workers()
                await r.shutdown(); await self.running

    async def test_transport_stop_error_rolls_back_to_a(self):
        r, _ = await self.start()
        original, calls = r.session.stop, []
        async def stop():
            calls.append(1)
            if len(calls) == 1:
                raise OSError('synthetic transport stop failure')
            return await original()
        with patch.object(r.session, 'stop', side_effect=stop):
            result = await r.switch_server(URL_B, context=r.server_switch_context())
        await self.assert_rolled_back(r, result, 'transport_stop_failed')
        self.assertEqual(len(self.world.b.sockets), 1)
        self.assertTrue(self.world.b.sockets[0].closed)
        self.assert_single_workers()

    async def test_rollback_rebind_error_reports_failure_and_restores_a_explicitly(self):
        cases = {
            # B is fully bound, then the commit fails; restoring A then raises.
            'event_stream': (lambda r: self.fail_for(r.logs, 'update_config', lambda s: s.url == URL_A,
                                                     'synthetic event-stream restore failure'), 'reconnect'),
            'settings_origin': (lambda r: self.fail_for(r.settings, 'rebind_origin', lambda h: h.origin == ORIGIN_A,
                                                        'synthetic settings restore failure'), 'switch_to_a'),
        }
        for name, (fault, recovery) in cases.items():
            with self.subTest(fault=name, recovery=recovery):
                self.world = World()
                r, _ = await self.start()
                active, state = fault(r)
                with active, patch.object(AppConfig, 'save_user', side_effect=OSError('synthetic disk failure')):
                    result = await r.switch_server(URL_B, context=r.server_switch_context())
                    self.assertEqual((result.success, result.status, result.error, result.rollback_error),
                                     (False, 'rollback_failed', 'persistence_failed', 'endpoint_restore_failed'))
                    self.assertEqual((result.connected_url, result.persisted_url), (None, URL_A))
                    # No connection is claimed and nothing runs with a mixed A/B binding.
                    self.assertFalse(r.is_ready)
                    self.assertTrue(r._runner.done())
                    self.assertIsNone(r.session.binding)
                    self.assertEqual((self.world.a.live, self.world.b.live), ([], []))
                    self.assertEqual(r.logs.active_transport_count, 0)
                    self.assertEqual((r.session.config.url, r.config.server.url), (URL_A, URL_A))
                    self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
                    if name == 'settings_origin':
                        # A's key can never be sent to B's still bound origin.
                        with self.assertRaises(SettingsError) as caught:
                            await r.settings.verify_admin(SECRET, origin=ORIGIN_A)
                        self.assertEqual(caught.exception.code, 'server_origin_changed')
                    self.assertEqual(self.world.b.http.admin_requests, [])
                    # While A cannot be restored, explicit retries say so honestly.
                    again = await r.reconnect_server()
                    self.assertEqual((again.success, again.status), (False, 'endpoint_restore_failed'))
                    again = await r.switch_server(URL_B, context=r.server_switch_context())
                    self.assertEqual((again.success, again.status, again.rollback_error),
                                     (False, 'rollback_failed', 'endpoint_restore_failed'))
                    self.assertTrue(r._runner.done())
                    self.assertEqual(self.world.a.live, [])
                    state['on'] = False
                    if recovery == 'reconnect':
                        recovered = await r.reconnect_server()
                        self.assertTrue(recovered.success, recovered)
                    else:
                        recovered = await r.switch_server(URL_A, context=r.server_switch_context())
                        self.assertEqual((recovered.success, recovered.status), (True, 'same_server'), recovered)
                await until(lambda: r.is_ready, timeout=8)
                self.assertIsNone(r._restore_pending)
                self.assertEqual((r.session.config.url, r.settings.http.origin, r.logs._server_config.url,
                                  r.config.server.url), (URL_A, ORIGIN_A, URL_A, URL_A))
                self.assertEqual(len(self.world.a.live), 1)
                self.assertEqual(self.world.b.http.admin_requests, [])
                self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
                self.assert_single_workers()
                await until(lambda: r.media._gate)
                self.assertTrue((await r.primary_dictation_action()).success)
                await r.shutdown(); await self.running

    async def test_failure_before_switch_begins_changes_nothing(self):
        r, _ = await self.start()
        binding, generation = r.session.binding, r.session.generation
        original, calls = r._http_factory, []
        def factory(url):
            calls.append(url)
            if len(calls) > 1:  # The probe passed; the apply origin fails.
                raise OSError('synthetic origin failure')
            return original(url)
        r._http_factory = factory
        result = await r.switch_server(URL_B, context=r.server_switch_context())
        self.assertEqual((result.success, result.status, result.error), (False, 'candidate_rejected', 'origin_unavailable'))
        self.assertIs(r.session.binding, binding)
        self.assertEqual(r.session.generation, generation)
        self.assertTrue(r.is_ready)
        self.assertEqual((len(self.world.a.sockets), len(self.world.b.sockets)), (1, 1))
        self.assertTrue(all(socket.closed for socket in self.world.b.sockets))
        self.assertEqual(self.world.b.live, [])
        self.assertFalse(Path(self.folder.name, 'config.yaml').exists())

    async def test_post_commit_notification_error_does_not_roll_back(self):
        r, _ = await self.start()
        lease = r.settings_ui_session()
        with patch.object(lease, 'invalidate', side_effect=RuntimeError('synthetic lease failure')):
            result = await r.switch_server(URL_B, context=r.server_switch_context())
        self.assertEqual((result.success, result.status), (True, 'switched'), result)
        self.assertEqual(r._settings_leases, [])
        self.assertTrue(r.is_ready)
        self.assertEqual((r.session.config.url, r.settings.http.origin, r.logs._server_config.url,
                          r.config.server.url, self.persisted().server.url), (URL_B, ORIGIN_B, URL_B, URL_B, URL_B))
        self.assertEqual((len(self.world.b.live), self.world.a.live), (1, []))


class Lifecycle(Harness):
    async def test_shutdown_during_switch_is_deterministic_and_persists_nothing(self):
        self.world.b.mode = 'silent'
        r, _ = await self.start(switch_timeout=30)
        task = asyncio.create_task(r.switch_server(URL_B, context=r.server_switch_context()))
        await until(lambda: len(self.world.b.sockets) == 1)
        started = time.monotonic()
        await r.shutdown()
        await self.running
        self.assertLess(time.monotonic() - started, 5)
        outcome = await asyncio.gather(task, return_exceptions=True)
        self.assertIsInstance(outcome[0], asyncio.CancelledError)
        self.assertEqual(r.cleanup_errors, [])
        self.assertFalse(r.queue._worker_thread.is_alive())
        self.assertFalse(r.audio.is_running)
        self.assertEqual(r.logs.active_transport_count, 0)
        self.assertEqual(r.session.config.url, URL_A)
        self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
        self.assertEqual((await r.switch_server(URL_B, context=None)).status, 'core_unavailable')
        self.assertEqual((await r.test_server_candidate(URL_B)).status, 'core_unavailable')

    async def test_single_workers_and_no_stale_updates_after_switch(self):
        r, backend = await self.start()
        socket_a = await self.open_input(r)
        socket_a.emit_event(p.EventType.RECORDING_STARTED)
        socket_a.emit_event(p.EventType.COMPLETED, text='synthetic final A')
        await until(lambda: len(backend.set_calls) == 1)
        queue_thread, media_task, sender = r.queue._worker_thread, r.media._task, r.media._sender
        snapshots = []
        r.on_snapshot_change = snapshots.append
        result = await r.switch_server(URL_B, context=r.server_switch_context(), choice='cancel', drain_choice='discard')
        self.assertEqual(result.status, 'switched')
        # Exactly one transport, media lifecycle, audio sender, injection worker.
        names = [t.get_name() for t in asyncio.all_tasks()]
        for name in ('v2-runtime-transport', 'v2-media-lifecycle', 'v2-audio-send', 'v2-receive'):
            self.assertEqual(names.count(name), 1, name)
        self.assertIs(r.queue._worker_thread, queue_thread)
        self.assertEqual(sum(1 for t in threading.enumerate() if t is queue_thread), 1)
        self.assertIs(r.media._task, media_task)
        self.assertIs(r.media._sender, sender)
        # Stale A socket frames reach nothing; B results inject once.
        decisions_before = len(snapshots)
        socket_a.push(socket_a.emit_event(p.EventType.COMPLETED, text='stale A').to_mapping())
        await asyncio.sleep(.05)
        self.assertEqual(len(backend.set_calls), 1)
        self.assertEqual(len(snapshots), decisions_before)
        socket_b = self.world.b.live[0]
        socket_b.activation_count = 1  # Server-assigned ID differs from A's.
        await until(lambda: r.media._gate)
        self.assertTrue((await r.primary_dictation_action()).success)
        segment = p.new_id()
        socket_b.emit_event(p.EventType.RECORDING_STARTED, aid=B, sid=segment)
        socket_b.emit_event(p.EventType.COMPLETED, aid=B, sid=segment, text='synthetic final B')
        await until(lambda: len(backend.set_calls) == 2)
        await asyncio.sleep(.05)
        self.assertEqual(len(backend.set_calls), 2)
        self.assertTrue(all(s.generation == r.session.generation for s in snapshots[-3:]))
        # Audio capture is the single stream from before (no parallel worker).
        self.assertTrue(r.audio.is_running)


class QtBridge(unittest.TestCase):
    """Actual V2CoreBridge core thread + V2DesktopApplication Qt transactions."""
    def setUp(self):
        if os.environ.get('VOICE_STT_SWITCH_QT_CHILD') != '1':
            child = subprocess.run([sys.executable, '-W', 'error', '-m', 'unittest',
                'tests.test_v2_server_switch.QtBridge.' + self._testMethodName, '-v'],
                env=dict(os.environ, VOICE_STT_SWITCH_QT_CHILD='1', QT_QPA_PLATFORM='offscreen', PYTHONUTF8='1'),
                capture_output=True, text=True, encoding='utf-8', timeout=60)
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            self._child_done = True
            return
        self._child_done = False
        from PySide6.QtWidgets import QApplication
        from voice_stt_client.ui.v2_core_bridge import V2CoreBridge
        from voice_stt_client.ui.v2_application import V2DesktopApplication
        from tests.test_ui_application import FakeGuard, FakeHotkeyBackend, FakeLedFeedback
        self.app = QApplication.instance() or QApplication([])
        self.folder = tempfile.TemporaryDirectory(); self.addCleanup(self.folder.cleanup)
        for target, kwargs in (
            ('sounddevice.query_devices', dict(side_effect=devices)),
            ('sounddevice.check_input_settings', {}), ('sounddevice.InputStream', dict(new=Stream))):
            active = patch(target, **kwargs); active.start(); self.addCleanup(active.stop)
        self.world = World()
        config = config_in(self.folder.name)
        self.runtime = None
        def factory(cfg):
            self.runtime = V2Runtime(cfg, connector=self.world.connector, http=self.world.http_factory(cfg.server.url),
                http_factory=self.world.http_factory, backend=MockInjectionBackend(), switch_timeout=5)
            return self.runtime
        self.bridge = V2CoreBridge(config, runtime_factory=factory)
        self.completed = []
        self.bridge.command_completed.connect(lambda name, result: self.completed.append((name, result)))
        self.desktop = V2DesktopApplication(self.app, config, FakeGuard(), bridge=self.bridge,
            hotkey_backend=FakeHotkeyBackend(), led_feedback=FakeLedFeedback())
        self.addCleanup(self.desktop.shutdown)
        self.assertTrue(self.desktop.start())
        self.wait(lambda: self.desktop._runtime_ready and self.runtime.media._gate)

    def wait(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents(); time.sleep(.005)
        self.app.processEvents()
        self.assertTrue(predicate())

    def result(self, name):
        self.wait(lambda: any(n == name for n, _ in self.completed))
        index = next(i for i, (n, _) in enumerate(self.completed) if n == name)
        return self.completed.pop(index)[1]

    def test_bridge_probe_switch_persist_and_later_applies_keep_new_server(self):
        if self._child_done: return
        self.desktop.show_settings()
        lease = self.desktop.settings_page.lease
        self.wait(lambda: lease.view is not None)
        old_lease = lease._bridge._session
        self.assertTrue(self.bridge.test_server_candidate('wss://b.voice-stt.test:8443'))
        probe = self.result('test_server_candidate')
        self.assertEqual((probe.success, probe.status, probe.identity['serverCommit']), (True, 'ready', COMMIT_B))
        self.assertEqual(self.desktop.config.server.url, URL_A)
        context = self.bridge.server_switch_context()
        self.assertEqual(context, asyncio.run_coroutine_threadsafe(
            self._ctx(), self.bridge._loop).result(2))
        self.assertTrue(self.bridge.switch_server('wss://b.voice-stt.test:8443', context=context))
        result = self.result('switch_server')
        self.assertEqual((result.success, result.status), (True, 'switched'), result)
        # Qt-owned config, bridge and core agree; disk has B.
        self.assertEqual(self.desktop.config.server.url, URL_B)
        self.assertEqual(self.bridge.config.server.url, URL_B)
        self.assertEqual(self.runtime.config.server.url, URL_B)
        path = self.desktop.config._config_source_path
        self.assertEqual(AppConfig.load(path).server.url, URL_B)
        self.assertIsNone(self.desktop._profile_transaction)
        # The open settings view received a fresh lease bound to B.
        self.wait(lambda: lease.view is not None and lease.view.origin == ORIGIN_B)
        self.assertIsNot(lease._bridge._session, old_lease)
        self.assertFalse(old_lease.active)
        self.assertEqual(lease._bridge._session.origin, ORIGIN_B)
        self.assertIsNone(self.desktop.settings_dialog)
        # A later local apply and a profile apply keep B (no stale revert).
        candidate = deepcopy(self.desktop.config)
        candidate.overlay.enabled = not candidate.overlay.enabled
        self.assertTrue(self.desktop._apply_settings(candidate, set()))
        self.wait(lambda: self.desktop._pending_config is None)
        self.assertEqual(AppConfig.load(path).overlay, candidate.overlay)
        async def apply():
            ui = self.runtime.settings_ui_session()
            profile = asdict(self.runtime.settings.profile)
            profile['controls']['primary_key'] = 'Ctrl+Shift+F11'
            return await ui.apply_profile(profile, ui.context())
        future = asyncio.run_coroutine_threadsafe(apply(), self.bridge._loop)
        self.wait(future.done); future.result()
        saved = AppConfig.load(path)
        self.assertEqual((saved.server.url, saved.v2_profile['controls']['primary_key']), (URL_B, 'Ctrl+Shift+F11'))

    async def _ctx(self):
        return self.runtime.server_switch_context()

    def test_bridge_rollback_on_qt_commit_failure_restores_file_and_config(self):
        if self._child_done: return
        self.desktop._pending_config = object()  # A local apply holds the Qt transaction slot.
        self.assertTrue(self.bridge.switch_server(URL_B, context=self.bridge.server_switch_context()))
        result = self.result('switch_server')
        self.desktop._pending_config = None
        self.assertEqual((result.success, result.status, result.error), (False, 'rolled_back', 'persistence_failed'))
        self.assertEqual(self.desktop.config.server.url, URL_A)
        self.assertFalse(Path(self.folder.name, 'config.yaml').exists())
        self.wait(lambda: self.runtime.is_ready)
        self.assertEqual(self.runtime.session.config.url, URL_A)


if __name__ == '__main__':
    unittest.main()
