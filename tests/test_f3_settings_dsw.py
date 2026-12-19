"""DSW projections and the existing desktop host under F3 Config actions."""
from dataclasses import asdict, replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dynamic_settings_widget import UNSET as DSW_UNSET, ChoicesChanged, MetadataChanged

from tests.test_settings_integration_app import AppHostCase
from tests.test_settings_integration_support import ChildQtCase
from tests.test_v2_settings_service import catalog_body
from voice_stt_client.core.settings_contract import (
    Address, Definition, Facet, Operation, Result, SettingsContext, Transaction, ValueState, ValueType,
)
from voice_stt_client.core.settings_integration.coordinator import RequestCoordinator
from voice_stt_client.core.settings_service import SettingsReport, WakeCatalog
from voice_stt_client.core.settings_ui_service import ApplyContext
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.ui.settings_v2.adapters.admin import AdminAdapter
from voice_stt_client.ui.settings_v2.adapters.base import EXTENDED
from voice_stt_client.ui.settings_v2.adapters.profile import ProfileAdapter
from voice_stt_client.ui.settings_v2.adapters.server_values import key_meta, schema_datatype, to_page, to_protocol


def fixture_session(adapter, children):
    from dynamic_settings_widget import SettingsSession, SettingsView, default_registry, load_definitions

    registry = default_registry()
    definition = load_definitions({
        "format": "dynamic-settings", "version": 1, "title": "Config binding",
        "adapters": {adapter.name: adapter.name}, "default_adapter": adapter.name,
        "root": {"type": "page", "children": children},
    }, registry=registry)
    assert definition.tree is not None, definition.diagnostics
    session = SettingsSession(definition.tree, [adapter])
    view = SettingsView(session, registry)
    session.start()
    return session, view


class LocalActions(AppHostCase):
    layered_config = True

    def local_action(self, operation, **params):
        response = self.page.local.invoke("config", {"operation": operation, **params})
        self.pump(response.done)
        return response.result()

    def test_local_dsw_action_batch_reset_and_revision_in_real_temp_profile(self):
        from voice_stt_client.core.config import AppConfig

        key = "text_injection.append_space"
        other = "clipboard.restore_previous"
        initial = self.local_action("info", key=key)
        self.assertTrue(initial.ok)
        self.assertEqual(initial.data["context"]["facet"], "local")
        self.assertFalse(initial.data["value"]["effective"])
        revision = initial.data["revision"]
        result = self.local_action("batch", base_revision=revision, operations={
            key: {"operation": "set", "value": True},
            other: {"operation": "update", "value": True},
        })
        self.assertTrue(result.ok, result.message)
        self.assertEqual(set(result.data["transaction"]["changed_keys"]), {key, other})
        conflict = self.local_action("reset", key=key, base_revision=revision)
        self.assertFalse(conflict.ok)
        self.assertEqual(conflict.data["status"], 409)
        self.assertTrue(conflict.data["readback"]["value"]["effective"])
        persisted = AppConfig.load(self.path(), environ={})
        self.assertTrue(persisted.text_injection.append_space)
        self.assertTrue(persisted.clipboard.restore_previous)
        reset = self.local_action("reset", key=key, base_revision=result.data["revision"])
        self.assertTrue(reset.ok)
        self.assertEqual(reset.data["value"]["requested_source"], "packaged")
        self.assertFalse(self.local_action("undo", base_revision=reset.data["revision"]).ok)
        self.assertFalse(self.local_action("set", key="server.url", base_revision=reset.data["revision"],
                                           value="wss://example.test/ws/v2").ok)

    def test_unplaced_native_map_uses_structured_action_and_reports_restart(self):
        key = "logging.channel_levels"
        initial = self.local_action("info", key=key)
        self.assertTrue(initial.ok)
        self.assertEqual(initial.data["value"]["definition"]["type"], "string_map")
        revision = initial.data["revision"]
        added = self.local_action("update", key=key, base_revision=revision, value={"f3": "WARNING"})
        self.assertTrue(added.ok, added.message)
        self.assertEqual(added.data["value"]["requested"]["f3"], "WARNING")
        self.assertNotIn("f3", added.data["value"]["effective"])
        self.assertTrue(added.data["transaction"]["requires_restart"])
        removed = self.local_action("remove", key=key, base_revision=added.data["revision"], value="f3")
        self.assertTrue(removed.ok)
        self.assertNotIn("f3", removed.data["value"]["requested"])


