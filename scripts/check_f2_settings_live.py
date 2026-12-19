"""Opt-in qualification against the isolated Settings workspace deployment."""
import asyncio

from voice_stt_client.core.settings_contract import Address, Change, Facet, Operation
from voice_stt_client.core.settings_service import SettingsService
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_transport import V2STTSession, V2TransportConfig


ORIGIN = "wss://v2-settings.marcosudau.com/ws/v2"
COMMIT = "9fff5c45159fc0cb7511702da177d4fb2c267863"
SETUP = "recording.minDurationMs"
SENSITIVITY = "wakeWord.sensitivity"
COOLDOWN = "wakeWord.cooldownMs"
SELECTION = "wakeWord.selection"


async def main():
    transport = V2STTSession(V2TransportConfig(url=ORIGIN, suppress_manual=True, suppress_wake_word=True))
    profile = V2Profile(wake_word=True, desired_settings={SETUP: 350, SENSITIVITY: .43})
    service = SettingsService(transport, profile)
    transport.bootstrap = service.bootstrap
    runner = asyncio.create_task(transport.run())
    try:
        async with asyncio.timeout(30):
            while not transport.is_ready and not runner.done():
                await asyncio.sleep(.1)
        assert transport.is_ready, transport.status
        assert transport.binding.accepted.payload["serverCommit"] == COMMIT
        report = service.report()
        assert report.effective[SETUP] == 350 and report.effective[SENSITIVITY] == .43
        assert report.states[SETUP].definition.setup_only
        assert profile.wake_word_ids is None
        inherited = tuple(report.effective[SELECTION])
        assert inherited and inherited == tuple(service.server_effective[SELECTION])
        session_id = report.session_id
        print("bootstrap: suppressed admission, explicit setup and Config mutation, inherited wake default")
        alternate = next((name for name, entry in service.catalog.entries.items()
                          if name not in inherited and entry["available"]), None)
        if alternate is not None:
            service.select_wake_words([alternate])
            report = await service.apply_session(transport.binding)
            assert report.session_id == session_id and tuple(report.effective[SELECTION]) == (alternate,)
            print("live wake SET: same session")
            service.select_wake_words(None)
            report = await service.apply_session(transport.binding)
            assert tuple(report.effective[SELECTION]) == inherited and report.session_id == session_id
            print("wake RESET: original admission selection")
        else:
            print("live wake SET: no alternate offered")

        binding = service.config.context(Facet.SESSION)
        revision = report.session_revision
        original_cooldown = report.effective[COOLDOWN]
        batch = await service.config_operation(Facet.SESSION, Operation.BATCH, base_revision=revision, changes=(
            Change(Address(binding, SENSITIVITY), Operation.SET, .46),
            Change(Address(binding, COOLDOWN), Operation.SET, original_cooldown + 10),
        ))
        assert batch.success and set(batch.transaction.changed_keys) == {SENSITIVITY, COOLDOWN}
        print("atomic BATCH:", batch.status, batch.code)
        conflict = await service.config_operation(Facet.SESSION, Operation.SET, SENSITIVITY,
                                                   value=.48, base_revision=revision)
        assert conflict.status == 409 and conflict.readback.value.requested == .46
        print("stale revision:", conflict.status, "readback confirmed")
        undo = await service.config_operation(Facet.SESSION, Operation.UNDO, base_revision=batch.revision)
        assert undo.success and service.report().effective[SENSITIVITY] == .43
        assert service.report().effective[COOLDOWN] == original_cooldown
        print("UNDO:", undo.status, undo.code)
        reset = await service.config_operation(Facet.SESSION, Operation.RESET, SENSITIVITY,
                                               base_revision=undo.revision)
        assert reset.success and service.report().effective[SENSITIVITY] == service.server_effective[SENSITIVITY]
        assert service.report().effective[SETUP] == 350
        print("RESET:", reset.status, reset.code)
    finally:
        await transport.stop()
        await service.close()
        await asyncio.gather(runner, return_exceptions=True)
        assert transport.binding is None
        print("temporary session closed")


if __name__ == "__main__":
    asyncio.run(main())
