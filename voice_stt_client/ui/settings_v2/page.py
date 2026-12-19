"""Productive settings page: composition of catalog, adapters and DSW view.

Lifecycle (one ``SettingsSession`` per page):

* ``activate()``   first call starts the session and opens the settings
  lease; later calls resume polling and refresh device lists. Drafts survive.
* ``deactivate()`` stops polling only; drafts and running requests stay.
* ``shutdown()``   ends everything: coordinator (queued jobs certainly not
  executed, a running one unclear), lease (invalidated), session (late
  replies dropped). Call ``request_close()`` first to ask about drafts.

The page needs exactly one ``SettingsHostPort``; it never touches
MainWindow, OverviewPage, LogPage or the composition root. "Logs anzeigen"
is the signal ``logs_requested`` for the host's navigation.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from PySide6.QtCore import QUrl, Signal
from PySide6.QtWidgets import QMessageBox, QVBoxLayout, QWidget

from dynamic_settings_widget import (
    ActionResult, ContextChanged, SecretValue, SettingsPanel, SettingsSession, StatusChanged, default_registry,
)
from dynamic_settings_widget.ui.builders import InfoElement
from dynamic_settings_widget.widgets import SliderSpinBox

from voice_stt_client.core.feedback_mapping import SoundCueId
from voice_stt_client.core.feedback_sound_editing import (
    CUE_CONFIG_FIELDS, FeedbackSoundDraft, SoundPathError, feedback_event_catalog, resolve_sound_value,
)
from voice_stt_client.core.settings_integration.host_port import SettingsHostPort
from voice_stt_client.core.settings_metadata import get_config_value

from ..connection_presentation import connection_indicator
from .adapters import (
    ADMIN_SCOPE, SAVED_KEY, AdminAdapter, AppActionsAdapter, ConnectionAdapter, FeedbackAdapter, LocalAdapter,
    ProfileAdapter,
)
from .apply_status import ReconnectApplyStatus
from .catalog import SettingsCatalog, load_settings_catalog, register_types
from .decisions import DialogDecisionProvider
from .editors import ClientHotkeyEditor, EventSoundsEditor, HistoryElement, LefxRulesEditor, confirm_box
from .lease import SettingsLease
from .qt_support import GuiDispatcher, make_coordinator

ADMIN_AREA = "admin.protected"
SESSION_TIMEOUT = 140.0       # > SettingsUISession.wait_timeout + reconnect
COORDINATOR_TIMEOUT = 150.0
HISTORY_LIMIT = 500


class _ConnectionStatusElement(InfoElement):
    def render(self, view):
        indicator = connection_indicator(view)
        text = " · ".join(filter(None, (indicator.title, indicator.detail)))
        style = {"neutral": "plain", "warning": "warning", "error": "error", "success": "success"}[indicator.tone]
        self.widget.set_text(f"{self.element.label}: {text}", style)


class _HistoryServices:
    def __init__(self, page: "SettingsPage"):
        self._page = page
        self.history_entries = None
        self.history_listeners: list[Callable] = []
        self._reading = self._reload_pending = False

    def refresh_history(self) -> bool:
        if self._reading:
            self._reload_pending = True
            return True
        self._reading = True
        if not self._page.host.request_history(HISTORY_LIMIT, self._received):
            self._reading = False
            return False
        return True

    def _received(self, entries) -> None:
        self._reading = False
        if entries is not None:
            self.history_entries = list(entries)
        for listener in self.history_listeners:
            listener(entries)
        if self._reload_pending:
            self._reload_pending = False
            self.refresh_history()

    def reinsert(self, entry_id: str, done: Callable) -> bool:
        return self._page.host.reinsert_history_entry(entry_id, done)

    def delete(self, entry_id: str, done: Callable) -> bool:
        def completed(ok):
            done(ok)
            if ok:
                self.refresh_history()

        return self._page.host.delete_history_entry(entry_id, completed)

    def confirm(self, text: str) -> bool:
        return self._page.confirm(text)


class SettingsPage(QWidget):
    logs_requested = Signal()
    dirty_changed = Signal(bool)
    closed = Signal()
    connection_status_changed = Signal(object)

    def __init__(self, host: SettingsHostPort, parent: QWidget | None = None, *,
                 decision_provider: Optional[Callable] = None,
                 configurator_factory: Optional[Callable[[QWidget], Any]] = None,
                 confirm: Optional[Callable[[str], bool]] = None):
        super().__init__(parent)
        self.setObjectName("SettingsPage")
        self.host = host
        self._confirm = confirm
        self._started = self._active = self._shut_down = False
        self._runtime_context = None
        self._runtime_view = None
        self._view_context = None
        self._lefx_catalogue = None
        self._custom_configurator = configurator_factory
        self._sound_effect = None
        self.dispatcher = GuiDispatcher(self)
        self.coordinator = make_coordinator(self.dispatcher, timeout=COORDINATOR_TIMEOUT)
        self.decisions = decision_provider or DialogDecisionProvider(self)
        self.lease = SettingsLease(host, self.coordinator, self)
        self.history = _HistoryServices(self)

        registry = register_types(default_registry(), widget_factory=self._make_widget,
                                  element_factory=self._make_element)
        self.registry = registry
        self.catalog: SettingsCatalog = load_settings_catalog(registry)
        bindings = self.catalog.bindings["entries"]
        expected_session = {e["key"][len("session."):]: e["datatype"] for e in bindings.values()
                            if e.get("adapter") == "profile" and e.get("key", "").startswith("session.")}
        expected_admin = {e["key"]: e["datatype"] for e in bindings.values()
                          if e.get("adapter") == "admin" and e.get("source", {}).get("kind") == "admin"}
        local_types = {e["key"]: self.catalog.catalog["entries"][entry_id]["datatype"]
                       for entry_id, e in bindings.items() if e.get("adapter") == "local"}

        local_optional = frozenset(e["key"] for entry_id, e in bindings.items() if e.get("adapter") == "local"
                                   and self.catalog.catalog["entries"][entry_id].get("optional"))
        self.local = LocalAdapter(self.coordinator, host, local_types, optional=local_optional,
                                  on_config_applied=self._config_applied)
        self.feedback = FeedbackAdapter(self.coordinator, host, on_config_applied=self._config_applied)
        self.connection = ConnectionAdapter(self.coordinator, host, decide=self._decide, on_switched=self._switched)
        self.profile = ProfileAdapter(self.coordinator, self.lease, expected=expected_session, decide=self._decide,
                                      hotkey_suggestion=host.hotkey_suggestion)
        self.admin = AdminAdapter(self.coordinator, self.lease, expected=expected_admin, confirm=self.confirm)
        self.app = AppActionsAdapter(self.coordinator, host, self.lease,
                                     on_history_changed=self.history.refresh_history)
        self.adapters = (self.local, self.feedback, self.connection, self.profile, self.admin, self.app)

        config = host.current_config()
        for adapter in (self.local, self.feedback, self.connection):
            adapter.refresh(config, emit=False)
        self._inject_sound_options(config)

        self.session = SettingsSession(self.catalog.tree, self.adapters, operation_timeout=SESSION_TIMEOUT,
                                       parent=self)
        self.session.register_action("show_logs", self._show_logs)
        self.session.register_action("open_sounds_folder", self._open_sounds_folder)
        self.session.register_action("admin_use_saved_key", self._use_saved_key)
        self.session.state_changed.connect(lambda _id: self._emit_dirty())

        self.lease.view_changed.connect(self._on_view)
        self.lease.availability_changed.connect(self._lease_availability)
        self.lease.lease_lost.connect(self._lease_lost)
        self.lease.inspect_timer.timeout.connect(self._refresh_config)

        self.panel = SettingsPanel(self.session, registry, self, diagnostics=self.catalog.loaded.diagnostics)
        self.panel.ok_button.hide()
        self.panel.cancel_button.setText("Entwürfe verwerfen")
        self.panel.reload_button.clicked.disconnect()
        self.panel.reload_button.clicked.connect(self.reload)
        self.panel.view.confirm = self.confirm  # type: ignore[method-assign]
        # After the panel: its own message handlers run first.
        self.apply_status = ReconnectApplyStatus(self.panel, self.session, self.lease, self)
        self.profile.on_apply_sending = self.apply_status.begin
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.panel)
        self._dirty = False

    # ------------------------------------------------------------------ lifecycle
    def activate(self) -> None:
        if self._shut_down:
            return
        if not self._started:
            self._started = True
            self.session.start()
        else:
            self._refresh_config()
        self._active = True
        self.lease.start_polling()
        self.lease.ensure_open()
        self.host.request_audio_devices(self.local.set_audio_devices)
        self.history.refresh_history()

    def deactivate(self) -> None:
        self._active = False
        self.lease.stop_polling()
        self._stop_previews()

    def suspend(self) -> None:
        """End the window's lease, keeping the page reusable."""
        self.apply_status.discard()
        self.deactivate()
        self.coordinator.discard_queued()
        cancel = getattr(self.decisions, "cancel", None)
        if callable(cancel):
            cancel()
        self.lease.suspend()

    def apply_runtime_view(self, view) -> None:
        previous = self._runtime_view
        if previous and (view.generation < previous.generation or
                view.publication and previous.publication and view.publication <= previous.publication):
            return
        self._runtime_view = view
        self.connection_status_changed.emit(view)
        self.runtime_context_changed(view.endpoint, view.generation, view.session_id)

    def runtime_context_changed(self, endpoint, generation, session_id) -> None:
        context = (endpoint, generation, session_id)
        if context == self._runtime_context:
            return
        old, self._runtime_context = self._runtime_context, context
        self.connection.runtime_context_changed(context)
        if old is not None and self._started:
            if old[0] != endpoint:
                self.apply_status.server_changed()
                self._discard_server_drafts()
            self._stop_previews()
            self.lease.context_changed(generation, session_id)
        if self._active:
            self.lease.ensure_open()

    def _stop_previews(self) -> None:
        from dynamic_settings_widget.standalone.sound_selection_widget import SoundSelectionWidget
        from lefx.config_widget.preview import PreviewPanel

        if self._sound_effect is not None:
            self._sound_effect.stop()
        for editor in self.findChildren(SoundSelectionWidget):
            editor.stop()
        for preview in self.findChildren(PreviewPanel):
            preview.stop()

    @property
    def active(self) -> bool:
        return self._active

    def is_dirty(self) -> bool:
        return self._started and self.session.dirty if not self._shut_down else False

    def request_close(self) -> bool:
        """True if the page may close: no drafts, or drafts discarded on confirmation."""
        if self._shut_down or not self.session.dirty:
            return True
        names = ", ".join(element.title for element in self.session.drafts()[:5])
        if not self.confirm(f"Nicht übernommene Entwürfe verwerfen?\n\n{names}"):
            return False
        self.session.discard_all()
        return True

    def shutdown(self) -> None:
        if self._shut_down:
            return
        self._shut_down = True
        self.apply_status.discard()
        self.deactivate()
        cancel = getattr(self.decisions, "cancel", None)
        if callable(cancel):
            cancel()
        self.coordinator.close()
        self.lease.close()
        self.session.close()
        self.dispatcher.close()
        if self._lefx_catalogue is not None:
            try:
                self._lefx_catalogue.close()
            except Exception:  # noqa: BLE001
                pass
            self._lefx_catalogue = None
        self.closed.emit()

    def reload(self) -> None:
        if self._shut_down:
            return
        self._refresh_config()
        if self.lease.available:
            self.lease.request("load", name="page.reload")
        else:
            self.lease.ensure_open()

    def apply(self):
        return self.panel.apply()

    def navigate_to(self, element_id: str) -> bool:
        return self.panel.view.navigate_to(element_id)

    def confirm(self, text: str) -> bool:
        if self._confirm is not None:
            return self._confirm(text)
        return confirm_box(self, text)

    # ------------------------------------------------------------------ events
    def _emit_dirty(self) -> None:
        dirty = self.session.dirty
        if dirty != self._dirty:
            self._dirty = dirty
            self.dirty_changed.emit(dirty)

    def _on_view(self, view) -> None:
        context = (view.origin, view.context.generation, view.context.session_id)
        if self._view_context is not None and context != self._view_context:
            if self._view_context[0] != view.origin:
                self._discard_server_drafts()
            self._invalidate_server_context("Serververbindung geändert")
        self._view_context = context
        self.profile.take_view(view)
        self.admin.take_view(view)

    def _discard_server_drafts(self) -> None:
        for element in self.session.drafts():
            if element.bind.adapter in {"admin", "profile"}:
                self.session.discard(element.id)

    def _invalidate_server_context(self, reason: str) -> None:
        self.admin.context_changed()
        self.profile.context_changed()
        for adapter in (self.profile, self.admin):
            adapter.emit(ContextChanged(reason))

    def _lease_availability(self, available: bool, reason: str) -> None:
        from voice_stt_client.core.settings_integration.outcomes import message
        text = message(reason or "lease_unavailable")
        if not available and self._view_context is not None:
            self._view_context = None
            self._invalidate_server_context(text)
        for adapter in (self.profile, self.admin):
            adapter.emit(StatusChanged("online" if available else "offline", "" if available else text))
            if not available and adapter.view() is None:
                keys = [*self.catalog.keys(adapter.name), *adapter.STATUS_REPORT_KEYS]
                adapter.publish([adapter.make_report(key, available=False, message_text=text) for key in keys])

    def _lease_lost(self, _code: str) -> None:
        """The core ended the lease (e.g. server switched elsewhere): one fresh lease."""
        if self._shut_down:
            return
        self.apply_status.server_changed()
        self._refresh_config()
        if self._active:
            self.lease.ensure_open()

    def _refresh_config(self) -> None:
        if self._shut_down:
            return
        config = self.host.current_config()
        for adapter in (self.local, self.feedback, self.connection):
            adapter.refresh(config)

    def _config_applied(self, config) -> None:
        for adapter in (self.local, self.feedback, self.connection):
            adapter.refresh(config)

    def _switched(self, result) -> None:
        self.apply_status.server_changed()
        self._discard_server_drafts()
        self._refresh_config()
        # The settings lease is bound to the old origin: open a fresh one.
        if self._active:
            self.lease.ensure_open()

    def _decide(self, context, callback) -> None:
        self.decisions(context, callback)

    def _show_logs(self, _params) -> ActionResult:
        self.logs_requested.emit()
        return ActionResult(True, "Logansicht angefordert.")

    def _open_sounds_folder(self, _params) -> ActionResult:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        from voice_stt_client.core.feedback_sound_editing import user_sound_root
        folder = user_sound_root()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            return ActionResult(False, f"Soundordner nicht verfügbar: {folder}")
        opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        return ActionResult(bool(opened), f"Soundordner: {folder}" if opened
                            else f"Soundordner konnte nicht geöffnet werden: {folder}")

    def _use_saved_key(self, _params) -> ActionResult:
        started = self.session.authenticate(ADMIN_AREA, {"key": SecretValue(SAVED_KEY)})
        return ActionResult(started, "Gespeicherter Key wird geladen und geprüft …" if started
                            else "Prüfung derzeit nicht möglich.")

    def admin_granted(self) -> bool:
        return self.session.permission_granted("admin", ADMIN_SCOPE)

    # ------------------------------------------------------------------ editors
    def _make_widget(self, name: str, context):
        if name == "client_hotkey":
            return ClientHotkeyEditor()
        if name == "server_slider_spin":
            # Constraints arrive through the server adapter after connection.
            # The public DSW bridge hides its slider until both bounds are known.
            return SliderSpinBox(integer=context.element.datatype == "int")
        if name == "event_sounds":
            return EventSoundsEditor(preview=self.preview_cue)
        if name == "lefx_rules":
            return LefxRulesEditor(configurator_factory=self._custom_configurator or self._lefx_configurator)
        raise KeyError(name)

    def _make_element(self, name: str, context):
        if name == "history_table":
            return HistoryElement(context, self.history)
        if name == "connection_status":
            widget = _ConnectionStatusElement(context)
            self.connection_status_changed.connect(widget.render)
            widget.render(self._runtime_view)
            return widget
        raise KeyError(name)

    def _lefx_configurator(self, parent):
        from lefx.config_widget import EventSpec, HostCapabilities, LedFeedbackConfigurator, LefxCatalogueAdapter, PreviewSession
        if self._lefx_catalogue is None:
            self._lefx_catalogue = LefxCatalogueAdapter.installed()
        catalogue = self._lefx_catalogue
        events = [EventSpec(info.event_id, info.label, info.group) for info in feedback_event_catalog()]
        return LedFeedbackConfigurator(events, catalogue, parent, rules={}, capabilities=HostCapabilities.voice_stt(),
                                       preview_factory=lambda: PreviewSession(catalogue.registry),
                                       show_actions=False, show_back=False, show_status=True)

    def _inject_sound_options(self, config) -> None:
        """AP-04B widget options (absolute resource root) for the cue selectors."""
        options = FeedbackSoundDraft.from_app_config(config).widget_options()
        options.pop("allow_none", None)
        if options.get("env_variable") is None:
            options.pop("env_variable", None)
        options["additional_paths"] = list(options.get("additional_paths", ()))
        options["extensions"] = list(options.get("extensions", ()))
        for cue in SoundCueId:
            element = self.catalog.tree.by_id.get(f"feedback.cue.{cue.value}")
            if element is not None:
                element.options.update(options)

    def preview_cue(self, cue: str, volume: float) -> str:
        """Preview the selected cue, including a file still in the draft."""
        try:
            from dynamic_settings_widget import UNSET
            cue_id = SoundCueId(cue)
            element = self.session.element(f"feedback.cue.{cue_id.value}")
            stored = self.session.state(element).display
            if stored is UNSET:
                stored = get_config_value(self.host.current_config(), "feedback." + CUE_CONFIG_FIELDS[cue_id])
            if not stored:
                return "Für diesen Cue ist keine Datei gesetzt."
            path = Path(resolve_sound_value(stored))
        except (KeyError, ValueError, SoundPathError):
            return "Sounddatei nicht auflösbar."
        if not path.is_file():
            return "Sounddatei nicht gefunden."
        try:
            from PySide6.QtMultimedia import QSoundEffect
        except ImportError:
            return "Vorhören nicht verfügbar (QtMultimedia fehlt)."
        if self._sound_effect is None:
            self._sound_effect = QSoundEffect(self)
        self._sound_effect.setSource(QUrl.fromLocalFile(str(path)))
        self._sound_effect.setVolume(max(0.0, min(1.0, volume)))
        self._sound_effect.play()
        return f"Vorhören: {path.name}"

    def closeEvent(self, event) -> None:  # embedded: host decides; standalone window: ask
        if self.request_close():
            self.shutdown()
            event.accept()
        else:
            event.ignore()


def message_box(parent, text: str) -> None:
    QMessageBox.information(parent, "Einstellungen", text)
