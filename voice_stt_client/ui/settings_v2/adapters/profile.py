"""Profile and session wishes through ``SettingsUISession.apply_profile``.

Keys: ``control.<field>`` (ControlConfig), ``profile.manual`` /
``profile.wake_word`` (trigger flags), ``session.<key>`` (16 session facets),
``profile.repair_confirmed`` and read-only ``status.*`` texts.

Values only come from the current ``SettingsUIView``; the report keeps the
persisted profile wish (requested), the confirmed connection state
(effective) and the server default (default) apart. Every submission is *one*
profile candidate and one ``apply_profile`` request on the settings lease.

Outcomes:
* controls: APPLIED after the confirmed commit (registration + persistence);
* trigger flags and wake selection: APPLIED only if the connected session
  reports the same values, otherwise PENDING (next connection);
* NA session wishes: APPLIED when the session reports them effective,
  otherwise PENDING (next activation);
* errors: if the readback shows the profile persisted, PENDING with the
  reason; else the classified outcome. Unclear mutations are UNKNOWN and are
  never retried automatically.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

from dynamic_settings_widget import (
    UNSET, ActionResult, AdapterDescription, ChoicesChanged, KeyMeta, MetadataChanged, Option, WriteRequest,
    WriteResult, WriteStatus,
)

from voice_stt_client.core.settings_contract import Definition, Facet, Operation, valid_revision
from voice_stt_client.core.settings_integration.outcomes import message
from voice_stt_client.core.settings_integration.values import thaw
from voice_stt_client.core.settings_ui_service import ApplyChoice
from voice_stt_client.core.settings_service import (
    NA_KEYS, SESSION_KEYS, SUPPRESSION_KEYS, SettingsError,
    profile_reconnect_required, profile_value_error, session_preference, validate_wake_preference,
)
from voice_stt_client.core.v2_controls import ActiveAction, ControlConfig, DuplicateControlHotkey
from voice_stt_client.core.v2_profile import V2Profile
from voice_stt_client.ui.v2_settings_dialog import HOTKEY_LABELS

from .base import EXTENDED, PageAdapter, chain, confirmed_write, rejected, status_of
from .config_actions import action_outcome, config_operations, operation_meta, remote_action
from .server_values import READ_ONLY, code_default, describe_value, key_meta, less_than_conflict, schema_datatype, to_page, to_protocol

CONTROL_PREFIX, SESSION_PREFIX = "control.", "session."
FLAGS = {"profile.manual": ("manual", "manual"), "profile.wake_word": ("wake_word", "wakeWord")}
REPAIR_KEY = "profile.repair_confirmed"
STATUS_KEYS = ("status.trigger", "status.session", "status.server", "status.profile")
PROFILE_SOURCE_TEXT = {
    "stored": "gespeichertes Serverprofil",
    "server_default": "Serverstandard (noch kein Profil gespeichert)",
    "override": "temporärer Override (nur diese Laufzeit)",
    "user": "ausdrückliche Benutzeränderung (Bestätigung ausstehend)",
}


def profile_status_text(v) -> str:
    origin = getattr(v, "profile_origin", None) if v is not None else None
    if not origin:
        if v is not None and getattr(v, "connected_ready", False):
            return f"Server: {v.origin} · Quelle: nicht ermittelt"
        return "Keine betriebsbereite Verbindung – kein Serverprofil aktiv."
    parts = [f"Server: {origin.get('url')}",
             "Quelle: " + PROFILE_SOURCE_TEXT.get(origin.get("source"), str(origin.get("source")))]
    if origin.get("updatedAt"):
        parts.append(f"gespeichert am {origin['updatedAt']}")
    status = origin.get("loadStatus")
    if status in ("invalid", "unreadable", "newer_schema"):
        parts.append("gespeichertes Profil nicht lesbar – Serverstandard verwendet, Datei unverändert")
    fallbacks = origin.get("fallbacks") or ()
    if fallbacks:
        parts.append("Ersatzwerte: " + ", ".join(
            f"{f.get('key')} ({f.get('reason')})" for f in fallbacks))
    return " · ".join(parts)
SELECTION = "wakeWord.selection"
REPAIRABLE = ("wake_words", "session.mode", "session.trigger_flags", "hotkey", *NA_KEYS)
CONTROL_FIELDS = tuple(ControlConfig.__dataclass_fields__)


def control_page_value(field: str, value: Any) -> Any:
    if field.endswith("_key"):
        return value or None
    if field.endswith("_action"):
        return str(getattr(value, "value", value))
    return value


def wake_options(view) -> list[Option]:
    entries = view.catalog.entries if view is not None and view.catalog is not None else {}
    selected = list(view.profile["wake_word_ids"] or ()) if view is not None else []
    options = []
    for key in dict.fromkeys((*entries, *selected)):
        entry = entries.get(key)
        if entry is None:
            options.append(Option(key, key, available=False, unavailable_reason="ID fehlt im Serverkatalog"))
            continue
        backend = view.server_requested.get("wakeWord.inferenceBackend", "auto")
        allowed = entry["backends"].values() if backend == "auto" else (entry["backends"].get(backend, {}),)
        available = (bool(entry["available"]) and any(item.get("available") for item in allowed)
                     and key not in view.server_requested.get("wakeWord.globalDisabledIds", ()))
        options.append(Option(key, str(entry["displayName"]), available=available,
                              unavailable_reason="" if available else str(entry.get("unavailableReason") or "nicht verfügbar")))
    return options


def _session_keys(view):
    if not getattr(view, "uses_config", False):
        return SESSION_KEYS
    return tuple(dict.fromkeys((*SUPPRESSION_KEYS, *(key for key, definition in view.schema.items()
                if definition.declared_scope == "session" and definition.read_auth == "session"
                and not definition.secret))))


def _profile_writable(view, key):
    definition = view.schema.get(key)
    if isinstance(definition, Definition) and (definition.type in READ_ONLY or definition.read_auth != "session"
                                               or definition.secret):
        return False
    if key == SELECTION:
        if definition is None or not getattr(view, "uses_config", False):
            return definition is not None
        if definition.address.context.facet == Facet.SESSION:
            return definition.write_auth == "session" and Operation.SET in definition.operations
        return definition.declared_auth == "session" and definition.writable and definition.has_server_default
    return session_preference(definition, key)


class ProfileAdapter(PageAdapter):
    STATUS_REPORT_KEYS = ("status.trigger", "status.session", "status.server")

    def __init__(self, coordinator, lease, *, expected: Mapping[str, str], decide: Callable,
                 hotkey_suggestion: Optional[Callable[[list], Optional[str]]] = None):
        super().__init__("profile", coordinator)
        self.lease = lease
        self.expected = dict(expected)          # session key -> page datatype
        self.decide = decide
        self.hotkey_suggestion = hotkey_suggestion
        # GUI thread, before every send: (view, profile, reconnecting keys) -> record or None.
        self.on_apply_sending: Optional[Callable] = None
        self._view = None
        self._schema_id = None
        self._catalog_revision = None

    # -- GUI thread ----------------------------------------------------------------
    def take_view(self, view, *, emit: bool = True) -> None:
        with self.lock:
            self._view = view
        schema_id = (view.origin, view.schema, view.server_effective, view.settings.session_id,
                     getattr(view, "config_undo_keys", ()))
        if schema_id != self._schema_id:
            self._schema_id = schema_id
            if emit:
                self.emit(MetadataChanged())
        revision = (view.settings.catalog_revision, view.settings.catalog_stale, tuple(wake_options(view)))
        if revision != self._catalog_revision:
            self._catalog_revision = revision
            if emit:
                self.emit(ChoicesChanged("wakewords"))
        self.publish(self._reports(view), emit=emit, complete=True)

    def context_changed(self) -> None:
        with self.lock:
            self._view = None
        # DSW clears its choices at the context boundary, even when the next
        # lease opens on the same connection and catalog revision.
        self._catalog_revision = None
        self.publish((), complete=True)

    def view(self):
        with self.lock:
            return self._view

    def _reports(self, v) -> list:
        reports = []
        controls = v.profile["controls"]
        for field in CONTROL_FIELDS:
            reports.append(self.make_report(CONTROL_PREFIX + field, effective=control_page_value(field, controls[field])))
        for key, (profile_field, wire) in FLAGS.items():
            wish = v.profile[profile_field]
            if v.connected_ready:
                connected = v.connected_triggers.get(wire)
                reports.append(self.make_report(
                    key, effective=connected, requested=wish,
                    effective_from="" if connected == wish else "ab der nächsten Verbindung",
                    message_text="" if connected == wish else "Im Profil gespeichert; die aktuelle Verbindung nutzt noch den bisherigen Wert."))
            else:
                reports.append(self.make_report(key, requested=wish, effective_from="ab der nächsten betriebsbereiten Verbindung",
                                                message_text="Keine betriebsbereite Verbindung – Wirksamkeit unbestätigt."))
        for key in _session_keys(v):
            reports.append(self._session_report(v, key))
        unresolved = list(v.profile["unresolved"])
        reports.append(self.make_report(REPAIR_KEY, effective=False,
                                        message_text=("Offene Migrationswerte: " + ", ".join(unresolved)) if unresolved
                                        else "Keine offenen Migrationswerte."))
        reports.extend(self._status_reports(v))
        return reports

    def _session_report(self, v, key: str):
        report_key = SESSION_PREFIX + key
        definition = v.schema.get(key)
        settings = v.settings
        state = getattr(settings, "states", {}).get(key)
        connected = settings.session_id is not None
        if key in SUPPRESSION_KEYS:
            desired = v.pause.desired_manual if key.endswith("manual") else v.pause.desired_wake_word
            confirmed = v.pause.confirmed_manual if key.endswith("manual") else v.pause.confirmed_wake_word
            return self.make_report(report_key, effective=confirmed if confirmed is not None else UNSET, requested=desired,
                                    message_text=message("read_only_runtime_authority"))
        if definition is None:
            return self.make_report(report_key, available=False, message_text=message("unsupported_key"))
        if key == SELECTION:
            typed = getattr(v, "uses_config", False)
            ids = v.profile["wake_word_ids"]
            confirmed = settings.effective.get(key, UNSET) if typed else (
                list(v.connected_wake_ids) if v.connected_ready else UNSET)
            effective = thaw(confirmed) if confirmed is not UNSET else UNSET
            wish = (thaw(settings.requested.get(key, UNSET)) if typed and ids is None else list(ids or ()))
            pending = (v.profile["wake_word"] and (effective is UNSET or effective != wish))
            return self.make_report(report_key, requested=wish, effective=effective,
                                    default=thaw(v.server_effective.get(key, UNSET)),
                                    effective_from=_effect(definition) if pending else "",
                                    message_text=state.application_status if typed and state else "",
                                    authority=(v.origin, v.context.generation, getattr(self.lease, "revision", None),
                                               settings.session_id, settings.session_revision, wish)
                                    if typed else UNSET, state=state,
                                    requested_source="profile" if ids is not None else None,
                                    application_status="pending" if pending and wish is not UNSET else None)
        try:
            datatype = self.expected.get(key)
            requested_server = to_page(definition, state.requested if state else settings.requested.get(key, UNSET),
                                       datatype=datatype)
            effective = to_page(definition, state.effective if state else settings.effective.get(key, UNSET),
                                datatype=datatype) if connected else UNSET
            defaults = v.server_effective if getattr(v, "uses_config", False) else v.server_requested
            server_default = to_page(definition, defaults.get(key, UNSET), datatype=datatype)
            schema_default = to_page(definition, code_default(definition), datatype=datatype)
            desired = v.profile["desired_settings"]
            wish = to_page(definition, desired.get(key, UNSET), datatype=datatype)
        except ValueError:
            return self.make_report(report_key, available=False, message_text="Wert nicht exakt darstellbar.")
        requested = wish if wish is not UNSET else requested_server
        writable = session_preference(definition, key)
        if not writable:
            requested = requested_server
        parts = [f"Bestätigt angefordert: {describe_value(requested_server)}",
                 f"Serverdefault: {describe_value(server_default)}",
                 f"Schema-Startwert: {describe_value(schema_default)}"]
        if not writable and key not in SUPPRESSION_KEYS:
            parts.append(message("not_individually_startable"))
        if not connected:
            parts.append("Nicht verbunden – Wirksamkeit unbestätigt.")
        if state is not None:
            parts.append(state.application_status)
        return self.make_report(report_key, effective=effective, requested=requested,
                                available=requested is not UNSET or effective is not UNSET,
                                default=server_default if server_default is not UNSET else schema_default,
                                effective_from=_effect(definition) if effective is UNSET or effective != requested else "",
                                message_text=" · ".join(parts),
                                authority=(v.origin, v.context.generation, getattr(self.lease, "revision", None),
                                           settings.session_id, settings.session_revision, requested)
                                if getattr(v, "uses_config", False) else UNSET,
                                state=state, requested_source="profile" if writable and wish is not UNSET else None,
                                application_status="pending" if writable and wish is not UNSET and key in settings.pending
                                else None)

    def _status_reports(self, v) -> list:
        reconnect = _reconnect_pending(v)
        if v.connected_ready:
            trigger = ("Aktuelle Verbindung: Manuell " + describe_value(v.connected_triggers.get("manual"))
                       + ", Wake " + describe_value(v.connected_triggers.get("wakeWord"))
                       + (". Gespeicherte Trigger-/Wake-Auswahl ist noch vorgemerkt." if reconnect
                          else ". Gespeichertes Triggerprofil ist wirksam."))
        else:
            trigger = "Keine betriebsbereite Verbindung. Die wirksamen Trigger sind noch nicht bestätigt."
        pending = ", ".join(sorted(v.settings.pending)) or "keine"
        session = (f"Sessionrevision {describe_value(v.settings.session_revision)} · Serverrevision "
                   f"{describe_value(v.settings.server_revision)} · Katalogrevision "
                   f"{describe_value(v.settings.catalog_revision)} · Ausstehend: {pending}")
        server = f"{v.origin}" + (" · Metadatenfehler: " + str(v.metadata_error) if v.metadata_error else "")
        return [self.make_report("status.trigger", effective=trigger),
                self.make_report("status.session", effective=session),
                self.make_report("status.server", effective=server),
                self.make_report("status.profile", effective=profile_status_text(v))]

    # -- worker threads ------------------------------------------------------------------
    def describe(self):
        v = self.view()
        keys: dict[str, KeyMeta] = {}
        for field in CONTROL_FIELDS:
            datatype = "hotkey" if field.endswith("_key") else "choice" if field.endswith("_action") else "bool"
            keys[CONTROL_PREFIX + field] = KeyMeta(datatype, writable=True,
                                                   constraints={"optional": True} if datatype == "hotkey" else {})
        for key in FLAGS:
            keys[key] = KeyMeta("bool", writable=True)
        keys[REPAIR_KEY] = KeyMeta("bool", writable=bool(v is not None and v.profile["unresolved"]))
        for key in STATUS_KEYS:
            keys[key] = KeyMeta("string", writable=False)
        if v is None:
            return AdapterDescription(keys=keys, complete=False)
        for key in _session_keys(v):
            definition = v.schema.get(key)
            if definition is None:
                if key in SUPPRESSION_KEYS:
                    keys[SESSION_PREFIX + key] = KeyMeta("bool", writable=False)
                continue
            writable = _profile_writable(v, key)
            default = UNSET
            try:
                defaults = v.server_effective if getattr(v, "uses_config", False) else v.server_requested
                default = to_page(definition, defaults.get(key, UNSET), datatype=self.expected.get(key))
            except ValueError:
                default = UNSET
            extra = ""
            if not writable and key not in SUPPRESSION_KEYS and (
                    not isinstance(definition, Definition) or definition.type not in READ_ONLY):
                extra = message("not_individually_startable")
            elif key in SUPPRESSION_KEYS:
                extra = message("read_only_runtime_authority")
            meta = key_meta(definition, self.expected.get(key, schema_datatype(definition)), writable=writable, default=default,
                            choices_list="wakewords" if key == SELECTION else None, extra=extra,
                            operations=self._operations(v, key, definition, writable))
            if meta is not None:
                keys[SESSION_PREFIX + key] = meta
        return AdapterDescription(keys=keys, complete=True)

    def _operations(self, view, key, definition, writable):
        if not EXTENDED or not isinstance(definition, Definition) or key in SUPPRESSION_KEYS:
            return {}
        ready = view.settings.session_id is not None and valid_revision(view.settings.session_revision)
        ops = {}
        if ready and definition.address.context.facet == Facet.SESSION:
            ops.update(config_operations(definition, context_ready=definition.write_auth == "session",
                                        undo=key in getattr(view, "config_undo_keys", ())))
        if ready and writable:
            ops.update(set_profile=operation_meta("binding_profile", value=True),
                       reset_profile=operation_meta("binding_profile"))
        return ops

    @staticmethod
    def config_key(key):
        return SESSION_PREFIX + key

    def config_binding(self, view, bound_key):
        if not isinstance(bound_key, str) or not bound_key.startswith(SESSION_PREFIX):
            raise KeyError
        key = bound_key[len(SESSION_PREFIX):]
        if key not in _session_keys(view) or key in SUPPRESSION_KEYS:
            raise KeyError
        definition = view.schema[key]
        operations = self._operations(view, key, definition, _profile_writable(view, key))
        return definition, operations, view.settings.session_revision

    def choices(self, list_name):
        if list_name != "wakewords":
            return super().choices(list_name)
        return wake_options(self.view())

    def write(self, changes):
        v = self.view()
        if v is None:
            return rejected(changes, message("lease_unavailable"), WriteStatus.FAILED)
        known = {CONTROL_PREFIX + f for f in CONTROL_FIELDS} | set(FLAGS) | {REPAIR_KEY} | {
            SESSION_PREFIX + k for k in _session_keys(v)}
        if any(c.key not in known for c in changes):
            return rejected(changes, message("unsupported_key"))
        for change in changes:
            key = change.key[len(SESSION_PREFIX):] if change.key.startswith(SESSION_PREFIX) else None
            if key in SUPPRESSION_KEYS:
                return rejected(changes, message("read_only_runtime_authority"))
            if key is not None and not _profile_writable(v, key):
                return rejected(changes, message("not_individually_startable"))
        conflicts = self.check_revisions(changes)
        if conflicts:
            return [WriteResult(c.key, WriteStatus.CONFLICT if c.key in conflicts else WriteStatus.REJECTED,
                                message("stale_revision") if c.key in conflicts
                                else "Zusammen mit einem Konflikt eingereicht – nichts übernommen.",
                                self.current(c.key)) for c in changes]
        try:
            profile, repairs = self.candidate(v, {c.key: c.value for c in changes})
        except _Rejected as rejection:
            return rejected(changes, rejection.text, report=self.current)
        keys = [c.key for c in changes]
        lease_revision = self.lease.revision
        return self.submit("profile.apply", keys, lambda completion: self._start_apply(
            completion, profile, repairs, tuple(changes), v, lease_revision))

    def invoke(self, action, params):
        if action == "config":
            return remote_action(self, Facet.SESSION, params)
        if action == "binding_config" and EXTENDED:
            return remote_action(self, Facet.SESSION, params, binding=True)
        if action == "binding_profile" and EXTENDED:
            return self._invoke_profile(params, binding=True)
        if action not in ("set_profile", "reset_profile"):
            return super().invoke(action, params)
        return self._invoke_profile(dict(params, operation=action)) if isinstance(params, Mapping) and (
            "operation" not in params) else ActionResult(False, message("invalid_config_request"))

    def _invoke_profile(self, params, *, binding=False):
        v = self.view()
        if v is None or not getattr(v, "uses_config", False):
            return ActionResult(False, message("config_feature_unavailable"))
        if not isinstance(params, Mapping):
            return action_outcome("invalid_config_request", WriteStatus.REJECTED)
        action = params.get("operation")
        if action not in ("set_profile", "reset_profile"):
            return action_outcome("unsupported_operation", WriteStatus.REJECTED)
        reset = action == "reset_profile"
        required = {"key", "base_revision", "operation"}
        if not reset:
            required.add("value")
        if not isinstance(params, Mapping) or params.keys() != required or not isinstance(params["key"], str):
            return ActionResult(False, message("invalid_config_request"))
        revision = params["base_revision"]
        key = params["key"]
        if binding:
            try:
                definition, capabilities, authority_revision = self.config_binding(v, key)
            except KeyError:
                return action_outcome("unsupported_key", WriteStatus.REJECTED)
            if action not in capabilities:
                return action_outcome("unsupported_operation", WriteStatus.REJECTED)
            if not valid_revision(revision) or revision != self.revision(key) or not valid_revision(authority_revision):
                return action_outcome("stale_revision", WriteStatus.CONFLICT)
            key = key[len(SESSION_PREFIX):]
        elif not valid_revision(revision) or revision != v.settings.session_revision:
            return ActionResult(False, message("settings_revision_conflict"))
        definition = v.schema.get(key)
        if not _profile_writable(v, key):
            return ActionResult(False, message("unsupported_key"))
        profile = thaw(v.profile)
        value = params.get("value", UNSET)
        if binding and not reset:
            try:
                value = to_protocol(definition, value, datatype=self.expected.get(key))
            except ValueError:
                return action_outcome("invalid_value", WriteStatus.REJECTED)
        if not reset and not definition.accepts(value):
            return ActionResult(False, message("invalid_type"))
        if key == SELECTION:
            profile["wake_word_ids"] = None if reset else list(value)
        elif reset:
            profile["desired_settings"].pop(key, None)
        else:
            profile["desired_settings"][key] = thaw(value)
        bound = SESSION_PREFIX + key
        lease_revision = self.lease.revision
        pending = self.submit(f"profile.{action}", (bound,), lambda completion: self._start_apply(
            completion, profile, (), (WriteRequest(bound, value, revision if binding else self.revision(bound)),),
            v, lease_revision))
        return chain(pending, lambda items: ActionResult(items[0].status in (WriteStatus.APPLIED, WriteStatus.PENDING),
                     items[0].message, {"status": items[0].status, "key": key},
                     **({"status": items[0].status, "details": items[0].details} if EXTENDED else {})))

    def candidate(self, v, values: Mapping[str, Any]):
        """(profile dict, repair fields) or _Rejected -- the shared candidate."""
        profile = thaw(v.profile)
        repairs: list[str] = []
        for key, value in values.items():
            if key.startswith(CONTROL_PREFIX):
                field = key[len(CONTROL_PREFIX):]
                profile["controls"][field] = ("" if value is None else value) if field.endswith("_key") else value
            elif key in FLAGS:
                profile[FLAGS[key][0]] = value
            elif key == REPAIR_KEY:
                if value is True:
                    repairs = [k for k in v.profile["unresolved"] if k in REPAIRABLE]
            else:
                setting = key[len(SESSION_PREFIX):]
                definition = v.schema.get(setting)
                if definition is None:
                    raise _Rejected(message("unsupported_key"))
                if setting == SELECTION:
                    if not isinstance(value, list):
                        raise _Rejected(message("invalid_type"))
                    profile["wake_word_ids"] = list(value)
                    continue
                try:
                    wire = to_protocol(definition, value, datatype=self.expected.get(setting))
                    if error := profile_value_error(definition, wire):
                        raise _Rejected(message(error))
                except ValueError:
                    raise _Rejected(message("invalid_seconds")) from None
                profile["desired_settings"][setting] = wire
        if not profile["manual"] and not profile["wake_word"]:
            raise _Rejected(message("trigger_required"))
        try:
            ControlConfig(**profile["controls"])
        except DuplicateControlHotkey as error:
            raise _Rejected(f"{error.chord} ist für „{HOTKEY_LABELS.get(error.first, error.first)}“ und "
                            f"„{HOTKEY_LABELS.get(error.second, error.second)}“ belegt. Bitte unterschiedliche "
                            "Hotkeys wählen.") from None
        except (ValueError, TypeError):
            raise _Rejected("Ungültiger Hotkey oder ungültige Aktion.") from None
        # lessThan relations on the shared candidate (requested state + wishes).
        bundle = dict(v.server_requested)
        bundle.update(thaw(v.settings.requested))
        bundle.update(profile["desired_settings"])
        if less_than_conflict(v.schema, bundle):
            raise _Rejected(message("cross_field_conflict"))
        if v.catalog is not None and (profile["wake_word"] or SESSION_PREFIX + SELECTION in values):
            try:
                validate_wake_preference(v.catalog, profile["wake_word_ids"], profile["wake_word"], v.server_requested)
            except SettingsError as error:
                raise _Rejected(message(error.code)) from None
        return profile, repairs

    # -- GUI thread (job) -------------------------------------------------------------------
    def _start_apply(self, completion, profile, repairs, changes, expected, lease_revision) -> None:
        keys = [change.key for change in changes]
        settings_keys = [key[len(SESSION_PREFIX):] for key in keys if key.startswith(SESSION_PREFIX)]

        def current():
            v = self.lease.view
            if (v is None or self.lease.revision != lease_revision
                    or (v.origin, v.context.generation, v.context.session_id) != (
                        expected.origin, expected.context.generation, expected.context.session_id)
                    or v.profile != expected.profile or v.settings.session_revision != expected.settings.session_revision
                    or v.settings.catalog_revision != expected.settings.catalog_revision or self.check_revisions(changes)
                    or any(v.schema.get(key) != expected.schema.get(key) for key in settings_keys)):
                completion.resolve(rejected_keys(keys, message("stale_revision"), WriteStatus.CONFLICT, self.current))
                return None
            return v

        v = current()
        if v is None:
            return
        context = v.context
        old = v.profile
        active = (v.connected_triggers.get("manual", old["manual"]),
                  v.connected_triggers.get("wakeWord", old["wake_word"]), v.connected_wake_ids)
        setup_fields = {("desired", key[len(SESSION_PREFIX):]) for key in keys if key.startswith(SESSION_PREFIX)}
        reconnect = profile_reconnect_required(V2Profile(**thaw(old)), V2Profile(**profile), active, v.schema,
            getattr(v.settings, "states", {}), uses_config=getattr(v, "uses_config", False), fields=setup_fields)

        def run(plan) -> None:
            if plan is None:
                completion.resolve(rejected_keys(keys, message("decision_cancelled"), WriteStatus.REJECTED,
                                                 self.current))
                return
            if not completion.active or current() is None:
                return
            choice, drain = plan
            # The full candidate contains readback values and possibly runtime
            # overrides. Only these explicitly submitted session fields are
            # persistence wishes, even for an explicit same-value confirmation.
            session_fields = []
            for key in keys:
                if key in FLAGS:
                    session_fields.append(FLAGS[key][0])
                elif key == SESSION_PREFIX + SELECTION:
                    session_fields.append("wake_word_ids")
                elif key.startswith(SESSION_PREFIX):
                    name = key[len(SESSION_PREFIX):]
                    if session_preference(v.schema.get(name), name):
                        session_fields.append(("desired", name))
            payload = dict(profile=profile, context=context, choice=choice, drain_choice=drain, repair_fields=repairs,
                           expected_profile=expected.profile, expected_session_revision=expected.settings.session_revision,
                           expected_catalog_revision=expected.settings.catalog_revision,
                           session_fields=tuple(session_fields))
            tracked = None
            if self.on_apply_sending is not None:
                reconnecting = reconnect and choice != ApplyChoice.DEFER and context.session_id is not None
                tracked = self.on_apply_sending(v, profile, keys if reconnecting else ())

            def answered(reply) -> None:
                completion.resolve(self._results(reply, profile, keys))
                if tracked is not None:
                    # The lease may hide the answer behind the context change.
                    tracked.reply(getattr(reply, "core_error", reply.error))

            if not self.lease.send("apply_profile", payload, answered):
                completion.resolve(rejected_keys(keys, message("lease_unavailable"), WriteStatus.FAILED, self.current))

        if reconnect and (context.activation_id or context.drain_ids):
            self.decide(context, run)
        else:
            run((None, None))

    def _results(self, reply, profile, keys) -> list:
        view = reply.view
        if view is not None:
            self.take_view(view)
        if reply.error is None and view is not None:
            if EXTENDED and not _persisted(view, profile, keys):
                return rejected_keys(keys, message("settings_readback_unconfirmed"), WriteStatus.UNKNOWN, self.current)
            return [self._success(view, key) for key in keys]
        code = reply.error or "settings_operation_failed"
        text = message(code)
        if code == "hotkey_registration_failed" and self.hotkey_suggestion is not None:
            excluded = [value for value in profile["controls"].values() if isinstance(value, str) and value]
            suggestion = self.hotkey_suggestion(excluded)
            if suggestion:
                text += f" Vorschlag: {suggestion} (derzeit frei, noch nicht aktiviert)."
        saved = view is not None and _persisted(view, profile, keys)
        if code == "drain_pending_retry" and EXTENDED and not saved:
            return rejected_keys(keys, message("settings_readback_unconfirmed"), WriteStatus.UNKNOWN, self.current)
        if (code == "drain_pending_retry"
                or saved and not getattr(view, "uses_config", False)):
            return [confirmed_write(key, WriteStatus.PENDING, text, self.current(key)) for key in keys]
        status = status_of(code)
        errors = getattr(reply, "field_errors", ())
        fields = {error.field: error.code for error in errors}
        return [confirmed_write(key, status, message(fields[key[len(SESSION_PREFIX):]])
                            if key.startswith(SESSION_PREFIX) and key[len(SESSION_PREFIX):] in fields else text,
                            self.current(key), errors=errors) for key in keys]

    def _success(self, view, key) -> WriteResult:
        report = self.current(key)
        if (getattr(view, "uses_config", False) and (key.startswith(SESSION_PREFIX) or key in FLAGS)
                and (getattr(view, "profile_origin", None) or {}).get("source") == "user"):
            if EXTENDED and key.startswith(SESSION_PREFIX):
                setting = key[len(SESSION_PREFIX):]
                inherits = (view.profile["wake_word_ids"] is None if setting == SELECTION
                            else setting not in view.profile["desired_settings"])
                if inherits:
                    return confirmed_write(key, WriteStatus.UNKNOWN, message("settings_readback_unconfirmed"), report)
            return confirmed_write(key, WriteStatus.PENDING, "Bestätigung des Profilwunsches steht aus.", report,
                                   reports=(report,) if report is not None else ())
        pending = report is not None and report.requested is not UNSET and (
            report.effective is UNSET or not _equal(report.requested, report.effective))
        if pending:
            return confirmed_write(key, WriteStatus.PENDING, report.effective_from or "Gespeichert; wirksam später.", report,
                                   reports=(report,))
        return confirmed_write(key, WriteStatus.APPLIED, "Übernommen.", report,
                               reports=(report,) if report is not None else ())


class _Rejected(Exception):
    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


def rejected_keys(keys, text, status, report) -> list:
    return [WriteResult(key, status, text, report(key)) for key in keys]


def _equal(a, b) -> bool:
    from .base import same_value
    return same_value(a, b)


def _effect(definition) -> str:
    from .server_values import effect_text
    return effect_text(definition)


def _reconnect_pending(v) -> bool:
    if (v.profile["manual"], v.profile["wake_word"]) != (
            v.connected_triggers.get("manual"), v.connected_triggers.get("wakeWord")):
        return True
    return (not getattr(v, "uses_config", False) and v.profile["wake_word"]
            and tuple(v.profile["wake_word_ids"] or ()) != v.connected_wake_ids)


def _persisted(view, profile, keys) -> bool:
    """Readback: does the authoritative profile already hold the submitted values?"""
    current = thaw(view.profile)
    for key in keys:
        if key.startswith(CONTROL_PREFIX):
            field = key[len(CONTROL_PREFIX):]
            if current["controls"].get(field) != profile["controls"].get(field):
                return False
        elif key in FLAGS:
            if current[FLAGS[key][0]] != profile[FLAGS[key][0]]:
                return False
        elif key == SESSION_PREFIX + SELECTION:
            if current["wake_word_ids"] != profile["wake_word_ids"]:
                return False
        elif key.startswith(SESSION_PREFIX):
            setting = key[len(SESSION_PREFIX):]
            if not _equal(current["desired_settings"].get(setting, UNSET), profile["desired_settings"].get(setting, UNSET)):
                return False
        elif key == REPAIR_KEY:
            if current["unresolved"]:
                return False
    return True


__all__ = ["ProfileAdapter", "control_page_value", "wake_options", "ActiveAction"]
