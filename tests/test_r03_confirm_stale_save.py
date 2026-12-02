"""AP-FINAL-CONNECTION-R03/R04: stale-save regression + overlap convergence.

Nachgezogen auf die revisionsgebundene Bestätigung (RR-001-Fix): Wünsche
werden mit _mark_session_change(wishes) erfasst, bestätigt wird mit
_confirmation(binding, record). Deterministisch per threading.Event.
"""
import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.observability.adapters.client_events import ClientEventEmitter
from voice_stt_client.core.observability.ingress import NULL_INGRESS
from voice_stt_client.core.server_profiles import (
    ProfileOrigin,
    ServerProfileStore,
    endpoint_key,
    server_default_session,
)
from voice_stt_client.core.settings_service import ProfileApplyIntent
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_runtime import V2Runtime

URL_A = "ws://127.0.0.1:18761/ws/v2"
URL_B = "ws://127.0.0.1:18762/ws/v2"
KEY_A = endpoint_key(URL_A)
KEY_B = endpoint_key(URL_B)


def make_runtime(store):
    """Minimal V2Runtime shell with exactly the state _confirm_session uses."""
    runtime = V2Runtime.__new__(V2Runtime)
    runtime.profile_store = store
    runtime._pending_profile = {}
    runtime._profile_revision = 0
    runtime._persisted_profile_revisions = {}
    runtime._profile_lock = asyncio.Lock()
    runtime._transactions = set()
    runtime._profile_save_error = None
    runtime.session = SimpleNamespace(config=SimpleNamespace(url=URL_A), generation=5,
                                      binding=None)
    runtime.settings = SimpleNamespace(
        profile=V2Profile(desired_settings={"session.timeout_ms": 6300}),
        schema={},
        profile_origin=ProfileOrigin(KEY_A, "stored"),
    )
    runtime.mirror = SimpleNamespace(mirror=SimpleNamespace(view=SimpleNamespace(
        generation=5, session_id="s1", trigger={"configured": {"manual": True, "wakeWord": False}},
        effective_settings={"wakeWord.selection": []})))
    runtime._observe = ClientEventEmitter(NULL_INGRESS, component="controller")
    runtime.on_snapshot_change = None
    runtime._publication = 0
    runtime._confirmed_finals = []
    return runtime


def make_binding(generation=5, url=URL_A):
    return SimpleNamespace(
        generation=generation,
        session_id="s1",
        accepted=SimpleNamespace(payload={}),
    )


def make_record(runtime, url, confirmed, generation=5, revision=7):
    return SimpleNamespace(
        generation=generation, session_id="s1", url=url,
        settings_revision=revision, base_revision=revision - 1,
        confirmed=p._freeze(confirmed), requested=p._freeze(confirmed),
        profile_intent=ProfileApplyIntent(
            tuple(runtime._pending_profile.get(endpoint_key(url), {}).values()),
            p._freeze(server_default_session(runtime.settings.schema)), p._freeze({})),
        configured_trigger=p._freeze(runtime.mirror.mirror.view.trigger["configured"]),
        wake_selection=tuple(runtime.mirror.mirror.view.effective_settings["wakeWord.selection"]))


class GatedStore:
    """ServerProfileStore with a deterministic gate inside save."""

    def __init__(self, real):
        self._real = real
        self.entered_save = threading.Event()
        self.proceed_save = threading.Event()

    def load(self, url):
        return self._real.load(url)

    def save(self, url, session, *, server=None):
        self.entered_save.set()
        if not self.proceed_save.wait(timeout=30):
            raise TimeoutError("save gate was never released")
        return self._real.save(url, session, server=server)


class StaleSaveTests(unittest.IsolatedAsyncioTestCase):
    """Regression test for the stale-origin behavior (a19ab04, RR-001 §6)."""

    async def test_stale_save_keeps_active_origin_and_writes_endpoint_file(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = make_runtime(GatedStore(real))
            runtime._mark_session_change({("desired", "session.timeout_ms"): p._freeze(6300)})

            task = asyncio.create_task(runtime._confirm_session(
                make_binding(), make_record(runtime, URL_A, {"session.timeout_ms": 6300})))
            self.assertTrue(
                await asyncio.to_thread(runtime.profile_store.entered_save.wait, 30)
            )
            # A switch/rebind happens while the A save is in flight.
            runtime.session.config.url = URL_B
            runtime.session.generation = 6
            runtime.settings.profile_origin = ProfileOrigin(KEY_B, "server_default")
            runtime.profile_store.proceed_save.set()
            await asyncio.wait_for(task, 30)

            stored = real.load(URL_A)
            self.assertEqual(stored.status, "stored")
            self.assertEqual(
                dict(stored.profile.session["desired_settings"])["session.timeout_ms"],
                6300,
            )
            self.assertEqual(real.load(URL_B).status, "unknown")
            origin = runtime.settings.profile_origin
            self.assertEqual(origin.url, KEY_B)
            self.assertEqual(origin.source, "server_default")


class OverlappingConfirmTests(unittest.IsolatedAsyncioTestCase):
    """Same endpoint/generation: receipts persist only verified revisions."""

    async def test_overlapping_confirms_converge_on_same_endpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = make_runtime(GatedStore(real))
            runtime.profile_store.proceed_save.set()
            runtime._mark_session_change({("desired", "session.timeout_ms"): p._freeze(6300)})
            await runtime._confirm_session(
                make_binding(), make_record(runtime, URL_A, {"session.timeout_ms": 6300}))
            self.assertEqual(
                dict(real.load(URL_A).profile.session["desired_settings"])["session.timeout_ms"], 6300)
            # A second wish confirmed afterwards is merged, not lost.
            runtime.settings.profile.desired_settings["session.followup_ms"] = 1200
            runtime._mark_session_change({("desired", "session.followup_ms"): p._freeze(1200)})
            await runtime._confirm_session(
                make_binding(), make_record(runtime, URL_A, {"session.followup_ms": 1200}, revision=8))
            desired = dict(real.load(URL_A).profile.session["desired_settings"])
            self.assertEqual(desired["session.timeout_ms"], 6300)
            self.assertEqual(desired["session.followup_ms"], 1200)
            self.assertNotIn(KEY_A, runtime._pending_profile)
            origin = runtime.settings.profile_origin
            self.assertEqual((origin.url, origin.source), (KEY_A, "stored"))

    async def test_unconfirmed_second_wish_is_not_persisted(self):
        """Core RR-001 invariant: R2 unconfirmed never reaches the file."""
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = make_runtime(GatedStore(real))
            runtime.profile_store.proceed_save.set()
            runtime._mark_session_change({("desired", "session.timeout_ms"): p._freeze(6300)})
            await runtime._confirm_session(
                make_binding(), make_record(runtime, URL_A, {"session.timeout_ms": 6300}))
            runtime._mark_session_change({("desired", "session.timeout_ms"): p._freeze(6400)})
            await runtime._confirm_session(make_binding(), make_record(runtime, URL_A, {}))
            self.assertEqual(
                dict(real.load(URL_A).profile.session["desired_settings"])["session.timeout_ms"], 6300)
            self.assertIn(KEY_A, runtime._pending_profile)


if __name__ == "__main__":
    unittest.main()
