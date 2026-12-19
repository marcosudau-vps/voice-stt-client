"""Server-wide engine/model selection and model lifecycle (admin, Qt-free).

Verified server contract (voice-stt-server e95858e3, ``api_fastapi_server/
server.py``): every route below is behind the same admin guard as
``PATCH /api/v2/settings/server`` (401 wrong/missing key, 403 remote admin
disabled).

* ``GET  /api/models``           ``{object, active, lifecycle, management, data}``
* ``PUT  /api/models/active``    switch fields only, 400 rejected before any
  change, 500 worker failure (server restores the previous worker if it can),
  200 ``{changed, active, reloaded[, lifecycle]}``
* ``PUT  /api/models/lifecycle`` four lifecycle fields, 400 rejected, 200 status
* ``POST /api/models/load``      200 ``{changed, lifecycle}``, 500 load failure
* ``POST /api/models/unload``    200 ``{changed, lifecycle}``, 409 busy/loading

Model selection and lifecycle are separate operations; neither extends the
15-key settings PATCH. Engine options (which can carry the Kroko license key),
language and every other admin facet are never sent. Each mutation is one
request: a fresh read precedes it (stale draft -> conflict), a readback
follows it and only a matching readback is a success. An unclear outcome
(timeout, 5xx, unconfirmed readback, failed readback, rights or context lost
after sending) blocks further model mutations for that origin until an
explicit successful read reconciles it. No automatic retry, no reconnect, no
stop of the own session.

The lease (``authorize``) is checked right before every authenticated request
and again after every answer, before the answer is used. 401/403 end the
operation at once with that status; the rejected key is not used for any
further request, not even a readback.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math

from .settings_service import SettingsError

READ_ROUTE = "/api/models"
ACTIVE_ROUTE = "/api/models/active"
LIFECYCLE_ROUTE = "/api/models/lifecycle"
LOAD_ROUTE = "/api/models/load"
UNLOAD_ROUTE = "/api/models/unload"
MODEL_ROUTES = (READ_ROUTE, ACTIVE_ROUTE, LIFECYCLE_ROUTE, LOAD_ROUTE, UNLOAD_ROUTE)
ROUTE_METHODS = {READ_ROUTE: ("GET",), ACTIVE_ROUTE: ("GET", "PUT"), LIFECYCLE_ROUTE: ("GET", "PUT"),
                 LOAD_ROUTE: ("POST",), UNLOAD_ROUTE: ("POST",)}
# Server-side model loads wait up to 180 s; the settings lease gives a
# mutation 130 s. Stay below it: afterwards the outcome is unknown.
MUTATION_TIMEOUT = 110.0
KROKO_ENGINE = "kroko_onnx"
LIFECYCLE_FIELDS = ("automaticUnloadEnabled", "idleTimeoutSeconds", "memoryPolicyEnabled", "allowTwoMediumModels")
LIFECYCLE_BOOLS = ("automaticUnloadEnabled", "memoryPolicyEnabled", "allowTwoMediumModels")
LIFECYCLE_STATES = ("unloaded", "loading", "loaded", "unloading", "error")
_ADMIN_STATUS = {401: "admin_unauthorized", 403: "admin_disabled"}


def normalize_engine(name) -> str:
    """Same normalization as the server's ``normalize_engine_name``."""
    return str(name).strip().lower().replace("-", "_")


