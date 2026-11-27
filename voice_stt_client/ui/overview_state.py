"""Immutable display contract for an independently usable overview page."""
from dataclasses import dataclass
from enum import StrEnum

from voice_stt_client.core.server_metadata import BuildIdentity


class Tone(StrEnum):
    NEUTRAL = "neutral"
    SUCCESS = "success"
    WARNING = "warning"
    ERROR = "error"
    ACTIVE = "active"


@dataclass(frozen=True)
class Indicator:
    title: str
    detail: str = ""
    tone: Tone = Tone.NEUTRAL


@dataclass(frozen=True)
class OverviewState:
    transport: Indicator = Indicator("Nicht verbunden")
    admission: Indicator = Indicator("Nicht bestätigt")
    endpoint: str | None = None
    dictation: Indicator = Indicator("Nicht bereit", "Diktatstatus noch nicht bestätigt.")
    pending_results: int = 0
    microphone: Indicator = Indicator("Nicht bestätigt")
    manual: Indicator = Indicator("Nicht bestätigt")
    wake: Indicator = Indicator("Nicht bestätigt")
    final_model: Indicator = Indicator("Nicht verfügbar")
    realtime_model: Indicator = Indicator("Nicht verfügbar")
    client: BuildIdentity = BuildIdentity()
    server: BuildIdentity = BuildIdentity()
    problem: str | None = None
