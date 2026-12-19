"""F2 admission, profile receipts and status using Config v1.2 wire fixtures."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import yaml
from websockets.asyncio.server import serve

from tests.test_f1_remote_config import ADMIN_VALUE, KEY, OWN, PROTECTED, Loopback, error, schema, state
from tests.test_r04_profile_receipts import make_shell
from tests.test_v2_settings_service import SettingsSocket, catalog_body
from tests.test_v2_protocol import FIXTURES
from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.command_tracker import TransportLost
from voice_stt_client.core.server_profiles import PROFILE_RESET, ServerProfileStore, default_session
from voice_stt_client.core.settings_contract import Facet, Operation
from voice_stt_client.core.settings_service import HttpResponse, SettingsError, SettingsService
from voice_stt_client.core.settings_ui_service import SettingsUISession
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_transport import V2STTSession, V2TransportConfig


URL = "ws://127.0.0.1:19871/ws/v2"
SENSITIVITY = "wakeWord.sensitivity"
SELECTION = "wakeWord.selection"
SETUP = "recording.minDurationMs"
NULLABLE = "recorder.initialPrompt"
FEATURES = ["config.request", "admin.authenticate", "admin.logout"]
IDENTITY = {key: FIXTURES["helloAccepted"][key] for key in ("serverVersion", "serverCommit")}


class ConfigHTTP:
    origin = "http://127.0.0.1:19871"

    def __init__(self):
        self.defaults = {SENSITIVITY: .71, SELECTION: ["hey_jarvis"], SETUP: 400, NULLABLE: "default prompt"}
        self.revision = 8
        self.calls = []
        self.catalog_revision = 1

    def definitions(self, target):
        write = "admin" if target == "server" else "session"
        return {
            SENSITIVITY: schema(SENSITIVITY, target=target, constraints={"min": 0.0, "max": 1.0}),
            SELECTION: schema(SELECTION, target=target, kind="string_list", default=[],
                              multiple=True, applyPolicy="live"),
            SETUP: schema(SETUP, target=target, kind="int", default=200, auth="session",
                          scope="session", hasServerDefault=True, sessionSetupOnly=True,
                          writeAuth="admin" if target == "server" else None, applyPolicy="next_session"),
            NULLABLE: schema(NULLABLE, target=target, kind="string", default=None, nullable=True,
                             auth="session", scope="session", hasServerDefault=True,
                             writeAuth=write, applyPolicy="live"),
        }

    async def request(self, method, path, *, body=None, admin_key=None):
        self.calls.append((method, path))
        if path == "/api/v2/info":
            return HttpResponse(200, {"protocolVersion": 2, **IDENTITY})
        if path == "/api/v2/wake-words":
            return HttpResponse(200, catalog_body(self.catalog_revision))
        definitions = self.definitions("server")
        values = deepcopy(self.defaults)
        for field, value in IDENTITY.items():
            name = "identity." + field
            definitions[name] = schema(name, target="server", kind="string", default=value,
                                       writable=False, writeAuth=None)
            values[name] = value
        if path == "/config/schema":
            return HttpResponse(200, definitions)
        if path == "/config/info":
            return HttpResponse(200, {key: state(definition, self.revision, values[key])
                                      for key, definition in definitions.items()}, self.revision)
        raise AssertionError((method, path))


class ConfigSocket(SettingsSocket):
    def __init__(self, http):
        super().__init__()
        self.http = http
        self.wire_hello = None
        self.writes = []
        self.source = {}
        self.apply_entered = asyncio.Event()
        self.allow_apply = asyncio.Event()
        self.allow_apply.set()
        self.hold_effect = False
        self.conflict_once = False
        self.drop_response = False
        self.config_calls = []

    async def send(self, wire):
        if isinstance(wire, str):
            payload = json.loads(wire)
            if payload["type"] == "hello":
                self.wire_hello = payload
                requested = payload["requestedSession"]
                self.state["trigger"]["configured"] = requested["trigger"]
                self.state["wakeWordCapabilities"]["catalogRevision"] = self.http.catalog_revision
                self.inherited = deepcopy(self.http.defaults)
                self.inherited[SELECTION] = (requested.get("wakeWordIds", self.inherited[SELECTION])
                                             if requested["trigger"]["wakeWord"] else [])
                admitted = {**self.inherited, **requested.get("settings", {})}
                self.source = {key: "session_override" for key in requested.get("settings", {})}
                for field in ("requestedSettings", "effectiveSettings"):
                    self.state[field].update(deepcopy(admitted))
        await super().send(wire)

    def push(self, payload):
        if isinstance(payload, dict) and payload.get("type") == "hello.accepted":
            payload = {**payload, "features": FEATURES}
        super().push(payload)

    async def respond(self, command):
        if command["type"] != "config.request":
            await super().respond(command)
            return
        op, key = command["operation"], command.get("key")
        self.config_calls.append((op, key))
        spec = self.http.definitions("session")
        revision = self.state["settingsRevision"]
        requested = self.state["requestedSettings"]
        effective = self.state["effectiveSettings"]
        if op == "info":
            body = {name: dict(state(definition, revision, effective[name]), requestedValue=requested[name],
                              requestedSource=self.source.get(name, "config"),
                              applicationStatus="deferred" if requested[name] != effective[name] else "effective")
                    for name, definition in spec.items()}
            self.config_reply(command, body[key] if key else body)
            return
        self.writes.append(command)
        self.apply_entered.set()
        await self.allow_apply.wait()
        if self.conflict_once:
            self.conflict_once = False
            self.state["settingsRevision"] += 1
            body = {"errors": [error("baseSettingsRevision", "settings_revision_conflict")]}
            self.config_reply(command, body, status=409)
            return
        if op == "batch":
            entries = command["operations"]
        else:
            entries = {key: command}
        for name, entry in entries.items():
            resetting = entry["operation"] == "reset"
            requested[name] = self.inherited[name] if resetting else entry["value"]
            self.source[name] = "config" if resetting else "session_override"
            if not self.hold_effect:
                effective[name] = requested[name]
        self.state["settingsRevision"] += 1
        body = dict(accepted=True, result="applied", settingsRevision=self.state["settingsRevision"],
                    changedKeys=list(entries), values=dict(requested), effectiveValues=dict(effective),
                    applyPolicies={name: spec[name]["applyPolicy"] for name in entries})
        if op == "batch":
            body = dict(success=True, transaction=body,
                        results={name: dict(success=True, value=requested[name]) for name in entries})
        if not self.drop_response:
            self.config_reply(command, body)

    def config_reply(self, command, body, status=200):
        envelope = {key: command[key] for key in ("commandId", "protocolVersion", "sessionId", "operation", "target")}
        self.push(dict(envelope, type="config.response", status=status, success=status == 200,
                       settingsRevision=self.state["settingsRevision"], body=body))


class ProfileMigration(unittest.TestCase):
    def test_old_profile_preserves_explicit_empty_selection_and_null_preference(self):
        with tempfile.TemporaryDirectory() as folder:
            store = ServerProfileStore(Path(folder))
            for value, expected in (([], []), (["retired-id"], ["retired-id"]), (None, None)):
                data = {"manual": True, "wake_word": False, "desired_settings": {NULLABLE: None}}
                if value is not None:
                    data["wake_word_ids"] = value
                path = store.path_for(URL)
                path.write_text(yaml.safe_dump(dict(profile_schema_version=1, server_url=URL, session=data)),
                                encoding="utf-8")
                original = path.read_bytes()
                loaded = p._thaw(store.load(URL).profile.session)
                self.assertEqual(loaded["wake_word_ids"], expected)
                self.assertIsNone(loaded["desired_settings"][NULLABLE])
                self.assertEqual(path.read_bytes(), original)
                store.save(URL, loaded)
                saved = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["profile_schema_version"], 2)
                self.assertEqual("wake_word_ids" in saved["session"], value is not None)


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def launch(self, profile=None, *, gate_bootstrap=False):
        http = ConfigHTTP()
        socket = ConfigSocket(http)
        if gate_bootstrap:
            socket.allow_apply.clear()

        async def connect(*args, **kwargs):
            return socket

        session = V2STTSession(V2TransportConfig(url=URL, ack_timeout=1, bootstrap_timeout=3,
                                               suppress_manual=True, suppress_wake_word=True), connector=connect)
        service = SettingsService(session, profile or V2Profile(), http=http)
        session.bootstrap = service.bootstrap
        task = asyncio.create_task(session.run())

        async def cleanup():
            socket.allow_apply.set()
            await session.stop()
            await service.close()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        return session, service, socket, http

    async def ready(self, session):
        async with asyncio.timeout(2):
            while not session.is_ready:
                await asyncio.sleep(.01)

    async def test_config_bootstrap_suppressed_until_confirmed_and_hello_fields(self):
        session, service, socket, http = await self.launch(V2Profile(
            wake_word=True, desired_settings={SENSITIVITY: .6, SETUP: 250, NULLABLE: None}), gate_bootstrap=True)
        await asyncio.wait_for(socket.apply_entered.wait(), 2)
        binding = session.binding
        self.assertFalse(session.is_ready)
        self.assertFalse(await session.send_audio(bytes(320), 16000, binding=binding))
        with self.assertRaisesRegex(TransportLost, "not ready"):
            await session.request(p.CommandType.SNAPSHOT_REQUEST, binding=binding)
        self.assertIsNone(service.config.context(Facet.SERVER, channel="ws"))
        self.assertEqual(socket.wire_hello["runtimeSuppression"], {"manual": True, "wakeWord": True})
        self.assertEqual(socket.wire_hello["requestedSession"]["settings"], {SETUP: 250})
        self.assertNotIn("wakeWordIds", socket.wire_hello["requestedSession"])
        self.assertEqual(socket.writes[0]["operation"], "batch")
        self.assertEqual(set(socket.writes[0]["operations"]), {SENSITIVITY, NULLABLE})
        self.assertIsNone(socket.writes[0]["operations"][NULLABLE]["value"])
        socket.allow_apply.set()
        await self.ready(session)
        report = service.report()
        self.assertEqual(report.effective[SETUP], 250)
        self.assertEqual(report.effective[SELECTION], ("hey_jarvis",))
        self.assertIsNone(report.effective[NULLABLE])
        self.assertEqual(http.calls.count(("GET", "/api/v2/settings/schema")), 0)

    async def test_live_wake_deferred_keeps_effective_and_binding(self):
        session, service, socket, _ = await self.launch(V2Profile(wake_word=True))
        await self.ready(session)
        binding = session.binding
        socket.hold_effect = True
        service.select_wake_words(["Alexa"])
        report = await service.apply_session(binding)
        self.assertEqual(report.requested[SELECTION], ("alexa",))
        self.assertEqual(report.effective[SELECTION], ("hey_jarvis",))
        self.assertEqual(report.states[SELECTION].application_status, "deferred")
        self.assertIs(session.binding, binding)
        self.assertFalse(service.profile_requires_reconnect(
            V2Profile(wake_word=True), service.profile, (True, True, ("hey_jarvis",))))
        socket.hold_effect = False
        socket.state["effectiveSettings"][SELECTION] = ["alexa"]
        await service.refresh_session(binding)
        async with asyncio.timeout(2):
            while SELECTION in service.report().pending:
                await asyncio.sleep(.01)
        self.assertNotIn(SELECTION, service.report().pending)

    async def test_receipt_reset_uses_admitted_default_and_newer_wish_stays_pending(self):
        session, service, socket, http = await self.launch(V2Profile(desired_settings={SENSITIVITY: .6}))
        await self.ready(session)
        with tempfile.TemporaryDirectory() as folder:
            store = ServerProfileStore(Path(folder))
            store.save(URL, {**default_session(), "desired_settings": {SENSITIVITY: .6, "retired.id": True}})
            runtime = make_shell(store, url=URL)
            runtime.session, runtime.settings = session, service
            service.capture_profile_intent = runtime._capture_profile_intent
            service.profile.desired_settings.pop(SENSITIVITY)
            runtime._mark_session_change({("desired", SENSITIVITY): PROFILE_RESET})
            http.defaults[SENSITIVITY] = .83
            http.revision += 1
            await service.read_server()
            self.assertEqual(service.report().server_states[SENSITIVITY].effective, .83)
            self.assertEqual(service.report().effective[SENSITIVITY], .6)
            socket.apply_entered.clear()
            socket.allow_apply.clear()
            binding = session.binding
            waiting = asyncio.create_task(service.apply_session(binding))
            await asyncio.wait_for(socket.apply_entered.wait(), 2)
            service.profile.desired_settings[SENSITIVITY] = .9
            runtime._mark_session_change({("desired", SENSITIVITY): .9})
            socket.allow_apply.set()
            await waiting
            record = service.take_last_apply()
            await runtime._confirm_session(binding, record)
            self.assertEqual(socket.writes[-1]["operation"], "reset")
            self.assertNotIn("value", socket.writes[-1])
            self.assertEqual(service.report().effective[SENSITIVITY], .71)
            self.assertEqual(dict(store.load(URL).profile.session["desired_settings"]), {"retired.id": True})
            self.assertEqual(runtime._pending_profile[URL][("desired", SENSITIVITY)].value, .9)
            self.assertIsNone(runtime._build_receipt(binding, replace(record, url="ws://127.0.0.1:19872/ws/v2")))

    async def test_config_conflict_rereads_once_and_does_not_confirm_or_overwrite(self):
        session, service, socket, _ = await self.launch(V2Profile())
        await self.ready(session)
        service.set_desired({SENSITIVITY: .6})
        socket.conflict_once = True
        with self.assertRaisesRegex(SettingsError, "settings_revision_conflict") as raised:
            await service.apply_session()
        self.assertIsNotNone(raised.exception.result.readback)
        self.assertEqual(len(socket.writes), 1)
        self.assertEqual(service.report().requested[SENSITIVITY], .71)
        self.assertIsNone(service.take_last_apply())
        self.assertEqual(service.report().pending[SENSITIVITY], .6)

    async def test_unknown_profile_write_never_gets_a_receipt_even_if_readback_matches(self):
        session, service, socket, _ = await self.launch()
        await self.ready(session)
        service.set_desired({SENSITIVITY: .61})
        socket.drop_response = True
        with self.assertRaisesRegex(SettingsError, "config_outcome_unknown"):
            await service.apply_session()
        self.assertEqual(service.report().requested[SENSITIVITY], .61)
        self.assertIsNone(service.take_last_apply())
        self.assertEqual(len(socket.writes), 1)

    async def test_parallel_sessions_keep_defaults_and_contexts_separate(self):
        first, one, _, _ = await self.launch()
        second, two, _, _ = await self.launch()
        await asyncio.gather(self.ready(first), self.ready(second))
        one.set_desired({SENSITIVITY: .67})
        first_scope = one.config.context(Facet.SESSION)
        await one.apply_session()
        self.assertEqual(one.report().effective[SENSITIVITY], .67)
        self.assertEqual(two.report().effective[SENSITIVITY], .71)
        self.assertEqual((await two.config.execute(first_scope, Operation.INFO)).code, "stale_config_context")
        await first.stop()
        self.assertEqual((await one.config.execute(first_scope, Operation.INFO)).code, "stale_config_context")

    async def test_setup_reset_requires_reconnect_and_plain_profile_does_not_send_setup(self):
        explicit = V2Profile(desired_settings={SETUP: 250})
        session, service, _, _ = await self.launch(explicit)
        await self.ready(session)
        self.assertTrue(service.profile_requires_reconnect(explicit, V2Profile(), (True, False, ())))
        next_session, other, socket, _ = await self.launch()
        await self.ready(next_session)
        self.assertNotIn("settings", socket.wire_hello["requestedSession"])
        self.assertEqual(service.report().effective[SETUP], 250)
        self.assertEqual(other.report().effective[SETUP], 400)


class AdminLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_lease_renews_expired_grant_and_unconfirmed_logout_keeps_normal_config(self):
        peer = Loopback()
        listener = await self.enterAsyncContext(serve(peer.ws, "127.0.0.1", 0,
            logger=logging.Logger("f2.synthetic.server", logging.CRITICAL + 1)))
        url = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}/ws/v2"
        transport = V2STTSession(V2TransportConfig(url=url, ack_timeout=.2))
        service = SettingsService(transport, V2Profile())
        transport.prepare = transport.validate_admission = None
        service.uses_config = True

        async def bootstrap(_session, _binding):
            pass

        transport.bootstrap = bootstrap
        task = asyncio.create_task(transport.run())

        async def cleanup():
            await transport.stop()
            await service.close()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        async with asyncio.timeout(2):
            while not transport.is_ready:
                await asyncio.sleep(.01)
        mirror_view = SimpleNamespace(activations={}, input=SimpleNamespace(activation_id=None),
                                      operations_ready=False)
        mirror = SimpleNamespace(mirror=SimpleNamespace(view=mirror_view))
        controls = SimpleNamespace(session=transport, mirror_connection=mirror, pause_view=None)
        ui = SettingsUISession(service, controls, mirror)
        verified = await ui.verify(KEY)
        self.assertTrue(verified.admin_verified)
        self.assertNotIn(KEY, repr(verified))
        prior = service.config.grant
        service.config._grant = replace(prior, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertFalse(ui.view().admin_verified)
        updated = await ui.patch_server({ADMIN_VALUE: 15})
        self.assertTrue(updated.admin_verified)
        self.assertEqual(updated.server_requested[ADMIN_VALUE], 15)
        self.assertEqual(service.profile.desired_settings, {})
        self.assertEqual(peer.set_requests, 1)
        public = await ui.config_operation(Facet.SESSION, Operation.CATEGORIES)
        self.assertIn("wakeWord", public.config_result.value)
        self.assertNotIn("activation.private", public.config_result.value)
        self.assertTrue(public.admin_verified)

        peer.ignore_logout = True
        self.assertFalse((await ui.logout_admin()).admin_verified)
        await asyncio.sleep(0)
        with self.assertRaisesRegex(SettingsError, "admin_check_required"):
            await ui.patch_server({ADMIN_VALUE: 16})
        denied = await service.config.execute(service.config.context(Facet.SERVER, channel="ws"),
                                              Operation.INFO, PROTECTED)
        self.assertEqual(denied.code, "admin_state_unconfirmed")
        ordinary = await ui.config_operation(Facet.SESSION, Operation.INFO, OWN)
        self.assertTrue(ordinary.config_result.success)
        public = await ui.config_operation(Facet.SESSION, Operation.CATEGORIES)
        self.assertIn("wakeWord", public.config_result.value)
        self.assertNotIn("activation.private", public.config_result.value)
        self.assertEqual(peer.set_requests, 1)
