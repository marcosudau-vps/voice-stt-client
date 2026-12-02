"""AP-FINAL-CONNECTION-R04 (RR-001): revision-bound profile confirmation.

Two layers:

* Method shell (V2Runtime.__new__ + real ServerProfileStore): exact receipt
  semantics — unconfirmed newer revisions are never persisted, superseded
  revisions are dropped, out-of-order receipts never roll back, RESET only
  against the schema default, save failures keep pending and surface.
* Production path (real V2Runtime + fake transport + real leases): the two
  errorbilder from the mandate through SettingsUISession.apply_profile —
  in-place mutation during load (S1) and object replacement — plus reject,
  conflict-retry and no-change cases. These tests use only stable APIs, so
  they fail (red) on the pre-fix product and pass (green) after the fix.

Deterministic via threading.Event gates, never via sleeps.
"""
import asyncio
import tempfile
import threading
import unittest
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.observability.adapters.client_events import ClientEventEmitter
from voice_stt_client.core.observability.ingress import NULL_INGRESS
from voice_stt_client.core.server_profiles import (
    PROFILE_RESET,
    ProfileOrigin,
    ServerProfileStore,
    endpoint_key,
    server_default_session,
)
from voice_stt_client.core.settings_service import ProfileApplyIntent, SessionApplyRecord, SettingsError
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_runtime import V2Runtime

KEY = "activation.followupTimeoutMs"
URL_A = "ws://127.0.0.1:18771/ws/v2"
URL_B = "ws://127.0.0.1:18772/ws/v2"
KEY_A = endpoint_key(URL_A)
KEY_B = endpoint_key(URL_B)


class GatedStore:
    """Real store with deterministic gates around load and save."""

    def __init__(self, real):
        self._real = real
        self.entered_load = threading.Event()
        self.proceed_load = threading.Event()
        self.fail_save_with = None

    def load(self, url):
        self.entered_load.set()
        if not self.proceed_load.wait(timeout=30):
            raise TimeoutError("load gate was never released")
        return self._real.load(url)

    def save(self, url, session, *, server=None):
        if self.fail_save_with is not None:
            raise self.fail_save_with
        return self._real.save(url, session, server=server)


def make_shell(store, *, url=URL_A, generation=5, profile=None, mirror=None):
    runtime = V2Runtime.__new__(V2Runtime)
    runtime.profile_store = store
    runtime._pending_profile = {}
    runtime._profile_revision = 0
    runtime._persisted_profile_revisions = {}
    runtime._profile_lock = asyncio.Lock()
    runtime._transactions = set()
    runtime._profile_save_error = None
    runtime.session = SimpleNamespace(config=SimpleNamespace(url=url), generation=generation,
                                      binding=None)
    runtime.settings = SimpleNamespace(
        profile=profile or V2Profile(desired_settings={KEY: 6300}),
        schema={},
        profile_origin=ProfileOrigin(endpoint_key(url), "stored"),
    )
    if mirror is None:
        mirror = {"generation": generation, "session_id": "s1",
                  "trigger": {"manual": True, "wakeWord": False}, "selection": []}
    runtime.mirror = SimpleNamespace(mirror=SimpleNamespace(view=SimpleNamespace(
        generation=mirror["generation"], session_id=mirror["session_id"],
        trigger={"configured": mirror["trigger"]},
        effective_settings={"wakeWord.selection": mirror["selection"]})))
    runtime._observe = ClientEventEmitter(NULL_INGRESS, component="controller")
    runtime.on_snapshot_change = None
    runtime._publication = 0
    runtime._confirmed_finals = []
    return runtime


def make_binding(url=URL_A, generation=5, session_id="s1"):
    return SimpleNamespace(generation=generation, session_id=session_id,
                           accepted=SimpleNamespace(payload={}))


def make_record(runtime, url=URL_A, generation=5, session_id="s1", confirmed=None, requested=None,
                revision=7, base=6, changes=None, no_change=False):
    confirmed = {} if confirmed is None else confirmed
    requested = dict(confirmed) if requested is None else requested
    defaults = server_default_session(runtime.settings.schema)
    wishes = tuple(runtime._pending_profile.get(endpoint_key(url), {}).values())
    resets = {w.field[1]: defaults["desired_settings"][w.field[1]] for w in wishes
              if w.value is PROFILE_RESET and isinstance(w.field, tuple)
              and w.field[1] in defaults["desired_settings"]}
    intent = ProfileApplyIntent(wishes, p._freeze(defaults), p._freeze(resets))
    view = runtime.mirror.mirror.view
    return SessionApplyRecord(generation, session_id, url, revision, base,
                              p._freeze(confirmed), p._freeze(requested),
                              tuple(changes if changes is not None else sorted(confirmed)), no_change,
                              intent, p._freeze(view.trigger["configured"]),
                              tuple(view.effective_settings["wakeWord.selection"]))


