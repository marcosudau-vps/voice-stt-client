"""Explicit Config operations through the existing DSW adapter action boundary."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import fields, replace

import dynamic_settings_widget as dsw
from dynamic_settings_widget import ActionResult, WriteStatus

from voice_stt_client.core.settings_contract import (
    ACTIONS, READS, UNSET, VALUE_OPERATIONS, WRITES, Address, Definition, Facet, FieldError,
    Operation, Result, SettingsContext, Transaction, ValueState, json_value, valid_revision,
)
from voice_stt_client.core.settings_integration.outcomes import message
from .base import EXTENDED, chain, change_details, status_of
from .server_values import READ_ONLY, to_protocol


def operation_meta(action, *, value=False, batch=False, mutating=True, permission=None, available=True):
    return dsw.OperationMeta(action, available=available, reason="" if available else message("admin_check_required"),
        required_params=("operations",) if batch else ("value",) if value else (),
        requires_revision=mutating, mutating=mutating, permission=permission)


def config_operations(definition, *, context_ready=True, permission=None, granted=True, undo=False):
    if not EXTENDED or definition.secret:
        return {}
    ops = definition.operations & READS
    binding = definition.address
    if context_ready and definition.type not in READ_ONLY and definition.write_auth:
        ops |= definition.operations & (WRITES - {Operation.SET, Operation.DELETE})
        if Operation.SET in definition.operations and (
                binding.context.facet != Facet.LOCAL or Operation.BATCH in definition.operations):
            ops |= {Operation.BATCH}
        if undo:
            ops |= {Operation.UNDO} | (definition.operations & {Operation.DELETE})
    return {op.value: operation_meta("binding_config", value=op in VALUE_OPERATIONS, batch=op == Operation.BATCH,
            mutating=op not in READS, permission=permission if op not in READS else None,
            available=granted or op in READS) for op in ops}


def action_outcome(code, status):
    return ActionResult(status in (WriteStatus.APPLIED, WriteStatus.PENDING), message(code),
                        **({"status": status} if EXTENDED else {}))


def bound_request(adapter, params, definition, capabilities, authority_revision, *, convert):
    """Translate a DSW revision only against the currently described binding."""
    request = action_params(params)
    key, op = request.pop("key", None), request["operation"]
    capability = capabilities.get(op)
    if capability is None or not capability.available:
        raise ValueError("unsupported_operation" if capability is None else "admin_check_required")
    supplied = request.pop("base_revision", None)
    if capability.requires_revision:
        if (not valid_revision(supplied) or supplied != adapter.revision(key)
                or not valid_revision(authority_revision)):
            raise ValueError("stale_revision")
        request["base_revision"] = authority_revision
    elif supplied is not None:
        raise ValueError("invalid_config_request")
    identifier = definition.address.id
    if op in VALUE_OPERATIONS:
        if "value" not in request:
            raise ValueError("invalid_config_request")
        request["value"] = convert(definition, request["value"]) if op in (Operation.SET, Operation.UPDATE) else request["value"]
    elif "value" in request:
        raise ValueError("invalid_config_request")
    if op == Operation.BATCH:
        entries = request.get("operations")
        anchor = entries.get(identifier) if isinstance(entries, dict) else None
        if (not isinstance(anchor, dict) or not isinstance(anchor.get("operation"), str)
                or anchor["operation"] not in WRITES - {Operation.DELETE}
                or any(not isinstance(item, dict) or item.get("scope", definition.address.context.facet)
                       != definition.address.context.facet or item.get("operation") == Operation.DELETE
                       for item in entries.values())):
            raise ValueError("invalid_batch")
    elif "operations" in request:
        raise ValueError("invalid_batch")
    elif op != Operation.UNDO:
        request["key"] = identifier
    return request


def action_params(params, *, remote=False):
    allowed = {"operation", "key", "value", "base_revision", "operations"}
    if remote:
        allowed.update(("filters", "privileged"))
    if not isinstance(params, Mapping) or params.keys() - allowed or not json_value(dict(params)):
        raise ValueError("invalid_config_request")
    request = deepcopy(dict(params))
    try:
        request["operation"] = Operation(request["operation"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("unsupported_operation") from None
    if "privileged" in request and type(request["privileged"]) is not bool:
        raise ValueError("invalid_config_request")
    if request.get("key") is not None and not isinstance(request["key"], str):
        raise ValueError("invalid_config_request")
    return request


def is_mutation(request):
    operation = request["operation"]
    if operation != Operation.BATCH:
        return operation in WRITES | ACTIONS
    entries = request.get("operations")
    return isinstance(entries, dict) and any(isinstance(item, dict) and
        isinstance(item.get("operation"), str) and item["operation"] in WRITES for item in entries.values())


def _action_data(value):
    if isinstance(value, SettingsContext):
        return {key: getattr(value, key) for key in ("facet", "origin", "generation", "session_id", "channel")}
    if isinstance(value, FieldError):
        return {"field": value.field, "code": value.code, "message": message(value.code)}
    if isinstance(value, (Address, Definition, ValueState, Transaction, Result)):
        names = {field.name for field in fields(value)}
        if isinstance(value, Definition) and (value.secret or value.read_auth == "admin"):
            names -= {"default", "constraints"}
        if isinstance(value, ValueState) and (value.definition.secret or value.definition.read_auth == "admin"):
            names -= {"requested", "effective"}
        return {name: _action_data(getattr(value, name)) for name in sorted(names)
                if getattr(value, name) is not UNSET}
    if isinstance(value, Mapping):
        return {key: _action_data(item) for key, item in value.items() if item is not UNSET}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_action_data(item) for item in value]
    return value


def _public_values(result, keys, key=None):
    allowed = keys.get(result.context.facet, ()) if isinstance(keys, Mapping) else keys
    value = result.value
    if result.operation == Operation.GET:
        if key is None and isinstance(value, Mapping):
            value = {name: item for name, item in value.items() if name in allowed}
        elif key not in allowed:
            value = UNSET
    txn = result.transaction
    if txn is not None:
        txn = replace(txn, requested={name: item for name, item in txn.requested.items() if name in allowed},
                      effective={name: item for name, item in txn.effective.items() if name in allowed})
    return replace(result, value=value, transaction=txn,
                   results={name: _public_values(item, keys, name) for name, item in result.results.items()},
                   readback=_public_values(result.readback, keys, key) if result.readback is not None else None)


def config_result(result, error=None, *, public_keys=None, key=None):
    text = message(error) if error else ""
    if result is None:
        return ActionResult(False, text or message("settings_operation_failed"))
    if not result.success and not text:
        text = message(result.code)
    data = _public_values(result, public_keys, key) if public_keys is not None else result
    return ActionResult(result.success and error is None, text, _action_data(data))


def bound_result(result, error, *, request, report, key_map, states, facet, origin):
    """Confirm mutations using the readback snapshot from the same authority and revision."""
    if result is None or not result.success or error:
        code = error or (result.code if result is not None else "settings_operation_failed")
        status = ({401: WriteStatus.DENIED, 403: WriteStatus.DENIED, 409: WriteStatus.CONFLICT,
                   422: WriteStatus.REJECTED, 504: WriteStatus.UNKNOWN}.get(result.status, status_of(code))
                  if result is not None and not error else status_of(code))
        return ActionResult(False, message(code), status=status, **change_details(
            errors=result.errors if result is not None else (), key_map=key_map))
    if not is_mutation(request):
        return ActionResult(True, data=_action_data(result), status=WriteStatus.APPLIED)
    txn = result.transaction
    if (txn is None or not txn.accepted or not valid_revision(result.revision)
            or txn.revision != result.revision or result.context.facet != facet or result.context.origin != origin):
        return action_outcome("settings_readback_unconfirmed", WriteStatus.UNKNOWN)
    keys = list(txn.changed_keys)
    if "key" in request and request["key"] not in keys:
        keys.append(request["key"])
    if request["operation"] == Operation.BATCH:
        keys.extend(key for key, spec in request["operations"].items()
                    if spec["operation"] in WRITES and key not in keys)
    reports = []
    status = WriteStatus.APPLIED
    for key in keys:
        state = states.get(key)
        current = report(key_map(key))
        if (state is None or state.definition.secret or state.definition.read_auth == "admin"
                or state.revision != result.revision or current is None or not current.available):
            status = WriteStatus.UNKNOWN
            continue
        if key in txn.unconfirmed:
            status = WriteStatus.UNKNOWN
        elif state.application_status in ("deferred", "pending") and state.requested is not UNSET:
            if status is WriteStatus.APPLIED:
                status = WriteStatus.PENDING
        elif state.application_status != "effective" or state.effective is UNSET:
            status = WriteStatus.UNKNOWN
        reports.append(current)
    if not keys:
        status = WriteStatus.UNKNOWN
    return ActionResult(status in (WriteStatus.APPLIED, WriteStatus.PENDING),
                        message("settings_readback_unconfirmed") if status is WriteStatus.UNKNOWN else "",
                        {"operation": result.operation, "revision": result.revision}, status=status,
                        **change_details(reports=reports, affected=txn.changed_keys, errors=txn.errors, key_map=key_map,
                                         report=reports[0] if reports else None))


def remote_action(adapter, facet, params, *, binding=False):
    """Direct Session/Server Config, independent of the persistent profile."""
    view = adapter.view()
    lease = adapter.lease
    if view is None or not getattr(view, "uses_config", False):
        return ActionResult(False, message("config_feature_unavailable"))

    def convert(definition, value):
        return to_protocol(definition, value, datatype=adapter.expected.get(definition.address.id))

    try:
        request = action_params(params, remote=not binding)
        bound_key = request.get("key")
        if binding:
            definition, capabilities, authority_revision = adapter.config_binding(view, bound_key)
            request = bound_request(adapter, params, definition, capabilities, authority_revision, convert=convert)
    except (ValueError, KeyError) as error:
        code = str(error) if isinstance(error, ValueError) else "unsupported_key"
        status = status_of(code) if code in ("stale_revision", "admin_check_required") else WriteStatus.REJECTED
        return action_outcome(code, status)
    privileged = request.pop("privileged", facet == Facet.SERVER and is_mutation(request))
    revision = lease.revision
    grant = adapter.grant_revision if binding and privileged else None

    def check_batch(view, request):
        if request["operation"] != Operation.BATCH:
            return
        for key, entry in request["operations"].items():
            definition, _, _ = adapter.config_binding(view, adapter.config_key(key))
            op = Operation(entry.get("operation"))
            if op not in definition.operations or op in WRITES and (
                    definition.type in READ_ONLY or definition.write_auth != ("admin" if privileged else "session")):
                raise ValueError("unsupported_operation")

    def start(completion):
        current = lease.view
        if current is None or lease.revision != revision or current.origin != view.origin or current.context != view.context:
            completion.resolve(action_outcome("apply_context_changed", WriteStatus.CONFLICT))
            return
        if binding:
            if privileged and grant != adapter.grant_revision:
                completion.resolve(action_outcome("admin_check_required", WriteStatus.DENIED))
                return
            try:
                definition_now, capabilities_now, revision_now = adapter.config_binding(current, bound_key)
                fresh = bound_request(adapter, params, definition_now, capabilities_now, revision_now, convert=convert)
                if fresh != request:
                    raise ValueError("stale_revision")
            except (ValueError, KeyError) as error:
                denied = str(error) == "admin_check_required"
                completion.resolve(action_outcome("admin_check_required" if denied else "stale_revision",
                                                  WriteStatus.DENIED if denied else WriteStatus.CONFLICT))
                return
            try:
                check_batch(current, request)
            except (ValueError, KeyError):
                completion.resolve(action_outcome("invalid_batch", WriteStatus.REJECTED))
                return

        def finish(reply):
            confirmed = reply.view
            typed = getattr(reply, "result", None) if reply.error else getattr(confirmed, "config_result", None)
            if not binding:
                # The explicit privileged port is available, but its protected
                # values must not enter the DSW action monitor or result data.
                definitions = (_public_definitions(confirmed or view) if privileged else None)
                completion.resolve(config_result(typed, reply.error, public_keys=definitions, key=request.get("key")))
                return
            if is_mutation(request) and (
                    typed is None and reply.error in ("admin_check_required", "apply_context_changed", "connection_changed")
                    or typed is not None and typed.success and (
                        typed.context.generation != view.context.generation
                        or typed.context.session_id != view.context.session_id
                        or privileged and grant != adapter.grant_revision)):
                # The lease was already asked to send the mutation. Loss of
                # context or permission here does not prove it was refused.
                completion.resolve(action_outcome("config_outcome_unknown", WriteStatus.UNKNOWN))
                return
            states = getattr(confirmed.settings, "server_states" if facet == Facet.SERVER else "states", {}) if confirmed else {}
            completion.resolve(bound_result(typed, reply.error, request=request, report=adapter.current,
                states=states, key_map=adapter.config_key, facet=facet, origin=view.origin))

        if not lease.send("config_operation", dict(request, facet=facet, privileged=privileged,
                                                   expected_context=view.context), finish):
            completion.resolve(ActionResult(False, message("lease_unavailable")))

    return chain(adapter.coordinator.submit(f"{adapter.name}.config", start), lambda result: result)


def _public_definitions(view):
    settings = getattr(view, "settings", None)
    return {
        Facet.SESSION: {key for key, state in getattr(settings, "states", {}).items()
                        if state.definition.read_auth == "session" and not state.definition.secret},
        Facet.SERVER: {key for key, definition in (getattr(view, "server_schema", None) or {}).items()
                       if isinstance(definition, Definition) and definition.read_auth == "session"
                       and not definition.secret},
    }
