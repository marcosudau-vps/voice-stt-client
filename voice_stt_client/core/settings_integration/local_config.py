"""Local Settings contract over AppConfig and the established host apply port."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from ..config import AppConfig, DEFAULT_CONFIG_PATH, default_local_profile
from ..config_layers import DERIVED_PATHS, get_path
from ..settings_contract import (
    READS, UNSET, VALUE_OPERATIONS, Address, Change, Definition, Facet, Operation,
    Result, SettingsContext, Transaction, ValueState, ValueType, rejected, valid_revision,
)
from ..settings_metadata import ApplyPolicy, SettingType, build_candidate
from . import feedback_candidate
from .inventory import FEEDBACK_LOCAL_PATHS, V1_ONLY_PREFIXES, local_definitions


_LOCAL_TYPES = {
    SettingType.BOOLEAN: ValueType.BOOL, SettingType.INTEGER: ValueType.INT,
    SettingType.FLOAT: ValueType.FLOAT, SettingType.STRING: ValueType.STRING,
    SettingType.CHOICE: ValueType.STRING,
}
_VALUE_TYPES = {
    bool: ValueType.BOOL, int: ValueType.INT, float: ValueType.FLOAT, str: ValueType.STRING,
    list: ValueType.STRING_LIST, dict: ValueType.OBJECT, type(None): ValueType.STRING,
}
_INTERNAL = {"v2_overlay.center", "v2_overlay.expanded", "feedback_mappings.schema_version",
             *(".".join(path) for path in DERIVED_PATHS)}
_GROUPED_MAPS = frozenset({"logging.channel_levels", "feedback_mappings.events"})
_BATCH_SECTIONS = frozenset({"text_injection", "clipboard"})


def _leaves(mapping, prefix=""):
    for key, value in mapping.items():
        path = prefix + key
        if path in _INTERNAL or path.startswith(V1_ONLY_PREFIXES) and not path.startswith("server."):
            continue
        if isinstance(value, dict) and path not in _GROUPED_MAPS:
            yield from _leaves(value, path + ".")
        else:
            yield path, value


def _defaults_for(config):
    packaged = config.layers.packaged if config.layers else AppConfig._read_mapping(DEFAULT_CONFIG_PATH, required=True)
    defaults = AppConfig._from_dict(deepcopy(packaged)).to_document()
    defaults["v2_profile"] = default_local_profile()
    defaults["v2_profile"].pop("schema_version")
    defaults = dict(_leaves(defaults))
    # Runtime migration bookkeeping does not describe a setting.
    return {path: value for path, value in defaults.items()
            if not path.startswith("v2_profile.") or path.startswith("v2_profile.controls.")}


def _definition(context, path, default, metadata):
    kind, editor, source = _VALUE_TYPES[type(default)], None, None
    constraints = {}
    operations = READS
    policy = None
    if metadata:
        kind, editor = _LOCAL_TYPES[metadata.setting_type], metadata.editor
        constraints = {name: value for name, value in (
            ("min", metadata.minimum), ("max", metadata.maximum), ("step", metadata.step),
            ("unit", metadata.unit), ("allowedValues", [value for _, value in metadata.options] or None),
        ) if value is not None}
        operations |= {Operation.SET, Operation.UPDATE, Operation.RESET}
        policy = metadata.apply_policy
    if path == "audio.device":
        source = "audio_devices"
    if path == "logging.channel_levels":
        kind, policy = ValueType.STRING_MAP, ApplyPolicy.APP_RESTART
        operations |= {Operation.SET, Operation.UPDATE, Operation.REMOVE}
    if Operation.SET not in operations:
        operations -= {Operation.GET}
    if path.split(".", 1)[0] in _BATCH_SECTIONS and Operation.SET in operations:
        operations |= {Operation.BATCH}
    if path.startswith("v2_profile.controls.") and path.endswith("_key"):
        editor = "hotkey"
    if path.endswith(("_path", "_dir")):
        editor = editor or "path"
    if path.startswith("feedback.") and path.endswith("_sound"):
        editor = "sound"
    if path.endswith(".font_family"):
        editor = "font"
    if editor:
        constraints["editor"] = editor
    return Definition(Address(context, path), kind, metadata.description if metadata else "",
                      constraints, default is None, default=deepcopy(default),
                      sources=("default", "packaged", "persistent", "env", "cli"),
                      write_auth="local" if Operation.SET in operations else None,
                      operations=frozenset(operations), apply_policy=policy,
                      option_source=source, label=metadata.label if metadata else "")


class LocalConfig:
    """Run on the host's owner thread, using its authoritative configuration.

    The revision orders local observations and transactions. The adapter holds
    no editable copy of AppConfig. Startup values are retained only for
    settings whose existing apply policy defers effect until restart.
    """

    def __init__(self, host):
        self.host = host
        self.context = SettingsContext(Facet.LOCAL, binding=object())
        config = host.current_config()
        definitions = {item.path: item for item in local_definitions()}
        self._definitions = {path: _definition(self.context, path, default, definitions.get(path))
                             for path, default in _defaults_for(config).items()}
        if definitions.keys() - self._definitions.keys():
            raise RuntimeError("local settings definition has no AppConfig binding")
        self._startup = config.to_document()
        self._observed = None
        self._revision = 0
        self._pending = False
        self._unconfirmed = {}
        self._observe(config)

    @staticmethod
    def capabilities():
        return READS | {Operation.CATEGORIES, Operation.SET, Operation.UPDATE, Operation.REMOVE,
                        Operation.RESET, Operation.BATCH}

    def _observe(self, config):
        document = config.to_document()
        layers = config.layers
        sources = {key: config.setting_source(*key.split(".")) for key in self._definitions}
        local = {key: get_path(document, tuple(key.split(".")), UNSET) for key in self._definitions}
        persisted = {key: get_path(layers.persistent, tuple(key.split(".")), UNSET)
                     for key in self._definitions} if layers else {}
        snapshot = local, sources, persisted, layers
        if self._observed is not None and snapshot != self._observed:
            self._revision += 1
        self._observed = deepcopy(snapshot)
        return local, sources

    def _state(self, key, values, sources):
        definition = deepcopy(self._definitions[key])
        requested = values[key]
        source = sources[key]
        effective = requested
        effective_source = source
        status = "effective"
        if requested is UNSET or not definition.accepts(requested):
            requested = effective = UNSET
            status = "unavailable"
        elif definition.apply_policy == ApplyPolicy.APP_RESTART:
            effective = get_path(self._startup, tuple(key.split(".")), UNSET)
            if effective != requested:
                status, effective_source = "deferred", "startup"
        elif self._unconfirmed.get(key, UNSET) == requested:
            effective, effective_source, status = UNSET, None, "application_failed"
        elif definition.write_auth is None:
            # Startup-only or component-owned values are the configured
            # request. Their effective runtime value is outside this port.
            effective, effective_source, status = UNSET, None, "configured"
        return ValueState(definition, self._revision, requested, effective,
                          source if requested is not UNSET else None,
                          effective_source if effective is not UNSET else None, status)

    def read(self, operation, key=None):
        operation = Operation(operation)
        config = self.host.current_config()
        values, sources = self._observe(config)
        return self._read(operation, key, values, sources)

    def _read(self, operation, key, values, sources):
        if operation == Operation.CATEGORIES and key is None:
            names = {path.rpartition(".")[0] for path in self._definitions}
            categories = {prefix for name in names for prefix in _parents(name)}
            return Result(self.context, operation, 200, "ok", self._revision, tuple(sorted(categories)))
        if operation not in READS:
            return rejected(self.context, operation, 422, "unsupported_operation")
        if key is not None and (not isinstance(key, str) or not key):
            return rejected(self.context, operation, 422, "invalid_config_address")
        exact = key in self._definitions
        names = [name for name in self._definitions if key is None or name == key or (
            not exact and name.startswith(key + "."))]
        if key is not None and not names:
            return rejected(self.context, operation, 404, "unknown_config_address", key)
        states = {name: self._state(name, values, sources) for name in names}
        if operation == Operation.SCHEMA:
            result = {name: state.definition for name, state in states.items()}
        elif operation == Operation.INFO:
            result = states
        else:
            result = {name: state.effective for name, state in states.items() if state.available}
            if exact and key not in result:
                return rejected(self.context, operation, 409, states[key].application_status,
                                key, revision=self._revision)
        return Result(self.context, operation, 200, "ok", self._revision,
                      result[key] if exact else result)

    def mutate(self, operation, *, base_revision, done, key=None, value=UNSET, changes=()):
        """Complete on the owner thread, after the existing apply confirmation."""
        operation = Operation(operation)
        config = self.host.current_config()
        values, sources = self._observe(config)
        items = tuple(changes) if operation == Operation.BATCH else (
            Change(Address(self.context, key), operation, value),)
        error = self._validate_request(operation, items, base_revision)
        if error is not None:
            done(error)
            return
        writes = [item for item in items if item.operation not in READS]
        if not writes:
            done(self._complete(operation, items, values, sources))
            return
        if self._pending or not config.layers or not config.layers.writable:
            code = "local_apply_busy" if self._pending else "config_read_only"
            done(rejected(self.context, operation, 409 if self._pending else 403, code))
            return
        if not config.layers.disk_matches():
            done(rejected(self.context, operation, 409, "persistent_config_changed", revision=self._revision))
            return
        previous_persistent = self._observed[2]
        resets = {tuple(item.address.id.split(".")) for item in writes if item.operation == Operation.RESET}
        try:
            reset_values = config.layers.resolve_resets(resets) if resets else {}
            updates = {item.address.id: self._next_value(item, values, reset_values) for item in writes}
            for name, data in updates.items():
                self._validate_value(name, data)
            candidate = self._candidate(config, updates)
        except (ValueError, KeyError, TypeError):
            done(rejected(self.context, operation, 422, "invalid_value"))
            return
        if not resets and all(values[name] == data for name, data in updates.items()):
            done(self._complete(operation, items, values, sources, "no_change"))
            return
        candidate._settings_transaction = (resets, True)
        policies = frozenset(self._definitions[name].apply_policy for name in updates)
        self._pending = True

        def finish(outcome):
            self._pending = False
            current = outcome.config if outcome.success and outcome.config is not None else self.host.current_config()
            observed, current_sources = self._observe(current)
            if not outcome.success:
                conflict = outcome.status == "stale_revision"
                result = rejected(self.context, operation, 409 if conflict else 500,
                                  outcome.status, revision=self._revision)
                done(replace(result, readback=self._read(Operation.INFO, key, observed, current_sources))
                     if conflict else result)
                return
            changed = tuple(name for name in updates if values[name] != observed[name]
                            or sources[name] != current_sources[name]
                            or previous_persistent.get(name, UNSET) != self._observed[2].get(name, UNSET))
            if outcome.status == "applied_led_restart_failed":
                self._unconfirmed.update({name: observed[name] for name in changed if name.startswith("led.")})
            else:
                for name in updates:
                    self._unconfirmed.pop(name, None)
            done(self._complete(operation, items, observed, current_sources, "applied" if changed else "no_change",
                                changed))

        try:
            started = self.host.apply_local(candidate, policies, finish)
        except Exception:
            self._pending = False
            raise
        if not started:
            self._pending = False
            done(rejected(self.context, operation, 503, "local_apply_unavailable"))

    def _validate_request(self, operation, items, revision):
        if operation not in self.capabilities() - READS - {Operation.CATEGORIES} or not items:
            return rejected(self.context, operation, 422, "unsupported_operation")
        ids = set()
        writes = []
        for item in items:
            if not isinstance(item, Change) or item.address.context != self.context:
                return rejected(self.context, operation, 422, "invalid_config_address")
            name, op = item.address.id, item.operation
            if not isinstance(name, str) or not name:
                return rejected(self.context, operation, 422, "invalid_config_address")
            metadata = self._definitions.get(name)
            if metadata is None or name in ids:
                return rejected(self.context, operation, 404, "unknown_or_duplicate_address", name)
            if op not in metadata.operations - {Operation.BATCH} or (op in VALUE_OPERATIONS) != (item.value is not UNSET):
                return rejected(self.context, operation, 422, "unsupported_operation", name)
            if op not in READS:
                writes.append(metadata)
            ids.add(name)
        if operation == Operation.BATCH and len(writes) > 1 and any(
                Operation.BATCH not in definition.operations for definition in writes):
            return rejected(self.context, operation, 422, "native_batch_unsupported")
        if (writes and not valid_revision(revision)) or (not writes and revision is not None):
            return rejected(self.context, operation, 422, "invalid_base_revision")
        if writes and revision != self._revision:
            return replace(rejected(self.context, operation, 409, "stale_revision", revision=self._revision),
                           readback=self.read(Operation.INFO, items[0].address.id if len(items) == 1 else None))
        return None

    def _validate_value(self, key, value):
        definition = self._definitions[key]
        constraints = definition.constraints
        if (not definition.accepts(value) or value is not None and (
                "min" in constraints and value < constraints["min"]
                or "max" in constraints and value > constraints["max"]
                or "allowedValues" in constraints and value not in constraints["allowedValues"])):
            raise ValueError("invalid local setting value")
        if key == "logging.channel_levels" and any(not name.strip() or not level.strip() for name, level in value.items()):
            raise ValueError("invalid log channel level")

    def _next_value(self, item, values, reset_values):
        key, operation, value = item.address.id, item.operation, item.value
        if operation == Operation.RESET:
            return get_path(reset_values, tuple(key.split(".")), UNSET)
        if self._definitions[key].type == ValueType.STRING_MAP:
            if operation == Operation.UPDATE:
                self._validate_value(key, value)
                return values[key] | value
            if operation == Operation.REMOVE:
                names = [value] if type(value) is str else value
                if not isinstance(names, list) or not all(type(name) is str and name for name in names):
                    raise ValueError("invalid map keys")
                return {name: level for name, level in values[key].items() if name not in names}
        return value

    @staticmethod
    def _candidate(config, updates):
        candidate = build_candidate(config, updates)
        if set(updates) & set(FEEDBACK_LOCAL_PATHS):
            from ..feedback_sound_editing import CUE_CONFIG_FIELDS
            cue_references = {cue.value: updates[f"feedback.{field}"] for cue, field in CUE_CONFIG_FIELDS.items()
                              if f"feedback.{field}" in updates}
            feedback, _ = feedback_candidate.build_candidate(config,
                sounds_enabled=updates.get("feedback.sounds_enabled", feedback_candidate.KEEP),
                cue_references=cue_references)
            candidate.feedback = feedback.feedback
        return candidate

    def _complete(self, operation, items, values, sources, code="ok", changed=()):
        states = {name: self._state(name, values, sources) for name in changed}
        transaction = None
        if code != "ok":
            transaction = Transaction(True, code, self._revision, changed,
                requested={name: state.requested for name, state in states.items()},
                effective={name: state.effective for name, state in states.items() if state.available},
                apply_policies={name: state.definition.apply_policy for name, state in states.items()},
                requires_restart=any(state.application_status == "deferred" for state in states.values()),
                unconfirmed=tuple(name for name, state in states.items() if not state.available))
        results = {}
        value = UNSET
        if operation == Operation.BATCH:
            for item in items:
                name = item.address.id
                results[name] = self._read(item.operation if item.operation in READS else Operation.INFO,
                                           name, values, sources)
                if item.operation not in READS:
                    results[name] = replace(results[name], operation=item.operation)
        elif items[0].address.id in self._definitions:
            value = self._state(items[0].address.id, values, sources)
        return Result(self.context, operation, 200, code, self._revision, value,
                      transaction=transaction, results=results)


def _parents(name):
    parts = name.split(".")
    return (".".join(parts[:index]) for index in range(1, len(parts) + 1))
