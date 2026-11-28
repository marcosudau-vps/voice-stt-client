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
