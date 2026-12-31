"""Native QTabBar-backed workspace tab strip with drag-reorder, scroll, and right HUD/tools."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QHBoxLayout,
    QMenu,
    QSizePolicy,
    QTabBar,
    QToolButton,
    QWidget,
)

from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.workspace import TabSpec


class WorkspaceTabBar(QWidget):
    """Native QTabBar strip with '+' button directly beside tabs and right-aligned HUD/tools."""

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
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, on=True)
        self.setMinimumWidth(240)
        self._theme: ThemeTokens = DARK_THEME
        self._tabs: tuple[TabSpec, ...] = ()
        self._active_id: str | None = None

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(6, 2, 6, 0)
        self._layout.setSpacing(4)

        self.qtabbar = QTabBar(self)
        self.qtabbar.setObjectName("WorkspaceQTabBar")
        self.qtabbar.setDocumentMode(True)
        self.qtabbar.setDrawBase(False)
        self.qtabbar.setExpanding(False)
        self.qtabbar.setMovable(True)
        self.qtabbar.setUsesScrollButtons(True)
        self.qtabbar.setElideMode(Qt.TextElideMode.ElideNone)
        self.qtabbar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.qtabbar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.qtabbar.currentChanged.connect(self._on_current_changed)
        self.qtabbar.tabMoved.connect(self._on_tab_moved)
        self.qtabbar.tabBarDoubleClicked.connect(self._on_tab_double_clicked)
        self.qtabbar.customContextMenuRequested.connect(self._on_context_menu)
        self._layout.addWidget(self.qtabbar, 0, Qt.AlignmentFlag.AlignBottom)

        self.new_tab_btn = QToolButton(self)
        self.new_tab_btn.setObjectName("NewTabBtn")
        self.new_tab_btn.setAutoRaise(True)
        self.new_tab_btn.setFixedSize(scaled_px(24), scaled_px(24))
        self.new_tab_btn.setIconSize(QSize(scaled_px(13), scaled_px(13)))
        self.new_tab_btn.setIcon(render_icon("plus", DARK_THEME.soft, scaled_px(13)))
        self.new_tab_btn.setToolTip("New tab (Ctrl+T)")
        self.new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        self._layout.addWidget(self.new_tab_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        # Stretch keeps '+' beside the last tab and pushes HUD + tool buttons to the right edge.
        self._layout.addStretch(1)

        self._hud_box = QHBoxLayout()
        self._hud_box.setContentsMargins(0, 0, 0, 0)
        self._hud_box.setSpacing(4)
        self._layout.addLayout(self._hud_box)

        self._tools_box = QHBoxLayout()
        self._tools_box.setContentsMargins(4, 0, 0, 0)
        self._tools_box.setSpacing(6)
        self._layout.addLayout(self._tools_box)
        set_ui_ids(
            (
                (self, "tabs.bar"),
                (self.qtabbar, "tabs.qtabbar"),
                (self.new_tab_btn, "tabs.new_btn"),
            )
        )

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(240, max(scaled_px(30), base.height()))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        # Clear stale QMacStyle palette masks so Fusion inherits the active QPalette cleanly.
        self.qtabbar.setPalette(QPalette())
        btn_s = scaled_px(24)
        ico_s = scaled_px(13)
        self.new_tab_btn.setFixedSize(btn_s, btn_s)
        self.new_tab_btn.setIconSize(QSize(ico_s, ico_s))
        self.new_tab_btn.setIcon(render_icon("plus", theme.soft, ico_s))
        self._sync_tab_text_colors()
        self.qtabbar.updateGeometry()
        self.updateGeometry()

    def _sync_tab_text_colors(self) -> None:
        active_color = QColor(self._theme.text)
        inactive_color = QColor(self._theme.muted)
        cur = self.qtabbar.currentIndex()
        for idx in range(self.qtabbar.count()):
            color = active_color if idx == cur else inactive_color
            if self.qtabbar.tabTextColor(idx) != color:
                self.qtabbar.setTabTextColor(idx, color)

    def add_hud_widget(self, widget: QWidget) -> None:
        """Mount a compact HUD widget (e.g. FPS pill) before the right tool buttons."""
        self._hud_box.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def add_tool_button(self, widget: QWidget, *, prepend: bool = False) -> None:
        """Mount a right-aligned workspace tool button."""
        if prepend:
            self._tools_box.insertWidget(0, widget)
        else:
            self._tools_box.addWidget(widget)

    def remove_tool_button(self, widget: QWidget) -> None:
        """Remove a right-aligned workspace tool button."""
        self._tools_box.removeWidget(widget)
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()
        self._layout.invalidate()
        self._layout.activate()

    @staticmethod
    def _tab_label(name: str) -> str:
        # Escape '&' so Qt does not render it as an Alt mnemonic underline.
        return name.replace("&", "&&")

    @staticmethod
    def _tab_tooltip(name: str) -> str:
        return f"{name} - Click to switch, double-click to rename, drag to reorder"

    def _find_tab_index(self, tab_id: str, *, start: int = 0) -> int:
        for idx in range(start, self.qtabbar.count()):
            if self._tab_id_at(idx) == tab_id:
                return idx
        return -1

    def _can_reconcile_incrementally(self, tabs: tuple[TabSpec, ...]) -> bool:
        new_ids = [tab.id for tab in tabs]
        if not all(new_ids) or len(set(new_ids)) != len(new_ids):
            return False
        old_ids = [self._tab_id_at(idx) for idx in range(self.qtabbar.count())]
        return all(tid is not None for tid in old_ids) and len(set(old_ids)) == len(old_ids)

    def _rebuild_tabs(self, tabs: tuple[TabSpec, ...]) -> None:
        while self.qtabbar.count() > 0:
            self.qtabbar.removeTab(0)
        for idx, tab in enumerate(tabs):
            self.qtabbar.addTab(self._tab_label(tab.name))
            self.qtabbar.setTabData(idx, tab.id)
            self.qtabbar.setTabToolTip(idx, self._tab_tooltip(tab.name))

    def _visible_tab_limit_x(self) -> int:
        scroll_buttons = [
            btn
            for btn in self.qtabbar.findChildren(QToolButton)
            if btn.isVisible() and btn.width() > 0
        ]
        if scroll_buttons:
            return min(btn.geometry().left() for btn in scroll_buttons)
        return self.qtabbar.width()

    def _ensure_tab_visible(self, index: int) -> None:
        if not self.qtabbar.isVisible() or self.qtabbar.count() <= 1:
            return
        limit_x = self._visible_tab_limit_x()
        if limit_x <= 0 or not (0 <= index < self.qtabbar.count()):
            return
        rect = self.qtabbar.tabRect(index)
        if rect.left() >= 0 and rect.right() < limit_x:
            return
        neighbor = index - 1 if index > 0 else 1
        self.qtabbar.setCurrentIndex(neighbor)
        self.qtabbar.setCurrentIndex(index)

    def _reconcile_tabs(self, tabs: tuple[TabSpec, ...]) -> tuple[bool, bool]:
        """Incrementally align ``QTabBar`` items with ``tabs``; return ``(layout_dirty, moved)``."""
        layout_dirty = False
        moved_any = False
        new_id_set = {tab.id for tab in tabs}
        for idx in range(self.qtabbar.count() - 1, -1, -1):
            if self._tab_id_at(idx) not in new_id_set:
                self.qtabbar.removeTab(idx)
                layout_dirty = True

        for target_idx, tab in enumerate(tabs):
            label = self._tab_label(tab.name)
            tooltip = self._tab_tooltip(tab.name)
            existing_idx = self._find_tab_index(tab.id, start=target_idx)
            if existing_idx < 0:
                self.qtabbar.insertTab(target_idx, label)
                self.qtabbar.setTabData(target_idx, tab.id)
                self.qtabbar.setTabToolTip(target_idx, tooltip)
                layout_dirty = True
                continue
            if existing_idx != target_idx:
                self.qtabbar.moveTab(existing_idx, target_idx)
                moved_any = True
            if self.qtabbar.tabText(target_idx) != label:
                self.qtabbar.setTabText(target_idx, label)
                layout_dirty = True
            if self.qtabbar.tabToolTip(target_idx) != tooltip:
                self.qtabbar.setTabToolTip(target_idx, tooltip)
        return layout_dirty, moved_any

    def set_tabs(self, tabs: tuple[TabSpec, ...], active_tab_id: str | None) -> None:
        self._tabs = tuple(tabs)
        active_idx = next(
            (idx for idx, tab in enumerate(self._tabs) if tab.id == active_tab_id),
            -1,
        )
        if active_idx < 0 and self._tabs:
            active_idx = 0
        next_active_id = self._tabs[active_idx].id if active_idx >= 0 else None
        prev_active_idx = self._find_tab_index(next_active_id) if next_active_id is not None else -1
        self._active_id = next_active_id

        with QSignalBlocker(self.qtabbar):
            if self._can_reconcile_incrementally(self._tabs):
                layout_dirty, moved_any = self._reconcile_tabs(self._tabs)
            else:
                self._rebuild_tabs(self._tabs)
                layout_dirty = True
                moved_any = False
            if active_idx >= 0:
                if self.qtabbar.currentIndex() != active_idx:
                    self.qtabbar.setCurrentIndex(active_idx)
                elif moved_any and prev_active_idx >= 0 and active_idx != prev_active_idx:
                    self._ensure_tab_visible(active_idx)
        self._sync_tab_text_colors()
        if layout_dirty:
            self.qtabbar.updateGeometry()
            self._layout.invalidate()
            self._layout.activate()

    def tab_rect_in_bar(self, tab_id: str) -> tuple[int, int] | None:
        """Return ``(left, right)`` x-coords in ``WorkspaceTabBar`` coordinates for ``tab_id``."""
        for idx in range(self.qtabbar.count()):
            if self.qtabbar.tabData(idx) == tab_id:
                rect = self.qtabbar.tabRect(idx)
                top_left = self.qtabbar.mapTo(self, rect.topLeft())
                return top_left.x(), top_left.x() + rect.width()
        return None

    def _tab_id_at(self, index: int) -> str | None:
        if 0 <= index < self.qtabbar.count():
            data = self.qtabbar.tabData(index)
            if isinstance(data, str) and data:
                return data
        return None

    def _on_current_changed(self, index: int) -> None:
        self._sync_tab_text_colors()
        tab_id = self._tab_id_at(index)
        if tab_id is not None and tab_id != self._active_id:
            self._active_id = tab_id
            self.tab_selected.emit(tab_id)

    def _on_tab_moved(self, from_index: int, to_index: int) -> None:
        self._sync_tab_text_colors()
        tab_id = self._tab_id_at(to_index)
        if tab_id is None:
            return
        if 0 <= from_index < len(self._tabs) and 0 <= to_index < len(self._tabs):
            reordered = list(self._tabs)
            item = reordered.pop(from_index)
            reordered.insert(to_index, item)
            self._tabs = tuple(reordered)
        self.tab_reordered.emit(tab_id, to_index)

    def _on_tab_double_clicked(self, index: int) -> None:
        tab_id = self._tab_id_at(index)
        if tab_id is not None:
            self.rename_tab_requested.emit(tab_id)

    def _on_context_menu(self, pos: QPoint) -> None:
        index = self.qtabbar.tabAt(pos)
        tab_id = self._tab_id_at(index)
        if tab_id is not None:
            self._show_tab_menu(tab_id, self.qtabbar.mapToGlobal(pos))

    def _show_tab_menu(self, tab_id: str, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("Rename Tab...", lambda: self.rename_tab_requested.emit(tab_id))
        menu.addAction("Duplicate Tab", lambda: self.duplicate_tab_requested.emit(tab_id))
        menu.addAction("Add Widget...", self.add_widget_requested.emit)
        menu.addSeparator()
        menu.addAction("Delete Tab", lambda: self.delete_tab_requested.emit(tab_id))
        menu.exec(global_pos)
