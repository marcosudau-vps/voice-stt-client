"""Opt-in DSW/Qt to HTTPS/WSS probe against the isolated Settings deployment."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication
from dynamic_settings_widget import SettingsSession, default_registry, load_definitions

from scripts.check_f2_settings_live import COMMIT, COOLDOWN, ORIGIN, SENSITIVITY
from voice_stt_client.core.settings_service import SettingsService
from voice_stt_client.core.settings_ui_service import SettingsUISession
from voice_stt_client.core.v2_controls import PauseView
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_transport import V2STTSession, V2TransportConfig
from voice_stt_client.ui.settings_v2.adapters.base import EXTENDED
from voice_stt_client.ui.settings_v2.adapters.profile import ProfileAdapter
from voice_stt_client.ui.settings_v2.lease import SettingsLease
from voice_stt_client.ui.settings_v2.qt_support import GuiDispatcher, make_coordinator
from voice_stt_client.ui.v2_settings_bridge import V2SettingsBridge


async def start_core():
    transport = V2STTSession(V2TransportConfig(url=ORIGIN, suppress_manual=True, suppress_wake_word=True))
    settings = SettingsService(transport, V2Profile())
    transport.bootstrap = settings.bootstrap
    from voice_stt_client.core.settings_contract import Operation

    https = settings.config.context()
    identity = await settings.config.execute(https, Operation.GET, "identity.serverCommit")
    assert identity.success and identity.value == COMMIT
    catalog = await settings.config.execute(https, Operation.GET, "wakeWord.catalog")
    assert catalog.status == 409 and (await settings.config.wake_catalog(https)).entries
    print("HTTPS confirms the pinned server. Config catalog returns 409 and the existing catalog route succeeds.")
    runner = asyncio.create_task(transport.run())
    try:
        async with asyncio.timeout(30):
            while not transport.is_ready and not runner.done():
                await asyncio.sleep(.05)
        assert transport.is_ready and transport.binding.accepted.payload["serverCommit"] == COMMIT
    except BaseException:
        await stop_core(transport, settings, runner)
        raise
    return transport, settings, runner


async def stop_core(transport, settings, runner):
    await transport.stop()
    await settings.close()
    await asyncio.gather(runner, return_exceptions=True)
    assert transport.binding is None


def main():
    app = QApplication([])
    dispatcher = GuiDispatcher()
    coordinator = make_coordinator(dispatcher, timeout=30)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    core = lease = dsw = None

    def wait(predicate):
        deadline = time.monotonic() + 30
        while not predicate():
            app.processEvents()
            if time.monotonic() >= deadline:
                raise TimeoutError("DSW action did not finish")
            time.sleep(.005)

    try:
        core = asyncio.run_coroutine_threadsafe(start_core(), loop).result(32)
        transport, settings, _ = core
        view = SimpleNamespace(operations_ready=False, input=SimpleNamespace(activation_id=None), activations={})
        mirror = SimpleNamespace(mirror=SimpleNamespace(view=view))
        controls = SimpleNamespace(session=transport, mirror_connection=mirror, pause_view=PauseView(
            True, True, True, True, False))

        def ui_session():
            return SettingsUISession(settings, controls, mirror)

        host = SimpleNamespace(settings_bridge=lambda parent: V2SettingsBridge(loop, ui_session, parent))
        lease = SettingsLease(host, coordinator)
        adapter = ProfileAdapter(coordinator, lease, expected={SENSITIVITY: "float"}, decide=None)
        lease.view_changed.connect(adapter.take_view)
        lease.open()
        wait(lambda: lease.view is not None)
        if EXTENDED:
            for key in ("recorder.realtimeProcessingPauseMs", "recording.earlyTranscriptionOnSilenceMs",
                        "recording.minDurationMs", "recording.minGapMs", "recording.postSpeechSilenceMs",
                        "recording.preRoll.bufferMs"):
                metadata = adapter.describe().keys["session." + key]
                assert metadata.datatype == "int" and metadata.constraints["unit"] == "ms"
                assert metadata.constraints["max"] == 2**63 - 1
            delays = adapter.describe().keys["session.realtime.boundaryFollowupDelays"]
            assert delays.datatype == "float_list" and delays.constraints["items"]["min"] == 0
            for key in ("activation.segmentWatchdogWarningMs", COOLDOWN, "wakeWord.preRollMs"):
                metadata = adapter.describe().keys["session." + key]
                assert metadata.datatype == "int" and metadata.constraints["unit"] == "ms"
            print("Six int64 millisecond fields and the ordered delay list projected from the live schema.")
        registry = default_registry()
        children = [{
            "id": "sensitivity", "type": "setting", "label": "Sensitivity", "datatype": "float",
            "bind": {"adapter": "profile", "key": "session." + SENSITIVITY},
            "actions": {"apply": {"adapter": "profile", "name": "config"}},
        }]
        if EXTENDED:
            children.extend({"id": operation, "type": "action", "label": operation,
                             "action": {"setting": "sensitivity", "operation": operation}}
                            for operation in ("reset", "undo", "delete"))
            start_values = lease.view.settings.effective
            start_sensitivity, start_cooldown = start_values[SENSITIVITY], start_values[COOLDOWN]
            children.append({"id": "batch", "type": "action", "label": "Batch", "action": {
                "setting": "sensitivity", "operation": "batch", "params": {"operations": {
                    SENSITIVITY: {"operation": "set", "value": .43 if start_sensitivity != .43 else .42},
                    COOLDOWN: {"operation": "update", "value": start_cooldown + 10},
                }},
            }})
        definition = {
            "format": "dynamic-settings", "version": 1, "title": "Config smoke",
            "adapters": {"profile": "Profile"}, "default_adapter": "profile",
            "root": {"type": "page", "children": children},
        }
        dsw = SettingsSession(load_definitions(definition, registry=registry).tree, [adapter], operation_timeout=30)
        dsw.start()
        wait(lambda: dsw.access("sensitivity").editable)

        def run_action(operation, **params):
            answers = []
            assert dsw.run_element_action("sensitivity", "apply", {"operation": operation, **params}, answers.append)
            wait(lambda: bool(answers))
            return answers[0]

        def run_bound(operation):
            from dynamic_settings_widget import WriteStatus

            wait(lambda: operation in dsw.operations("sensitivity"))
            assert dsw.trigger(operation)
            wait(lambda: dsw.action_state(operation).result is not None)
            result = dsw.action_state(operation).result
            assert result.ok and result.status is WriteStatus.APPLIED, result
            assert result.details and result.details.reports, result
            return result

        initial = run_action("info", key=SENSITIVITY)
        assert initial.ok, initial.message
        assert initial.data["context"]["facet"] == "session"
        baseline = initial.data["value"]["effective"]
        session_id = initial.data["context"]["session_id"]
        revision = initial.data["revision"]
        categories = run_action("categories", filters={"prefix": "wakeWord"})
        assert categories.ok and "wakeWord" in categories.data["value"]
        schema = run_action("schema", key=SENSITIVITY)
        assert schema.ok and schema.data["value"]["type"] == "float"
        print("DSW action → Qt bridge → Config INFO/SCHEMA/CATEGORIES over admitted WSS")

        cooldown = run_action("get", key=COOLDOWN).data["value"]
        if EXTENDED:
            changed = run_bound("batch")
            assert set(changed.details.affected_keys) == {"session." + SENSITIVITY, "session." + COOLDOWN}
        else:
            changed = run_action("batch", base_revision=revision, operations={
                SENSITIVITY: {"operation": "set", "value": .43 if baseline != .43 else .42},
                COOLDOWN: {"operation": "update", "value": cooldown + 10},
            })
            assert changed.ok and set(changed.data["transaction"]["changed_keys"]) == {SENSITIVITY, COOLDOWN}
        conflict = run_action("set", key=SENSITIVITY, value=.45, base_revision=revision)
        assert not conflict.ok and conflict.data["status"] == 409 and conflict.data["readback"]["value"]
        undone = run_bound("undo") if EXTENDED else run_action("undo", base_revision=changed.data["revision"])
        assert undone.ok and lease.view.settings.session_id == session_id
        assert run_action("get", key=SENSITIVITY).data["value"] == baseline
        assert run_action("get", key=COOLDOWN).data["value"] == cooldown
        print("DSW BATCH, revision conflict with readback, UNDO and restored effective values")

        another = run_action("set", key=SENSITIVITY, value=.47 if baseline != .47 else .46,
                             base_revision=undone.data["revision"])
        assert another.ok
        reset = run_bound("reset") if EXTENDED else run_action("reset", key=SENSITIVITY,
                                                               base_revision=another.data["revision"])
        assert reset.ok and run_action("get", key=SENSITIVITY).data["value"] == baseline
        after_reset = run_action("set", key=SENSITIVITY, value=.48 if baseline != .48 else .49,
                                 base_revision=reset.data["revision"])
        assert after_reset.ok
        deleted = run_bound("delete") if EXTENDED else run_action("delete", key=SENSITIVITY,
                                                                  base_revision=after_reset.data["revision"])
        assert deleted.ok and run_action("get", key=SENSITIVITY).data["value"] == baseline
        known_wake = next(iter(lease.view.catalog.entries))
        removed = run_action("remove", key="wakeWord.selection", value=known_wake, base_revision=deleted.data["revision"])
        assert removed.ok and removed.data["transaction"]["result"] == "no_change"
        assert not lease.view.profile["desired_settings"]
        print("DSW RESET, DELETE, REMOVE and readback on the same connection; direct actions remain session-bound")
    finally:
        if dsw is not None:
            dsw.close()
        if lease is not None:
            lease.close()
        coordinator.close()
        dispatcher.close()
        try:
            if core is not None:
                asyncio.run_coroutine_threadsafe(stop_core(*core), loop).result(15)
                print("temporary session closed")
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join()
            loop.close()


if __name__ == "__main__":
    main()
