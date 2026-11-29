"""Safe evidence from the public V2 connection and admission checks."""
from dataclasses import dataclass
from enum import StrEnum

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
