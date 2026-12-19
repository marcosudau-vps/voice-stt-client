"""Headless V2 transport. Application composition switches in AP-CV2-100.

All entry points and synchronous callbacks run on the owning asyncio loop.
The injected bootstrap service supplies settings/audio policy; the transport
restores desired suppression last. It never invents activation/domain state.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
import json
import logging
import random
import ssl
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets import exceptions as ws_errors
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI
from websockets.exceptions import InvalidMessage

from . import protocol_v2 as p
from .command_tracker import CommandCompletion, CommandTracker, CommandTimeout, TransportLost
from .observability.adapters.client_events import ClientEventEmitter
from .observability.ingress import NULL_INGRESS
from .server_metadata import build_identity
from .v2_connection_diagnosis import (
    ConnectionCheck as Check, ConnectionFailure, ConnectionIssue, ConnectionSeverity as Severity,
    handshake_refusal, http_failure, network_failure,
)
from .version import __version__, __commit__


# The single default lives in core/config.py (AP-FINAL-CONNECTION-R03, §63).
from .config import DEFAULT_SERVER_URL as DEFAULT_V2_URL  # noqa: E402
# Import once per process, shared by all transport objects and reconnects.
CLIENT_RUN_ID = p.new_id()
_UPGRADE_STATUS_ERRORS = (InvalidStatus,) + tuple(
    getattr(ws_errors, name) for name in ("InvalidProxyStatus",) if hasattr(ws_errors, name))
_INVALID_HANDSHAKES = (InvalidHandshake,) + tuple(
    getattr(ws_errors, name) for name in ("InvalidProxyMessage",) if hasattr(ws_errors, name))
_INVALID_PROXIES = tuple(getattr(ws_errors, name) for name in ("InvalidProxy",) if hasattr(ws_errors, name))


class V2TransportState(StrEnum):
    CLOSED = "closed"
    CONNECTING = "connecting"
    ACCEPTING = "accepting"
    CONFIGURING = "configuring"
    READY = "ready"
    BACKOFF = "backoff"
    BLOCKED = "blocked"
    STOPPING = "stopping"


class RetryActivity(StrEnum):
    IDLE = "idle"
    ATTEMPTING = "attempting"
    WAITING = "waiting"


@dataclass(frozen=True)
class TransportStatus:
    state: V2TransportState
    generation: int
    reason: str = ""
    retry_delay: float | None = None
    issue: ConnectionIssue | None = None
    retry: RetryActivity = RetryActivity.IDLE
    latest_issue: ConnectionIssue | None = None


@dataclass(frozen=True)
class SessionBinding:
    generation: int
    accepted: p.HelloAccepted = field(repr=False)

    @property
    def session_id(self):
        return self.accepted.sessionId


@dataclass(frozen=True)
class V2TransportConfig:
    url: str = DEFAULT_V2_URL
    client_version: str = __version__
    client_commit: str = __commit__
    manual: bool = True
    wake_word: bool = False
    wake_word_ids: tuple[str, ...] | None = ()
    suppress_manual: bool = False
    suppress_wake_word: bool = False
    connect_timeout: float = 15
    admission_timeout: float = 30
    bootstrap_timeout: float = 30
    ack_timeout: float = 5
    close_timeout: float = 3
    ping_interval: float = 20
    ping_timeout: float = 20
    backoff_initial: float = .5
    backoff_max: float = 30
    capacity_min: float = 10
    command_retries: int = 1
    max_pending: int = 16
    setup_settings: dict | None = field(default=None, repr=False)

    def __post_init__(self):
        for key in ("connect_timeout", "admission_timeout", "bootstrap_timeout", "ack_timeout",
                    "close_timeout", "ping_interval", "ping_timeout", "backoff_initial", "backoff_max",
                    "capacity_min"):
            value = getattr(self, key)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value < float("inf"):
                raise ValueError("invalid transport timeout/backoff")
        if self.backoff_initial > self.backoff_max or self.capacity_min < 10:
            raise ValueError("invalid reconnect bounds")
        if self.command_retries not in (0, 1) or type(self.max_pending) is not int or self.max_pending < 1:
            raise ValueError("invalid command bounds")

    @property
    def endpoint_issue(self) -> str | None:
        try:
            url = urlsplit(self.url)
            if (url.scheme not in ("ws", "wss") or not url.hostname or url.port == 0
                    or any(c in self.url for c in "?#@\\")
                    or any(ord(c) <= 32 or ord(c) == 127 for c in self.url)):
                return "invalid_endpoint"
            if url.path != p.WEBSOCKET_PATH:
                return "legacy_endpoint_requires_migration"
        except (TypeError, ValueError):
            return "invalid_endpoint"
        return None


class _SameEndpointConnect(connect):
    def process_redirect(self, exc):
        # The configured endpoint, HTTP preflight and WebSocket must agree.
        # Never follow a redirect, even within the same origin.
        return exc


class _NoWireDebug(logging.LoggerAdapter):
    def isEnabledFor(self, level):
        # websockets DEBUG logs the text frames, including admin.authenticate.
        return level > logging.DEBUG and super().isEnabledFor(level)


class ConfigTransportError(RuntimeError):
    """Safe error code, without wire content."""


Bootstrap = Callable[["V2STTSession", SessionBinding], Awaitable[None]]


class V2STTSession:
    """Bounded socket lifecycle with typed, receive-ordered publication.

    A bootstrap is required: absence stops after admission and sends no PCM
    or user command. The service must complete required configuration via
    bootstrap_command; failed acks must raise. No implicit settings success.
    """

    def __init__(self, config: V2TransportConfig | None = None, *, bootstrap: Bootstrap | None = None,
                 prepare=None, connector=_SameEndpointConnect, jitter=random.uniform, observability=NULL_INGRESS):
        self.config = config or V2TransportConfig()
        self.bootstrap = bootstrap
        # AP070 metadata/profile admission runs on the core loop before Hello.
        # A returned config is per connection; desired run pauses stay separate.
        self.prepare = prepare
        self._connector, self._jitter = connector, jitter
        self._observe = ClientEventEmitter(observability, component="connection")
        self.client_run_id = CLIENT_RUN_ID
        self.generation = 0
        self.binding: SessionBinding | None = None
        self.attempted_url: str | None = None
        self.status = TransportStatus(V2TransportState.CLOSED, 0)
        self.on_status: Callable[[TransportStatus], None] | None = None
        self.on_accepted: Callable[[SessionBinding], None] | None = None
        self.on_message: Callable[[SessionBinding, p.Event | p.Snapshot], None] | None = None
        self.on_completion: Callable[[CommandCompletion], None] | None = None
        self.on_rejected: Callable[[p.HandshakeRejected], None] | None = None
        self.on_lost: Callable[[SessionBinding], None] | None = None
        self.on_protocol_fault: Callable[[SessionBinding], None] | None = None
        self.domain_ready: Callable[[], bool] | None = None
        self.await_domain_ready: Bootstrap | None = None
        self.validate_admission: Callable[[p.HelloAccepted], None] | None = None
        self._ws = None
        self._tracker: CommandTracker | None = None
        self._config_pending = {}
        self._configuring_settings = None
        self._runner: asyncio.Task | None = None
        self._receiver: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._issue = self._latest_issue = None
        self._reconnect_reason = ""
        self._attempt = 0
        self._desired_suppression = (self.config.suppress_manual, self.config.suppress_wake_word)
        self._closing_activation = None

    @property
    def is_ready(self):
        return self.status.state == V2TransportState.READY and self.binding is not None

    @property
    def pending_count(self):
        return (self._tracker.pending_count if self._tracker else 0) + len(self._config_pending)

    def set_desired_suppression(self, manual: bool, wake_word: bool):
        """Run-memory intent only; never an optimistic server confirmation."""
        if type(manual) is not bool or type(wake_word) is not bool:
            raise ValueError("suppression must be boolean")
        self._desired_suppression = (manual, wake_word)

    def _state(self, state, reason="", delay=None, *, retry=RetryActivity.IDLE):
        self.status = TransportStatus(state, self.generation, reason or (
            self._issue.code if self._issue else ""), delay, self._issue, retry, self._latest_issue)
        details = {"state": str(state), "reason": self.status.reason,
                   "retryDelay": delay, "retry": retry}
        if self._issue:
            details["issue"] = self._issue.log_details()
        if self._latest_issue and self._latest_issue != self._issue:
            details["latestIssue"] = self._latest_issue.log_details()
        self._observe.system("client.v2.transport_state", generation=self.generation,
                             details=details)
        if self.on_status:
            self.on_status(self.status)

    def _current(self, binding):
        return binding is not None and binding is self.binding and not self._stop.is_set()

    def _record_issue(self, issue):
        self._latest_issue = issue
        if (self._issue is None or self._issue.severity != Severity.ERROR
                or issue.severity == Severity.ERROR):
            # A close-only refusal on a later attempt confirms the same fault
            # but may carry less evidence than its preceding refusal frame.
            if (self._issue and self._issue.code == issue.code and self._issue.check == issue.check
                    and issue.close_code in (4406, 4409) and self._issue.close_code is None):
                return
            self._issue = issue

    def _passed(self, check):
        changed = False
        if self._issue and self._issue.check == check:
            self._issue = None
            changed = True
        if self._latest_issue and self._latest_issue.check == check:
            self._latest_issue = None
            changed = True
        return changed

    def confirm_resync(self, generation):
        if (self.is_ready and generation == self.generation and self._issue
                and self._issue.check == Check.STREAM):
            self._passed(Check.STREAM)
            self._state(V2TransportState.READY)

    def confirm_preflight_metadata(self):
        if self.status.state == V2TransportState.CONNECTING and self._passed(Check.METADATA):
            self._state(V2TransportState.CONNECTING, retry=RetryActivity.ATTEMPTING)

    def fail_core(self):
        self._issue = self._latest_issue = ConnectionIssue(Check.CORE, "core_failure")
        self._state(V2TransportState.BLOCKED)

    async def run(self):
        if self._runner is not None:
            raise RuntimeError("transport already running")
        self._runner = asyncio.current_task()
        self._stop.clear()
        self._issue = self._latest_issue = None
        self.attempted_url = None
        self._attempt = 0
        try:
            while not self._stop.is_set():
                try:
                    await self._connection()
                except ConnectionFailure as exc:
                    failure = exc
                except _UPGRADE_STATUS_ERRORS as exc:
                    failure = http_failure(Check.UPGRADE, exc.response.status_code, route=p.WEBSOCKET_PATH)
                except InvalidMessage as exc:
                    if isinstance(exc.__cause__, (OSError, EOFError)):
                        failure = self._temporary(Check.UPGRADE, "network_lost")
                    else:
                        failure = ConnectionFailure(ConnectionIssue(Check.UPGRADE, "invalid_websocket_handshake"))
                except _INVALID_HANDSHAKES:
                    failure = ConnectionFailure(ConnectionIssue(Check.UPGRADE, "invalid_websocket_handshake"))
                except _INVALID_PROXIES:
                    failure = ConnectionFailure(ConnectionIssue(Check.ENDPOINT, "invalid_proxy"), can_retry=False)
                except InvalidURI:
                    failure = ConnectionFailure(ConnectionIssue(Check.ENDPOINT, "invalid_endpoint",
                                                                settings_action=True), can_retry=False)
                except ConnectionClosed as exc:
                    failure = self._closed_failure(exc)
                except p.HandshakeVersionError as exc:
                    failure = ConnectionFailure(ConnectionIssue(Check.HELLO, "protocol_incompatible",
                        server=build_identity(exc.server_version, exc.server_commit, protocol=exc.version),
                        server_protocols=(exc.version,)))
                except p.ProtocolError:
                    failure = ConnectionFailure(ConnectionIssue(
                        Check.HELLO if self.binding is None else Check.STREAM, "invalid_server_protocol"))
                except ssl.SSLCertVerificationError:
                    failure = ConnectionFailure(ConnectionIssue(Check.UPGRADE, "tls_verification_failed"))
                except TimeoutError:
                    check = self._current_check()
                    failure = self._temporary(check, "hello_timeout" if check == Check.HELLO else "connection_timeout")
                except TransportLost:
                    failure = self._temporary(self._current_check(), "network_lost")
                except OSError as exc:
                    # AP-FINAL-CONNECTION-R03: DNS, refused, unreachable, reset
                    # and TLS handshake are distinguishable while connecting;
                    # an established connection that drops stays network_lost.
                    check = self._current_check()
                    if check == Check.UPGRADE:
                        failure = network_failure(check, exc, route=p.WEBSOCKET_PATH)
                    else:
                        failure = self._temporary(check, "network_lost")
                else:
                    failure = self._temporary(Check.STREAM, "network_lost")
                if self._stop.is_set():
                    break
                self._record_issue(failure.issue)
                delay = self._delay(capacity=failure.capacity) if failure.can_retry else None
                if not failure.can_retry:
                    self._state(V2TransportState.BLOCKED)
                    await self._cleanup()
                    return
                deadline = asyncio.get_running_loop().time() + delay
                self._state(V2TransportState.BACKOFF, delay=delay, retry=RetryActivity.WAITING)
                await self._cleanup()
                try:
                    await asyncio.wait_for(self._stop.wait(), deadline - asyncio.get_running_loop().time())
                except TimeoutError:
                    pass
        finally:
            await self._cleanup()
            if self.status.state != V2TransportState.BLOCKED:
                self._issue = self._latest_issue = None
                self._state(V2TransportState.CLOSED)
            self._runner = None

    def _current_check(self):
        return {
            V2TransportState.CONNECTING: Check.UPGRADE,
            V2TransportState.ACCEPTING: Check.HELLO,
            V2TransportState.CONFIGURING: Check.BOOTSTRAP,
        }.get(self.status.state, Check.STREAM)

    @staticmethod
    def _temporary(check, code, *, close_code=None, capacity=False):
        return ConnectionFailure(ConnectionIssue(check, code, Severity.TEMPORARY, close_code=close_code),
                                 capacity=capacity)

    def _closed_failure(self, exc):
        code = exc.rcvd.code if exc.rcvd is not None else 1006
        refused = {4400: "invalid_hello", 4406: "protocol_incompatible", 4409: "session_rejected"}
        if code in refused:
            return ConnectionFailure(ConnectionIssue(Check.HELLO, refused[code], close_code=code))
        transient = {4408: "hello_timeout", 1013: "capacity_close", 1011: "server_unavailable"}
        return self._temporary(self._current_check(),
            transient.get(code, self._reconnect_reason or "network_lost"),
            close_code=code if code in (1000, 1001, 1006, *transient) else None, capacity=code == 1013)

    def _delay(self, *, capacity=False):
        base = min(self.config.backoff_max, self.config.backoff_initial * 2 ** min(self._attempt, 16))
        self._attempt = min(self._attempt + 1, 16)
        delay = min(self.config.backoff_max, base * self._jitter(.7, 1.3))
        return max(self.config.capacity_min, delay) if capacity else delay

    async def _connection(self):
        self.generation += 1
        c = self.config
        self._reconnect_reason = ""
        if c.endpoint_issue:
            raise ConnectionFailure(ConnectionIssue(Check.ENDPOINT, c.endpoint_issue, settings_action=True),
                                    can_retry=False)
        self.attempted_url = c.url
        self._state(V2TransportState.CONNECTING, retry=RetryActivity.ATTEMPTING)
        if self.prepare is not None:
            try:
                c = await asyncio.wait_for(self.prepare(self), c.bootstrap_timeout)
            except TimeoutError:
                raise self._temporary(Check.METADATA, "connection_timeout") from None
            except ValueError:
                raise ConnectionFailure(ConnectionIssue(Check.PROFILE, "profile_repair_required",
                                                        settings_action=True)) from None
            if not isinstance(c, V2TransportConfig) or c.endpoint_issue or c.url != self.config.url:
                raise ConnectionFailure(ConnectionIssue(Check.CORE, "core_failure"), can_retry=False)
            if self._passed(Check.PROFILE):
                self._state(V2TransportState.CONNECTING, retry=RetryActivity.ATTEMPTING)
        try:
            hello = p.build_hello(clientVersion=c.client_version, clientCommit=c.client_commit,
                clientRunId=self.client_run_id, manual=c.manual, wakeWord=c.wake_word,
                wakeWordIds=None if c.wake_word_ids is None else list(c.wake_word_ids),
                suppressManual=True, suppressWakeWord=True, settings=c.setup_settings)
        except (p.ProtocolError, TypeError):
            raise ConnectionFailure(ConnectionIssue(Check.PROFILE, "invalid_local_hello",
                                                    settings_action=True)) from None
        self._ws = await asyncio.wait_for(self._connector(
            c.url, open_timeout=c.connect_timeout, close_timeout=c.close_timeout,
            ping_interval=c.ping_interval, ping_timeout=c.ping_timeout,
            max_size=4 * 1024 * 1024, max_queue=16,
            logger=_NoWireDebug(logging.getLogger("websockets.client"), {})), c.connect_timeout)
        self._passed(Check.UPGRADE)
        self._state(V2TransportState.ACCEPTING, retry=RetryActivity.ATTEMPTING)
        await asyncio.wait_for(self._ws.send(p.encode_client_message(hello)), c.ack_timeout)
        accepted = p.decode_server_message(await asyncio.wait_for(self._ws.recv(), c.admission_timeout))
        if isinstance(accepted, p.HandshakeRejected):
            if self.on_rejected:
                self.on_rejected(accepted)
            raise handshake_refusal(accepted)
        if not isinstance(accepted, p.HelloAccepted):
            raise p.ProtocolError("expected hello.accepted")
        if self.validate_admission is not None:
            self.validate_admission(accepted)
        binding = self.binding = SessionBinding(self.generation, accepted)
        self._tracker = CommandTracker(binding.session_id, binding.generation,
                                       ack_timeout=c.ack_timeout, retries=c.command_retries,
                                       max_pending=c.max_pending, on_completion=self._completion)
        self._tracker.observe(accepted.snapshot.stateVersion, accepted.snapshot.settingsRevision)
        self._passed(Check.HELLO)
        self._state(V2TransportState.CONFIGURING, retry=RetryActivity.ATTEMPTING)
        if self.on_accepted:
            self.on_accepted(binding)
        self._receiver = asyncio.create_task(self._receive(binding, self._ws), name="v2-receive")
        if self.bootstrap is None:
            raise ConnectionFailure(ConnectionIssue(Check.CORE, "bootstrap_service_required"), can_retry=False)
        configuring = asyncio.create_task(self._configure(binding), name="v2-bootstrap")
        try:
            done, _ = await asyncio.wait((configuring, self._receiver), return_when=asyncio.FIRST_COMPLETED)
            if self._receiver in done:
                await self._receiver
            await configuring
            if not self._current(binding):
                raise TransportLost("transport_lost")
            self._attempt = 0
            self._passed(Check.BOOTSTRAP)
            self._passed(Check.STREAM)
            self._state(V2TransportState.READY)
            await self._receiver
        finally:
            configuring.cancel()
            await asyncio.gather(configuring, return_exceptions=True)

    async def _configure(self, binding):
        try:
            self._configuring_settings = binding
            try:
                await asyncio.wait_for(self.bootstrap(self, binding), self.config.bootstrap_timeout)
            finally:
                self._configuring_settings = None
            if not self._current(binding):
                raise TransportLost("transport_lost")
            # A run-pause change during the ack wait must be applied before
            # READY. Keep bootstrap suppression separate from the desired mask.
            async def restore():
                while True:
                    desired = self._desired_suppression
                    completion = await self._command(binding, p.CommandType.SUPPRESSION,
                                                     manual=desired[0], wakeWord=desired[1])
                    if not completion.ack.accepted:
                        raise self._bootstrap_rejected("suppression_bootstrap_rejected", completion)
                    if desired == self._desired_suppression:
                        return
            await asyncio.wait_for(restore(), self.config.bootstrap_timeout)
            if self.await_domain_ready is not None:
                await asyncio.wait_for(self.await_domain_ready(self, binding), self.config.bootstrap_timeout)
        except (CommandTimeout, TimeoutError):
            # An unknown session mutation must not be sent again on this
            # socket. Recycle the entire session, then bootstrap fresh state.
            if self._tracker:
                self._tracker.close()
            raise self._temporary(Check.BOOTSTRAP, "bootstrap_outcome_unknown") from None
        except (p.ProtocolError, ValueError):
            raise ConnectionFailure(ConnectionIssue(Check.BOOTSTRAP, "bootstrap_configuration_error")) from None

    @staticmethod
    def _bootstrap_rejected(code, completion):
        return ConnectionFailure(ConnectionIssue(Check.BOOTSTRAP, code, detail=str(completion.ack.result)))

    async def _receive(self, binding, ws):
        while self._current(binding):
            frame = await ws.recv()
            if not self._current(binding):
                return
            if not isinstance(frame, str):
                raise p.ProtocolError("server binary frame forbidden")
            try:
                message = p.decode_server_message(frame)
            except p.ProtocolError:
                if self.on_protocol_fault is None:
                    raise
                # An attached mirror degrades and requests an authoritative
                # snapshot. Never publish malformed payload/guessed identities.
                self._record_issue(ConnectionIssue(Check.STREAM, "invalid_server_protocol"))
                self._state(self.status.state, retry=self.status.retry)
                self.on_protocol_fault(binding)
                continue
            self.dispatch(message, binding)

    def dispatch(self, message, binding: SessionBinding) -> bool:
        """Generationguard for socket/test adapters. Unknown unrelated frames ignored."""
        if not self._current(binding) or message is None:
            return False
        if isinstance(message, p.CommandAck):
            return self._tracker.resolve(message, binding.generation)
        if isinstance(message, (p.ConfigReply, p.AdminReply)):
            pending = self._config_pending.get(message.commandId)
            if pending is None or message.sessionId != binding.session_id:
                return False
            expected, operation, target, response = pending
            if (not isinstance(message, expected) or message.operation != operation or response.done()
                    or isinstance(message, p.ConfigReply) and message.target != target
                    and not (message.target is None and message.status >= 400)):
                return False
            response.set_result(message)
            return True
        if isinstance(message, (p.Event, p.Snapshot)):
            if message.sessionId != binding.session_id:
                return False
            self._tracker.observe(message.stateVersion, message.payload.get("settingsRevision"))
            if self.on_message:
                self.on_message(binding, message)
            return True
        raise p.ProtocolError("unexpected handshake after admission")

    def _completion(self, completion):
        if (self.status.state == V2TransportState.CONFIGURING and not completion.ack.accepted
                and completion.ack.result != p.AckResult.SETTINGS_REVISION_CONFLICT):
            # A Close may already be queued behind this Ack and win the race
            # against the bootstrap coroutine. Keep the concrete refusal.
            code = ("suppression_bootstrap_rejected" if completion.command.type == p.CommandType.SUPPRESSION
                    else "configuration_command_rejected")
            self._record_issue(self._bootstrap_rejected(code, completion).issue)
        if completion.ack.result == p.AckResult.CLOSING_INPUT:
            self._closing_activation = completion.command.payload.get("activationId")
        self._observe.audit("client.v2.command_completed", generation=completion.generation,
                            session_id=completion.ack.sessionId, command_id=completion.ack.commandId,
                            details={"result": str(completion.ack.result), "projectable": completion.projectable})
        if self.on_completion:
            self.on_completion(completion)

    async def _command(self, binding, kind, **fields):
        if not self._current(binding):
            raise TransportLost("transport_lost")
        if kind == p.CommandType.ACTIVATION and self.domain_ready is not None and not self.domain_ready():
            raise TransportLost("activation mirror is resyncing")
        tracker, ws = self._tracker, self._ws
        if any(key in fields for key in ("commandId", "sessionId", "protocolVersion", "type")):
            raise p.ProtocolError("command envelope is owned by transport")
        if (kind == p.CommandType.ACTIVATION and fields.get("action") == "refresh"
                and fields.get("activationId") == self._closing_activation):
            raise TransportLost("refresh is blocked for closing input")
        command = p.build_command(kind, binding.session_id, **fields)
        async def guarded_send(wire):
            if not self._current(binding):
                raise TransportLost("transport_lost")
            if kind == p.CommandType.ACTIVATION and self.domain_ready is not None and not self.domain_ready():
                raise TransportLost("activation mirror is resyncing")
            await ws.send(wire)
        # A bootstrap mutation with an unknown outcome requires a new session.
        retry = self.status.state != V2TransportState.CONFIGURING or kind == p.CommandType.SNAPSHOT_REQUEST
        return await tracker.request(command, guarded_send, retry=retry)

    async def reconnect(self, binding: SessionBinding, reason: str, *, issue=None):
        """Recycle only the current socket after a mirror loss/timeout finding."""
        if not self._current(binding):
            return
        if self._tracker:
            self._tracker.close()
        if issue is not None:
            self._record_issue(issue)
        self._reconnect_reason = reason
        self._state(V2TransportState.BACKOFF, reason, retry=RetryActivity.ATTEMPTING)
        await self._close_socket()

    async def bootstrap_command(self, binding, kind, *, allow_rejection=False, **fields):
        if self.status.state != V2TransportState.CONFIGURING or kind not in (
                p.CommandType.AUDIO_AVAILABILITY, p.CommandType.SETTINGS_PATCH, p.CommandType.SNAPSHOT_REQUEST):
            raise TransportLost("command is not permitted during bootstrap")
        completion = await self._command(binding, kind, **fields)
        if completion.ack.result == p.AckResult.INTERNAL_ERROR:
            raise self._bootstrap_rejected("configuration_command_rejected", completion)
        if not completion.ack.accepted and not (allow_rejection and kind == p.CommandType.SETTINGS_PATCH):
            raise self._bootstrap_rejected("configuration_command_rejected", completion)
        return completion

    async def request(self, kind, *, binding: SessionBinding | None = None, **fields):
        current = self.binding if binding is None else binding
        if not self.is_ready or not self._current(current):
            raise TransportLost("transport is not ready for commands")
        # Callers cannot supply IDs or session envelopes: every logical command
        # gets a new UUID. Retries exist only inside this request's tracker.
        if any(key in fields for key in ("commandId", "sessionId", "protocolVersion", "type")):
            raise p.ProtocolError("command envelope is owned by transport")
        try:
            desired_at_send = self._desired_suppression
            completion = await self._command(current, kind, **fields)
            if (kind == p.CommandType.SUPPRESSION and completion.ack.accepted
                    and self._desired_suppression == desired_at_send):
                self._desired_suppression = (fields["manual"], fields["wakeWord"])
            return completion
        except (CommandTimeout, TimeoutError, asyncio.CancelledError, OSError, ConnectionClosed):
            # Outcome is uncertain: invalidate synchronously before queued callers
            # can send another mutation. Reconnect never resends the old command.
            if self._current(current):
                if self._tracker:
                    self._tracker.close()
                self._reconnect_reason = "command_outcome_unknown"
                self._state(V2TransportState.BACKOFF, self._reconnect_reason, retry=RetryActivity.ATTEMPTING)
                await self._close_socket()
            raise

    def config_session_available(self, binding):
        return self._current(binding) and (self.is_ready or (
            self.status.state == V2TransportState.CONFIGURING
            and self._configuring_settings is binding
            and all(binding.accepted.snapshot.payload.get("trigger", {}).get(
                "suppressed", {}).get(name) is True for name in ("manual", "wakeWord"))))

    async def config_exchange(self, binding, kind, operation, *, target=None, admin_key=None, **fields):
        """One exchange on the admitted socket, independent of STT command replay."""
        bootstrap = kind == "config.request" and target == "session" and admin_key is None
        def available():
            return self.config_session_available(binding) if bootstrap else self.is_ready and self._current(binding)
        if not available():
            raise ConfigTransportError("transport_unavailable")
        if kind not in ("config.request", "admin.authenticate", "admin.logout"):
            raise p.ProtocolError("unknown config channel request")
        if kind not in binding.accepted.payload.get("features", ()):
            raise ConfigTransportError("config_feature_unavailable")
        if self.pending_count >= self.config.max_pending:
            raise ConfigTransportError("config_queue_full")
        if {"commandId", "sessionId", "protocolVersion", "type", "adminKey"} & fields.keys():
            raise p.ProtocolError("config envelope is owned by transport")
        if admin_key is not None:
            address = urlsplit(self.config.url)
            if address.scheme != "wss" and address.hostname not in ("127.0.0.1", "localhost", "::1"):
                raise ConfigTransportError("tls_required")
        command_id = p.new_id()
        payload = dict(fields, type=kind, protocolVersion=p.PROTOCOL_VERSION,
                       sessionId=binding.session_id, commandId=command_id)
        expected = p.AdminReply
        if kind == "config.request":
            expected = p.ConfigReply
            payload.update(operation=operation, target=target)
        if admin_key is not None:
            payload["adminKey"] = admin_key
        wire = json.dumps(payload, allow_nan=False, separators=(",", ":"), ensure_ascii=True)
        del payload, admin_key
        if len(wire) > 256 * 1024:
            raise ConfigTransportError("config_request_too_large")
        response = asyncio.get_running_loop().create_future()
        self._config_pending[command_id] = (expected, operation, target, response)
        try:
            async with asyncio.timeout(self.config.ack_timeout):
                try:
                    await self._ws.send(wire)
                finally:
                    del wire
                result = await response
                if result is None or not available():
                    raise ConfigTransportError("config_outcome_unknown")
                return result
        except (TimeoutError, OSError, ConnectionClosed):
            raise ConfigTransportError("config_outcome_unknown") from None
        finally:
            self._config_pending.pop(command_id, None)

    async def send_audio(self, pcm: bytes, sample_rate: int, channels: int = 1,
                         frames: int | None = None, *, binding: SessionBinding | None = None) -> bool:
        current = self.binding if binding is None else binding
        if not self.is_ready or not self._current(current):
            return False
        # No audio queue here; AP040 owns the bounded capture/send adapter.
        wire = p.encode_audio_packet(pcm, sample_rate, channels, frames)
        try:
            await asyncio.wait_for(self._ws.send(wire), self.config.ack_timeout)
        except (TimeoutError, asyncio.CancelledError, OSError, ConnectionClosed):
            if self._current(current):
                if self._tracker:
                    self._tracker.close()
                self._reconnect_reason = "audio_send_failed"
                self._state(V2TransportState.BACKOFF, self._reconnect_reason, retry=RetryActivity.ATTEMPTING)
                await self._close_socket()
            raise
        return self._current(current)

    async def _close_socket(self):
        ws = self._ws
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(), self.config.close_timeout)
            except (TimeoutError, OSError, ConnectionClosed):
                transport = getattr(ws, "transport", None)
                if transport is not None:
                    transport.abort()

    async def _cleanup(self):
        binding, self.binding = self.binding, None
        for _, _, _, response in self._config_pending.values():
            if not response.done():
                # Set a value so a simultaneous failed send cannot orphan an
                # unhandled Future exception.
                response.set_result(None)
        if self._tracker:
            self._tracker.close()
        if self._receiver:
            self._receiver.cancel()
            await asyncio.gather(self._receiver, return_exceptions=True)
            self._receiver = None
        await self._close_socket()
        self._ws = None
        self._tracker = None
        self._closing_activation = None
        if binding and self.on_lost:
            self.on_lost(binding)

    async def stop(self):
        self._stop.set()
        runner = self._runner
        if runner and runner is not asyncio.current_task():
            if self.status.state != V2TransportState.STOPPING:
                self._issue = self._latest_issue = None
                self._state(V2TransportState.STOPPING)
                runner.cancel()
            await asyncio.shield(asyncio.gather(runner, return_exceptions=True))
        elif self.status.state == V2TransportState.BLOCKED:
            self._issue = self._latest_issue = None
            self._state(V2TransportState.CLOSED)
