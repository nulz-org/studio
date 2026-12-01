"""Flat underlined workspace tab bar with drag-reorder, double-click rename, and dock toggles."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMenu,
    QPushButton,
    QToolButton,
    QWidget,
)

from tools.can_dashboard.workspace import TabSpec


class WorkspaceTabBar(QFrame):
    """Flat underlined tab strip (signal-nav) with right-hand dock toggle buttons."""

    tab_selected = Signal(str)
    tab_reordered = Signal(str, int)
    new_tab_requested = Signal()
    rename_tab_requested = Signal(str)
    duplicate_tab_requested = Signal(str)
    delete_tab_requested = Signal(str)
    add_widget_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("WorkspaceTabBar")
        self.setFixedHeight(28)
        self._tabs: tuple[TabSpec, ...] = ()
        self._active_id: str | None = None
        self._buttons: dict[str, QPushButton] = {}
        self._drag_tab_id: str | None = None
        self._drag_start: QPoint | None = None

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 0, 10, 0)
        self._layout.setSpacing(6)

        self._tabs_box = QHBoxLayout()
        self._tabs_box.setContentsMargins(0, 0, 0, 0)
        self._tabs_box.setSpacing(2)
        self._layout.addLayout(self._tabs_box)

        self.new_tab_btn = QToolButton(self)
        self.new_tab_btn.setObjectName("NewTabBtn")
        self.new_tab_btn.setText("+")
        self.new_tab_btn.setFixedSize(26, 24)
        self.new_tab_btn.setToolTip("New tab (Alt+T)")
        self.new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        self._layout.addWidget(self.new_tab_btn)

        self._layout.addStretch(1)

        self._tools_box = QHBoxLayout()
        self._tools_box.setContentsMargins(0, 0, 0, 0)
        self._tools_box.setSpacing(6)
        self._layout.addLayout(self._tools_box)

    def add_tool_button(self, widget: QWidget, *, prepend: bool = False) -> None:
        """Mount a right-aligned workspace tool button (e.g. ROM, Channels)."""
        if prepend:
            self._tools_box.insertWidget(0, widget)
        else:
            self._tools_box.addWidget(widget)

    def set_tabs(self, tabs: tuple[TabSpec, ...], active_tab_id: str | None) -> None:
        self._tabs = tabs
        self._active_id = active_tab_id
        while self._tabs_box.count():
            item = self._tabs_box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._buttons.clear()

        for tab in tabs:
            # Escape '&' so Qt does not render it as an Alt mnemonic underline.
            btn = QPushButton(tab.name.replace("&", "&&"), self)
            btn.setObjectName("TabBtn")
            btn.setProperty("active", "true" if tab.id == active_tab_id else "false")
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.setToolTip("Click to switch, double-click to rename, drag to reorder")
            btn.clicked.connect(lambda _checked=False, tid=tab.id: self.tab_selected.emit(tid))
            btn.customContextMenuRequested.connect(
                lambda pos, tid=tab.id, b=btn: self._show_tab_menu(tid, b.mapToGlobal(pos))
            )
            btn.installEventFilter(self)
            btn.setProperty("tab_id", tab.id)
            self._tabs_box.addWidget(btn)
            self._buttons[tab.id] = btn

    def eventFilter(self, obj, event) -> bool:
        tab_id = obj.property("tab_id") if isinstance(obj, QPushButton) else None
        if isinstance(tab_id, str):
            etype = event.type()
            if etype == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._drag_tab_id = None
                self._drag_start = None
                self.rename_tab_requested.emit(tab_id)
                return True
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_tab_id = tab_id
                self._drag_start = event.globalPosition().toPoint()
            elif etype == QEvent.Type.MouseMove and self._drag_tab_id == tab_id and self._drag_start is not None:
                delta = event.globalPosition().toPoint() - self._drag_start
                if abs(delta.x()) > 24:
                    local_x = self.mapFromGlobal(event.globalPosition().toPoint()).x()
                    target_idx = 0
                    for idx, t in enumerate(self._tabs):
                        b = self._buttons.get(t.id)
                        if b is not None and local_x > b.x() + b.width() / 2:
                            target_idx = idx
                    cur_idx = next((i for i, t in enumerate(self._tabs) if t.id == tab_id), -1)
                    if cur_idx >= 0 and target_idx != cur_idx:
                        self._drag_start = event.globalPosition().toPoint()
                        self.tab_reordered.emit(tab_id, target_idx)
            elif etype == QEvent.Type.MouseButtonRelease:
                self._drag_tab_id = None
                self._drag_start = None
        return super().eventFilter(obj, event)

    def _show_tab_menu(self, tab_id: str, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("Rename Tab...", lambda: self.rename_tab_requested.emit(tab_id))
        menu.addAction("Duplicate Tab", lambda: self.duplicate_tab_requested.emit(tab_id))
        menu.addAction("Add Widget...", self.add_widget_requested.emit)
        menu.addSeparator()
        menu.addAction("Delete Tab", lambda: self.delete_tab_requested.emit(tab_id))
        menu.exec(global_pos)
