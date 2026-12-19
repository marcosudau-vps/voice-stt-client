"""Config v1.2 over the existing same-origin HTTP and V2 WebSocket ports."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from . import config_projection as decode
from .settings_contract import (
    ACTIONS, ADDRESS_PATTERN, LIST_ITEMS, READS, VALUE_OPERATIONS, WRITES, UNSET,
    Address, Change, Facet, Operation, Result, SettingsContext, ValueState, ValueType,
    has_type, json_value, rejected, valid_revision,
)
from .settings_service import CONFIG_READ_FILTERS, SettingsError, WakeCatalog, read_public_connection_data
from .v2_transport import ConfigTransportError


_HTTP_WRITES = {
    Operation.SET: ("PUT", ""), Operation.UPDATE: ("PATCH", ""),
    Operation.REMOVE: ("POST", "/remove"), Operation.RESET: ("POST", "/reset"),
}
_RESERVED = {"info", "schema", "categories", "batch", "undo", "refresh"}


@dataclass(frozen=True)
class AdminGrant:
    context: SettingsContext
    timeout_minutes: int | None
    expires_at: datetime | None


@dataclass(frozen=True)
class _SessionUndo:
    context: SettingsContext
    revision: int
    keys: frozenset[str]


def _session_undo_field(definition):
    return (definition is not None and definition.read_auth == definition.write_auth == "session"
            and Operation.DELETE in definition.operations)


def _facet_metadata(context, metadata):
    return {key: item for key, item in metadata.items()
            if item.address.context.binding is context.binding and item.address.context == context}


def _key_is_valid(key):
    return (isinstance(key, str) and ADDRESS_PATTERN.fullmatch(key) is not None
            and key not in _RESERVED)


def _filters_valid(filters):
    if not isinstance(filters, dict) or filters.keys() - CONFIG_READ_FILTERS:
        return False
    return (filters.get("scope") in (None, "server", "session")
            and all(filters.get(name) in (None, "session", "admin") for name in ("auth", "writeAuth"))
            and ("prefix" not in filters or _key_is_valid(filters["prefix"]))
            and ("writable" not in filters or type(filters["writable"]) is bool))


def _credential_valid(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and all(32 < ord(c) < 127 for c in value)


def _has_credential(value, credential):
    if isinstance(value, str):
        return credential in value
    if isinstance(value, dict):
        return any(_has_credential(item, credential) for item in (*value, *value.values()))
    return isinstance(value, list) and any(_has_credential(item, credential) for item in value)


def _accepts_change(metadata, operation, value):
    if operation not in VALUE_OPERATIONS:
        return True
    if metadata.multiple:
        return metadata.accepts(value) or has_type(value, LIST_ITEMS[metadata.type],
                                                  constraints=metadata.constraints.get("items"))
    if operation == Operation.REMOVE and metadata.type == ValueType.STRING_MAP:
        return isinstance(value, str) and bool(value) or (
            isinstance(value, list) and all(isinstance(item, str) and item for item in value))
    return metadata.accepts(value)


class RemoteConfig:
    """Metadata reads and explicit revision-bound operations.

    Only the connection grant and evidence of an ordinary session's last
    undoable transaction are retained. The server still checks permissions
    and revisions afresh for every request.
    """

    def __init__(self, session, get_http):
        self._session = session
        self._get_http = get_http
        self._grant = None
        self._uncertain_binding = None
        self._auth_lock = asyncio.Lock()
        self._session_undo = None

    def context(self, facet=Facet.SERVER, *, channel=None):
        facet = Facet(facet)
        channel = channel or ("ws" if facet == Facet.SESSION else "http")
        http = self._get_http()
        if facet == Facet.SERVER and channel == "http" and getattr(http, "origin", None):
            return SettingsContext(facet, http.origin, getattr(self._session, "generation", None),
                                   channel=channel, binding=http)
        if facet in (Facet.SERVER, Facet.SESSION) and channel == "ws":
            binding = self._session.binding
            available = self._session.is_ready or (facet == Facet.SESSION and binding is not None
                and self._session.config_session_available(binding))
            if available and binding is not None and getattr(http, "origin", None):
                # The HTTP origin and the admitted socket must name the same
                # endpoint even during an automatic fallback or target switch.
                socket = urlsplit(self._session.config.url)
                socket_origin = urlunsplit(("https" if socket.scheme == "wss" else "http",
                                           socket.netloc, "", "", ""))
                if socket_origin == http.origin:
                    return SettingsContext(facet, http.origin, binding.generation, binding.session_id,
                                           channel, binding)
        return None

    def _current(self, context):
        if context is None:
            return False
        current = self.context(context.facet, channel=context.channel)
        return current is not None and context.binding is current.binding and context == current

    @property
    def grant(self):
        grant = self._grant
        if grant is not None and (not self._current(grant.context) or grant.expires_at is not None
                                  and datetime.now(timezone.utc) >= grant.expires_at):
            self._mark_grant_uncertain(grant.context)
            self._grant = grant = None
        return grant

    @staticmethod
    def capabilities(context):
        operations = READS | WRITES | {Operation.CATEGORIES, Operation.BATCH, Operation.UNDO}
        if context.channel == "ws" and "config.request" not in context.binding.accepted.payload.get("features", ()):
            return frozenset()
        return operations | {Operation.REFRESH} if context.facet == Facet.SERVER else operations

    async def authenticate(self, context, admin_key):
        return await self._auth(context, "authenticate", admin_key)

    async def logout(self, context):
        return await self._auth(context, "logout", None)

    async def _auth(self, context, op, admin_key):
        if op == "authenticate" and not _credential_valid(admin_key):
            raise ConfigTransportError("admin_key_required")
        async with self._auth_lock:
            if not self._current(context) or context.channel != "ws":
                raise ConfigTransportError("stale_config_context")
            prior = self.grant
            if op == "logout" or prior is None:
                self._mark_grant_uncertain(context)
            try:
                reply = await self._session.config_exchange(context.binding, "admin." + op, op, admin_key=admin_key)
            except asyncio.CancelledError:
                self._mark_grant_uncertain(context)
                raise
            except ConfigTransportError as exc:
                if str(exc) == "config_outcome_unknown":
                    self._mark_grant_uncertain(context)
                raise
            if not self._current(context):
                raise ConfigTransportError("stale_config_context")
            body = reply.to_mapping()
            if admin_key is not None and _has_credential(body.get("errors", []), admin_key):
                self._mark_grant_uncertain(context)
                raise ConfigTransportError("invalid_admin_response")
            errors = decode.field_errors(body)
            if errors:
                self._grant = prior if op == "authenticate" and reply.authenticated else None
                if not reply.authenticated:
                    self._uncertain_binding = None
                elif self._grant is None:
                    self._mark_grant_uncertain(context)
                raise ConfigTransportError(errors[0].code)
            if op == "logout" and reply.authenticated:
                self._mark_grant_uncertain(context)
                raise ConfigTransportError("admin_state_unconfirmed")
            self._grant = self._uncertain_binding = None
            if op == "authenticate":
                if not reply.authenticated:
                    raise ConfigTransportError("invalid_admin_response")
                self._grant = AdminGrant(context, reply.timeout_minutes, reply.expires_at)
            return self.grant

    def _mark_grant_uncertain(self, context):
        self._grant = None
        if self._current(context):
            self._uncertain_binding = context.binding

    def revoke_local(self, context):
        if self._current(context):
            self._mark_grant_uncertain(context)

    def _uncertain(self, context, key):
        return (context.channel == "ws" and key is None
                and context.binding is self._uncertain_binding)

    def connection_lost(self, binding):
        if self._grant is not None and self._grant.context.binding is binding:
            self._grant = None
        if self._uncertain_binding is binding:
            self._uncertain_binding = None
        if self._session_undo is not None and self._session_undo.context.binding is binding:
            self._session_undo = None

    async def wake_catalog(self, context):
        """Authoritative option source while Config INFO says unavailable."""
        if not self._current(context):
            raise SettingsError("stale_config_context")
        body = await read_public_connection_data(self._get_http(), "/api/v2/wake-words")
        if not self._current(context):
            raise SettingsError("stale_config_context")
        return WakeCatalog.parse(body)

    async def execute(self, context: SettingsContext, operation: Operation, key=None, *,
                      value=UNSET, base_revision=None, changes=(), admin_key=None, filters=None,
                      authorize=None, public_only=False):
        operation = Operation(operation)
        if not self._current(context):
            return rejected(context, operation, 409, "stale_config_context")
        if authorize is not None:
            authorize()
        if public_only and admin_key is not None:
            return rejected(context, operation, 403, "admin_key_not_allowed")
        if admin_key is not None and not _credential_valid(admin_key):
            return rejected(context, operation, 422, "invalid_admin_key")
        if operation not in self.capabilities(context):
            return rejected(context, operation, 422, "unsupported_operation")
        if filters is not None and (operation not in READS | {Operation.CATEGORIES} or not _filters_valid(filters)):
            return rejected(context, operation, 422, "invalid_config_filters")
        if (key is not None and (operation not in READS | WRITES or not _key_is_valid(key))
                or key is None and operation in WRITES or (value is not UNSET) != (operation in VALUE_OPERATIONS)
                or value is not UNSET and not json_value(value)):
            return rejected(context, operation, 422, "invalid_config_request")
        if operation == Operation.BATCH:
            entries = tuple(changes)
            if not self._valid_batch(context, entries):
                return rejected(context, operation, 422, "invalid_batch")
        elif changes:
            return rejected(context, operation, 422, "invalid_config_request")
        else:
            entries = (Change(Address(context, key), operation, value),) if key else ()
        # Evaluating the lifetime first marks a locally expired grant as
        # uncertain even if the peer's clock still treats it as active.
        has_grant = self._admin_available(context, admin_key)
        uncertain = self._uncertain(context, admin_key)
        if uncertain and context.facet == Facet.SERVER:
            return rejected(context, operation, 403, "admin_state_unconfirmed")
        public_only = public_only or uncertain
        writes = [entry for entry in entries if entry.operation in WRITES]
        mutating = bool(writes or operation in ACTIONS)
        if (mutating and not valid_revision(base_revision)) or (not mutating and base_revision is not None):
            return rejected(context, operation, 422, "invalid_base_revision")
        if mutating and context.facet == Facet.SERVER and (public_only or not has_grant):
            return rejected(context, operation, 403, "admin_required")

        if operation == Operation.CATEGORIES and public_only:
            schema = await self._send(context, Operation.SCHEMA, None, filters=filters, public_only=True)
            if not schema.success:
                return replace(schema, operation=operation)
            # The wire's auth filter uses declared auth, not readAuth, and
            # a category response has no per-entry permissions to project.
            prefixes = set()
            for name in schema.value:
                parts = name.split(".")
                prefixes.update(".".join(parts[:end]) for end in range(1, len(parts)))
            return replace(schema, operation=operation, value=tuple(sorted(prefixes)))

        # INFO is authoritative for concrete instances and for permissions in
        # the addressed facet. No cached schema or old key list can enable a write.
        metadata = {}
        if mutating:
            checked = await self._send(context, Operation.INFO, None, admin_key=admin_key, public_only=public_only)
            if not checked.success:
                return replace(checked, operation=operation)
            if checked.revision != base_revision:
                readback = replace(checked, value=checked.value[key]) if key in checked.value else checked
                return replace(rejected(context, operation, 409, "settings_revision_conflict",
                                        revision=checked.revision), readback=readback)
            metadata = {name: state.definition for name, state in checked.value.items()}
        for entry in writes:
            identifier = entry.address.id
            definition = metadata.get(identifier)
            if definition is None:
                # Direct INFO distinguishes protected addresses from unknown
                # ones omitted by the scoped aggregate projection.
                exact = await self._send(context, Operation.INFO, identifier,
                                         admin_key=admin_key, public_only=public_only)
                if not exact.success:
                    return replace(exact, operation=operation)
                return rejected(context, operation, 404, "unknown_config_address", identifier)
            if entry.operation not in definition.operations:
                return rejected(context, operation, 422, "unsupported_operation", identifier)
            if definition.write_auth == "admin" and (public_only or not self._admin_available(context, admin_key)):
                return rejected(context, operation, 403, "admin_required", identifier)
            if not _accepts_change(definition, entry.operation, entry.value):
                return rejected(context, operation, 422, "invalid_type", identifier)

        read_entries = [entry for entry in entries if entry.operation == Operation.GET
                        or public_only and operation == Operation.BATCH and entry.operation in READS]
        if operation == Operation.GET or read_entries:
            for entry in read_entries or (None,):
                target = entry.address.context if entry else context
                identifier = entry.address.id if entry else key
                probe = Operation.SCHEMA if entry and entry.operation == Operation.SCHEMA else Operation.INFO
                typed = await self._send(target, probe, identifier, admin_key=admin_key, filters=filters,
                                         public_only=public_only)
                if not typed.success:
                    return replace(typed, context=context, operation=operation)
                if operation == Operation.BATCH and isinstance(typed.value, dict):
                    return rejected(context, operation, 404, "unknown_config_address", identifier)
                definitions = typed.value if isinstance(typed.value, dict) else {identifier: typed.value}
                metadata.update({name: item.definition if isinstance(item, ValueState) else item
                                 for name, item in definitions.items()})

        async def send():
            if authorize is not None:
                authorize()
            return await self._send(context, operation, key, value=value, base_revision=base_revision,
                                    entries=entries, admin_key=admin_key, metadata=metadata, filters=filters,
                                    public_only=public_only)

        undo = operation == Operation.UNDO or any(entry.operation == Operation.DELETE for entry in writes)
        if context.channel == "ws" and undo:
            # Keep authenticate/logout from changing the ambient privilege
            # between the final permission check and the wire request.
            async with self._auth_lock:
                self._admin_available(context, admin_key)
                uncertain = self._uncertain(context, admin_key)
                if (public_only or uncertain) and not self._public_undo_matches(
                        context, base_revision, writes, metadata):
                    return rejected(context, operation, 403, "public_undo_scope_unconfirmed")
                result = await send()
        else:
            result = await send()
        if result.status == 409 and (mutating or operation == Operation.GET) and self._current(context):
            readback = await self._send(context, Operation.INFO, key, admin_key=admin_key, public_only=public_only)
            result = replace(result, readback=readback)
        if not self._current(context):
            return rejected(context, operation, 504 if mutating else 409,
                            "config_outcome_unknown" if mutating else "stale_config_context")
        return result

    def _public_undo_matches(self, context, revision, writes, metadata):
        receipt = self._session_undo
        metadata = _facet_metadata(context, metadata)
        return (receipt is not None and context.binding is receipt.context.binding and context == receipt.context
                and receipt.revision == revision and all(entry.address.id in receipt.keys for entry in writes)
                and all(_session_undo_field(metadata.get(key)) for key in receipt.keys))

    def public_undo_keys(self, revision, states):
        context = self.context(Facet.SESSION)
        if context is None or self._session_undo is None:
            return frozenset()
        metadata = {key: state.definition for key, state in states.items()}
        if self._public_undo_matches(context, revision, (), metadata):
            return self._session_undo.keys
        return frozenset()

    def _remember_session_undo(self, result, base_revision, entries, metadata):
        transaction = result.transaction
        context = result.context
        if (context.channel != "ws" or context.facet != Facet.SESSION
                or transaction is None or not transaction.accepted or base_revision is None):
            return
        if result.operation == Operation.UNDO or any(entry.operation == Operation.DELETE for entry in entries):
            self._session_undo = None  # successful undo consumes the server history
        elif transaction.revision > base_revision:
            # changedKeys describes the whole atomic undo, including automatic
            # changes. Retain the proof only if every changed field was public.
            keys = frozenset(transaction.changed_keys)
            self._session_undo = (_SessionUndo(context, transaction.revision, keys)
                if keys and all(_session_undo_field(metadata.get(key)) for key in keys) else None)

    def _admin_available(self, context, key):
        if key is not None:
            return True
        grant = self.grant
        return (context.channel == "ws" and grant is not None
                and context.binding is grant.context.binding)

    def _valid_batch(self, context, entries):
        if not 1 <= len(entries) <= 512:
            return False
        ids = set()
        writes = []
        for entry in entries:
            if not isinstance(entry, Change):
                return False
            address, op, value = entry.address, entry.operation, entry.value
            if (not self._current(address.context) or address.context.channel != context.channel
                    or not _key_is_valid(address.id) or address.id in ids
                    or op not in READS | WRITES or (value is not UNSET) != (op in VALUE_OPERATIONS)
                    or value is not UNSET and not json_value(value)):
                return False
            ids.add(address.id)
            if op in WRITES:
                if address.context != context:
                    return False
                writes.append(op)
        return Operation.DELETE not in writes or len(writes) == 1

    async def _send(self, context, operation, key, *, value=UNSET, base_revision=None, entries=(),
                    admin_key=None, metadata=None, filters=None, public_only=False):
        mutating = base_revision is not None
        if not self._current(context):
            return rejected(context, operation, 409, "stale_config_context")
        try:
            body = {}
            if base_revision is not None:
                body["baseSettingsRevision"] = base_revision
            if value is not UNSET:
                body["value"] = value
            if operation == Operation.BATCH:
                body["operations"] = {
                    item.address.id: dict(operation=item.operation, scope=item.address.context.facet,
                                         **({} if item.value is UNSET else {"value": item.value}))
                    for item in entries
                }
            if context.channel == "ws":
                if key is not None:
                    body["key"] = key
                if filters:
                    body["filters"] = filters
                reply = await self._session.config_exchange(context.binding, "config.request", operation,
                    target=context.facet, admin_key=admin_key, **body)
                status, raw, revision = reply.status, reply.to_mapping()["body"], reply.settingsRevision
            else:
                method, route = self._http_route(operation, key, base_revision)
                if filters:
                    route += "?" + urlencode({name: str(item).lower() if type(item) is bool else item
                                              for name, item in filters.items() if item is not None})
                http = context.binding
                response = await http.request(method, route, body=body if method not in ("GET", "DELETE")
                                              else None, admin_key=admin_key)
                status, raw, revision = response.status, response.body, response.revision
            if not self._current(context):
                return rejected(context, operation, 504 if mutating else 409,
                                "config_outcome_unknown" if mutating else "stale_config_context")
            # The pinned server redacts secrets. Reject a response echoing an
            # explicit key before it can enter any result or diagnostic model.
            if admin_key is not None and _has_credential(raw, admin_key):
                raise ValueError("invalid_config_response")
            if context.channel == "ws" and admin_key is None and status in (401, 403):
                if self._grant is not None:
                    self._mark_grant_uncertain(context)
            public_only = public_only or self._uncertain(context, admin_key)
            metadata = metadata or {}
            if public_only:
                metadata = {name: item for name, item in metadata.items() if item.read_auth == "session"}
                if operation == Operation.CATEGORIES:
                    return rejected(context, operation, 403, "admin_state_unconfirmed")
                if operation == Operation.GET and key not in metadata and isinstance(raw, dict):
                    raw = {name: item for name, item in raw.items() if name in metadata}
            result = self._result(context, operation, key, status, raw, revision, entries, metadata)
            if result.transaction is not None:
                transaction_metadata = _facet_metadata(context, metadata)
                self._remember_session_undo(result, base_revision, entries, transaction_metadata)
                if public_only:
                    result = self._public_transaction(result, transaction_metadata)
            if public_only and operation in (Operation.INFO, Operation.SCHEMA) and result.success:
                def public(item):
                    definition = item.definition if isinstance(item, ValueState) else item
                    return definition.read_auth == "session"
                if isinstance(result.value, dict):
                    result = replace(result, value={name: item for name, item in result.value.items() if public(item)})
                elif not public(result.value):
                    return rejected(context, operation, 403, "read_forbidden", key)
            if public_only and operation == Operation.BATCH:
                public_results = {}
                for name, item in result.results.items():
                    if item.success and item.operation in READS:
                        definition = metadata.get(name)
                        if item.operation == Operation.INFO and isinstance(item.value, ValueState):
                            definition = item.value.definition
                        elif item.operation == Operation.SCHEMA and item.value is not UNSET:
                            definition = item.value
                        if name not in metadata or item.value is UNSET or definition.read_auth != "session":
                            return rejected(context, operation, 403, "read_forbidden", name)
                    public_results[name] = replace(item, errors=tuple(
                        error for error in item.errors if error.field == name or error.field in metadata))
                result = replace(result, results=public_results)
            return result
        except (SettingsError, ConfigTransportError) as error:
            code = error.code if isinstance(error, SettingsError) else str(error)
            uncertain = (code in ("config_outcome_unknown", "http_outcome_unknown")
                         or isinstance(error, SettingsError) and error.status == 200)
            return rejected(context, operation, 504 if mutating and uncertain else 503,
                            "config_outcome_unknown" if mutating and uncertain else code)
        except (ValueError, KeyError, TypeError, RecursionError):
            return rejected(context, operation, 504 if mutating else 502,
                            "config_outcome_unknown" if mutating else "invalid_config_response")

    @staticmethod
    def _public_transaction(result, metadata):
        transaction = result.transaction
        # INFO at the addressed facet identifies the public fields. Global
        # diagnostics are part of the envelope, independent of any setting.
        fields = metadata.keys() | {"baseSettingsRevision", "authorization", "request", "operations", "undo"}
        errors = tuple(error for error in transaction.errors if error.field in fields)
        transaction = replace(transaction,
            changed_keys=tuple(key for key in transaction.changed_keys if key in metadata),
            errors=errors,
            apply_policies={key: item for key, item in transaction.apply_policies.items() if key in metadata},
            unconfirmed=tuple(key for key in transaction.unconfirmed if key in metadata))
        return replace(result, errors=errors, transaction=transaction)

    @staticmethod
    def _http_route(operation, key, revision):
        if operation in (Operation.CATEGORIES, Operation.BATCH, *ACTIONS):
            return ("GET" if operation == Operation.CATEGORIES else "POST"), "/config/" + operation
        path = "/config" if key is None else "/config/" + quote(key, safe="._-")
        if operation in READS:
            return "GET", path + ("" if operation == Operation.GET else "/" + operation)
        if operation == Operation.DELETE:
            return "DELETE", f"{path}?baseSettingsRevision={revision}"
        method, suffix = _HTTP_WRITES[operation]
        return method, path + suffix

    def _result(self, context, operation, key, status, body, revision, entries, metadata):
        if revision is not None and not valid_revision(revision):
            raise ValueError("invalid_config_revision")
        errors, transaction, results, value = (), None, {}, UNSET
        ok = 200 <= status < 300
        if operation == Operation.BATCH and isinstance(body, dict) and "results" in body:
            transaction = decode.transaction(body["transaction"], revision) if "transaction" in body else None
            results = self._batch_results(body, entries, metadata)
            if type(body.get("success")) is not bool or body["success"] != ok:
                raise ValueError("invalid_batch_response")
        elif operation in WRITES | ACTIONS and isinstance(body, dict) and "accepted" in body:
            transaction = decode.transaction(body, revision)
        elif not ok:
            errors = decode.field_errors(body) if isinstance(body, dict) else ()
        elif operation in (Operation.SCHEMA, Operation.INFO):
            value = decode.projection(context, operation, body, revision)
            if not isinstance(value, dict):
                address = value.address if operation == Operation.SCHEMA else value.definition.address
                if key != address.id:
                    raise ValueError("config_address_mismatch")
        elif operation == Operation.CATEGORIES:
            value = decode.strings(body)
        elif operation == Operation.GET:
            value = self._read_value(body, key, metadata)
        else:
            raise ValueError("missing_config_transaction")
        if transaction is not None:
            transaction = decode.typed_transaction(transaction, _facet_metadata(context, metadata))
            errors = transaction.errors
            revision = transaction.revision
        code = transaction.result if transaction is not None else (
            errors[0].code if errors else "ok" if ok else "config_request_failed")
        return Result(context, operation, status, code, revision, value, errors, transaction, results)

    @staticmethod
    def _read_value(body, key, metadata):
        def matches(identifier, value):
            definition = metadata.get(identifier)
            return definition is not None and Operation.GET in definition.operations and definition.accepts(value)

        valid = matches(key, body) if key in metadata else (
            isinstance(body, dict) and all(matches(name, value) for name, value in body.items()))
        if not valid:
            raise ValueError("invalid_config_value")
        return body

    def _batch_results(self, body, entries, metadata):
        raw = body["results"]
        if not isinstance(raw, dict) or set(raw) != {entry.address.id for entry in entries}:
            raise ValueError("invalid_batch_results")
        results = {}
        for entry in entries:
            key, context, operation = entry.address.id, entry.address.context, entry.operation
            item = raw[key]
            success = item["success"]
            if type(success) is not bool:
                raise ValueError("invalid_batch_results")
            errors, value = decode.field_errors(item), UNSET
            if success and "value" in item:
                value = item["value"]
                if operation in (Operation.SCHEMA, Operation.INFO):
                    value = decode.projection(context, operation, value, None)
                    address = value.address if operation == Operation.SCHEMA else value.definition.address
                    if address != entry.address:
                        raise ValueError("config_address_mismatch")
                elif operation == Operation.GET:
                    value = self._read_value(value, key, metadata)
                elif key not in metadata or not metadata[key].accepts(value):
                    raise ValueError("invalid_config_value")
            results[key] = Result(context, operation, 200 if success else 422,
                                  "ok" if success else "batch_item_failed", value=value, errors=errors,
                                  revision=value.revision if isinstance(value, ValueState) else None)
        return results
