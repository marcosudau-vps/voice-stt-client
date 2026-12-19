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
from .config_layers import ConfigPersistenceError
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
from . import protocol_v2 as p
from .connection_fallback import (ADMISSION_TIMEOUT, COOLDOWN_SECONDS, FAILURE_THRESHOLD, FallbackState,
    FallbackStatus, fallback_candidates)
from .server_profiles import (PROFILE_RESET, PROFILE_SESSION_KEYS, TRIGGER_FIELDS, ConfirmationReceipt,
    ProfileOrigin, ProfileWish, ServerProfileError, ServerProfileStore, default_session, endpoint_key,
    pending_field, resolve_session_profile, server_default_session, session_part)
from .settings_service import ProfileApplyIntent, SettingsService, SettingsHTTP, SettingsError
from .settings_ui_service import ApplyChoice, SettingsUISession, apply_context
from .text_injector import TextInjectionQueue, CtypesWindowsInjectionBackend
from .v2_controls import ControlConfig, ControlIntent, ControlSlot
from .v2_server_switch import (PROBE_TIMEOUT, ServerProbeResult, ServerSwitchResult,
    normalize_server_candidate, probe_server_candidate, probe_server_handshake, same_endpoint)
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
    # AP-FINAL-CONNECTION-R03: provenance for the overview/settings.
    profile_origin: dict | None = field(default=None, compare=False)
    server_url_source: str | None = None
    persisted_endpoint: str | None = None
    preferred_endpoint: str | None = None
    fallback: dict | None = field(default=None, compare=False)
    # AP-FINAL-CONNECTION-R04 (RR-001): last profile-save failure code for
    # the UI ("applied on the server, not stored locally"). None when clean.
    profile_save_error: str | None = None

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
                 switch_timeout=45, switch_wait_timeout=30, probe_timeout=PROBE_TIMEOUT,
                 profile_store=None):
        self.config = deepcopy(config)
        # AP-FINAL-CONNECTION-R03 (WP7): URL-bound session profiles live beside
        # the persistent configuration (``<major home>/server_profiles``). A
        # configuration that was not loaded from layers stores none.
        layers = getattr(config, 'layers', None)
        self.profile_store = profile_store if profile_store is not None else (
            ServerProfileStore(layers.persistent_path.parent / 'server_profiles') if layers is not None else None)
        # Connector factory for the transport; the admission probe reuses it
        # so fake worlds exercise the same handshake path (None = real endpoint).
        self._connector = connector
        # AP-FINAL-CONNECTION-R03/R04 (WP7, RR-001): revision-bound pending
        # wishes per normalized endpoint: {key: {field: ProfileWish}}.
        # Key-set equality is never change identity; every explicit wish
        # carries a monotonic revision and an immutable value.
        self._pending_profile = {}
        self._profile_revision = 0
        # Last successfully persisted revision per (endpoint key, field):
        # an older receipt never rolls a newer persisted value back.
        self._persisted_profile_revisions = {}
        # Leaf lock for the profile load/merge/save transaction only. Never
        # held across network, UI, _apply_lock or _switch_lock calls; those
        # locks are always outer (or not held) when this one is taken.
        self._profile_lock = asyncio.Lock()
        # Last profile-save failure code for the UI (None when clean).
        self._profile_save_error = None
        # WP8: optional connection fallback (off unless the user enabled it).
        self._fallback = FallbackStatus(enabled=bool(getattr(config.server, 'connection_fallback', False)),
                                        state=FallbackState.PREFERRED if getattr(
                                            config.server, 'connection_fallback', False) else FallbackState.DISABLED)
        self._fallback_task = None
        self._fallback_failures = set()
        self._fallback_exhausted_at = None
        self._fallback_preferred = None
        self.fallback_admission_timeout = ADMISSION_TIMEOUT
        self.fallback_cooldown = COOLDOWN_SECONDS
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
        profile, origin = self._profile_for(tc.url, profile, initial=True)
        self.settings = SettingsService(self.session, profile, http=http)
        self.settings.capture_profile_intent = self._capture_profile_intent
        self.settings.profile_origin = origin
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
        layers = getattr(self.config, 'layers', None)
        persisted = None
        if layers is not None:
            persisted = layers.value_in('persistent', ('server', 'url')) or layers.value_in('packaged', ('server', 'url'))
        origin = self.settings.profile_origin
        return RuntimeView(self.session.generation, b.session_id if b else None,
            self.session.status.state.value, self.session.status.reason,
            ready, self._closing, mirror, self.controls.config, endpoint, metadata,
            microphone_name, self.config.audio.device is None, self.media.hardware_muted,
            self._restore_pending is not None, connection=self.session.status,
            configured_endpoint=display_endpoint(self.config.server.url, configured=True),
            attempted_endpoint=display_endpoint(self.session.attempted_url),
            confirmed_endpoint=endpoint if ready else None,
            microphone_unavailable=self.media.device_unavailable,
            profile_origin=origin.as_view() if origin is not None else None,
            server_url_source=self.config.setting_source('server', 'url') if layers is not None else None,
            persisted_endpoint=display_endpoint(persisted, configured=True) if persisted else None,
            preferred_endpoint=display_endpoint(self.config.server.url, configured=True),
            fallback=self._fallback_view(),
            profile_save_error=self._profile_save_error)

    def _settings_report(self, _report):
        self._publish()

    # -- AP-FINAL-CONNECTION-R03: server-bound session profiles ------------------------
    def _profile_for(self, url, local, *, initial=False):
        """``(profile, origin)`` for ``url``: local controls + that server's session part.

        The temporary ENV/CLI session wish (and an in-memory configuration
        without layers) applies only to the initially configured endpoint.
        Otherwise the endpoint's stored profile, else the server defaults.
        Loading never writes anything.
        """
        profile = deepcopy(local)
        try:
            key = endpoint_key(url)
        except SettingsError:
            key = None
        if initial and (self.config.temporary_session_wish() or getattr(self.config, 'layers', None) is None):
            return profile, ProfileOrigin(key, 'override')
        load = self.profile_store.load(url) if self.profile_store is not None and key else None
        if load is not None and load.status == 'stored':
            session = session_part(p._thaw(load.profile.session))
            for name in PROFILE_SESSION_KEYS:
                setattr(profile, name, deepcopy(session[name]))
            return profile, ProfileOrigin(key, 'stored', load.profile.session, load.profile.updated_at, 'stored')
        for name, value in default_session().items():
            setattr(profile, name, value)
        return profile, ProfileOrigin(key, 'server_default', load_status=load.status if load else None)

    @staticmethod
    def _session_changes(old, new):
        changed = {name for name in ('manual', 'wake_word', 'wake_word_ids')
                   if getattr(old, name) != getattr(new, name)}
        for name in set(old.desired_settings) | set(new.desired_settings):
            if old.desired_settings.get(name, ...) != new.desired_settings.get(name, ...):
                changed.add(('desired', name))
        return changed

    def _current_key(self):
        try:
            return endpoint_key(self.session.config.url)
        except SettingsError:
            return None

    def unsaved_desired_setting(self, name):
        """(wished, stored) for an explicit wish that exists in memory only, else None.

        ``wished`` is None for "back to the server default", ``stored`` for "nothing
        stored". Read-only and callable from the GUI thread: every dict read is one step.
        """
        for key, slot in list(self._pending_profile.items()):
            wish = slot.get(('desired', name))
            if wish is None:
                continue
            load = self.profile_store.load(key)
            stored = (p._thaw(load.profile.session).get('desired_settings', {}).get(name)
                      if load.status == 'stored' else None)
            wished = None if wish.value is PROFILE_RESET else p._thaw(wish.value)
            if wished != stored:
                return wished, stored
        return None

    def _mark_session_change(self, wishes):
        """Record explicit wishes with fresh revisions (RR-001).

        ``wishes`` maps every explicitly wished field to its immutable
        candidate value (or PROFILE_RESET). Each field gets a fresh monotonic
        revision; key-set equality is never change identity.
        """
        key = self._current_key()
        slot = self._pending_profile.setdefault(key, {})
        for field, value in wishes.items():
            self._profile_revision += 1
            slot[field] = ProfileWish(self._profile_revision, field, value)
        origin = self.settings.profile_origin
        self.settings.profile_origin = (replace(origin, source='user', fallbacks=()) if origin is not None
                                        else ProfileOrigin(key, 'user'))

    def _capture_profile_intent(self, binding, profile):
        """Freeze only explicit wishes belonging to this exact wire attempt."""
        key = self._current_key()
        if (key is None or self.session.binding is not binding
                or binding is not None and self.session.generation != binding.generation):
            return None
        slot = self._pending_profile.get(key)
        if not slot:
            return None
        defaults = server_default_session(self.settings.schema)
        wishes, resets = [], {}
        for field, wish in slot.items():
            value = self._wish_value(profile, field)
            if value is PROFILE_RESET:
                if wish.value is not PROFILE_RESET:
                    continue
                if self.settings.uses_config and isinstance(field, tuple) and self.settings.can_profile_edit(field[1]):
                    pass
                elif isinstance(field, tuple) and field[1] in defaults['desired_settings']:
                    resets[field[1]] = defaults['desired_settings'][field[1]]
                else:
                    continue
            elif wish.value is PROFILE_RESET or value != wish.value:
                continue
            wishes.append(wish)
        if not wishes:
            return None
        return ProfileApplyIntent(tuple(wishes), p._freeze(defaults), p._freeze(resets), key)

    def _build_receipt(self, binding, record):
        """Bind the verified snapshot to the revisions captured at send time."""
        if (record is None or record.profile_intent is None
                or (record.generation, record.session_id) != (binding.generation, binding.session_id)
                or record.url is None):
            return None
        try:
            key = endpoint_key(record.url)
        except SettingsError:
            return None
        intent = record.profile_intent
        if intent.url is not None and intent.url != key:
            return None
        requested = p._thaw(record.requested)
        changes = []
        triggers = {}
        for wish in intent.wishes:
            field = wish.field
            if field in TRIGGER_FIELDS:
                triggers[field] = wish
                continue
            if not isinstance(field, tuple) or len(field) != 2 or field[0] != 'desired':
                continue
            name = field[1]
            if name not in requested:
                continue
            if wish.value is PROFILE_RESET:
                if record.uses_config and name in record.verified_resets:
                    changes.append(wish)
                elif name in intent.reset_values and requested[name] == p._thaw(intent.reset_values[name]):
                    changes.append(ProfileWish(wish.revision, field, p._freeze(requested[name])))
            elif requested[name] == p._thaw(wish.value):
                changes.append(ProfileWish(wish.revision, field, p._freeze(requested[name])))
        # Trigger flags and validated selection are one indivisible group.
        # Inactive wake selections are retained locally (Hello requires []
        # when wake is disabled); only the active configuration is admitted.
        if set(triggers) == set(TRIGGER_FIELDS):
            configured = record.configured_trigger or {}
            manual = triggers['manual'].value
            wake = triggers['wake_word'].value
            wake_wish = triggers['wake_word_ids'].value
            selection = tuple(p._thaw(wake_wish) or ())
            selection_confirmed = record.wake_selection == (selection if wake else ())
            if record.uses_config and wake and wake_wish is None:
                selection_confirmed = "wakeWord.selection" in record.verified_resets
            if (configured.get('manual') == manual
                    and configured.get('wakeWord') == wake
                    and selection_confirmed
                    and (manual or wake)):
                changes.extend(triggers[field] for field in TRIGGER_FIELDS)
        if not changes:
            return None
        return ConfirmationReceipt(key, binding.generation, binding.session_id,
                                   record.settings_revision, tuple(changes))

    async def _confirm_session(self, binding, record=None):
        """Finish a verified receipt even if its caller is cancelled.

        A worker executing an atomic file write cannot be cancelled by
        cancelling its asyncio waiter. Keep the leaf lock and bookkeeping
        inside a separately owned task until the actual transaction ends.
        """
        if record is None or self.profile_store is None or binding is None:
            return
        receipt = self._build_receipt(binding, record)
        if receipt is None:
            return
        defaults = record.profile_intent.defaults
        identity = {name: binding.accepted.payload.get(name)
                    for name in ('serverVersion', 'serverCommit', 'protocolVersion')}
        task = asyncio.create_task(self._save_confirmed_receipt(receipt, binding, defaults, identity))
        self._transactions.add(task)
        try:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # A second cancellation must not release the worker/lock.
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                task.result()
                raise
        finally:
            self._transactions.discard(task)

    async def _save_confirmed_receipt(self, receipt, binding, defaults, identity):
        key = receipt.key
        async with self._profile_lock:
            try:
                load = await asyncio.to_thread(self.profile_store.load, key)
            except (ServerProfileError, OSError, SettingsError) as error:
                self._fail_profile_save(key, binding, getattr(error, 'code', type(error).__name__))
                return
            session = (p._thaw(load.profile.session) if load.status == 'stored'
                       else p._thaw(defaults))
            saved = []
            trigger_wishes = [wish for wish in receipt.changes if wish.field in TRIGGER_FIELDS]
            # Never merge half of a trigger group, even for out-of-order receipts.
            trigger_new = (len(trigger_wishes) == len(TRIGGER_FIELDS)
                           and all(wish.revision > self._persisted_profile_revisions.get(
                               (key, wish.field), -1) for wish in trigger_wishes))
            for wish in receipt.changes:
                if wish.revision <= self._persisted_profile_revisions.get((key, wish.field), -1):
                    continue
                if wish.field in TRIGGER_FIELDS and not trigger_new:
                    continue
                # A newer *pending* wish cannot invalidate an already verified
                # older receipt. Only a newer successfully persisted revision can.
                self._merge_wish(session, wish)
                saved.append(wish)
            if not saved:
                self._drop_superseded(key, receipt)
                return
            try:
                await asyncio.to_thread(self.profile_store.save, key, session, server=identity)
            except (ServerProfileError, OSError, SettingsError) as error:
                self._fail_profile_save(key, binding, getattr(error, 'code', type(error).__name__))
                return
            for wish in saved:
                self._persisted_profile_revisions[(key, wish.field)] = wish.revision
            self._drop_saved(key, saved)
            self._drop_superseded(key, receipt)
            if not self._active_profile_binding(key, binding):
                self._observe.audit('client.settings.server_profile_saved', details=dict(keys=len(saved), stale=True),
                                    session_id=binding.session_id, generation=binding.generation)
                return
            self._profile_save_error = None
            if self._pending_profile.get(key):
                self._observe.audit('client.settings.server_profile_saved', details=dict(keys=len(saved), partial=True),
                                    session_id=binding.session_id, generation=binding.generation)
                self._publish_safely()
                return
            fallbacks = ()
            if getattr(self.settings, 'uses_config', False):
                _, fallbacks = resolve_session_profile(
                    session, self.settings.schema, self.settings.admission_defaults, self.settings.catalog)
            self.settings.profile_origin = ProfileOrigin(
                key, 'stored', p._freeze(session), None, 'stored', fallbacks)
            self._observe.audit('client.settings.server_profile_saved', details=dict(keys=len(saved)),
                                session_id=binding.session_id, generation=binding.generation)
            self._publish_safely()

    def _active_profile_binding(self, key, binding):
        active = self.session.binding
        return (self._current_key() == key and self.session.generation == binding.generation
                and (active is None or (active.session_id, active.generation)
                     == (binding.session_id, binding.generation)))

    def _merge_wish(self, session, wish):
        """Apply one receipt wish to a loaded/default session set (RR-001)."""
        field = wish.field
        if isinstance(field, tuple):
            name = field[1]
            if wish.value is PROFILE_RESET:
                session['desired_settings'].pop(name, None)
            else:
                session['desired_settings'][name] = deepcopy(p._thaw(wish.value))
        else:
            session[field] = deepcopy(p._thaw(wish.value))

    def _drop_saved(self, key, saved):
        slot = self._pending_profile.get(key)
        if not slot:
            return
        for wish in saved:
            current = slot.get(wish.field)
            if current is not None and current.revision == wish.revision:
                del slot[wish.field]
        if not slot:
            self._pending_profile.pop(key, None)

    def _drop_superseded(self, key, receipt):
        """Drop receipt revisions superseded by persisted-or-newer state.

        A pending entry whose revision is at most the last persisted one can
        never be saved again; a newer pending revision stays untouched.
        """
        slot = self._pending_profile.get(key)
        if not slot:
            return
        for wish in receipt.changes:
            current = slot.get(wish.field)
            if (current is not None and current.revision == wish.revision
                    and wish.revision <= self._persisted_profile_revisions.get((key, wish.field), -1)):
                del slot[wish.field]
        if not slot:
            self._pending_profile.pop(key, None)

    def _fail_profile_save(self, key, binding, code):
        logger.warning('Server profile could not be saved (%s)', code)
        self._observe.system('client.settings.server_profile_failed', details=dict(error=code))
        # Applied on the server, not stored locally: visible, localized,
        # no false success. The pending wishes stay for an explicit retry.
        if self._active_profile_binding(key, binding):
            self._profile_save_error = code
            self._publish_safely()

    def _metadata_lost(self, _binding):
        if self._model_task is not None:
            self._model_task.cancel()
        self._model_scope = self._model_health = self._model_task = None

    def _refresh_model_health(self):
        self._read_session_metadata(refresh=True)

    def _read_session_metadata(self, *, refresh=False):
        binding = self.session.binding
        if binding is None or self._closing:
            return
        endpoint = self.session.config.url
        scope = SessionScope(display_endpoint(endpoint), binding.generation, binding.session_id)
        if scope == self._model_scope and not refresh:
            return
        if self._model_task is not None:
            self._model_task.cancel()
        self._model_scope, self._model_health = scope, None
        http = self.settings.http

        async def load():
            try:
                response = await asyncio.wait_for(http.request('GET', '/health'), 5)
            except (SettingsError, OSError, TimeoutError):
                return
            if (response.status == 200 and not self._closing and self.session.binding is binding
                    and self.session.config.url == endpoint and self.settings.http is http
                    and asyncio.current_task() is self._model_task):
                self._model_health = parse_model_health(response.body)
                self._publish()

        self._model_task = asyncio.create_task(load(), name='v2-session-model-health')
        if refresh:
            self._publish_safely()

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
        self._observe_fallback(status)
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
        # The bootstrap returns the verified apply record for this binding:
        # persist exactly the confirmed changes, never re-read the profile.
        record = await self.settings.bootstrap(session, binding)
        await self._confirm_session(binding, record)
        # Metadata has resolved aliases. Persist migration before READY/PCM,
        # preserving original raw bytes via the established backup transaction.
        if self._profile_migration_pending() and not self._switch_lock.locked():
            async def migrate():
                path = getattr(self.config, '_v2_migration_path', getattr(self.config, '_config_source_path', None))
                if path is not None:
                    await asyncio.to_thread(backup_v1_profile, path)
                candidate = deepcopy(self.config)
                candidate.v2_profile = asdict(self.settings.profile)
                # AP-FINAL-CONNECTION-R03: connecting never persists the
                # server address; only the local profile part is migrated.
                if self.persist_profile is not None:
                    await self._persist(self.settings.profile, explicit=False)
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

    async def _persist(self, profile, *, explicit=True, session_fields=None):
        """Persist the local part; capture explicit session wishes (RR-001).

        Only an explicit UI candidate (explicit=True) creates pending wishes,
        captured here from the candidate itself — never by later re-reading
        ``settings.profile``. Temporary CLI/ENV wishes and the migration path
        (explicit=False) never create pending persistence.
        """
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
                changed = self._session_changes(self.settings.profile, profile) if explicit else set()
                if explicit and session_fields is not None:
                    changed.update(session_fields)
                if changed.intersection(TRIGGER_FIELDS):
                    changed.update(TRIGGER_FIELDS)
                wishes = {field: self._wish_value(profile, field) for field in changed}
                # Local part (controls) into config.yaml as a change set; the
                # session part waits for the server's confirmation.
                value = self.persist_profile(deepcopy(profile))
                if inspect.isawaitable(value):
                    await value
                self.config.v2_profile = asdict(profile)
                if wishes:
                    self._mark_session_change(wishes)

        await self._transaction(commit)

    @staticmethod
    def _wish_value(profile, field):
        """Immutable candidate value for one changed field (RR-001).

        A key missing from the candidate's desired settings is an explicit
        reset-to-default wish (PROFILE_RESET), confirmed only against the
        schema default — never silently dropped, never taken as a value.
        """
        if isinstance(field, tuple):
            if field[1] in profile.desired_settings:
                return p._freeze(profile.desired_settings[field[1]])
            return PROFILE_RESET
        if field == 'wake_word_ids':
            return p._freeze(profile.wake_word_ids)
        return p._freeze(getattr(profile, field))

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
            persist_profile=self._persist, confirm_profile=self._confirm_session,
            persist_profile_fields=self._persist, on_model_state_changed=self._refresh_model_health)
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
        if self._fallback.state == FallbackState.ACTIVE:
            # Never interrupt open dictation; otherwise back to the preferred target.
            view = self.mirror.mirror.view
            if view.input.activation_id or any(a.status == 'draining' for a in view.activations.values()):
                return CommandResult(False, 'apply_choice_required',
                                     'Eingabe oder Ergebnisse offen; V2-Einstellungen verwenden.')
            if self._switch_lock.locked():
                return await self._return_to_preferred()
            async with self._switch_lock:
                return await self._return_to_preferred()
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
        if same_endpoint(candidate.url, self.session.config.url):
            profile, origin = deepcopy(self.settings.profile), self.settings.profile_origin
        else:
            profile, origin = await asyncio.to_thread(self._profile_for, candidate.url, self.settings.profile)
        result = await probe_server_candidate(http, candidate, profile, origin=origin,
            current_url=self.session.config.url, timeout=self.probe_timeout)
        if not result.success:
            return result
        binding = self.session.binding
        if (same_endpoint(candidate.url, self.session.config.url) and binding is not None
                and self.is_ready and binding.session_id is not None):
            # Already admitted here: the live binding proves the admission,
            # no additional session slot is consumed for the test.
            return replace(result, handshake_verified=True)
        handshake = await probe_server_handshake(candidate, connector=self._connector)
        if handshake.success:
            return replace(result, handshake_verified=True)
        # The HTTP metadata stays attached (proves which server refused);
        # status, error and diagnosis come from the handshake alone.
        return replace(handshake, identity=result.identity,
                       server_settings_revision=result.server_settings_revision,
                       catalog_revision=result.catalog_revision, wake_backend=result.wake_backend)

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
        # An explicit switch supersedes a running fallback cycle.
        await self._cancel_fallback()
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
        if (same_endpoint(candidate.url, self.session.config.url) and self._fallback.state == FallbackState.ACTIVE
                and not same_endpoint(candidate.url, self.config.server.url)):
            # Explicit "Übernehmen" of the active fallback target (WP8 §53).
            return await self._adopt_fallback_target(candidate)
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

    async def _bind_endpoint(self, transport_config, http, profile, server, origin=None):
        await self.settings.rebind_origin(http, profile, origin)
        self._profile_save_error = None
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

    # -- AP-FINAL-CONNECTION-R03 (WP8): optional connection fallback --------------
    def _fallback_view(self):
        return self._fallback.as_view()

    def _set_fallback(self, **changes):
        self._fallback = replace(self._fallback, **changes)

    def _observe_fallback(self, status):
        """Start one bounded cycle after repeated failures on the preferred target."""
        fallback = self._fallback
        if not fallback.enabled or self._closing:
            return
        if fallback.state in (FallbackState.PROBING, FallbackState.ACTIVE):
            return
        if status.state == V2TransportState.READY:
            self._fallback_failures.clear()
            if fallback.state != FallbackState.PREFERRED:
                self._set_fallback(state=FallbackState.PREFERRED, attempts=(), last_error=None)
            return
        failed = status.state in (V2TransportState.BACKOFF, V2TransportState.BLOCKED) and (
            status.latest_issue is not None or status.issue is not None)
        if not failed or self.session.binding is not None or self._switch_lock.locked():
            return
        self._fallback_failures.add(status.generation)
        if len(self._fallback_failures) < FAILURE_THRESHOLD:
            return
        loop = asyncio.get_running_loop()
        if (fallback.state == FallbackState.EXHAUSTED and self._fallback_exhausted_at is not None
                and loop.time() - self._fallback_exhausted_at < self.fallback_cooldown):
            return
        if self._fallback_task is None or self._fallback_task.done():
            self._fallback_task = asyncio.create_task(self._fallback_cycle(), name='v2-connection-fallback')

    async def _fallback_cycle(self):
        """Try each other configured target once; never persists anything."""
        async with self._switch_lock:
            candidates = fallback_candidates(self.config)
            if len(candidates) < 2 or self._closing or self.is_ready:
                self._fallback_failures.clear()
                return
            preferred = candidates[0]
            self._set_fallback(state=FallbackState.PROBING, preferred=preferred, active=None, attempts=(),
                               last_error=None)
            self._publish_safely()
            original = (self.session.config, self.settings.http, deepcopy(self.settings.profile),
                        deepcopy(self.config.server), self.settings.profile_origin)
            attempts = []
            for target in candidates[1:]:
                if self._closing or (self.is_ready and same_endpoint(self.session.config.url, preferred.url)):
                    break
                result = await self._try_fallback_target(target, original)
                attempts.append((target.url, target.source, result))
                self._set_fallback(attempts=tuple(attempts))
                if result == 'connected':
                    self._fallback_preferred = original
                    self._set_fallback(state=FallbackState.ACTIVE, active=target, last_error=None)
                    self._fallback_failures.clear()
                    self._publish_safely()
                    self._observe.audit('client.connection.fallback', details=dict(
                        state='active', source=target.source, level=target.level))
                    return
            self._fallback_exhausted_at = asyncio.get_running_loop().time()
            self._fallback_failures.clear()
            self._set_fallback(state=FallbackState.EXHAUSTED if not self.is_ready else FallbackState.PREFERRED,
                               active=None, last_error=attempts[-1][2] if attempts else None)
            self._observe.audit('client.connection.fallback', details=dict(state='exhausted',
                                                                           attempts=len(attempts)))
            self._publish_safely()

    async def _try_fallback_target(self, target, original):
        try:
            candidate = normalize_server_candidate(target.url)
        except SettingsError:
            return 'invalid_candidate'
        probe = await self._probe(candidate)
        if not probe.success:
            return probe.status
        try:
            http = self._http_factory(candidate.url)
        except Exception:
            return 'candidate_rejected'
        old_tc, _, old_profile, old_server, _ = original
        profile, origin = await asyncio.to_thread(self._profile_for, candidate.url, old_profile)
        try:
            await self._stop_transport()
            start = self.session.generation
            await self._bind_endpoint(replace(old_tc, url=candidate.url), http, profile,
                                      replace(old_server, url=candidate.url, health_url=candidate.health_url), origin)
            self._start_transport()
            failure = await self._await_admission(start, self.fallback_admission_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Connection fallback target failed (%s)', type(error).__name__)
            failure = 'fallback_bind_failed'
        if failure is None:
            # Leases (and an admin verification) are bound to the old origin.
            leases, self._settings_leases = self._settings_leases, []
            for lease in leases:
                try:
                    lease.invalidate()
                except Exception:
                    pass
            # Endpoint change invalidates unconfirmed change attributions.
            self._pending_profile.clear()
            return 'connected'
        await self._restore_preferred(original)
        return failure

    async def _restore_preferred(self, original):
        try:
            await self._stop_transport()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        self._restore_pending = original
        if await self._restore_endpoint() is None:
            self._start_transport()

    async def _return_to_preferred(self):
        """Explicit 'Neu verbinden' while a fallback is active: back to the preferred target.

        The preferred binding (endpoint, origin, its own profile) is restored
        exactly as it was before the fallback; nothing is persisted.
        """
        original = self._fallback_preferred
        if original is None:
            return CommandResult(False, 'fallback_state_unknown')
        try:
            await self._stop_transport()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        self._restore_pending = original
        if await self._restore_endpoint() is not None:
            return CommandResult(False, 'endpoint_restore_failed')
        self._fallback_preferred = None
        leases, self._settings_leases = self._settings_leases, []
        for lease in leases:
            try:
                lease.invalidate()
            except Exception:
                pass
        self._fallback_failures.clear()
        self._set_fallback(state=FallbackState.PREFERRED, active=None, attempts=(), last_error=None)
        self._start_transport()
        self._publish_safely()
        return CommandResult(True, 'reconnecting')

    async def _adopt_fallback_target(self, candidate):
        """The user explicitly applies the target a fallback connected to.

        It becomes the user's address (persisted as an explicit change, which
        also releases a CLI/ENV override for this run); the admitted session on
        it stays. Without this, the same-endpoint shortcut would reconnect and
        thereby return to the failed preferred target.
        """
        try:
            await self._transaction(lambda: self._commit_server(candidate))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Fallback target adoption failed (%s)', type(error).__name__)
            return self._switch_result(False, 'persistence_failed', candidate)
        self._fallback_preferred = None
        self._fallback_failures.clear()
        self._set_fallback(state=FallbackState.PREFERRED, preferred=None, active=None, attempts=(), last_error=None)
        self._observe.audit('client.connection.fallback', details=dict(state='adopted'))
        self._publish_safely()
        return self._switch_result(True, 'switched', candidate)

    async def _cancel_fallback(self):
        task = self._fallback_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _publish_safely(self):
        try:
            self._publish()
        except Exception as error:
            logger.warning('Runtime snapshot publication failed (%s)', type(error).__name__)

    async def _rebind_and_connect(self, candidate, probe, new_http):
        old_tc, old_http = self.session.config, self.settings.http
        old_profile, old_server = deepcopy(self.settings.profile), deepcopy(self.config.server)
        old_origin = self.settings.profile_origin
        new_server = replace(old_server, url=candidate.url, health_url=candidate.health_url)
        # B uses B's own profile (stored or server defaults); A's session
        # values never bleed into B (§44/45).
        new_profile, new_origin = await asyncio.to_thread(self._profile_for, candidate.url, old_profile)
        committed = False
        try:
            # The switch has begun: every operational error from here until
            # the commit rolls back to A; only a safe phase code is reported.
            phase = 'transport_stop_failed'
            try:
                await self._stop_transport()
                start = self.session.generation
                phase = 'endpoint_rebind_failed'
                await self._bind_endpoint(replace(old_tc, url=candidate.url), new_http, new_profile, new_server,
                                          new_origin)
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
                # Endpoint change invalidates unconfirmed change attributions.
                self._pending_profile.clear()
                if self._fallback.enabled:
                    self._fallback_failures.clear()
                    self._set_fallback(state=FallbackState.PREFERRED, active=None, attempts=(), last_error=None)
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
            return await self._rollback(candidate, probe, failure, old_tc, old_http, old_profile, old_server,
                                        old_origin)
        except asyncio.CancelledError:
            if not committed:
                # Shutdown/abort: no I/O; leave the old endpoint bound in memory.
                self.session.config, self.settings.http = old_tc, old_http
                self.settings.profile = old_profile
                self.settings.profile_origin = old_origin
            raise

    async def _rollback(self, candidate, probe, failure, old_tc, old_http, old_profile, old_server,
                        old_origin=None):
        """Return to A's endpoint and persisted settings; report honestly.

        A is completely rebound in memory (transport config, HTTP origin,
        profile, event stream) before its transport restarts. If that is not
        possible the transport stays stopped, so nothing runs with a mixed or
        stale B binding; reconnect_server() or a later switch retries the
        restore. Persistence is A throughout.
        """
        self._restore_pending = (old_tc, old_http, old_profile, old_server, old_origin)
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
        tc, http, profile, server, origin = self._restore_pending
        self.session.config = tc
        failed = []
        try:
            await self.settings.rebind_origin(http, profile, origin)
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
            # The fallback toggle is a local, persistent preference (WP8).
            fallback_changed = candidate.server.connection_fallback != old.server.connection_fallback
            comparable = replace(candidate.server, connection_fallback=old.server.connection_fallback)
            if comparable != old.server or candidate.v2_profile != old.v2_profile:
                return CommandResult(False, 'v2_settings_required')
            saved = False
            receipt = None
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
                receipt = await asyncio.to_thread(candidate.save_user)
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
                if fallback_changed:
                    enabled = candidate.server.connection_fallback
                    if not enabled:
                        await self._cancel_fallback()
                    self._fallback_failures.clear()
                    # An active fallback connection stays (no automatic switch).
                    state = self._fallback.state
                    if state != FallbackState.ACTIVE:
                        state = FallbackState.PREFERRED if enabled else FallbackState.DISABLED
                    self._set_fallback(enabled=enabled, state=state)
                    self._publish_safely()
                result = CommandResult(True, 'applied')
                return result
            except Exception as error:
                if saved:
                    # Exactly this change set is undone; re-saving ``old``
                    # would persist temporary overrides (AP-FINAL-CONNECTION-R03).
                    if receipt is not None:
                        await asyncio.to_thread(candidate.revert_user, receipt)
                    else:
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
                if isinstance(error, ConfigPersistenceError) and error.code == "stale_revision":
                    result = CommandResult(False, "stale_revision")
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
        await self._cancel_fallback()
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
