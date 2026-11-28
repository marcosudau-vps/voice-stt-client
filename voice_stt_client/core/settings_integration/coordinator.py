"""One serialized transaction queue for every adapter of the settings page.

DSW calls adapter operations on worker threads. Every mutation of the client
-- local AppConfig apply, profile/session apply, admin verify/patch, server
test/switch, feedback apply -- must instead happen on the GUI thread (Qt and
Win32 work) and reach the core loop through the existing bridges, one at a
time. ``RequestCoordinator.submit`` may be called from any thread; it returns
a ``concurrent.futures.Future`` the DSW worker can hand back to the session.

Rules:

* Exactly one job runs at a time. A job starts on the GUI thread (``dispatch``)
  and finishes when its ``Completion`` is resolved on the GUI thread.
* Each completion is bound to its job id. A stale or second resolution is
  ignored, so late replies cannot complete a newer job.
* A timeout resolves the *future* as unknown (the caller rereads) but keeps the
  slot blocked until the real completion arrives or the coordinator is closed:
  an unclear mutation is never overtaken by the next one.
* ``close()`` rejects queued jobs as certainly not executed and marks a running
  job's future unknown. New submits after close fail immediately.

No Qt import: ``dispatch(fn)`` (run on GUI thread, thread safe) and
``schedule(delay, fn)`` (timer, returns a cancel callable) are injected.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
import itertools
import threading
from typing import Any, Callable, Optional


class CoordinatorError(Exception):
    """Base of coordinator failures; ``code`` is a safe outcome code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class NotExecuted(CoordinatorError):
    """The job certainly did not start (closed, rejected before start)."""


class OutcomeUnclear(CoordinatorError):
    """The job may have run; the caller must read back."""


@dataclass
class _Job:
    job_id: int
    name: str
    start: Callable[["Completion"], None]
    timeout: Optional[float]
    future: Future = field(default_factory=Future)
    cancel_timer: Optional[Callable[[], None]] = None
    started: bool = False


class Completion:
    """Handle a job uses to report its result, on the GUI thread."""

    def __init__(self, coordinator: "RequestCoordinator", job: _Job):
        self._coordinator, self._job = coordinator, job

    @property
    def job_id(self) -> int:
        return self._job.job_id

    @property
    def name(self) -> str:
        return self._job.name

    @property
    def active(self) -> bool:
        return self._coordinator._running is self._job

    def resolve(self, value: Any = None) -> bool:
        return self._coordinator._complete(self._job, value, None)

    def fail(self, error: BaseException) -> bool:
        return self._coordinator._complete(self._job, None, error)


class RequestCoordinator:
    def __init__(self, dispatch: Callable[[Callable[[], None]], None],
                 schedule: Callable[[float, Callable[[], None]], Callable[[], None]],
                 *, default_timeout: float = 60.0):
        self._dispatch, self._schedule = dispatch, schedule
        self.default_timeout = default_timeout
        self._lock = threading.Lock()
        self._queue: deque[_Job] = deque()
        self._running: Optional[_Job] = None
        self._ids = itertools.count(1)
        self._closed = False
        self.on_idle: Optional[Callable[[], None]] = None
        self.history: deque[tuple[str, str]] = deque(maxlen=128)  # (job name, event) for diagnostics/tests

    # -- any thread ----------------------------------------------------------
    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def idle(self) -> bool:
        with self._lock:
            return self._running is None and not self._queue

    def submit(self, name: str, start: Callable[[Completion], None], *,
               timeout: Optional[float] = None) -> Future:
        job = _Job(next(self._ids), name, start, self.default_timeout if timeout is None else timeout)
        with self._lock:
            if self._closed:
                job.future.set_exception(NotExecuted("coordinator_closed"))
                return job.future
            self._queue.append(job)
        self._dispatch(self._pump)
        return job.future

    # -- GUI thread ----------------------------------------------------------
    def discard_queued(self) -> None:
        with self._lock:
            queued, self._queue = self._queue, deque()
        for job in queued:
            self.history.append((job.name, "not_executed"))
            self._settle_future(job, None, NotExecuted("coordinator_closed"))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            running, self._running = self._running, None
        self.discard_queued()
        if running is not None:
            self._settle_future(running, None, OutcomeUnclear("dialog_closed"))
            if running.cancel_timer:
                running.cancel_timer()

    def _pump(self) -> None:
        with self._lock:
            if self._closed or self._running is not None or not self._queue:
                return
            job = self._queue.popleft()
            self._running = job
        job.started = True
        self.history.append((job.name, "started"))
        if job.timeout:
            job.cancel_timer = self._schedule(job.timeout, lambda: self._timed_out(job))
        try:
            job.start(Completion(self, job))
        except CoordinatorError as error:
            self._complete(job, None, error)
        except Exception:
            # A failure while *starting* a GUI step: nothing reached the core
            # unless the step said so by resolving first.
            self._complete(job, None, OutcomeUnclear("settings_operation_failed"))

    def _timed_out(self, job: _Job) -> None:
        if self._running is job and not job.future.done():
            self.history.append((job.name, "timeout"))
            self._settle_future(job, None, OutcomeUnclear("timeout"))

    @staticmethod
    def _settle_future(job: _Job, value: Any, error: Optional[BaseException]) -> None:
        if job.future.done():
            return
        if error is not None:
            job.future.set_exception(error)
        else:
            job.future.set_result(value)

    def _complete(self, job: _Job, value: Any, error: Optional[BaseException]) -> bool:
        with self._lock:
            if self._running is not job:
                return False
            self._running = None
        if job.cancel_timer:
            job.cancel_timer()
        self.history.append((job.name, "failed" if error is not None else "done"))
        self._settle_future(job, value, error)
        if not self._closed:
            self._dispatch(self._pump)
            if self.on_idle is not None and self.idle:
                self.on_idle()
        return True
