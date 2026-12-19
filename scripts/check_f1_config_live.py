"""Opt-in F1 qualification against the isolated Settings test instance."""
import asyncio

from voice_stt_client.core.settings_contract import Change, Facet, Operation, UNSET
from voice_stt_client.core.settings_service import SettingsService
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.core.v2_transport import V2STTSession, V2TransportConfig


ORIGIN = "wss://v2-settings.marcosudau.com/ws/v2"
COMMIT = "9fff5c45159fc0cb7511702da177d4fb2c267863"


async def checked(config, context, operation, key=None, *, status=200, **args):
    result = await config.execute(context, operation, key, **args)
    print(context.channel, context.facet, operation, key or "all", result.status, result.code)
    assert result.status == status
    return result


async def main():
    transport = V2STTSession(V2TransportConfig(url=ORIGIN, suppress_manual=True, suppress_wake_word=True))
    settings = SettingsService(transport, V2Profile())
    transport.bootstrap = settings.bootstrap
    config = settings.config
    server = config.context()
    assert (await checked(config, server, Operation.GET, "identity.serverCommit")).value == COMMIT
    schema = await checked(config, server, Operation.SCHEMA)
    assert schema.value["wakeWord.selection"].write_auth == "admin"
    await checked(config, server, Operation.INFO)
    await checked(config, server, Operation.CATEGORIES)
    await checked(config, server, Operation.GET)
    catalog = await checked(config, server, Operation.GET, "wakeWord.catalog", status=409)
    assert catalog.value is UNSET and catalog.readback.value.application_status == "unavailable"
    wake_catalog = await config.wake_catalog(server)
    assert wake_catalog.entries

    runner = asyncio.create_task(transport.run())
    try:
        async with asyncio.timeout(30):
            while not transport.is_ready and not runner.done():
                await asyncio.sleep(.1)
        assert transport.is_ready, transport.status.reason
        context = config.context(Facet.SESSION)
        assert context is not None
        server_ws = config.context(Facet.SERVER, channel="ws")
        await checked(config, server_ws, Operation.GET, "identity.serverCommit")
        await checked(config, context, Operation.CATEGORIES)
        await checked(config, context, Operation.SCHEMA)
        states = (await checked(config, context, Operation.INFO)).value
        identifier, other = "wakeWord.sensitivity", "wakeWord.cooldownMs"
        initial = states[identifier]
        initial_other = states[other]
        selection = states["wakeWord.selection"]
        assert not selection.effective
        removed = await checked(config, context, Operation.REMOVE, "wakeWord.selection",
                                value=next(iter(wake_catalog.entries)), base_revision=initial.revision)
        assert removed.revision == initial.revision and removed.transaction.result == "no_change"
        warning = states["activation.segmentWatchdogWarningMs"]
        dependencies = warning.definition.constraints["lessThanKeys"]
        assert warning.definition.rules
        rejected = await checked(config, context, Operation.BATCH, status=422, base_revision=initial.revision,
            changes=(Change(warning.definition.address, Operation.SET,
                            max(states[name].effective for name in dependencies) + 1),
                     Change(initial.definition.address, Operation.SET, .33)))
        assert rejected.transaction.revision == initial.revision and rejected.errors
        assert (await checked(config, context, Operation.GET, identifier)).value == initial.effective
        read_batch = await checked(config, context, Operation.BATCH, changes=(
            Change(initial.definition.address, Operation.INFO),
            Change((await checked(config, server_ws, Operation.INFO, "identity.serverCommit")).value.definition.address,
                   Operation.GET),
        ))
        assert read_batch.results[identifier].revision == initial.revision
        assert read_batch.results["identity.serverCommit"].value == COMMIT
        changed = .43 if initial.effective != .43 else .44
        changed_other = 20 if initial_other.effective != 20 else 30
        result = await checked(config, context, Operation.SET, identifier,
                               value=changed, base_revision=initial.revision)
        conflict = await checked(config, context, Operation.SET, identifier, status=409,
                                 value=initial.effective, base_revision=initial.revision)
        assert conflict.readback.value.requested == changed
        assert (await checked(config, context, Operation.GET, identifier)).value == changed
        next_value = .42 if changed != .42 else .41
        result = await checked(config, context, Operation.BATCH, base_revision=result.revision, changes=(
            Change(initial.definition.address, Operation.UPDATE, next_value),
            Change(initial_other.definition.address, Operation.SET, changed_other),
        ))
        assert set(result.transaction.changed_keys) == {identifier, other}
        result = await checked(config, context, Operation.DELETE, identifier, base_revision=result.revision)
        assert set(result.transaction.changed_keys) == {identifier, other}
        assert (await checked(config, context, Operation.GET, other)).value == initial_other.effective
        result = await checked(config, context, Operation.RESET, identifier, base_revision=result.revision)
        assert (await checked(config, context, Operation.GET, identifier)).value == initial.effective
        result = await checked(config, context, Operation.UNDO, base_revision=result.revision)
        assert (await checked(config, context, Operation.GET, identifier)).value == changed
        await checked(config, context, Operation.RESET, identifier, base_revision=result.revision)
        assert (await checked(config, context, Operation.GET, identifier)).value == initial.effective
    finally:
        await transport.stop()
        await settings.close()
        await asyncio.gather(runner, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
