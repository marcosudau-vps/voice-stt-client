"""Desktop composition: one V2 session, mirror and set of side-effect owners.

Mutable services live on the existing asyncio core loop. No Qt dependency.
Only the device, HTTP/socket and Windows injection boundaries are injectable.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import inspect
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .activation_mirror import FinalResult, MirrorView
from .config import AppConfig
from .controller import CommandResult
from .audio_capture import AudioCapture
from .feedback_reducer import FeedbackEngine
from .final_results import V2ResultService
from .history import TranscriptHistoryManager
from .observability.adapters.client_events import ClientEventEmitter
from .observability.adapters.server_live import ServerLiveAdapter
from .observability.ingress import NULL_INGRESS
from .reinsertion import TranscriptReinsertionService
from .session_coordinator import DualSessionCoordinator
from .command_tracker import CommandFailure, TransportLost
from .server_metadata import (ServerMetadata, SessionScope, build_identity,
    display_endpoint, parse_model_health)
from .settings_service import SettingsService, SettingsHTTP, SettingsError
from .settings_ui_service import ApplyChoice, SettingsUISession, apply_context
from .text_injector import TextInjectionQueue, CtypesWindowsInjectionBackend
from .v2_controls import ControlConfig, ControlIntent, ControlSlot
from .v2_server_switch import (PROBE_TIMEOUT, ServerProbeResult, ServerSwitchResult,
    normalize_server_candidate, probe_server_candidate, same_endpoint)
from .v2_feedback import V2FeedbackConnection
from .v2_media import V2MediaConnection
from .v2_mirror import V2MirrorConnection
from .v2_profile import V2Profile, migrate_profile
from .v2_connection_diagnosis import ConnectionCheck, ConnectionFailure, ConnectionIssue, ConnectionSeverity
from .v2_transport import TransportStatus, V2STTSession, V2TransportConfig, V2TransportState
from .version import __version__

logger = logging.getLogger('controller')


def backup_v1_profile(path):
    """Preserve the actual override bytes without a provisional config write."""
    path = Path(path)
    backup = path.with_name(path.name + '.pre-v2.bak')
    if path.exists() and not backup.exists():
        with backup.open('xb') as handle:
            handle.write(path.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())


def v2_endpoint(url):
    """Migrate the known V1 route; retain origin, reject arbitrary routes.

    V1 query parameters describe legacy session wishes and have no V2 effect.
    New trigger/settings wishes come exclusively from the versioned profile.
    """
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError):
        return url
    if parts.path == '/ws/transcribe':
        return urlunsplit(parts._replace(path='/ws/v2', query=''))
    return url


def runtime_profile(config):
    raw = getattr(config, '_v2_migration_source', None)
    try:
        return migrate_profile(raw if raw is not None else asdict(config))
    except (AttributeError, TypeError, ValueError):
        # Keep the original configuration for repair without opening a
        # session or registering default hotkeys for an unreadable profile.
        return V2Profile(controls=asdict(ControlConfig(enabled=False)),
                         unresolved={'v2_profile': 'unreadable_profile'})


def runtime_controls(profile):
    try:
        return ControlConfig(**profile.controls)
    except (TypeError, ValueError):
        return ControlConfig(enabled=False)


@dataclass(frozen=True)
class RuntimeView:
    generation: int
    session_id: str | None
    transport: str
    reason: str
    ready: bool
    closing: bool
    mirror: MirrorView
    controls: ControlConfig
    endpoint: str | None = None
    server_metadata: ServerMetadata | None = None
    microphone_name: str | None = None
    microphone_default: bool = True
    microphone_muted: bool = False
    recovery_required: bool = False
    publication: int = 0
    confirmed_finals: tuple[FinalResult, ...] = field(default=(), repr=False)
    connection: TransportStatus | None = None
    configured_endpoint: str | None = None
    attempted_endpoint: str | None = None
    confirmed_endpoint: str | None = None
    microphone_unavailable: bool = False

    @property
    def connection_issue(self) -> ConnectionIssue | None:
        if self.recovery_required:
            return ConnectionIssue(ConnectionCheck.ENDPOINT, "endpoint_restore_failed", settings_action=True)
        return self.connection.issue if self.connection else None

    @property
    def connection_error(self) -> bool:
        return bool(self.connection_issue and self.connection_issue.severity == ConnectionSeverity.ERROR)

    @property
    def scope(self) -> SessionScope | None:
        if self.session_id is None:
            return None
        return SessionScope(self.endpoint, self.generation, self.session_id)


class V2Runtime:
    def __init__(self, config: AppConfig, *, connector=None, http=None, audio=None,
                 backend=None, history_manager=None, observability=NULL_INGRESS,
                 persist_profile=None, transport_config=None, http_factory=None,
                 switch_timeout=45, switch_wait_timeout=30, probe_timeout=PROBE_TIMEOUT):
        self.config = deepcopy(config)
        # AP-04A: candidate/origin HTTP is a fresh SettingsHTTP per origin.
        # Only the HTTP boundary is injectable; switch logic is not.
        self._http_factory = http_factory or SettingsHTTP
        self.persist_server = None
        self.switch_timeout, self.switch_wait_timeout = switch_timeout, switch_wait_timeout
        self.probe_timeout = probe_timeout
        self._switch_lock = asyncio.Lock()
        # R01: old endpoint (A) a failed rollback could not fully rebind yet;
        # the transport stays stopped until reconnect/switch restores it.
        self._restore_pending = None
        self._settings_leases = []
        self.observability = observability
        self._observe = ClientEventEmitter(observability, component='controller')
        self.on_snapshot_change = self.on_feedback_event = self.on_feedback_decision = None
        self._publication = 0
        self._confirmed_finals = []
        self.on_text = self.on_transport_change = None
        self.persist_profile = persist_profile
        self._loop = None
        self._stop = asyncio.Event()
        self._shutdown_task = None
        self._runner = None
        self._transport_failed = asyncio.Event()
        self._commands = set()
        self._transactions = set()
        self._closing = False
        self.is_running = False
        self._initial_auto_start = False
        self._auto_start_task = None
        self._issues = set()
        self._apply_lock = asyncio.Lock()
        self.cleanup_errors = []
        profile = runtime_profile(config)
        tc = transport_config or V2TransportConfig(url=v2_endpoint(config.server.url),
            client_version=__version__, backoff_initial=config.server.reconnect_min_delay,
            backoff_max=config.server.reconnect_max_delay,
            capacity_min=max(10, config.server.server_busy_min_delay))
        self.session = V2STTSession(tc, observability=observability,
            **({'connector': connector} if connector else {}))
        self.mirror = V2MirrorConnection(self.session)
        self.settings = SettingsService(self.session, profile, http=http)
        self.settings.on_report = self._settings_report
        self._model_scope = self._model_health = self._model_task = None
        self.audio = audio or AudioCapture(config.audio, observability=observability)
        self.logs = DualSessionCoordinator(replace(config.server, url=tc.url),
            config.event_stream, observability=observability)
        self.logs.on_observation = ServerLiveAdapter(observability)
        self.media = V2MediaConnection(self.session, self.audio, logs=self.logs,
            settings_bootstrap=self._bootstrap)
        from .v2_controls import V2ControlService
        self.controls = V2ControlService(self.session, self.mirror,
            config=runtime_controls(profile), audio_ready=lambda: self.media.audio_available)
        self.history = history_manager or TranscriptHistoryManager(config.history)
        self.queue = TextInjectionQueue(config, self.history,
            backend if backend is not None else CtypesWindowsInjectionBackend(),
            observability=observability)
        self.reinsertion = TranscriptReinsertionService(self.history, self.queue)
        self.results = V2ResultService(self.history, self.queue, self.mirror)
        self.results.on_result = self._result
        self.results.on_attempt_result = self._attempt
        # Result consumer is attached first. Every emitted final is reserved
        # before the corresponding feedback decision reaches Qt.
        self.mirror.on_reduction = self._chain(self.mirror.on_reduction, self._reduction)
        self.feedback = FeedbackEngine(config.feedback_mappings, runtime_view=self.get_snapshot)
        self.media.on_audio_availability = self._refresh_feedback
        self.feedback_port = V2FeedbackConnection(self.mirror, self.feedback,
            observability=observability)
        self.feedback_port.on_decision = self._decision
        self.logs.on_context_change = self._log_context
        self.logs.on_event = self._log_event
        self.session.on_status = self._chain(self.session.on_status, self._status)
        self.session.on_lost = self._chain(self.session.on_lost, self._metadata_lost)
        observability.register_aggregate_source('client.audio.stream_stats',
            self._audio_stats, component='audio')

    @staticmethod
    def _chain(previous, callback):
        def receive(value):
            if previous:
                previous(value)
            callback(value)
        return receive

    @property
    def is_closing(self):
        return self._closing

    @property
    def is_ready(self):
        b, v = self.session.binding, self.mirror.mirror.view
        return bool(not self._closing and self.session.is_ready and b and v.operations_ready
                    and self.session.status.issue is None
                    and not v.snapshot_pending and (v.generation, v.session_id) == (b.generation, b.session_id))

    def get_snapshot(self):
        b = self.session.binding
        endpoint = display_endpoint(self.session.config.url)
        mirror = self.mirror.mirror.view
        metadata = None
        if b is not None:
            scope = SessionScope(endpoint, b.generation, b.session_id)
            hello = b.accepted.payload
            catalog = self.settings.current_catalog(b)
            names = ()
            if catalog is not None and catalog.revision == mirror.capabilities.get('catalogRevision'):
                names = tuple((word_id, catalog.entries[word_id]['displayName'])
                              for word_id in mirror.effective_settings.get('wakeWord.selection', ())
                              if word_id in catalog.entries)
            identity = build_identity(hello.get('serverVersion'), hello.get('serverCommit'),
                                      protocol=hello.get('protocolVersion'))
            metadata = ServerMetadata(scope, identity, names,
                                      self._model_health if scope == self._model_scope else None)
        microphone_name = (getattr(self.audio, 'device_name', None)
                           if self.media.audio_available else None)
        ready = self.is_ready
        return RuntimeView(self.session.generation, b.session_id if b else None,
            self.session.status.state.value, self.session.status.reason,
            ready, self._closing, mirror, self.controls.config, endpoint, metadata,
            microphone_name, self.config.audio.device is None, self.media.hardware_muted,
            self._restore_pending is not None, connection=self.session.status,
            configured_endpoint=display_endpoint(self.config.server.url, configured=True),
            attempted_endpoint=display_endpoint(self.session.attempted_url),
            confirmed_endpoint=endpoint if ready else None,
            microphone_unavailable=self.media.device_unavailable)

    def _settings_report(self, _report):
        self._publish()

    def _metadata_lost(self, _binding):
        if self._model_task is not None:
            self._model_task.cancel()
        self._model_scope = self._model_health = None

    def _read_session_metadata(self):
        binding = self.session.binding
        endpoint = self.session.config.url
        scope = SessionScope(display_endpoint(endpoint), binding.generation, binding.session_id)
        if scope == self._model_scope:
            return
        self._model_scope, self._model_health = scope, None
        http = self.settings.http

        async def load():
            try:
                response = await asyncio.wait_for(http.request('GET', '/health'), 5)
            except (SettingsError, OSError, TimeoutError):
                return
            if (response.status == 200 and not self._closing and self.session.binding is binding
                    and self.session.config.url == endpoint and self.settings.http is http):
                self._model_health = parse_model_health(response.body)
                self._publish()

        self._model_task = asyncio.create_task(load(), name='v2-session-model-health')

    def _publish(self, confirmed_finals=()):
        if self.on_snapshot_change:
            self._publication += 1
            self.on_snapshot_change(replace(self.get_snapshot(), publication=self._publication,
                                            confirmed_finals=confirmed_finals))

    def _reduction(self, reduction):
        # Results has already reserved, verified and reported the finals of this reduction.
        finals = tuple(self._confirmed_finals)
        self._confirmed_finals.clear()
        self._publish(finals)
        if self._initial_auto_start and self.is_ready and self.media.audio_available:
            self._initial_auto_start = False
            self._auto_start_task = asyncio.create_task(self.primary_dictation_action())

    def _status(self, status):
        if status.state == V2TransportState.READY and self.session.binding is not None:
            self._read_session_metadata()
        self._publish()
        self._refresh_feedback()
        if self.on_transport_change:
            self.on_transport_change(status)

    def _decision(self, decision):
        if self.on_feedback_decision:
            self.on_feedback_decision(decision)

    def _refresh_feedback(self):
        self.feedback_port.refresh_runtime()

    def _log_context(self, context):
        self._decision(self.feedback.update_connection(context.event_state,
            stt_ready=self.session.is_ready, generation=context.generation, session_id=context.session_id))

    async def _log_event(self, context, result):
        # Validated diagnostics only. No log/fallback result or state authority.
        self.feedback.handle_event_stream(result, generation=context.generation, session_id=context.session_id)
        return True

    def _audio_stats(self):
        return dict(self.audio.capture_counters(), **self.media.counters())

    def _issue(self, category, enabled=True):
        self._issues.add(category) if enabled else self._issues.discard(category)
        decision = self.feedback.update_v2_issues(tuple(sorted(self._issues)))
        if decision:
            self._decision(decision)

    def _result(self, outcome):
        if outcome.status != 'deduplicated':
            self._confirmed_finals.append(outcome.final)
        if outcome.status in ('history_unavailable', 'failed'):
            self._issue('history_unavailable')
        elif outcome.status == 'queue_unavailable':
            self._issue('injection_failed')

    def _attempt(self, attempt):
        # Queue callbacks run on its Windows worker; marshal back before mutation.
        if self._loop is not None and not self._loop.is_closed() and not self._closing:
            self._loop.call_soon_threadsafe(self._issue, 'injection_failed', attempt.status != 'command_sent')

    async def _bootstrap(self, session, binding):
        await self.settings.bootstrap(session, binding)
        # Metadata has resolved aliases. Persist migration before READY/PCM,
        # preserving original raw bytes via the established backup transaction.
        if self._profile_migration_pending() and not self._switch_lock.locked():
            async def migrate():
                path = getattr(self.config, '_v2_migration_path', getattr(self.config, '_config_source_path', None))
                if path is not None:
                    await asyncio.to_thread(backup_v1_profile, path)
                candidate = deepcopy(self.config)
                candidate.v2_profile = asdict(self.settings.profile)
                candidate.server.url = session.config.url
                if self.persist_profile is not None:
                    await self._persist(self.settings.profile)
                else:
                    await asyncio.to_thread(candidate.save_user)
                    self.config = candidate
                self.controls.config = ControlConfig(**self.settings.profile.controls)
                self.config._needs_profile_persist = False
            try:
                await self._transaction(migrate)
            except (OSError, SettingsError):
                raise ConnectionFailure(ConnectionIssue(ConnectionCheck.BOOTSTRAP,
                    "profile_persistence_failed", settings_action=True)) from None

    def _profile_migration_pending(self):
        return self.config.v2_profile is None or getattr(self.config, '_needs_profile_persist', False)

    async def _persist(self, profile):
        if self.persist_profile is None:
            raise SettingsError('profile_persistence_required')
        if self._switch_lock.locked():
            raise SettingsError('server_switch_in_progress')
        context = self.server_switch_context()
        origin = self.settings.http.origin

        async def commit():
            async with self._apply_lock:
                if self._switch_lock.locked():
                    raise SettingsError('server_switch_in_progress')
                if self.server_switch_context() != context or self.settings.http.origin != origin:
                    raise SettingsError('apply_context_changed')
                value = self.persist_profile(deepcopy(profile))
                if inspect.isawaitable(value):
                    await value
                self.config.v2_profile = asdict(profile)

        await self._transaction(commit)

    async def _transaction(self, operation):
        if self._closing:
            raise SettingsError('core_unavailable')
        task = asyncio.create_task(operation())
        self._transactions.add(task)
        try:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
        finally:
            self._transactions.discard(task)

    def settings_ui_session(self):
        if self._closing:
            raise SettingsError('core_unavailable')
        session = SettingsUISession(self.settings, self.controls, self.mirror,
            persist_profile=self._persist)
        # Leases are origin-bound; a committed switch invalidates all of them.
        self._settings_leases = [s for s in self._settings_leases if s.active] + [session]
        return session

    def request_initial_auto_start(self):
        self._initial_auto_start = True

    async def run(self):
        self._loop = asyncio.get_running_loop()
        self.is_running = True
        failed = False
        try:
            await asyncio.to_thread(self.queue.start)
            self._start_transport()
            stopped = asyncio.create_task(self._stop.wait())
            fatal = asyncio.create_task(self._transport_failed.wait())
            try:
                await asyncio.wait((stopped, fatal), return_when=asyncio.FIRST_COMPLETED)
                failed = self._transport_failed.is_set() and not self._stop.is_set()
            finally:
                for task in (stopped, fatal):
                    task.cancel()
                await asyncio.gather(stopped, fatal, return_exceptions=True)
        except Exception:
            failed = True
        finally:
            await self.shutdown()
            if failed:
                self.session.fail_core()

    async def _control(self, operation):
        if not self.is_ready:
            return CommandResult(False, 'not_ready')
        task = asyncio.current_task()
        self._commands.add(task)
        try:
            result = await operation()
            return CommandResult(bool(result and result.ack.accepted),
                str(result.ack.result) if result else 'action_blocked')
        finally:
            self._commands.discard(task)

    async def press_control(self, slot):
        return await self._control(lambda: self.controls.press(slot))

    async def primary_dictation_action(self):
        return await self.press_control(ControlSlot.PRIMARY)

    toggle_dictation = primary_dictation_action
    start_dictation = primary_dictation_action

    async def stop_dictation(self):
        return await self._control(lambda: self.controls.control('finish'))

    async def cancel_dictation(self):
        return await self._control(lambda: self.controls.control('cancel'))

    def set_microphone_muted(self, muted):
        changed = muted != self.media.hardware_muted
        result = self.media.set_hardware_muted(muted)
        if result and changed:
            self._refresh_feedback()
        return result

    def report_local_feedback(self, event_type, details=None):
        name = getattr(event_type, 'value', event_type)
        category = {'client.sound.failed': 'sound_failed', 'client.led.unavailable': 'led_unavailable'}.get(name)
        if category:
            self._issue(category)
        else:
            self._observe.system(name, details=details or {})

    def reinsert_last(self):
        return self.reinsertion.reinsert_last()

    def reinsert_entry(self, entry_id, *, on_finished=None):
        return self.reinsertion.reinsert_entry(entry_id, on_finished=on_finished)

    def get_recent_entries(self, limit=10):
        return tuple(self.reinsertion.get_recent_entries(limit))

    def delete_history_entry(self, entry_id):
        return self.history.delete_entry(entry_id)

    def clear_history(self):
        return self.history.clear_entries()

    async def reconnect_server(self):
        if self._closing:
            return CommandResult(False, 'core_unavailable')
        if self._switch_lock.locked():
            return CommandResult(False, 'server_switch_in_progress')
        if self._restore_pending is not None:
            # Restoring A's binding is part of the switch transaction.
            async with self._switch_lock:
                return await self._reconnect_current()
        return await self._reconnect_current()

    async def _reconnect_current(self):
        if self._restore_pending is not None:
            failure = await self._restore_endpoint()
            if failure is not None:
                return CommandResult(False, failure)
        v = self.mirror.mirror.view
        if v.input.activation_id or any(a.status == 'draining' for a in v.activations.values()):
            return CommandResult(False, 'apply_choice_required', 'Eingabe oder Ergebnisse offen; V2-Einstellungen verwenden.')
        if self.session.binding:
            await self.session.reconnect(self.session.binding, 'user_reconnect')
        elif self._runner is None or self._runner.done():
            self._start_transport()
        return CommandResult(True, 'reconnecting')

    # -- AP-04A: V2 server switch ------------------------------------------
    #
    # One serialized transaction on the core loop. The existing transport is
    # reused: a new origin is bound only while it is stopped, and its strictly
    # increasing generation invalidates every old binding, pending command,
    # callback, event and snapshot. Persistence follows confirmed admission.

    def server_switch_context(self):
        """Fresh ApplyContext a destructive switch decision must be bound to."""
        binding = self.session.binding
        return apply_context(self.session.generation, binding.session_id if binding else None,
                             self.mirror.mirror.view)

    async def test_server_candidate(self, base_url, route='/ws/v2'):
        """Non-destructive candidate test; never touches session or config."""
        if self._closing:
            return ServerProbeResult(False, 'core_unavailable')
        try:
            candidate = normalize_server_candidate(base_url, route)
        except SettingsError as error:
            return ServerProbeResult(False, 'invalid_candidate', error=error.code)
        task = asyncio.current_task()
        self._commands.add(task)
        try:
            return await self._probe(candidate)
        finally:
            self._commands.discard(task)

    async def _probe(self, candidate):
        try:
            http = self._http_factory(candidate.url)
        except SettingsError as error:
            return ServerProbeResult(False, 'invalid_candidate', candidate=candidate.url, error=error.code)
        return await probe_server_candidate(http, candidate, deepcopy(self.settings.profile),
            current_url=self.session.config.url, timeout=self.probe_timeout)

    async def switch_server(self, base_url, route='/ws/v2', *, context=None, choice=None, drain_choice=None):
        """Explicit, serialized switch to another V2 server.

        ``context`` must be the caller's fresh server_switch_context(). An
        open input needs ``choice`` cancel|finish (defer: nothing changes);
        open result drains need ``drain_choice`` wait|discard. Returns the
        actual end state; failure after the switch began rolls back.
        """
        if self._closing:
            return ServerSwitchResult(False, 'core_unavailable')
        try:
            candidate = normalize_server_candidate(base_url, route)
        except SettingsError as error:
            return ServerSwitchResult(False, 'invalid_candidate', error=error.code)
        if self._switch_lock.locked():
            return ServerSwitchResult(False, 'server_switch_in_progress', candidate=candidate.url)
        task = asyncio.current_task()
        self._commands.add(task)
        result = ServerSwitchResult(False, 'cancelled', candidate=candidate.url)
        try:
            async with self._switch_lock:
                async with self._apply_lock:
                    result = await self._switch(candidate, context, choice, drain_choice)
            return result
        finally:
            self._commands.discard(task)
            binding = self.session.binding
            self._observe.audit('client.connection.server_switch', details=dict(
                status=result.status, success=result.success, error=result.error,
                rollback_error=result.rollback_error, same_endpoint=result.status == 'same_server'),
                session_id=binding.session_id if binding else None, generation=self.session.generation)

    def _switch_result(self, success, status, candidate, **fields):
        binding = self.session.binding
        fields.setdefault('connected_url', self.session.config.url if self.is_ready else None)
        fields.setdefault('persisted_url', self.config.server.url)
        return ServerSwitchResult(success, status, fields.pop('message', None), candidate=candidate.url,
            generation=self.session.generation, session_id=binding.session_id if binding else None, **fields)

    async def _switch(self, candidate, context, choice, drain_choice):
        if self._restore_pending is not None:
            # A failed rollback left the transport stopped; A's binding first.
            failure = await self._restore_endpoint()
            if failure is not None:
                return self._switch_result(False, 'rollback_failed', candidate, error=failure,
                                           rollback_error=failure)
        if same_endpoint(candidate.url, self.session.config.url):
            # A -> A is the existing reconnect, including its open-input guard.
            outcome = await self._reconnect_current()
            return self._switch_result(outcome.success, 'same_server' if outcome.success else outcome.status,
                candidate, message=outcome.message, context=self.server_switch_context())
        try:
            choice = ApplyChoice(choice) if choice is not None else None
        except ValueError:
            return self._switch_result(False, 'invalid_choice', candidate)
        if drain_choice not in (None, 'wait', 'discard'):
            return self._switch_result(False, 'invalid_choice', candidate)
        if any(lease.active and lease._lock.locked() for lease in self._settings_leases):
            return self._switch_result(False, 'settings_busy', candidate)
        probe = await self._probe(candidate)
        if not probe.success:
            status = 'profile_repair_required' if probe.status == 'profile_repair_required' else 'candidate_rejected'
            return self._switch_result(False, status, candidate, probe=probe, error=probe.error, repairs=probe.repairs)
        current = self.server_switch_context()
        # Without an admitted session nothing can be destroyed; only the
        # backoff generation may have advanced since the caller's snapshot.
        unbound = (type(context) is type(current) and context.session_id is None and current.session_id is None
                   and not current.activation_id and not current.drain_ids)
        if context != current and not unbound:
            return self._switch_result(False, 'apply_context_changed', candidate, probe=probe, context=current)
        if current.activation_id and choice is None:
            return self._switch_result(False, 'activation_choice_required', candidate, probe=probe, context=current)
        if choice == ApplyChoice.DEFER:
            # A server is never persisted as an unconfirmed future wish.
            return self._switch_result(False, 'deferred', candidate, probe=probe, context=current)
        if current.drain_ids and drain_choice not in ('wait', 'discard'):
            return self._switch_result(False, 'drain_choice_required', candidate, probe=probe, context=current)
        if self._closing:
            return self._switch_result(False, 'cancelled', candidate, probe=probe)
        try:
            # Before the switch begins: a failure here changes nothing.
            new_http = self._http_factory(candidate.url)
        except SettingsError as error:
            return self._switch_result(False, 'candidate_rejected', candidate, probe=probe, error=error.code)
        except Exception as error:
            logger.warning('Server switch candidate origin unavailable (%s)', type(error).__name__)
            return self._switch_result(False, 'candidate_rejected', candidate, probe=probe,
                                       error='origin_unavailable')
        try:
            await self._quiesce_for_switch(current, choice, drain_choice)
        except SettingsError as error:
            return self._switch_result(False, error.code, candidate, probe=probe, context=self.server_switch_context())
        except (TransportLost, CommandFailure, TimeoutError, OSError):
            return self._switch_result(False, 'apply_context_changed', candidate, probe=probe,
                                       context=self.server_switch_context())
        return await self._rebind_and_connect(candidate, probe, new_http)

    async def _quiesce_for_switch(self, current, choice, drain_choice):
        """Same CANCEL/FINISH/wait/discard semantics as a profile apply."""
        binding = self.session.binding
        if binding is None:
            return  # Not admitted: no input, drain or injection can be open.
        async def settled():
            # A routine snapshot clarification (e.g. after activation.started)
            # is transient; a lost/replaced binding is a changed context.
            while True:
                view = self.mirror.mirror.view
                if self.session.binding is not binding:
                    raise SettingsError('apply_context_changed')
                if self.session.is_ready and view.operations_ready and not view.snapshot_pending:
                    return
                await asyncio.sleep(.02)
        try:
            await asyncio.wait_for(settled(), self.switch_wait_timeout)
        except TimeoutError:
            raise SettingsError('apply_context_changed') from None
        desired = self.controls.pause_view
        desired = (desired.desired_manual, desired.desired_wake_word)
        quiesced = False
        try:
            # No new manual/wake activation may start on A from here on.
            await self.controls.set_pause('manual', True)
            await self.controls.set_pause('wakeWord', True)
            await self.settings.refresh_session(binding)
            allowed = set(current.drain_ids) | {current.activation_id}
            context = self.server_switch_context()
            if context.activation_id != current.activation_id or set(context.drain_ids) - allowed:
                raise SettingsError('apply_context_changed')
            if current.activation_id:
                action = 'cancel' if choice == ApplyChoice.CANCEL else 'finish'
                intent = ControlIntent(current.generation, current.session_id, action, current.activation_id)
                result = await self.controls.control(action, intent=intent)
                if result is None or not result.ack.accepted:
                    raise SettingsError('activation_close_rejected')
            async def wait_safe():
                while True:
                    if self._closing:
                        raise SettingsError('cancelled')
                    if self.session.binding is not binding:
                        raise TransportLost('server switch source lost')
                    v, ctx = self.mirror.mirror.view, self.server_switch_context()
                    if v.input.activation_id not in (None, current.activation_id) or set(ctx.drain_ids) - allowed:
                        raise SettingsError('apply_context_changed')
                    # Finals already reserved stay in the local queue and
                    # are injected exactly once; only server drains matter.
                    if (v.operations_ready and not v.snapshot_pending and v.input.activation_id is None
                            and (drain_choice == 'discard' or not ctx.drain_ids)):
                        return
                    await asyncio.sleep(.02)
            try:
                await asyncio.wait_for(wait_safe(), self.switch_wait_timeout)
            except TimeoutError:
                raise SettingsError('drain_pending_retry') from None
            quiesced = True
        finally:
            if quiesced:
                # Run-memory intent only; the next bootstrap restores it.
                self.controls._desired = desired
                self.session.set_desired_suppression(*desired)
            else:
                await self.controls.set_pause('manual', desired[0])
                await self.controls.set_pause('wakeWord', desired[1])

    async def _stop_transport(self):
        try:
            await self.session.stop()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # A failed stop must not leave the old runner and its binding
            # alive; the error is still reported to the switch transaction.
            logger.warning('Transport stop failed during server switch (%s)', type(error).__name__)
            runner = self._runner
            if runner is not None:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
            raise
        runner = self._runner
        if runner is not None:
            await asyncio.gather(runner, return_exceptions=True)

    def _start_transport(self):
        self._runner = asyncio.create_task(self.session.run(), name='v2-runtime-transport')
        self._runner.add_done_callback(self._transport_finished)

    def _transport_finished(self, task):
        if not task.cancelled() and task.exception() is not None and task is self._runner and not self._closing:
            self._transport_failed.set()

    async def _bind_endpoint(self, transport_config, http, profile, server):
        await self.settings.rebind_origin(http, profile)
        self.session.config = transport_config
        await self.logs.update_config(replace(server, url=transport_config.url), self.config.event_stream)

    async def _await_admission(self, start_generation, timeout):
        """None once the new binding is ready, else a safe failure code."""
        deadline = asyncio.get_running_loop().time() + timeout
        runner = self._runner
        while True:
            if self._closing:
                return 'cancelled'
            status = self.session.status
            if self.is_ready and self.session.generation > start_generation:
                return None
            # BLOCKED ends the runner; a status from before the new run is stale.
            if runner is None or runner.done():
                return status.reason or 'transport_stopped'
            if status.state == V2TransportState.BACKOFF and status.generation > start_generation:
                return (status.latest_issue.code if status.latest_issue else status.reason) or 'connection_failed'
            if asyncio.get_running_loop().time() >= deadline:
                return 'admission_timeout'
            await asyncio.sleep(.02)

    async def _commit_server(self, candidate):
        server = replace(self.config.server, url=candidate.url, health_url=candidate.health_url)
        profile = deepcopy(self.settings.profile)
        if self._profile_migration_pending():
            path = getattr(self.config, '_v2_migration_path', getattr(self.config, '_config_source_path', None))
            if path is not None:
                await asyncio.to_thread(backup_v1_profile, path)
        if self.persist_server is not None:
            value = self.persist_server(deepcopy(server), deepcopy(profile))
            if inspect.isawaitable(value):
                await value
        else:
            new = deepcopy(self.config)
            new.server, new.v2_profile = server, asdict(profile)
            await asyncio.to_thread(new.save_user)
        self.config.server, self.config.v2_profile = server, asdict(profile)
        self.config._needs_profile_persist = False
        self.controls.config = ControlConfig(**profile.controls)

    def _publish_safely(self):
        try:
            self._publish()
        except Exception as error:
            logger.warning('Runtime snapshot publication failed (%s)', type(error).__name__)

    async def _rebind_and_connect(self, candidate, probe, new_http):
        old_tc, old_http = self.session.config, self.settings.http
        old_profile, old_server = deepcopy(self.settings.profile), deepcopy(self.config.server)
        new_server = replace(old_server, url=candidate.url, health_url=candidate.health_url)
        committed = False
        try:
            # The switch has begun: every operational error from here until
            # the commit rolls back to A; only a safe phase code is reported.
            phase = 'transport_stop_failed'
            try:
                await self._stop_transport()
                start = self.session.generation
                phase = 'endpoint_rebind_failed'
                await self._bind_endpoint(replace(old_tc, url=candidate.url), new_http, old_profile, new_server)
                phase = 'admission_failed'
                self._start_transport()
                failure = await self._await_admission(start, self.switch_timeout)
                if failure is None:
                    phase = 'server_identity_unverified'
                    accepted = self.session.binding.accepted.payload
                    identity = dict(serverVersion=accepted.get('serverVersion'),
                                    serverCommit=accepted.get('serverCommit'))
                    if identity['serverCommit'] != probe.identity.get('serverCommit'):
                        failure = 'server_identity_changed'
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning('Server switch failed (%s, %s)', phase, type(error).__name__)
                failure = phase
            if failure is None:
                try:
                    async def commit():
                        nonlocal committed
                        await self._commit_server(candidate)
                        committed = True
                    await self._transaction(commit)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if not committed:
                        failure = 'persistence_failed'
            if failure is None:
                # Committed and persisted: B is authoritative. Nothing below
                # may roll back; a notification error only gets logged.
                leases, self._settings_leases = self._settings_leases, []
                for lease in leases:
                    try:
                        lease.invalidate()
                    except Exception as error:
                        logger.warning('Settings lease invalidation failed (%s)', type(error).__name__)
                self._publish_safely()
                return self._switch_result(True, 'switched', candidate, probe=probe, identity=identity)
            if failure == 'cancelled':
                raise asyncio.CancelledError
            return await self._rollback(candidate, probe, failure, old_tc, old_http, old_profile, old_server)
        except asyncio.CancelledError:
            if not committed:
                # Shutdown/abort: no I/O; leave the old endpoint bound in memory.
                self.session.config, self.settings.http = old_tc, old_http
                self.settings.profile = old_profile
            raise

    async def _rollback(self, candidate, probe, failure, old_tc, old_http, old_profile, old_server):
        """Return to A's endpoint and persisted settings; report honestly.

        A is completely rebound in memory (transport config, HTTP origin,
        profile, event stream) before its transport restarts. If that is not
        possible the transport stays stopped, so nothing runs with a mixed or
        stale B binding; reconnect_server() or a later switch retries the
        restore. Persistence is A throughout.
        """
        self._restore_pending = (old_tc, old_http, old_profile, old_server)
        try:
            try:
                await self._stop_transport()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # Logged; the runner was forced down. The restore decides.
            start = self.session.generation
            rollback_failure = await self._restore_endpoint()
            if rollback_failure is None:
                self._start_transport()
                rollback_failure = await self._await_admission(start, self.switch_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Server switch rollback failed (%s)', type(error).__name__)
            rollback_failure = 'rollback_interrupted'
        if rollback_failure == 'cancelled':
            raise asyncio.CancelledError
        self._publish_safely()
        # On rollback_failed with A bound, the transport keeps its normal
        # reconnect/backoff (or BLOCKED for repair) to A; nothing claims a
        # connection.
        return self._switch_result(False, 'rolled_back' if rollback_failure is None else 'rollback_failed',
            candidate, probe=probe, error=failure, rollback_error=rollback_failure)

    async def _restore_endpoint(self):
        """Bind the pending old endpoint in memory; None once fully bound."""
        tc, http, profile, server = self._restore_pending
        self.session.config = tc
        failed = []
        try:
            await self.settings.rebind_origin(http, profile)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failed.append(f'settings:{type(error).__name__}')
        try:
            await self.logs.update_config(replace(server, url=tc.url), self.config.event_stream)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failed.append(f'event_stream:{type(error).__name__}')
        if failed:
            logger.warning('Old server endpoint could not be restored (%s)', ', '.join(failed))
            return 'endpoint_restore_failed'
        self._restore_pending = None
        return None

    def _apply_observability(self, config):
        try:
            apply = getattr(self.observability, 'apply_config', None)
            if apply is not None:
                apply(config)
        except Exception:
            logger.warning('Observability preferences could not be applied')

    async def apply_runtime_config(self, candidate, *, correlation_id=None):
        """Local preferences only; triggers/settings go through SettingsUISession."""
        if self._closing:
            return CommandResult(False, 'core_unavailable')
        if self._switch_lock.locked():
            return CommandResult(False, 'server_switch_in_progress')
        return await self._transaction(lambda: self._apply_runtime_config(deepcopy(candidate), correlation_id))

    async def _apply_runtime_config(self, candidate, correlation_id):
        async with self._apply_lock:
            old = self.config
            if candidate.server != old.server or candidate.v2_profile != old.v2_profile:
                return CommandResult(False, 'v2_settings_required')
            saved = False
            previous_device = self.media.device_available
            audio_changed = candidate.audio != old.audio
            logs_changed = candidate.event_stream != old.event_stream
            observability_changed = candidate.logging.observability != old.logging.observability
            mapping_changed = candidate.feedback_mappings != old.feedback_mappings
            result = CommandResult(False, 'local_apply_failed', 'Lokale Einstellungen konnten nicht übernommen werden.')
            try:
                candidate.validate()
                if audio_changed:
                    self.media.set_device_available(False)
                    if self.session.is_ready:
                        await self.media._report_availability(self.session.binding, False)
                    def reconfigure_audio():
                        self.audio.stop()
                        self.audio._config = deepcopy(candidate.audio)
                        self.audio.bound_queue(500)
                        self.audio.probe()
                    await self.media._capture_call(reconfigure_audio)
                await asyncio.to_thread(candidate.save_user)
                saved = True
                self.config = deepcopy(candidate)
                self.history.config = deepcopy(candidate.history)
                self.queue.config = deepcopy(candidate)
                if mapping_changed:
                    self.feedback.reconfigure_mapping(candidate.feedback_mappings)
                if logs_changed:
                    await self.logs.update_config(replace(candidate.server, url=self.session.config.url), candidate.event_stream)
                if observability_changed:
                    self._apply_observability(candidate.logging.observability)
                result = CommandResult(True, 'applied')
                return result
            except Exception:
                if saved:
                    await asyncio.to_thread(old.save_user)
                if audio_changed:
                    self.audio._config = deepcopy(old.audio)
                self.config = old
                self.history.config = deepcopy(old.history)
                self.queue.config = deepcopy(old)
                if mapping_changed:
                    self.feedback.reconfigure_mapping(old.feedback_mappings)
                if logs_changed:
                    await self.logs.update_config(replace(old.server, url=self.session.config.url), old.event_stream)
                if observability_changed:
                    self._apply_observability(old.logging.observability)
                return result
            finally:
                if audio_changed:
                    self.media.set_device_available(previous_device)
                binding = self.session.binding
                # This port admits only local preferences: session/trigger
                # changes require SettingsUISession. Observe the completed
                # transaction, including a failed apply after its rollback.
                self._observe.audit('client.settings.runtime_apply',
                    details=dict(session_changed=False, audio_changed=audio_changed,
                        mode_changed=False, success=result.success, status=result.status),
                    session_id=binding.session_id if binding else None,
                    generation=self.session.generation, correlation_id=correlation_id)

    async def shutdown(self):
        if self._shutdown_task is None:
            self._closing = True
            self._stop.set()
            self._shutdown_task = asyncio.create_task(self._cleanup(), name='v2-runtime-shutdown')
        await asyncio.shield(self._shutdown_task)

    async def _cleanup(self):
        self._refresh_feedback()
        self.feedback_port.close()
        self.results.close()
        if self._model_task is not None:
            self._model_task.cancel()
            await asyncio.gather(self._model_task, return_exceptions=True)
        # Disk commits and Qt registration rollback are indivisible. The bridge
        # pumps Qt replies until these transactions finish before unregistering.
        if self._transactions:
            await asyncio.gather(*tuple(self._transactions), return_exceptions=True)
        commands = [task for task in self._commands if task is not asyncio.current_task()]
        for task in tuple(self._commands):
            if task is not asyncio.current_task():
                task.cancel()
        if self._auto_start_task:
            self._auto_start_task.cancel()
            commands.append(self._auto_start_task)
        if commands:
            await asyncio.gather(*commands, return_exceptions=True)
        # Each component owns its cleanup; one failure must not skip the rest.
        for name, operation in (('controls', self.controls.close), ('settings', self.settings.close),
                                ('media', self.media.close), ('mirror', self.mirror.close)):
            try:
                await asyncio.wait_for(operation(), 7)
            except Exception:
                self.cleanup_errors.append(name)
                logger.error('V2 cleanup failed: %s', name)
        if self._runner:
            self._runner.cancel()
            await asyncio.gather(self._runner, return_exceptions=True)
        await asyncio.to_thread(self.queue.stop, timeout=2)
        self.observability.register_aggregate_source('client.audio.stream_stats', None)
        self.is_running = False
        self._publish()