@unittest.skipUnless(EXTENDED, "DSW dev1 contract")
class LocalBindingActions(AppHostCase):
    layered_config = True

    def test_map_binding_actions_keep_pending_and_unknown_drafts(self):
        from dynamic_settings_widget import WriteStatus

        key = "logging.channel_levels"
        session, view = fixture_session(self.page.local, [
            {"id": "channels", "type": "setting", "label": "Kanäle", "datatype": "string_map", "bind": key},
            {"id": "update", "type": "action", "label": "Ergänzen", "action": {
                "setting": "channels", "operation": "update", "params": {"value": {"f3-action": "WARNING"}}}},
        ])
        self.addCleanup(view.close)
        self.addCleanup(session.close)
        self.pump(lambda: "update" in session.operations("channels"))
        self.assertNotIn("undo", session.operations("channels"))
        self.assertTrue(session.trigger("update"))
        self.pump(lambda: session.action_state("update").result is not None)
        result = session.action_state("update").result
        self.assertIs(result.status, WriteStatus.PENDING, result)
        self.assertEqual(result.details.affected_keys, (key,))
        self.assertEqual(session.state("channels").apply_info.status, "deferred")
        self.assertEqual(session.state("channels").requested["f3-action"], "WARNING")
        self.assertNotIn("f3-action", session.state("channels").effective)
        self.assertEqual(session.state("channels").requested_source.kind, "persistent")
        session.edit("channels", {"draft": "ERROR"})

        def without_readback(operation, *, base_revision, done, **_):
            done(Result(self.host.local_config.context, operation, 200, "applied", base_revision + 1,
                        transaction=Transaction(True, "applied", base_revision + 1, (key,))))

        with patch.object(self.host.local_config, "mutate", side_effect=without_readback) as mutate:
            self.assertTrue(session.trigger("update"))
            self.pump(lambda: session.action_state("update").result is not None)
            self.assertIs(session.action_state("update").result.status, WriteStatus.UNKNOWN)
            self.settle()
            mutate.assert_called_once()
            self.assertEqual(session.state("channels").draft, {"draft": "ERROR"})
            session.discard("channels")
            self.assertIs(session.state("channels").draft, DSW_UNSET)
            mutate.assert_called_once()


