"""Navigation and visibility lifecycle for the V2 application window."""
from enum import StrEnum
from typing import Callable

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QStackedWidget, QTabBar, QVBoxLayout, QWidget


class MainPage(StrEnum):
    OVERVIEW = "overview"
    SETTINGS = "settings"
    LOGS = "logs"


PAGE_LABELS = {
    MainPage.OVERVIEW: "Übersicht",
    MainPage.SETTINGS: "Einstellungen",
    MainPage.LOGS: "Logs",
}


class MainWindow(QWidget):
    page_changed = Signal(str)
    page_activated = Signal(str)
    page_deactivated = Signal(str)
    closed = Signal()
    hidden = Signal()

    def __init__(self, pages: dict[MainPage, QWidget], *, can_close: Callable[[], bool] | None = None):
        super().__init__()
        self._active_page = None
        self._can_close = can_close
        self.setWindowTitle("Voice STT Client")
        self.setMinimumSize(740, 540)
        self.resize(1030, 655)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        navigation = QHBoxLayout()
        navigation.setContentsMargins(20, 8, 18, 0)
        title = QLabel("Voice STT Client", self)
        font = title.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() + 2)
        title.setFont(font)
        navigation.addWidget(title)
        navigation.addSpacing(28)

        self._tabs = QTabBar(self)
        self._tabs.setAccessibleName("Hauptnavigation")
        self._tabs.setExpanding(False)
        self._tabs.setDocumentMode(True)
        self._tabs.setDrawBase(False)
        # Use identical font metrics in all states and reserve the complete tab bar.
        # This keeps Qt from scrolling the strip when the selected tab changes.
        self._tabs.setElideMode(Qt.TextElideMode.ElideNone)
        self._tabs.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self._tabs.setStyleSheet("""
            QTabBar::tab { padding: 8px 14px; border-bottom: 3px solid transparent; }
            QTabBar::tab:selected { border-bottom-color: palette(highlight); }
        """)
        navigation.addWidget(self._tabs)
        navigation.addStretch(1)
        layout.addLayout(navigation)
        self._navigation = navigation
        separator = QFrame(self)
        separator.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(separator)

        self._stack = QStackedWidget(self)
        self._pages = tuple(PAGE_LABELS)
        for page in self._pages:
            self._tabs.addTab(PAGE_LABELS[page])
            self._stack.addWidget(pages[page])
        self._tabs.currentChanged.connect(self._select)
        layout.addWidget(self._stack, 1)
        self._fit_navigation()

    def _fit_navigation(self) -> None:
        width = self._navigation.sizeHint().width()
        self.setMinimumWidth(max(740, width))

    @property
    def current_page(self) -> MainPage:
        return self._pages[self._tabs.currentIndex()]

    def navigate(self, page: MainPage) -> None:
        self._tabs.setCurrentIndex(self._pages.index(page))

    def open_page(self, page: MainPage = MainPage.OVERVIEW) -> None:
        self.navigate(page)
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _select(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        self._sync_activation()
        self.page_changed.emit(self.current_page)

    def _sync_activation(self, *, hidden: bool = False) -> None:
        page = self.current_page if self.isVisible() and not self.isMinimized() and not hidden else None
        if page == self._active_page:
            return
        previous, self._active_page = self._active_page, page
        if previous is not None:
            self.page_deactivated.emit(previous)
        if page is not None:
            self.page_activated.emit(page)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_activation()

    def hide(self, *, force: bool = False) -> None:
        if force or self._can_close is None or self._can_close():
            super().hide()

    def hideEvent(self, event) -> None:
        self._sync_activation(hidden=True)
        if not self.isMinimized():
            self.hidden.emit()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "_navigation"):
            self._fit_navigation()
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_activation()

    def closeEvent(self, event) -> None:
        event.ignore()
        self.hide()
        if not self.isVisible():
            self.closed.emit()
