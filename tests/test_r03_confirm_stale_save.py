"""AP-FINAL-CONNECTION-R03: stale-save regression (fix a19ab04) + RR-001 overlap.

Deterministic: the profile-store save is gated with threading events, so the
interleaving is driven by barriers, not by timing sleeps. Uses a real
ServerProfileStore in a temporary directory and a V2Runtime shell (no
transport, no Qt, no server).

- StaleSaveTests: server switch during an in-flight save must keep the
  endpoint file of A correct and must NOT overwrite the active origin of B
  (regression test for commit a19ab04, Originalauftrag §44).
- OverlappingConfirmTests: two wishes on the same endpoint/generation
  converge; the union of keys is saved (RR-001 Leitfrage b, belegt).
"""
import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from voice_stt_client.core.observability.adapters.client_events import ClientEventEmitter
from voice_stt_client.core.observability.ingress import NULL_INGRESS
from voice_stt_client.core.server_profiles import (
    ProfileOrigin,
    ServerProfileStore,
    endpoint_key,
)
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
    runtime._pending_session = None
    runtime.session = SimpleNamespace(config=SimpleNamespace(url=URL_A), generation=5)
    runtime.settings = SimpleNamespace(
        profile=V2Profile(desired_settings={"session.timeout_ms": 6300}),
        schema={},
        profile_origin=ProfileOrigin(KEY_A, "stored"),
    )
    runtime._observe = ClientEventEmitter(NULL_INGRESS, component="controller")
    runtime.on_snapshot_change = None
    runtime._publication = 0
    runtime._confirmed_finals = []
    return runtime


def make_binding(generation=5):
    return SimpleNamespace(
        generation=generation,
        session_id="s1",
        accepted=SimpleNamespace(payload={}),
    )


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
    """Regression test for the a19ab04 stale-origin fix (Originalauftrag §44)."""

    async def test_stale_save_keeps_active_origin_and_writes_endpoint_file(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = make_runtime(GatedStore(real))
            runtime._mark_session_change({("desired", "session.timeout_ms")})
            self.assertEqual(runtime._pending_session[0], KEY_A)

            task = asyncio.create_task(runtime._confirm_session(make_binding(5)))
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
            origin = runtime.settings.profile_origin
            self.assertEqual(origin.url, KEY_B)
            self.assertEqual(origin.source, "server_default")


class OverlappingConfirmTests(unittest.IsolatedAsyncioTestCase):
    """Same endpoint/generation: overlapping confirms converge (RR-001 b).

    The in-flight confirm saves only its captured keys; the merged pending
    stays open and the follow-up confirm completes it.
    """

    async def test_overlapping_confirms_converge_on_same_endpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            real = ServerProfileStore(Path(folder))
            runtime = make_runtime(GatedStore(real))
            runtime._mark_session_change({("desired", "session.timeout_ms")})

            task = asyncio.create_task(runtime._confirm_session(make_binding(5)))
            self.assertTrue(
                await asyncio.to_thread(runtime.profile_store.entered_save.wait, 30)
            )
            # A second wish lands while the first save is in flight.
            runtime.settings.profile.desired_settings["session.followup_ms"] = 1200
            runtime._mark_session_change({("desired", "session.followup_ms")})
            runtime.profile_store.proceed_save.set()
            await asyncio.wait_for(task, 30)

            # The merged pending set is still open; confirm it as well.
            self.assertIsNotNone(runtime._pending_session)
            await runtime._confirm_session(make_binding(5))

            stored = real.load(URL_A)
            self.assertEqual(stored.status, "stored")
            desired = dict(stored.profile.session["desired_settings"])
            self.assertEqual(desired["session.timeout_ms"], 6300)
            self.assertEqual(desired["session.followup_ms"], 1200)
            self.assertIsNone(runtime._pending_session)
            origin = runtime.settings.profile_origin
            self.assertEqual((origin.url, origin.source), (KEY_A, "stored"))


if __name__ == "__main__":
    unittest.main()
