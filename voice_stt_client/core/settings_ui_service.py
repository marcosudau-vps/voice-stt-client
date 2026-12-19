"""Core-loop settings actions for a single dialog, using actual V2 services.

No Qt objects cross this boundary. Close invalidates the dialog lease. All
mutations check it before I/O and all results after awaits. Credentials stay
in this object only; published projections contain nonsecret metadata.
"""
from __future__ import annotations

import asyncio
import inspect
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from collections.abc import Mapping
import threading

from .activation_mirror import ACTIVATION_TERMINALS, freeze
from .command_tracker import TransportLost
from .credential_store import CredentialStore, credential_target
from .model_admin import ModelsView, Selection
from .settings_contract import Facet, Operation, UNSET
from .settings_service import SettingsError, NA_KEYS, UNSUPPORTED_SESSION, validate_wake_preference
from .v2_controls import ControlConfig, ControlIntent, DuplicateControlHotkey, PauseView
from .v2_profile import V2Profile, migrate_profile


class ApplyChoice(StrEnum):
    CANCEL = "cancel"
    FINISH = "finish"
    DEFER = "defer"


@dataclass(frozen=True)
class ApplyContext:
    generation: int
    session_id: str | None
    activation_id: str | None
    drain_ids: tuple[str, ...]


def apply_context(generation, session_id, view):
    """Identity of open input and result drains a destructive choice binds to.

    Shared by profile apply and server switch (AP-04A); also computable on Qt
    from a published RuntimeView, then revalidated on the core loop.
    """
    drain = tuple(sorted(key for key, a in view.activations.items()
                         if key != view.input.activation_id and a.status not in ACTIVATION_TERMINALS))
    return ApplyContext(generation, session_id, view.input.activation_id, drain)


@dataclass(frozen=True)
class SettingsUIView:
    origin: str | None
    context: ApplyContext
    profile: Mapping
    schema: Mapping
    settings: object
    server_requested: Mapping
    server_effective: Mapping
    catalog: object
    admin_verified: bool
    credential_saved: bool
    credential_target: str | None
    metadata_error: str | None
    connected_triggers: Mapping
    connected_wake_ids: tuple[str, ...]
    connected_ready: bool
    pause: PauseView
    # Admin engine/model facet: only a verified lease ever carries a snapshot.
    models: ModelsView | None = None
    # AP-FINAL-CONNECTION-R03: server profile provenance and fallbacks.
    profile_origin: Mapping | None = None
    uses_config: bool = False
    server_schema: Mapping | None = None
    config_result: object = None
    config_undo_keys: frozenset[str] = frozenset()


