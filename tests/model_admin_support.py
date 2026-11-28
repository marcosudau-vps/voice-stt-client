"""Simulated model routes of voice-stt-server e95858e3 (no test cases here).

``ModelFakeHTTP`` extends the settings fake transport by the admin model
routes with the response shapes of ``api_fastapi_server/server.py``:
catalog entries without ``path`` exposure to the client, ``lanes``/``loaded``
derived from the active lanes, identical lanes forced onto the shared
instance, 400 before any change, 409 for a busy unload. It never stores an
admin key; a wrong key answers 401 exactly like the server guard.
"""
from __future__ import annotations

from copy import deepcopy

from voice_stt_client.core.settings_service import HttpResponse, SettingsError
from tests.test_v2_settings_service import FakeHTTP

SECRET = "synthetic-admin-secret-4711"
SWITCH_FIELDS = {"model", "realtime_model", "transcription_engine", "realtime_transcription_engine",
                 "use_main_model_for_realtime", "language", "transcription_engine_options",
                 "realtime_transcription_engine_options"}
LIFECYCLE_MAP = {"automaticUnloadEnabled": "automatic", "idleTimeoutSeconds": "idle",
                 "memoryPolicyEnabled": "memory", "allowTwoMediumModels": "two_medium"}


def entry(identifier, engine, *, available=True, eligible=True, state="LOAD_VERIFIED", problems=()):
    return {"id": identifier, "object": "model", "engine": engine, "alias": None, "name": identifier,
            "folder": identifier, "path": f"C:/private/models/{identifier}", "available": available,
            "eligible": eligible, "validationState": state, "problems": list(problems)}


