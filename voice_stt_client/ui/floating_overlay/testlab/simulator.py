"""Simulated host: live transcription with revised partials (test lab only).

Plays the role a later host would have: it owns the session ids, revisions
and the domain states, and only talks to the overlay through its public API.
"""

from __future__ import annotations

import itertools
import time
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from ..overlay import FloatingOverlay

SCENARIOS: dict[str, list[str]] = {
    "Normal": [
        "Guten Morgen, das ist ein kurzer Test der Echtzeit Anzeige.",
        "Vorläufige Teiltexte werden ersetzt und nicht angehängt.",
        "Bestätigte Segmente erscheinen genau einmal und ältere Zeilen treten nach oben zurück.",
    ],
    "Lange Segmente": [
        " ".join(["Dies ist ein sehr langes Segment, das deutlich länger ist als das sichtbare Fenster,"
                  " damit man sieht, dass immer das Ende sichtbar bleibt."] * 6),
        "Danach folgt ein kurzes Segment.",
    ],
    "Sonderfälle": [
        "Sonderzeichen <b>kein HTML</b> &amp; <script>alert(1)</script> bleiben Klartext.",
        "Unicode: Grüße, Straße, Ελληνικά, 中文, Emoji 🎙️✅ und ein Wort: "
        "Donaudampfschifffahrtselektrizitätenhauptbetriebswerkbauunterbeamtengesellschaft.",
        "Zeilenumbruch hier\nund weiter in der nächsten Zeile.",
    ],
}


class TranscriptSimulator(QObject):
    """Feeds the overlay word by word: partial revisions → final → next segment."""

    stateRequested = Signal(str)  # demo state key (testlab maps it to an appearance)
    log = Signal(str)
    finished = Signal()

    def __init__(self, overlay: FloatingOverlay, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ov = overlay
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)
        self._ids = itertools.count(1)
        self._session = ""
        self._segments: list[str] = []
        self._seg_index = 0
        self._word_index = 0
        self._revision = 0
        self._interval_ms = 120
        self.mode = "ww"  # "ww" (wake word) or "hk" (hotkey)
        self.simulate_states = True
        self.processing_ms = 1200

    @property
    def running(self) -> bool:
        return self._timer.isActive()

    def set_interval(self, ms: int) -> None:
        self._interval_ms = max(10, int(ms))
        if self._timer.isActive():
            self._timer.setInterval(self._interval_ms)

    def start(self, scenario: str) -> None:
        self.stop(finish=False)
        self._session = f"demo-{next(self._ids)}"
        self._segments = list(SCENARIOS[scenario])
        self._seg_index = self._word_index = self._revision = 0
        self._ov.begin_session(self._session)
        self._state("activation")
        self.log.emit(f"Sitzung {self._session} gestartet ({scenario})")
        self._timer.start(self._interval_ms)

    def stop(self, finish: bool = True) -> None:
        was = self._timer.isActive()
        self._timer.stop()
        if finish and was and self._session:
            self._finish()

    def _state(self, suffix: str) -> None:
        if self.simulate_states:
            self.stateRequested.emit(f"{self.mode}_{suffix}")

    def _step(self) -> None:
        if self._seg_index >= len(self._segments):
            self._timer.stop()
            self._finish()
            return
        words = self._segments[self._seg_index].split(" ")
        self._word_index += 1
        self._revision += 1
        seg_id = f"seg-{self._seg_index}"
        if self._word_index == 1:
            self._state("recording")
        if self._word_index < len(words):
            text = " ".join(words[:self._word_index])
            if self._word_index % 4 == 0:  # simulated revision of the last word
                text = text[:-2] if len(text) > 4 else text
            self._ov.update_segment(self._session, seg_id, text, revision=self._revision)
        else:
            self._ov.update_segment(self._session, seg_id, " ".join(words), revision=self._revision, final=True)
            self._seg_index += 1
            self._word_index = 0
            if self._seg_index < len(self._segments):
                self._state("followup")

    def _finish(self) -> None:
        session = self._session
        self._state("processing")
        self.log.emit(f"Sitzung {session}: Spracheingabe beendet, Verarbeitung …")

        def done() -> None:
            if self._session != session or self._timer.isActive():
                return
            self._ov.finish_session(session)  # host-confirmed completion → linger starts
            self._state("ready")
            self.log.emit(f"Sitzung {session} abgeschlossen (Nachlauf beginnt)")
            self.finished.emit()
        QTimer.singleShot(self.processing_ms, self, done)

    def burst(self, updates: int = 1000, log: Callable[[str], None] | None = None) -> float:
        """Synchronous burst of updates; returns elapsed seconds."""
        self.stop(finish=False)
        self._session = f"burst-{next(self._ids)}"
        self._ov.begin_session(self._session)
        t0 = time.perf_counter()
        for i in range(updates):
            seg = i // 10
            final = i % 10 == 9
            self._ov.update_segment(self._session, f"b{seg}", f"Burst Segment {seg} Wort " * (1 + i % 10),
                                    revision=i, final=final)
        elapsed = time.perf_counter() - t0
        self._ov.finish_session(self._session)
        return elapsed
