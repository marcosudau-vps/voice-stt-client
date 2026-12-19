"""V2 commands and transactional Qt ports on the retained CoreBridge thread."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
from copy import deepcopy
import threading
import time

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QApplication

from voice_stt_client.core.v2_runtime import V2Runtime
from voice_stt_client.core.v2_controls import ControlSlot, plan_control
from voice_stt_client.core.controller import CommandResult
from voice_stt_client.core.reinsertion import ReinsertionStatus
from voice_stt_client.core.settings_service import SettingsError
from voice_stt_client.core.settings_ui_service import apply_context
from voice_stt_client.core.observability.ingress import NULL_INGRESS
from voice_stt_client.core.audio_capture import AudioCapture
from .core_bridge import CoreBridge
from .v2_settings_bridge import V2SettingsBridge


class V2CoreBridge(CoreBridge):
    ui_transaction = Signal(str, object, object)
    audio_devices_received = Signal(object)

    def __init__(self, config, *, runtime_factory=None, observability=NULL_INGRESS, parent=None):
        def factory(cfg):
            runtime = (runtime_factory(cfg) if runtime_factory else V2Runtime(cfg, observability=observability))
            runtime.persist_profile = self._persist_profile
            runtime.persist_server = self._persist_server
            return runtime
        super().__init__(deepcopy(config), factory, parent, observability)
        self._published_view = None
        self.snapshot_changed.connect(self._remember_view)

    def _remember_view(self, view):
        self._published_view = view

    async def _qt(self, operation, payload):
        reply = Future()
        self.ui_transaction.emit(operation, payload, reply)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(reply), 5)
        finally:
            if not reply.done():
                reply.cancel()

    async def _persist_profile(self, profile):
        """Only native registration/config projection in Qt, disk on a worker."""
        await self._persist_candidate('profile_prepare', profile)

    async def _persist_server(self, server, profile):
        """AP-04A: commit a confirmed server switch into the Qt-owned config.

        Qt builds the candidate from its authoritative config (local
        preferences included), so later local/profile applies carry the new
        endpoint. Disk on a worker; rollback restores the previous file.
        """
        await self._persist_candidate('server_prepare', (server, profile))

    async def _persist_candidate(self, prepare, payload):
        token, candidate, old = await self._qt(prepare, payload)
        saved = False
        receipt = None
        try:
            receipt = await asyncio.to_thread(candidate.save_user)
            saved = True
            await self._qt('profile_commit', (token, candidate))
            self.config = deepcopy(candidate)
            if self._controller is not None:
                self._controller.config = deepcopy(candidate)
        except BaseException:
            try:
                if saved:
                    # Undo exactly this change set (AP-FINAL-CONNECTION-R03);
                    # an unlayered configuration keeps the full rewrite.
                    if receipt is not None:
                        await asyncio.to_thread(candidate.revert_user, receipt)
                    else:
                        await asyncio.to_thread(old.save_user)
            finally:
                await self._qt('profile_rollback', token)
            raise

    def settings_bridge(self, parent=None):
        loop, runtime = self._get_target()
        if loop is None or runtime is None:
            return None
        return V2SettingsBridge(loop, runtime.settings_ui_session, parent)

    def request_audio_devices(self, *, done=None):
        async def load(runtime):
            async def scan():
                return tuple(await asyncio.to_thread(AudioCapture.list_devices))
            return await runtime._transaction(scan)

        return self._submit_call('get_audio_devices', load, done=done or self.audio_devices_received.emit,
                                 audit=False)

    def microphone_test(self, record, *, done):
        async def test(runtime):
            media = runtime.media
            async with media._capture_lock:
                operation = media._capture_operation
                if (runtime.is_closing or runtime.audio.is_running
                        or (operation is not None and not operation.done())
                        or runtime.mirror.mirror.view.input.activation_id is not None):
                    return CommandResult(False, 'microphone_busy')
                # Production capture/recovery and shutdown use the same lock.
                return await self._qt('microphone_test', record)

        return self._submit_call('microphone_test', test, done=done)

    def press_control(self, slot):
        """Bind physical impulses to the Qt-published generation/activation."""
        slot = ControlSlot(slot)
        command_id, correlation_id = self._new_command_ids()
        self._observe_command_requested('control', command_id, correlation_id)
        published = self._published_view
        loop, runtime = self._get_target()
        if loop is None or runtime is None or published is None or not published.ready:
            return self._reject_command('control', command_id, correlation_id)
        # Actions and IDs are captured here, never retargeted after queueing.
        intent = None if slot == ControlSlot.WAKE_PAUSE else plan_control(
            published.mirror, slot, published.controls)
        generation, session_id = published.generation, published.session_id
        async def invoke():
            b = runtime.session.binding
            if b is None or (b.generation, b.session_id) != (generation, session_id):
                return CommandResult(False, 'stale_control')
            return await runtime._control(lambda: runtime.controls.press(slot) if slot == ControlSlot.WAKE_PAUSE
                                          else runtime.controls.execute(intent))
        def schedule():
            task = loop.create_task(invoke())
            task.add_done_callback(lambda done: self._finish_async_command('control', done, command_id, correlation_id))
        try:
            loop.call_soon_threadsafe(schedule)
            return True
        except RuntimeError:
            return self._reject_command('control', command_id, correlation_id)

    def primary_dictation_action(self):
        return self.press_control(ControlSlot.PRIMARY)

    toggle_dictation = primary_dictation_action

    # -- AP-04A server switch port (UI-independent; later DSW adapter) -------

    def server_switch_context(self):
        """Qt-side ApplyContext from the last published view, or None.

        The core revalidates it; a stale context yields apply_context_changed.
        """
        view = self._published_view
        if view is None:
            return None
        return apply_context(view.generation, view.session_id, view.mirror)

    def _submit_call(self, name, call, *, done=None, audit=True):
        command_id, correlation_id = self._new_command_ids() if audit else (None, None)
        if audit:
            self._observe_command_requested(name, command_id, correlation_id)

        def reject():
            if audit:
                self._reject_command(name, command_id, correlation_id)
            return False

        loop, runtime = self._get_target()
        if loop is None or runtime is None or loop.is_closed():
            return reject()

        async def invoke():
            try:
                return await call(runtime)
            except asyncio.CancelledError:
                return CommandResult(False, 'outcome_unknown')
            except Exception as error:
                return CommandResult(False, getattr(error, 'code', 'outcome_unknown'))

        def complete(task):
            result = (CommandResult(False, 'outcome_unknown') if task.cancelled() else task.result())
            if audit:
                self._observe_command_completed(name, command_id, correlation_id, result)
                self.command_completed.emit(name, result)
            if done is not None:
                self._request_completed.emit(done, result)

        def schedule():
            loop.create_task(invoke()).add_done_callback(complete)

        try:
            loop.call_soon_threadsafe(schedule)
            return True
        except RuntimeError:
            return reject()

    def test_server_candidate(self, base_url, route='/ws/v2', *, done=None):
        return self._submit_call('test_server_candidate',
                                 lambda runtime: runtime.test_server_candidate(base_url, route), done=done)

    def switch_server(self, base_url, route='/ws/v2', *, context, choice=None, drain_choice=None, done=None):
        return self._submit_call('switch_server', lambda runtime: runtime.switch_server(
            base_url, route, context=context, choice=choice, drain_choice=drain_choice), done=done)

    def unsaved_desired_setting(self, name):
        """The core's (wished, stored) pair for a wish that only lives in memory."""
        _, runtime = self._get_target()
        return None if runtime is None else runtime.unsaved_desired_setting(name)

    def reconnect_server(self, *, done=None):
        return self._submit_call('reconnect_server', lambda runtime: runtime.reconnect_server(), done=done)

    def apply_runtime_config(self, candidate, *, settings_correlation_id=None, done=None):
        snapshot = deepcopy(candidate)
        return self._submit_call('apply_runtime_config', lambda runtime: runtime.apply_runtime_config(
            snapshot, correlation_id=settings_correlation_id), done=done)

    def request_history(self, limit=10, *, done=None):
        if done is None:
            return super().request_history(limit)
        return self._submit_call('get_recent_entries',
                                 lambda runtime: self._history_read(runtime, limit), done=done, audit=False)

    async def _history_read(self, runtime, limit):
        return await asyncio.to_thread(runtime.get_recent_entries, limit)

    def reinsert_entry(self, entry_id, *, done=None):
        if done is None:
            return super().reinsert_entry(entry_id)
        async def reinsert(runtime):
            loop = asyncio.get_running_loop()
            finished = loop.create_future()

            def settle(status):
                if not finished.done():
                    finished.set_result(status)

            def complete(status):
                if not loop.is_closed():
                    loop.call_soon_threadsafe(settle, status)

            admission = runtime.reinsert_entry(entry_id, on_finished=complete)
            if admission.status is not ReinsertionStatus.QUEUED:
                return CommandResult(False, admission.status.value)
            try:
                status = await asyncio.wait_for(finished, 20)
            except TimeoutError:
                return CommandResult(False, 'outcome_unknown')
            return CommandResult(status == 'command_sent', status)

        return self._submit_call('reinsert_entry', reinsert, done=done)

    def delete_history_entry(self, entry_id, *, done=None):
        return self._submit_sync('delete_history_entry', lambda runtime: runtime.delete_history_entry(entry_id),
                                 done=done)

    def clear_history(self, *, done=None):
        return self._submit_sync('clear_history', lambda runtime: runtime.clear_history(), done=done)

    def clear_diagnostics(self, clear, *, done):
        async def invoke(runtime):
            try:
                return await asyncio.to_thread(clear)
            except TimeoutError:
                return CommandResult(False, 'diagnostics_timeout')
        return self._submit_call('clear_diagnostics', invoke, done=done, audit=False)

    def stop(self, timeout=10):
        """Keep Qt transaction replies flowing while its core shuts down."""
        with self._lock:
            self._stop_requested = True
            self._accepting_commands = False
            loop, runtime, thread = self._loop, self._controller, self._thread
        if loop is not None and runtime is not None and not loop.is_closed():
            coroutine = runtime.shutdown()
            try:
                asyncio.run_coroutine_threadsafe(coroutine, loop)
            except RuntimeError:
                coroutine.close()
        deadline = time.monotonic() + timeout
        app = QApplication.instance()
        gui_thread = app is not None and threading.current_thread() is threading.main_thread()
        while thread is not None and thread.is_alive() and time.monotonic() < deadline:
            if gui_thread:
                app.processEvents()
            thread.join(.01)
        if gui_thread:
            # Drain final results posted between the last pump and the join.
            app.processEvents()
        return thread is None or not thread.is_alive()