class ModelFakeHTTP(FakeHTTP):
    def __init__(self, *, key=SECRET):
        super().__init__()
        self.key = key
        self.catalog_models = [
            entry("small", "faster_whisper"), entry("tiny", "faster_whisper"),
            entry("medium", "faster_whisper", available=False, state="DISCOVERED", problems=["not validated"]),
            entry("kroko-de-community-64-l", "kroko_onnx"),
            entry("kroko-de-community-32-l", "kroko_onnx"),
            entry("kroko-de-pro-128-l", "kroko_onnx", available=False, eligible=False, state="VALIDATED",
                  problems=["pro license required"]),
        ]
        self.active = {"final": ("faster_whisper", "small"), "realtime": ("faster_whisper", "small"), "shared": True}
        self.life = {"automatic": True, "idle": 900.0, "memory": True, "two_medium": False, "loaded": True,
                     "state": "loaded"}
        self.model_calls = []
        self.status_for = {}        # (method, path) -> forced status
        self.unknown_for = set()    # (method, path): apply, then lose the answer
        self.ignore_for = set()     # (method, path): answer 200 without applying
        self.busy = False
        self.before_model_request = None

    # -- server behaviour --------------------------------------------------------------
    def _active(self):
        final, realtime = self.active["final"], self.active["realtime"]
        return {"final": {"engine": final[0], "model": final[1]},
                "realtime": {"engine": realtime[0], "model": realtime[1], "sharedWithFinal": self.active["shared"]}}

    def _lifecycle(self):
        life = self.life
        return {"state": life["state"], "loaded": life["loaded"], "error": None,
                "lastActivityAt": "2026-11-28T00:00:00+00:00", "idleSeconds": 1.0,
                "automaticUnloadEnabled": life["automatic"], "idleTimeoutSeconds": life["idle"],
                "idleSecondsRemaining": (life["idle"] - 1.0) if life["loaded"] and life["automatic"] else None,
                "memoryPolicyEnabled": life["memory"], "allowTwoMediumModels": life["two_medium"],
                "mediumEquivalentLimit": 2 if life["two_medium"] else 1, "active": self._active()}

    def models_body(self):
        data = []
        for item in self.catalog_models:
            lanes = []
            if (item["engine"], item["id"]) == self.active["final"]:
                lanes.append("final")
            if (item["engine"], item["id"]) == self.active["realtime"]:
                lanes.append("realtime")
            public = {key: value for key, value in item.items() if key != "path"}
            public.update(lanes=lanes, loaded=bool(lanes) and self.life["loaded"])
            data.append(public)
        return {"object": "list", "active": self._active(), "lifecycle": self._lifecycle(),
                "management": {"state": "MINIMUM_READY", "readiness": "MINIMUM_READY", "minimumReady": True,
                               "refreshRequired": False, "refreshInProgress": False,
                               "candidates": [{"path": "C:/private/models/small"}],
                               "krokoLicense": {"status": "ABSENT", "proEnabled": False, "keyPresent": False,
                                                "modelUuid": None, "reasonCode": "no_key", "scope": "model"},
                               "krokoRuntime": {"restartRequired": False}},
                "data": data}

    def _find(self, engine, model):
        return next((item for item in self.catalog_models
                     if item["engine"] == engine and item["id"].lower() == str(model).lower()), None)

    def _switch(self, body):
        if set(body) - SWITCH_FIELDS:
            return 400, {"error": "Nicht unterstützte Modelleinstellung(en)"}
        final = (body.get("transcription_engine", self.active["final"][0]), body.get("model", self.active["final"][1]))
        realtime = (body.get("realtime_transcription_engine", self.active["realtime"][0]),
                    body.get("realtime_model", self.active["realtime"][1]))
        for lane in (final, realtime):
            item = self._find(*lane)
            if item is None or not item["available"]:
                return 400, {"error": "nicht in der eingebundenen lokalen Modellregistrierung"}
        shared = bool(body.get("use_main_model_for_realtime", False)) or final == realtime
        if final[0] == realtime[0] == "kroko_onnx" and final != realtime:
            return 400, {"error": "zwei unterschiedliche native Kroko-Modelle"}
        changed = final != self.active["final"] or realtime != self.active["realtime"] or shared != self.active["shared"]
        self.active = {"final": final, "realtime": realtime, "shared": shared}
        if not changed:
            return 200, {"changed": {}, "active": self._active(), "reloaded": False}
        if not self.life["loaded"]:
            return 200, {"changed": {"model": {}}, "active": self._active(), "reloaded": False,
                         "lifecycle": self._lifecycle()}
        return 200, {"changed": {"model": {}}, "active": self._active(), "reloaded": True}

    def _configure(self, body):
        if set(body) - set(LIFECYCLE_MAP):
            return 400, {"error": "Nicht unterstützte Lebenszykluseinstellung(en)"}
        if "idleTimeoutSeconds" in body and body["idleTimeoutSeconds"] < 1:
            return 400, {"error": "idleTimeoutSeconds muss mindestens 1 Sekunde betragen"}
        for supplied, name in LIFECYCLE_MAP.items():
            if supplied in body:
                self.life[name] = body[supplied]
        return 200, self._lifecycle()

    async def request(self, method, path, *, body=None, admin_key=None, timeout=None):
        if not path.startswith("/api/models"):
            return await super().request(method, path, body=body, admin_key=admin_key)
        # Never retain the admin key in recorded calls.
        self.model_calls.append((method, path, deepcopy(body), timeout))
        if self.before_model_request is not None:
            await self.before_model_request(method, path)
        if admin_key != self.key:
            return HttpResponse(401, {})
        forced = self.status_for.get((method, path))
        if forced is not None:
            return HttpResponse(forced, {})
        if (method, path) in self.ignore_for:
            return HttpResponse(200, {"changed": {}, "active": self._active(), "reloaded": False}
                                if path.endswith("active") else {"changed": False, "lifecycle": self._lifecycle()})
        if method == "GET" and path == "/api/models":
            return HttpResponse(200, self.models_body())
        if method == "PUT" and path == "/api/models/active":
            status, answer = self._switch(body)
        elif method == "PUT" and path == "/api/models/lifecycle":
            status, answer = self._configure(body)
        elif method == "POST" and path == "/api/models/load":
            changed = not self.life["loaded"]
            self.life.update(loaded=True, state="loaded")
            status, answer = 200, {"changed": changed, "lifecycle": self._lifecycle()}
        elif method == "POST" and path == "/api/models/unload":
            if self.busy:
                return HttpResponse(409, {})
            changed = self.life["loaded"]
            self.life.update(loaded=False, state="unloaded")
            status, answer = 200, {"changed": changed, "lifecycle": self._lifecycle()}
        else:
            return HttpResponse(404, {})
        if (method, path) in self.unknown_for:
            raise SettingsError("http_outcome_unknown")
        return HttpResponse(status, answer if status == 200 else {})

    def puts(self):
        return [call for call in self.model_calls if call[0] != "GET"]
