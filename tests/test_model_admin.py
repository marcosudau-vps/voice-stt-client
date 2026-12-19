"""AP-FINAL-DELIVERY: admin engine/model selection and lifecycle (core, Qt-free).

Real ``SettingsUISession``/``SettingsService``/``ModelAdminService`` on the
deterministic settings socket and a simulated model server
(``tests.model_admin_support``). No request reaches a real server.
"""
from __future__ import annotations

import asyncio
import unittest

from voice_stt_client.core import model_admin as m
from voice_stt_client.core.settings_service import SettingsError, SettingsHTTP
from tests.model_admin_support import SECRET, ModelFakeHTTP
from tests.test_v2_settings_ui import runtime

FINAL, TINY = "faster_whisper/small", "faster_whisper/tiny"
KROKO, KROKO2, PRO = "kroko_onnx/kroko-de-community-64-l", "kroko_onnx/kroko-de-community-32-l", "kroko_onnx/kroko-de-pro-128-l"
SHARED = (FINAL, FINAL, True)


class Routes(unittest.IsolatedAsyncioTestCase):
    async def test_model_routes_are_admin_only_with_exact_methods(self):
        http = SettingsHTTP("wss://stt.voice.marcosudau.com/ws/v2")
        for method, path, key in (("GET", "/api/models", None), ("PUT", "/api/models", SECRET),
                                  ("DELETE", "/api/models/active", SECRET), ("POST", "/api/models/active", SECRET),
                                  ("POST", "/api/models/refresh", SECRET), ("PATCH", "/api/config", SECRET),
                                  ("POST", "/api/kroko/license/refresh", SECRET)):
            with self.subTest(method=method, path=path):
                with self.assertRaisesRegex(SettingsError, "unsupported_http_route"):
                    await http.request(method, path, admin_key=key)
        with self.assertRaisesRegex(SettingsError, "invalid_http_timeout"):
            await http.request("GET", "/api/v2/settings/schema", timeout=60)
        with self.assertRaisesRegex(SettingsError, "invalid_http_timeout"):
            await http.request("POST", "/api/models/load", admin_key=SECRET, timeout=1000)
        self.assertIsNone(http._worker)

    def test_parse_fails_closed_and_drops_paths_and_secrets(self):
        body = ModelFakeHTTP().models_body()
        snapshot = m.parse_models(body, "https://x.test")
        text = repr(snapshot)
        for forbidden in ("C:/private", "keyPresent", "modelUuid", "path"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(m.selection_of(snapshot), m.Selection(*SHARED))
        self.assertFalse(snapshot.entry(PRO).available)
        self.assertEqual(snapshot.management.kroko_status, "ABSENT")
        for broken in ({**body, "object": "dict"}, {**body, "data": [{"id": "x"}]},
                       {**body, "lifecycle": {**body["lifecycle"], "state": "warm"}},
                       {**body, "active": {"final": {"engine": "faster_whisper"}}},
                       {**body, "data": body["data"] + body["data"][:1]}):
            with self.subTest(broken=list(broken)), self.assertRaisesRegex(SettingsError, "invalid_models_response"):
                m.parse_models(broken, "https://x.test")


class Core(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http = ModelFakeHTTP()
        self.ui, self.socket, _, self.backend, _, self._cleanup = await runtime(http=self.http)

    async def asyncTearDown(self):
        await self._cleanup()

    async def verified(self, read=True):
        await self.ui.verify(SECRET)
        if read:
            return await self.ui.models_read()

    async def test_locked_lease_never_reads_or_writes_models(self):
        for call in (self.ui.models_read(), self.ui.models_load(), self.ui.models_unload(),
                     self.ui.models_switch(TINY, TINY, True, expected=SHARED),
                     self.ui.models_lifecycle({"idleTimeoutSeconds": 60}, expected={})):
            with self.assertRaisesRegex(SettingsError, "admin_check_required"):
                await call
        self.assertEqual(self.http.model_calls, [])
        self.assertIsNone(self.ui.view().models)

    async def test_read_shows_catalog_lanes_lifecycle_and_kroko_state(self):
        view = await self.verified()
        snapshot = view.models.snapshot
        self.assertEqual(m.selection_of(snapshot), m.Selection(*SHARED))
        self.assertTrue(snapshot.lifecycle.loaded)
        self.assertEqual({item.value for item in snapshot.catalog if item.available},
                         {FINAL, TINY, KROKO, KROKO2})
        self.assertFalse(view.models.reconcile_required)
        self.assertEqual(self.http.model_calls, [("GET", "/api/models", None, None)])
        self.assertNotIn(SECRET, repr(view) + repr(self.http.model_calls))

    async def test_pending_pro_license_sends_switch_but_server_can_refuse(self):
        item = next(row for row in self.http.catalog_models if row["id"] == PRO.split("/")[1])
        item["switchRequiresLicenseCheck"] = True
        view = await self.verified()
        catalog_entry = view.models.snapshot.entry(PRO)
        self.assertFalse(catalog_entry.available)
        self.assertTrue(catalog_entry.selectable)
        with self.assertRaisesRegex(SettingsError, "models_switch_rejected"):
            await self.ui.models_switch(PRO, PRO, True, expected=SHARED)
        self.assertEqual(len(self.http.puts()), 1)
        self.assertEqual(m.selection_of(self.ui.view().models.snapshot), m.Selection(*SHARED))

    async def test_switch_sends_only_lane_fields_once_and_confirms_by_readback(self):
        await self.verified()
        view = await self.ui.models_switch(TINY, KROKO, False, expected=SHARED)
        puts = self.http.puts()
        self.assertEqual(len(puts), 1)
        method, path, body, timeout = puts[0]
        self.assertEqual((method, path, timeout), ("PUT", "/api/models/active", m.MUTATION_TIMEOUT))
        self.assertEqual(body, {"transcription_engine": "faster_whisper", "model": "tiny",
                                "realtime_transcription_engine": "kroko_onnx",
                                "realtime_model": "kroko-de-community-64-l", "use_main_model_for_realtime": False})
        self.assertNotIn("language", body)
        self.assertEqual(view.models.last_result, "switch_reloaded")
        self.assertEqual(m.selection_of(view.models.snapshot), m.Selection(TINY, KROKO, False))
        # read, prepare-read, PUT, readback
        self.assertEqual([c[0] for c in self.http.model_calls], ["GET", "GET", "PUT", "GET"])

    async def test_shared_lane_sends_main_model_for_realtime(self):
        await self.verified()
        view = await self.ui.models_switch(TINY, KROKO, True, expected=SHARED)
        body = self.http.puts()[0][2]
        self.assertEqual((body["realtime_model"], body["use_main_model_for_realtime"]), ("tiny", True))
        self.assertEqual(m.selection_of(view.models.snapshot), m.Selection(TINY, TINY, True))

    async def test_switch_while_unloaded_is_saved_for_the_next_load(self):
        self.http.life.update(loaded=False, state="unloaded")
        await self.verified()
        view = await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(view.models.last_result, "switch_saved")

    async def test_confirmed_switch_refreshes_public_model_status_but_rejection_does_not(self):
        self.http.life.update(loaded=False, state="unloaded")
        notifications = []
        self.ui.on_model_state_changed = lambda: notifications.append(True)
        await self.verified()
        with self.assertRaises(SettingsError):
            await self.ui.models_switch(PRO, PRO, True, expected=SHARED)
        self.assertEqual(notifications, [])
        view = await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(view.models.last_result, "switch_saved")
        self.assertEqual(notifications, [True])

    async def test_client_validation_rejects_before_any_mutation(self):
        await self.verified()
        cases = ((PRO, PRO, True, "model_unavailable"), ("faster_whisper/medium", FINAL, True, "model_unavailable"),
                 ("faster_whisper/large", FINAL, True, "model_not_in_catalog"),
                 (TINY, TINY, False, "model_shared_required"), (KROKO, KROKO2, False, "kroko_single_identity"),
                 (FINAL, FINAL, True, "empty_settings_patch"), ("no-slash", FINAL, True, "invalid_choice"),
                 (TINY, FINAL, "yes", "invalid_type"))
        for final, realtime, shared, code in cases:
            with self.subTest(code=code, final=final):
                with self.assertRaises(SettingsError) as caught:
                    await self.ui.models_switch(final, realtime, shared, expected=SHARED)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.http.puts(), [])

    async def test_stale_draft_is_a_conflict_without_put(self):
        await self.verified()
        self.http.active["final"] = ("faster_whisper", "tiny")  # another admin, meanwhile
        with self.assertRaisesRegex(SettingsError, "models_changed_concurrently"):
            await self.ui.models_switch(KROKO, KROKO, True, expected=SHARED)
        self.assertEqual(self.http.puts(), [])

    async def test_server_rejection_400_is_certain_and_needs_no_reconcile(self):
        await self.verified()
        self.http.status_for[("PUT", "/api/models/active")] = 400
        with self.assertRaisesRegex(SettingsError, "models_switch_rejected"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertFalse(self.ui.view().models.reconcile_required)
        del self.http.status_for[("PUT", "/api/models/active")]
        await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(len(self.http.puts()), 2)

    async def test_unknown_outcome_blocks_mutations_until_explicit_read(self):
        await self.verified()
        self.http.unknown_for.add(("PUT", "/api/models/active"))
        with self.assertRaisesRegex(SettingsError, "models_outcome_unknown"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertTrue(self.ui.view().models.reconcile_required)
        # No automatic retry: one PUT. A new lease is blocked as well.
        self.assertEqual(len(self.http.puts()), 1)
        for call in (self.ui.models_load(), self.ui.models_unload(),
                     self.ui.models_lifecycle({"idleTimeoutSeconds": 60.0}, expected={})):
            with self.assertRaisesRegex(SettingsError, "models_reconcile_required"):
                await call
        self.assertEqual(len(self.http.puts()), 1)
        view = await self.ui.models_read()
        self.assertFalse(view.models.reconcile_required)
        self.assertEqual(m.selection_of(view.models.snapshot), m.Selection(TINY, TINY, True))

    async def test_worker_failure_500_and_unconfirmed_readback_are_unknown(self):
        await self.verified()
        self.http.status_for[("PUT", "/api/models/active")] = 500
        with self.assertRaisesRegex(SettingsError, "models_switch_failed"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertTrue(self.ui.view().models.reconcile_required)
        await self.ui.models_read()
        del self.http.status_for[("PUT", "/api/models/active")]
        self.http.ignore_for.add(("PUT", "/api/models/active"))
        with self.assertRaisesRegex(SettingsError, "models_not_confirmed"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertTrue(self.ui.view().models.reconcile_required)

    async def test_lifecycle_is_a_separate_validated_operation(self):
        await self.verified()
        expected = self.ui.view().models.snapshot.lifecycle.requested()
        for changes, code in (({"idleTimeoutSeconds": 0.5}, "out_of_range"), ({"model": "tiny"}, "unsupported_key"),
                              ({"automaticUnloadEnabled": 1}, "invalid_type"), ({}, "empty_settings_patch"),
                              ({"idleTimeoutSeconds": 900}, "empty_settings_patch")):
            with self.subTest(code=code), self.assertRaises(SettingsError) as caught:
                await self.ui.models_lifecycle(changes, expected=expected)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.http.puts(), [])
        view = await self.ui.models_lifecycle({"idleTimeoutSeconds": 60, "automaticUnloadEnabled": False},
                                              expected=expected)
        self.assertEqual(self.http.puts()[0][1:3], ("/api/models/lifecycle",
                                                    {"idleTimeoutSeconds": 60.0, "automaticUnloadEnabled": False}))
        self.assertEqual(view.models.snapshot.lifecycle.idle_timeout, 60.0)
        self.assertEqual(view.models.last_result, "configure_lifecycle")
        with self.assertRaisesRegex(SettingsError, "models_changed_concurrently"):
            await self.ui.models_lifecycle({"memoryPolicyEnabled": False}, expected=expected)

    async def test_explicit_load_unload_and_busy_409(self):
        await self.verified()
        with self.assertRaisesRegex(SettingsError, "models_already_loaded"):
            await self.ui.models_load()
        self.http.busy = True
        with self.assertRaisesRegex(SettingsError, "models_unload_busy"):
            await self.ui.models_unload()
        self.assertTrue(self.ui.view().models.snapshot.lifecycle.loaded)
        self.assertFalse(self.ui.view().models.reconcile_required)
        self.http.busy = False
        view = await self.ui.models_unload()
        self.assertFalse(view.models.snapshot.lifecycle.loaded)
        with self.assertRaisesRegex(SettingsError, "models_already_unloaded"):
            await self.ui.models_unload()
        view = await self.ui.models_load()
        self.assertTrue(view.models.snapshot.lifecycle.loaded)
        self.assertEqual([c[1] for c in self.http.puts()], ["/api/models/unload", "/api/models/unload",
                                                            "/api/models/load"])

    async def test_automatic_unload_is_not_an_error(self):
        self.http.life.update(loaded=False, state="unloaded")
        view = await self.verified()
        self.assertIsNone(view.models.last_error)
        self.assertEqual(view.models.snapshot.lifecycle.state, "unloaded")

    async def test_401_revokes_verification_and_drops_the_snapshot(self):
        await self.verified()
        self.http.status_for[("GET", "/api/models")] = 401
        with self.assertRaisesRegex(SettingsError, "admin_unauthorized"):
            await self.ui.models_read()
        view = self.ui.view()
        self.assertFalse(view.admin_verified)
        self.assertIsNone(view.models)
        with self.assertRaisesRegex(SettingsError, "admin_check_required"):
            await self.ui.models_load()

    async def test_revoke_and_origin_change_end_model_rights(self):
        await self.verified()
        self.ui.revoke_admin()
        self.assertIsNone(self.ui.view().models)
        await self.verified()
        self.ui.settings.http.origin = "https://other.test"
        with self.assertRaisesRegex(SettingsError, "server_origin_changed"):
            await self.ui.models_read()
        self.ui.settings.http.origin = self.ui.origin
        with self.assertRaisesRegex(SettingsError, "admin_check_required"):
            await self.ui.models_read()

    async def test_context_is_checked_right_before_the_request(self):
        await self.verified()
        context = self.ui.context()
        stale = type(context)(context.generation, "another-session", None, ())
        with self.assertRaisesRegex(SettingsError, "apply_context_changed"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED, expected_context=stale)

        async def revoke_during_read(method, path):
            if method == "GET" and len(self.http.model_calls) == 2:
                self.ui.revoke_admin()
        self.http.before_model_request = revoke_during_read
        with self.assertRaisesRegex(SettingsError, "admin_check_required"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(self.http.puts(), [])

    # -- R01-A: rights and context around every authenticated request -------------------
    def on_put(self, action):
        async def hook(method, path):
            if method != "GET":
                action()
        self.http.before_model_request = hook

    def methods(self):
        return [call[0] for call in self.http.model_calls]

    async def assert_reconcile_after_reverify(self):
        await self.ui.verify(SECRET)
        self.assertTrue(self.ui.view().models.reconcile_required)
        with self.assertRaisesRegex(SettingsError, "models_reconcile_required"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        view = await self.ui.models_read()
        self.assertFalse(view.models.reconcile_required)

    async def test_mutation_401_403_ends_without_any_further_request(self):
        for status, code in ((401, "admin_unauthorized"), (403, "admin_disabled")):
            with self.subTest(status=status):
                await self.verified()
                self.http.model_calls.clear()
                self.http.status_for[("PUT", "/api/models/active")] = status
                with self.assertRaises(SettingsError) as caught:
                    await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
                self.assertEqual((caught.exception.code, caught.exception.status), (code, status))
                self.assertEqual(self.methods(), ["GET", "PUT"])
                view = self.ui.view()
                self.assertFalse(view.admin_verified)
                self.assertIsNone(view.models)
                with self.assertRaisesRegex(SettingsError, "admin_check_required"):
                    await self.ui.models_read()
                self.assertEqual(self.methods(), ["GET", "PUT"])
                del self.http.status_for[("PUT", "/api/models/active")]
                # Rejected before any change: certain, no reconcile.
                await self.ui.verify(SECRET)
                self.assertFalse(self.ui.view().models.reconcile_required)

    async def test_readback_401_403_keeps_the_status_revokes_and_requires_reconcile(self):
        for status in (401, 403):
            with self.subTest(status=status):
                await self.verified()
                self.http.active = {"final": ("faster_whisper", "small"), "realtime": ("faster_whisper", "small"),
                                    "shared": True}
                self.http.model_calls.clear()
                self.on_put(lambda: self.http.status_for.__setitem__(("GET", "/api/models"), status))
                with self.assertRaises(SettingsError) as caught:
                    await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
                self.assertEqual((caught.exception.code, caught.exception.status),
                                 ("models_readback_required", status))
                self.assertEqual(self.methods(), ["GET", "PUT", "GET"])
                view = self.ui.view()
                self.assertFalse(view.admin_verified)
                self.assertIsNone(view.models)
                self.http.before_model_request = None
                del self.http.status_for[("GET", "/api/models")]
                await self.assert_reconcile_after_reverify()

    async def test_revoke_during_the_mutation_sends_nothing_further(self):
        await self.verified()
        self.http.model_calls.clear()
        self.on_put(self.ui.revoke_admin)
        with self.assertRaisesRegex(SettingsError, "models_readback_required"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(self.methods(), ["GET", "PUT"])
        self.assertFalse(self.ui.view().admin_verified)
        self.http.before_model_request = None
        await self.assert_reconcile_after_reverify()
        self.assertEqual(self.methods(), ["GET", "PUT", "GET"])  # only the explicit read

    async def test_an_old_answer_never_touches_a_newer_lease_state(self):
        await self.verified()
        generation = self.ui.settings.session.generation

        def reverified():
            # A new epoch with a fresh verification exists before the answer.
            self.ui.revoke_admin()
            self.ui._key, self.ui._verified_generation = SECRET, generation

        self.on_put(reverified)
        self.http.status_for[("PUT", "/api/models/active")] = 401
        with self.assertRaisesRegex(SettingsError, "admin_unauthorized"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        view = self.ui.view()
        self.assertTrue(view.admin_verified)
        self.assertIsNone(view.models.last_error)
        del self.http.status_for[("PUT", "/api/models/active")]
        await self.ui.models_read()
        self.http.model_calls.clear()
        with self.assertRaisesRegex(SettingsError, "models_readback_required"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)   # 200, but for the old epoch
        self.assertEqual(self.methods(), ["GET", "PUT"])
        view = self.ui.view()
        self.assertTrue(view.admin_verified)
        self.assertIsNone(view.models.snapshot)   # the old answer is not applied
        self.assertTrue(view.models.reconcile_required)

    async def test_origin_or_transport_change_during_the_mutation_sends_nothing_further(self):
        from voice_stt_client.core.command_tracker import TransportLost
        await self.verified()
        self.http.model_calls.clear()
        self.on_put(lambda: setattr(self.ui.settings.http, "origin", "https://other.test"))
        with self.assertRaisesRegex(SettingsError, "server_origin_changed"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(self.methods(), ["GET", "PUT"])
        self.assertTrue(self.ui.settings.models.reconcile_required(self.ui.origin))
        self.ui.settings.http.origin = self.ui.origin
        self.assertFalse(self.ui.view().admin_verified)
        self.http.before_model_request = None
        await self.assert_reconcile_after_reverify()

        self.http.active = {"final": ("faster_whisper", "small"), "realtime": ("faster_whisper", "small"),
                            "shared": True}
        await self.ui.models_read()
        self.http.model_calls.clear()
        session = self.ui.settings.session
        self.on_put(lambda: setattr(session, "generation", session.generation + 1))
        with self.assertRaises(TransportLost):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertEqual(self.methods(), ["GET", "PUT"])
        self.assertTrue(self.ui.settings.models.reconcile_required(self.ui.origin))

    async def test_session_change_during_the_mutation_sends_nothing_further(self):
        await self.verified()
        self.http.model_calls.clear()
        context = self.ui.context()
        real = self.ui.context

        def switch_session():
            self.ui.context = lambda: type(context)(context.generation, "another-session", None, ())

        self.on_put(switch_session)
        try:
            with self.assertRaisesRegex(SettingsError, "models_readback_required"):
                await self.ui.models_switch(TINY, TINY, True, expected=SHARED, expected_context=context)
        finally:
            self.ui.context = real
        self.assertEqual(self.methods(), ["GET", "PUT"])
        self.assertTrue(self.ui.view().models.reconcile_required)

    async def test_contradicting_readback_is_not_a_confirmation(self):
        await self.verified()
        real = self.http.models_body

        def contradicting():
            body = real()
            body["active"]["final"].update(model="small", resolvedModel="small")
            body["active"]["realtime"].update(model="small", resolvedModel="small")
            for item in body["data"]:
                item["lanes"] = ["final", "realtime"] if item["id"] == "tiny" else []
            return body

        self.on_put(lambda: setattr(self.http, "models_body", contradicting))
        self.http.ignore_for.add(("PUT", "/api/models/active"))
        with self.assertRaisesRegex(SettingsError, "models_not_confirmed"):
            await self.ui.models_switch(TINY, TINY, True, expected=SHARED)
        self.assertTrue(self.ui.view().models.reconcile_required)
        self.assertEqual(len(self.http.puts()), 1)

    def test_lanes_match_honours_the_resolved_identity_and_valid_aliases(self):
        payload = {"transcription_engine": "faster_whisper", "model": "tiny",
                   "realtime_transcription_engine": "faster_whisper", "realtime_model": "tiny",
                   "use_main_model_for_realtime": True}

        def snapshot(final, lanes):
            body = ModelFakeHTTP().models_body()
            body["active"]["final"] = {"engine": "faster_whisper", **final}
            for item in body["data"]:
                item["lanes"] = lanes if item["id"] == "tiny" else []
            body["active"]["realtime"]["sharedWithFinal"] = True
            return m.parse_models(body, "https://x.test")

        cases = (
            ({"model": "tiny"}, ["final"], True),
            ({"model": "TINY"}, ["final"], True),
            ({"model": "whisper-tiny-alias", "resolvedModel": "tiny"}, ["final"], True),
            ({"model": "C:/models/tiny"}, ["final", "realtime"], True),      # alias/path, unique lane
            ({"model": "small", "resolvedModel": "small"}, ["final", "realtime"], False),   # review case
            ({"model": "small"}, ["final"], False),
            ({"model": "tiny", "resolvedModel": "small"}, ["final"], False),
            ({"model": "tiny", "resolvedEngine": "kroko_onnx", "resolvedModel": "tiny"}, ["final"], False),
            ({"model": "whisper-tiny-alias", "resolvedModel": "other"}, ["final"], False),
            ({"model": "C:/models/unknown"}, [], False),
        )
        for final, lanes, expected in cases:
            with self.subTest(final=final, lanes=lanes):
                self.assertIs(m.lanes_match(snapshot(final, lanes), payload), expected)

        body = ModelFakeHTTP().models_body()
        body["active"]["final"] = {"engine": "faster_whisper", "model": "alias"}
        for item in body["data"]:
            item["lanes"] = ["final"] if item["id"] in ("tiny", "small") else []
        self.assertFalse(m.lanes_match(m.parse_models(body, "https://x.test"), payload))   # ambiguous lane

    async def test_concurrent_switches_are_serialized_and_the_second_conflicts(self):
        await self.verified()
        from voice_stt_client.core.settings_ui_service import SettingsUISession
        other = SettingsUISession(self.ui.settings, self.ui.controls, self.ui.mirror,
                                  credential_store=self.ui.store, persist_profile=lambda candidate: None)
        await other.verify(SECRET)
        results = await asyncio.gather(self.ui.models_switch(TINY, TINY, True, expected=SHARED),
                                       other.models_switch(KROKO, KROKO, True, expected=SHARED),
                                       return_exceptions=True)
        errors = [r for r in results if isinstance(r, SettingsError)]
        self.assertEqual([e.code for e in errors], ["models_changed_concurrently"])
        self.assertEqual(len(self.http.puts()), 1)
        other.invalidate()


class Bridge(unittest.TestCase):
    def test_bridge_allows_model_operations_and_keeps_admitted_mutations(self):
        from voice_stt_client.ui import v2_settings_bridge as bridge
        self.assertIn("models_read", bridge.OPERATIONS)
        for name in ("models_switch", "models_lifecycle", "models_load", "models_unload"):
            self.assertIn(name, bridge.MUTATIONS)
        self.assertNotIn("models_read", bridge.MUTATIONS)


if __name__ == "__main__":
    unittest.main()