def stored_desired(store, url):
    load = store.load(url)
    assert load.status == "stored", load.status
    return dict(load.profile.session["desired_settings"])


def stored_full(store, url):
    load = store.load(url)
    assert load.status == "stored", load.status
    thawed = p._thaw(load.profile.session)
    return {name: deepcopy(value) for name, value in thawed.items()}


class MethodReceiptTests(unittest.IsolatedAsyncioTestCase):
    def shell(self, gated):
        gated.proceed_load.set()
        return make_shell(gated)

    async def test_unconfirmed_newer_revision_never_persisted(self):
        """S1 core: R2 unconfirmed must not reach the file; R1 confirmed wins."""
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6300}))
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            # A newer, never server-confirmed wish arrives afterwards.
            runtime.settings.profile.desired_settings[KEY] = 6400
            runtime._mark_session_change({("desired", KEY): p._freeze(6400)})
            await runtime._confirm_session(
                make_binding(), make_record(runtime, confirmed={}, requested={KEY: 6300}, no_change=True))
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            slot = runtime._pending_profile[KEY_A]
            self.assertEqual(slot[("desired", KEY)].revision, 2)
            self.assertIsNone(runtime._profile_save_error)
            self.assertEqual(runtime.settings.profile_origin.source, "user")

    async def test_confirmed_revision_saved_and_pending_cleared(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            record = make_record(runtime, confirmed={KEY: 6300})
            await runtime._confirm_session(make_binding(), record)
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            self.assertNotIn(KEY_A, runtime._pending_profile)
            self.assertEqual(runtime.settings.profile_origin.source, "stored")

    async def test_aba_same_value_converges(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            record = make_record(runtime, confirmed={KEY: 6300})
            await runtime._confirm_session(make_binding(), record)
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            self.assertNotIn(KEY_A, runtime._pending_profile)

    async def test_disjoint_fields_both_saved(self):
        other = "activation.initialSpeechTimeoutMs"
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({("desired", KEY): p._freeze(6300),
                                            ("desired", other): p._freeze(2500)})
            record = make_record(runtime, confirmed={KEY: 6300, other: 2500})
            await runtime._confirm_session(make_binding(), record)
            desired = stored_desired(real, URL_A)
            self.assertEqual((desired[KEY], desired[other]), (6300, 2500))
            self.assertNotIn(KEY_A, runtime._pending_profile)

    async def test_out_of_order_receipt_never_rolls_back(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            stale_record = make_record(runtime, confirmed={KEY: 6300})
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6300}))
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            runtime._mark_session_change({("desired", KEY): p._freeze(6400)})
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6400}, revision=8, base=7))
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6400)
            await runtime._confirm_session(make_binding(), stale_record)
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6400)
            slot = runtime._pending_profile.get(KEY_A, {})
            self.assertNotIn(("desired", KEY), slot)

    async def test_stale_binding_receipt_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            record = make_record(runtime, generation=4, session_id="old")
            await runtime._confirm_session(make_binding(), record)
            self.assertEqual(real.load(URL_A).status, "unknown")
            self.assertIn(KEY_A, runtime._pending_profile)

    async def test_switch_during_save_writes_old_file_keeps_new_origin(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            gated = GatedStore(real)
            gated.proceed_load.clear()
            runtime = make_shell(gated)
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            task = asyncio.create_task(runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6300})))
            self.assertTrue(await asyncio.to_thread(gated.entered_load.wait, 30))
            runtime.session.config.url = URL_B
            runtime.session.generation = 6
            runtime.settings.profile_origin = ProfileOrigin(KEY_B, "server_default")
            gated.proceed_load.set()
            await asyncio.wait_for(task, 30)
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            self.assertEqual(real.load(URL_B).status, "unknown")
            origin = runtime.settings.profile_origin
            self.assertEqual((origin.url, origin.source), (KEY_B, "server_default"))

    async def test_reset_only_against_schema_default(self):
        schema = {KEY: SimpleNamespace(default_value=4200)}
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime.settings.schema = schema
            field = ("desired", KEY)
            runtime._mark_session_change({field: PROFILE_RESET})
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={}, requested={KEY: 7000}))
            self.assertEqual(real.load(URL_A).status, "unknown")
            self.assertIn(field, runtime._pending_profile[KEY_A])
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={}, requested={KEY: 4200}))
            desired = stored_desired(real, URL_A)
            self.assertEqual(desired[KEY], 4200)
            self.assertNotIn(KEY_A, runtime._pending_profile)

    async def test_save_failure_keeps_pending_and_surfaces(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            gated = GatedStore(real)
            runtime = self.shell(gated)
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            gated.fail_save_with = OSError("synthetic disk failure")
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6300}))
            self.assertEqual(real.load(URL_A).status, "unknown")
            self.assertIn(("desired", KEY), runtime._pending_profile[KEY_A])
            self.assertEqual(runtime._profile_save_error, "OSError")
            self.assertEqual(runtime.settings.profile_origin.source, "user")
            gated.fail_save_with = None
            await runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6300}, revision=8, base=7))
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)
            self.assertIsNone(runtime._profile_save_error)
            self.assertEqual(runtime.settings.profile_origin.source, "stored")

    async def test_trigger_trio_saved_from_admission_scoped_wishes(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            gated = GatedStore(real)
            gated.proceed_load.set()
            runtime = make_shell(gated, mirror={
                "generation": 5, "session_id": "s1",
                "trigger": {"manual": False, "wakeWord": True},
                "selection": ["hey_jarvis"]})
            runtime._mark_session_change({
                "manual": p._freeze(False), "wake_word": p._freeze(True),
                "wake_word_ids": p._freeze(["hey_jarvis"])})
            record = make_record(runtime, confirmed={}, no_change=True)
            await runtime._confirm_session(make_binding(), record)
            full = stored_full(real, URL_A)
            self.assertEqual((full["manual"], full["wake_word"], full["wake_word_ids"]),
                             (False, True, ["hey_jarvis"]))
            self.assertNotIn(KEY_A, runtime._pending_profile)

    async def test_trigger_wish_without_admission_stays_pending(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = self.shell(GatedStore(real))
            runtime._mark_session_change({"manual": p._freeze(False)})
            record = make_record(runtime, confirmed={}, no_change=True)
            await runtime._confirm_session(make_binding(), record)
            self.assertEqual(real.load(URL_A).status, "unknown")
            self.assertIn("manual", runtime._pending_profile[KEY_A])

    async def test_cancelled_confirm_leaks_no_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            gated = GatedStore(real)
            gated.proceed_load.clear()
            runtime = make_shell(gated)
            runtime._mark_session_change({("desired", KEY): p._freeze(6300)})
            task = asyncio.create_task(runtime._confirm_session(make_binding(), make_record(runtime, confirmed={KEY: 6300})))
            self.assertTrue(await asyncio.to_thread(gated.entered_load.wait, 30))
            task.cancel()
            await asyncio.sleep(0)
            try:
                self.assertTrue(runtime._profile_lock.locked())
                self.assertFalse(task.done())
            finally:
                gated.proceed_load.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 30)
            self.assertFalse(runtime._profile_lock.locked())
            self.assertEqual(stored_desired(real, URL_A)[KEY], 6300)


class LeaseProductionTests(unittest.IsolatedAsyncioTestCase):
    """Full path: real V2Runtime + fake transport + real SettingsUISession.

    Uses only stable lease APIs, so these tests fail on the pre-fix product
    (red) and pass after the fix (green). Gated store load = barrier.
    """

    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        for target, kwargs in (
            ('sounddevice.query_devices', dict(side_effect=_devices)),
            ('sounddevice.check_input_settings', {}), ('sounddevice.InputStream', dict(new=_Stream))):
            active = patch(target, **kwargs)
            active.start()
            self.addCleanup(active.stop)

    async def start(self):
        from tests.test_v2_runtime_integration import config_in, RuntimeSocket
        from tests.test_v2_settings_service import FakeHTTP
        from voice_stt_client.core.v2_runtime import V2Runtime
        from voice_stt_client.core.v2_transport import V2TransportConfig
        from tests.test_text_injector import MockInjectionBackend
        socket, http = RuntimeSocket(), FakeHTTP()
        http.origin = 'https://voice-stt-server.marcosudau.com'

        async def connector(*args, **kwargs):
            return socket
        config = config_in(self.folder.name)
        runtime = V2Runtime(config, connector=connector, http=http, backend=MockInjectionBackend(),
                            transport_config=V2TransportConfig(ack_timeout=.1, command_retries=0,
                                                               bootstrap_timeout=.8))
        running = asyncio.create_task(runtime.run())

        async def cleanup():
            await runtime.shutdown()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        from tests.test_v2_transport import until
        await until(lambda: runtime.is_ready or runtime.session.status.state.value in ('blocked', 'backoff')
                    or running.done())
        self.assertTrue(runtime.is_ready)
        store_dir = tempfile.TemporaryDirectory()
        self.addCleanup(store_dir.cleanup)
        real = ServerProfileStore(Path(store_dir.name))
        runtime.profile_store = GatedStore(real)
        runtime.profile_store.proceed_load.set()
        # Local config half of _persist: no-op fake (covered by config tests);
        # the server-profile half is what these tests verify.
        runtime.persist_profile = lambda profile: None
        self.key = endpoint_key(runtime.session.config.url)
        return runtime, socket, real

    async def apply(self, runtime, value, *, gate=False):
        from dataclasses import asdict as _asdict
        lease = runtime.settings_ui_session()
        candidate = _asdict(deepcopy(runtime.settings.profile))
        candidate["desired_settings"] = dict(candidate["desired_settings"])
        candidate["desired_settings"][KEY] = value
        if not gate:
            return await lease.apply_profile(candidate, lease.context(), session_fields=(("desired", KEY),))
        store = runtime.profile_store
        store.entered_load.clear()
        task = asyncio.create_task(lease.apply_profile(candidate, lease.context(),
                                                       session_fields=(("desired", KEY),)))
        self.assertTrue(await asyncio.to_thread(store.entered_load.wait, 30))
        return task

    async def test_inplace_mutation_during_load_does_not_persist(self):
        """S1 through the lease: file keeps 6300, then B confirms 6400."""
        runtime, socket, real = await self.start()
        await self.apply(runtime, 6200)
        self.assertEqual(stored_desired(real, runtime.session.config.url)[KEY], 6200)
        runtime.profile_store.proceed_load.clear()
        task = await self.apply(runtime, 6300, gate=True)
        runtime.settings.profile.desired_settings[KEY] = 6400
        runtime.profile_store.proceed_load.set()
        await asyncio.wait_for(task, 30)
        self.assertEqual(stored_desired(real, runtime.session.config.url)[KEY], 6300)
        await self.apply(runtime, 6400)
        self.assertEqual(stored_desired(real, runtime.session.config.url)[KEY], 6400)
        self.assertNotIn(self.key, runtime._pending_profile)
        self.assertEqual(runtime.settings.profile_origin.source, "stored")

    async def test_rejected_apply_persists_nothing(self):
        from voice_stt_client.core import protocol_v2 as _p
        runtime, socket, real = await self.start()
        socket.reject = _p.CommandType.SETTINGS_PATCH
        with self.assertRaises(SettingsError):
            await self.apply(runtime, 5000)
        self.assertEqual(real.load(runtime.session.config.url).status, "unknown")
        self.assertEqual(runtime.settings.profile_origin.source, "user")
        self.assertIn(self.key, runtime._pending_profile)
        socket.reject = None
        await self.apply(runtime, 5000)
        self.assertEqual(stored_desired(real, runtime.session.config.url)[KEY], 5000)
        self.assertEqual(runtime.settings.profile_origin.source, "stored")

    async def test_conflict_retry_confirms_final_attempt(self):
        runtime, socket, real = await self.start()
        socket.conflicts = 1
        await self.apply(runtime, 6300)
        self.assertEqual(stored_desired(real, runtime.session.config.url)[KEY], 6300)
        self.assertNotIn(self.key, runtime._pending_profile)

    async def test_overlapping_leases_converge(self):
        from voice_stt_client.core import protocol_v2 as _p
        runtime, socket, real = await self.start()
        task = await self.apply(runtime, 6300, gate=True)
        second_patch = asyncio.Event()
        seen = {"patches": 0}

        async def hook(command):
            if command["type"] == _p.CommandType.SETTINGS_PATCH:
                seen["patches"] += 1
                if seen["patches"] >= 1:
                    second_patch.set()
        socket.hook = hook
        second = asyncio.create_task(self.apply(runtime, 6400))
        self.assertTrue(await asyncio.wait_for(second_patch.wait(), 30))
        # The second apply is verified server-side; its confirm now waits
        # behind the first confirm's profile lock. Release the first save.
        runtime.profile_store.proceed_load.set()
        await asyncio.wait_for(task, 30)
        await asyncio.wait_for(second, 30)
        self.assertEqual(stored_desired(real, runtime.session.config.url)[KEY], 6400)
        self.assertNotIn(self.key, runtime._pending_profile)


def _devices(*args, **kwargs):
    device = {'name': 'synthetic PCM', 'default_samplerate': 16000, 'max_input_channels': 1}
    return device if args or kwargs else [device]


class _Stream:
    """PortAudio boundary; AudioCapture's actual PCM/processing thread runs."""

    def __init__(self, **kwargs):
        self.callback = kwargs['callback']
        self.active = False

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        pass


if __name__ == "__main__":
    unittest.main()
