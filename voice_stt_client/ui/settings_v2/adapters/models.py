"""Engine/model selection and model lifecycle on the existing admin adapter.

The facet lives on ``AdminAdapter`` so that every model key carries the same
permission ``server_admin`` of the single admin auth area -- there is no
second key handling and no HTTP from here. All server I/O goes through the
settings lease (``models_*`` operations of ``SettingsUISession``) and the
Qt-free ``core.model_admin`` service.

Display states (fail closed):

* locked / not yet read / unread after an error: unavailable, with reason;
* requested = the server's active lane configuration; effective only while the
  model workers are confirmed loaded; otherwise *pending* ("beim nächsten
  Laden" / "wird geladen");
* an unclear mutation shows "unbestätigt" and refuses further writes until
  an explicit "Modellstatus neu lesen".

Every switch, lifecycle change, load and unload is confirmed explicitly
first: the change is server-wide and may affect other sessions. The own
session is never reconnected or stopped from here.
"""
from __future__ import annotations

from typing import Optional

from dynamic_settings_widget import UNSET, ActionResult, ChoicesChanged, KeyMeta, Option, WriteResult, WriteStatus

from voice_stt_client.core.model_admin import LIFECYCLE_FIELDS, selection_of
from voice_stt_client.core.settings_integration.outcomes import Outcome, classify, message

from .base import rejected, status_of

MODEL_FINAL, MODEL_SHARED, MODEL_REALTIME = "models.final", "models.realtime_shared", "models.realtime"
SELECTION_KEYS = (MODEL_FINAL, MODEL_SHARED, MODEL_REALTIME)
LIFECYCLE_KEYS = tuple(f"models.lifecycle.{name}" for name in LIFECYCLE_FIELDS)
MODEL_STATUS, LIFECYCLE_STATUS = "models.status", "models.lifecycle_status"
MODEL_WRITE_KEYS = (*SELECTION_KEYS, *LIFECYCLE_KEYS)
MODEL_REPORT_KEYS = (*MODEL_WRITE_KEYS, MODEL_STATUS, LIFECYCLE_STATUS)
MODEL_ACTIONS = ("models_read", "models_load", "models_unload")
MODEL_CHOICES = "model_options"

ENGINE_LABELS = {"faster_whisper": "Faster-Whisper", "kroko_onnx": "Kroko"}
STATE_LABELS = {"loaded": "geladen", "unloaded": "entladen", "loading": "wird geladen …",
                "unloading": "wird entladen …", "error": "Fehler beim Laden"}
LABELS = {
    MODEL_FINAL: ("Final-Engine und -Modell", "Serverweites Hauptmodell für bestätigte Texte."),
    MODEL_SHARED: ("Realtime nutzt das Hauptmodell", "sharedWithFinal: eine gemeinsame Modellinstanz für beide Lanes."),
    MODEL_REALTIME: ("Realtime-Engine und -Modell", "Nur wirksam, wenn das Hauptmodell nicht geteilt wird."),
    "models.lifecycle.automaticUnloadEnabled": ("Automatisch entladen", "Modelle nach Leerlauf entladen (serverweit)."),
    "models.lifecycle.idleTimeoutSeconds": ("Leerlauf bis zum Entladen", "Sekunden ohne Modellaktivität; mindestens 1."),
    "models.lifecycle.memoryPolicyEnabled": ("CPU-Speicherrichtlinie", "Begrenzt große Modellkombinationen auf CPU."),
    "models.lifecycle.allowTwoMediumModels": ("Zwei Medium-Modelle erlauben", "Erhöht das Limit der Speicherrichtlinie auf zwei."),
    MODEL_STATUS: ("Modellstatus", ""),
    LIFECYCLE_STATUS: ("Lifecycle-Status", ""),
}
SERVERWIDE = ("Diese Änderung gilt serverweit für alle Sitzungen und Clients dieses Servers. Laufende "
              "Transkriptionen anderer Sitzungen können dabei unterbrochen werden. Die eigene Verbindung wird "
              "nicht automatisch neu aufgebaut; bei Bedarf „Neu verbinden“ verwenden.")


