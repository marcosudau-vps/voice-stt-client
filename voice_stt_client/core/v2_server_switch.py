"""V2 server candidates: normalization, non-destructive probe, typed results.

AP-04A. UI-independent and Qt-free. A probe uses only a private, throwaway
SettingsHTTP of the candidate origin and idempotent public GETs. It never
opens a WebSocket, never sends an admin key and never mutates the running
session, its settings service or persisted configuration. The actual switch
transaction lives in V2Runtime.switch_server; the candidate rules here are
the single authority for both.

What a probe can confirm before a real handshake (all public HTTP):
  * endpoint form and TLS rule (identical to SettingsHTTP), exact /ws/v2;
  * liveness (``/health`` answers) separately from readiness (``ok``,
    ``ready`` and, when published, ``sttReady``);
  * protocol version 2 and build identity (settings schema; ``/api/v2/info``
    additionally when the server publishes it);
  * complete, parseable settings schema, server defaults and wake catalog;
  * whether the current profile intent is transferable (wake selection and
    session settings against that server's catalog/schema/backend).
Only the apply can confirm: WebSocket upgrade, Hello admission (capacity,
trigger/wake acceptance), bootstrap of session settings and suppression,
mirror snapshot and the Hello's server identity.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import ipaddress
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from . import protocol_v2 as p
from .controller import CommandResult
from .settings_service import (NA_KEYS, SettingsError, SettingsHTTP, read_connection_metadata,
                               read_public_connection_data)
from .server_metadata import build_identity
from .v2_connection_diagnosis import ConnectionFailure, ConnectionIssue, ConnectionSeverity
from .v2_profile import migrate_profile


LEGACY_PATH = "/ws/transcribe"
PROBE_TIMEOUT = 20.0


@dataclass(frozen=True)
class ServerCandidate:
    """Normalized V2 endpoint. Contains no credentials, query or fragment."""
    url: str
    origin: str
    health_url: str


def normalize_server_candidate(base_url, route=p.WEBSOCKET_PATH) -> ServerCandidate:
    """Base address (``ws``/``wss`` origin) plus the exact V2 route.

    A base may already carry exactly ``/ws/v2``. Host case, IDNA and default
    ports are canonicalized so A/B comparisons are origin-exact. Raises
    SettingsError with a safe code; never echoes the input.
    """
    if not isinstance(base_url, str) or not isinstance(route, str):
        raise SettingsError("invalid_candidate")
    if route != p.WEBSOCKET_PATH:
        raise SettingsError("legacy_endpoint_not_supported" if route == LEGACY_PATH else "unsupported_route")
    raw = base_url.strip()
    if not raw or any(ord(c) < 33 or ord(c) == 127 or c == "\\" for c in raw):
        raise SettingsError("invalid_candidate")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise SettingsError("invalid_port") from None
    if parts.scheme not in ("ws", "wss"):
        raise SettingsError("invalid_scheme")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise SettingsError("credentials_forbidden")
    if parts.query or parts.fragment or "?" in raw or "#" in raw:
        raise SettingsError("query_or_fragment_forbidden")
    if parts.path not in ("", "/", route):
        raise SettingsError("legacy_endpoint_not_supported" if parts.path.rstrip("/") == LEGACY_PATH
                            else "unsupported_route")
    host = parts.hostname
    if not host:
        raise SettingsError("invalid_host")
    try:
        literal = ipaddress.ip_address(host)
        host = literal.compressed
        netloc_host = f"[{host}]" if literal.version == 6 else host
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise SettingsError("invalid_host") from None
        if not host or host.startswith(".") or ".." in host:
            raise SettingsError("invalid_host")
        netloc_host = host
    if port == 0:
        raise SettingsError("invalid_port")
    default = 443 if parts.scheme == "wss" else 80
    netloc = netloc_host if port in (None, default) else f"{netloc_host}:{port}"
    url = f"{parts.scheme}://{netloc}{route}"
    # Exactly the existing SettingsHTTP origin/TLS rule (loopback-only ws).
    origin = SettingsHTTP(url).origin
    return ServerCandidate(url, origin, origin + "/health")


def same_endpoint(left, right) -> bool:
    try:
        return normalize_server_candidate(left).url == normalize_server_candidate(right).url
    except SettingsError:
        return False


@dataclass(frozen=True)
class ServerProbeResult(CommandResult):
    """Outcome of a non-destructive candidate test. ``success`` == switchable.

    status: ready | invalid_candidate | unreachable | not_live | not_ready |
    protocol_incompatible | metadata_invalid | profile_repair_required |
    core_unavailable | cancelled. ``error`` is a safe code. ``repairs`` lists
    profile values that would not transfer; nothing is changed for them.
    """
    candidate: Optional[str] = None
    origin: Optional[str] = None
    error: Optional[str] = None
    live: Optional[bool] = None
    healthy: Optional[bool] = None
    ready: Optional[bool] = None
    identity: Mapping[str, Any] = field(default_factory=dict)
    server_settings_revision: Optional[int] = None
    catalog_revision: Optional[int] = None
    wake_backend: Optional[str] = None
    repairs: tuple = ()
    same_endpoint: bool = False
    handshake_verified: bool = False
    diagnosis: ConnectionIssue | None = None
    # AP-FINAL-CONNECTION-R03: the candidate's own profile (stored/defaults).
    profile_source: Optional[str] = None
    profile_fallbacks: tuple = ()


@dataclass(frozen=True)
class ServerSwitchResult(CommandResult):
    """Actual end state of an explicit switch, never optimistic.

    status: switched | same_server | invalid_candidate | candidate_rejected |
    profile_repair_required | apply_context_changed | activation_choice_required |
    drain_choice_required | drain_pending_retry | activation_close_rejected |
    deferred | settings_busy | server_switch_in_progress | invalid_choice |
    rolled_back | rollback_failed | cancelled | core_unavailable.
    Only ``switched`` (and ``same_server`` reconnect) are success. ``connected_url``
    is the endpoint the transport is bound to afterwards; ``persisted_url`` the
    endpoint in the user configuration.
    """
    candidate: Optional[str] = None
    error: Optional[str] = None
    rollback_error: Optional[str] = None
    probe: Optional[ServerProbeResult] = None
    context: Any = None
    connected_url: Optional[str] = None
    persisted_url: Optional[str] = None
    generation: Optional[int] = None
    session_id: Optional[str] = None
    identity: Mapping[str, Any] = field(default_factory=dict)
    repairs: tuple = ()


def _repairs(profile, schema, requested, catalog):
    """Exactly the checks prepare()/bootstrap would fail on, itemized."""
    repairs = []
    try:
        migrated = migrate_profile({"v2_profile": asdict(profile)}, catalog)
    except (ValueError, TypeError):
        return (("profile", "invalid_profile"),)
    # The wake selection is itemized below; other issues block admission too.
    if migrated.unresolved or set(migrated.issues) - {"wake_selection_unavailable"}:
        repairs.append(("profile", "profile_repair_required"))
    try:
        catalog.validate_selection(migrated.wake_word_ids, backend=requested["wakeWord.inferenceBackend"],
                                   required=migrated.wake_word)
    except SettingsError as error:
        repairs.append(("wakeWord.selection", error.code))
    bundle = {key: p._thaw(value.default_value) for key, value in schema.items() if value.scope == "session"}
    for key, value in migrated.desired_settings.items():
        if key not in NA_KEYS:
            continue
        if key not in schema:
            repairs.append((key, "unknown_key"))
            continue
        try:
            schema[key].validate(value)
            bundle[key] = value
        except SettingsError as error:
            repairs.append((key, error.code))
    for key, value in bundle.items():
        for other in schema[key].constraints.get("lessThanKeys", ()) if key in schema else ():
            if other in bundle and value >= bundle[other]:
                repairs.append((key, "cross_field_conflict"))
    return tuple(dict.fromkeys(repairs))


async def probe_server_candidate(http, candidate: ServerCandidate, profile, *, current_url=None,
                                 timeout=PROBE_TIMEOUT, origin=None) -> ServerProbeResult:
    """Bounded public reads of one candidate. Mutates nothing but ``http``.

    ``origin`` (ProfileOrigin) describes the candidate's own profile: a stored
    profile or the server defaults are checked leniently (fallbacks are
    reported, nothing blocks); a temporary wish or user value strictly.
    """
    base = dict(candidate=candidate.url, origin=candidate.origin,
                same_endpoint=current_url is not None and same_endpoint(current_url, candidate.url),
                profile_source=origin.source if origin is not None else None)
    state = dict(base)

    def result(success, status, error=None):
        return ServerProbeResult(success, status, None, **dict(state, error=error))

    async def run():
        try:
            health = await read_public_connection_data(http, "/health")
        except ConnectionFailure as error:
            state["diagnosis"] = issue = error.issue
            return result(False, "not_live" if issue.http_status else "unreachable",
                          f"health_http_{issue.http_status}" if issue.http_status else issue.detail or issue.code)
        ok, ready, stt = health.get("ok"), health.get("ready"), health.get("sttReady", True)
        if type(ok) is not bool or type(ready) is not bool or type(stt) is not bool:
            return result(False, "not_live", "invalid_health")
        # Liveness: the process answers. Readiness: it reports itself usable.
        state.update(live=True, healthy=ok, ready=bool(ok and ready and stt))
        if not state["ready"]:
            return result(False, "not_ready", "server_not_ready" if ok else "server_unhealthy")
        try:
            info, schema, (definitions, revision, requested, _, parsed) = await read_connection_metadata(
                http, include_info=True)
        except ConnectionFailure as error:
            state["diagnosis"] = issue = error.issue
            status = ("protocol_incompatible" if issue.code == "protocol_incompatible"
                      else "unreachable" if issue.severity == ConnectionSeverity.TEMPORARY
                      else "metadata_invalid")
            return result(False, status, issue.detail or issue.code)
        verified = build_identity(schema.get("serverVersion"), schema.get("serverCommit"))
        identity = dict(protocolVersion=p.PROTOCOL_VERSION, serverVersion=schema.get("serverVersion"),
                        serverCommit=schema.get("serverCommit"), serverInstanceId=None, identityStatus=None)
        if info is not None:
            instance, status_text = info.get("serverInstanceId"), info.get("identityStatus")
            identity.update(serverInstanceId=instance if p.is_canonical_uuid(instance) else None,
                            identityStatus=status_text if status_text in ("complete", "incomplete") else None)
        identity["serverVersion"] = verified.version
        # The wire allows empty/dev identity. Never surface arbitrary commit text.
        identity["serverCommit"] = verified.commit or ("unknown" if schema.get("serverCommit") == "unknown" else None)
        state["identity"] = p._freeze(identity)
        state.update(server_settings_revision=revision, catalog_revision=parsed.revision,
                     wake_backend=requested.get("wakeWord.inferenceBackend"))
        checked = profile
        if origin is not None and origin.lenient:
            from .server_profiles import resolve_session_profile, session_part
            stored = origin.stored if origin.stored is not None else session_part(profile)
            used, fallbacks = resolve_session_profile(stored, definitions, requested, parsed)
            checked = type(profile)(**{**deepcopy(profile.__dict__), **used})
            state["profile_fallbacks"] = tuple(p._freeze(item.as_dict()) for item in fallbacks)
        repairs = _repairs(checked, definitions, requested, parsed)
        if repairs:
            state["repairs"] = repairs
            return result(False, "profile_repair_required", "profile_repair_required")
        return result(True, "ready")

    try:
        return await asyncio.wait_for(run(), timeout)
    except TimeoutError:
        return result(False, "unreachable", "probe_timeout")
