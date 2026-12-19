"""Client Config v1.2 tests with loopback HTTP/WS and synthetic credentials.

The envelope and schema fields follow the installed 9fff5c45159f handoff.
scripts.check_f1_config_live separately checks the actual admitted server.
"""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
import os
import runpy
import unittest
from urllib.parse import unquote
from uuid import uuid4

from websockets.asyncio.server import serve

from tests.test_v2_protocol import FIXTURES, ack
from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.config_projection import definition, info
from voice_stt_client.core.settings_contract import Address, Change, Facet, Operation as Op, SettingsContext, UNSET
from voice_stt_client.core.settings_service import SettingsHTTP, SettingsService
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_transport import ConfigTransportError, V2STTSession, V2TransportConfig


OWN = "wakeWord.sensitivity"
SENSITIVE = "security.adminApiKey"
PROTECTED = "models.engine.autoDownload[faster_whisper]"
SESSION_PROTECTED = "activation.private.privateLimit"
SESSION_ADMIN_WRITE = "activation.internal.sharedLimit"
OTHER_OWN = "wakeWord.cooldownMs"
THIRD_OWN = "wakeWord.detectorGain"
ADMIN_VALUE = "logging.request.backupCount"
KEY = "synthetic-f1-key-for-loopback-only"


def schema(key, *, target="session", kind="float", default=.5, **overrides):
    session = key.startswith(("activation.", "wakeWord."))
    return {
        "id": key, "type": kind, "scope": "session" if session else "server",
        "readAuth": "session", "auth": "session" if session else "admin",
        "writeAuth": "session" if target == "session" else "admin",
        "hasServerDefault": session, "defaultValue": default, "constraints": {},
        "applyPolicy": "next_activation" if session else "live",
        "startupSources": ["config"], "rules": [], **overrides,
    }


def state(metadata, revision, value):
    return dict(metadata, settingsRevision=revision, applicationStatus="effective",
                requestedValue=value, effectiveValue=value, requestedSource="config", effectiveSource="config")


def error(field, code):
    return {"field": field, "code": code, "message": "Synthetic structured server error."}


class Codecs(unittest.TestCase):
    def test_scope_rights_nullable_rules_and_redaction(self):
        context = SettingsContext(Facet.SESSION)
        name = "activation.segmentWatchdogWarningMs"
        dependencies = ["activation.segmentWatchdogInitialMs", "activation.segmentWatchdogRefreshMs"]
        rule = name + ".lessThanKeys"
        spec = schema(name, kind="int", default=30000, constraints={"lessThanKeys": dependencies}, rules=[rule])
        parsed = definition(context, spec)
        self.assertEqual(parsed.rules, (rule,))
        self.assertEqual(parsed.constraints["lessThanKeys"], dependencies)
        self.assertFalse(parsed.accepts(True))
        server = SettingsContext(Facet.SERVER)
        inherited = definition(server, dict(spec, writeAuth="admin"))
        self.assertNotEqual(parsed.address, inherited.address)
        self.assertEqual(inherited.write_auth, "admin")
        nullable = schema("models.downloadRoot", target="server", kind="string", default=None, nullable=True)
        typed = info(server, state(nullable, 1, None), 1)
        self.assertTrue(typed.available)
        self.assertIsNone(typed.effective)
        secret = schema(SENSITIVE, target="server", kind="string", default="synthetic-redacted",
                        redacted=True, writable=False, writeAuth=None)
        typed = info(server, state(secret, 1, "synthetic-redacted"), 1)
        self.assertIs(typed.effective, UNSET)
        self.assertIs(typed.definition.default, UNSET)
        self.assertNotIn(Op.GET, typed.definition.operations)

    def test_selector_templates_and_structured_types(self):
        server = SettingsContext(Facet.SERVER)
        selector = dict(selector="engine", selectorPattern="[a-z_]+", selectorSyntax="models.engine.autoDownload[engine]")
        template = definition(server, schema("models.engine.autoDownload", target="server", kind="bool",
                                             default=False, **selector))
        self.assertNotIn(Op.SET, template.operations)
        concrete = definition(server, schema(PROTECTED, target="server", kind="bool", default=False, **selector))
        self.assertIn(Op.SET, concrete.operations)
        self.assertEqual(concrete.address.id, PROTECTED)
        status = schema("models.runtimeLanes", target="server", kind="object", default={},
                        writable=False, writeAuth=None)
        value = {"final": {"queued": 3, "flags": [False, None]}, "success": False}
        self.assertEqual(info(server, state(status, 2, value), 2).effective, value)
        with self.assertRaises(ValueError):
            definition(server, dict(status, type="futureType"))
        with self.assertRaises(ValueError):
            definition(server, dict(status, type="string_map", defaultValue={"number": 123}))

    def test_unknown_or_malformed_control_response_does_not_become_a_stt_event(self):
        reply = dict(type="config.response", protocolVersion=2, sessionId=str(uuid4()), commandId=str(uuid4()),
                     operation="get", target="session", status=200, success=True, body=None, settingsRevision=7)
        self.assertIsInstance(p.decode_server_message(reply), p.ConfigReply)
        for invalid in (dict(reply, commandId="bad"), dict(reply, settingsRevision=True),
                        dict(reply, target="local"), dict(reply, status=True)):
            with self.assertRaises(p.ProtocolError):
                p.decode_server_message(invalid)


