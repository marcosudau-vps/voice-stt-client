"""Server-authoritative V2 settings, catalog and bootstrap on the core loop.

HTTP is stdlib/to_thread, TLS verified, same-origin and without redirects.
Immutable reports distinguish local wishes, requested, effective and pending.
No Qt, credential persistence, activation decisions or automatic reconnects.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from http.client import IncompleteRead
import json
import math
import re
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler

from . import protocol_v2 as p
from .command_tracker import CommandFailure, TransportLost
from .settings_contract import (
    UNSET, Address, Change, Definition, Facet, FieldError, Operation, cross_field_errors, valid_revision,
)
from .v2_profile import V2Profile, migrate_profile
from .v2_transport import V2TransportState
from .server_metadata import build_identity
from .v2_connection_diagnosis import (
    ConnectionCheck as Check, ConnectionFailure, ConnectionIssue, ConnectionSeverity as Severity, http_failure,
    classify_network_error,
)


NA_KEYS = (
    "activation.initialSpeechTimeoutMs", "activation.followupTimeoutMs",
    "activation.segmentWatchdogInitialMs", "activation.segmentWatchdogRefreshMs",
    "activation.segmentWatchdogWarningMs", "activation.closingRecoveryTimeoutMs",
    "wakeWord.sensitivity", "wakeWord.minConsecutivePredictionFrames", "wakeWord.cooldownMs",
    "wakeWord.preRollMs", "wakeWord.detectorGain",
)
UNSUPPORTED_SESSION = ("wakeWord.noiseSuppressionEnabled", "wakeWord.vadThreshold")
SUPPRESSION_KEYS = ("runtimeSuppression.manual", "runtimeSuppression.wakeWord")
SERVER_KEYS = ("wakeWord.inferenceBackend", "wakeWord.globalDisabledIds")
SESSION_KEYS = (*NA_KEYS, *UNSUPPORTED_SESSION, "wakeWord.selection", *SUPPRESSION_KEYS)
SERVER_DEFAULT_KEYS = (*NA_KEYS, *UNSUPPORTED_SESSION, *SERVER_KEYS)
WAKE_SELECTION = "wakeWord.selection"
# Public, unauthenticated candidate reads (AP-04A server probe). GET only.
PROBE_ROUTES = ("/health", "/api/v2/info")
# Admin-guarded engine/model routes; see core/model_admin.py for the contract.
MODEL_ROUTE_METHODS = {"/api/models": ("GET",), "/api/models/active": ("GET", "PUT"),
                       "/api/models/lifecycle": ("GET", "PUT"), "/api/models/load": ("POST",),
                       "/api/models/unload": ("POST",)}
_CONFIG_HTTP_PATH = re.compile(
    r"/config(?:/[a-zA-Z0-9_.]+(?:%5B[a-zA-Z0-9._:%-]+%5D)?(?:/(?:info|schema|remove|reset))?)?\Z"
)
CONFIG_READ_FILTERS = frozenset({"prefix", "scope", "auth", "writeAuth", "writable"})


def _config_route(method, path):
    uri, _, query = path.partition("?")
    if not _CONFIG_HTTP_PATH.fullmatch(uri) or method not in ("GET", "PUT", "PATCH", "POST", "DELETE"):
        return False
    if method == "DELETE":
        return re.fullmatch(r"baseSettingsRevision=[0-9]{1,20}", query) is not None
    if not query:
        return True
    try:
        filters = parse_qsl(query, strict_parsing=True, max_num_fields=len(CONFIG_READ_FILTERS))
    except ValueError:
        return False
    return method == "GET" and all(key in CONFIG_READ_FILTERS for key, _ in filters)


class SettingsError(ValueError):
    """Safe machine-readable failure; never includes URL/body/key/exception."""

    def __init__(self, code, *, status=None, issue=None, result=None, errors=()):
        self.code, self.status, self.issue = code, status, issue
        self.result = result
        self.errors = result.errors if result is not None else tuple(errors)
        super().__init__(code)


def _int(value):
    return type(value) is int and value >= 0


def _identity(value, *, route=None):
    version = value.get("protocolVersion") if isinstance(value, dict) else None
    if not p.valid_protocol_version(version):
        raise SettingsError("invalid_http_protocol", issue=ConnectionIssue(
            Check.METADATA, "invalid_metadata", route=route, detail="invalid_http_protocol"))
    if version != p.PROTOCOL_VERSION:
        identity = build_identity(value.get("serverVersion"), value.get("serverCommit"), protocol=version)
        raise SettingsError("protocol_incompatible", issue=ConnectionIssue(
            Check.METADATA, "protocol_incompatible", route=route, server=identity, server_protocols=(version,)))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: object = field(repr=False)
    revision: int | None = None


class SettingsHTTP:
    """One bounded blocking worker at a time, including after owner timeout.

    Timeout/cancellation cannot cancel a native urllib call. Its task is kept,
    so repeated requests cannot accumulate workers or blindly retry PATCHes.
    """

    def __init__(self, websocket_url: str, *, timeout=5, max_bytes=1024 * 1024):
        try:
            parts = urlsplit(websocket_url)
            if (parts.scheme not in ("ws", "wss") or not parts.hostname or parts.path != p.WEBSOCKET_PATH
                    or any(c in websocket_url for c in "?#@\\")
                    or any(ord(c) <= 32 or ord(c) == 127 for c in websocket_url)):
                raise ValueError
            port = parts.port
            if port == 0:
                raise ValueError
        except (TypeError, ValueError):
            raise SettingsError("invalid_http_origin") from None
        # Plain HTTP is only for an explicit loopback harness/local server.
        if parts.scheme == "ws" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise SettingsError("tls_required")
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or timeout <= 0:
            raise SettingsError("invalid_http_timeout")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 4 * 1024 * 1024:
            raise SettingsError("invalid_http_limit")
        self.origin = urlunsplit(("https" if parts.scheme == "wss" else "http", parts.netloc, "", "", ""))
        self.timeout, self.max_bytes = timeout, max_bytes
        self._lock = asyncio.Lock()
        self._worker = None

    async def request(self, method, path, *, body=None, admin_key=None, timeout=None):
        if path in MODEL_ROUTE_METHODS:
            # Admin-only model routes (AP-FINAL-DELIVERY, verified server contract).
            if method not in MODEL_ROUTE_METHODS[path] or not admin_key:
                raise SettingsError("unsupported_http_route")
        elif not _config_route(method, path) and (method not in ("GET", "PATCH", "POST") or path not in (
                "/api/v2/settings/schema", "/api/v2/settings/server", "/api/v2/wake-words", "/api/v2/wake-words/refresh",
                *PROBE_ROUTES) or path in PROBE_ROUTES and (method != "GET" or admin_key is not None)):
            raise SettingsError("unsupported_http_route")
        if timeout is not None and (type(timeout) not in (float, int) or not math.isfinite(timeout)
                                    or not self.timeout <= timeout <= 170 or path not in MODEL_ROUTE_METHODS):
            raise SettingsError("invalid_http_timeout")
        limit = self.timeout if timeout is None else timeout
        async with self._lock:
            if self._worker is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self._worker), self.timeout)
                except TimeoutError:
                    raise SettingsError("http_worker_busy") from None
                except (SettingsError, OSError):
                    pass
                self._worker = None
            self._worker = asyncio.create_task(asyncio.to_thread(self._request, method, path, body, admin_key, limit))
            try:
                return await asyncio.wait_for(asyncio.shield(self._worker), limit)
            except TimeoutError:
                raise SettingsError("http_outcome_unknown" if method != "GET" else "http_timeout") from None
            finally:
                if self._worker.done():
                    self._worker = None

    def _request(self, method, path, body, admin_key, timeout=None):
        headers = {"Accept": "application/json"}
        if admin_key is not None:
            headers["X-VoiceSTT-Admin-Key"] = admin_key
        data = None if body is None else json.dumps(body, allow_nan=False).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            opener = build_opener(_NoRedirect(), HTTPSHandler(context=ssl.create_default_context()))
            request = Request(self.origin + path, data=data, headers=headers, method=method)
            try:
                response = opener.open(request, timeout=self.timeout if timeout is None else timeout)
            except HTTPError as error:
                response = error
            with response:
                status = response.code
                if 300 <= status < 400:
                    raise SettingsError("http_redirect_forbidden", status=status)
                config = _config_route(method, path)
                # Error documents may be HTML, empty, or truncated by a proxy.
                # Status is authoritative; never require a success schema here.
                # In particular a failed PATCH is returned once, never retried.
                if status != 200 and not config:
                    return HttpResponse(status, {})
                content = response.read(self.max_bytes + 1)
                if len(content) > self.max_bytes:
                    raise SettingsError("http_response_too_large", status=status)
                try:
                    result = json.loads(content)
                except (ValueError, UnicodeError):
                    if status >= 400 and config:
                        return HttpResponse(status, {})
                    raise SettingsError("invalid_http_json", status=status) from None
                if config:
                    revision = response.headers.get("X-Settings-Revision")
                    if revision is not None and (not revision.isascii() or not revision.isdecimal()
                                                 or len(revision) > 20):
                        raise SettingsError("invalid_config_revision", status=status)
                    return HttpResponse(status, result, int(revision) if revision is not None else None)
                if not isinstance(result, dict):
                    raise SettingsError("invalid_http_shape", status=status)
                return HttpResponse(status, result)
        except SettingsError:
            raise
        except (URLError, OSError, ValueError, IncompleteRead) as error:
            cause = error.reason if isinstance(error, URLError) else error
            # AP-FINAL-CONNECTION-R03: keep the stable code, carry the class.
            network = classify_network_error(error) if isinstance(error, (URLError, OSError)) else "network_lost"
            issue = ConnectionIssue(Check.METADATA, network, Severity.ERROR
                                    if network == "tls_verification_failed" else Severity.TEMPORARY)
            if isinstance(cause, ssl.SSLCertVerificationError):
                raise SettingsError("http_tls_verification_failed", issue=issue) from None
            if method == "GET" and isinstance(cause, TimeoutError):
                raise SettingsError("http_timeout", issue=issue) from None
            raise SettingsError("http_outcome_unknown" if method != "GET" else "http_unavailable",
                                issue=issue) from None


@dataclass(frozen=True)
class _InvalidSettingsOrigin:
    code: str
    origin: None = None

    async def request(self, *args, **kwargs):
        raise SettingsError(self.code)


_READ_FAILURES = {
    "http_unavailable": ("network_lost", Severity.TEMPORARY),
    "http_timeout": ("connection_timeout", Severity.TEMPORARY),
    "http_worker_busy": ("connection_timeout", Severity.TEMPORARY),
    "http_tls_verification_failed": ("tls_verification_failed", Severity.ERROR),
    "http_redirect_forbidden": ("redirect_forbidden", Severity.ERROR),
    "invalid_http_json": ("invalid_metadata", Severity.ERROR),
    "invalid_http_shape": ("invalid_metadata", Severity.ERROR),
    "http_response_too_large": ("invalid_metadata", Severity.ERROR),
}


async def read_public_connection_data(http, path, *, optional=False):
    """Shared GET classification for preflight and the candidate probe."""
    try:
        response = await http.request("GET", path)
    except TimeoutError:
        raise ConnectionFailure(ConnectionIssue(Check.METADATA, "connection_timeout", Severity.TEMPORARY,
                                                route=path)) from None
    except OSError as error:
        code = classify_network_error(error)
        raise ConnectionFailure(ConnectionIssue(Check.METADATA, code, Severity.ERROR if code ==
                                                "tls_verification_failed" else Severity.TEMPORARY,
                                                route=path)) from None
    except SettingsError as error:
        code, severity = _READ_FAILURES.get(error.code, ("invalid_metadata", Severity.ERROR))
        detail = error.code if error.code in _READ_FAILURES else None
        if (error.issue is not None and error.code in ("http_unavailable", "http_timeout")
                and error.issue.code not in ("network_lost",)):
            # Same severity class, finer cause (DNS, refused, unreachable ...).
            code = error.issue.code
        status = error.status
        raise ConnectionFailure(ConnectionIssue(Check.METADATA, code, severity,
            http_status=status if type(status) is int and 100 <= status <= 599 else None,
            route=path, detail=detail)) from None
    if optional and response.status in (404, 405):
        return None
    if response.status != 200:
        raise http_failure(Check.METADATA, response.status, route=path)
    if not isinstance(response.body, dict):
        raise ConnectionFailure(ConnectionIssue(Check.METADATA, "invalid_metadata", route=path,
                                                detail="invalid_http_shape"))
    return response.body


@dataclass(frozen=True)
class Setting:
    key: str
    scope: str
    auth: str
    type: str
    constraints: Mapping
    default_value: object
    apply_policy: p.ApplyPolicy
    description: str = ""

    @classmethod
    def parse(cls, entry):
        try:
            if (not isinstance(entry, dict) or entry["scope"] not in ("session", "server", "client_local")
                    or entry["auth"] not in ("session", "admin") or entry["type"] not in ("int", "float", "bool", "string", "string_list")
                    or not isinstance(entry["key"], str) or not isinstance(entry["constraints"], dict)):
                raise ValueError
            return cls(entry["key"], entry["scope"], entry["auth"], entry["type"], p._freeze(entry["constraints"]),
                       p._freeze(entry["defaultValue"]), p.ApplyPolicy(entry["applyPolicy"]), entry.get("description", ""))
        except (KeyError, ValueError, TypeError):
            raise SettingsError("invalid_schema_entry") from None

    def validate(self, value):
        valid = {
            "int": type(value) is int,
            "float": type(value) in (int, float) and math.isfinite(value),
            "bool": type(value) is bool,
            "string": isinstance(value, str),
            "string_list": isinstance(value, list) and all(isinstance(x, str) for x in value),
        }[self.type]
        if not valid:
            raise SettingsError("invalid_type")
        c = self.constraints
        if self.type in ("int", "float") and ("min" in c and value < c["min"] or "max" in c and value > c["max"]):
            raise SettingsError("out_of_range")
        allowed = c.get("allowedValues", c.get("allowed"))
        if allowed is not None and value not in allowed:
            raise SettingsError("value_not_allowed")
        if self.type == "string_list" and len(value) < c.get("minItems", 0):
            raise SettingsError("too_few_items")


@dataclass(frozen=True)
class WakeCatalog:
    revision: int
    entries: Mapping

    @classmethod
    def parse(cls, body):
        _identity(body)
        revision = body.get("catalogRevision")
        if not _int(revision) or not isinstance(body.get("wakeWords"), list):
            raise SettingsError("invalid_catalog")
        entries = {}
        for entry in body["wakeWords"]:
            if (not isinstance(entry, dict) or not all(isinstance(entry.get(k), str) and entry[k] for k in ("id", "displayName", "artifactVersion"))
                    or entry.get("catalogRevision") != revision or type(entry.get("available")) is not bool
                    or not isinstance(entry.get("aliases"), list) or not all(isinstance(x, str) for x in entry["aliases"])
                    or not isinstance(entry.get("backends"), dict) or set(entry["backends"]) != {"onnx", "tflite"}
                    or entry["id"] in entries):
                raise SettingsError("invalid_catalog_entry")
            if not entry["available"] and not isinstance(entry.get("unavailableReason"), str):
                raise SettingsError("invalid_catalog_reason")
            for backend in entry["backends"].values():
                if not isinstance(backend, dict) or type(backend.get("available")) is not bool:
                    raise SettingsError("invalid_catalog_backend")
                if not backend["available"] and not isinstance(backend.get("unavailableReason"), str):
                    raise SettingsError("invalid_catalog_backend_reason")
            # Publish documented fields only; no server-internal artifact paths.
            entries[entry["id"]] = {key: deepcopy(entry[key]) for key in (
                "id", "displayName", "aliases", "artifactVersion", "available", "catalogRevision", "backends", "unavailableReason") if key in entry}
            entries[entry["id"]]["backends"] = {name: {key: value[key] for key in ("available", "unavailableReason") if key in value}
                                                   for name, value in entry["backends"].items()}
        return cls(revision, p._freeze(entries))

    def resolve(self, words):
        if not isinstance(words, (list, tuple)):
            raise SettingsError("invalid_wake_selection")
        resolved = []
        for word in words:
            if not isinstance(word, str) or not word.strip():
                raise SettingsError("invalid_wake_selection")
            normalized = word.strip().casefold()
            # Exact canonical IDs take precedence over display/alias collisions.
            hits = [word.strip()] if word.strip() in self.entries else [key for key, entry in self.entries.items()
                if normalized in {x.strip().casefold() for x in (key, entry["displayName"], *entry["aliases"])}]
            if len(hits) != 1:
                raise SettingsError("wake_selection_ambiguous_or_unknown")
            if hits[0] not in resolved:
                resolved.append(hits[0])
        return tuple(resolved)

    def validate_selection(self, ids, *, backend="auto", required=False):
        if backend not in ("auto", "onnx", "tflite"):
            raise SettingsError("invalid_wake_backend")
        if not isinstance(ids, (list, tuple)) or required and not ids:
            raise SettingsError("wake_selection_required")
        common = {"onnx", "tflite"} if backend == "auto" else {backend}
        for key in ids:
            if not isinstance(key, str) or key not in self.entries:
                raise SettingsError("wake_selection_not_canonical")
            entry = self.entries[key]
            if not entry["available"]:
                raise SettingsError("wake_selection_unavailable")
            common &= {name for name, value in entry["backends"].items() if value["available"]}
        if ids and not common:
            raise SettingsError("wake_selection_no_common_backend")
        return tuple(dict.fromkeys(ids))


def validate_wake_preference(catalog, ids, enabled, server_values):
    if not enabled:
        return ()
    if catalog is None:
        raise SettingsError("catalog_unavailable")
    values = server_values.get(WAKE_SELECTION, ()) if ids is None else ids
    resolved = catalog.resolve(values)
    if set(resolved).intersection(server_values.get("wakeWord.globalDisabledIds", ())):
        raise SettingsError("wake_selection_unavailable")
    return catalog.validate_selection(
        resolved, backend=server_values.get("wakeWord.inferenceBackend", "auto"), required=True)


def session_preference(definition, key):
    if not isinstance(definition, Definition):
        return definition is not None and key in NA_KEYS
    # The selection has its own existing profile slot. The runtime alone
    # controls trigger suppression, even if a future server exposes it.
    return (key not in (*SUPPRESSION_KEYS, WAKE_SELECTION) and definition.declared_scope == "session"
            and definition.writable and not definition.secret
            and (not definition.selector_pattern or "[" in key)
            and (definition.declared_auth == "session" or definition.write_auth == "session")
            and (definition.setup_only or definition.apply_policy in ("live", "next_activation")))


def profile_value_error(definition, value):
    if isinstance(definition, Definition):
        # Config 1.2 omits the recorder's non-empty string rule from the schema.
        # Reject it before persisting a wish that the next Hello cannot admit.
        if definition.address.id == "recorder.language" and value == "":
            return "invalid_value"
        return definition.validation_error(value)
    try:
        definition.validate(value)
    except SettingsError as error:
        return error.code
    return None


def profile_reconnect_required(old, candidate, active, schema, states, *, uses_config, fields=None):
    if (candidate.manual, candidate.wake_word) != active[:2]:
        return True
    if not uses_config:
        return candidate.wake_word and tuple(candidate.wake_word_ids or ()) != active[2]
    for key, definition in schema.items():
        if not isinstance(definition, Definition) or not definition.setup_only:
            continue
        previous = old.desired_settings.get(key, UNSET)
        desired = candidate.desired_settings.get(key, UNSET)
        state = states.get(key)
        if desired != previous or fields is not None and ("desired", key) in fields and state is not None and (
                state.requested_source == "session_override" if desired is UNSET else state.effective != desired):
            return True
    return candidate.wake_word and candidate.wake_word_ids != old.wake_word_ids and (
        schema.get(WAKE_SELECTION) is None or schema[WAKE_SELECTION].apply_policy == "next_session")


def _result_error(result, fallback="config_request_failed"):
    code = "settings_revision_conflict" if result.status == 409 and result.readback is not None else result.code
    return SettingsError(code if code != "ok" else fallback, status=result.status, result=result)


def _values(states, name):
    return {key: deepcopy(value) for key, state in states.items()
            if (value := getattr(state, name)) is not UNSET}


def _legacy_projection(body, keys):
    """Keep the original profile UI bound to the fields it actually owns."""
    entries = body.get("settings") if isinstance(body, dict) else None
    if not isinstance(entries, list):
        return body
    return {**body, "settings": [entry for entry in entries if not isinstance(entry, dict)
                                or not isinstance(entry.get("key"), str) or entry["key"] in keys]}


def _parse_server(body):
    try:
        parsed = p.decode_server_settings(_legacy_projection(body, SERVER_DEFAULT_KEYS))
        body = p._thaw(parsed.payload)
    except p.ProtocolError:
        raise SettingsError("invalid_server_settings")
    requested, effective = {}, {}
    try:
        for entry in body["settings"]:
            key = entry["key"]
            if key in requested:
                raise ValueError
            requested[key], effective[key] = entry["requestedValue"], entry["effectiveValue"]
    except (KeyError, TypeError, ValueError):
        raise SettingsError("invalid_server_values") from None
    if not set(SERVER_DEFAULT_KEYS).issubset(requested):
        raise SettingsError("incomplete_server_defaults")
    return body["settingsRevision"], requested, effective


def parse_metadata(schema, server, catalog, *, target_revision=0):
    """Pure validation of one origin's schema/server/catalog bodies.

    Shared by the live settings service and the isolated candidate probe, so
    both apply exactly the same contract. Returns (definitions, revision,
    requested, effective, WakeCatalog); raises SettingsError otherwise.
    """
    _identity(schema, route="/api/v2/settings/schema")
    _identity(server, route="/api/v2/settings/server")
    _identity(catalog, route="/api/v2/wake-words")
    try:
        schema = p._thaw(p.decode_settings_schema(_legacy_projection(schema, (*SESSION_KEYS, *SERVER_KEYS))).payload)
    except p.ProtocolError:
        raise SettingsError("invalid_schema") from None
    parsed = [Setting.parse(x) for x in schema["settings"]]
    definitions = {x.key: x for x in parsed}
    if len(definitions) != len(parsed) or not set((*SESSION_KEYS, *SERVER_KEYS)).issubset(definitions):
        raise SettingsError("incomplete_schema")
    revision, requested, effective = _parse_server(server)
    if (schema.get("serverCommit"), schema.get("serverVersion")) != (server.get("serverCommit"), server.get("serverVersion")):
        raise SettingsError("server_identity_changed")
    parsed_catalog = WakeCatalog.parse(catalog)
    if parsed_catalog.revision < target_revision:
        raise SettingsError("stale_catalog_response")
    return definitions, revision, requested, effective, parsed_catalog


async def read_connection_metadata(http, *, include_info=False, target_revision=0, config=None):
    info = await read_public_connection_data(http, "/api/v2/info", optional=True) if include_info else None
    try:
        if info is not None:
            _identity(info, route="/api/v2/info")
        # Older V2 servers keep their original protocol behind a route
        # capability check. A broken or inaccessible Config endpoint is not
        # evidence of a legacy server.
        if config is None:
            from .remote_config import RemoteConfig
            config = RemoteConfig(None, lambda: http)
        context = config.context()
        if context is not None:
            result = await config.execute(context, Operation.INFO)
            if result.success:
                definitions = await config.execute(context, Operation.SCHEMA)
                if not definitions.success:
                    raise _result_error(definitions)
                requested = _values(result.value, "requested")
                effective = _values(result.value, "effective")
                identity = {"serverVersion": effective.get("identity.serverVersion"),
                            "serverCommit": effective.get("identity.serverCommit")}
                if not all(isinstance(value, str) and value for value in identity.values()):
                    raise SettingsError("invalid_config_identity")
                if info is not None and any(info.get(key) != value for key, value in identity.items()):
                    raise SettingsError("server_identity_changed")
                catalog = await config.wake_catalog(context)
                if catalog.revision < target_revision:
                    raise SettingsError("stale_catalog_response")
                return info, identity, (definitions.value, result.revision, requested, effective, catalog, result.value)
            if result.status not in (404, 405):
                raise _result_error(result)
        schema = await read_public_connection_data(http, "/api/v2/settings/schema")
        _identity(schema, route="/api/v2/settings/schema")
        if (not isinstance(schema.get("serverVersion"), str) or not isinstance(schema.get("serverCommit"), str)
                or not schema["serverCommit"]):
            raise SettingsError("invalid_schema")
        if info is not None and any(info.get(key) != schema.get(key) for key in ("serverVersion", "serverCommit")):
            raise SettingsError("server_identity_changed", issue=ConnectionIssue(
                Check.METADATA, "server_identity_changed", route="/api/v2/info"))
        server = await read_public_connection_data(http, "/api/v2/settings/server")
        catalog = await read_public_connection_data(http, "/api/v2/wake-words")
        metadata = parse_metadata(schema, server, catalog, target_revision=target_revision)
    except SettingsError as error:
        raise ConnectionFailure(error.issue or ConnectionIssue(
            Check.METADATA, "invalid_metadata", detail=error.code)) from None
    return info, schema, (*metadata, {})


@dataclass(frozen=True)
class SettingsReport:
    generation: int
    session_id: str | None
    session_revision: int | None
    server_revision: int | None
    desired: Mapping
    requested: Mapping
    effective: Mapping
    pending: Mapping
    unsupported: Mapping
    catalog_revision: int | None
    catalog_stale: bool
    states: Mapping = field(default_factory=dict)
    server_states: Mapping = field(default_factory=dict)
    last_result: object = None


@dataclass(frozen=True)
class ProfileApplyIntent:
    """Immutable explicit revisions and schema defaults captured for one attempt.

    The settings service does not own profile persistence; the runtime supplies
    the intent synchronously at the point where the wire request is formed.
    """
    wishes: tuple
    defaults: Mapping
    reset_values: Mapping
    url: str | None = None


@dataclass(frozen=True)
class SessionApplyRecord:
    """Verified outcome of one session apply (AP-FINAL-CONNECTION-R04, RR-001).

    Captured synchronously at verification, before any further await, so a
    later profile mutation cannot leak into it. ``confirmed`` holds the
    authoritative requested values of the fields this apply sent and the
    server verified; ``requested`` the full authoritative requested map for
    same-value checks. ``no_change`` marks the authoritative no-op path.
    Consumed exactly once via ``take_last_apply`` (lease path) or returned
    by ``bootstrap`` (bootstrap path); a failed apply leaves no record.
    """
    generation: int
    session_id: str | None
    url: str | None
    settings_revision: int | None
    base_revision: int | None
    confirmed: Mapping
    requested: Mapping
    changes: tuple
    no_change: bool
    profile_intent: ProfileApplyIntent | None = None
    configured_trigger: Mapping | None = None
    wake_selection: tuple = ()
    verified_resets: frozenset = frozenset()
    uses_config: bool = False


class SettingsService:
    """Attach once before run, then supply bootstrap to V2MediaConnection.

    prepare loads schema/server/catalog before each Hello and resolves migrated
    aliases. Availability events mark the catalog stale immediately and schedule
    a guarded refresh. Every post-await publication checks binding/generation.
    Config-capable endpoints use typed server defaults and session INFO.
    Older V2 endpoints retain the original Settings/command protocol.
    """

    def __init__(self, session, profile: V2Profile, *, http=None, snapshot_timeout=5):
        if session.binding is not None or session.prepare is not None:
            raise RuntimeError("attach settings before transport run")
        if type(snapshot_timeout) not in (float, int) or not math.isfinite(snapshot_timeout) or snapshot_timeout <= 0:
            raise SettingsError("invalid_snapshot_timeout")
        self.session, self.profile = session, profile
        # AP-FINAL-CONNECTION-R03: provenance of the session part (server
        # profile, server defaults, temporary wish or explicit user change).
        self.profile_origin = None
        if http is None:
            try:
                http = SettingsHTTP(session.config.url)
            except SettingsError as error:
                http = _InvalidSettingsOrigin(error.code)
        self.http = http
        from .remote_config import RemoteConfig
        self.config = RemoteConfig(session, lambda: self.http)
        self.snapshot_timeout = snapshot_timeout
        self.schema = {}
        self.uses_config = False
        self.server_schema = {}
        self.server_states = {}
        self.session_states = {}
        self._session_info_revision = None
        self._prepared = None
        self.last_config_result = None
        self.server_revision = None
        self._server_values_scope = None
        self._admission_identity = None
        self.server_requested, self.server_effective = {}, {}
        self.catalog = None
        self.catalog_stale = True
        self._catalog_scope = None
        self._catalog_target_revision = 0
        self._snapshot = None
        self._snapshot_serial = 0
        self._changed = asyncio.Event()
        self._session_lock, self._metadata_lock, self._server_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        self._session_info_lock = asyncio.Lock()
        self._refresh_task = None
        self._session_refresh_task = None
        self._refresh_requested = False
        self.last_metadata_error = None
        self._last_apply = None
        self.capture_profile_intent = None
        self.on_report = None
        from .model_admin import ModelAdminService
        self.models = ModelAdminService(self)
        old_accepted, old_message, old_lost = session.on_accepted, session.on_message, session.on_lost

        def accepted(binding):
            self._snapshot = binding.accepted.snapshot
            self._snapshot_serial += 1
            self._changed.set()
            if old_accepted:
                old_accepted(binding)
            self._publish()

        def message(binding, value):
            if binding is not session.binding:
                return
            if isinstance(value, p.Snapshot):
                if self._snapshot is None or (value.stateVersion >= self._snapshot.stateVersion
                        and value.settingsRevision >= self._snapshot.settingsRevision):
                    previous = self._snapshot
                    self._snapshot = value
                    self._snapshot_serial += 1
                    self._changed.set()
                    self._publish()
                    if (self.uses_config and session.is_ready
                            and (self._session_info_revision is None
                                 or value.settingsRevision > self._session_info_revision
                                 or previous is not None and value.payload["effectiveSettings"]
                                     != previous.payload["effectiveSettings"])):
                        self._schedule_session_refresh(binding)
                    if self.uses_config:
                        self._observe_catalog_revision(binding, value.payload["wakeWordCapabilities"]["catalogRevision"])
            elif isinstance(value, p.Event) and value.type == p.EventType.WAKE_AVAILABILITY:
                self._observe_catalog_revision(binding, value.payload["catalogRevision"], force=not self.uses_config)
            elif isinstance(value, p.Event) and value.type in (
                    p.EventType.SETTINGS_CHANGED, p.EventType.INPUT_CLOSED, p.EventType.ACTIVATION_STARTED):
                # Requested/effective maps are complete only in a snapshot.
                # Re-read after input closes, including automatic timeout closes.
                if not self.uses_config or (session.is_ready and (
                        value.type != p.EventType.SETTINGS_CHANGED or self._session_info_revision is None
                        or value.payload["settingsRevision"] >= self._session_info_revision)):
                    self._schedule_session_refresh(binding)
            if old_message:
                old_message(binding, value)

        def lost(binding):
            self.config.connection_lost(binding)
            self._snapshot = None
            self.session_states = {}
            self._session_info_revision = None
            self.schema = dict(self.server_schema)
            self.last_config_result = None
            self._refresh_requested = False
            self._catalog_target_revision = 0
            self._changed.set()
            if self._refresh_task:
                self._refresh_task.cancel()
            if self._session_refresh_task:
                self._session_refresh_task.cancel()
            if old_lost:
                old_lost(binding)
            self._publish()

        session.on_accepted, session.on_message, session.on_lost = accepted, message, lost
        session.prepare = self.prepare
        session.validate_admission = self.validate_admission

    def validate_admission(self, hello):
        expected = self._admission_identity
        supplied = tuple(hello.payload.get(key) for key in ("serverVersion", "serverCommit"))
        if expected != (self.session.generation, supplied):
            raise ConnectionFailure(ConnectionIssue(Check.HELLO, "server_identity_changed",
                server=build_identity(*supplied, protocol=p.PROTOCOL_VERSION)))
        if self.uses_config != ("config.request" in hello.payload.get("features", ())):
            raise ConnectionFailure(ConnectionIssue(Check.HELLO, "config_capability_mismatch"))

    def _guard(self, generation, binding=None):
        if self.session.generation != generation or binding is not None and self.session.binding is not binding:
            raise TransportLost("stale settings response")

    async def _get(self, path):
        response = await self.http.request("GET", path)
        if response.status != 200:
            raise SettingsError("http_read_failed", status=response.status)
        return response.body

    async def load_metadata(self, *, binding=None, preflight=False):
        generation = self.session.generation
        if not preflight and binding is None:
            binding = self.session.binding
        async with self._metadata_lock:
            self._guard(generation, binding)
            if preflight or self.uses_config or self._admission_identity is None:
                _, schema, metadata = await read_connection_metadata(self.http, include_info=True,
                    target_revision=self._catalog_target_revision, config=self.config)
            else:
                schema = await self._get("/api/v2/settings/schema")
                server = await self._get("/api/v2/settings/server")
                catalog = await self._get("/api/v2/wake-words")
                metadata = (*parse_metadata(schema, server, catalog, target_revision=self._catalog_target_revision), {})
            self._guard(generation, binding)
            identity = (schema["serverVersion"], schema["serverCommit"])
            if preflight:
                self._admission_identity = (generation, identity)
            elif binding is not None and self._admission_identity != (generation, identity):
                raise SettingsError("server_identity_changed")
            definitions, revision, requested, effective, parsed_catalog, states = metadata
            uses_config = any(isinstance(definition, Definition) for definition in definitions.values())
            if not preflight and binding is not None and uses_config != self.uses_config:
                raise SettingsError("config_capability_mismatch")
            self.uses_config = uses_config
            self.server_schema = definitions
            self.schema = {**definitions, **{key: state.definition for key, state in self.session_states.items()}}
            self._adopt_server_values(generation, revision, requested, effective, states=states)
            # Revisions can repeat on reconnect, including after a server restart.
            scope = (self.session.config.url, generation, schema.get('serverCommit'))
            if self._catalog_scope != scope or self.catalog.revision != parsed_catalog.revision:
                self.catalog = parsed_catalog
            self._catalog_scope = scope
            self.catalog_stale = False
            self.last_metadata_error = None
            self._publish()

    @property
    def admission_defaults(self):
        return self.server_effective if self.uses_config else self.server_requested

    def current_catalog(self, binding):
        """Read the shared immutable catalog for the admitted server build."""
        scope = (self.session.config.url, binding.generation, binding.accepted.payload.get('serverCommit'))
        if binding is self.session.binding and not self.catalog_stale and self._catalog_scope == scope:
            return self.catalog
        return None

    @staticmethod
    def _parse_server(body):
        return _parse_server(body)

    def _observe_catalog_revision(self, binding, revision, *, force=False):
        if not force and revision <= max(self._catalog_target_revision, self.catalog.revision if self.catalog else -1):
            return
        self._catalog_target_revision = max(self._catalog_target_revision, revision)
        self.catalog_stale = True
        self._publish()
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_after_availability(binding))

    async def _refresh_after_availability(self, binding):
        try:
            for attempt in range(2):
                try:
                    await self.load_metadata(binding=binding)
                    return
                except SettingsError as error:
                    if error.code != "stale_catalog_response" or attempt:
                        raise
        except (SettingsError, TransportLost, ConnectionFailure):
            if self.session.binding is binding:
                self.last_metadata_error = "catalog_refresh_failed"
                self.catalog_stale = True
                self._publish()

    def _schedule_session_refresh(self, binding):
        self._refresh_requested = True
        if self._session_refresh_task is None or self._session_refresh_task.done():
            self._session_refresh_task = asyncio.create_task(self._refresh_after_event(binding))

    async def _refresh_after_event(self, binding):
        try:
            while self._refresh_requested:
                self._refresh_requested = False
                if self.uses_config:
                    await self._refresh_config_session(binding)
                else:
                    await self.refresh_session(binding)
        except (SettingsError, CommandFailure, TimeoutError, OSError):
            if self.session.binding is binding:
                self.last_metadata_error = "session_read_required"
        finally:
            if self._session_refresh_task is asyncio.current_task():
                self._session_refresh_task = None

    async def prepare(self, session):
        if isinstance(self.http, _InvalidSettingsOrigin):
            raise ConnectionFailure(ConnectionIssue(Check.ENDPOINT, self.http.code, settings_action=True),
                                    can_retry=False)
        if self.profile.unresolved.get("v2_profile") == "unreadable_profile":
            raise ConnectionFailure(ConnectionIssue(Check.PROFILE, "profile_repair_required",
                detail="unreadable_profile", settings_action=True), can_retry=False)
        await self.load_metadata(preflight=True)
        session.confirm_preflight_metadata()
        profile = self.profile
        origin = self.profile_origin
        if origin is not None and origin.lenient:
            # Stored profile or server defaults: validate against *this*
            # server; unusable values fall back per parameter/group and are
            # reported. The stored original stays unchanged.
            from .server_profiles import resolve_session_profile, session_part
            base = origin.stored if origin.stored is not None else session_part(profile)
            used, fallbacks = resolve_session_profile(base, self.schema, self.admission_defaults, self.catalog)
            profile = V2Profile(**{**deepcopy(profile.__dict__), **used})
            self.profile_origin = replace(origin, fallbacks=fallbacks)
        try:
            profile = migrate_profile({"v2_profile": profile.__dict__}, self.catalog)
            profile.require_ready()
            ids = validate_wake_preference(self.catalog, profile.wake_word_ids,
                                           profile.wake_word, self.admission_defaults)
            if self.uses_config and profile.desired_settings:
                self._validate_changes(profile.desired_settings, "session", profile.desired_settings)
        except SettingsError as error:
            raise ConnectionFailure(ConnectionIssue(Check.PROFILE, "profile_repair_required",
                                                    detail=error.code, settings_action=True)) from None
        except (ValueError, TypeError):
            known = ("invalid_trigger_profile", "migration_values_need_repair", "wake_selection_unavailable")
            detail = next((code for code in known if code in profile.issues), "invalid_profile")
            raise ConnectionFailure(ConnectionIssue(Check.PROFILE, "profile_repair_required",
                                                    detail=detail, settings_action=True)) from None
        self.profile = profile
        # Keep the user's inactive selection in the profile; the Hello contract
        # forbids IDs when Wake is disabled. Re-enabling uses the retained wish.
        setup = {key: deepcopy(value) for key, value in profile.desired_settings.items()
                 if self.uses_config and self.schema[key].setup_only}
        wire_ids = None if self.uses_config and profile.wake_word and profile.wake_word_ids is None else ids
        if self.uses_config:
            intent = (self.capture_profile_intent(None, profile) if self.capture_profile_intent else None)
            self._prepared = (session.generation, intent, setup, wire_ids)
        return replace(session.config, manual=profile.manual, wake_word=profile.wake_word,
                       wake_word_ids=wire_ids, setup_settings=setup)

    def report(self):
        binding, snapshot = self.session.binding, self._snapshot
        requested = snapshot.payload["requestedSettings"] if snapshot else {}
        effective = snapshot.payload["effectiveSettings"] if snapshot else {}
        desired = deepcopy(self.profile.desired_settings)
        if self.profile.wake_word_ids is not None or not self.uses_config:
            desired[WAKE_SELECTION] = list(self.profile.wake_word_ids or ())
        if self.uses_config:
            requested = _values(self.session_states, "requested")
            effective = _values(self.session_states, "effective")
            unsupported = {key: "not_a_session_preference" for key in self.profile.desired_settings
                           if not self.can_profile_edit(key)}
            pending = {key: state.requested for key, state in self.session_states.items()
                       if state.requested is not UNSET and state.application_status in ("pending", "deferred")}
            pending.update({key: value for key, value in desired.items()
                       if key not in unsupported and (key != WAKE_SELECTION or self.profile.wake_word)
                       and effective.get(key, UNSET) != value})
            return SettingsReport(self.session.generation, binding.session_id if binding else None,
                self._session_info_revision, self.server_revision, p._freeze(desired), p._freeze(requested),
                p._freeze(effective), p._freeze(pending), p._freeze(unsupported),
                self.catalog.revision if self.catalog else None, self.catalog_stale,
                deepcopy(self.session_states), deepcopy(self.server_states), deepcopy(self.last_config_result))
        unsupported = {key: "not_individually_startable_use_server_default" for key in desired if key in UNSUPPORTED_SESSION}
        unsupported.update({key: "not_a_session_preference" for key in desired if key not in (*NA_KEYS, *UNSUPPORTED_SESSION, "wakeWord.selection")})
        pending = {key: value for key, value in desired.items() if key not in unsupported
                   and p._thaw(effective.get(key)) != value}
        return SettingsReport(self.session.generation, binding.session_id if binding else None,
            snapshot.settingsRevision if snapshot else None, self.server_revision,
            p._freeze(desired), p._freeze(requested), p._freeze(effective), p._freeze(pending), p._freeze(unsupported),
            self.catalog.revision if self.catalog else None, self.catalog_stale)

    def _publish(self):
        if self.on_report:
            self.on_report(self.report())

    def set_desired(self, changes):
        """Validate the entire NA bundle before updating local intent, no wire."""
        if not isinstance(changes, dict) or not changes:
            raise SettingsError("empty_settings_patch")
        merged = deepcopy(self.profile.desired_settings)
        merged.update(deepcopy(changes))
        self._validate_changes(changes, "session", merged)
        self.profile.desired_settings = merged
        self._publish()

    def select_wake_words(self, values):
        """Set an explicit selection wish, or inherit when no value is supplied."""
        if self.catalog is None or self.catalog_stale:
            raise SettingsError("catalog_unavailable")
        ids = self.catalog.resolve(values) if values is not None else None
        if ids is not None:
            validate_wake_preference(self.catalog, ids, self.profile.wake_word, self.admission_defaults)
        if self.uses_config and ids and not self.profile.wake_word:
            raise SettingsError("wake_word_selection_not_allowed")
        self.profile.wake_word_ids = list(ids) if ids is not None else None
        self._publish()

    def can_profile_edit(self, key):
        return session_preference(self.schema.get(key), key)

    def profile_requires_reconnect(self, old, candidate, active, fields=None):
        return profile_reconnect_required(old, candidate, active, self.schema, self.session_states,
                                          uses_config=self.uses_config, fields=fields)

    def _validate_changes(self, changes, scope, merged):
        if not self.schema or not isinstance(changes, dict) or not changes:
            raise SettingsError("settings_metadata_required")
        if self.uses_config:
            definitions = self.schema if scope == "session" else self.server_schema
            for key, value in changes.items():
                definition = definitions.get(key)
                if definition is None:
                    raise SettingsError("unknown_key")
                if not (session_preference(definition, key) if scope == "session"
                        else Operation.SET in definition.operations):
                    raise SettingsError("wrong_scope")
                if error := profile_value_error(definition, value):
                    raise SettingsError(error)
            bundle = dict(self.server_requested if scope == "server" else {
                **self.admission_defaults, **_values(self.session_states, "requested"),
            })
            bundle.update(merged)
            errors = tuple(FieldError(key, "cross_field_conflict", other)
                           for key, other in cross_field_errors(definitions, bundle))
            if errors:
                raise SettingsError("cross_field_conflict", errors=errors)
            return
        permitted = NA_KEYS if scope == "session" else SERVER_DEFAULT_KEYS
        for key, value in changes.items():
            if key not in self.schema:
                raise SettingsError("unknown_key")
            if key in SUPPRESSION_KEYS:
                raise SettingsError("read_only_runtime_authority")
            if key in UNSUPPORTED_SESSION and scope == "session":
                raise SettingsError("not_individually_startable")
            if key not in permitted:
                raise SettingsError("wrong_scope")
            self.schema[key].validate(value)
        bundle = deepcopy(self.server_requested if scope == "server" else p._thaw(self._snapshot.payload["requestedSettings"]) if self._snapshot else
                          {key: p._thaw(value.default_value) for key, value in self.schema.items() if value.scope == "session"})
        bundle.update(merged)
        for key, value in bundle.items():
            if key in self.schema:
                for other in self.schema[key].constraints.get("lessThanKeys", ()):
                    if other in bundle and value >= bundle[other]:
                        raise SettingsError("cross_field_conflict")

    async def refresh_session(self, binding=None):
        binding = binding or self.session.binding
        if binding is None:
            raise TransportLost("settings session unavailable")
        self._guard(binding.generation, binding)
        serial = self._snapshot_serial
        self._changed.clear()
        await self._command(binding, p.CommandType.SNAPSHOT_REQUEST)
        async def wait():
            while self._snapshot_serial <= serial:
                self._guard(binding.generation, binding)
                await self._changed.wait()
                self._changed.clear()
            self._guard(binding.generation, binding)
            return self._snapshot
        try:
            return await asyncio.wait_for(wait(), self.snapshot_timeout)
        except TimeoutError:
            raise SettingsError("settings_snapshot_timeout") from None

    async def _command(self, binding, kind, **fields):
        if self.session.status.state == V2TransportState.CONFIGURING:
            result = await self.session.bootstrap_command(binding, kind, allow_rejection=kind == p.CommandType.SETTINGS_PATCH, **fields)
        else:
            result = await self.session.request(kind, binding=binding, **fields)
        self._guard(binding.generation, binding)
        return result

    async def _refresh_config_session(self, binding):
        async with self._session_info_lock:
            self._guard(binding.generation, binding)
            context = self.config.context(Facet.SESSION)
            if context is None:
                raise TransportLost("settings session unavailable")
            result = await self.config.execute(context, Operation.INFO, public_only=True)
            self._guard(binding.generation, binding)
            if not result.success:
                raise _result_error(result)
            if not valid_revision(result.revision):
                raise SettingsError("invalid_config_revision")
            if self._session_info_revision is None or result.revision >= self._session_info_revision:
                self._session_info_revision = result.revision
                self.session_states = result.value
                self.schema = {**self.server_schema, **{key: state.definition for key, state in result.value.items()}}
                self._publish()
            return result

    async def _execute_changes(self, context, entries, revision, **kwargs):
        if len(entries) == 1:
            entry = entries[0]
            return await self.config.execute(context, entry.operation, entry.address.id,
                                             value=entry.value, base_revision=revision, **kwargs)
        return await self.config.execute(context, Operation.BATCH, base_revision=revision, changes=entries, **kwargs)

    async def _apply_config_session(self, binding, profile, intent, *, bootstrap, expected_revision):
        from .server_profiles import PROFILE_RESET, TRIGGER_FIELDS

        before = await self._refresh_config_session(binding)
        if expected_revision is not None and before.revision != expected_revision:
            raise SettingsError("settings_revision_conflict", status=409, result=before)
        states = before.value
        pending = {wish.field: wish for wish in intent.wishes} if intent else {}
        context = before.context
        entries = []
        desired = deepcopy(profile.desired_settings)
        filter_live = not bootstrap and self.capture_profile_intent is not None
        for key, value in desired.items():
            definition = self.schema.get(key)
            if not session_preference(definition, key):
                if filter_live and ("desired", key) not in pending:
                    continue
                raise SettingsError("wrong_scope")
            if definition.setup_only or (filter_live and ("desired", key) not in pending):
                continue
            entries.append(Change(Address(context, key), Operation.SET, value))
        for field, wish in pending.items():
            if isinstance(field, tuple) and wish.value is PROFILE_RESET:
                key = field[1]
                definition = self.schema.get(key)
                if definition and not definition.setup_only:
                    entries.append(Change(Address(context, key), Operation.RESET))
        if not bootstrap and profile.wake_word and ("wake_word_ids" in pending or not filter_live):
            operation = Operation.RESET if profile.wake_word_ids is None else Operation.SET
            value = (UNSET if operation == Operation.RESET else
                     list(validate_wake_preference(self.catalog, profile.wake_word_ids, True, self.admission_defaults)))
            entries.append(Change(Address(context, WAKE_SELECTION), operation, value))

        # A SET of the inherited value still creates an explicit override.
        # Only an already equal, already explicit value can skip the wire.
        entries = [entry for entry in entries if not (
            entry.operation == Operation.SET and (state := states.get(entry.address.id)) is not None
            and state.requested_source == "session_override" and state.requested == entry.value)]
        if entries:
            result = await self._execute_changes(context, entries, before.revision, public_only=True)
            self._guard(binding.generation, binding)
            self.last_config_result = result
            if result.success or result.status in (409, 504) or result.transaction is not None:
                try:
                    after = await self._refresh_config_session(binding)
                except SettingsError:
                    self._publish()
                    if not result.success:
                        raise _result_error(result) from None
                    raise SettingsError("settings_readback_unconfirmed", result=result) from None
            else:
                after = before
                self._publish()
            if not result.success or result.transaction is None or not result.transaction.accepted:
                raise _result_error(result, "session_settings_rejected")
            if after.revision != result.revision:
                raise SettingsError("settings_revision_conflict", status=409, result=after)
        else:
            after = before
        requested = _values(after.value, "requested")
        resets = set()
        for entry in entries:
            key = entry.address.id
            state = after.value.get(key)
            if state is None or state.requested is UNSET or (entry.operation == Operation.SET
                    and (state.requested != entry.value or state.requested_source != "session_override")):
                raise SettingsError("settings_not_confirmed")
            if entry.operation == Operation.RESET:
                # The server owns the admitted baseline (including Hello
                # selection). Use accepted RESET plus the same-revision INFO.
                if (result.transaction.requested.get(key, UNSET) != state.requested
                        or key != WAKE_SELECTION and state.requested_source == "session_override"):
                    raise SettingsError("settings_not_confirmed", result=result)
                resets.add(key)

        if bootstrap and self._prepared and self._prepared[0] == binding.generation:
            _, sent_intent, setup, wire_ids = self._prepared
            if any(requested.get(key, UNSET) != value for key, value in setup.items()):
                raise SettingsError("setup_settings_not_confirmed")
            if wire_ids is not None and tuple(requested.get(WAKE_SELECTION, ())) != wire_ids:
                raise SettingsError("wake_selection_not_confirmed")
            for key in (*setup, *[entry.address.id for entry in entries], WAKE_SELECTION):
                state = after.value.get(key)
                if state is None or state.effective is UNSET or state.requested != state.effective:
                    raise SettingsError("bootstrap_settings_not_effective")
            # Setup and trigger receipts must use the wishes captured before
            # Hello. A later wish, including a same-value revision, stays open.
            captured = {field: wish for field, wish in pending.items() if isinstance(field, tuple)
                        and not getattr(self.schema.get(field[1]), "setup_only", False)}
            for wish in sent_intent.wishes if sent_intent else ():
                key = wish.field[1] if isinstance(wish.field, tuple) else None
                if wish.field in TRIGGER_FIELDS or key in setup:
                    captured[wish.field] = wish
                elif key in after.value and after.value[key].definition.setup_only and wish.value is PROFILE_RESET:
                    if key not in setup and after.value[key].requested_source != "session_override":
                        captured[wish.field] = wish
                        resets.add(key)
            if wire_ids is None:
                resets.add(WAKE_SELECTION)
            intent = replace(intent or sent_intent, wishes=tuple(captured.values())) if captured else None

        snapshot = self._snapshot or binding.accepted.snapshot
        touched = tuple(entry.address.id for entry in entries)
        self._last_apply = SessionApplyRecord(
            binding.generation, binding.session_id, self.session.config.url, after.revision, before.revision,
            p._freeze({key: requested[key] for key in touched}), p._freeze(requested),
            touched, not entries, intent, snapshot.payload["trigger"]["configured"],
            tuple(requested.get(WAKE_SELECTION, ())), frozenset(resets), True)
        return self.report()

    async def apply_session(self, binding=None, *, expected_revision=None, bootstrap=False, fields=None):
        """One revision-bound Config transaction, followed by typed readback.

        Returns the settings report (unchanged interface). On success the
        verified apply is additionally captured as ``SessionApplyRecord``
        (same synchronous section as the verification, before any further
        await); a failed apply leaves no record. Consume via
        ``take_last_apply`` (lease path); ``bootstrap`` returns it. The legacy
        command adapter retains its one conflict recomputation.
        """
        binding = binding or self.session.binding
        if binding is None:
            raise TransportLost("settings session unavailable")
        if self.uses_config:
            profile = deepcopy(self.profile)
            intent = self.capture_profile_intent(binding, profile) if self.capture_profile_intent else None
            if intent is not None and fields is not None:
                intent = replace(intent, wishes=tuple(wish for wish in intent.wishes if wish.field in fields))
        async with self._session_lock:
            self._last_apply = None
            self._guard(binding.generation, binding)
            if self.uses_config:
                return await self._apply_config_session(binding, profile, intent, bootstrap=bootstrap,
                                                        expected_revision=expected_revision)
            for attempt in range(2):
                snapshot = await self.refresh_session(binding)
                profile = self.profile
                desired = deepcopy(profile.desired_settings)
                intent = (self.capture_profile_intent(binding, profile)
                          if self.capture_profile_intent is not None else None)
                if intent is not None:
                    # An explicitly removed preference resets the live server
                    # value too; absence from the desired map alone is no PATCH.
                    desired.update(p._thaw(intent.reset_values))
                changes = {key: value for key, value in desired.items() if key in NA_KEYS
                           and p._thaw(snapshot.payload["requestedSettings"].get(key)) != value}
                if not changes:
                    self._last_apply = SessionApplyRecord(
                        binding.generation, binding.session_id,
                        getattr(self.session.config, "url", None),
                        snapshot.settingsRevision, snapshot.settingsRevision,
                        p._freeze({}), p._freeze(snapshot.payload["requestedSettings"]),
                        (), True, intent,
                        snapshot.payload.get("trigger", {}).get("configured", {}),
                        tuple(snapshot.payload["effectiveSettings"].get("wakeWord.selection", ())))
                    return self.report()
                self._validate_changes(changes, "session", desired)
                # The apply wishes and their binding belong to this synchronous
                # section; the record below must stem from this very attempt.
                base_revision, sent = snapshot.settingsRevision, dict(changes)
                result = await self._command(binding, p.CommandType.SETTINGS_PATCH,
                    baseSettingsRevision=snapshot.settingsRevision, changes=changes)
                if result.ack.result == p.AckResult.SETTINGS_REVISION_CONFLICT:
                    if attempt == 0:
                        continue
                    raise SettingsError("settings_revision_conflict")
                if not result.ack.accepted:
                    raise SettingsError("session_settings_rejected")
                confirmed = await self.refresh_session(binding)
                if confirmed.settingsRevision < result.ack.settingsRevision or any(
                        p._thaw(confirmed.payload["requestedSettings"].get(key)) != value for key, value in sent.items()):
                    raise SettingsError("settings_not_confirmed")
                # New wishes received during an await are pending, not claimed applied.
                requested = p._freeze(confirmed.payload["requestedSettings"])
                self._last_apply = SessionApplyRecord(
                    binding.generation, binding.session_id,
                    getattr(self.session.config, "url", None),
                    confirmed.settingsRevision, base_revision,
                    p._freeze({key: p._thaw(requested.get(key)) for key in sent}),
                    requested, tuple(sorted(sent)), False, intent,
                    confirmed.payload.get("trigger", {}).get("configured", {}),
                    tuple(confirmed.payload["effectiveSettings"].get("wakeWord.selection", ())))
                return self.report()

    def take_last_apply(self):
        """Return and clear the last verified apply record (same loop only).

        The lease path calls this synchronously right after its own
        ``apply_session``; no other task can interleave, so the record
        belongs to this apply. Returns None when the last apply failed or
        was already consumed.
        """
        record, self._last_apply = self._last_apply, None
        return record

    async def bootstrap(self, session, binding):
        """Media owns availability first; transport restores desired pauses last.

        Returns the verified apply record for the confirmed binding, so the
        caller can persist exactly the confirmed changes (RR-001). Raises on
        any unconfirmed state; a failed bootstrap leaves no record behind.
        """
        try:
            report = await self.apply_session(binding, bootstrap=True)
            record = self.take_last_apply()
        except SettingsError as error:
            if error.code == "settings_snapshot_timeout":
                raise TimeoutError("settings_snapshot_timeout") from None
            code = ("bootstrap_settings_rejected" if error.code == "session_settings_rejected"
                    else "bootstrap_configuration_error")
            local = error.code in ("invalid_type", "out_of_range", "value_not_allowed", "too_few_items",
                                   "unknown_key", "wrong_scope", "cross_field_conflict")
            raise ConnectionFailure(ConnectionIssue(Check.BOOTSTRAP, code,
                                                    detail=error.code, settings_action=local)) from None
        # Startup cannot have an open activation under the two suppression bits.
        if not self.uses_config and report.pending and any(key in NA_KEYS for key in report.pending):
            raise ConnectionFailure(ConnectionIssue(Check.BOOTSTRAP, "bootstrap_configuration_error",
                                                    detail="bootstrap_settings_not_effective"))
        return record

    async def read_server(self):
        generation = self.session.generation
        if self.uses_config:
            return await self._refresh_config_server(self.config.context())
        body = await self._get("/api/v2/settings/server")
        self._guard(generation)
        revision, requested, effective = self._parse_server(body)
        self._adopt_server_values(generation, revision, requested, effective)
        self._publish()
        return p._freeze(body)

    async def _refresh_config_server(self, context, *, admin_key=None):
        if context is None:
            raise SettingsError("settings_metadata_required")
        result = await self.config.execute(context, Operation.INFO, admin_key=admin_key)
        if not result.success:
            raise _result_error(result)
        if not valid_revision(result.revision):
            raise SettingsError("invalid_config_revision")
        # Only the public projection belongs in the shared runtime view.
        public = {key: state for key, state in result.value.items() if state.definition.read_auth == "session"}
        self._adopt_server_values(context.generation, result.revision, _values(public, "requested"),
                                  _values(public, "effective"), states=public)
        self.server_schema.update({key: state.definition for key, state in public.items()})
        self.schema = {**self.server_schema, **{key: state.definition for key, state in self.session_states.items()}}
        self._publish()
        return result

    async def config_operation(self, facet, operation, key=None, *, value=UNSET, base_revision=None,
                               changes=(), operations=None, filters=None, admin_key=None,
                               authorize=None, privileged=False):
        if not self.uses_config or facet not in (Facet.SERVER, Facet.SESSION):
            raise SettingsError("config_feature_unavailable")
        lock = self._server_lock if facet == Facet.SERVER else self._session_lock
        async with lock:
            if authorize is not None:
                authorize()
            channel = "ws" if facet == Facet.SESSION or privileged and admin_key is None else "http"
            context = self.config.context(facet, channel=channel)
            if context is None:
                raise SettingsError("settings_metadata_required")
            if operations is not None:
                # Resolve action addresses on the core loop. A queued UI
                # action cannot install its own origin or socket binding.
                if operation != Operation.BATCH or changes or not isinstance(operations, Mapping):
                    raise SettingsError("invalid_batch")
                try:
                    entries = []
                    for identifier, item in operations.items():
                        if not isinstance(item, Mapping) or item.keys() - {"scope", "operation", "value"}:
                            raise ValueError
                        target = self.config.context(Facet(item.get("scope", facet)), channel=channel)
                        if target is None:
                            raise ValueError
                        entries.append(Change(Address(target, identifier), Operation(item["operation"]),
                                              item.get("value", UNSET)))
                    changes = tuple(entries)
                except (KeyError, TypeError, ValueError):
                    raise SettingsError("invalid_batch") from None
            result = await self.config.execute(context, operation, key, value=value,
                base_revision=base_revision, changes=changes, admin_key=admin_key,
                filters=filters, authorize=authorize, public_only=not privileged)
            if authorize is not None:
                authorize()
            if base_revision is not None and (result.success or result.status in (409, 504)
                                              or result.transaction is not None):
                try:
                    if facet == Facet.SESSION:
                        await self._refresh_config_session(context.binding)
                    else:
                        await self._refresh_config_server(context, admin_key=admin_key)
                except (SettingsError, TransportLost):
                    if result.success:
                        raise SettingsError("settings_readback_unconfirmed", result=result) from None
            return result

    def _adopt_server_values(self, generation, revision, requested, effective, *, states=None):
        scope = (self.session.config.url, generation)
        if (scope == self._server_values_scope and self.server_revision is not None
                and revision < self.server_revision):
            return
        self._server_values_scope = scope
        self.server_revision, self.server_requested, self.server_effective = revision, requested, effective
        if states is not None:
            self.server_states = states

    def _require_origin(self, origin):
        # An admin key belongs to exactly one origin. A server switch rebinds
        # http under _server_lock, so inside the lock this check is stable.
        if origin is not None and self.http.origin != origin:
            raise SettingsError("server_origin_changed")

    async def patch_server(self, changes, *, admin_key, origin=None, expected_revision=None, authorize=None):
        """Single explicit admin transaction. Any error reloads; never auto-retry.

        Call again only after a deliberate user transaction. An uncertain PATCH
        outcome is returned as an error even if the read finds the desired value.
        ``origin`` binds the key to the origin it was entered/verified for.
        """
        async with self._server_lock:
            self._require_origin(origin)
            if self.uses_config:
                context = self.config.context(Facet.SERVER, channel="ws")
                if context is None:
                    raise SettingsError("admin_connection_required")
                grant = self.config.grant
                if grant is None:
                    if authorize is not None:
                        authorize()
                    await self.verify_admin(admin_key, origin=origin)
                before = await self._refresh_config_server(context)
                self._validate_changes(changes, "server", changes)
                if expected_revision is not None and before.revision != expected_revision:
                    raise SettingsError("settings_revision_conflict", status=409, result=before)
                if authorize is not None:
                    authorize()
                entries = [Change(Address(context, name), Operation.SET, deepcopy(value))
                           for name, value in changes.items()]
                result = await self._execute_changes(context, entries, before.revision, authorize=authorize)
                self.last_config_result = result
                if authorize is not None:
                    authorize()
                try:
                    after = await self._refresh_config_server(context)
                except SettingsError:
                    if not result.success:
                        raise _result_error(result, "server_settings_rejected") from None
                    raise SettingsError("server_patch_not_confirmed", result=result) from None
                if not result.success or result.transaction is None or not result.transaction.accepted:
                    raise _result_error(result, "server_settings_rejected")
                if after.revision != result.revision or any(
                        after.value.get(name) is None or after.value[name].requested != value
                        for name, value in changes.items()):
                    raise SettingsError("server_patch_not_confirmed", result=result)
                return result
            generation = self.session.generation
            await self.read_server()
            self._validate_changes(changes, "server", changes)
            revision = self.server_revision
            if expected_revision is not None and revision != expected_revision:
                raise SettingsError("settings_revision_conflict")
            if authorize is not None:
                authorize()
            try:
                response = await self.http.request("PATCH", "/api/v2/settings/server",
                    body={"baseSettingsRevision": revision, "changes": deepcopy(changes)}, admin_key=admin_key)
                self._guard(generation)
                body = response.body
                if response.status != 200:
                    raise SettingsError({401: "admin_unauthorized", 403: "admin_disabled", 409: "settings_revision_conflict",
                        422: "server_settings_rejected", 500: "server_persistence_failed"}.get(response.status, "server_patch_failed"), status=response.status)
                try:
                    parsed = p.decode_settings_patch_response(body, revisionScope=p.RevisionScope.SERVER)
                except p.ProtocolError:
                    raise SettingsError("invalid_server_patch_response")
                if not parsed.accepted:
                    raise SettingsError("server_settings_rejected")
            except SettingsError as failure:
                try:
                    await self.read_server()
                except SettingsError:
                    self.last_metadata_error = "server_read_required"
                raise failure
            await self.read_server()
            if self.server_revision < body["settingsRevision"] or any(self.server_requested.get(key) != value for key, value in changes.items()):
                raise SettingsError("server_patch_not_confirmed")
            return p._freeze(body)

    async def verify_admin(self, admin_key, *, origin=None):
        """Guarded no-change transaction, with one conflict reread/recheck.

        Select the value *after* the read, under the server transaction lock.
        Never reuse an earlier value in patch_server (its reread could turn a
        stale keycheck into a write). Public reads alone are not authentication.
        """
        if self.uses_config:
            self._require_origin(origin)
            context = self.config.context(Facet.SERVER, channel="ws")
            if context is None:
                raise SettingsError("admin_connection_required")
            from .v2_transport import ConfigTransportError
            try:
                return await self.config.authenticate(context, admin_key)
            except ConfigTransportError as error:
                raise SettingsError(str(error), status=401) from None
        async with self._server_lock:
            self._require_origin(origin)
            generation = self.session.generation
            for attempt in range(2):
                await self.read_server()
                revision = self.server_revision
                key = next(key for key in SERVER_DEFAULT_KEYS if key in self.server_requested)
                value = deepcopy(self.server_requested[key])
                response = await self.http.request("PATCH", "/api/v2/settings/server",
                    body={"baseSettingsRevision": revision, "changes": {key: value}}, admin_key=admin_key)
                self._guard(generation)
                if response.status == 409 and attempt == 0:
                    continue
                if response.status != 200:
                    raise SettingsError({401: "admin_unauthorized", 403: "admin_disabled", 409: "settings_revision_conflict",
                        422: "server_settings_rejected", 500: "server_persistence_failed"}.get(response.status, "server_patch_failed"), status=response.status)
                try:
                    parsed = p.decode_settings_patch_response(response.body, revisionScope=p.RevisionScope.SERVER)
                except p.ProtocolError:
                    raise SettingsError("invalid_server_patch_response") from None
                if (not parsed.accepted or parsed.result != p.AckResult.NO_CHANGE
                        or parsed.settingsRevision != revision or response.body.get("changedKeys")
                        or response.body.get("values", {}).get(key) != value):
                    raise SettingsError("admin_check_not_no_change")
                return revision

    async def rebind_origin(self, http, profile, origin=None):
        """Bind a stopped transport's settings authority to another origin.

        Waits for in-flight metadata loads and admin transactions of the old
        origin, then drops every origin-bound cache (schema, server revision
        and values, catalog/revision, snapshot). The next prepare() reloads
        them from the new origin. Profile intent is the caller's copy.
        """
        if self.session.binding is not None:
            raise RuntimeError("rebind settings only while the transport is stopped")
        async with self._server_lock, self._metadata_lock:
            tasks = [task for task in (self._refresh_task, self._session_refresh_task) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.http, self.profile = http, deepcopy(profile)
            self.profile_origin = origin
            self.schema, self.server_revision = {}, None
            self.uses_config = False
            self.server_schema, self.server_states, self.session_states = {}, {}, {}
            self._session_info_revision = None
            self._prepared = None
            self.last_config_result = None
            self._server_values_scope = None
            self._admission_identity = None
            self.server_requested, self.server_effective = {}, {}
            self.catalog, self.catalog_stale = None, True
            self._catalog_scope = None
            self._catalog_target_revision = 0
            self._snapshot = None
            self._refresh_requested = False
            self.last_metadata_error = None
        self._publish()

    async def close(self):
        tasks = [task for task in (self._refresh_task, self._session_refresh_task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