def _text(value, field, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise SettingsError("invalid_models_response")
    return value


def _bool(value):
    if type(value) is not bool:
        raise SettingsError("invalid_models_response")
    return value


def _number(value, *, optional=False):
    if value is None and optional:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise SettingsError("invalid_models_response")
    return float(value)


@dataclass(frozen=True)
class Lane:
    engine: str
    model: str
    shared: bool | None = None          # realtime only: sharedWithFinal
    resolved_engine: str | None = None
    resolved_model: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return normalize_engine(self.engine), self.model.lower()


@dataclass(frozen=True)
class Lifecycle:
    state: str
    loaded: bool
    error: str | None
    automatic_unload: bool
    idle_timeout: float
    idle_remaining: float | None
    memory_policy: bool
    allow_two_medium: bool
    medium_limit: int | None

    def requested(self) -> dict:
        return {"automaticUnloadEnabled": self.automatic_unload, "idleTimeoutSeconds": self.idle_timeout,
                "memoryPolicyEnabled": self.memory_policy, "allowTwoMediumModels": self.allow_two_medium}


@dataclass(frozen=True)
class CatalogModel:
    id: str
    engine: str
    available: bool
    eligible: bool
    validation_state: str
    problems: tuple[str, ...]
    lanes: tuple[str, ...]
    loaded: bool
    switch_requires_license_check: bool = False

    @property
    def selectable(self) -> bool:
        return self.available or self.switch_requires_license_check

    @property
    def value(self) -> str:
        return f"{normalize_engine(self.engine)}/{self.id}"

    @property
    def kroko(self) -> bool:
        return normalize_engine(self.engine) == KROKO_ENGINE


@dataclass(frozen=True)
class Management:
    state: str | None
    readiness: str | None
    minimum_ready: bool | None
    refresh_required: bool | None
    refresh_in_progress: bool | None
    kroko_status: str | None
    kroko_pro_enabled: bool | None
    kroko_reason: str | None
    kroko_restart_required: bool | None


@dataclass(frozen=True)
class ModelsSnapshot:
    origin: str
    final: Lane
    realtime: Lane
    lifecycle: Lifecycle
    catalog: tuple[CatalogModel, ...]
    management: Management

    def entry(self, value: str) -> CatalogModel | None:
        return next((item for item in self.catalog if item.value == value), None)

    def lane_value(self, lane: Lane, role: str) -> str:
        """Catalog value the server reports for a lane (``lanes`` membership)."""
        for item in self.catalog:
            if role in item.lanes and normalize_engine(item.engine) == normalize_engine(lane.engine):
                return item.value
        return f"{normalize_engine(lane.engine)}/{lane.model}"


@dataclass(frozen=True)
class ModelsView:
    """What a verified lease shows. ``snapshot`` is None until a read."""
    snapshot: ModelsSnapshot | None
    reconcile_required: bool
    last_error: str | None
    last_result: str | None


def _lane(raw, role) -> Lane:
    if not isinstance(raw, Mapping):
        raise SettingsError("invalid_models_response")
    shared = _bool(raw.get("sharedWithFinal")) if role == "realtime" else None
    return Lane(normalize_engine(_text(raw.get("engine"), "engine")), str(_text(raw.get("model"), "model")), shared,
                _text(raw.get("resolvedEngine"), "resolvedEngine", optional=True),
                _text(raw.get("resolvedModel"), "resolvedModel", optional=True))


def parse_active(raw) -> tuple[Lane, Lane]:
    if not isinstance(raw, Mapping):
        raise SettingsError("invalid_models_response")
    return _lane(raw.get("final"), "final"), _lane(raw.get("realtime"), "realtime")


def parse_lifecycle(raw) -> Lifecycle:
    if not isinstance(raw, Mapping) or raw.get("state") not in LIFECYCLE_STATES:
        raise SettingsError("invalid_models_response")
    error = raw.get("error")
    if error is not None and not isinstance(error, str):
        raise SettingsError("invalid_models_response")
    limit = raw.get("mediumEquivalentLimit")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise SettingsError("invalid_models_response")
    return Lifecycle(raw["state"], _bool(raw.get("loaded")), error, _bool(raw.get("automaticUnloadEnabled")),
                     _number(raw.get("idleTimeoutSeconds")), _number(raw.get("idleSecondsRemaining"), optional=True),
                     _bool(raw.get("memoryPolicyEnabled")), _bool(raw.get("allowTwoMediumModels")), limit)


def _catalog(raw) -> tuple[CatalogModel, ...]:
    if not isinstance(raw, list) or len(raw) > 512:
        raise SettingsError("invalid_models_response")
    items, seen = [], set()
    for entry in raw:
        if not isinstance(entry, Mapping):
            raise SettingsError("invalid_models_response")
        engine = normalize_engine(_text(entry.get("engine"), "engine"))
        identifier = _text(entry.get("id"), "id")
        if "/" in engine:
            raise SettingsError("invalid_models_response")
        problems = entry.get("problems", [])
        lanes = entry.get("lanes", [])
        if (not isinstance(problems, list) or not all(isinstance(item, str) for item in problems)
                or not isinstance(lanes, list) or not set(lanes) <= {"final", "realtime"}):
            raise SettingsError("invalid_models_response")
        validation = str(entry.get("validationState") or "UNKNOWN")
        needs_check = (
            engine == KROKO_ENGINE
            and validation in {"VALIDATED", "LOAD_VERIFIED"}
            and entry.get("switchRequiresLicenseCheck") is True
        )
        item = CatalogModel(identifier, engine, _bool(entry.get("available")), _bool(entry.get("eligible")),
                            validation, tuple(p[:200] for p in problems[:8]),
                            tuple(lanes), _bool(entry.get("loaded")), needs_check)
        if item.value in seen:
            raise SettingsError("invalid_models_response")
        seen.add(item.value)
        items.append(item)
    return tuple(items)


def _management(raw) -> Management:
    """Path- and secret-free subset; unexpected shapes become Unknown, not errors."""
    raw = raw if isinstance(raw, Mapping) else {}
    license_ = raw.get("krokoLicense") if isinstance(raw.get("krokoLicense"), Mapping) else {}
    runtime = raw.get("krokoRuntime") if isinstance(raw.get("krokoRuntime"), Mapping) else {}

    def text(source, key):
        value = source.get(key)
        return value[:64] if isinstance(value, str) else None

    def flag(source, key):
        value = source.get(key)
        return value if type(value) is bool else None

    return Management(text(raw, "state"), text(raw, "readiness"), flag(raw, "minimumReady"),
                      flag(raw, "refreshRequired"), flag(raw, "refreshInProgress"), text(license_, "status"),
                      flag(license_, "proEnabled"), text(license_, "reasonCode"), flag(runtime, "restartRequired"))


def parse_models(body, origin) -> ModelsSnapshot:
    if not isinstance(body, Mapping) or body.get("object") != "list":
        raise SettingsError("invalid_models_response")
    final, realtime = parse_active(body.get("active"))
    return ModelsSnapshot(origin, final, realtime, parse_lifecycle(body.get("lifecycle")), _catalog(body.get("data")),
                          _management(body.get("management")))


def split_value(value) -> tuple[str, str]:
    if not isinstance(value, str) or "/" not in value:
        raise SettingsError("invalid_choice")
    engine, model = value.split("/", 1)
    if not engine or not model:
        raise SettingsError("invalid_choice")
    return engine, model


@dataclass(frozen=True)
class Selection:
    """Requested lanes as catalog values; ``realtime`` ignored when shared."""
    final: str
    realtime: str
    shared: bool


def selection_of(snapshot: ModelsSnapshot) -> Selection:
    final = snapshot.lane_value(snapshot.final, "final")
    realtime = final if snapshot.realtime.shared else snapshot.lane_value(snapshot.realtime, "realtime")
    return Selection(final, realtime, bool(snapshot.realtime.shared))


def validate_selection(snapshot: ModelsSnapshot, selection: Selection) -> dict:
    """Catalog/lane checks the client can prove; the server decides the rest."""
    if type(selection.shared) is not bool:
        raise SettingsError("invalid_type")
    split_value(selection.final)
    if not selection.shared:
        split_value(selection.realtime)
    current = selection_of(snapshot)
    realtime = selection.final if selection.shared else selection.realtime
    wanted = Selection(selection.final, realtime, selection.shared)
    if wanted == current:
        raise SettingsError("empty_settings_patch")
    final = snapshot.entry(selection.final)
    lanes = [("final", selection.final, final)]
    if not selection.shared:
        lanes.append(("realtime", realtime, snapshot.entry(realtime)))
    for role, value, entry in lanes:
        if entry is None:
            raise SettingsError("model_not_in_catalog")
        unchanged = value == (current.final if role == "final" else current.realtime)
        if not entry.selectable and not unchanged:
            raise SettingsError("model_unavailable")
    if not selection.shared:
        if realtime == selection.final:
            # The server forces identical lanes onto the shared instance.
            raise SettingsError("model_shared_required")
        realtime_entry = snapshot.entry(realtime)
        if final.kroko and realtime_entry.kroko:
            raise SettingsError("kroko_single_identity")
    final_engine, final_model = final.engine, final.id
    if selection.shared:
        realtime_engine, realtime_model = final_engine, final_model
    else:
        realtime_entry = snapshot.entry(realtime)
        realtime_engine, realtime_model = realtime_entry.engine, realtime_entry.id
    return {"transcription_engine": final_engine, "model": final_model,
            "realtime_transcription_engine": realtime_engine, "realtime_model": realtime_model,
            "use_main_model_for_realtime": selection.shared}


def validate_lifecycle(snapshot: ModelsSnapshot, changes: Mapping) -> dict:
    if not isinstance(changes, Mapping) or not changes:
        raise SettingsError("empty_settings_patch")
    if set(changes) - set(LIFECYCLE_FIELDS):
        raise SettingsError("unsupported_key")
    payload = {}
    for key, value in changes.items():
        if key in LIFECYCLE_BOOLS:
            if type(value) is not bool:
                raise SettingsError("invalid_type")
        else:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise SettingsError("invalid_type")
            if value < 1:  # the only server-side bound of idleTimeoutSeconds
                raise SettingsError("out_of_range")
            value = float(value)
        payload[key] = value
    current = snapshot.lifecycle.requested()
    if all(current[key] == value for key, value in payload.items()):
        raise SettingsError("empty_settings_patch")
    return payload


def lanes_match(snapshot: ModelsSnapshot, payload: Mapping) -> bool:
    """Readback confirms the requested lanes; any contradiction is unconfirmed.

    Server contract (``active_models``/``model_catalog``): ``engine``/``model``
    are the settings names, ``resolvedEngine``/``resolvedModel`` appear only
    when the resolved registry identity differs, and ``lanes`` follow the alias
    resolution. A resolved identity is authoritative; a settings name that is
    no catalog id (an alias or path) is confirmed only by an unambiguous lane.
    """
    final = (normalize_engine(payload["transcription_engine"]), str(payload["model"]).lower())
    realtime = (normalize_engine(payload["realtime_transcription_engine"]), str(payload["realtime_model"]).lower())
    entry_final = snapshot.entry(f"{final[0]}/{payload['model']}")
    entry_rt = snapshot.entry(f"{realtime[0]}/{payload['realtime_model']}")
    catalog_keys = {(normalize_engine(item.engine), item.id.lower()) for item in snapshot.catalog}

    def lane_ok(lane, wanted, entry, role):
        if normalize_engine(lane.engine) != wanted[0]:
            return False
        if lane.key != wanted and lane.key in catalog_keys:
            return False        # names another catalog model
        if lane.resolved_engine is not None or lane.resolved_model is not None:
            resolved = (normalize_engine(lane.resolved_engine or lane.engine),
                        str(lane.resolved_model or lane.model).lower())
            return resolved == wanted
        if lane.key == wanted:
            return True
        claims = [item for item in snapshot.catalog if role in item.lanes]
        return entry is not None and claims == [entry]

    shared_ok = bool(snapshot.realtime.shared) == bool(payload["use_main_model_for_realtime"])
    return (lane_ok(snapshot.final, final, entry_final, "final") and shared_ok
            and (payload["use_main_model_for_realtime"] or lane_ok(snapshot.realtime, realtime, entry_rt, "realtime")))


class ModelAdminService:
    """One per ``SettingsService``. Uses its HTTP authority and admin lock.

    The service keeps no snapshot (the lease does, only after a verified
    read). It keeps the origin-scoped *reconcile required* flag: a mutation
    whose outcome is unclear blocks every lease until a successful read.
    """

    def __init__(self, settings):
        self.settings = settings
        self._reconcile: set[str] = set()

    def reconcile_required(self, origin) -> bool:
        return origin in self._reconcile

    async def _request(self, method, path, *, admin_key, body=None, mutation=False):
        kwargs = {"admin_key": admin_key}
        if body is not None:
            kwargs["body"] = body
        if mutation:
            kwargs["timeout"] = MUTATION_TIMEOUT
        return await self.settings.http.request(method, path, **kwargs)

    def _check(self, origin, generation, authorize):
        """Same transport, origin and lease as when the operation started."""
        self.settings._guard(generation)
        self.settings._require_origin(origin)
        if authorize is not None:
            authorize()

    async def _read_locked(self, admin_key, origin, generation, authorize=None) -> ModelsSnapshot:
        self._check(origin, generation, authorize)
        response = await self._request("GET", READ_ROUTE, admin_key=admin_key)
        self._check(origin, generation, authorize)
        if response.status != 200:
            raise SettingsError(_ADMIN_STATUS.get(response.status, "models_read_failed"), status=response.status)
        snapshot = parse_models(response.body, origin)
        self._reconcile.discard(origin)
        return snapshot

    async def read(self, *, admin_key, origin, authorize=None) -> ModelsSnapshot:
        async with self.settings._server_lock:
            self.settings._require_origin(origin)
            generation = self.settings.session.generation
            return await self._read_locked(admin_key, origin, generation, authorize)

    async def _mutate(self, *, admin_key, origin, authorize, prepare, method, path, confirm, unclear):
        """read -> prepare(snapshot) -> authorize -> one request -> readback."""
        async with self.settings._server_lock:
            self.settings._require_origin(origin)
            if origin in self._reconcile:
                raise SettingsError("models_reconcile_required")
            generation = self.settings.session.generation
            before = await self._read_locked(admin_key, origin, generation, authorize)
            body = prepare(before)
            self._check(origin, generation, authorize)
            try:
                response = await self._request(method, path, admin_key=admin_key, body=body, mutation=True)
            except SettingsError as error:
                # Sent, answer lost: unclear. No follow-up request; only an
                # explicit, verified read reconciles. A successful readback
                # could not prove a finished worker swap, load or unload anyway.
                self._reconcile.add(origin)
                code = "models_outcome_unknown" if error.code in ("http_outcome_unknown", "http_worker_busy") else error.code
                raise SettingsError(code, status=error.status) from None
            except BaseException:
                self._reconcile.add(origin)
                raise
            if response.status in _ADMIN_STATUS:
                # The admin guard rejected the key before any change.
                raise SettingsError(_ADMIN_STATUS[response.status], status=response.status)
            code, certain = (None, False) if response.status == 200 else unclear(response.status)
            try:
                self._check(origin, generation, authorize)
            except SettingsError as error:
                # Rights or context lost while the request was in flight: the
                # answer is not applied and nothing further is sent.
                if certain:
                    raise
                self._reconcile.add(origin)
                if error.code == "server_origin_changed":
                    raise
                raise SettingsError("models_readback_required") from None
            except BaseException:
                if not certain:
                    self._reconcile.add(origin)
                raise
            if response.status != 200:
                if not certain:
                    self._reconcile.add(origin)
                raise SettingsError(code, status=response.status)
            try:
                after = await self._read_locked(admin_key, origin, generation, authorize)
            except SettingsError as error:
                # Sent, not read back. The status is kept: 401/403 revoke the lease.
                self._reconcile.add(origin)
                if error.code == "server_origin_changed":
                    raise
                raise SettingsError("models_readback_required", status=error.status) from None
            except BaseException:
                self._reconcile.add(origin)
                raise
            if not confirm(after, body, response.body):
                self._reconcile.add(origin)
                raise SettingsError("models_not_confirmed")
            return after, response.body

    async def switch(self, selection: Selection, *, expected: Selection, admin_key, origin, authorize=None):
        def prepare(snapshot):
            if selection_of(snapshot) != expected:
                raise SettingsError("models_changed_concurrently")
            if snapshot.lifecycle.state in ("loading", "unloading"):
                raise SettingsError("models_lifecycle_busy")
            return validate_selection(snapshot, selection)

        def unclear(status):
            if status in _ADMIN_STATUS:
                return _ADMIN_STATUS[status], True
            if status == 400:
                return "models_switch_rejected", True
            if status == 409:
                return "models_lifecycle_busy", True
            return "models_switch_failed", False

        def confirm(after, payload, body):
            return lanes_match(after, payload)

        return await self._mutate(admin_key=admin_key, origin=origin, authorize=authorize, prepare=prepare,
                                  method="PUT", path=ACTIVE_ROUTE, confirm=confirm, unclear=unclear)

    async def configure_lifecycle(self, changes: Mapping, *, expected: Mapping, admin_key, origin, authorize=None):
        def prepare(snapshot):
            if snapshot.lifecycle.requested() != dict(expected):
                raise SettingsError("models_changed_concurrently")
            return validate_lifecycle(snapshot, changes)

        def unclear(status):
            if status in _ADMIN_STATUS:
                return _ADMIN_STATUS[status], True
            if status == 400:
                return "models_lifecycle_rejected", True
            return "models_lifecycle_failed", False

        def confirm(after, payload, body):
            requested = after.lifecycle.requested()
            return all(requested[key] == value for key, value in payload.items())

        return await self._mutate(admin_key=admin_key, origin=origin, authorize=authorize, prepare=prepare,
                                  method="PUT", path=LIFECYCLE_ROUTE, confirm=confirm, unclear=unclear)

    async def load(self, *, admin_key, origin, authorize=None):
        def prepare(snapshot):
            if snapshot.lifecycle.state in ("loading", "unloading"):
                raise SettingsError("models_lifecycle_busy")
            if snapshot.lifecycle.loaded:
                raise SettingsError("models_already_loaded")
            return None

        def unclear(status):
            if status in _ADMIN_STATUS:
                return _ADMIN_STATUS[status], True
            return "models_load_failed", False

        return await self._mutate(admin_key=admin_key, origin=origin, authorize=authorize, prepare=prepare,
                                  method="POST", path=LOAD_ROUTE, unclear=unclear,
                                  confirm=lambda after, payload, body: after.lifecycle.loaded)

    async def unload(self, *, admin_key, origin, authorize=None):
        def prepare(snapshot):
            if snapshot.lifecycle.state in ("loading", "unloading"):
                raise SettingsError("models_lifecycle_busy")
            if not snapshot.lifecycle.loaded:
                raise SettingsError("models_already_unloaded")
            return None

        def unclear(status):
            if status in _ADMIN_STATUS:
                return _ADMIN_STATUS[status], True
            if status == 409:
                # Busy audio/transcriptions or a running load: refused, unchanged.
                return "models_unload_busy", True
            return "models_unload_failed", False

        return await self._mutate(admin_key=admin_key, origin=origin, authorize=authorize, prepare=prepare,
                                  method="POST", path=UNLOAD_ROUTE, unclear=unclear,
                                  confirm=lambda after, payload, body: not after.lifecycle.loaded)