class SyntheticGate:
    def configured_key(self):
        return KEY

    def key_matches(self, key):
        return isinstance(key, str) and hmac.compare_digest(KEY, key)

    def generation(self):
        return 0


class SyntheticGrant:
    def __init__(self):
        self.active = False

    def valid(self):
        return self.active

    def status(self):
        return {"authenticated": self.active, "timeoutMinutes": 10 if self.active else None,
                "expiresAt": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat() if self.active else None}

    def authenticate(self, key):
        if not SyntheticGate().key_matches(key):
            return None, "admin_key_invalid"
        self.active = True
        return self.status(), None

    def check_request_key(self, key):
        return None if SyntheticGate().key_matches(key) else "admin_key_invalid"

    def logout(self):
        self.active = False


class Loopback:
    def __init__(self):
        self.revisions = {"session": 3, "server": 17}
        self.own = .5
        self.admin_value = 12
        self.grant = SyntheticGrant()
        self.clock_offset = 0
        # Optional reuse of the stdlib-only grant from the actual pinned
        # server checkout. Default regression remains portable.
        source = os.environ.get("F1_PINNED_ADMIN_SOURCE")
        if source:
            grant = runpy.run_path(source)["AdminConnectionGrant"]
            self.grant = grant(SyntheticGate(), lambda: 10,
                               clock=lambda: asyncio.get_running_loop().time() + self.clock_offset)
        self.set_requests = 0
        self.fail_next_write = None
        self.ignore_info = False
        self.info_waiting = asyncio.Event()
        self.pending_info = None
        self.set_key_checks = []
        self.ignore_logout = False
        self.config_requests = []
        self.session_extras = {}
        self.last_session_change = {}
        self.restrict_batch_read = None

    def definitions(self, target, admin):
        entries = {OWN: (schema(OWN, target=target, constraints={"min": 0.0, "max": 1.0}), self.own)}
        if target == "server":
            entries[ADMIN_VALUE] = (schema(ADMIN_VALUE, target=target, kind="int", default=12), self.admin_value)
        if target == "server" and admin:
            entries[PROTECTED] = (schema(PROTECTED, target=target, kind="bool", default=False, readAuth="admin",
                selector="engine", selectorPattern="[a-z_]+", selectorSyntax="models.engine.autoDownload[engine]"),
                False)
        if target == "session":
            entries.update({
                OTHER_OWN: (schema(OTHER_OWN, kind="int", default=0), self.session_extras.get(OTHER_OWN, 0)),
                THIRD_OWN: (schema(THIRD_OWN, default=1.0), 1.0),
                SESSION_ADMIN_WRITE: (schema(SESSION_ADMIN_WRITE, writeAuth="admin"),
                                      self.session_extras.get(SESSION_ADMIN_WRITE, .5)),
            })
            if admin:
                entries[SESSION_PROTECTED] = (schema(SESSION_PROTECTED, readAuth="admin", writeAuth="admin"), .5)
        return entries

    def project(self, target, operation, key, admin, filters=None):
        revision = self.revisions[target]
        entries = self.definitions(target, admin)
        if key and key not in entries:
            status, code = (403, "read_forbidden") if key in (PROTECTED, SESSION_PROTECTED) else (404, "unknown_key")
            return status, {"errors": [error(key, code)]}, None
        if filters and (prefix := filters.get("prefix")):
            entries = {name: item for name, item in entries.items() if name == prefix or name.startswith(prefix + ".")}
        if operation == "categories":
            categories = {".".join(name.split(".")[:end])
                          for name in entries for end in range(1, len(name.split(".")))}
            return 200, sorted(categories), revision
        operation_value = {
            "schema": lambda spec, value: spec,
            "info": lambda spec, value: state(spec, revision, value),
            "get": lambda spec, value: value,
        }[operation]
        values = {name: operation_value(*item) for name, item in entries.items()}
        return 200, values[key] if key else values, revision

    async def ws(self, socket):
        hello = json.loads(await socket.recv())
        assert hello["type"] == "hello"
        accepted = deepcopy(FIXTURES["helloAccepted"])
        accepted["features"] = ["config.request", "admin.authenticate", "admin.logout"]
        await socket.send(json.dumps(accepted))
        async for message in socket:
            if not isinstance(message, str):
                continue
            request = json.loads(message)
            kind = request["type"]
            envelope = {name: request[name] for name in ("commandId", "protocolVersion", "sessionId")}
            if kind.startswith("admin."):
                op = kind.split(".")[1]
                if op == "authenticate":
                    status, code = self.grant.authenticate(request.pop("adminKey"))
                else:
                    if self.ignore_logout:
                        continue
                    self.grant.logout()
                    status, code = self.grant.status(), None
                await socket.send(json.dumps(dict(envelope, type="admin.auth.result", operation=op,
                    **(status or self.grant.status()), **({"errors": [error("adminKey", code)]} if code else {}))))
            elif kind == "config.request":
                await self.config(socket, envelope, request)
            else:
                await socket.send(json.dumps(ack() | envelope))

    async def config(self, socket, envelope, request):
        op, target, key = request["operation"], request["target"], request.get("key")
        admin = self.grant.valid()
        self.config_requests.append((target, op, key, "adminKey" in request))
        if "adminKey" in request:
            code = self.grant.check_request_key(request.pop("adminKey"))
            if code:
                await self.reply(socket, envelope, op, target, 401, {"errors": [error("adminKey", code)]}, None)
                return
            admin = True
        if op in ("get", "schema", "info", "categories"):
            status, body, revision = self.project(target, op, key, admin, request.get("filters"))
            if self.ignore_info and op == "info":
                self.pending_info = (socket, envelope, op, target, status, body, revision)
                self.info_waiting.set()
                return
        elif op == "batch" and "baseSettingsRevision" in request:
            operations = request["operations"]
            values = {name: entry["value"] for name, entry in operations.items()}
            assert all(entry["operation"] == "set" and entry["scope"] == "session" for entry in operations.values())
            assert admin or SESSION_ADMIN_WRITE not in values
            definitions = self.definitions("session", admin)
            self.last_session_change = {name: definitions[name][1] for name in values}
            self.own = values[OWN]
            self.session_extras.update({name: value for name, value in values.items() if name != OWN})
            revision = self.revisions["session"] = self.revisions["session"] + 1
            transaction = dict(accepted=True, result="applied", settingsRevision=revision,
                               changedKeys=list(values), values=values, effectiveValues=values, applyPolicies={})
            results = {name: {"success": True, "value": value} for name, value in values.items()}
            status, body = 200, {"success": True, "transaction": transaction, "results": results}
        elif op == "batch":
            results = {}
            for name, entry in request["operations"].items():
                item_status, value, _ = self.project(entry["scope"], entry["operation"], name, admin)
                if name == self.restrict_batch_read and entry["operation"] in ("info", "schema"):
                    value["readAuth"] = "admin"
                results[name] = ({"success": True, "value": value} if item_status == 200
                                 else {"success": False, **value})
            succeeded = all(item["success"] for item in results.values())
            status, body, revision = (200 if succeeded else 403), {"success": succeeded, "results": results}, None
        elif op in ("undo", "delete"):
            revision = self.revisions[target]
            changes = self.last_session_change
            if not changes or op == "delete" and key not in changes:
                status, body = 409, {"errors": [error("undo", "settings_revision_conflict")]}
            elif SESSION_ADMIN_WRITE in changes and not admin:
                status, body = 403, {"errors": [error(SESSION_ADMIN_WRITE, "admin_required")]}
            else:
                for name, previous in changes.items():
                    if name == OWN:
                        self.own = previous
                    else:
                        self.session_extras[name] = previous
                self.last_session_change = {}
                revision += 1
                self.revisions[target] = revision
                values = {name: value for name, (_, value) in self.definitions(target, admin).items()}
                status, body = 200, dict(accepted=True, result="applied", settingsRevision=revision,
                                         changedKeys=list(changes), values=values, effectiveValues=values,
                                         applyPolicies={})
        elif op == "set":
            self.set_requests += 1
            self.set_key_checks.append(admin)
            revision = self.revisions[target] = self.revisions[target] + 1
            if self.fail_next_write == "unanswered":
                self.own = request["value"]
                return
            conflict = self.fail_next_write == "conflict"
            status = 409 if conflict else 200
            if not conflict:
                if target == "server":
                    self.admin_value = request["value"]
                else:
                    before = self.definitions(target, admin)[key][1]
                    self.last_session_change = {key: before}
                    if key == OWN:
                        self.own = request["value"]
                    else:
                        self.session_extras[key] = request["value"]
            values = {name: value for name, (_, value) in self.definitions(target, admin).items()}
            body = dict(accepted=not conflict, result="settings_revision_conflict" if conflict else "applied",
                        settingsRevision=revision, changedKeys=[] if conflict else [key], values=values,
                        effectiveValues=values, applyPolicies={},
                        **({"errors": [error("baseSettingsRevision", "settings_revision_conflict")]} if conflict else {}))
            self.fail_next_write = None
        else:
            raise AssertionError("Unexpected synthetic operation")
        await self.reply(socket, envelope, op, target, status, body, revision)

    @staticmethod
    async def reply(socket, envelope, op, target, status, body, revision):
        await socket.send(json.dumps(dict(envelope, type="config.response", operation=op, target=target,
            status=status, success=status == 200 and not (isinstance(body, dict) and body.get("success") is False),
            body=body, **({"settingsRevision": revision} if revision is not None else {}))))


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.peer = Loopback()
        listener = await self.enterAsyncContext(serve(self.peer.ws, "127.0.0.1", 0,
            logger=logging.Logger("f1.synthetic.server", logging.CRITICAL + 1)))
        self.url = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}/ws/v2"
        self.transport = V2STTSession(V2TransportConfig(url=self.url, ack_timeout=.3, command_retries=1))
        self.service = SettingsService(self.transport, V2Profile())
        # The same SettingsService fixture is composable with a synthetic
        # peer without supplying all of the legacy HTTP preflight.
        self.transport.prepare = self.transport.validate_admission = None

        async def bootstrap(_transport, _binding):
            pass

        self.transport.bootstrap = bootstrap
        self.task = asyncio.create_task(self.transport.run())
        self.addAsyncCleanup(self.service.close)
        self.addAsyncCleanup(self.transport.stop)
        async with asyncio.timeout(3):
            while not self.transport.is_ready:
                await asyncio.sleep(.01)
        self.config = self.service.config
        self.session = self.config.context(Facet.SESSION)
        self.server = self.config.context(Facet.SERVER, channel="ws")

    async def test_correlates_config_independently_of_stt_command(self):
        self.peer.ignore_info = True
        pending = asyncio.create_task(self.config.execute(self.session, Op.INFO, OWN))
        await self.peer.info_waiting.wait()
        socket, envelope, op, target, status, body, revision = self.peer.pending_info
        await self.peer.reply(socket, dict(envelope, commandId=str(uuid4())), op, target, status, body, revision)
        await self.peer.reply(socket, envelope, "schema", target, status, body, revision)
        ack_result = await self.transport.request(p.CommandType.SNAPSHOT_REQUEST)
        self.assertTrue(ack_result.ack.accepted)
        self.assertFalse(pending.done())
        await self.peer.reply(*self.peer.pending_info)
        self.assertEqual((await pending).value.effective, .5)

    async def test_conflict_after_preflight_rereads_once_and_unknown_write_is_not_replayed(self):
        self.peer.fail_next_write = "conflict"
        result = await self.config.execute(self.session, Op.SET, OWN, value=.6, base_revision=3)
        self.assertEqual(result.status, 409)
        self.assertEqual(result.errors[0].field, "baseSettingsRevision")
        self.assertEqual(result.readback.value.effective, .5)
        self.assertEqual(result.readback.revision, 4)
        self.peer.fail_next_write = "unanswered"
        result = await self.config.execute(self.session, Op.SET, OWN, value=.7, base_revision=4)
        self.assertEqual(result.code, "config_outcome_unknown")
        self.assertEqual(self.peer.set_requests, 2)
        self.assertEqual((await self.config.execute(self.session, Op.GET, OWN)).value, .7)
        self.assertEqual(self.transport.pending_count, 0)

    async def test_auth_logout_expiry_request_key_and_origin_guards(self):
        no_grant = await self.config.execute(self.server, Op.SET, ADMIN_VALUE, value=13, base_revision=17)
        self.assertEqual(no_grant.status, 403)
        with self.assertRaisesRegex(ConfigTransportError, "admin_key_invalid"):
            await self.config.authenticate(self.session, "invalid-synthetic-f1-key")
        grant = await self.config.authenticate(self.session, KEY)
        self.assertEqual(grant.timeout_minutes, 10)
        self.assertIsNotNone(grant.expires_at.utcoffset())
        self.assertTrue(KEY not in repr(grant))
        protected = await self.config.execute(self.server, Op.GET, PROTECTED)
        self.assertIs(protected.value, False)
        next_revision = (await self.config.execute(self.server, Op.SET, ADMIN_VALUE, value=13,
                                                   base_revision=17)).revision
        self.assertEqual(next_revision, 18)
        self.assertEqual((await self.config.execute(self.session, Op.INFO, OWN)).revision, 3)
        http = self.config.context()
        denied = await self.config.execute(http, Op.SET, ADMIN_VALUE, value=14, base_revision=next_revision)
        self.assertEqual(denied.code, "admin_required")
        self.peer.grant.logout()  # server-side policy revocation observed through permission refusal
        denied = await self.config.execute(self.server, Op.INFO, PROTECTED)
        self.assertEqual(denied.status, 403)
        self.assertIsNone(self.config.grant)
        fallback = await self.config.execute(self.server, Op.SET, ADMIN_VALUE,
                                            value=14, base_revision=18, admin_key=KEY)
        self.assertTrue(fallback.success)
        self.assertIsNone(self.config.grant)
        await self.config.authenticate(self.session, KEY)
        await self.config.logout(self.session)
        self.assertIsNone(self.config.grant)
        self.assertEqual((await self.config.execute(self.server, Op.INFO, PROTECTED)).status, 403)
        self.service.http = SettingsHTTP("ws://127.0.0.1:8001/ws/v2")
        stale = await self.config.execute(self.session, Op.INFO, OWN)
        self.assertEqual(stale.code, "stale_config_context")

    async def test_mixed_write_scopes_and_noncanonical_addresses_rejected_before_io(self):
        changes = (Change(Address(self.session, OWN), Op.SET, .6),
                   Change(Address(self.server, ADMIN_VALUE), Op.SET, 14))
        self.assertEqual((await self.config.execute(self.session, Op.BATCH, changes=changes,
                                                   base_revision=3)).code, "invalid_batch")
        self.assertEqual((await self.config.execute(self.session, Op.SET, "../bad", value=.6,
                                                   base_revision=3)).status, 422)
        self.assertEqual(self.peer.set_requests, 0)

    async def test_expiry_and_uncertain_logout_leave_stt_controls_available(self):
        granted = await self.config.authenticate(self.session, KEY)
        self.peer.clock_offset += 601
        if isinstance(self.peer.grant, SyntheticGrant):
            self.peer.grant.logout()
        self.config._grant = replace(granted, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertIsNone(self.config.grant)
        own = await self.config.execute(self.session, Op.INFO, OWN)
        self.assertTrue(own.success)
        protected = await self.config.execute(self.server, Op.INFO, PROTECTED)
        self.assertEqual(protected.status, 403)
        await self.config.authenticate(self.session, KEY)
        self.peer.ignore_logout = True
        with self.assertRaisesRegex(ConfigTransportError, "config_outcome_unknown"):
            await self.config.logout(self.session)
        blocked = await self.config.execute(self.server, Op.INFO, PROTECTED)
        self.assertEqual(blocked.code, "admin_state_unconfirmed")
        command = await self.transport.request(p.CommandType.SNAPSHOT_REQUEST)
        self.assertTrue(command.ack.accepted)
        self.peer.ignore_logout = False
        await self.config.logout(self.session)
        self.assertTrue((await self.config.execute(self.session, Op.INFO, OWN)).success)

    async def test_r1_public_categories_and_batch_with_confirmed_grant(self):
        await self.config.authenticate(self.session, KEY)
        categories = await self.config.execute(self.session, Op.CATEGORIES, public_only=True)
        self.assertEqual(categories.value, ("activation", "activation.internal", "wakeWord"))
        filtered = await self.config.execute(self.session, Op.CATEGORIES, public_only=True,
                                             filters={"prefix": "wakeWord"})
        self.assertEqual(filtered.value, ("wakeWord",))
        admin_categories = await self.config.execute(self.session, Op.CATEGORIES)
        self.assertIn("activation.private", admin_categories.value)

        changes = (Change(Address(self.session, OWN), Op.INFO),
                   Change(Address(self.session, OTHER_OWN), Op.GET),
                   Change(Address(self.session, THIRD_OWN), Op.SCHEMA))
        batch = await self.config.execute(self.session, Op.BATCH, changes=changes, public_only=True)
        self.assertTrue(batch.success)
        self.assertEqual(batch.results[OWN].value.effective, .5)
        self.assertEqual(batch.results[OTHER_OWN].value, 0)
        self.assertEqual(batch.results[THIRD_OWN].value.address.id, THIRD_OWN)
        self.assertIn(("session", "batch", None, False), self.peer.config_requests)

        for context, key in ((self.session, SESSION_PROTECTED), (self.server, PROTECTED)):
            for operation in (Op.INFO, Op.SCHEMA, Op.GET):
                boundary = len(self.peer.config_requests)
                batch = await self.config.execute(self.session, Op.BATCH, public_only=True,
                    changes=(Change(Address(self.session, OWN), Op.INFO), Change(Address(context, key), operation)))
                self.assertEqual(batch.status, 403)
                self.assertFalse(batch.results)
                self.assertNotIn(("session", "batch", None, False), self.peer.config_requests[boundary:])
        self.peer.restrict_batch_read = OWN
        denied = await self.config.execute(self.session, Op.BATCH, changes=changes, public_only=True)
        self.assertEqual(denied.status, 403)
        self.assertFalse(denied.results)
        self.assertIsNotNone(self.config.grant)

    async def test_r1_public_undo_proves_the_whole_transaction_at_current_revision(self):
        await self.config.authenticate(self.session, KEY)
        result = await self.config.execute(self.session, Op.BATCH, base_revision=3, public_only=True,
            changes=(Change(Address(self.session, OWN), Op.SET, .6), Change(Address(self.session, OTHER_OWN), Op.SET, 20)))
        self.assertTrue(result.success)
        deleted = await self.config.execute(self.session, Op.DELETE, OWN, base_revision=result.revision, public_only=True)
        self.assertTrue(deleted.success)
        self.assertEqual(set(deleted.transaction.changed_keys), {OWN, OTHER_OWN})
        self.assertEqual(self.peer.own, .5)
        self.assertEqual(self.peer.session_extras[OTHER_OWN], 0)
        result = await self.config.execute(self.session, Op.SET, OWN, value=.7,
                                           base_revision=deleted.revision, public_only=True)
        undone = await self.config.execute(self.session, Op.UNDO, base_revision=result.revision, public_only=True)
        self.assertTrue(undone.success)
        self.assertEqual(undone.transaction.changed_keys, (OWN,))

        result = await self.config.execute(self.session, Op.SET, OWN, value=.8,
                                           base_revision=undone.revision, public_only=True)
        admin = await self.config.execute(self.session, Op.BATCH, base_revision=result.revision,
            changes=(Change(Address(self.session, OWN), Op.SET, .85),
                     Change(Address(self.session, SESSION_ADMIN_WRITE), Op.SET, .9)))
        self.assertTrue(admin.success)
        for op, key, changes in (
                (Op.UNDO, None, ()), (Op.DELETE, OWN, ()),
                (Op.BATCH, None, (Change(Address(self.session, OWN), Op.DELETE),))):
            boundary = len(self.peer.config_requests)
            denied = await self.config.execute(self.session, op, key, base_revision=admin.revision,
                                               changes=changes, public_only=True)
            self.assertEqual(denied.code, "public_undo_scope_unconfirmed")
            self.assertFalse(any(sent_op == op for _, sent_op, _, _ in self.peer.config_requests[boundary:]))
        self.assertEqual(self.peer.revisions["session"], admin.revision)
        self.assertIn(("session", "delete", OWN, False), self.peer.config_requests)
        self.assertIn(("session", "undo", None, False), self.peer.config_requests)
        self.config._grant = None
        self.assertTrue(self.peer.grant.valid())
        boundary = len(self.peer.config_requests)
        denied = await self.config.execute(self.session, Op.UNDO, base_revision=admin.revision, public_only=True)
        self.assertEqual(denied.code, "public_undo_scope_unconfirmed")
        self.assertFalse(any(op == "undo" for _, op, _, _ in self.peer.config_requests[boundary:]))

    async def test_r1_public_boundary_when_server_keeps_a_locally_expired_or_revoked_grant(self):
        grant = await self.config.authenticate(self.session, KEY)
        expired = replace(grant, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        for local_grant in (grant, expired):
            self.config._grant = local_grant
            self.assertTrue(self.peer.grant.valid())
            before = len(self.peer.config_requests)
            for op, key, value, changes in (
                    (Op.SET, ADMIN_VALUE, 15, ()), (Op.UNDO, None, UNSET, ()), (Op.REFRESH, None, UNSET, ()),
                    (Op.BATCH, None, UNSET, (Change(Address(self.server, ADMIN_VALUE), Op.SET, 15),))):
                denied = await self.config.execute(self.server, op, key, value=value,
                                                   changes=changes, base_revision=17, public_only=True)
                self.assertEqual(denied.status, 403)
            self.assertEqual(len(self.peer.config_requests), before)
        self.assertTrue((await self.config.execute(self.session, Op.CATEGORIES, public_only=True)).success)
        self.assertEqual((await self.config.execute(self.session, Op.SET, SESSION_ADMIN_WRITE, value=.9,
                                                   base_revision=3, public_only=True)).status, 403)

        self.peer.ignore_logout = True
        with self.assertRaisesRegex(ConfigTransportError, "config_outcome_unknown"):
            await self.config.logout(self.session)
        self.assertTrue(self.peer.grant.valid())
        denied = await self.config.execute(self.session, Op.UNDO, base_revision=3, public_only=True)
        self.assertEqual(denied.code, "public_undo_scope_unconfirmed")
        denied = await self.config.execute(self.session, Op.SET, OWN, value=.7, base_revision=3,
                                           admin_key=KEY, public_only=True)
        self.assertEqual(denied.status, 403)
        batch = await self.config.execute(self.session, Op.BATCH, public_only=True,
                                          changes=(Change(Address(self.session, OWN), Op.INFO),))
        self.assertEqual(batch.results[OWN].value.effective, .5)
        changed = await self.config.execute(self.session, Op.SET, OWN, value=.6, base_revision=3, public_only=True)
        self.assertTrue((await self.config.execute(self.session, Op.UNDO, base_revision=changed.revision,
                                                   public_only=True)).success)
        self.assertFalse(any(has_key for _, _, _, has_key in self.peer.config_requests))


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_json_scalar_filters_revision_selector_and_per_request_key(self):
        peer = Loopback()
        seen = []

        async def respond(reader, writer):
            try:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
                request, *raw_headers = head.split("\r\n")
                method, route, _ = request.split()
                headers = dict(line.casefold().split(": ", 1) for line in raw_headers if line)
                authorized = hmac.compare_digest(headers.get("x-voicestt-admin-key", ""), KEY)
                route = unquote(route)
                seen.append((method, route, authorized))
                if method == "GET" and route.startswith("/config/categories"):
                    status, returned, revision = 200, ["wakeWord"], 17
                elif method == "GET":
                    op = "info" if route.endswith("/info") else "get"
                    key = route.removeprefix("/config/").removesuffix("/info")
                    status, returned, revision = peer.project("server", op, None if key == "info" else key, authorized)
                else:
                    if "content-length" in headers:
                        await reader.readexactly(int(headers["content-length"]))
                    status, returned, revision = 409, {"errors": [error(ADMIN_VALUE, "undo_conflict")]}, 17
                body = json.dumps(returned).encode("ascii")
                writer.write(f"HTTP/1.1 {status} F1\r\nContent-Type: application/json\r\n"
                             f"Content-Length: {len(body)}\r\nX-Settings-Revision: {revision or 17}\r\n"
                             "Connection: close\r\n\r\n".encode("ascii") + body)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        listener = await asyncio.start_server(respond, "127.0.0.1", 0)
        async with listener:
            url = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}/ws/v2"
            service = SettingsService(V2STTSession(V2TransportConfig(url=url)), V2Profile())
            config = service.config
            context = config.context()
            checked = await config.execute(context, Op.GET, PROTECTED, admin_key=KEY)
            self.assertIs(checked.value, False)
            self.assertEqual(checked.revision, 17)
            self.assertEqual(seen[:2], [("GET", f"/config/{PROTECTED}/info", True),
                                       ("GET", f"/config/{PROTECTED}", True)])
            checked = await config.execute(context, Op.CATEGORIES, filters={"writable": True})
            self.assertEqual(checked.value, ("wakeWord",))
            self.assertEqual(seen[-1], ("GET", "/config/categories?writable=true", False))
            undone = await config.execute(context, Op.DELETE, ADMIN_VALUE, base_revision=17, admin_key=KEY)
            self.assertEqual(undone.code, "undo_conflict")
            self.assertIn(("DELETE", f"/config/{ADMIN_VALUE}?baseSettingsRevision=17", True), seen)
            self.assertEqual(undone.readback.value.effective, 12)
            for operation, method, target, suffix in (
                (Op.SET, "PUT", ADMIN_VALUE, ""), (Op.UPDATE, "PATCH", ADMIN_VALUE, ""),
                (Op.RESET, "POST", ADMIN_VALUE, "/reset"), (Op.UNDO, "POST", None, "undo"),
                (Op.REFRESH, "POST", None, "refresh"),
            ):
                with self.subTest(operation=operation):
                    result = await config.execute(context, operation, target, base_revision=17, admin_key=KEY,
                        **({"value": 20} if operation in (Op.SET, Op.UPDATE) else {}))
                    self.assertEqual(result.status, 409)
                    self.assertIn((method, f"/config/{target or ''}{suffix}", True), seen)
