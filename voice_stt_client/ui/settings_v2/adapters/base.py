"""Shared mechanics of the page adapters.

DSW calls ``describe/read/write/invoke/authenticate`` on worker threads. The
adapters here never touch Qt, the AppConfig or the core from those threads:

* reads come from an immutable snapshot that the GUI thread publishes
  (``publish``) after every authoritative change;
* every mutation is one job of the page's ``RequestCoordinator`` whose start
  runs on the GUI thread; the returned ``Future`` resolves with the honest
  per-key ``WriteResult``s.

Revisions are per key and count observed changes of the authoritative
requested value, so a draft based on an older state is answered CONFLICT.
"""
from __future__ import annotations

from concurrent.futures import Future
import itertools
import threading
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import dynamic_settings_widget as dsw
from dynamic_settings_widget import (
    UNSET, AdapterUnavailable, OutcomeUnknown, SettingsAdapter, ValueReport, ValuesChanged, WriteResult, WriteStatus,
)

from voice_stt_client.core.settings_integration.coordinator import (
    CoordinatorError, NotExecuted, OutcomeUnclear, RequestCoordinator,
)
from voice_stt_client.core.settings_integration.outcomes import Outcome, classify, message
from voice_stt_client.core.settings_integration.values import canonical_json
from voice_stt_client.core.settings_contract import valid_revision

# The deployed 2.0 adapter ABI remains usable without the local wheel overlay.
EXTENDED = hasattr(dsw, "OperationMeta")
STATUS = {
    Outcome.APPLIED: WriteStatus.APPLIED, Outcome.PENDING: WriteStatus.PENDING,
    Outcome.REJECTED: WriteStatus.REJECTED, Outcome.DENIED: WriteStatus.DENIED,
    Outcome.CONFLICT: WriteStatus.CONFLICT, Outcome.FAILED: WriteStatus.FAILED,
    Outcome.UNKNOWN: WriteStatus.UNKNOWN,
}

def report_metadata(state=None, *, requested_source=None, effective_source=None, when="", application_status=None,
                    authoritative=False):
    if not EXTENDED:
        return {}
    if state is not None:
        requested_source = requested_source or state.requested_source
        effective_source = effective_source or state.effective_source
        application_status = application_status or state.application_status
    return {
        "authoritative": authoritative or state is not None,
        "requested_source": dsw.ValueSource(requested_source) if requested_source else None,
        "effective_source": dsw.ValueSource(effective_source) if effective_source else None,
        "apply_info": dsw.ApplyInfo(application_status, when=when) if application_status else None,
    }


def change_details(*, reports=(), affected=(), errors=(), key_map=lambda key: key, report=None):
    if not EXTENDED:
        return {}
    return {"details": dsw.ChangeDetails(
        apply_info=getattr(report, "apply_info", None), reports=tuple(reports),
        affected_keys=tuple(key_map(key) for key in affected),
        field_errors={key_map(error.field): message(error.code) for error in errors},
    )}


def confirmed_write(key, status, text, report, *, errors=(), affected=(), reports=()):
    if EXTENDED and status in (WriteStatus.APPLIED, WriteStatus.PENDING):
        apply = getattr(getattr(report, "apply_info", None), "status", None)
        if apply in ("pending", "deferred"):
            status = WriteStatus.PENDING
        member = "effective" if status is WriteStatus.APPLIED else "requested"
        if (report is None or report.key != key or not report.available or getattr(report, member) is UNSET
                or apply in ("unknown", "unconfirmed", "application_failed")):
            status, text = WriteStatus.UNKNOWN, message("settings_readback_unconfirmed")
    return WriteResult(key, status, text, report,
                       **change_details(report=report, errors=errors, affected=affected, reports=reports))


def status_of(code: Optional[str]) -> WriteStatus:
    return STATUS[classify(code)]


def same_value(a: Any, b: Any) -> bool:
    if a is UNSET or b is UNSET:
        return a is b
    try:
        return canonical_json(a) == canonical_json(b)
    except (TypeError, ValueError):
        return a == b


def adapter_error(error: BaseException) -> Exception:
    """Coordinator failure -> DSW exception with a safe German message."""
    if isinstance(error, NotExecuted):
        return AdapterUnavailable(message(error.code))
    if isinstance(error, CoordinatorError):
        return OutcomeUnknown(message(error.code))
    return OutcomeUnknown(message("settings_operation_failed"))


def chain(source: Future, convert: Callable[[Any], Any],
          on_error: Optional[Callable[[BaseException], Any]] = None) -> Future:
    """Future resolving with ``convert(result)``; coordinator errors are mapped."""
    target: Future = Future()

    def done(future: Future) -> None:
        try:
            if future.cancelled():
                raise OutcomeUnclear("settings_operation_failed")
            error = future.exception()
            if error is None:
                target.set_result(convert(future.result()))
            elif on_error is not None:
                target.set_result(on_error(error))
            else:
                target.set_exception(adapter_error(error))
        except BaseException as exc:  # noqa: BLE001 -- never leave the session waiting
            if not target.done():
                if isinstance(exc, CoordinatorError):
                    target.set_exception(adapter_error(exc))
                else:
                    target.set_exception(OutcomeUnknown(message("settings_operation_failed")))

    source.add_done_callback(done)
    return target


