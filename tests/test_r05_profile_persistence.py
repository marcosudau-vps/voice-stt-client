"""RR-001 final follow-up: confirmed vs pending, cancellation and send-time identity."""
import asyncio
import tempfile
import threading
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from copy import deepcopy

from tests import test_r04_profile_receipts as fixtures
from voice_stt_client.core import protocol_v2 as p
from voice_stt_client.core.server_profiles import ServerProfileStore
from voice_stt_client.core.settings_service import SettingsError

KEY = fixtures.KEY
URL_A = fixtures.URL_A
URL_B = fixtures.URL_B


class SaveGate:
    def __init__(self, real):
        self.real = real
        self.entered = threading.Event()
        self.proceed = threading.Event()
        self.done = threading.Event()

    def load(self, url):
        return self.real.load(url)

    def save(self, url, session, *, server=None):
        if session["desired_settings"].get(KEY) == 6300:
            self.entered.set()
            assert self.proceed.wait(10)
            try:
                return self.real.save(url, session, server=server)
            finally:
                self.done.set()
        return self.real.save(url, session, server=server)


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_disk_write_cannot_roll_back_newer_save(self):
        with tempfile.TemporaryDirectory() as t:
            real = ServerProfileStore(Path(t))
            gate = SaveGate(real)
            r = fixtures.make_shell(gate)
            r._mark_session_change({("desired", KEY): 6300})
            a = asyncio.create_task(r._confirm_session(
                fixtures.make_binding(), fixtures.make_record(r, confirmed={KEY: 6300})))
            self.assertTrue(await asyncio.to_thread(gate.entered.wait, 5))
            a.cancel()
            r._mark_session_change({("desired", KEY): 6400})
            b = asyncio.create_task(r._confirm_session(
                fixtures.make_binding(), fixtures.make_record(r, confirmed={KEY: 6400}, revision=8)))
            try:
                done, _ = await asyncio.wait({a, b}, timeout=.2)
                self.assertFalse(done, "Cancellation released an in-flight disk write")
                self.assertTrue(r._profile_lock.locked())
            finally:
                gate.proceed.set()
                await asyncio.gather(a, b, return_exceptions=True)
            self.assertTrue(a.cancelled())
            self.assertIsNone(b.exception())
            self.assertEqual(fixtures.stored_desired(real, URL_A)[KEY], 6400)
            self.assertNotIn(fixtures.KEY_A, r._pending_profile)
            self.assertFalse(r._profile_lock.locked())
            self.assertFalse(r._transactions)

    async def test_same_value_old_receipt_does_not_clear_new_revision(self):
        with tempfile.TemporaryDirectory() as t:
            real = ServerProfileStore(Path(t))
            r = fixtures.make_shell(real)
            field = ("desired", KEY)
            r._mark_session_change({field: 6300})
            old = fixtures.make_record(r, confirmed={KEY: 6300})
            r._mark_session_change({field: 6400})
            r._mark_session_change({field: 6300})
            await r._confirm_session(fixtures.make_binding(), old)
            self.assertEqual(fixtures.stored_desired(real, URL_A)[KEY], 6300)
            self.assertEqual(r._pending_profile[fixtures.KEY_A][field].revision, 3)
            await r._confirm_session(fixtures.make_binding(),
                                     fixtures.make_record(r, confirmed={KEY: 6300}, revision=9))
            self.assertNotIn(fixtures.KEY_A, r._pending_profile)

    async def test_default_basis_stays_with_confirmed_endpoint(self):
        with tempfile.TemporaryDirectory() as t:
            real = ServerProfileStore(Path(t))
            gate = fixtures.GatedStore(real)
            r = fixtures.make_shell(gate)
            other = "activation.initialSpeechTimeoutMs"
            r.settings.schema = {other: SimpleNamespace(default_value=4000)}
            r._mark_session_change({("desired", KEY): 6300})
            record = fixtures.make_record(r, confirmed={KEY: 6300})
            a = asyncio.create_task(r._confirm_session(fixtures.make_binding(), record))
            self.assertTrue(await asyncio.to_thread(gate.entered_load.wait, 5))
            r.session.config.url = URL_B
            r.session.generation += 1
            r.settings.schema = {other: SimpleNamespace(default_value=9000)}
            try:
                gate.proceed_load.set()
                await asyncio.wait_for(a, 10)
            finally:
                gate.proceed_load.set()
            self.assertEqual(fixtures.stored_desired(real, URL_A)[other], 4000)
            self.assertEqual(real.load(URL_B).status, "unknown")

    async def test_trigger_group_requires_whole_admitted_configuration(self):
        with tempfile.TemporaryDirectory() as t:
            real = ServerProfileStore(Path(t))
            r = fixtures.make_shell(real)
            r._mark_session_change({"manual": True, "wake_word": True,
                                    "wake_word_ids": ("hey_jarvis",)})
            # manual matches the snapshot, wake configuration does not.
            await r._confirm_session(fixtures.make_binding(),
                fixtures.make_record(r, no_change=True))
            self.assertEqual(real.load(URL_A).status, "unknown")
            self.assertEqual(set(r._pending_profile[fixtures.KEY_A]),
                             {"manual", "wake_word", "wake_word_ids"})

    async def test_inactive_validated_wake_selection_is_retained_as_group(self):
        with tempfile.TemporaryDirectory() as t:
            real = ServerProfileStore(Path(t))
            r = fixtures.make_shell(real)
            r._mark_session_change({"manual": True, "wake_word": False,
                                    "wake_word_ids": ("hey_jarvis",)})
            await r._confirm_session(fixtures.make_binding(),
                fixtures.make_record(r, no_change=True))
            full = fixtures.stored_full(real, URL_A)
            self.assertEqual((full["manual"], full["wake_word"], full["wake_word_ids"]),
                             (True, False, ["hey_jarvis"]))
            self.assertNotIn(fixtures.KEY_A, r._pending_profile)


