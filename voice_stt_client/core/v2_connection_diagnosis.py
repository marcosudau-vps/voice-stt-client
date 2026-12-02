"""Safe evidence from the public V2 connection and admission checks."""
from dataclasses import dataclass
from enum import StrEnum
import errno
import socket
import ssl
from urllib.error import URLError

from . import protocol_v2 as p
from .server_metadata import BuildIdentity, build_identity


class ConnectionSeverity(StrEnum):
    TEMPORARY = "temporary"
    ERROR = "error"


class ConnectionCheck(StrEnum):
    ENDPOINT = "endpoint"
    METADATA = "metadata"
    PROFILE = "profile"
    UPGRADE = "upgrade"
    HELLO = "hello"
    BOOTSTRAP = "bootstrap"
    STREAM = "stream"
    CORE = "core"


@dataclass(frozen=True)
class ConnectionIssue:
    check: ConnectionCheck
    code: str
    severity: ConnectionSeverity = ConnectionSeverity.ERROR
    http_status: int | None = None
    close_code: int | None = None
    route: str | None = None
    server: BuildIdentity = BuildIdentity()
    server_protocols: tuple[int, ...] = ()
    refusal_reason: str | None = None
    refusal_errors: tuple[tuple[str, str], ...] = ()
    detail: str | None = None
    settings_action: bool = False

    def log_details(self):
        return {"check": self.check, "severity": self.severity, "code": self.code,
                "httpStatus": self.http_status, "closeCode": self.close_code, "route": self.route,
                "clientProtocols": (p.PROTOCOL_VERSION,), "serverProtocols": self.server_protocols,
                "serverVersion": self.server.version, "serverCommit": self.server.commit,
                "refusalReason": self.refusal_reason,
                "refusalErrors": tuple({"field": field, "code": code} for field, code in self.refusal_errors),
                "detail": self.detail, "settingsAction": self.settings_action}


class ConnectionFailure(Exception):
    def __init__(self, issue: ConnectionIssue, *, can_retry=True, capacity=False):
        super().__init__(issue.code)
        self.issue, self.can_retry, self.capacity = issue, can_retry, capacity


# AP-FINAL-CONNECTION-R03 (WP1): distinguishable network failure classes.
NETWORK_CODES = ("dns_resolution_failed", "connection_refused", "network_unreachable", "host_unreachable",
                 "connection_reset", "connection_timeout", "tls_verification_failed", "tls_handshake_failed",
                 "network_lost")
_UNREACHABLE_NET = {getattr(errno, "ENETUNREACH", 101), 10051, 101}
_UNREACHABLE_HOST = {getattr(errno, "EHOSTUNREACH", 113), 10065, 113}
_REFUSED = {getattr(errno, "ECONNREFUSED", 111), 10061, 111}
_RESET = {getattr(errno, "ECONNRESET", 104), getattr(errno, "ECONNABORTED", 103), 10053, 10054}


def classify_network_error(error) -> str:
    """A safe code for a connection-level exception (no host, path or text).

    ``dns_resolution_failed``, ``connection_refused``, ``network_unreachable``,
    ``host_unreachable``, ``connection_reset``, ``connection_timeout``,
    ``tls_verification_failed``, ``tls_handshake_failed`` or ``network_lost``.
    """
    seen = 0
    while error is not None and seen < 6:
        seen += 1
        if isinstance(error, URLError) and error.reason is not error:
            error = error.reason
            continue
        if isinstance(error, ssl.SSLCertVerificationError):
            return "tls_verification_failed"
        if isinstance(error, ssl.SSLError):
            return "tls_handshake_failed"
        if isinstance(error, socket.gaierror):
            return "dns_resolution_failed"
        if isinstance(error, (TimeoutError, socket.timeout)):
            return "connection_timeout"
        if isinstance(error, ConnectionRefusedError):
            return "connection_refused"
        if isinstance(error, (ConnectionResetError, ConnectionAbortedError)):
            return "connection_reset"
        if isinstance(error, OSError):
            number = error.errno if error.errno is not None else getattr(error, "winerror", None)
            if getattr(error, "winerror", None) is not None:
                number = error.winerror
            if number in _REFUSED:
                return "connection_refused"
            if number in _UNREACHABLE_NET:
                return "network_unreachable"
            if number in _UNREACHABLE_HOST:
                return "host_unreachable"
            if number in _RESET:
                return "connection_reset"
        cause = getattr(error, "__cause__", None) or getattr(error, "__context__", None)
        if cause is None or cause is error:
            break
        error = cause
    return "network_lost"


def network_failure(check, error, *, route=None):
    """ConnectionFailure for a connection-level exception (retryable)."""
    code = classify_network_error(error)
    severity = (ConnectionSeverity.ERROR if code == "tls_verification_failed" else ConnectionSeverity.TEMPORARY)
    return ConnectionFailure(ConnectionIssue(check, code, severity, route=route))


def http_failure(check, status, *, route=None):
    if type(status) is not int or not 100 <= status <= 599:
        status = None
    if status in (408, 429) or status is not None and 500 <= status <= 599:
        return ConnectionFailure(ConnectionIssue(check, "http_temporarily_unavailable",
            ConnectionSeverity.TEMPORARY, http_status=status, route=route), capacity=status == 429)
    if status in (404, 405):
        code = "v2_route_unavailable"
    elif status in (401, 403):
        code = "http_access_denied"
    elif status is not None and 300 <= status <= 399:
        code = "redirect_forbidden"
    else:
        code = "unexpected_http_response"
    return ConnectionFailure(ConnectionIssue(check, code, http_status=status, route=route,
                                             settings_action=status in (404, 405)))


_REFUSAL_REASONS = {"no_common_protocol_version", "invalid_requested_session", "session_limit_reached"}
_REFUSAL_ERRORS = {
    "activation_trigger_required", "activation_wake_word_unavailable", "session_limit_reached",
    "wake_word_selection_required", "wake_word_selection_not_allowed", "wake_word_unavailable",
    "duplicate_wake_word_enabled", "duplicate_session_config_field", "wake_word_fallback_unavailable",
    "wake_word_default_unavailable", "incomplete_wake_word_profile", "invalid_activation_flag",
    "invalid_activation_timing",
}
_REFUSAL_FIELDS = {
    "requestedSession", "requestedSession.trigger", "requestedSession.wakeWordIds",
    "manualTriggerEnabled", "wakeWordTriggerEnabled",
}


def handshake_refusal(message: p.HandshakeRejected):
    payload = message.payload
    incompatible = message.type == "protocol.incompatible"
    reason = payload["reason"] if payload["reason"] in _REFUSAL_REASONS else None
    capacity = not incompatible and reason == "session_limit_reached"
    errors = tuple(dict.fromkeys(
        (error["field"], error["code"]) for error in payload.get("errors", ())[:32]
        if error["field"] in _REFUSAL_FIELDS and error["code"] in _REFUSAL_ERRORS))
    server = build_identity(payload.get("serverVersion"), payload.get("serverCommit"))
    versions = tuple(sorted(set(payload["supportedProtocolVersions"])))
    issue = ConnectionIssue(ConnectionCheck.HELLO,
        "protocol_incompatible" if incompatible else "session_limit_reached" if capacity else "session_rejected",
        ConnectionSeverity.TEMPORARY if capacity else ConnectionSeverity.ERROR,
        server=server, server_protocols=versions, refusal_reason=reason, refusal_errors=errors,
        settings_action=not incompatible and reason == "invalid_requested_session")
    return ConnectionFailure(issue, capacity=capacity)