def failed_results(keys: Iterable[str], error: BaseException, report: Callable[[str], ValueReport] | None = None):
    """Per-key results of a job that failed in the coordinator."""
    if isinstance(error, NotExecuted):
        status, text = WriteStatus.FAILED, message(error.code)
    else:
        code = error.code if isinstance(error, CoordinatorError) else "settings_operation_failed"
        status, text = WriteStatus.UNKNOWN, message(code)
    return [WriteResult(key, status, text, report(key) if report else None) for key in keys]


class PageAdapter(SettingsAdapter):
    """Snapshot reads, coordinator writes, per-key revisions."""

    max_concurrency = 2

    def __init__(self, name: str, coordinator: RequestCoordinator):
        super().__init__(name)
        self.coordinator = coordinator
        self.lock = threading.RLock()
        self._sequence = itertools.count(1)
        self._revisions: dict[str, int] = {}
        self._last: dict[str, Any] = {}
        self._known: dict[str, ValueReport] = {}

    # -- snapshot (GUI thread publishes, workers read) --------------------------
    def revision(self, key: str) -> Optional[int]:
        with self.lock:
            return self._revisions.get(key)

    def _track(self, key: str, value: Any) -> int:
        """Revision of ``key``: incremented whenever its authoritative value changes."""
        if key not in self._revisions:
            self._revisions[key] = 1
        elif not same_value(self._last.get(key, UNSET), value):
            self._revisions[key] += 1
        self._last[key] = value
        return self._revisions[key]

    def make_report(self, key: str, *, effective: Any = UNSET, requested: Any = UNSET, default: Any = UNSET,
                    available: bool = True, message_text: str = "", effective_from: str = "",
                    authority: Any = UNSET, state=None, requested_source=None, effective_source=None,
                    application_status=None, authoritative=False) -> ValueReport:
        tracked = requested if requested is not UNSET else effective
        with self.lock:
            revision = self._track(key, tracked if authority is UNSET else authority)
            sequence = next(self._sequence)
        return ValueReport(key, effective=effective, requested=requested, default=default, revision=revision,
                           available=available, message=message_text, effective_from=effective_from,
                           sequence=sequence, **report_metadata(
                               state, requested_source=requested_source,
                               effective_source=effective_source, when=effective_from,
                               application_status=application_status, authoritative=authoritative))

    def publish(self, reports: Sequence[ValueReport], *, emit: bool = True, complete: bool = False) -> None:
        changed = []
        with self.lock:
            if complete:
                for key in self._known.keys() - {report.key for report in reports}:
                    self._known.pop(key)
                    changed.append(self.make_report(key, available=False, authority=("unavailable",), authoritative=True))
            for report in reports:
                old = self._known.get(report.key)
                self._known[report.key] = report
                if old is None or _differs(old, report):
                    changed.append(report)
        if emit and changed:
            self.emit(ValuesChanged(tuple(changed)))

    def current(self, key: str) -> Optional[ValueReport]:
        with self.lock:
            return self._known.get(key)

    def read(self, keys):
        with self.lock:
            return [self._known.get(key) or ValueReport(key, available=False, message="Wird geladen …")
                    for key in keys]

    # -- helpers for writes --------------------------------------------------------
    def check_revisions(self, changes) -> list:
        conflicts = []
        with self.lock:
            for change in changes:
                current = self._revisions.get(change.key)
                if change.base_revision is not None and (not valid_revision(change.base_revision)
                                                          or change.base_revision != current):
                    conflicts.append(change.key)
        return conflicts

    def submit(self, name: str, keys: Sequence[str], start, *, timeout: float | None = None) -> Future:
        """Coordinator job whose result is a list of WriteResults for ``keys``."""
        future = self.coordinator.submit(name, start, timeout=timeout)
        return chain(future, lambda results: results,
                     lambda error: failed_results(keys, error, self.current))


def _differs(a: ValueReport, b: ValueReport) -> bool:
    return (not same_value(a.effective, b.effective) or not same_value(a.requested, b.requested)
            or not same_value(a.default, b.default) or a.available != b.available or a.message != b.message
            or a.effective_from != b.effective_from or a.revision != b.revision
            or any(getattr(a, name, None) != getattr(b, name, None)
                   for name in ("requested_source", "effective_source", "apply_info", "authoritative")))


def rejected(changes, text: str, status: WriteStatus = WriteStatus.REJECTED, report=None) -> list:
    return [WriteResult(change.key, status, text, report(change.key) if report else None) for change in changes]


def values_of(changes) -> Mapping[str, Any]:
    return {change.key: change.value for change in changes}
