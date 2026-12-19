"""V2 desktop bindings using the retained tray, overlay and worker shell."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
import uuid
import logging

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QLabel, QSystemTrayIcon

from voice_stt_client.core.controller import CommandResult
from voice_stt_client.core.event_models import CanonicalEventType
from voice_stt_client.core.protocol_v2 import PROTOCOL_VERSION
from voice_stt_client.core.server_metadata import build_identity
from voice_stt_client.core.settings_service import SettingsError
from voice_stt_client.core.settings_metadata import ApplyPolicy
from voice_stt_client.core.v2_controls import ControlConfig, ControlSlot
from voice_stt_client.core.version import BUILD_IDENTITY, __commit__, __version__
from voice_stt_client.core.v2_runtime import runtime_controls, runtime_profile, v2_endpoint
from .application import DesktopApplication
from .feedback import V2FeedbackOutput
from .hotkeys import V2HotkeyManager, fallback_hotkeys
from .logs.log_page import LogPage
from .logs.log_query_controller import LogQueryController
from .main_window import MainPage, MainWindow
from .overview_page import OverviewPage
from .overview_projection import ClientOverviewInputs, project_overview
from .settings_v2 import V2ApplicationHostPort, create_settings_page
from .v2_core_bridge import V2CoreBridge
from .v2_overlay import V2Overlay
from .quit_guard import confirm_quit
from .settings_v2.apply_status import LANGUAGE_KEY
from voice_stt_client.core.feedback_sound_editing import mapping_led_changed


class V2DesktopApplication(DesktopApplication):
    _dynamic_v2_tray_icon = True
    settings_apply_completed = Signal(bool, object, str)

    def __init__(self, application, config, instance_guard, *, bridge=None, log_settings=None, **kwargs):
        self._profile_transaction = None
        self._local_dialog = None
        self._runtime_generation = -1
        self._runtime_ready = False
        self._overlay_edits = {}
        self._overlay_write = {}
        self._server_commands_completed = self._overlay_write_at = 0
        self._quit_after_overlay_save = False
        self._asking_to_quit = False
        self._overview_view = self._overview_feedback = None
        self._overview_client = ClientOverviewInputs(identity=build_identity(
            __version__, __commit__, BUILD_IDENTITY.get('buildTime'), PROTOCOL_VERSION))
        config = deepcopy(config)
        if bridge is None:
            ingress = kwargs.get('observability')
            bridge = V2CoreBridge(config, **({'observability': ingress} if ingress is not None else {}))
        super().__init__(application, config, instance_guard,
            bridge=bridge, **kwargs)
        self._create_main_window(log_settings)
        self._refresh_overview_profile()

    def _create_main_window(self, log_settings=None):
        self.overview_page = OverviewPage()
        self.settings_host = V2ApplicationHostPort(self, self)
        self.settings_page = create_settings_page(self.settings_host)
        self.settings_page.logs_requested.connect(self.show_logs)
        manager = self._observability_manager
        self.log_controller = self.log_page = None
        if manager is not None:
            self.log_controller = LogQueryController(manager.query_service, self)
            self.log_page = LogPage(self.log_controller, health_provider=manager.health_snapshot,
                                    settings=log_settings, embedded=True)
            logs = self.log_page
        else:
            logs = QLabel('Keine Diagnosequelle verfügbar.')
            logs.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.main_window = MainWindow({MainPage.OVERVIEW: self.overview_page,
                                      MainPage.SETTINGS: self.settings_page, MainPage.LOGS: logs},
                                      can_close=self.settings_page.request_close)
        self.main_window.hidden.connect(self.settings_page.suspend)
        self.main_window.page_activated.connect(self._activate_page)
        self.main_window.page_deactivated.connect(self._deactivate_page)
        self.open_action = QAction('Voice STT Client öffnen …', self.tray.menu)
        self.open_action.setObjectName('tray.open_client')
        self.open_action.triggered.connect(self.show_main_window)
        self.tray.menu.insertAction(self.tray.logs_action, self.open_action)
        self.tray.tray.activated.connect(self._tray_activated)

    def show_main_window(self):
        if not self._shutting_down:
            self.main_window.open_page()

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_main_window()

    def _show_settings_from_tray(self):
        self.show_settings()

    def show_logs(self):
        if not self._shutting_down and self.log_page is not None:
            self.main_window.open_page(MainPage.LOGS)

    def _activate_page(self, page):
        if page == MainPage.SETTINGS:
            self.settings_page.activate()
        elif page == MainPage.LOGS and self.log_page is not None:
            self.log_page.start()

    def _deactivate_page(self, page):
        if page == MainPage.SETTINGS:
            self.settings_page.deactivate()
        elif page == MainPage.LOGS and self.log_page is not None:
            self.log_page.stop()

    def _refresh_overview_profile(self):
        profile = runtime_profile(self.config)
        self._overview_client = replace(self._overview_client,
            configured_manual=profile.manual if type(profile.manual) is bool else None,
            configured_wake=profile.wake_word if type(profile.wake_word) is bool else None)
        self._update_overview()

    def _update_overview(self):
        client = replace(self._overview_client, registered_primary=self.hotkeys.registered_key(ControlSlot.PRIMARY))
        self.overview_page.set_state(project_overview(self._overview_view, client, self._overview_feedback))

    def _overview_decision(self, decision):
        snapshot, view = decision.snapshot, self._overview_view
        if (self._shutting_down or snapshot is None or view is None or view.session_id is None
                or (snapshot.generation, snapshot.session_id) != (view.generation, view.session_id)):
            return
        previous = self._overview_feedback
        if previous is None or snapshot.revision > previous.revision:
            self._overview_feedback = snapshot
            self._update_overview()

    def _create_hotkey_manager(self, config):
        return V2HotkeyManager(runtime_controls(runtime_profile(config)),
            on_control=self.bridge.press_control, on_reinsert_last=self.bridge.reinsert_last,
            on_overlay_toggle=self.overlay.toggle_visibility, on_overlay_expand=self.overlay.toggle_expanded,
            backend=self._hotkey_backend,
            application=self.application, observability=self._observability)

    def _create_overlay(self, config):
        overlay = V2Overlay(config.v2_overlay, config.overlay, self.tray, self)
        self._overlay_apply_timer = QTimer(self, singleShot=True, interval=0)
        self._overlay_apply_timer.timeout.connect(self._flush_overlay_edits)
        overlay.preference_changed.connect(self._queue_overlay_edit)
        return overlay

    def _queue_overlay_edit(self, key, value):
        self._overlay_edits[key] = value
        self._overlay_apply_timer.start()

    def _effective_overlay_config(self):
        return replace(self.config.v2_overlay, **self._overlay_edits)

    def _flush_overlay_edits(self):
        if self._shutting_down or self._pending_config is not None or self._profile_transaction is not None:
            return
        self._overlay_edits = {key: value for key, value in self._overlay_edits.items()
                               if getattr(self.config.v2_overlay, key) != value}
        if not self._overlay_edits:
            if self._quit_after_overlay_save:
                self.application.quit()
            return
        self._overlay_write = dict(self._overlay_edits)
        self._overlay_write_at = self._server_commands_completed
        candidate = deepcopy(self.config)
        candidate.v2_overlay = self._effective_overlay_config()
        if not self._apply_settings(candidate, {ApplyPolicy.IMMEDIATE}):
            self._complete_overlay_write(False)
            if self._quit_after_overlay_save and not self._overlay_edits:
                self.application.quit()

    def _complete_overlay_write(self, success):
        for key, value in self._overlay_write.items():
            if self._overlay_edits.get(key) == value:
                self._overlay_edits.pop(key)
        self._overlay_write.clear()
        if not self._shutting_down:
            self.overlay.apply_config(self._effective_overlay_config())
            if not success:
                self.tray.notify('Overlay-Einstellungen', 'Die Overlay-Einstellung konnte nicht gespeichert werden.')

    def _wire_signals(self):
        self.output = V2FeedbackOutput(tray=self.tray, overlay=self.overlay,
            sound=self.sound_feedback, led=self.led_feedback, parent=self)
        queued = Qt.ConnectionType.QueuedConnection
        self.bridge.feedback_decision_received.connect(self.output.apply, queued)
        self.bridge.feedback_decision_received.connect(self._overview_decision, queued)
        self.bridge.snapshot_changed.connect(self._runtime_view, queued)
        self.bridge.ui_transaction.connect(self._profile_transaction_step, queued)
        self.bridge.command_completed.connect(self._on_command_completed, queued)
        self.bridge.history_received.connect(self._on_history_received, queued)
        self.bridge.fatal_error.connect(self._on_fatal_error, queued)
        self.sound_feedback.failure.connect(self._on_sound_failure)
        self.output.failure.connect(self._output_failure)
        self.device_mute_changed.connect(self._on_device_mute_changed, queued)

    def _output_failure(self, category):
        event = {'sound_failed': CanonicalEventType.CLIENT_SOUND_FAILED,
                 'led_unavailable': CanonicalEventType.CLIENT_LED_UNAVAILABLE}.get(category)
        if event is not None:
            self.bridge.report_local_feedback(event)
        else:
            logging.getLogger('ui').warning('V2 output unavailable: %s', category)

    def _runtime_view(self, view):
        if view.generation < self._runtime_generation or self._shutting_down:
            return
        overlay_current = self.overlay.apply_runtime_view(view)
        if overlay_current and view.confirmed_finals:
            self.bridge.request_history(10)
        update_tray = self.tray.update_v2_runtime_view(view)
        if not update_tray:
            return
        self._runtime_generation, self._runtime_ready = view.generation, view.ready
        if self._overview_view is None or self._overview_view.scope != view.scope:
            self._overview_feedback = None
        self._overview_view = view
        self.settings_page.apply_runtime_view(view)
        self._update_overview()

    def _register_startup_hotkeys(self):
        # Preserve configured V2 slots even in wake-only mode. Fallback is
        # provisional until core startup succeeds, as in the retained shell.
        if self.hotkeys.register():
            return True
        profile = runtime_profile(self.config)
        keys = ('primary_key', 'secondary_key', 'wake_pause_key', 'reinsert_last_key', 'overlay_toggle_key',
                'overlay_expand_key')
        for role in keys:
            if not profile.controls.get(role):
                continue
            trial = deepcopy(profile)
            for key in fallback_hotkeys():
                trial.controls[role] = key
                try:
                    controls = ControlConfig(**trial.controls)
                except ValueError:
                    continue
                if self.hotkeys.apply(controls):
                    self.config.v2_profile = asdict(trial)
                    self.config._v2_migration_source = {'v2_profile': asdict(trial)}
                    self.bridge.config = deepcopy(self.config)
                    # Bootstrap persists this provisional binding on a worker,
                    # only after the actual core and metadata have started.
                    self.config._needs_profile_persist = True
                    self.bridge.config = deepcopy(self.config)
                    return True
        return False

    def start(self):
        old = deepcopy(self.config)
        ok = super().start()
        if not ok:
            self.config = old
            self.bridge.config = deepcopy(old)
            self.hotkeys.unregister()
            self.hotkeys = self._create_hotkey_manager(old)
        self._refresh_overview_profile()
        if ok:
            self.overlay.start()
            self.bridge.request_history(10)
        if ok and self.settings_page.active:
            self.settings_page.lease.ensure_open()
        return ok

    def _profile_transaction_step(self, operation, payload, reply):
        if reply.done():
            return
        try:
            if self._shutting_down and operation == 'profile_prepare':
                raise SettingsError('core_unavailable')
            if operation == 'microphone_test':
                if self._shutting_down:
                    raise SettingsError('core_unavailable')
                payload(reply)
            elif operation == 'profile_prepare':
                if self._profile_transaction is not None or self._pending_config is not None:
                    raise SettingsError('settings_busy')
                old = deepcopy(self.config)
                old_controls = self.hotkeys.config
                controls = ControlConfig(**payload.controls)
                if controls != old_controls and not self.hotkeys.apply(controls):
                    raise SettingsError('hotkey_registration_failed')
                token = uuid.uuid4().hex
                candidate = deepcopy(old)
                candidate.v2_profile = asdict(payload)
                candidate._v2_migration_source = {'v2_profile': asdict(payload)}
                candidate.server.url = v2_endpoint(old.server.url)
                self._profile_transaction = (token, old_controls if controls != old_controls else None, old)
                reply.set_result((token, candidate, old))
            elif operation == 'server_prepare':
                # AP-04A: confirmed switch; endpoint and admitted profile only,
                # no hotkey change. Same commit/rollback token as a profile.
                if self._shutting_down:
                    raise SettingsError('core_unavailable')
                if self._profile_transaction is not None or self._pending_config is not None:
                    raise SettingsError('settings_busy')
                server, profile = payload
                old = deepcopy(self.config)
                candidate = deepcopy(old)
                candidate.server = deepcopy(server)
                candidate.v2_profile = asdict(profile)
                candidate._v2_migration_source = {'v2_profile': asdict(profile)}
                token = uuid.uuid4().hex
                self._profile_transaction = (token, None, old)
                reply.set_result((token, candidate, old))
            elif operation == 'profile_commit':
                token, candidate = payload
                if self._profile_transaction is None or self._profile_transaction[0] != token:
                    raise SettingsError('profile_transaction_changed')
                self.config = deepcopy(candidate)
                self._profile_transaction = None
                if not self._shutting_down:
                    self._refresh_overview_profile()
                    if self._overlay_edits or self._quit_after_overlay_save:
                        self._overlay_apply_timer.start()
                reply.set_result(True)
            elif operation == 'profile_rollback':
                if self._profile_transaction is not None and self._profile_transaction[0] == payload:
                    _, controls, old = self._profile_transaction
                    if controls is not None and not self.hotkeys.apply(controls):
                        self.last_apply_error = 'Die bisherigen Hotkeys konnten nicht wiederhergestellt werden.'
                    self.config = old
                    self._profile_transaction = None
                    if not self._shutting_down:
                        self._refresh_overview_profile()
                        if self._overlay_edits or self._quit_after_overlay_save:
                            self._overlay_apply_timer.start()
                reply.set_result(True)
            else:
                raise SettingsError('invalid_ui_transaction')
        except Exception as error:
            reply.set_exception(error)

    def show_settings(self):
        if not self._shutting_down:
            self.main_window.open_page(MainPage.SETTINGS)

    def apply_settings_candidate(self, candidate, policies):
        """Schedule a local transaction and report its final result on the Qt thread."""
        return self._apply_settings(candidate, policies)

    def _apply_settings(self, candidate, policies):
        if self._shutting_down:
            self.last_apply_error = "Der Client wird beendet."
            return False
        if self._pending_config is not None or self._profile_transaction is not None:
            self.last_apply_error = 'Eine Änderung wird noch angewendet.'
            return False
        self.last_apply_error = ''
        old = self.config
        try:
            candidate.v2_overlay.validate()
        except ValueError as error:
            self.last_apply_error = str(error)
            return False
        if candidate.led.enabled and (candidate.led != old.led
                                     or mapping_led_changed(old.feedback_mappings, candidate.feedback_mappings)):
            try:
                if old.led.enabled and candidate.led.effect_paths == old.led.effect_paths:
                    self.led_feedback.verify_targets(candidate.feedback_mappings.led_targets())
                else:
                    from lefx.config_widget import LefxCatalogueAdapter
                    with LefxCatalogueAdapter.installed(extra_sources=candidate.led.effect_paths) as catalogue:
                        for target in candidate.feedback_mappings.led_targets():
                            catalogue.resolve(target)
            except Exception:
                self.last_apply_error = "Mindestens ein LED-Effekt ist im gewählten Katalog nicht verfügbar."
                return False
        correlation_id = f'settings:{uuid.uuid4().hex[:12]}'
        self._settings_apply_correlation = correlation_id
        self._observe.audit('client.settings.apply_started',
            details={'policies': sorted(policy.value for policy in policies)},
            correlation_id=correlation_id)
        self._pending_config = deepcopy(candidate)
        vars(self._pending_config).pop("_settings_transaction", None)
        self._pending_old_config = deepcopy(self.config)
        if not self.bridge.apply_runtime_config(
                candidate, settings_correlation_id=correlation_id, done=self._complete_settings_apply):
            self._pending_config = self._pending_old_config = None
            self._complete_settings_observation(False, 'core_unavailable')
            return False
        return True

    def _complete_settings_apply(self, result):
        candidate = self._pending_config
        if candidate is None:
            return
        success = isinstance(result, CommandResult) and result.success
        status = str(getattr(result, 'status', 'outcome_unknown'))
        overlay_write = bool(self._overlay_write)
        deferred = overlay_write and status == 'server_switch_in_progress'
        if success:
            old = self.config
            self.config = deepcopy(candidate)
            self.bridge.config = deepcopy(candidate)
            if not self._shutting_down:
                if not overlay_write and candidate.v2_overlay != old.v2_overlay:
                    self.overlay.apply_config(self._effective_overlay_config())
                if candidate.feedback != old.feedback:
                    self.sound_feedback.apply_config(candidate.feedback)
                if candidate.led != old.led or mapping_led_changed(old.feedback_mappings, candidate.feedback_mappings):
                    if not self._replace_led_feedback(candidate, old.led):
                        status = 'applied_led_restart_failed'
        self._pending_config = self._pending_old_config = None
        if deferred:
            self._overlay_write.clear()
        elif overlay_write:
            self._complete_overlay_write(success)
        self._complete_settings_observation(success, status)
        self.settings_apply_completed.emit(success, deepcopy(self.config) if success else None, status)
        if (not self._shutting_down and (self._overlay_edits or self._quit_after_overlay_save)
                and (not deferred or self._server_commands_completed != self._overlay_write_at)):
            self._overlay_apply_timer.start()

    def reconnect_server(self):
        self.bridge.reconnect_server()

    def set_microphone_muted(self, muted):
        super().set_microphone_muted(muted)
        self.overlay.set_muted(muted)

    def _on_device_mute_changed(self, muted):
        if not self._shutting_down:
            super()._on_device_mute_changed(muted)
            self.overlay.set_muted(self._muted)

    def _on_fatal_error(self, _message):
        if not self._shutting_down:
            self.overlay.show_core_failure("Client-Kern ausgefallen")
            self.tray.set_fatal_icon()
            self.tray.status_action.setText("Client-Kern ausgefallen")
            self.tray.toggle_action.setEnabled(False)
            self.tray.tray.setToolTip("Voice STT Client – Client-Kern ausgefallen")

    def clear_diagnostics_history(self):
        manager = self._observability_manager
        if manager is None:
            self.diagnostics_history_cleared.emit(False, "Keine Diagnosequelle verfügbar.")
            return False

        def done(result):
            if type(result) is int:
                self.diagnostics_history_cleared.emit(True, f"{result} Diagnoseeinträge gelöscht.")
                if self.log_page is not None and self.log_page.isVisible():
                    self.log_page.reload()
            elif getattr(result, "status", None) == "diagnostics_timeout":
                self.diagnostics_history_cleared.emit(False, "Zeitüberschreitung beim Löschen der Diagnosehistorie. "
                                                               "Der Ausgang ist unklar.")
            else:
                self.diagnostics_history_cleared.emit(False, "Löschen der Diagnosehistorie konnte nicht bestätigt werden.")

        return self.bridge.clear_diagnostics(manager.clear_history, done=done)

    def _on_command_completed(self, name, result):
        if self._shutting_down:
            return
        if name in ('switch_server', 'reconnect_server'):
            self._server_commands_completed += 1
            if self._overlay_edits or self._quit_after_overlay_save:
                self._overlay_apply_timer.start()
        if name == 'apply_runtime_config':
            return  # The direct callback owns the matching transaction.
        if isinstance(result, CommandResult) and result.status == 'apply_choice_required':
            self.show_settings()
            self.settings_page.navigate_to("action.reconnect_server")
        super()._on_command_completed(name, result)

    def _on_history_received(self, entries):
        if not self._shutting_down:
            # Settings has its own history request. The tray and overlay share
            # the recent ten entries, including after delete/clear.
            super()._on_history_received(tuple(entries)[:10])

    def _replace_led_feedback(self, candidate, old_led_config):
        restarted = super()._replace_led_feedback(candidate, old_led_config)
        if hasattr(self, 'output'):
            self.output.led = self.led_feedback
        return restarted

    def request_quit(self):
        if self._asking_to_quit:
            return                              # the question is already open
        self._asking_to_quit = True
        try:
            confirmed = confirm_quit(self.main_window if self.main_window.isVisible() else None,
                                     lambda: self.bridge.unsaved_desired_setting(LANGUAGE_KEY))
        finally:
            self._asking_to_quit = False
        if confirmed and self.settings_page.request_close():
            # The main window hides instead of closing. Qt aborts quit() for such
            # a window whenever another visible window comes after it.
            self.main_window.hide(force=True)
            self._quit_after_overlay_save = True
            self._flush_overlay_edits()

    def shutdown(self):
        if self._shutting_down:
            return
        # Quitting is under way: a flush that calls quit() again would re-enter
        # this method through aboutToQuit until the stack is exhausted.
        self._quit_after_overlay_save = False
        self._flush_overlay_edits()
        self._shutting_down = True
        self._observe.system('client.app.stopping', details={'started': bool(self._started)})
        self._report_lifecycle_stopping()
        self.output.close()
        self._overlay_apply_timer.stop()
        self.overlay.dispose()
        self.tray.dispose_v2_icon()
        self.main_window.hide(force=True)
        if self.log_controller is not None:
            self.log_controller.shutdown()
        self.settings_page.shutdown()
        self.settings_host.shutdown()
        if not self.bridge.stop(timeout=10):
            logging.getLogger('ui').warning('V2 core did not stop within 10 seconds.')
        # Stop accepts commit/rollback replies on Qt; unregister afterwards so
        # a finishing transaction cannot resurrect native keys during teardown.
        self.hotkeys.unregister()
        self.tray.hide()
        if not self.led_feedback.shutdown():
            logging.getLogger('ui').warning('LED worker did not stop within its configured timeout.')
        if self._pending_config is not None:
            self._complete_settings_apply(CommandResult(False, 'outcome_unknown'))
        self.instance_guard.release()
        self._started = False
