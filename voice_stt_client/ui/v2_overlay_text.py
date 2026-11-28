"""Project the confirmed V2 activation and result stream onto one text viewport."""

from dataclasses import dataclass, field

from voice_stt_client.core.activation_mirror import MirrorState, SEGMENT_TERMINALS


@dataclass
class _Segment:
    order: int
    revision: int = 0
    text: str = field(default='', repr=False)
    final: bool = False


class OverlayTranscript:
    def __init__(self, widget, config):
        self.widget = widget
        self.config = config
        self.scope = self.session = None
        self._session_number = self._last_final = self._admitted = 0
        self._members = set()
        self._finished = set()
        self._segments = {}

    def update(self, view):
        mirror = view.mirror
        scope = view.scope
        if scope != self.scope:
            self.finish()
            self.scope = scope
            self._finished.clear()
            self._last_final = 0
        if (scope is None or (mirror.generation, mirror.session_id) != (scope.generation, scope.session_id)
                or view.closing or mirror.state in (MirrorState.DISCONNECTED, MirrorState.RECONNECT_REQUIRED)):
            self.finish()
            return

        # The mirror retains accepted records and retires settled prefixes. No
        # log/history event or repeated snapshot can introduce an old member.
        self._finished.intersection_update(mirror.activations)
        self._members.intersection_update(mirror.activations)
        self._segments = {sid: segment for sid, segment in self._segments.items() if sid in mirror.segments}
        live = {
            aid for aid, activation in mirror.activations.items()
            if activation.status == 'draining'
            or activation.status == 'open' and (aid == mirror.input.activation_id or aid in self._members)
        } - self._finished
        finals = {}
        for final in sorted(view.confirmed_finals, key=lambda result: result.event_seq):
            if final.session_id != scope.session_id or final.event_seq <= self._last_final:
                continue
            self._last_final = final.event_seq
            if final.activation_id not in self._finished:
                finals[final.segment_id] = final

        if self.session is None and (live or finals):
            self._session_number += 1
            self.session = f'v2/{scope.generation}/{scope.session_id}/{self._session_number}'
            self.widget.begin_session(self.session)
        if self.session is None:
            return

        self._members.update(live)
        self._members.update(final.activation_id for final in finals.values())
        self._project_segments(mirror, finals)
        if not live and not mirror.snapshot_pending:
            self.finish()

    def configure(self, config, view):
        changed = config.show_realtime_text != self.config.show_realtime_text
        self.config = config
        if changed and self.session is not None and view is not None:
            self._project_segments(view.mirror, {})

    def _project_segments(self, mirror, finals):
        for item in sorted(mirror.segments.values(), key=lambda segment: segment.sequence):
            if item.activation_id not in self._members:
                continue
            final = finals.get(item.segment_id)
            if final is not None:
                self._write(item.segment_id, final.text, final=True)
                continue
            if item.status in SEGMENT_TERMINALS or item.status == 'terminal_unknown':
                # An absent preview proves nothing. Explicit negative/unknown
                # terminals can remove provisional text, without confirming it.
                previous = self._segments.get(item.segment_id)
                if previous is not None and not previous.final:
                    self._write(item.segment_id, '')
                continue
            text = (item.preview or '') if self.config.show_realtime_text else ''
            self._write(item.segment_id, text)

    def _write(self, segment_id, text, *, final=False):
        state = self._segments.get(segment_id)
        if state is None:
            # Reserve the segment's position when the mirror first admits it,
            # before a later segment can overtake its first text.
            self._admitted += 1
            state = self._segments[segment_id] = _Segment(self._admitted)
        elif state.final or (state.text == text and not final):
            return
        # Never replay an entry old enough to have fallen out of the widget's
        # eviction memory. This also covers late completions of very old drains.
        limit = max(64, 2 * self.config.appearance['max_segments'])
        if self._admitted - state.order >= limit:
            return
        state.revision += 1
        state.text, state.final = text, final
        self.widget.update_segment(self.session, segment_id, text, revision=state.revision, final=final)

    def finish(self):
        if self.session is None:
            return
        for segment_id, segment in self._segments.items():
            if not segment.final and segment.text:
                self._write(segment_id, '')
        self.widget.finish_session(self.session)
        self._finished.update(self._members)
        self._members.clear()
        self._segments.clear()
        self._admitted = 0
        self.session = None
