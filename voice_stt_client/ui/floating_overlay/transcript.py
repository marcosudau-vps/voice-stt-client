"""Bounded, protocol-free UI text buffer (no Qt).

The host delivers typed segment updates (``session_id`` + ``segment_id`` +
optional ``revision`` + ``final``) or full ``TranscriptSnapshot``s. The buffer
only keeps what is needed for display, never persists anything and never logs
transcript content.

Semantics (see README, "Textstrom"):

* **Provisional text is replaced**, never appended: a segment is identified by
  ``(session_id, segment_id)``; every update replaces its text.
* **Revision ordering**: if ``revision`` is an ``int``, an update with a lower
  revision than the stored one is ``STALE``; an equal revision with identical
  content is ``UNCHANGED``; equal revision with different content is ``STALE``.
  ``revision=None`` means "latest wins".
* **Revision watermark** (R01-B): the buffer keeps the *highest accepted*
  revision per segment, also when an update does not change the visible
  content (``UNCHANGED``, no re-render) and when a later update carries
  ``revision=None``. A lower revision can therefore never roll text back.
* **Final segments** appear exactly once. A repeated final is ``UNCHANGED``; a
  provisional update for a finalized segment is ``STALE``; a final with a
  *higher* revision replaces the text (host-side correction).
* **Sessions / host hand-over**: only :meth:`begin_session` switches the
  session (the very first session may also start implicitly with its first
  update or snapshot). Updates and snapshots for any other than the current
  session are ``STALE`` – the data stream can never (re)activate a session,
  also not one that has left the bounded list of the last 64 session ids.
  ``begin_session`` additionally rejects those last 64 ids; beyond that the
  host guarantees session ids are never reused. A new session drops the
  unconfirmed (non-final) segments of the previous one; its final segments stay
  in the scroll history.
* **Snapshots** (complete state of the current session) are merged per segment
  with exactly the same rules as single updates (revision watermark, finals
  never downgraded). Authority over *membership*: a snapshot whose listed
  segments are all current (none ``STALE``) removes provisional segments it
  does not list; it never removes final segments. A snapshot containing a
  stale segment is treated as outdated: it only contributes newer revisions
  and removes nothing. Order: listed segments in snapshot order; kept unlisted
  segments stay directly behind their former listed predecessor (before
  segments the snapshot adds), or in front if they had none.
* **Replay after eviction** (bounded): segments of the current session that
  were evicted by the limits or removed by ``clear`` are remembered in a
  bounded replay window (``max(64, 2 × max_segments)`` segment ids, oldest
  forgotten first, reset on a new session). A replay of such a segment is
  ``STALE`` and never displaces current text; in a snapshot, unknown segments
  listed *before* a remembered evicted segment are older than evicted data and
  are skipped as well. Host precondition beyond the window: segments older
  than the window are not re-sent (a reconnect replays recent segments or a
  snapshot).
* **Clear** removes all text; the cleared segments of the current session enter
  the replay window.
* **Limits**: at most ``max_segments`` segments and ``max_chars`` characters;
  the oldest segments are evicted first. A single segment longer than the
  character limit keeps its *end* (prefixed with an ellipsis).
"""

from __future__ import annotations

import enum
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Iterable

__all__ = [
    "DisplayEntry", "TranscriptBuffer", "TranscriptSegment", "TranscriptSnapshot", "UpdateResult",
    "sanitize_text",
]

ELLIPSIS = "…"
_PAST_SESSIONS = 64
_MIN_REPLAY_WINDOW = 64


class UpdateResult(enum.Enum):
    APPLIED = "applied"
    UNCHANGED = "unchanged"
    STALE = "stale"


@dataclass(frozen=True)
class TranscriptSegment:
    segment_id: str
    text: str
    revision: int | None = None
    final: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.segment_id, str) or not self.segment_id or len(self.segment_id) > 200:
            raise ValueError(f"segment_id: nichtleere Zeichenkette (max. 200) erwartet: {self.segment_id!r}")
        if not isinstance(self.text, str):
            raise ValueError("text: str erwartet")
        if self.revision is not None and (not isinstance(self.revision, int) or isinstance(self.revision, bool)
                                          or self.revision < 0):
            raise ValueError(f"revision: None oder Ganzzahl >= 0 erwartet: {self.revision!r}")
        if not isinstance(self.final, bool):
            raise ValueError("final: bool erwartet")


