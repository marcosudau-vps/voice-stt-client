"""The page's single settings lease over the existing ``V2SettingsBridge``.

* One ``V2SettingsBridge`` per page, obtained from the host
  (``V2CoreBridge.settings_bridge``); one request at a time. Every request
  belongs to a job of the page's ``RequestCoordinator``: ``request`` submits a
  job of its own, ``send`` is used *inside* an already running job (for
  multi-step operations such as load_credential -> verify).
* A reply only completes the step it belongs to: same bridge epoch, same
  request id, same operation (``UIReply``). Late replies of a closed lease or
  of an earlier request are dropped.
* ``rebuild`` opens a fresh lease (new epoch, new ``SettingsUISession``):
  used to revoke admin permission and after an origin change. The previous
  lease's key and verification end with it.
* ``lease_lost`` is emitted when the core reports the lease itself as ended
  (``dialog_closed``/``server_origin_changed`` outside an open), e.g. after a
  server switch started elsewhere. The page then rebuilds once; nothing of
  the old lease is carried over.
"""
from __future__ import annotations

import threading
from concurrent.futures import Future
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from voice_stt_client.core.settings_integration.coordinator import (
    Completion, NotExecuted, OutcomeUnclear, RequestCoordinator,
)

ReplyCallback = Callable[[Any], None]


class SettingsLease(QObject):
    view_changed = Signal(object)       # SettingsUIView, GUI thread
    reply_received = Signal(object)     # every UIReply (diagnostics/tests)
    availability_changed = Signal(bool, str)
    lease_lost = Signal(str)

    LOST_CODES = ("dialog_closed", "server_origin_changed")

    INSPECT_INTERVAL_MS = 2500

    def __init__(self, host, coordinator: RequestCoordinator, parent: QObject | None = None):
        super().__init__(parent)
        self._host, self._coordinator = host, coordinator
        self._bridge = None
        self._pending: Optional[tuple[int, Optional[int], str, ReplyCallback]] = None
        self._view = None
        self._view_lock = threading.Lock()
        self._closed = False
        self.available = False
        self.inspect_timer = QTimer(self)
        self.inspect_timer.setInterval(self.INSPECT_INTERVAL_MS)
        self.inspect_timer.timeout.connect(self._inspect)

    # -- state ---------------------------------------------------------------
    @property
    def view(self):
        with self._view_lock:
            return self._view

    @property
    def epoch(self) -> int:
        return self._bridge.epoch if self._bridge is not None else -1

    @property
    def closed(self) -> bool:
        return self._closed

    # -- jobs (any thread) -----------------------------------------------------
    def open(self, name: str = "lease.open") -> Future:
        return self._coordinator.submit(name, lambda completion: self._job_open(completion))

    def rebuild(self) -> Future:
        return self.open("lease.rebuild")

    def request(self, operation: str, *, name: str | None = None, **payload) -> Future:
        def start(completion: Completion) -> None:
            if not self.send(operation, payload, completion.resolve):
                raise NotExecuted("lease_unavailable")
        return self._coordinator.submit(name or f"lease.{operation}", start)

    # -- inside a running job (GUI thread) ---------------------------------------
    def send(self, operation: str, payload: dict, callback: ReplyCallback) -> bool:
        """Start one bridge request; ``callback(reply)`` exactly once, or False."""
        if self._closed or self._bridge is None or self._pending is not None:
            return False
        delivered = []

        def once(reply) -> None:
            if not delivered:
                delivered.append(reply)
                callback(reply)

        self._pending = (self._bridge.epoch, None, operation, once)
        request_id = self._bridge.request(operation, **payload)
        if request_id is None:
            self._pending = None
            # A synchronous core_unavailable reply may already have been delivered.
            return bool(delivered)
        if self._pending is not None and self._pending[3] is once:
            self._pending = (self._bridge.epoch, request_id, operation, once)
        return True

    def send_open(self, callback: ReplyCallback) -> bool:
        if self._closed:
            return False
        if self._bridge is None:
            bridge = self._host.settings_bridge(self)
            if bridge is None:
                self._set_available(False, "lease_unavailable")
                return False
            bridge.replied.connect(self._on_reply)
            self._bridge = bridge
        # V2SettingsBridge.open() == close() (epoch + 1) and request("load").
        self._pending = (self._bridge.epoch + 1, None, "load", callback)
        self._bridge.open()
        return True

    def _job_open(self, completion: Completion) -> None:
        if not self.send_open(completion.resolve):
            raise NotExecuted("lease_unavailable")

    # -- replies -----------------------------------------------------------------
    def _on_reply(self, reply) -> None:
        self.reply_received.emit(reply)
        if self._bridge is None or reply.epoch != self._bridge.epoch:
            return
        pending = self._pending
        if pending is None:
            return
        epoch, request_id, operation, callback = pending
        if reply.epoch != epoch or reply.operation != operation or (
                request_id is not None and reply.request_id != request_id):
            return
        self._pending = None
        if reply.view is not None:
            with self._view_lock:
                self._view = reply.view
            self._set_available(True, "")
            self.view_changed.emit(reply.view)
        elif reply.error in ("core_unavailable", "dialog_closed", "settings_operation_failed"):
            self._set_available(False, reply.error)
        callback(reply)
        if reply.error in self.LOST_CODES and operation != "load" and not self._closed:
            self.lease_lost.emit(reply.error)

    def _set_available(self, available: bool, reason: str) -> None:
        changed = available != self.available
        self.available = available
        if changed or (not available and reason):
            self.availability_changed.emit(available, reason)

    # -- polling (read only, never queued behind a mutation) -------------------------
    def _inspect(self) -> None:
        if self._closed or self._bridge is None or not self._coordinator.idle:
            return
        self.request("inspect", name="lease.inspect")

    def start_polling(self) -> None:
        if not self._closed:
            self.inspect_timer.start()

    def stop_polling(self) -> None:
        self.inspect_timer.stop()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.inspect_timer.stop()
        pending, self._pending = self._pending, None
        if self._bridge is not None:
            self._bridge.close()
        if pending is not None:
            from types import SimpleNamespace
            # The request may have reached the core: callers treat it as unclear.
            pending[3](SimpleNamespace(epoch=pending[0], request_id=pending[1], operation=pending[2],
                                       view=None, error="dialog_closed"))


def unclear(code: str) -> OutcomeUnclear:
    return OutcomeUnclear(code)
