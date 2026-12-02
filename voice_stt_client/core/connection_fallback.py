"""Optional connection fallback (AP-FINAL-CONNECTION-R03, WP8).

Pure candidate and state logic; the bounded cycle itself runs in V2Runtime on
the core loop and reuses the server-switch rebind path (without persistence).

Rules (§46-55):
* Off by default; ``server.connection_fallback`` is a persistent user choice
  and independent of the transport's automatic reconnect.
* Candidates in fixed order CLI -> ENV -> persistent -> packaged -> internal
  default, normalized and deduplicated; the source of each is kept.
* Only the connection target changes. Local settings stay; the target uses its
  own server profile (or the server defaults). Admin keys and the preferred
  server's profile are never transferred.
* Never a TLS exception, never ``wss`` -> ``ws`` (no downgrade), never an
  automatic persistence of a fallback target.
* One cycle at a time, each candidate tried once per cycle, then a fixed
  cooldown; no uncontrolled retries. A fallback connection is kept (no
  automatic switch back while working); "Neu verbinden" returns to the
  preferred target.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Optional
from urllib.parse import urlsplit

SOURCE_ORDER = ("cli", "env", "persistent", "packaged", "default")
SOURCE_LABELS = {
    "cli": "Kommandozeilen-Override",
    "env": "Umgebungsvariablen-Override",
    "persistent": "gespeicherte Benutzereinstellung",
    "user": "ausdrückliche Benutzeränderung",
    "packaged": "mitgelieferte Standardadresse",
    "default": "interne Standardadresse",
}
FAILURE_THRESHOLD = 2      # consecutive failed attempts on the preferred target
COOLDOWN_SECONDS = 300.0   # before a new cycle after an exhausted one
ADMISSION_TIMEOUT = 30.0


class FallbackState(StrEnum):
    DISABLED = "disabled"
    PREFERRED = "preferred"          # bound to the preferred target
    PROBING = "probing"              # cycle running
    ACTIVE = "active"                # connected (or bound) to a fallback target
    EXHAUSTED = "exhausted"          # no candidate usable; preferred keeps retrying


@dataclass(frozen=True)
class FallbackCandidate:
    url: str
    source: str
    level: int                       # 0 = preferred

    @property
    def label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source)


@dataclass(frozen=True)
class FallbackStatus:
    enabled: bool = False
    state: FallbackState = FallbackState.DISABLED
    preferred: Optional[FallbackCandidate] = None
    active: Optional[FallbackCandidate] = None
    attempts: tuple = ()             # ((url, source, result), ...) of the last cycle
    last_error: Optional[str] = None

    def as_view(self) -> dict:
        def candidate(value):
            return None if value is None else {"url": value.url, "source": value.source,
                                               "label": value.label, "level": value.level}
        return {"enabled": self.enabled, "state": self.state.value, "preferred": candidate(self.preferred),
                "active": candidate(self.active),
                "attempts": [{"url": u, "source": s, "result": r} for u, s, r in self.attempts],
                "lastError": self.last_error}


def _normalize(url):
    from .v2_server_switch import normalize_server_candidate
    from .settings_service import SettingsError
    try:
        return normalize_server_candidate(url).url
    except (SettingsError, TypeError):
        return None


def fallback_candidates(config) -> tuple[FallbackCandidate, ...]:
    """Ordered, normalized, deduplicated targets; index 0 is the preferred one."""
    from .config import DEFAULT_SERVER_URL
    layers = getattr(config, "layers", None)
    raw: list[tuple[str, str]] = []
    if layers is not None:
        for source in SOURCE_ORDER[:-1]:
            value = layers.value_in(source, ("server", "url"))
            if isinstance(value, str) and value.strip():
                raw.append((value, "user" if source == "persistent" and
                            layers.source_of(("server", "url")) == "user" else source))
    raw.append((DEFAULT_SERVER_URL, "default"))
    effective = getattr(getattr(config, "server", None), "url", None)
    effective_key = _normalize(effective) if effective else None
    result: list[FallbackCandidate] = []
    seen = set()
    if effective_key:
        # The effective target is always the preferred one (it may come from
        # an explicit in-run switch that released an override).
        source = config.setting_source("server", "url") if layers is not None else "default"
        result.append(FallbackCandidate(effective_key, source, 0))
        seen.add(effective_key)
    for url, source in raw:
        key = _normalize(url)
        if key is None or key in seen:
            continue
        seen.add(key)
        result.append(FallbackCandidate(key, source, len(result)))
    if result and urlsplit(result[0].url).scheme == "wss":
        # No downgrade: an encrypted preferred target never falls back to ws.
        result = [c for c in result if urlsplit(c.url).scheme == "wss"]
        result = [replace(c, level=i) for i, c in enumerate(result)]
    return tuple(result)


def presentation_text(status: Optional[dict], connected: bool) -> Optional[str]:
    """E.g. 'Verbunden – Ersatzverbindung über gespeicherte Benutzereinstellung'."""
    if not status or status.get("state") != FallbackState.ACTIVE.value or not status.get("active"):
        return None
    label = status["active"].get("label") or status["active"].get("source")
    prefix = "Verbunden" if connected else "Verbindungsaufbau"
    return f"{prefix} – Ersatzverbindung über {label}"