class RemoteProjection(unittest.TestCase):
    def view(self, *, generation=4, server_revision=5, hidden=False, catalog_revision=1):
        session = SettingsContext(Facet.SESSION, "https://example.test", generation, "session")
        server = SettingsContext(Facet.SERVER, "https://example.test", generation)
        setting = Definition(Address(session, "recorder.initialPrompt"), ValueType.STRING, default=None,
                             nullable=True, read_auth="admin" if hidden else "session",
                             write_auth="session", operations=frozenset({Operation.INFO, Operation.SET}),
                             declared_scope="session", apply_policy="live")
        structured = Definition(Address(session, "recorder.limits"), ValueType.OBJECT, default={"low": 5},
                                read_auth="session", declared_scope="session", writable=False)
        server_setting = Definition(Address(server, "recorder.initialPrompt"), ValueType.STRING,
                                    nullable=True, read_auth="session", write_auth="admin",
                                    default="compiled", operations=frozenset({Operation.INFO, Operation.SET}),
                                    declared_scope="session", has_server_default=True)
        states = {setting.address.id: ValueState(setting, 4, None, None, "session_override", "session_override", "effective"),
                  structured.address.id: ValueState(structured, 4, {"low": 5}, {"low": 5}, "config", "config", "effective")}
        report = SettingsReport(generation, "session", 4, server_revision, {},
                                {"recorder.initialPrompt": None}, {"recorder.initialPrompt": None},
                                {}, {}, catalog_revision, False, states=states,
                                server_states={server_setting.address.id: ValueState(server_setting, server_revision,
                                    "server pending", "server active", "runtime", "config", "deferred")})
        return SimpleNamespace(origin=session.origin, context=ApplyContext(generation, "session", None, ()),
            profile=asdict(V2Profile()), connected_ready=True, connected_wake_ids=(),
            connected_triggers={"manual": True, "wakeWord": False}, uses_config=True, profile_origin=None,
            schema={name: state.definition for name, state in states.items()}, server_schema={server_setting.address.id: server_setting},
            settings=report, server_requested={"recorder.initialPrompt": "server pending"},
            server_effective={"recorder.initialPrompt": "server active"}, metadata_error=None,
            catalog=WakeCatalog.parse(catalog_body(catalog_revision)), pause=SimpleNamespace(
                desired_manual=False, desired_wake_word=False, confirmed_manual=False, confirmed_wake_word=False),
            models=None, admin_verified=False, credential_saved=False, credential_target=None)

    def test_dynamic_metadata_nullable_and_permissions_stay_faceted(self):
        profile = ProfileAdapter(None, SimpleNamespace(), expected={}, decide=None)
        admin = AdminAdapter(None, SimpleNamespace(), expected={})
        view = self.view()
        profile.take_view(view)
        admin.take_view(view)
        name = "session.recorder.initialPrompt"
        self.assertTrue(profile.describe().keys[name].writable)
        self.assertTrue(profile.describe().keys[name].constraints["optional"])
        self.assertIsNone(profile.read([name])[0].effective)
        self.assertEqual(profile.read([name])[0].default, "server active")
        if EXTENDED:
            meta = profile.describe().keys["session.recorder.limits"]
            self.assertEqual(meta.datatype, "object")
            self.assertFalse(meta.writable)
            self.assertEqual(profile.current("session.recorder.limits").effective, {"low": 5})
            self.assertTrue(profile.read([name])[0].authoritative)
            self.assertEqual(profile.read([name])[0].requested_source.kind, "session_override")
        else:
            self.assertNotIn("session.recorder.limits", profile.describe().keys)
        self.assertEqual(admin.describe().keys["recorder.initialPrompt"].permission, "server_admin")
        readback = admin.read(["recorder.initialPrompt"])[0]
        self.assertEqual((readback.requested, readback.effective), ("server pending", "server active"))
        self.assertIn("deferred", readback.message)

        events = []
        profile.subscribe(events.append)
        view = self.view(hidden=True, catalog_revision=2)
        profile.take_view(view)
        self.assertNotIn(name, profile.describe().keys)
        self.assertIs(profile.read([name])[0].effective, DSW_UNSET)
        self.assertTrue(any(isinstance(event, MetadataChanged) for event in events))
        self.assertTrue(any(isinstance(event, ChoicesChanged) for event in events))

    def test_revision_change_even_with_unchanged_value_marks_old_draft_conflict(self):
        admin = AdminAdapter(None, SimpleNamespace(), expected={})
        admin.take_view(self.view(server_revision=5))
        rev = admin.current("recorder.initialPrompt").revision
        admin.take_view(self.view(server_revision=6))
        self.assertGreater(admin.current("recorder.initialPrompt").revision, rev)

    def test_profile_reset_and_transient_reset_use_different_authorities(self):
        view = self.view()
        view.profile["desired_settings"]["recorder.initialPrompt"] = "explicit"
        seen = []

        def send(command, payload, callback):
            seen.append((command, payload))
            if command == "apply_profile":
                current = SimpleNamespace(**vars(view))
                current.profile = payload["profile"]
            else:
                context = SettingsContext(payload["facet"], view.origin, 4, "session")
                current = SimpleNamespace(config_result=Result(context, Operation.RESET, 200, "applied", 5))
            callback(SimpleNamespace(view=current, error=None))
            return True

        lease = SimpleNamespace(view=view, revision=1, send=send)
        coordinator = RequestCoordinator(lambda callback: callback(), lambda *_: lambda: None)
        adapter = ProfileAdapter(coordinator, lease, expected={}, decide=None)
        adapter.take_view(view)
        config_reset = adapter.invoke("config", {"operation": "reset", "key": "recorder.initialPrompt", "base_revision": 4})
        self.assertTrue(config_reset.result().ok)
        self.assertEqual(seen[-1][0], "config_operation")
        self.assertEqual(seen[-1][1]["facet"], Facet.SESSION)
        self.assertEqual(view.profile["desired_settings"]["recorder.initialPrompt"], "explicit")
        persisted_reset = adapter.invoke("reset_profile", {"key": "recorder.initialPrompt", "base_revision": 4})
        self.assertTrue(persisted_reset.result().ok)
        self.assertEqual(seen[-1][0], "apply_profile")
        self.assertNotIn("recorder.initialPrompt", seen[-1][1]["profile"]["desired_settings"])
        self.assertEqual(seen[-1][1]["session_fields"], (("desired", "recorder.initialPrompt"),))
        if EXTENDED:
            from dynamic_settings_widget import WriteStatus
            results = adapter._results(SimpleNamespace(view=None, error="drain_pending_retry"),
                                       view.profile, [name := "session.recorder.initialPrompt"])
            self.assertEqual(results[0].key, name)
            self.assertIs(results[0].status, WriteStatus.UNKNOWN)

    def test_server_refresh_keeps_scope_followups_and_excludes_keys_from_transport_params(self):
        view = self.view()
        view.admin_verified = True
        seen = []

        def send(command, payload, callback):
            seen.append((command, payload))
            context = SettingsContext(Facet.SERVER, view.origin, 4, "session", "ws")
            txn = Transaction(True, "applied", 6, changed_keys=("logging.request.maxFileBytes", "logging.request.backupCount"))
            current = SimpleNamespace(config_result=Result(context, Operation.REFRESH, 200, "applied", 6, transaction=txn))
            callback(SimpleNamespace(view=current, error=None))
            return True

        queued = []
        lease = SimpleNamespace(view=view, revision=1, send=send)
        coordinator = RequestCoordinator(queued.append, lambda *_: lambda: None)
        admin = AdminAdapter(coordinator, lease, expected={})
        admin.take_view(view)

        def drain():
            while queued:
                queued.pop(0)()

        future = admin.invoke("config", {"operation": "refresh", "base_revision": 5})
        drain()
        result = future.result()
        self.assertTrue(result.ok)
        self.assertEqual(result.data["context"]["facet"], "server")
        self.assertEqual(len(result.data["transaction"]["changed_keys"]), 2)
        command, payload = seen[0]
        self.assertEqual(command, "config_operation")
        self.assertTrue(payload["privileged"])
        self.assertNotIn("admin_key", payload)
        self.assertFalse(admin.invoke("config", {"operation": "refresh", "admin_key": "ignored"}).ok)

        stale = admin.invoke("config", {"operation": "refresh", "base_revision": 5})
        lease.view = self.view(generation=5)
        drain()
        self.assertFalse(stale.result().ok)
        self.assertEqual(len(seen), 1)

    @unittest.skipUnless(EXTENDED, "DSW dev1 contract")
    def test_nested_constraints_and_native_values(self):
        view = self.view()
        address = Address(SettingsContext(Facet.SERVER), "logging.eventStore.status")
        status = Definition(address, ValueType.OBJECT, constraints={"properties": {
            "counts": {"type": "int_list", "constraints": {"items": {"min": 0}, "uniqueItems": True}},
            "last": {"type": "string", "nullable": True, "constraints": {"maxLength": 40}},
        }, "required": ["counts"], "additionalProperties": False})
        meta = key_meta(status, "object", writable=True)
        self.assertFalse(meta.writable)
        self.assertEqual(meta.constraints["properties"]["counts"],
                         {"datatype": "int_list", "optional": False, "items": {"min": 0}, "unique_items": True})
        self.assertFalse(meta.constraints["additional_properties"])
        with self.assertLogs("voice_stt_client.ui.settings_v2.adapters.server_values", "WARNING"):
            self.assertIsNone(key_meta(replace(status, constraints={"unrecognizedBound": 1}), "object", writable=True))
        ordered = replace(status, type=ValueType.STRING_LIST, constraints={"minItems": 1, "items": {"minLength": 1}})
        self.assertEqual(schema_datatype(ordered), "string_list")
        self.assertEqual(schema_datatype(replace(ordered, multiple=True)), "multi_choice")
        self.assertEqual(to_page(ordered, ("second", "first", "second")), ["second", "first", "second"])
        delays = replace(status, type=ValueType.FLOAT_LIST, constraints={"items": {"min": 0}, "unit": "s"})
        self.assertEqual(key_meta(delays, "float_list", writable=True).constraints["items"], {"min": 0})
        self.assertIs(type(to_protocol(delays, [2, .5])[0]), int)
        self.assertIs(type(to_protocol(delays, [2, .5])[1]), float)
        aliases = replace(status, type=ValueType.STRING_MAP, nullable=True, constraints={})
        self.assertIsNone(to_protocol(aliases, None))
        self.assertEqual(to_protocol(aliases, {}), {})
        self.assertIs(to_page(aliases, DSW_UNSET), DSW_UNSET)
        small = replace(view.schema["recorder.initialPrompt"], type=ValueType.INT,
                        constraints={"min": 1, "max": 30001, "unit": "ms"})
        self.assertEqual(schema_datatype(small), "float")
        self.assertEqual(to_protocol(small, to_page(small, 1001)), 1001)
        wide = replace(small, constraints={"min": 0, "max": 2**63 - 1, "unit": "ms"})
        with self.assertRaisesRegex(ValueError, "invalid_seconds"):
            to_protocol(wide, 2, datatype="float")
        self.assertEqual(to_protocol(small, 1001, datatype="int"), 1001)

    @unittest.skipUnless(EXTENDED, "DSW dev1 contract")
    def test_admin_binding_rechecks_revision_scope_and_grant_generation(self):
        from dynamic_settings_widget import WriteStatus

        view = self.view()
        view.admin_verified = True
        key = "recorder.initialPrompt"
        definition = view.server_schema[key]
        view.server_schema[key] = replace(definition, operations=definition.operations | {Operation.RESET})
        queued, sent = [], []
        lease = SimpleNamespace(view=view, revision=1, send=lambda *args: sent.append(args))
        admin = AdminAdapter(RequestCoordinator(queued.append, lambda *_: lambda: None), lease, expected={})
        admin.take_view(view)
        params = dict(operation="reset", key=key, base_revision=admin.revision(key))
        self.assertIs(admin.invoke("binding_config", params).status, WriteStatus.DENIED)
        admin._set_grant(True)
        self.assertIs(admin.invoke("binding_config", dict(params, privileged=True)).status, WriteStatus.REJECTED)
        self.assertIs(admin.invoke("binding_config", dict(params, base_revision=5)).status, WriteStatus.CONFLICT)
        batch = dict(params, operation="batch", operations={
            key: {"operation": "reset"}, "models.engine.customPaths[faster_whisper]": {
                "operation": "set", "value": ["disabled"]},
        })
        future = admin.invoke("binding_config", batch)
        while queued:
            queued.pop(0)()
        self.assertIs(future.result().status, WriteStatus.REJECTED)
        future = admin.invoke("binding_config", params)
        admin._set_grant(False)
        admin._set_grant(True)
        while queued:
            queued.pop(0)()
        self.assertIs(future.result().status, WriteStatus.DENIED)
        future = admin.invoke("binding_config", params)
        lease.view = self.view(generation=7)
        while queued:
            queued.pop(0)()
        self.assertIs(future.result().status, WriteStatus.CONFLICT)
        self.assertFalse(sent)
        lease.view = view

        def lost_after_send(command, payload, callback):
            sent.append(command)
            callback(SimpleNamespace(view=None, error="admin_check_required"))
            return True

        lease.send = lost_after_send
        future = admin.invoke("binding_config", params)
        while queued:
            queued.pop(0)()
        self.assertIs(future.result().status, WriteStatus.UNKNOWN)
        self.assertEqual(sent, ["config_operation"])

    @unittest.skipUnless(EXTENDED, "DSW dev1 contract")
    def test_admin_alias_projection_and_concrete_protected_selector(self):
        view = self.view()
        context = SettingsContext(Facet.SERVER, view.origin, 4)
        key, protected = "openai.modelAliases", "models.engine.customPaths[faster_whisper]"
        aliases = Definition(Address(context, key), ValueType.STRING_MAP, nullable=True, default=None,
                             operations=frozenset({Operation.INFO, Operation.SET, Operation.UPDATE, Operation.REMOVE}),
                             declared_scope="server", write_auth="admin", read_auth="session")
        paths = Definition(Address(context, protected), ValueType.STRING_LIST, selector_pattern="[a-z_]+",
                           declared_scope="server", write_auth="admin", read_auth="admin")
        view.server_schema.update({key: aliases, protected: paths})
        view.admin_verified = True
        view.server_requested = {key: {}, protected: ["internal path"]}
        view.server_effective = {key: None, protected: ["internal path"]}
        view.settings = replace(view.settings, server_states={
            key: ValueState(aliases, 5, {}, None, "runtime", "config", "deferred"),
            protected: ValueState(paths, 5, ["internal path"], ["internal path"], "config", "config", "effective")})
        admin = AdminAdapter(None, SimpleNamespace(), expected={})
        admin.take_view(view)
        meta = admin.describe().keys[key]
        self.assertEqual(meta.datatype, "string_map")
        self.assertTrue(meta.constraints["optional"])
        self.assertFalse(meta.operations["remove"].available)
        admin._set_grant(True)
        meta = admin.describe().keys[key]
        self.assertEqual(meta.operations["remove"].permission, "server_admin")
        self.assertTrue(meta.operations["remove"].available)
        self.assertEqual(admin.current(key).requested, {})
        self.assertIsNone(admin.current(key).effective)
        self.assertNotIn(protected, admin.describe().keys)
        self.assertIs(admin.read([protected])[0].effective, DSW_UNSET)
        from voice_stt_client.ui.settings_v2.adapters.config_actions import config_result
        result = config_result(Result(context, Operation.GET, 200, "ok", 5, ["internal path"]),
                               public_keys={key}, key=protected)
        self.assertNotIn("value", result.data)


