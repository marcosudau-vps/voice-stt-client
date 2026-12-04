"""Expose the actual tray QActions through the overlay's neutral menu API."""

from PySide6.QtCore import QEvent, QObject, QTimer
from voice_stt_client.ui.floating_overlay import MenuAction, MenuSeparator, MenuSubmenu


class OverlayTrayMenu(QObject):
    def __init__(self, tray, widget, parent):
        super().__init__(parent)
        self._root = tray.menu
        self._widget = widget
        self._actions = {}
        self._menus = set()
        self._refresh = QTimer(self, singleShot=True, interval=0)
        self._refresh.timeout.connect(self.refresh)
        widget.actionTriggered.connect(self.trigger)
        self.refresh()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.ActionAdded, QEvent.Type.ActionRemoved, QEvent.Type.ActionChanged):
            self._refresh.start()
        return False

    def refresh(self):
        if self._widget is None:
            return
        self._actions.clear()
        self._widget.set_menu(self._entries(self._root, enabled=True))

    def _entries(self, menu, *, enabled):
        if menu not in self._menus:
            self._menus.add(menu)
            menu.installEventFilter(self)
        entries = []
        for action in menu.actions():
            if not action.isVisible():
                continue
            available = enabled and action.isEnabled()
            if action.isSeparator():
                entries.append(MenuSeparator())
            elif (submenu := action.menu()) is not None:
                entries.append(MenuSubmenu(action.text(), self._entries(submenu, enabled=available), available))
            else:
                action_id = action.objectName()
                if available:
                    self._actions[action_id] = action
                entries.append(MenuAction(action_id, action.text(), available,
                                          action.isCheckable(), action.isChecked()))
        return tuple(entries)

    def trigger(self, action_id):
        # An already open menu may still display an entry whose live QAction
        # changed or disappeared. Resolve it again before dispatching.
        self.refresh()
        action = self._actions.get(action_id)
        if action is not None and action.isEnabled() and action.isVisible():
            action.trigger()

    def dispose(self):
        self._refresh.stop()
        for menu in self._menus:
            menu.removeEventFilter(self)
        self._menus.clear()
        self._actions.clear()
        self._widget = None
