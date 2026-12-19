"""Decode the server's Config v1.2 projections into the client contract."""
from __future__ import annotations

from dataclasses import replace

from .settings_contract import (
    ADDRESS_PATTERN, LIST_ITEMS, READS, SCALARS, UNSET, Address, Definition, Facet, FieldError,
    Operation, Transaction, ValueState, ValueType, has_type, json_value, valid_revision,
)


def _require(condition):
    if not condition:
        raise ValueError("invalid_config_response")


def strings(value):
    _require(isinstance(value, list) and all(type(item) is str and item for item in value))
    return tuple(value)


def _optional_text(data, key):
    value = data.get(key)
    _require(value is None or type(value) is str)
    return value


def _flag(data, key):
    value = data.get(key, False)
    _require(type(value) is bool)
    return value


def definition(context, data):
    _require(isinstance(data, dict))
    key = data.get("id")
    _require(isinstance(key, str) and ADDRESS_PATTERN.fullmatch(key))
    kind = ValueType(data.get("type"))
    scope, read_auth = data.get("scope"), data.get("readAuth")
    write_auth = data["writeAuth"]
    declared_auth = data.get("auth")
    _require(scope in ("server", "session") and read_auth in ("session", "admin")
             and write_auth in (None, "session", "admin"))
    _require(declared_auth in (None, "session", "admin"))
    _require(context.facet != Facet.SESSION or scope == "session")
    default_facet = _flag(data, "hasServerDefault")
    policy = data.get("applyPolicy")
    _require(policy in ("live", "next_activation", "next_session", "server_restart"))
    secret, nullable, multiple = (_flag(data, name) for name in ("redacted", "nullable", "multiple"))
    selector = _optional_text(data, "selector")
    syntax = _optional_text(data, "selectorSyntax")
    pattern = _optional_text(data, "selectorPattern")
    _require(not selector or syntax and pattern)
    _require(not multiple or kind in LIST_ITEMS)
    setup_only = _flag(data, "sessionSetupOnly")
    writable = data.get("writable", True)
    server_writable = data.get("serverWritable", True)
    _require(type(writable) is bool and type(server_writable) is bool)
    _require(write_auth is None or (not secret and writable and
             (context.facet == Facet.SESSION and not setup_only or
              context.facet == Facet.SERVER and write_auth == "admin" and server_writable
              and (scope == "server" or default_facet))))
    constraints = data.get("constraints")
    _require(isinstance(constraints, dict) and json_value(constraints))
    rules = strings(data.get("rules", []))
    sources = strings(data.get("startupSources", []))
    default = UNSET if secret else data.get("defaultValue", UNSET)
    _require(default is UNSET or has_type(default, kind, nullable=nullable, constraints=constraints))
    operations = READS - {Operation.GET} if secret or selector and "[" not in key else READS
    if write_auth is not None and (not selector or "[" in key):
        operations |= {Operation.SET, Operation.RESET, Operation.DELETE}
        if multiple or kind == ValueType.STRING_MAP:
            operations |= {Operation.UPDATE, Operation.REMOVE}
        elif kind in SCALARS:
            operations |= {Operation.UPDATE}
    return Definition(Address(context, key), kind, _optional_text(data, "description") or "",
                      {} if secret else constraints, nullable, multiple, default, sources,
                      read_auth, write_auth, frozenset(operations), policy, rules, secret, pattern,
                      syntax, default_facet, scope, setup_only,
                      "wake-catalog" if key == "wakeWord.selection" else None,
                      writable=writable, declared_auth=declared_auth)


def info(context, data, revision):
    metadata = definition(context, data)
    entry_revision = data.get("settingsRevision")
    _require(valid_revision(entry_revision) and (revision is None or entry_revision == revision))
    status = _optional_text(data, "applicationStatus")
    _require(bool(status))
    if metadata.secret:
        return ValueState(metadata, entry_revision, application_status="redacted")
    requested = data.get("requestedValue", UNSET)
    effective = data.get("effectiveValue", UNSET)
    _require(all(value is UNSET or metadata.accepts(value) for value in (requested, effective)))
    return ValueState(metadata, entry_revision, requested, effective,
                      _optional_text(data, "requestedSource"), _optional_text(data, "effectiveSource"), status)


def projection(context, operation, body, revision):
    decoder = definition if operation == Operation.SCHEMA else lambda c, d: info(c, d, revision)
    _require(isinstance(body, dict))
    if isinstance(body.get("id"), str):
        return decoder(context, body)
    result = {}
    for key, data in body.items():
        entry = decoder(context, data)
        metadata = entry if operation == Operation.SCHEMA else entry.definition
        _require(key == metadata.address.id)
        result[key] = entry
    return result


def field_errors(data):
    raw = data.get("errors", [])
    _require(isinstance(raw, list))
    result = []
    for entry in raw:
        _require(isinstance(entry, dict))
        parts = (entry.get("field"), entry.get("code"), entry.get("message"))
        _require(all(type(part) is str for part in parts) and parts[0] and parts[1])
        result.append(FieldError(*parts))
    return tuple(result)


def transaction(body, revision):
    _require(isinstance(body, dict))
    accepted, code = body.get("accepted"), body.get("result")
    actual = body.get("settingsRevision")
    _require(type(accepted) is bool and isinstance(code, str) and code
             and accepted == (code in ("applied", "no_change"))
             and valid_revision(actual) and (revision is None or revision == actual))
    changed = strings(body.get("changedKeys"))
    requested, effective, policies = (body.get(key) for key in ("values", "effectiveValues", "applyPolicies"))
    _require(all(isinstance(value, dict) and json_value(value) for value in (requested, effective, policies))
             and all(type(item) is str for item in policies.values()))
    unconfirmed = strings(body.get("unconfirmed", []))
    return Transaction(accepted, code, actual, changed, field_errors(body), requested,
                       {key: value for key, value in effective.items() if key not in unconfirmed},
                       policies, _flag(body, "requiresRestart"), unconfirmed)


def typed_transaction(transaction, metadata):
    def values(items):
        result = {}
        for key, value in items.items():
            definition = metadata.get(key)
            if definition is None or definition.secret:
                continue
            _require(definition.accepts(value))
            result[key] = value
        return result

    return replace(transaction, requested=values(transaction.requested), effective=values(transaction.effective))