@unittest.skipUnless(EXTENDED, "DSW dev1 contract")
class ExactIntBinding(ChildQtCase):
    def test_native_milliseconds_through_registry_and_profile_write(self):
        from dynamic_settings_widget import WriteStatus
        from voice_stt_client.ui.settings_v2.qt_support import GuiDispatcher, make_coordinator

        view = RemoteProjection().view()
        key = "recording.preRoll.bufferMs"
        maximum = 2**63 - 1
        definition = Definition(Address(SettingsContext(Facet.SESSION, view.origin, 4, "session"), key), ValueType.INT,
                                constraints={"min": 0, "max": maximum, "unit": "ms"}, declared_scope="session",
                                read_auth="session", declared_auth="session", setup_only=True, apply_policy="next_session")
        view.schema[key] = definition
        view.settings = replace(view.settings, states={
            key: ValueState(definition, 4, maximum, maximum, "server_default", "server_default", "effective")})
        seen = []

        def send(command, payload, callback):
            wire = payload["profile"]["desired_settings"].get(key, maximum)
            seen.append((command, wire))
            if wire != maximum - 2:
                revision = lease.view.settings.session_revision + 1
                lease.view = SimpleNamespace(**vars(view))
                lease.view.profile = payload["profile"]
                lease.view.settings = replace(view.settings, session_revision=revision, states={
                    key: ValueState(definition, revision, wire, wire, "session_override", "session_override", "effective")})
            callback(SimpleNamespace(view=lease.view, error=None))
            return True

        dispatcher = GuiDispatcher()
        self.addCleanup(dispatcher.close)
        coordinator = make_coordinator(dispatcher, timeout=5)
        self.addCleanup(coordinator.close)
        lease = SimpleNamespace(view=view, revision=1, send=send)
        adapter = ProfileAdapter(coordinator, lease, expected={}, decide=None)
        adapter.take_view(view)
        session, widget = fixture_session(adapter, [{
            "id": "duration", "type": "setting", "label": "Millisekunden", "datatype": "int",
            "widget": "exact_int", "bind": "session." + key,
        }, {
            "id": "reset", "type": "action", "label": "Profilwunsch aufheben",
            "action": {"setting": "duration", "operation": "reset_profile"},
        }])
        self.addCleanup(widget.close)
        self.addCleanup(session.close)
        self.pump(lambda: session.access("duration").editable)
        metadata = adapter.describe().keys["session." + key]
        self.assertEqual((metadata.constraints["max"], metadata.constraints["unit"]), (maximum, "ms"))
        self.assertNotIn("reset", metadata.operations)
        self.assertIn("reset_profile", metadata.operations)
        editor = widget.widgets["duration"].editor
        self.assertEqual(editor.value(), maximum)
        self.assertFalse(seen)
        wanted = maximum - 1
        editor.line_edit.setText(str(wanted))
        editor.line_edit.textEdited.emit(str(wanted))
        editor.commit()
        self.assertEqual(session.state("duration").draft, wanted)
        submission = session.submit()
        self.pump(lambda: submission.finished)
        self.assertIs(submission.results["duration"].status, WriteStatus.APPLIED)
        self.assertEqual(seen, [("apply_profile", wanted)])
        self.assertIs(type(seen[0][1]), int)
        self.assertEqual(editor.value(), wanted)
        self.assertTrue(session.trigger("reset"))
        self.pump(lambda: session.action_state("reset").result is not None)
        self.assertIs(session.action_state("reset").result.status, WriteStatus.APPLIED)
        self.assertEqual(lease.view.profile["desired_settings"], {})
        self.assertEqual(editor.value(), maximum)

        session.edit("duration", maximum - 2)
        submission = session.submit()
        self.pump(lambda: submission.finished)
        self.assertIs(submission.results["duration"].status, WriteStatus.UNKNOWN)
        self.settle()
        self.assertEqual(session.state("duration").draft, maximum - 2)
        self.assertEqual(seen, [("apply_profile", wanted), ("apply_profile", maximum),
                                ("apply_profile", maximum - 2)])