class LeaseRegressionTests(fixtures.LeaseProductionTests):
    async def test_a_confirmed_b_rejected_while_save_blocked(self):
        r, s, real = await self.start()
        await self.apply(r, 6200)
        self.assertEqual(fixtures.stored_desired(real, r.session.config.url)[KEY], 6200)
        r.profile_store.proceed_load.clear()
        a = await self.apply(r, 6300, gate=True)
        s.reject = p.CommandType.SETTINGS_PATCH
        try:
            with self.assertRaises(SettingsError) as error:
                await asyncio.wait_for(self.apply(r, 6400), 5)
            self.assertEqual(error.exception.code, "session_settings_rejected")
            self.assertFalse(a.done())
        finally:
            r.profile_store.proceed_load.set()
            await asyncio.wait_for(a, 10)
        self.assertEqual(fixtures.stored_desired(real, r.session.config.url)[KEY], 6300)
        self.assertEqual(r._pending_profile[self.key][("desired", KEY)].value, 6400)

    async def test_local_only_change_does_not_create_server_profile(self):
        r, _, real = await self.start()
        lease = r.settings_ui_session()
        candidate = asdict(deepcopy(r.settings.profile))
        candidate["controls"]["overlay_expand_key"] = "CTRL+SHIFT+F11"
        await lease.apply_profile(candidate, lease.context())
        self.assertEqual(real.load(r.session.config.url).status, "unknown")
        self.assertFalse(r._pending_profile)

    async def test_explicit_reset_updates_server_before_saving_default(self):
        r, _, real = await self.start()
        await self.apply(r, 6300)
        lease = r.settings_ui_session()
        candidate = asdict(deepcopy(r.settings.profile))
        candidate["desired_settings"].pop(KEY)
        expected = p._thaw(r.settings.schema[KEY].default_value)
        self.assertNotEqual(expected, 6300)
        await lease.apply_profile(candidate, lease.context())
        self.assertEqual(p._thaw(r.settings.report().requested[KEY]), expected)
        self.assertEqual(fixtures.stored_desired(real, r.session.config.url)[KEY], expected)
        self.assertFalse(r._pending_profile)