class SettingsUISession:
    """Create one per dialog lease, on the same loop as settings/controls.

    persist_profile(profile) is an explicit sync or async local transaction:
    register/validate controls and atomically persist, or raise without commit.
    The application composition supplies that port in AP100. This service
    never invents a successful save when the port is missing.
    """
    def __init__(self, settings, controls, mirror_connection, *, credential_store=None,
                 persist_profile=None, wait_timeout=30, confirm_profile=None,
                 persist_profile_fields=None, on_model_state_changed=None):
        if settings.session is not controls.session or controls.mirror_connection is not mirror_connection:
            raise ValueError("settings UI services must share one transport and mirror")
        if not 0 < wait_timeout <= 300:
            raise ValueError("invalid settings wait timeout")
        self.settings, self.controls, self.mirror = settings, controls, mirror_connection
        self.origin = settings.http.origin
        self.store = credential_store or CredentialStore()
        self.persist_profile = persist_profile
        self.persist_profile_fields = persist_profile_fields
        self.on_model_state_changed = on_model_state_changed
        # Called with the binding and the verified apply record after the
        # server confirmed a session apply on the same connection; persists
        # the URL-bound server profile. The record may be None (nothing
        # verifiable) — then nothing is confirmed or stored.
        self.confirm_profile = confirm_profile
        self.wait_timeout = wait_timeout
        self.active = True
        self._key = None
        self._verified_generation = None
        self._credential_saved = False
        self._admin_epoch = 0
        self._models = None
        self._models_error = None
        self._models_result = None
        self._lock = asyncio.Lock()
        self._lease_lock = threading.RLock()
        self._loop = None
        self._admin_context = None

    def invalidate(self):
        with self._lease_lock:
            self.active = False
            self.revoke_admin()

    def revoke_admin(self):
        with self._lease_lock:
            context, self._admin_context = self._admin_context, None
            self._admin_epoch += 1
            self._key = None
            self._verified_generation = None
            self._models = None
            self._models_error = self._models_result = None
            if context is not None:
                self._loop.call_soon_threadsafe(self._schedule_logout, context)

    def _schedule_logout(self, context):
        config = self.settings.config
        config.revoke_local(context)
        asyncio.create_task(self._finish_logout(context))

    async def _finish_logout(self, context):
        from .v2_transport import ConfigTransportError
        try:
            await self.settings.config.logout(context)
        except ConfigTransportError:
            # The Config port remains fail closed for privileged operations.
            pass

    async def logout_admin(self):
        self._guard()
        self.revoke_admin()
        return self.view()

    def _verified(self, generation):
        if self._key is None or self._verified_generation != generation:
            return False
        if not getattr(self.settings, "uses_config", False):
            return True
        grant = self.settings.config.grant
        return grant is not None and grant.context == self._admin_context

    def _guard(self, generation=None):
        if not self.active:
            raise SettingsError("dialog_closed")
        if self.settings.http.origin != self.origin:
            self._key = None
            self._verified_generation = None
            self._models = None
            raise SettingsError("server_origin_changed")
        if generation is not None and generation != self.settings.session.generation:
            self._verified_generation = None
            raise TransportLost("settings UI context changed")

    def context(self):
        binding = self.settings.session.binding
        return apply_context(self.settings.session.generation, binding.session_id if binding else None,
                             self.mirror.mirror.view)

    def view(self):
        self._guard()
        session = self.settings.session
        generation, binding = session.generation, session.binding
        view = self.mirror.mirror.view
        ready = (session.is_ready and binding is not None and view.operations_ready
                 and not view.snapshot_pending and view.session_id == binding.session_id
                 and view.generation == binding.generation)
        report = self.settings.report()
        return SettingsUIView(self.origin, self.context(), freeze(asdict(self.settings.profile)),
            freeze(self.settings.schema), report, freeze(self.settings.server_requested),
            freeze(self.settings.server_effective), self.settings.catalog,
            self._verified(generation),
            self._credential_saved, credential_target(self.origin) if self.origin else None,
            self.settings.last_metadata_error,
            freeze(view.trigger.get("configured", {}) if ready else {}),
            tuple(view.effective_settings.get("wakeWord.selection", ())) if ready else (),
            ready, self.controls.pause_view, self._models_view(generation),
            freeze(self.settings.profile_origin.as_view()) if getattr(self.settings, "profile_origin", None) else None,
            getattr(self.settings, "uses_config", False), freeze(getattr(self.settings, "server_schema", {})),
            config_undo_keys=self.settings.config.public_undo_keys(report.session_revision,
                report.states) if getattr(self.settings, "uses_config", False) else frozenset())

    def _models_view(self, generation):
        if not self._verified(generation):
            return None
        service = getattr(self.settings, "models", None)
        if service is None:
            return None
        return ModelsView(self._models, service.reconcile_required(self.origin), self._models_error,
                          self._models_result)

    async def load(self):
        self._guard()
        generation = self.settings.session.generation
        await self.settings.load_metadata()
        self._guard(generation)
        return self.view()

    async def load_credential(self):
        self._guard()
        if self.origin is None:
            raise SettingsError("invalid_http_origin")
        generation = self.settings.session.generation
        epoch = self._admin_epoch
        key = await asyncio.to_thread(self.store.read, self.origin)
        with self._lease_lock:
            self._guard(generation)
            if epoch != self._admin_epoch:
                raise SettingsError("connection_changed")
            self._key = key
            self._credential_saved = key is not None
            self._verified_generation = None
        return self.view()

    async def verify(self, key=None, *, remember=False):
        self._guard()
        self._loop = asyncio.get_running_loop()
        generation = self.settings.session.generation
        self._verified_generation = None
        epoch = self._admin_epoch
        candidate = key or self._key
        if not isinstance(candidate, str) or not candidate or "\r" in candidate or "\n" in candidate:
            raise SettingsError("admin_key_required")
        grant = await self.settings.verify_admin(candidate, origin=self.origin)
        with self._lease_lock:
            if not self.active or epoch != self._admin_epoch:
                if getattr(self.settings, "uses_config", False):
                    self._schedule_logout(grant.context)
                raise SettingsError("connection_changed" if self.active else "dialog_closed")
            self._guard(generation)
            self._key = candidate
            self._verified_generation = generation
            self._admin_context = grant.context if getattr(self.settings, "uses_config", False) else None
        if remember:
            # Persistence failure leaves a verified process-memory key, never
            # a plaintext fallback. The UI displays the differentiated error.
            await asyncio.to_thread(self.store.save, self.origin, candidate)
            self._guard(generation)
            self._credential_saved = True
        return self.view()

    async def delete_credential(self):
        self._guard()
        if self.origin is None:
            raise SettingsError("invalid_http_origin")
        generation = self.settings.session.generation
        self.revoke_admin()
        await asyncio.to_thread(self.store.delete, self.origin)
        self._guard(generation)
        self._credential_saved = False
        return self.view()

    async def patch_server(self, changes, *, expected_revision=None, expected_context=None):
        self._guard()
        generation = self.settings.session.generation
        if not self._key or self._verified_generation != generation:
            raise SettingsError("admin_check_required")
        def authorize():
            self._guard(generation)
            if expected_context is not None and self.context().session_id != expected_context.session_id:
                raise SettingsError("apply_context_changed")
            if not self._key or self._verified_generation != generation:
                raise SettingsError("admin_check_required")

        if expected_context is not None:
            self._guard(expected_context.generation)
        authorize()
        try:
            await self.settings.patch_server(changes, admin_key=self._key, origin=self.origin,
                                             expected_revision=expected_revision, authorize=authorize)
        except SettingsError as error:
            if error.status in (401, 403):
                self._verified_generation = None
            if error.code == "server_origin_changed":
                self._key = None
                self._verified_generation = None
            raise
        self._guard(generation)
        return self.view()

    async def config_operation(self, facet, operation, key=None, *, value=UNSET, base_revision=None,
                               changes=(), operations=None, filters=None, privileged=False, single_request=False,
                               expected_context=None):
        self._guard()
        facet, operation = Facet(facet), Operation(operation)
        context = self.context()
        generation, epoch = context.generation, self._admin_epoch
        if expected_context is not None and context != expected_context:
            raise SettingsError("apply_context_changed")
        credential = self._key if privileged else None

        def authorize():
            self._guard(generation)
            if self.context().session_id != context.session_id:
                raise SettingsError("apply_context_changed")
            if privileged and (epoch != self._admin_epoch or credential != self._key
                               or self._verified_generation != generation or credential is None):
                raise SettingsError("admin_check_required")

        authorize()
        if privileged and not single_request and not self._verified(generation):
            await self.verify(credential)
            authorize()
        result = await self.settings.config_operation(
            facet, operation, key, value=value, base_revision=base_revision, changes=changes,
            operations=operations, filters=filters, admin_key=credential if single_request else None,
            authorize=authorize, privileged=privileged)
        if privileged and result.status in (401, 403):
            self.revoke_admin()
        return replace(self.view(), config_result=result)

    # -- admin engine/model facet (AP-FINAL-DELIVERY) ---------------------------
    async def _models_call(self, operation, *, expected_context=None, mutation=True, **kwargs):
        """Shared admin binding: verified key, same origin/generation/session.

        The context (lease epoch, the very key, verification, origin,
        generation, session) is checked right before every request
        (``authorize``, also for readbacks) and again after every answer.
        401/403 revoke this lease's admin verification and drop the snapshot
        unless a newer lease state exists meanwhile; an old answer is never
        applied to a new context. Nothing is retried here.
        """
        self._guard()
        generation = self.settings.session.generation
        epoch = self._admin_epoch
        key = self._key
        if not key or self._verified_generation != generation:
            raise SettingsError("admin_check_required")
        service = getattr(self.settings, "models", None)
        if service is None:
            raise SettingsError("unsupported_key")
        session_id = expected_context.session_id if expected_context is not None else None

        def current():
            return epoch == self._admin_epoch and self._key == key

        def authorize():
            self._guard(generation)
            if not current() or self._verified_generation != generation:
                raise SettingsError("admin_check_required")
            if expected_context is not None and self.context().session_id != session_id:
                raise SettingsError("apply_context_changed")

        if expected_context is not None:
            self._guard(expected_context.generation)
        authorize()
        try:
            result = await getattr(service, operation)(admin_key=key, origin=self.origin, authorize=authorize,
                                                       **kwargs)
        except SettingsError as error:
            with self._lease_lock:
                if error.code == "server_origin_changed":
                    self._key = None
                    self._verified_generation = None
                    self._models = None
                if current():
                    if error.status in (401, 403) or error.code in ("admin_unauthorized", "admin_disabled"):
                        self._verified_generation = None
                        self._models = None
                    self._models_error = error.code
                    self._models_result = None
            raise
        with self._lease_lock:
            authorize()
            snapshot = result[0] if isinstance(result, tuple) else result
            self._models = snapshot
            self._models_error = None
            self._models_result = operation if mutation else None
            if isinstance(result, tuple) and operation == "switch" and isinstance(result[1], Mapping):
                self._models_result = "switch_reloaded" if result[1].get("reloaded") is True else "switch_saved"
        if operation in ("switch", "load", "unload") and self.on_model_state_changed is not None:
            self.on_model_state_changed()
        return self.view()

    async def models_read(self):
        return await self._models_call("read", mutation=False)

    async def models_switch(self, final, realtime, shared, *, expected, expected_context=None):
        if not isinstance(expected, (tuple, list)) or len(expected) != 3:
            raise SettingsError("invalid_type")
        return await self._models_call("switch", selection=Selection(final, realtime, shared),
                                       expected=Selection(*expected), expected_context=expected_context)

    async def models_lifecycle(self, changes, *, expected, expected_context=None):
        if not isinstance(changes, Mapping) or not isinstance(expected, Mapping):
            raise SettingsError("invalid_type")
        return await self._models_call("configure_lifecycle", changes=dict(changes), expected=dict(expected),
                                       expected_context=expected_context)

    async def models_load(self, *, expected_context=None):
        return await self._models_call("load", expected_context=expected_context)

    async def models_unload(self, *, expected_context=None):
        return await self._models_call("unload", expected_context=expected_context)

    def _candidate(self, profile, repair_fields=()):
        if not isinstance(profile, dict):
            raise SettingsError("invalid_profile")
        candidate = V2Profile(**deepcopy(profile))
        try:
            ControlConfig(**candidate.controls)
        except DuplicateControlHotkey:
            raise SettingsError("duplicate_control_hotkey") from None
        except (ValueError, TypeError):
            # Invalid data still follows the existing migration/repair path.
            pass
        # Migration provenance isn't an editable UI value. Only expressly
        # acknowledged, represented fields may be repaired; unknowns survive.
        candidate.unresolved = deepcopy(self.settings.profile.unresolved)
        candidate.retired = deepcopy(self.settings.profile.retired)
        typed = getattr(self.settings, "uses_config", False)
        local_repairs = ("wake_words", "session.mode", "session.trigger_flags", "hotkey")
        for key in repair_fields:
            is_preference = self.settings.can_profile_edit(key) if typed else key in NA_KEYS
            if key not in local_repairs and not is_preference:
                raise SettingsError("unsupported_profile_repair")
            if is_preference and key not in candidate.desired_settings:
                raise SettingsError("profile_repair_value_required")
            candidate.unresolved.pop(key, None)
        candidate = migrate_profile({"v2_profile": asdict(candidate)}, self.settings.catalog)
        if candidate.issues or candidate.unresolved:
            raise SettingsError("profile_repair_required")
        candidate.require_ready()
        if self.settings.catalog is None or self.settings.catalog_stale:
            raise SettingsError("catalog_unavailable")
        old = self.settings.profile
        # A profile RESET in an already wake-capable session uses that
        # session's admission baseline even if today's server default changed.
        check_selection = candidate.wake_word and (not typed or candidate.wake_word_ids is not None
                                                   or not old.wake_word or candidate.manual != old.manual)
        defaults = self.settings.admission_defaults if typed else self.settings.server_requested
        ids = validate_wake_preference(self.settings.catalog, candidate.wake_word_ids, check_selection, defaults)
        if candidate.wake_word and candidate.wake_word_ids is not None:
            candidate.wake_word_ids = list(ids)
        if typed:
            if (not candidate.wake_word and candidate.wake_word_ids
                    and candidate.wake_word_ids != old.wake_word_ids):
                raise SettingsError("wake_word_selection_not_allowed")
            changes = {key: value for key, value in candidate.desired_settings.items()
                       if old.desired_settings.get(key, UNSET) != value}
            if changes:
                self.settings._validate_changes(changes, "session", candidate.desired_settings)
            ControlConfig(**candidate.controls)
            return candidate
        for key in candidate.desired_settings:
            if key not in (*NA_KEYS, *UNSUPPORTED_SESSION):
                raise SettingsError("not_individually_startable")
            if key in UNSUPPORTED_SESSION and candidate.desired_settings[key] != self.settings.profile.desired_settings.get(key):
                raise SettingsError("not_individually_startable")
        changes = {key: value for key, value in candidate.desired_settings.items() if key in NA_KEYS}
        if changes:
            self.settings._validate_changes(changes, "session", changes)
        ControlConfig(**candidate.controls)
        return candidate

    async def apply_profile(self, profile, context, *, choice=None, drain_choice=None, repair_fields=(),
                            expected_profile=None, expected_session_revision=None, expected_catalog_revision=None,
                            session_fields=None):
        """No destruction without a fresh, explicit, identity-bound choice.

        Defer persists a future-session wish and leaves input/drain untouched.
        Finish waits for actual terminals; cancel closes only the captured ID.
        Drain loss additionally needs 'discard', otherwise wait or reject.
        Timeouts retain the wish and current connection for a later retry.
        """
        async with self._lock:
            self._guard(context.generation)
            current = self.context()
            if current != context:
                raise SettingsError("apply_context_changed")
            old = self.settings.profile
            report = self.settings.report()
            if expected_profile is not None and (
                    freeze(asdict(old)) != expected_profile or report.session_revision != expected_session_revision
                    or report.catalog_revision != expected_catalog_revision):
                raise SettingsError("settings_revision_conflict")
            candidate = self._candidate(profile, repair_fields)
            if session_fields is not None:
                if not isinstance(session_fields, (list, tuple)):
                    raise SettingsError("invalid_profile")
                fields = set()
                for field in session_fields:
                    if isinstance(field, str) and field in ("manual", "wake_word", "wake_word_ids"):
                        fields.add(field)
                    elif (isinstance(field, (list, tuple)) and len(field) == 2
                          and field[0] == "desired" and isinstance(field[1], str)
                          and (self.settings.can_profile_edit(field[1]) if getattr(self.settings, "uses_config", False)
                               else field[1] in NA_KEYS)):
                        fields.add(tuple(field))
                    else:
                        raise SettingsError("invalid_profile")
                session_fields = tuple(fields)
            # Saved/deferred intent may already differ from the current Hello.
            # Compare with the authoritative connection, not the saved profile.
            mirror = self.mirror.mirror.view
            configured = mirror.trigger.get("configured", {})
            # An in-progress resync can hide the public status while the last
            # mirror still protects open input on the same connection.
            same_binding = (current.session_id is not None and mirror.session_id == current.session_id
                            and mirror.generation == current.generation)
            active = (old.manual, old.wake_word, tuple(old.wake_word_ids or ()) if old.wake_word else ())
            if same_binding:
                active = (configured.get("manual", old.manual), configured.get("wakeWord", old.wake_word),
                          tuple(mirror.effective_settings.get("wakeWord.selection", ())))
            typed = getattr(self.settings, "uses_config", False)
            changed_fields = None
            if typed:
                trigger_fields = {"manual", "wake_word", "wake_word_ids"}
                changed_fields = set(session_fields or ())
                changed_fields.update(field for field in trigger_fields
                                      if getattr(candidate, field) != getattr(old, field))
                changed_fields.update(("desired", key)
                                      for key in old.desired_settings.keys() | candidate.desired_settings.keys()
                                      if old.desired_settings.get(key, UNSET) != candidate.desired_settings.get(key, UNSET))
                if changed_fields & trigger_fields:
                    changed_fields.update(trigger_fields)
                reconnect = self.settings.profile_requires_reconnect(old, candidate, active, session_fields)
            else:
                reconnect = (candidate.manual, candidate.wake_word,
                             tuple(candidate.wake_word_ids or ()) if candidate.wake_word else ()) != active
            choice = ApplyChoice(choice) if choice is not None else None
            if reconnect and current.activation_id and choice is None:
                raise SettingsError("activation_choice_required")
            if reconnect and current.drain_ids and choice != ApplyChoice.DEFER and drain_choice not in ("wait", "discard"):
                raise SettingsError("drain_choice_required")
            if self.persist_profile is None:
                raise SettingsError("profile_persistence_required")
            # Port must be transactional and return normally only on commit.
            async def persist_and_adopt():
                self._guard(context.generation)
                if self.context() != context:
                    raise SettingsError("apply_context_changed")
                try:
                    if self.persist_profile_fields is not None:
                        result = self.persist_profile_fields(deepcopy(candidate), session_fields=session_fields)
                    else:
                        result = self.persist_profile(deepcopy(candidate))
                    if inspect.isawaitable(result):
                        await result
                except SettingsError:
                    raise
                except Exception:
                    raise SettingsError("profile_persistence_failed") from None
                self.settings.profile = candidate
                self.controls.config = ControlConfig(**candidate.controls)
                self.settings._publish()
            # Async composition can marshal Win32 work to Qt and disk work to
            # a worker. Closing the dialog cannot interrupt an atomic commit
            # between persistence and adoption of the corresponding controls.
            commit = asyncio.create_task(persist_and_adopt())
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                await commit
                raise
            self._guard(context.generation)
            if not reconnect:
                if self.settings.session.is_ready:
                    binding = self.settings.session.binding
                    if typed:
                        await self.settings.apply_session(binding, expected_revision=expected_session_revision,
                                                          fields=changed_fields)
                    else:
                        await self.settings.apply_session()
                    self._guard(context.generation)
                    if self.confirm_profile is not None:
                        # Consume-once, same task, no interleaving: the record
                        # belongs to this apply (RR-001). None means the apply
                        # left nothing verifiable behind — nothing to confirm.
                        await self.confirm_profile(binding, self.settings.take_last_apply())
                        self._guard(context.generation)
                return self.view()
            if choice == ApplyChoice.DEFER or current.session_id is None:
                return self.view()
            binding = self.settings.session.binding
            view = self.mirror.mirror.view
            if not self.settings.session.is_ready or not view.operations_ready or view.snapshot_pending:
                raise SettingsError("apply_context_changed")
            desired_pauses = self.controls.pause_view
            try:
                # No new manual/wake activation while finishing/waiting. The
                # existing input remains open until the chosen command.
                await self.controls.set_pause("manual", True)
                await self.controls.set_pause("wakeWord", True)
                # Suppression acks request mirror clarification. Controlservice
                # deliberately refuses activation commands until that snapshot.
                await self.settings.refresh_session(binding)
                self._guard(context.generation)
                if self.context().activation_id != current.activation_id:
                    raise SettingsError("apply_context_changed")
                allowed_drains = set(current.drain_ids) | {current.activation_id}
                if set(self.context().drain_ids) - allowed_drains:
                    raise SettingsError("apply_context_changed")
                if current.activation_id:
                    action = "cancel" if choice == ApplyChoice.CANCEL else "finish"
                    intent = ControlIntent(context.generation, current.session_id, action, current.activation_id)
                    result = await self.controls.control(action, intent=intent)
                    if result is None or not result.ack.accepted:
                        raise SettingsError("activation_close_rejected")
                async def wait_safe():
                    while True:
                        self._guard(context.generation)
                        v = self.mirror.mirror.view
                        if self.settings.session.binding is not binding:
                            raise TransportLost("settings UI session lost")
                        if v.input.activation_id not in (None, current.activation_id):
                            raise SettingsError("apply_context_changed")
                        if set(self.context().drain_ids) - allowed_drains:
                            raise SettingsError("apply_context_changed")
                        if (v.operations_ready and not v.snapshot_pending and v.input.activation_id is None
                                and (drain_choice == "discard" or not self.context().drain_ids)):
                            return
                        await asyncio.sleep(.05)
                try:
                    await asyncio.wait_for(wait_safe(), self.wait_timeout)
                except TimeoutError:
                    raise SettingsError("drain_pending_retry") from None
                self._guard(context.generation)
                # Restore intent in transport memory before reconnect bootstrap.
                self.controls._desired = (desired_pauses.desired_manual, desired_pauses.desired_wake_word)
                self.settings.session.set_desired_suppression(*self.controls._desired)
                await self.settings.session.reconnect(binding, "user_settings_apply")
                return self.view()
            finally:
                # Also restore pauses after failure, cancellation or disconnect.
                await self.controls.set_pause("manual", desired_pauses.desired_manual)
                await self.controls.set_pause("wakeWord", desired_pauses.desired_wake_word)
