"""Flat underlined workspace tab bar with visual drag-reorder, double-click rename, and dock toggles."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMenu,
    QPushButton,
    QToolButton,
    QWidget,
)

from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from tools.can_dashboard.workspace import TabSpec


class _TabDropOverlay(QWidget):
    """Mouse-transparent overlay painting the vertical insertion bar during tab drag-reorder."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._color: QColor = QColor(DARK_THEME.cyan)
        self._insert_x: int | None = None
        self.hide()

    def set_color(self, color: QColor) -> None:
        self._color = color
        if self.isVisible():
            self.update()

    def set_insert_x(self, x: int | None) -> None:
        self._insert_x = x
        if x is None:
            self.hide()
        else:
            parent = self.parentWidget()
            if parent is not None:
                self.setGeometry(parent.rect())
            self.show()
            self.raise_()
            self.update()

    def paintEvent(self, _event) -> None:
        if self._insert_x is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        x = max(2, min(self.width() - 3, self._insert_x))
        h = self.height()
        painter.setPen(QPen(self._color, 2.0))
        painter.drawLine(x, 3, x, h - 3)
        painter.setBrush(self._color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(x - 3, 2, 6, 3)
        painter.drawRect(x - 3, h - 5, 6, 3)
        painter.end()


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
        self.setFixedHeight(scaled_px(30))
        self._theme: ThemeTokens = DARK_THEME
        self._tabs: tuple[TabSpec, ...] = ()
        self._active_id: str | None = None
        self._buttons: dict[str, QPushButton] = {}
        self._drag_tab_id: str | None = None
        self._drag_start: QPoint | None = None
        self._dragging: bool = False
        self._insert_index: int | None = None

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 0, 10, 0)
        self._layout.setSpacing(6)

        self._tabs_box = QHBoxLayout()
        self._tabs_box.setContentsMargins(0, 0, 0, 0)
        self._tabs_box.setSpacing(2)
        self._layout.addLayout(self._tabs_box)

        self.new_tab_btn = QToolButton(self)
        self.new_tab_btn.setObjectName("NewTabBtn")
        self.new_tab_btn.setFixedSize(24, 24)
        self.new_tab_btn.setIconSize(QSize(13, 13))
        self.new_tab_btn.setIcon(render_icon("plus", DARK_THEME.soft, 13))
        self.new_tab_btn.setToolTip("New tab (Alt+T)")
        self.new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        self._layout.addWidget(self.new_tab_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._layout.addStretch(1)

        self._tools_box = QHBoxLayout()
        self._tools_box.setContentsMargins(0, 0, 0, 0)
        self._tools_box.setSpacing(6)
        self._layout.addLayout(self._tools_box)

        self._drop_overlay = _TabDropOverlay(self)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        bar_h = scaled_px(30)
        self.setFixedHeight(bar_h)
        btn_s = scaled_px(24)
        ico_s = scaled_px(13)
        self.new_tab_btn.setFixedSize(btn_s, btn_s)
        self.new_tab_btn.setIconSize(QSize(ico_s, ico_s))
        self._drop_overlay.set_color(QColor(theme.cyan))
        self.new_tab_btn.setIcon(render_icon("plus", theme.soft, ico_s))
        tab_h = max(22, bar_h - 1)
        for btn in self._buttons.values():
            btn.setFixedHeight(tab_h)

    def add_tool_button(self, widget: QWidget, *, prepend: bool = False) -> None:
        """Mount a right-aligned workspace tool button (e.g. ROM, Channels)."""
        if prepend:
            self._tools_box.insertWidget(0, widget)
        else:
            self._tools_box.addWidget(widget)

    def set_tabs(self, tabs: tuple[TabSpec, ...], active_tab_id: str | None) -> None:
        self._cancel_drag()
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
            btn.setFixedHeight(max(22, scaled_px(30) - 1))
            btn.setProperty("active", "true" if tab.id == active_tab_id else "false")
            btn.setProperty("dragging", "false")
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.setToolTip("Click to switch, double-click to rename, drag to reorder")
            btn.clicked.connect(lambda _checked=False, tid=tab.id: self._on_tab_clicked(tid))
            btn.customContextMenuRequested.connect(
                lambda pos, tid=tab.id, b=btn: self._show_tab_menu(tid, b.mapToGlobal(pos))
            )
            btn.installEventFilter(self)
            btn.setProperty("tab_id", tab.id)
            self._tabs_box.addWidget(btn)
            self._buttons[tab.id] = btn

    def _on_tab_clicked(self, tab_id: str) -> None:
        if self._dragging:
            return
        self.tab_selected.emit(tab_id)

    def _set_btn_dragging(self, tab_id: str | None, active: bool) -> None:
        if tab_id is None:
            return
        btn = self._buttons.get(tab_id)
        if btn is not None:
            btn.setProperty("dragging", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _cancel_drag(self) -> None:
        if self._drag_tab_id is not None:
            self._set_btn_dragging(self._drag_tab_id, False)
        self._drag_tab_id = None
        self._drag_start = None
        self._dragging = False
        self._insert_index = None
        self._drop_overlay.set_insert_x(None)

    def _compute_insert_slot(self, local_x: int) -> tuple[int, int]:
        """Return ``(insert_index, indicator_x)`` in ``0..len(self._tabs)``."""
        if not self._tabs:
            return 0, 10
        ordered = [self._buttons[t.id] for t in self._tabs if t.id in self._buttons]
        if not ordered:
            return 0, 10
        for idx, btn in enumerate(ordered):
            mid = btn.x() + btn.width() // 2
            if local_x < mid:
                return idx, btn.x() - 1
        last = ordered[-1]
        return len(ordered), last.x() + last.width() + 1

    def eventFilter(self, obj, event) -> bool:
        tab_id = obj.property("tab_id") if isinstance(obj, QPushButton) else None
        if isinstance(tab_id, str):
            etype = event.type()
            if etype == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._cancel_drag()
                self.rename_tab_requested.emit(tab_id)
                return True
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_tab_id = tab_id
                self._drag_start = event.globalPosition().toPoint()
                self._dragging = False
                self._insert_index = None
            elif etype == QEvent.Type.MouseMove and self._drag_tab_id == tab_id and self._drag_start is not None:
                delta = event.globalPosition().toPoint() - self._drag_start
                if not self._dragging and abs(delta.x()) >= 6:
                    self._dragging = True
                    self._set_btn_dragging(tab_id, True)
                if self._dragging:
                    local_x = self.mapFromGlobal(event.globalPosition().toPoint()).x()
                    ins_idx, ins_x = self._compute_insert_slot(local_x)
                    self._insert_index = ins_idx
                    self._drop_overlay.set_insert_x(ins_x)
                    return True
            elif etype == QEvent.Type.MouseButtonRelease and self._drag_tab_id == tab_id:
                was_dragging = self._dragging
                ins_idx = self._insert_index
                self._cancel_drag()
                if was_dragging and ins_idx is not None:
                    cur_idx = next((i for i, t in enumerate(self._tabs) if t.id == tab_id), -1)
                    if cur_idx >= 0:
                        target_idx = ins_idx - 1 if ins_idx > cur_idx else ins_idx
                        target_idx = max(0, min(len(self._tabs) - 1, target_idx))
                        if target_idx != cur_idx:
                            self.tab_reordered.emit(tab_id, target_idx)
                    return True
        return super().eventFilter(obj, event)

    def _show_tab_menu(self, tab_id: str, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("Rename Tab...", lambda: self.rename_tab_requested.emit(tab_id))
        menu.addAction("Duplicate Tab", lambda: self.duplicate_tab_requested.emit(tab_id))
        menu.addAction("Add Widget...", self.add_widget_requested.emit)
        menu.addSeparator()
        menu.addAction("Delete Tab", lambda: self.delete_tab_requested.emit(tab_id))
        menu.exec(global_pos)