@dataclass(frozen=True)
class TranscriptSnapshot:
    """Complete current state of one session (replaces that session's segments)."""

    session_id: str
    segments: tuple[TranscriptSegment, ...] = ()

    def __post_init__(self) -> None:
        _check_session_id(self.session_id)
        segs = tuple(self.segments)
        if any(not isinstance(s, TranscriptSegment) for s in segs):
            raise ValueError("segments: TranscriptSegment erwartet")
        ids = [s.segment_id for s in segs]
        if len(ids) != len(set(ids)):
            raise ValueError("segments: doppelte segment_id im Snapshot")
        object.__setattr__(self, "segments", segs)


@dataclass(frozen=True)
class DisplayEntry:
    """One displayable segment, oldest first. ``key`` is stable per segment."""

    key: tuple[str, str]
    text: str
    final: bool
    current: bool


def _check_session_id(session_id: object) -> None:
    if not isinstance(session_id, str) or not session_id or len(session_id) > 200:
        raise ValueError(f"session_id: nichtleere Zeichenkette (max. 200) erwartet: {session_id!r}")


def sanitize_text(text: str) -> str:
    """Plain text for display: normalized newlines, no control characters.

    Line breaks are kept as ``\\n``; tabs become spaces; other control/format
    characters that could disturb layout (e.g. NUL, bidi overrides) are
    removed. No markup is interpreted anywhere – this is plain text.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace(" ", "\n").replace(" ", "\n")
    out = []
    for ch in text:
        if ch == "\n":
            out.append(ch)
        elif ch == "\t":
            out.append(" ")
        else:
            cat = unicodedata.category(ch)
            if cat == "Cc" or ch in "‪‫‬‭‮⁦⁧⁨⁩﻿":
                continue
            if cat == "Cs":  # lone surrogate
                out.append("�")
                continue
            out.append(ch)
    return "".join(out).strip()


@dataclass
class _Entry:
    session_id: str
    segment_id: str
    text: str
    revision: int | None
    final: bool


class TranscriptBuffer:
    """Bounded display buffer. Not thread-safe; use from one thread (GUI)."""

    def __init__(self, max_segments: int = 50, max_chars: int = 20000) -> None:
        self._entries: list[_Entry] = []
        self._index: dict[tuple[str, str], _Entry] = {}
        self._session_id: str | None = None
        self._past: deque[str] = deque(maxlen=_PAST_SESSIONS)
        # bounded replay window: evicted/cleared segment ids of the current session
        self._evicted: OrderedDict[str, None] = OrderedDict()
        self._version = 0
        self._chars = 0
        self.set_limits(max_segments, max_chars)

    # -- properties -------------------------------------------------------
    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def version(self) -> int:
        """Increments on every visible change."""
        return self._version

    @property
    def segment_count(self) -> int:
        return len(self._entries)

    @property
    def char_count(self) -> int:
        return self._chars

    @property
    def max_segments(self) -> int:
        return self._max_segments

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def has_text(self) -> bool:
        return any(e.text for e in self._entries)

    @property
    def replay_window(self) -> int:
        """Capacity of the bounded replay window (segment ids)."""
        return max(_MIN_REPLAY_WINDOW, 2 * self._max_segments)

    @property
    def replay_window_size(self) -> int:
        return len(self._evicted)

    def revision_of(self, segment_id: str) -> int | None:
        """Highest accepted revision of a displayed segment of the current session."""
        e = self._index.get((self._session_id, segment_id)) if self._session_id else None
        return e.revision if e else None

    # -- configuration ----------------------------------------------------
    def set_limits(self, max_segments: int, max_chars: int) -> None:
        if not isinstance(max_segments, int) or max_segments < 1:
            raise ValueError("max_segments >= 1 erwartet")
        if not isinstance(max_chars, int) or max_chars < 1:
            raise ValueError("max_chars >= 1 erwartet")
        self._max_segments = max_segments
        self._max_chars = max_chars
        self._trim_replay_window()
        if self._enforce_limits():
            self._version += 1

    # -- session handling -------------------------------------------------
    def is_stale_session(self, session_id: str) -> bool:
        """True if data for ``session_id`` must be rejected: once a session
        exists, only the current session accepts updates and snapshots."""
        if session_id == self._session_id:
            return False
        return self._session_id is not None or session_id in self._past

    def begin_session(self, session_id: str) -> bool:
        """Start a new session. Returns ``False`` if it already is the current one
        or if it is an older, already replaced session (stale)."""
        _check_session_id(session_id)
        if session_id == self._session_id or session_id in self._past:
            return False
        if self._session_id is not None:
            self._past.append(self._session_id)
            old = self._session_id
            before = len(self._entries)
            self._entries = [e for e in self._entries if e.session_id != old or e.final]
            if len(self._entries) != before:
                self._rebuild_index()
        self._session_id = session_id
        self._evicted.clear()  # the replay window belongs to the current session only
        self._version += 1
        return True

    def clear(self) -> None:
        if self._entries:
            for e in self._entries:
                self._remember_evicted(e)
            self._entries.clear()
            self._index.clear()
            self._chars = 0
            self._version += 1

    # -- updates ----------------------------------------------------------
    def update(self, session_id: str, segment: TranscriptSegment) -> UpdateResult:
        _check_session_id(session_id)
        if not isinstance(segment, TranscriptSegment):
            raise ValueError("segment: TranscriptSegment erwartet")
        if self.is_stale_session(session_id):
            return UpdateResult.STALE
        if session_id != self._session_id:
            self.begin_session(session_id)  # only the very first session starts implicitly
        text = self._limit_text(sanitize_text(segment.text))
        key = (session_id, segment.segment_id)
        entry = self._index.get(key)
        if entry is None:
            if segment.segment_id in self._evicted:
                return UpdateResult.STALE  # replay of an evicted segment: never displaces current text
            entry = _Entry(session_id, segment.segment_id, text, segment.revision, segment.final)
            self._entries.append(entry)
            self._index[key] = entry
            self._chars += len(text)
        else:
            verdict = self._judge(entry, text, segment)
            if verdict is UpdateResult.UNCHANGED:
                self._raise_revision(entry, segment.revision)  # watermark, no re-render
            if verdict is not UpdateResult.APPLIED:
                return verdict
            self._chars += len(text) - len(entry.text)
            entry.text, entry.final = text, segment.final
            self._raise_revision(entry, segment.revision)
        self._enforce_limits()
        self._version += 1
        return UpdateResult.APPLIED

    def apply_snapshot(self, snapshot: TranscriptSnapshot) -> UpdateResult:
        """Merge the complete state of the current session (see module docstring)."""
        if not isinstance(snapshot, TranscriptSnapshot):
            raise ValueError("snapshot: TranscriptSnapshot erwartet")
        sid = snapshot.session_id
        if self.is_stale_session(sid):
            return UpdateResult.STALE
        if sid != self._session_id:
            self.begin_session(sid)  # only the very first session starts implicitly
        segs = snapshot.segments
        old = [e for e in self._entries if e.session_id == sid]
        old_by_id = {e.segment_id: e for e in old}
        before = [(e.segment_id, e.text, e.final) for e in old]
        # unknown segments listed before a remembered evicted one are older than evicted data
        last_evicted = max((i for i, s in enumerate(segs)
                            if s.segment_id not in old_by_id and s.segment_id in self._evicted), default=-1)
        any_stale = False
        listed: list[_Entry] = []
        updates: list[tuple[_Entry, str, TranscriptSegment, UpdateResult]] = []
        for i, s in enumerate(segs):
            text = self._limit_text(sanitize_text(s.text))
            e = old_by_id.get(s.segment_id)
            if e is None:
                if s.segment_id in self._evicted or i < last_evicted:
                    any_stale = True
                    continue
                listed.append(_Entry(sid, s.segment_id, text, s.revision, s.final))
                continue
            verdict = self._judge(e, text, s)
            if verdict is UpdateResult.STALE:
                any_stale = True
            updates.append((e, text, s, verdict))
            listed.append(e)
        # commit (no failure path below)
        for e, text, s, verdict in updates:
            if verdict is UpdateResult.APPLIED:
                e.text, e.final = text, s.final
            if verdict is not UpdateResult.STALE:
                self._raise_revision(e, s.revision)
        listed_ids = {e.segment_id for e in listed}
        # membership authority only for a fully current snapshot; finals are never removed
        kept = {e.segment_id for e in old
                if e.segment_id not in listed_ids and (e.final or any_stale)}
        # kept unlisted segments stay directly behind their former listed predecessor
        # (they are older than segments the snapshot adds); without one, in front
        front: list[_Entry] = []
        after_listed: dict[str, list[_Entry]] = {}
        prev_listed: str | None = None
        for e in old:
            if e.segment_id in listed_ids:
                prev_listed = e.segment_id
            elif e.segment_id in kept:
                (after_listed.setdefault(prev_listed, []) if prev_listed is not None else front).append(e)
        result: list[_Entry] = list(front)
        for e in listed:
            result.append(e)
            result.extend(after_listed.get(e.segment_id, ()))
        if [(e.segment_id, e.text, e.final) for e in result] == before:
            return UpdateResult.STALE if any_stale else UpdateResult.UNCHANGED
        self._entries = [e for e in self._entries if e.session_id != sid] + result
        self._rebuild_index()
        self._enforce_limits()
        self._version += 1
        return UpdateResult.APPLIED

    # -- display ----------------------------------------------------------
    def entries(self) -> tuple[DisplayEntry, ...]:
        """Displayable entries (empty texts skipped), oldest first.

        ``current`` marks the most recent segment of the current session.
        """
        visible = [e for e in self._entries if e.text]
        out = []
        last = len(visible) - 1
        for i, e in enumerate(visible):
            out.append(DisplayEntry((e.session_id, e.segment_id), e.text, e.final,
                                    i == last and e.session_id == self._session_id))
        return tuple(out)

    # -- internals --------------------------------------------------------
    @staticmethod
    def _judge(entry: _Entry, text: str, seg: TranscriptSegment) -> UpdateResult:
        same = entry.text == text and entry.final == seg.final
        if entry.final:
            if not seg.final:
                return UpdateResult.STALE
            if seg.revision is not None and entry.revision is not None:
                if seg.revision < entry.revision:
                    return UpdateResult.STALE
                if seg.revision == entry.revision:
                    return UpdateResult.UNCHANGED if same else UpdateResult.STALE
                return UpdateResult.UNCHANGED if same else UpdateResult.APPLIED
            return UpdateResult.UNCHANGED if same else UpdateResult.APPLIED
        if seg.revision is not None and entry.revision is not None:
            if seg.revision < entry.revision:
                return UpdateResult.STALE
            if seg.revision == entry.revision:
                return UpdateResult.UNCHANGED if same else UpdateResult.STALE
        return UpdateResult.UNCHANGED if same else UpdateResult.APPLIED

    @staticmethod
    def _raise_revision(entry: _Entry, revision: int | None) -> None:
        """Keep the highest accepted revision (``None`` never lowers the watermark)."""
        if revision is not None and (entry.revision is None or revision > entry.revision):
            entry.revision = revision

    def _remember_evicted(self, entry: _Entry) -> None:
        if entry.session_id != self._session_id:
            return  # older sessions are rejected as a whole
        self._evicted.pop(entry.segment_id, None)
        self._evicted[entry.segment_id] = None
        self._trim_replay_window()

    def _trim_replay_window(self) -> None:
        cap = self.replay_window
        while len(self._evicted) > cap:
            self._evicted.popitem(last=False)

    def _limit_text(self, text: str) -> str:
        if len(text) > self._max_chars:
            return ELLIPSIS + text[-(self._max_chars - 1):].lstrip()
        return text

    def _rebuild_index(self) -> None:
        self._index = {(e.session_id, e.segment_id): e for e in self._entries}
        self._chars = sum(len(e.text) for e in self._entries)

    def _enforce_limits(self) -> bool:
        changed = False
        for e in self._entries:
            if len(e.text) > self._max_chars:
                limited = self._limit_text(e.text)
                self._chars += len(limited) - len(e.text)
                e.text = limited
                changed = True
        # The newest segment is never evicted (it is already length-limited).
        while len(self._entries) > 1 and (len(self._entries) > self._max_segments
                                          or self._chars > self._max_chars):
            victim = self._entries.pop(0)
            self._index.pop((victim.session_id, victim.segment_id), None)
            self._chars -= len(victim.text)
            self._remember_evicted(victim)
            changed = True
        return changed

    def iter_text(self) -> Iterable[str]:  # pragma: no cover - debugging helper
        return (e.text for e in self._entries)
