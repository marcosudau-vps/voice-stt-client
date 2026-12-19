"""Local AppConfig fields through the existing local apply path.

Authority: the Qt-owned ``AppConfig`` of the application. A write builds one
full candidate from the *current* configuration (``settings_metadata
.build_candidate``), hands it to the established ``on_apply`` callback
(``V2DesktopApplication._apply_settings`` via the host port) and reports
APPLIED only after the confirmed ``complete_apply`` equivalent. Fields with
ApplyPolicy ``app_restart`` stay PENDING: the running process keeps its
startup value until restart.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Mapping, Optional

from dynamic_settings_widget import (
    UNSET, ActionResult, AdapterDescription, KeyMeta, MetadataChanged, Option, WriteResult, WriteStatus,
)

from voice_stt_client.core.settings_contract import READS, UNSET as CONFIG_UNSET, Address, Change, Facet, Operation
from voice_stt_client.core.settings_integration.host_port import LocalApplyOutcome
from voice_stt_client.core.settings_integration.inventory import local_definitions
from voice_stt_client.core.settings_integration.outcomes import message
from voice_stt_client.core.settings_integration.values import (
    AUDIO_SYSTEM_DEFAULT, from_audio_choice, to_audio_choice,
)
from voice_stt_client.core.settings_metadata import ApplyPolicy, build_candidate, get_config_value

from ..catalog import EFFECT_TEXT
from .base import EXTENDED, PageAdapter, chain, confirmed_write, rejected, status_of
from .config_actions import action_outcome, action_params, bound_request, bound_result, config_operations, config_result
from .server_values import key_meta, schema_datatype

STATUS_KEY = "status"


def config_value(config, path: str) -> Any:
    value = get_config_value(config, path)
    return to_audio_choice(value) if path == "audio.device" else value


def stored_value(path: str, value: Any) -> Any:
    return from_audio_choice(value) if path == "audio.device" else value


class LocalAdapter(PageAdapter):
    def __init__(self, coordinator, host, datatypes: Mapping[str, str], *,
                 optional: frozenset = frozenset(),
                 on_config_applied: Optional[Callable[[Any], None]] = None):
        super().__init__("local", coordinator)
        self.host = host
        self.port = getattr(host, "local_config", None)
        self._states = {}
        self.definitions = {d.path: d for d in local_definitions() if d.path in datatypes}
        self.datatypes = dict(datatypes)
        # Paths whose AppConfig default is None ("not set"): the catalog marks
        # them optional, the adapter confirms it (DSW intersects both).
        self.optional = frozenset(optional)
        self.on_config_applied = on_config_applied
        self._startup = None
        self._devices: tuple[Option, ...] = (Option(AUDIO_SYSTEM_DEFAULT, "Systemstandard"),)
        self._status = ""

    # -- GUI thread --------------------------------------------------------------
    def refresh(self, config, *, emit: bool = True) -> None:
        if self.port is not None:
            self._refresh_typed(emit=emit)
            return
        if self._startup is None:
            self._startup = config
        reports = []
        for path, definition in self.definitions.items():
            current = config_value(config, path)
            if definition.apply_policy is ApplyPolicy.APP_RESTART:
                startup = config_value(self._startup, path)
                pending = startup != current
                reports.append(self.make_report(
                    path, effective=startup, requested=current if pending else UNSET,
                    effective_from=EFFECT_TEXT[ApplyPolicy.APP_RESTART] if pending else "",
                    message_text="Gespeichert; wirksam nach Neustart der Anwendung." if pending else ""))
            else:
                reports.append(self.make_report(path, effective=current))
        reports.append(self.make_report(STATUS_KEY, effective=self._status or "Keine offene lokale Übernahme."))
        self.publish(reports, emit=emit)

    def _refresh_typed(self, *, emit):
        states = self.port.read(Operation.INFO).value
        with self.lock:
            schema_changed = (states.keys() != self._states.keys() or any(
                item.definition != self._states[key].definition for key, item in states.items()))
            self._states = states
        if schema_changed and emit:
            self.emit(MetadataChanged())
        reports = []
        for path, state in states.items():
            if state.definition.secret:
                continue
            def page(value):
                if value is CONFIG_UNSET:
                    return UNSET
                return to_audio_choice(value) if path == "audio.device" else value

            effective, requested = page(state.effective), page(state.requested)
            reports.append(self.make_report(path, effective=effective, requested=requested,
                default=page(state.definition.default), available=effective is not UNSET or requested is not UNSET,
                message_text="" if state.application_status == "effective" else state.application_status,
                effective_from=EFFECT_TEXT.get(state.definition.apply_policy, "") if effective != requested else "",
                authority=(state.revision, requested, state.requested_source), state=state))
        reports.append(self.make_report(STATUS_KEY, effective=self._status or "Keine offene lokale Übernahme."))
        self.publish(reports, emit=emit, complete=True)

    def set_status(self, text: str) -> None:
        self._status = text
        self.publish([self.make_report(STATUS_KEY, effective=text)])

    def set_audio_devices(self, devices) -> None:
        options = [Option(AUDIO_SYSTEM_DEFAULT, "Systemstandard")]
        for device in devices:
            try:
                options.append(Option(str(int(device["index"])), str(device["name"])))
            except (KeyError, TypeError, ValueError):
                continue
        with self.lock:
            # A configured device that is not listed stays selectable (marked).
            current = self.current("audio.device")
            value = current.effective if current is not None else UNSET
            if isinstance(value, str) and not any(o.value == value for o in options):
                options.append(Option(value, f"Gerät {value} (nicht gefunden)", available=False,
                                      unavailable_reason="Derzeit nicht angeschlossen"))
            self._devices = tuple(options)
        from dynamic_settings_widget import ChoicesChanged
        self.emit(ChoicesChanged("audio_devices"))

    # -- worker threads ------------------------------------------------------------
    def describe(self):
        if self.port is not None:
            return self._describe_typed()
        keys = {path: KeyMeta(self.datatypes[path], definition.label, definition.description, writable=True,
                              effect=EFFECT_TEXT[definition.apply_policy],
                              constraints={"optional": True} if path in self.optional else {})
                for path, definition in self.definitions.items()}
        keys[STATUS_KEY] = KeyMeta("string", "Status", writable=False)
        return AdapterDescription(keys=keys, complete=True)

    def _describe_typed(self):
        with self.lock:
            states = self._states
        keys = {STATUS_KEY: KeyMeta("string", "Status", writable=False)}
        for path, state in states.items():
            definition = state.definition
            datatype = self.datatypes.get(path, schema_datatype(definition, convert_ms=False))
            if datatype is None or definition.secret:
                continue
            report = self.current(path)
            meta = key_meta(definition, datatype, local=True, writable=Operation.SET in definition.operations,
                default=report.default if report else UNSET, choices_list=definition.option_source,
                operations=config_operations(definition))
            if meta is not None:
                keys[path] = replace(meta, effect=EFFECT_TEXT.get(definition.apply_policy, ""))
        return AdapterDescription(keys=keys, complete=True)

    def choices(self, list_name):
        if list_name != "audio_devices":
            return super().choices(list_name)
        with self.lock:
            return list(self._devices)

    def write(self, changes):
        if self.port is None:
            unknown = [c for c in changes if c.key not in self.definitions]
        else:
            with self.lock:
                unknown = [c for c in changes if c.key not in self._states
                           or Operation.SET not in self._states[c.key].definition.operations]
        if unknown:
            return rejected(changes, message("unsupported_key"))
        conflicts = self.check_revisions(changes)
        if conflicts:
            return [WriteResult(c.key, WriteStatus.CONFLICT if c.key in conflicts else WriteStatus.REJECTED,
                                message("stale_revision") if c.key in conflicts
                                else "Zusammen mit einem Konflikt eingereicht – nichts übernommen.",
                                self.current(c.key)) for c in changes]
        try:
            values = {c.key: stored_value(c.key, c.value) for c in changes}
        except ValueError:
            return rejected(changes, message("invalid_value"))
        keys = [c.key for c in changes]
        return self.submit("local.apply", keys, lambda completion: self._start_apply(completion, values, tuple(changes)))

    # -- GUI thread (job) -------------------------------------------------------------
    def _start_apply(self, completion, values: dict, changes) -> None:
        keys = list(values)
        config = self.host.current_config()
        self.refresh(config)
        conflicts = self.check_revisions(changes)
        if conflicts:
            completion.resolve([WriteResult(key, WriteStatus.CONFLICT if key in conflicts else WriteStatus.REJECTED,
                                            message("stale_revision"), self.current(key)) for key in keys])
            return
        changed = {path: value for path, value in values.items() if get_config_value(config, path) != value}
        if not changed:
            completion.resolve(self._results(keys, config))
            return
        if self.port is not None and config.layers is not None and (len(changed) == 1 or all(
                Operation.BATCH in self._states[path].definition.operations for path in changed)):
            self._apply_typed(completion, keys, changed)
            return
        # A normal page submission may combine existing component applies.
        # That AppConfig transaction does not imply a generic Config BATCH.
        if any(path not in self.definitions for path in changed):
            completion.resolve(rejected(changes, message("native_batch_unsupported"), report=self.current))
            return
        try:
            candidate = build_candidate(config, changed)
        except (TypeError, ValueError, KeyError):
            completion.resolve([WriteResult(k, WriteStatus.REJECTED, "Ungültige Einstellung: "
                                            + self.definitions[k].label, self.current(k)) for k in keys])
            return
        policies = frozenset(self.definitions[path].apply_policy for path in changed)

        def done(outcome: LocalApplyOutcome) -> None:
            config_now = outcome.config if outcome.success and outcome.config is not None else self.host.current_config()
            self.refresh(config_now)
            if self.on_config_applied is not None:
                self.on_config_applied(config_now)
            if outcome.success:
                self.set_status("Lokale Einstellungen übernommen.")
                results = self._results(keys, config_now)
                if outcome.status == "applied_led_restart_failed":
                    text = message(outcome.status)
                    self.set_status(text)
                    results = [WriteResult(r.key, WriteStatus.PENDING, text, r.report)
                               if r.key.startswith("led.") else r for r in results]
                completion.resolve(results)
            else:
                unknown = outcome.status == "outcome_unknown"
                text = message(outcome.status) + (f" {outcome.message}" if outcome.message else "")
                self.set_status(text)
                completion.resolve([WriteResult(k, WriteStatus.UNKNOWN if unknown else WriteStatus.REJECTED, text, self.current(k)) for k in keys])

        self.set_status("Lokale Einstellungen werden geprüft und angewendet …")
        if not self.host.apply_local(candidate, policies, done):
            reason = self.host.last_apply_error() or message("core_unavailable")
            self.set_status(reason)
            completion.resolve([WriteResult(k, WriteStatus.FAILED, reason, self.current(k)) for k in keys])

    def _apply_typed(self, completion, keys, changes):
        revision = self._states[next(iter(changes))].revision

        def finish(result):
            config = self.host.current_config()
            self.refresh(config)
            if result.success:
                if self.on_config_applied is not None:
                    self.on_config_applied(config)
                self.set_status("Lokale Einstellungen übernommen.")
                completion.resolve(self._results(keys, config))
            else:
                status = WriteStatus.CONFLICT if result.status == 409 else status_of(result.code)
                text = message(result.code)
                self.set_status(text)
                completion.resolve([confirmed_write(key, status, text, self.current(key), errors=result.errors)
                                    for key in keys])

        self.set_status("Lokale Einstellungen werden geprüft und angewendet …")
        if len(changes) == 1:
            path, value = next(iter(changes.items()))
            self.port.mutate(Operation.SET, key=path, value=value, base_revision=revision, done=finish)
        else:
            entries = tuple(Change(Address(self.port.context, key), Operation.SET, value)
                            for key, value in changes.items())
            self.port.mutate(Operation.BATCH, changes=entries, base_revision=revision, done=finish)

    def invoke(self, action, params):
        binding = action == "binding_config" and EXTENDED
        if action != "config" and not binding:
            return super().invoke(action, params)
        if self.port is None:
            return ActionResult(False, message("config_feature_unavailable"))

        def parse(request):
            operations = request.get("operations")
            op = request["operation"]
            entries = ()
            if operations is not None:
                if op != Operation.BATCH or not isinstance(operations, dict):
                    raise ValueError("invalid_batch")
                entries = tuple(self._batch_entry(key, spec) for key, spec in operations.items())
            if op in READS | {Operation.CATEGORIES} and request.keys() - {"operation", "key"}:
                raise ValueError("invalid_config_request")
            if op == Operation.BATCH and request.keys() - {"operation", "operations", "base_revision"}:
                raise ValueError("invalid_batch")
            return op, entries

        try:
            request = action_params(params)
            if not binding:
                parse(request)
        except (ValueError, KeyError, TypeError):
            return ActionResult(False, message("invalid_config_request"))

        def start(completion):
            current_request = request
            if binding:
                self._refresh_typed(emit=True)
                state = self._states.get(request.get("key"))
                if state is None:
                    completion.resolve(action_outcome("unsupported_key", WriteStatus.REJECTED))
                    return
                try:
                    current_request = bound_request(self, params, state.definition, config_operations(state.definition),
                        state.revision, convert=lambda definition, value: stored_value(definition.address.id, value))
                except ValueError as error:
                    code = str(error)
                    status = WriteStatus.CONFLICT if code == "stale_revision" else WriteStatus.REJECTED
                    completion.resolve(action_outcome(code, status))
                    return
            op, entries = parse(current_request)

            def finish(result):
                if result.transaction is not None and result.success:
                    config = self.host.current_config()
                    self.refresh(config)
                    if self.on_config_applied is not None:
                        self.on_config_applied(config)
                if binding:
                    completion.resolve(bound_result(result, None, request=current_request,
                        states=self._states,
                        report=self.current, key_map=lambda key: key, facet=Facet.LOCAL, origin=None))
                else:
                    completion.resolve(config_result(result))

            if op in READS | {Operation.CATEGORIES}:
                finish(self.port.read(op, current_request.get("key")))
            else:
                self.port.mutate(op, base_revision=current_request.get("base_revision"), key=current_request.get("key"),
                                 value=current_request.get("value", CONFIG_UNSET), changes=entries, done=finish)

        return chain(self.coordinator.submit("local.config", start), lambda result: result)

    def _batch_entry(self, key, spec):
        if not isinstance(spec, dict) or spec.keys() - {"scope", "operation", "value"} or spec.get("scope", Facet.LOCAL) != Facet.LOCAL:
            raise ValueError("invalid_batch")
        return Change(Address(self.port.context, key), Operation(spec["operation"]), spec.get("value", CONFIG_UNSET))

    def _results(self, keys, config) -> list:
        results = []
        for key in keys:
            report = self.current(key)
            pending = report is not None and report.requested is not UNSET and report.requested != report.effective
            status = WriteStatus.PENDING if pending else WriteStatus.APPLIED
            text = report.effective_from if pending else "Übernommen."
            results.append(confirmed_write(key, status, text, report))
        return results
