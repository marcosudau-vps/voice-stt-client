"""AP-FINAL-CONNECTION-R03 WP8: the connection fallback cycle in the production core.

V2Runtime is composed as in the desktop (test_v2_server_switch.Harness); only
network, audio and injection are fake. The configuration is the real layered
AppConfig: preferred target = CLI override (A), persistent target = B. The
persistent file must stay byte-identical (no fallback target is ever written).
"""
import asyncio
from pathlib import Path

import yaml

from voice_stt_client.core.config import AppConfig, DEFAULT_SERVER_URL
from voice_stt_client.core.connection_fallback import FallbackState
from voice_stt_client.core.v2_server_switch import same_endpoint
from tests.test_v2_runtime_integration import config_in
from tests.test_v2_mirror import A
from tests.test_v2_server_switch import URL_A, URL_B, Harness, until
from tests.test_v2_transport import close_error

TEST_ONLY = ("v2_profile", "history", "event_stream", "led", "feedback_mappings", "text_injection", "clipboard")


class Fallback(Harness):
    def layered(self, *, enabled=True, stored=URL_B, cli=URL_A):
        self.path = Path(self.folder.name) / "config.yaml"
        self.path.write_text(yaml.safe_dump({"server": {"url": stored, "connection_fallback": enabled}}),
                             encoding="utf-8")
        self.stored_bytes = self.path.read_bytes()
        config = AppConfig.load(self.path, cli_overrides={"server": {"url": cli}})
        safe = config_in(self.folder.name)
        for name in TEST_ONLY:  # in-memory test isolation only, never saved
            setattr(config, name, getattr(safe, name))
        return config

    async def launch(self, config, **kwargs):
        runtime, _ = self.runtime(config, **kwargs)
        running = asyncio.create_task(runtime.run())

        async def cleanup():
            await runtime.shutdown()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        self.running = running
        return runtime

    def on(self, runtime, url):
        return runtime.is_ready and same_endpoint(runtime.session.config.url, url)

    def active(self, runtime):
        """Ready on B *and* the cycle has finished (state published as active)."""
        return self.on(runtime, URL_B) and runtime._fallback.state == FallbackState.ACTIVE

    def assertFileUnchanged(self):
        self.assertEqual(self.path.read_bytes(), self.stored_bytes)

    async def test_disabled_never_leaves_the_preferred_target(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered(enabled=False))
        await asyncio.sleep(2.5)
        self.assertFalse(runtime.is_ready)
        self.assertEqual(runtime._fallback.state, FallbackState.DISABLED)
        self.assertEqual(self.world.b.sockets, [])
        self.assertTrue(same_endpoint(runtime.session.config.url, URL_A))
        self.assertFileUnchanged()

    async def test_working_preferred_connection_is_kept(self):
        runtime = await self.launch(self.layered())
        await until(lambda: self.on(runtime, URL_A))
        await asyncio.sleep(.5)
        self.assertEqual(runtime._fallback.state, FallbackState.PREFERRED)
        self.assertEqual(self.world.b.sockets, [])

    async def test_failed_preferred_target_activates_the_stored_target_without_persisting(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered())
        await until(lambda: self.active(runtime), timeout=12)
        view = runtime._fallback.as_view()
        self.assertEqual(view["state"], "active")
        self.assertEqual(view["active"]["source"], "persistent")
        self.assertEqual(view["preferred"]["source"], "cli")
        # The configured (preferred) address stays A; only the session is bound to B,
        # so a later local save can never write the fallback target.
        self.assertTrue(same_endpoint(runtime.config.server.url, URL_A))
        self.assertTrue(same_endpoint(runtime.session.config.url, URL_B))
        self.assertEqual(runtime.config.setting_source("server", "url"), "cli")
        self.assertFileUnchanged()
        # B uses its own (default) profile, never A's; nothing is stored for it.
        origin = runtime.settings.profile_origin
        self.assertEqual((origin.source, origin.stored), ("server_default", None))
        self.assertEqual(list(runtime.profile_store.directory.glob("*.yaml")), [])

    async def test_explicit_reconnect_returns_to_the_preferred_target(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered())
        await until(lambda: self.active(runtime), timeout=12)
        self.world.a.mode = "ok"
        result = await runtime.reconnect_server()
        self.assertTrue(result.success, result)
        await until(lambda: self.on(runtime, URL_A), timeout=8)
        self.assertEqual(runtime._fallback.state, FallbackState.PREFERRED)
        self.assertTrue(same_endpoint(runtime.config.server.url, URL_A))
        self.assertFileUnchanged()

    async def test_loss_after_fallback_keeps_the_fallback_target(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered())
        await until(lambda: self.active(runtime), timeout=12)
        a_attempts = len(self.world.a.sockets)
        self.world.b.mode = "down"
        self.world.b.sockets[-1].inbox.put_nowait(close_error(1006))
        await until(lambda: not runtime.is_ready)
        await asyncio.sleep(2)
        # No automatic switching while a fallback is in place; it keeps retrying B.
        self.assertEqual(runtime._fallback.state, FallbackState.ACTIVE)
        self.assertTrue(same_endpoint(runtime.session.config.url, URL_B))
        self.assertEqual(len(self.world.a.sockets), a_attempts)
        self.world.b.mode = "ok"
        await until(lambda: self.on(runtime, URL_B), timeout=8)
        self.assertFileUnchanged()

    async def test_all_targets_unreachable_exhausts_then_preferred_recovers(self):
        self.world.a.mode = "down"
        self.world.b.mode = "down"
        self.world.b.http.down = True
        runtime = await self.launch(self.layered())
        await until(lambda: runtime._fallback.state == FallbackState.EXHAUSTED, timeout=12)
        self.assertFalse(runtime.is_ready)
        attempts = runtime._fallback.as_view()["attempts"]
        self.assertEqual([a["source"] for a in attempts], ["persistent"])
        self.assertTrue(same_endpoint(runtime.session.config.url, URL_A))
        self.world.a.mode = "ok"
        await until(lambda: self.on(runtime, URL_A), timeout=12)
        await until(lambda: runtime._fallback.state == FallbackState.PREFERRED)
        self.assertFileUnchanged()

    async def test_identical_targets_on_several_levels_give_no_cycle(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered(stored=URL_A))
        await asyncio.sleep(2.5)
        self.assertNotEqual(runtime._fallback.state, FallbackState.ACTIVE)
        self.assertEqual(self.world.b.sockets, [])
        self.assertEqual(DEFAULT_SERVER_URL, URL_A)  # default, packaged, CLI and stored collapse into one

    async def test_shutdown_during_a_cycle_is_clean(self):
        self.world.a.mode = "down"
        self.world.b.mode = "silent"  # B's HTTP is fine, its socket never admits
        runtime = await self.launch(self.layered(), )
        runtime.fallback_admission_timeout = 30
        await until(lambda: runtime._fallback.state == FallbackState.PROBING, timeout=12)
        await asyncio.wait_for(runtime.shutdown(), 5)
        await asyncio.wait_for(asyncio.gather(self.running, return_exceptions=True), 5)
        self.assertFalse(runtime.is_ready)
        self.assertFileUnchanged()

    async def test_incompatible_fallback_target_is_not_used(self):
        self.world.a.mode = "down"
        self.world.b.http.info["protocolVersion"] = 1
        runtime = await self.launch(self.layered())
        await until(lambda: runtime._fallback.state == FallbackState.EXHAUSTED, timeout=12)
        attempts = runtime._fallback.as_view()["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertNotEqual(attempts[0]["result"], "connected")
        self.assertEqual(self.world.b.sockets, [])
        self.assertFalse(runtime.is_ready)
        self.assertFileUnchanged()

    async def test_open_dictation_blocks_the_return_to_the_preferred_target(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered())
        await until(lambda: self.active(runtime), timeout=12)
        self.world.a.mode = "ok"
        await self.open_input(runtime)
        blocked = await runtime.reconnect_server()
        self.assertEqual((blocked.success, blocked.status), (False, "apply_choice_required"),
                         (runtime.is_ready, runtime._fallback.state, runtime.session.config.url))
        # The open activation stays on B (not ready for new work, but bound); no return to A.
        self.assertEqual(runtime._fallback.state, FallbackState.ACTIVE)
        self.assertTrue(same_endpoint(runtime.session.config.url, URL_B))
        self.assertIsNotNone(runtime.session.binding)
        self.assertEqual(runtime.mirror.mirror.view.input.activation_id, A)
        self.assertFileUnchanged()

    async def test_explicit_adoption_of_the_fallback_target_persists_it(self):
        self.world.a.mode = "down"
        runtime = await self.launch(self.layered(stored="wss://b.voice-stt.test:8443/ws/v2"))
        await until(lambda: self.active(runtime), timeout=12)
        session = runtime.session.binding.session_id
        # The stored value already names B, so persistence is proven by the
        # released override and the explicit change, not by the file alone.
        result = await runtime.switch_server(URL_B, context=runtime.server_switch_context())
        self.assertEqual((result.success, result.status), (True, "switched"), result)
        self.assertTrue(self.on(runtime, URL_B))
        self.assertEqual(runtime.session.binding.session_id, session)  # no reconnect, no return to A
        self.assertTrue(same_endpoint(runtime.config.server.url, URL_B))
        self.assertEqual(runtime.config.setting_source("server", "url"), "user")
        self.assertEqual(runtime._fallback.state, FallbackState.PREFERRED)
        stored = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.assertTrue(same_endpoint(stored["server"]["url"], URL_B))
        self.assertNotIn("manual", stored.get("v2_profile") or {})
