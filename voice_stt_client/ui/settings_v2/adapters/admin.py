"""Server defaults (admin) through the settings lease.

* Permission ``server_admin`` (DSW auth mode ``credentials``) is granted only
  by a confirmed ``verify`` -- never by a view flag alone. A later view whose
  ``admin_verified`` is false, a 401/403 answer or a context change revokes it.
* ``revoke`` (DSW lock) rebuilds the lease: the old ``SettingsUISession``
  with its in-memory key is invalidated. The saved key is never deleted
  implicitly; deleting is the explicit, confirmed action ``delete_credential``.
* The saved key is used by authenticating with ``SAVED_KEY``: the adapter
  then runs ``load_credential`` and ``verify`` without the key ever reaching
  the page.
* ``patch_server`` is one request per submission; ms values are converted
  exactly, ``lessThanKeys`` are checked on the full server candidate.
* Engines & Modelle / Modell-Lifecycle (``models.*``) are the separate model
  operations of ``adapters/models.py`` behind the same permission.
"""
from __future__ import annotations

from typing import Any, Mapping

from dynamic_settings_widget import (
    UNSET, ActionResult, AdapterDescription, AuthResult, ChoicesChanged, KeyMeta, MetadataChanged, Option,
    PermissionChanged, WriteResult, WriteStatus,
)

from voice_stt_client.core.settings_integration.outcomes import Outcome, classify, message
from voice_stt_client.core.settings_integration.values import thaw
from voice_stt_client.core.settings_service import SERVER_DEFAULT_KEYS, SettingsError
from voice_stt_client.core.settings_service import profile_value_error
from voice_stt_client.core.settings_contract import Facet, Operation

from .base import EXTENDED, PageAdapter, chain, confirmed_write, rejected, same_value, status_of
from .config_actions import config_operations, remote_action
from .models import (
    LIFECYCLE_STATUS, MODEL_ACTIONS, MODEL_CHOICES, MODEL_STATUS, MODEL_WRITE_KEYS, ModelFacetMixin,
)
from .profile import wake_options
from .server_values import (
    READ_ONLY, code_default, describe_value, effect_text, key_meta, less_than_conflict, schema_datatype, to_page, to_protocol,
)

SCOPE = "server_admin"
SAVED_KEY = "\x00saved-credential\x00"  # sentinel, never a valid key (contains NUL)
REMEMBER_KEY, STATUS_KEY = "remember_key", "status"


def _server_schema(view):
    return view.server_schema if getattr(view, "uses_config", False) else view.schema


def _server_keys(view):
    if not getattr(view, "uses_config", False):
        return SERVER_DEFAULT_KEYS
    return tuple(key for key, definition in _server_schema(view).items()
                 if definition.read_auth == "session" and not definition.secret
                 and (definition.declared_scope == "server" or definition.has_server_default))