def option_label(item) -> str:
    label = f"{ENGINE_LABELS.get(item.engine, item.engine)} · {item.id}"
    if item.switch_requires_license_check:
        label += " (Lizenzprüfung beim Wechsel)"
    return label


def _reason(item) -> str:
    if item.selectable:
        return ""
    if not item.eligible:
        return "Nicht freigegeben (Lizenz/Katalog)" + (f": {item.problems[0]}" if item.problems else "")
    return f"Nicht validiert ({item.validation_state})" + (f": {item.problems[0]}" if item.problems else "")


class ModelFacetMixin:
    """Mixed into ``AdminAdapter``; uses its lease, coordinator and grant."""

    def _init_models(self, confirm) -> None:
        self.confirm = confirm
        self._catalog_signature = None

    # -- GUI thread ---------------------------------------------------------------
    def _models_of(self, view):
        return getattr(view, "models", None) if view is not None else None

    def _take_models(self, view, emit: bool) -> None:
        models = self._models_of(view)
        snapshot = models.snapshot if models is not None else None
        signature = tuple((item.value, item.available, item.switch_requires_license_check)
                          for item in snapshot.catalog) if snapshot else None
        if signature != self._catalog_signature:
            self._catalog_signature = signature
            if emit:
                self.emit(ChoicesChanged(MODEL_CHOICES))

    def _model_reports(self, view) -> list:
        models = self._models_of(view)
        granted = self._granted and view.admin_verified
        if models is None or not granted:
            # GET /api/models is admin-only: without a verified key there is no server
            # value at all, so the facet is shown locked/unavailable (fail closed).
            text = "Gesperrt – Admin-Key prüfen; danach wird der Modellstatus gelesen."
            return [self.make_report(key, available=False, message_text=text) for key in MODEL_WRITE_KEYS] + [
                self.make_report(MODEL_STATUS, effective=text), self.make_report(LIFECYCLE_STATUS, effective=text)]
        snapshot = models.snapshot
        if snapshot is None:
            text = ("Modellstatus noch nicht gelesen. „Modellstatus neu lesen“ verwenden."
                    if models.last_error is None else message(models.last_error))
            return [self.make_report(key, available=False, message_text=text) for key in MODEL_WRITE_KEYS] + [
                self.make_report(MODEL_STATUS, effective=text), self.make_report(LIFECYCLE_STATUS, effective=text)]
        life = snapshot.lifecycle
        if models.reconcile_required:
            pending = "Unbestätigter Vorgang – Modellstatus neu lesen."
        elif life.state == "loading":
            pending = "wird geladen …"
        elif life.state == "unloading":
            pending = "wird entladen …"
        elif not life.loaded:
            pending = "beim nächsten Laden der Modelle"
        else:
            pending = ""
        selection = selection_of(snapshot)
        effective = (lambda value: value) if pending == "" else (lambda value: UNSET)
        lane_text = "Serverweit aktiv" + (f" · Modelle {STATE_LABELS.get(life.state, life.state)}")
        reports = [
            self.make_report(MODEL_FINAL, requested=selection.final, effective=effective(selection.final),
                             effective_from=pending, message_text=lane_text),
            self.make_report(MODEL_SHARED, requested=selection.shared, effective=effective(selection.shared),
                             effective_from=pending, message_text="sharedWithFinal laut Server"),
            self.make_report(MODEL_REALTIME, requested=selection.realtime, effective=effective(selection.realtime),
                             effective_from=pending, message_text="Teilt das Hauptmodell" if selection.shared
                             else lane_text),
        ]
        for name, value in life.requested().items():
            reports.append(self.make_report(f"models.lifecycle.{name}", requested=value, effective=value,
                                            message_text="Serverweit, sofort wirksam"))
        reports.append(self.make_report(MODEL_STATUS, effective=self._model_status_text(models)))
        reports.append(self.make_report(LIFECYCLE_STATUS, effective=self._lifecycle_text(models)))
        return reports

    def _model_status_text(self, models) -> str:
        snapshot = models.snapshot
        usable = sum(1 for item in snapshot.catalog if item.available)
        parts = [f"Katalog: {usable} von {len(snapshot.catalog)} Modellen verfügbar."]
        management = snapshot.management
        if management.readiness or management.state:
            ready = {True: "MINIMUM_READY erreicht", False: "MINIMUM_READY nicht erreicht"}.get(
                management.minimum_ready, "Bereitschaft unbekannt")
            parts.append(f"Modellverwaltung {management.state or '—'} · {ready}.")
        if management.refresh_required:
            parts.append("Server meldet: Katalog-Aktualisierung erforderlich.")
        if management.kroko_status:
            pro = {True: "Pro freigegeben (modellgebunden)", False: "Community"}.get(management.kroko_pro_enabled,
                                                                                     "Pro-Status unbekannt")
            parts.append(f"Kroko-Lizenz: {management.kroko_status} · {pro}.")
        if management.kroko_restart_required:
            parts.append("Kroko: Server meldet Neustart erforderlich.")
        if models.reconcile_required:
            parts.append(message("models_reconcile_required"))
        elif models.last_error:
            parts.append(message(models.last_error))
        elif models.last_result:
            parts.append({"switch_reloaded": "Modellwechsel bestätigt; Worker neu geladen.",
                          "switch_saved": "Modellwahl gespeichert. Der Server lädt das neue Modell bei Bedarf.",
                          "configure_lifecycle": "Lifecycle-Einstellung bestätigt.",
                          "load": "Laden bestätigt.", "unload": "Entladen bestätigt."}.get(models.last_result, ""))
        return " ".join(part for part in parts if part)

    def _lifecycle_text(self, models) -> str:
        life = models.snapshot.lifecycle
        parts = [f"Zustand: {STATE_LABELS.get(life.state, life.state)}."]
        if life.state == "unloaded" and life.automatic_unload:
            parts.append("Automatisches Entladen ist aktiv – das ist kein Fehler; Modelle laden bei Bedarf.")
        if life.idle_remaining is not None:
            parts.append(f"Entladen in {life.idle_remaining:.0f} s ohne Aktivität.")
        if life.error:
            parts.append("Der Server meldet einen Ladefehler.")
        if life.medium_limit is not None:
            parts.append(f"Medium-Äquivalente erlaubt: {life.medium_limit}.")
        return " ".join(parts)

    # -- worker threads -----------------------------------------------------------
    def _model_keys(self) -> dict:
        keys = {}
        for key in MODEL_WRITE_KEYS:
            label, description = LABELS[key]
            if key in (MODEL_FINAL, MODEL_REALTIME):
                keys[key] = KeyMeta("choice", label, description, writable=True, permission=self.SCOPE,
                                    choices_list=MODEL_CHOICES)
            elif key.endswith("idleTimeoutSeconds"):
                keys[key] = KeyMeta("float", label, description, writable=True, permission=self.SCOPE,
                                    constraints={"min": 1.0, "unit": "s", "step": 1.0})
            else:
                keys[key] = KeyMeta("bool", label, description, writable=True, permission=self.SCOPE)
        for key in (MODEL_STATUS, LIFECYCLE_STATUS):
            keys[key] = KeyMeta("string", LABELS[key][0], writable=False)
        return keys

    def _model_choices(self) -> list:
        models = self._models_of(self.view())
        snapshot = models.snapshot if models is not None else None
        if snapshot is None:
            return []
        options = [Option(item.value, option_label(item), item.validation_state, available=item.selectable,
                          unavailable_reason=_reason(item)) for item in snapshot.catalog]
        listed = {option.value for option in options}
        selection = selection_of(snapshot)
        for value in (selection.final, selection.realtime):
            if value not in listed:
                listed.add(value)
                options.append(Option(value, value.replace("/", " · ", 1), available=False,
                                      unavailable_reason="Aktiv, aber nicht im Serverkatalog"))
        return options

    def _model_gate(self) -> Optional[str]:
        view = self.view()
        if view is None:
            return "lease_unavailable"
        if not (self._granted and view.admin_verified):
            return "admin_check_required"
        models = self._models_of(view)
        if models is None or models.snapshot is None:
            return "models_read_failed"
        if models.reconcile_required:
            return "models_reconcile_required"
        return None

    def _write_models(self, changes) -> list:
        keys = [change.key for change in changes]
        selection = [c for c in changes if c.key in SELECTION_KEYS]
        lifecycle = [c for c in changes if c.key in LIFECYCLE_KEYS]
        if selection and lifecycle:
            return rejected(changes, "Modellwahl und Lifecycle sind getrennte Vorgänge – bitte einzeln übernehmen.")
        code = self._model_gate()
        if code is not None:
            status = WriteStatus.DENIED if code == "admin_check_required" else WriteStatus.FAILED
            return rejected(changes, message(code), status, self.current)
        conflicts = self.check_revisions(changes)
        if conflicts:
            return rejected(changes, message("stale_revision"), WriteStatus.CONFLICT, self.current)
        view = self.view()
        snapshot = view.models.snapshot
        stamp = self._context_stamp()
        if selection:
            current = selection_of(snapshot)
            values = {c.key: c.value for c in selection}
            final = values.get(MODEL_FINAL, current.final)
            shared = values.get(MODEL_SHARED, current.shared)
            realtime = values.get(MODEL_REALTIME, current.realtime)
            if type(shared) is not bool or not isinstance(final, str) or not isinstance(realtime, str):
                return rejected(changes, message("invalid_type"), report=self.current)
            entry = snapshot.entry(final)
            rt_entry = snapshot.entry(final if shared else realtime)
            text = (f"Serverweiten Modellwechsel ausführen?\n\nFinal: {option_label(entry) if entry else final}\n"
                    f"Realtime: {'teilt das Hauptmodell' if shared else (option_label(rt_entry) if rt_entry else realtime)}"
                    f"\n\nDer Server lädt dafür die Modell-Worker neu (sofern geladen). {SERVERWIDE}")
            payload = {"final": final, "realtime": realtime, "shared": shared,
                       "expected": (current.final, current.realtime, current.shared)}
            return self.submit("admin.models_switch", keys, lambda completion: self._start_model_write(
                completion, "models_switch", payload, tuple(changes), stamp, text))
        lifecycle_values = {c.key.rsplit(".", 1)[-1]: c.value for c in lifecycle}
        text = ("Lifecycle der Servermodelle ändern?\n\n" + "\n".join(
            f"{LABELS['models.lifecycle.' + name][0]}: {value}" for name, value in lifecycle_values.items())
                + f"\n\n{SERVERWIDE}")
        payload = {"changes": lifecycle_values, "expected": snapshot.lifecycle.requested()}
        return self.submit("admin.models_lifecycle", keys, lambda completion: self._start_model_write(
            completion, "models_lifecycle", payload, tuple(changes), stamp, text))

    def _invoke_models(self, action):
        texts = {"models_load": "Modelle jetzt serverweit laden?\n\nDas Laden belegt Speicher und kann einige Zeit "
                                "dauern. " + SERVERWIDE,
                 "models_unload": "Modelle jetzt serverweit entladen?\n\nBei aktivem Audio oder laufenden "
                                  "Transkriptionen lehnt der Server ab (409). " + SERVERWIDE}
        stamp = self._context_stamp()

        def start(completion):
            if stamp is None or stamp != self._context_stamp():
                completion.resolve(ActionResult(False, message("connection_changed")))
                return
            code = self._model_gate()
            if action == "models_read" and code in ("models_read_failed", "models_reconcile_required"):
                code = None
            if code is not None:
                completion.resolve(ActionResult(False, message(code)))
                return
            if action != "models_read" and not self._confirmed(texts[action]):
                completion.resolve(ActionResult(False, message("decision_cancelled")))
                return
            view = self.lease.view

            def done(reply):
                if reply.view is not None:
                    self.take_view(reply.view)
                self._handle_denied(reply.error)
                if reply.error is None:
                    completion.resolve(ActionResult(True, {"models_read": "Modellstatus gelesen.",
                                                           "models_load": "Modelle geladen (bestätigt).",
                                                           "models_unload": "Modelle entladen (bestätigt)."}[action]))
                else:
                    completion.resolve(ActionResult(False, message(reply.error)))

            params = {} if action == "models_read" else {"expected_context": view.context}
            if not self.lease.send(action, params, done):
                completion.resolve(ActionResult(False, message("lease_unavailable")))

        future = self.coordinator.submit(f"admin.{action}", start)
        from .base import chain
        return chain(future, lambda result: result)

    # -- GUI thread (jobs) --------------------------------------------------------
    def _confirmed(self, text: str) -> bool:
        if self.confirm is None:
            return False
        try:
            return bool(self.confirm(text))
        except Exception:  # noqa: BLE001 -- a failed dialog never confirms
            return False

    def _handle_denied(self, code) -> None:
        from dynamic_settings_widget import PermissionChanged
        if code is not None and classify(code) is Outcome.DENIED and self._granted:
            self._granted = False
            self.emit(PermissionChanged(self.SCOPE, False, message(code)))

    def _start_model_write(self, completion, operation, payload, changes, stamp, text) -> None:
        keys = [change.key for change in changes]
        view = self.lease.view
        if (view is None or stamp != self._context_stamp() or self._model_gate() is not None
                or self.check_revisions(changes)):
            completion.resolve(rejected(changes, message("stale_revision"), WriteStatus.CONFLICT, self.current))
            return
        if not self._confirmed(text):
            completion.resolve(rejected(changes, message("decision_cancelled"), WriteStatus.REJECTED, self.current))
            return

        def done(reply) -> None:
            if reply.view is not None:
                self.take_view(reply.view)
            self._handle_denied(reply.error)
            if reply.error is None and reply.view is not None and reply.view.models is not None:
                result = reply.view.models.last_result
                if result == "switch_saved":
                    completion.resolve([WriteResult(key, WriteStatus.PENDING, "Modellwahl gespeichert. Der Server lädt "
                                                    "das neue Modell bei Bedarf.", self.current(key)) for key in keys])
                else:
                    completion.resolve([WriteResult(key, WriteStatus.APPLIED, "Serverweit übernommen (bestätigt).",
                                                    self.current(key)) for key in keys])
                return
            code = reply.error or "settings_operation_failed"
            completion.resolve([WriteResult(key, status_of(code), message(code), self.current(key)) for key in keys])

        params = dict(payload, expected_context=view.context)
        if not self.lease.send(operation, params, done):
            completion.resolve([WriteResult(key, WriteStatus.FAILED, message("lease_unavailable"), self.current(key))
                                for key in keys])

    def _read_models_after_verify(self) -> None:
        """One admin GET after a confirmed verify; never a mutation."""
        def start(completion):
            if self._model_gate() not in (None, "models_read_failed", "models_reconcile_required"):
                completion.resolve(None)
                return

            def done(reply):
                if reply.view is not None:
                    self.take_view(reply.view)
                self._handle_denied(reply.error)
                completion.resolve(None)

            if not self.lease.send("models_read", {}, done):
                completion.resolve(None)

        self.coordinator.submit("admin.models_read", start)
