"""Whitelisted metadata from the existing public V2 connection services."""
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import re
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class BuildIdentity:
    version: str | None = None
    commit: str | None = None
    built_at: datetime | None = None
    protocol: int | None = None


def build_identity(version, commit, built_at=None, protocol=None) -> BuildIdentity:
    stamp = None
    if isinstance(built_at, str) and len(built_at) <= 64:
        try:
            candidate = datetime.fromisoformat(built_at)
            if candidate.utcoffset() is not None:
                stamp = candidate
        except ValueError:
            pass
    return BuildIdentity(
        version if isinstance(version, str) and re.fullmatch(r"\d[\w.+-]{0,63}", version) else None,
        commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) else None,
        stamp, protocol if type(protocol) is int and protocol > 0 else None,
    )


def display_endpoint(url: str | None, *, configured=False) -> str | None:
    """Return the bound endpoint without userinfo, query, or fragment."""
    try:
        parts = urlsplit(url)
        routes = ("/ws/v2", "/ws/transcribe") if configured else ("/ws/v2",)
        if (parts.scheme not in ("ws", "wss") or not parts.hostname or parts.path not in routes
                or any(ord(c) <= 32 or ord(c) == 127 for c in parts.hostname)):
            return None
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        if parts.port is not None:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class SessionScope:
    endpoint: str | None
    generation: int
    session_id: str


class ModelEvidence(StrEnum):
    CONFIGURED = "configured"
    CONFIRMED = "confirmed"


@dataclass(frozen=True)
class ModelLane:
    engine: str | None
    model: str | None
    shared_with_final: bool = False


@dataclass(frozen=True)
class ModelHealth:
    evidence: ModelEvidence
    final: ModelLane
    realtime: ModelLane
    revision: int | None


@dataclass(frozen=True)
class ServerMetadata:
    scope: SessionScope
    identity: BuildIdentity
    wake_names: tuple[tuple[str, str], ...] = ()
    models: ModelHealth | None = None


def _public_id(value) -> str | None:
    # Model identifiers may be simple names or repository IDs. Exclude paths,
    # URLs and arbitrary bodies from the display projection.
    if (isinstance(value, str) and len(value) <= 128 and
            re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", value) and
            not any(part in (".", "..") for part in value.split("/"))):
        return value
    return None


def parse_model_health(body: dict) -> ModelHealth | None:
    """Parse the pinned /health contract; loaded is only a point-in-time claim."""
    models = body.get("models")
    if not isinstance(models, dict) or type(models.get("loaded")) is not bool:
        return None
    active = models.get("active")
    if not isinstance(active, dict):
        return None
    confirmed = models["loaded"] and models.get("state") == "loaded"
    evidence = ModelEvidence.CONFIRMED if confirmed else ModelEvidence.CONFIGURED

    def lane(values, *, shared=False):
        engine = _public_id(values.get("resolvedEngine")) if confirmed else None
        model = _public_id(values.get("resolvedModel")) if confirmed else None
        return ModelLane(engine or _public_id(values.get("engine")),
                         model or _public_id(values.get("model")), shared)

    final_values, realtime_values = active.get("final"), active.get("realtime")
    final = lane(final_values if isinstance(final_values, dict) else {})
    realtime_values = realtime_values if isinstance(realtime_values, dict) else {}
    if realtime_values.get("sharedWithFinal") is True:
        realtime = ModelLane(final.engine, final.model, shared_with_final=True)
    else:
        realtime = lane(realtime_values)
    if not any((final.engine, final.model, realtime.engine, realtime.model, realtime.shared_with_final)):
        return None
    summary = body.get("sttModels")
    revision = summary.get("revision") if isinstance(summary, dict) else None
    return ModelHealth(evidence, final, realtime, revision if type(revision) is int and revision >= 0 else None)