class AdminAdapter(ModelFacetMixin, PageAdapter):
    STATUS_REPORT_KEYS = ("status", MODEL_STATUS, LIFECYCLE_STATUS)
    SCOPE = SCOPE

    def __init__(self, coordinator, lease, *, expected: Mapping[str, str], confirm=None):
        super().__init__("admin", coordinator)
        self._init_models(confirm)
        self.lease = lease
        self.expected = dict(expected)
        self._view = None
        self._schema_id = None
        self._catalog_revision = None
        self._granted = False
        self.grant_revision = 0
        self._remember = False
        self._note = ""

    def _set_grant(self, granted):
        if self._granted != granted:
            self.grant_revision += 1
            self._granted = granted
            self.emit(MetadataChanged())

    # -- GUI thread -------------------------------------------------------------------
    def take_view(self, view, *, emit: bool = True) -> None:
        with self.lock:
            self._view = view
        schema_id = (view.origin, _server_schema(view))
        if schema_id != self._schema_id:
            self._schema_id = schema_id
            if emit:
                self.emit(MetadataChanged())
        catalog_stamp = (view.settings.catalog_revision, view.settings.catalog_stale, tuple(wake_options(view)))
        if catalog_stamp != self._catalog_revision:
            self._catalog_revision = catalog_stamp
            if emit:
                self.emit(ChoicesChanged("wakewords"))
        if self._granted and not view.admin_verified:
            self._set_grant(False)
            if emit:
                self.emit(PermissionChanged(SCOPE, False, message("admin_check_required")))
        self._take_models(view, emit)
        self.publish(self._reports(view), emit=emit, complete=True)

    def context_changed(self) -> None:
        """Origin changed (server switch): permission and key end with the old lease."""
        with self.lock:
            self._set_grant(False)
            self._view = None
        self.publish((), complete=True)
        self.emit(PermissionChanged(SCOPE, False, message("admin_check_required")))

    def view(self):
        with self.lock:
            return self._view

    def _reports(self, v) -> list:
        reports = []
        model_keys = self._model_keys()
        for key in _server_keys(v):
            if key in model_keys:
                continue
            definition = _server_schema(v).get(key)
            if definition is None:
                reports.append(self.make_report(key, available=False, message_text=message("unsupported_key")))
                continue
            try:
                datatype = self.expected.get(key)
                requested = to_page(definition, v.server_requested.get(key, UNSET), datatype=datatype)
                effective = to_page(definition, v.server_effective.get(key, UNSET), datatype=datatype)
                default = to_page(definition, code_default(definition), datatype=datatype)
            except ValueError:
                reports.append(self.make_report(key, available=False, message_text="Wert nicht exakt darstellbar."))
                continue
            if requested is UNSET and effective is UNSET:
                reports.append(self.make_report(key, available=False, message_text="Serverwert nicht gemeldet.",
                                               state=getattr(v.settings, "server_states", {}).get(key)))
                continue
            pending = effective is UNSET or (requested is not UNSET and thaw(requested) != thaw(effective))
            state = getattr(v.settings, "server_states", {}).get(key)
            reports.append(self.make_report(
                key, effective=effective, requested=requested, default=default,
                effective_from=effect_text(definition) if pending else "",
                message_text=f"Serverrevision {describe_value(v.settings.server_revision)} · Schema-Startwert "
                             f"{describe_value(default)}" + (f" · {state.application_status}" if state else ""),
                authority=(v.origin, v.context.generation, getattr(self.lease, "revision", None),
                           v.settings.server_revision, requested)
                if getattr(v, "uses_config", False) else UNSET, state=state))
        reports.append(self.make_report(REMEMBER_KEY, effective=self._remember))
        reports.append(self.make_report(STATUS_KEY, effective=self._status_text(v)))
        reports.extend(self._model_reports(v))
        return reports

    def _status_text(self, v) -> str:
        parts = ["Admin-Key geprüft." if self._granted and v.admin_verified else "Gesperrt – Admin-Key prüfen.",
                 "Key im Credential Manager gespeichert." if v.credential_saved
                 else "Keine bestätigte dauerhafte Speicherung.",
                 f"Ziel: {v.credential_target}"]
        if self._note:
            parts.append(self._note)
        return " ".join(parts)

    def _set_note(self, text: str) -> None:
        self._note = text
        v = self.view()
        if v is not None:
            self.publish([self.make_report(STATUS_KEY, effective=self._status_text(v))])

    # -- worker threads ---------------------------------------------------------------------
    def describe(self):
        v = self.view()
        keys = {REMEMBER_KEY: KeyMeta("bool", writable=True), STATUS_KEY: KeyMeta("string", writable=False)}
        keys.update(self._model_keys())
        if v is None:
            return AdapterDescription(keys=keys, complete=False)
        for key in _server_keys(v):
            if key in keys:
                continue
            definition = _server_schema(v).get(key)
            if definition is None:
                continue
            choices = {"wakeWord.globalDisabledIds": "wakewords", "wakeWord.inferenceBackend": "inference_backends"}
            writable = not getattr(v, "uses_config", False) or (
                definition.write_auth == "admin" and Operation.SET in definition.operations)
            try:
                default = to_page(definition, code_default(definition), datatype=self.expected.get(key))
            except (TypeError, ValueError):
                default = UNSET
            meta = key_meta(definition, self.expected.get(key, schema_datatype(definition)), writable=writable,
                            permission=SCOPE if writable else None, default=default, choices_list=choices.get(key),
                            operations=self._operations(v, definition))
            if meta is not None:
                keys[key] = meta
        return AdapterDescription(keys=keys, complete=True)

    def _operations(self, view, definition):
        if not getattr(view, "uses_config", False):
            return {}
        return config_operations(definition, permission=SCOPE, granted=self._granted and view.admin_verified,
                                 context_ready=definition.write_auth == "admin")

    @staticmethod
    def config_key(key):
        return key

    def config_binding(self, view, key):
        if not isinstance(key, str) or key not in _server_keys(view) or key in self._model_keys():
            raise KeyError
        definition = _server_schema(view)[key]
        return definition, self._operations(view, definition), view.settings.server_revision

    def choices(self, list_name):
        if list_name == MODEL_CHOICES:
            return self._model_choices()
        v = self.view()
        if list_name == "wakewords":
            options = wake_options(v)
            listed = {o.value for o in options}
            disabled = list(v.server_requested.get("wakeWord.globalDisabledIds", ())) if v is not None else []
            options.extend(Option(item, item, available=False, unavailable_reason="ID fehlt im Serverkatalog")
                           for item in disabled if item not in listed)
            return options
        if list_name == "inference_backends":
            definition = _server_schema(v).get("wakeWord.inferenceBackend") if v is not None else None
            if definition is None:
                return []
            raw = thaw(definition.constraints)
            return [Option(value, str(value)) for value in raw.get("allowedValues", raw.get("allowed", ()))]
        return super().choices(list_name)

    def authenticate(self, scope, credentials):
        if scope != SCOPE:
            return AuthResult(False, "Unbekannter Berechtigungsbereich")
        secret = credentials.get("key")
        key = secret.reveal() if hasattr(secret, "reveal") else secret
        if not isinstance(key, str) or not key:
            return AuthResult(False, message("admin_key_required"))
        saved = key == SAVED_KEY
        remember = self._remember and not saved
        # The key lives only in this job's closure until the verify request
        # has handed it to the existing SettingsUISession (never stored here).
        job_key = None if saved else key
        stamp = self._context_stamp()
        if stamp is None:
            return AuthResult(False, message("lease_unavailable"))

        def start(completion) -> None:
            if stamp != self._context_stamp():
                completion.resolve(AuthResult(False, message("connection_changed")))
                return
            self._start_verify(completion, job_key, saved, remember)

        future = self.coordinator.submit("admin.verify", start)
        return chain(future, lambda result: result,
                     lambda error: AuthResult(False, message(getattr(error, "code", "settings_operation_failed"))))

    def _context_stamp(self):
        view = self.lease.view
        if view is None:
            return None
        return self.lease.revision, view.origin, view.context.generation, view.context.session_id

    def revoke(self, scope):
        if scope != SCOPE:
            return None
        self._set_grant(False)
        self.lease.revoke_admin()
        self._set_note("")
        v = self.view()
        if v is not None:
            self.publish(self._model_reports(v))
        return None

    def write(self, changes):
        models = [c for c in changes if c.key in MODEL_WRITE_KEYS]
        if models:
            others = [c for c in changes if c.key not in MODEL_WRITE_KEYS]
            if others:
                return rejected(changes, "Modelle, Serverdefaults und lokale Werte bitte getrennt übernehmen.")
            return self._write_models(models)
        local = [c for c in changes if c.key == REMEMBER_KEY]
        server = [c for c in changes if c.key != REMEMBER_KEY]
        results = []
        for change in local:
            if type(change.value) is not bool:
                results.append(WriteResult(change.key, WriteStatus.REJECTED, message("invalid_type")))
                continue
            self._remember = change.value
            report = self.make_report(REMEMBER_KEY, effective=change.value)
            self.publish([report], emit=False)
            results.append(WriteResult(change.key, WriteStatus.APPLIED,
                                       "Gilt für die nächste erfolgreiche Prüfung.", report))
        if not server:
            return results
        if results:
            # Mixed batches do not happen with apply=immediate; keep them apart.
            return results + rejected(server, "Bitte Serverdefaults getrennt übernehmen.")
        return self._write_server(server)

    def _write_server(self, changes):
        v = self.view()
        if v is None:
            return rejected(changes, message("lease_unavailable"), WriteStatus.FAILED)
        if any(c.key not in _server_keys(v) for c in changes):
            return rejected(changes, message("unsupported_key"))
        if not (self._granted and v.admin_verified):
            return rejected(changes, message("admin_check_required"), WriteStatus.DENIED, self.current)
        conflicts = self.check_revisions(changes)
        if conflicts:
            return [WriteResult(c.key, WriteStatus.CONFLICT if c.key in conflicts else WriteStatus.REJECTED,
                                message("stale_revision") if c.key in conflicts
                                else "Zusammen mit einem Konflikt eingereicht – nichts übernommen.",
                                self.current(c.key)) for c in changes]
        patch: dict[str, Any] = {}
        for change in changes:
            definition = _server_schema(v).get(change.key)
            if definition is None:
                return rejected(changes, message("unsupported_key"))
            if getattr(v, "uses_config", False) and (
                    definition.type in READ_ONLY or definition.write_auth != "admin"
                    or Operation.SET not in definition.operations):
                return rejected(changes, message("unsupported_operation"), report=self.current)
            try:
                wire = to_protocol(definition, change.value, datatype=self.expected.get(change.key))
            except ValueError:
                return rejected(changes, message("invalid_seconds"), report=self.current)
            if error := profile_value_error(definition, wire):
                return rejected(changes, message(error), report=self.current)
            patch[change.key] = wire
        bundle = thaw(v.server_requested)
        bundle.update(patch)
        if less_than_conflict(_server_schema(v), bundle):
            return rejected(changes, message("cross_field_conflict"), report=self.current)
        keys = [c.key for c in changes]
        stamp = self._context_stamp()
        grant = self.grant_revision
        return self.submit("admin.patch_server", keys, lambda completion: self._start_patch(
            completion, patch, tuple(changes), stamp, v.settings.server_revision, v.settings.catalog_revision, grant))

    def invoke(self, action, params):
        if action == "config":
            return remote_action(self, Facet.SERVER, params)
        if action == "binding_config" and EXTENDED:
            return remote_action(self, Facet.SERVER, params, binding=True)
        if action in MODEL_ACTIONS:
            return self._invoke_models(action)
        if action != "delete_credential":
            return super().invoke(action, params)
        stamp = self._context_stamp()

        def start(completion):
            if stamp is None or stamp != self._context_stamp():
                completion.resolve(ActionResult(False, message("connection_changed")))
            else:
                self._start_delete(completion)

        future = self.coordinator.submit("admin.delete_credential", start)
        return chain(future, lambda result: result)

    # -- GUI thread (jobs) --------------------------------------------------------------------
    def _start_verify(self, completion, key, saved: bool, remember: bool) -> None:
        stamp = self._context_stamp()
        self._set_grant(False)
        self.emit(PermissionChanged(SCOPE, False, message("admin_check_required")))

        def verified(reply) -> None:
            if stamp != self._context_stamp():
                completion.resolve(AuthResult(False, message("connection_changed")))
                return
            view = reply.view
            verified_in_memory = reply.error == "credential_store_unavailable"
            granted = view is not None and view.admin_verified and (reply.error is None or verified_in_memory)
            self._set_grant(granted)
            if view is not None:
                self.take_view(view)
            if verified_in_memory and granted:
                self._set_note(message("credential_store_unavailable"))
            if granted:
                completion.resolve(AuthResult(True, "Admin-Key geprüft."))
                self._read_models_after_verify()
            else:
                completion.resolve(AuthResult(False, message(reply.error or "admin_check_required")))

        def loaded(reply) -> None:
            if stamp != self._context_stamp():
                completion.resolve(AuthResult(False, message("connection_changed")))
                return
            if reply.view is not None:
                self.take_view(reply.view)
            if reply.error is not None:
                completion.resolve(AuthResult(False, message(reply.error)))
                return
            if not reply.view.credential_saved:
                completion.resolve(AuthResult(False, "Für diesen Server ist kein Admin-Key gespeichert."))
                return
            if not self.lease.send("verify", {"key": None, "remember": False}, verified):
                completion.resolve(AuthResult(False, message("lease_unavailable")))

        if saved:
            started = self.lease.send("load_credential", {}, loaded)
        else:
            started = self.lease.send("verify", {"key": key, "remember": remember}, verified)
        if not started:
            completion.resolve(AuthResult(False, message("lease_unavailable")))

    def _start_patch(self, completion, patch: dict, changes, stamp, revision, catalog_revision, grant) -> None:
        keys = [change.key for change in changes]
        view = self.lease.view
        if (view is None or stamp != self._context_stamp() or not self._granted or grant != self.grant_revision
                or not view.admin_verified or view.settings.server_revision != revision
                or view.settings.catalog_revision != catalog_revision or self.check_revisions(changes)):
            completion.resolve(rejected(changes, message("stale_revision"), WriteStatus.CONFLICT, self.current))
            return

        def done(reply) -> None:
            view = reply.view
            if view is not None:
                self.take_view(view)
            if reply.error is None and view is not None:
                if grant != self.grant_revision:
                    completion.resolve(rejected(changes, message("config_outcome_unknown"), WriteStatus.UNKNOWN))
                else:
                    completion.resolve([self._patched(view, key, patch[key]) for key in keys])
                return
            code = reply.error or "settings_operation_failed"
            outcome = classify(code)
            if outcome is Outcome.DENIED and self._granted:
                self._set_grant(False)
                self.emit(PermissionChanged(SCOPE, False, message(code)))
            errors = getattr(reply, "field_errors", ())
            fields = {error.field: error.code for error in errors}
            completion.resolve([confirmed_write(key, status_of(code), message(fields.get(key, code)), self.current(key),
                                                errors=errors)
                                for key in keys])

        if not self.lease.send("patch_server", {"changes": dict(patch), "expected_revision": revision,
                                                "expected_context": view.context}, done):
            completion.resolve([WriteResult(key, WriteStatus.FAILED, message("lease_unavailable"), self.current(key))
                                for key in keys])

    def _patched(self, view, key, wire) -> WriteResult:
        report = self.current(key)
        confirmed = key in view.server_requested and same_value(thaw(view.server_requested[key]), wire)
        if not confirmed:
            return WriteResult(key, WriteStatus.UNKNOWN, message("server_patch_not_confirmed"), report)
        if key in view.server_effective and same_value(thaw(view.server_effective[key]), wire):
            return confirmed_write(key, WriteStatus.APPLIED, "Serverdefault übernommen.", report)
        return confirmed_write(key, WriteStatus.PENDING, report.effective_from if report else "später wirksam", report)

    def _start_delete(self, completion) -> None:
        def done(reply) -> None:
            if reply.view is not None:
                self.take_view(reply.view)
            if reply.error is None:
                if self._granted:
                    self._set_grant(False)
                    self.emit(PermissionChanged(SCOPE, False, "Gespeicherter Key gelöscht – erneut prüfen."))
                completion.resolve(ActionResult(True, "Gespeicherter Admin-Key gelöscht."))
            else:
                completion.resolve(ActionResult(False, message(reply.error)))

        if not self.lease.send("delete_credential", {}, done):
            completion.resolve(ActionResult(False, message("lease_unavailable")))
