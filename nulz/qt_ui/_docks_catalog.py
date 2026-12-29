"""Searchable channel catalog dock with drag-to-canvas channel rows."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from PySide6.QtCore import QMimeData, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QDrag, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.channels import ChannelCatalog, ChannelSpec
    from nulz.controller import DashboardController

_GROUP_TITLE_ROLE = Qt.ItemDataRole.UserRole + 1
CHANNEL_MIME_TYPE = "application/x-nulz-channel-key"
_SEARCH_DEBOUNCE_MS = 120


def _format_catalog_value(val: object, spec: ChannelSpec) -> str:
    if val is None:
        return "--"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if not math.isfinite(val):
            txt = "--"
        elif spec.hexadecimal:
            txt = f"0x{int(val):02X}"
        elif spec.digits <= 0:
            txt = f"{val:.0f}"
        else:
            txt = f"{val:.{spec.digits}f}"
        if spec.unit:
            txt = f"{txt} {spec.unit}"
    else:
        txt = str(val)
    if len(txt) > 10:
        return txt[:9] + "\u2026"
    return txt


class _DraggableChannelTree(QTreeWidget):
    """QTreeWidget that starts a QDrag carrying ``CHANNEL_MIME_TYPE`` for channel rows."""

    channel_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setColumnCount(2)
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setDragEnabled(True)
        self.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        hdr = self.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(1, 68)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._press_pos: QPoint | None = None
        self.itemDoubleClicked.connect(self._on_double_click)

    def _on_double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(key, str) and key:
            self.channel_activated.emit(key)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            item = self.currentItem()
            if item is not None:
                key = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(key, str) and key:
                    self.channel_activated.emit(key)
                elif item.childCount() > 0:
                    item.setExpanded(not item.isExpanded())
                event.accept()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._press_pos is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
            and (event.position().toPoint() - self._press_pos).manhattanLength() >= 6
        ):
            item = self.currentItem()
            if item is not None:
                key = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(key, str) and key:
                    drag = QDrag(self)
                    mime = QMimeData()
                    mime.setData(CHANNEL_MIME_TYPE, key.encode("utf-8"))
                    mime.setText(key)
                    drag.setMimeData(mime)
                    drag.exec(Qt.DropAction.CopyAction)
                    self._press_pos = None
                    return
        super().mouseMoveEvent(event)


class ChannelCatalogDock(QFrame):
    """Searchable channel catalog dock grouped by Virtual (fx), Dynamic pages, and ECU groups."""

    channel_add_requested = Signal(str)
    virtuals_requested = Signal()
    poll_params_requested = Signal()
    dynamic_watch_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChannelCatalogDock")
        self._theme: ThemeTokens = DARK_THEME
        self._catalog: ChannelCatalog | None = None
        self._last_controller: DashboardController | None = None
        self._channel_items: dict[str, tuple[QTreeWidgetItem, ChannelSpec]] = {}
        self._group_rows: list[
            tuple[QTreeWidgetItem, list[tuple[str, QTreeWidgetItem, ChannelSpec]]]
        ] = []
        self._rebuilding_tree = False
        self._expanded_groups: set[str] = {
            "Virtual (fx)",
            "Dynamic Watch",
            "Engine",
            "Fuel",
            "Airflow",
        }
        self._had_dynamic_watch_group = False
        self._last_needle = ""
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(_SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._rebuild_tree)
        self._deferred_refresh_timer = QTimer(self)
        self._deferred_refresh_timer.setSingleShot(True)
        self._deferred_refresh_timer.setInterval(0)
        self._deferred_refresh_timer.timeout.connect(self._run_deferred_refresh)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_header_bar())

        inner = QVBoxLayout()
        inner.setContentsMargins(6, 6, 6, 6)
        inner.setSpacing(6)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search channels or aliases...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._schedule_search_rebuild)
        self.search_input.returnPressed.connect(self._rebuild_tree)
        inner.addWidget(self.search_input)

        self.tree = _DraggableChannelTree(self)
        self.tree.channel_activated.connect(self.channel_add_requested.emit)
        self.tree.itemExpanded.connect(self._on_group_expanded)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._open_channel_context_menu)
        inner.addWidget(self.tree, 1)

        inner.addLayout(self._build_action_buttons())
        layout.addLayout(inner, 1)
        set_ui_ids(
            (
                (self, "dock.channels"),
                (self.search_input, "dock.channels.search"),
                (self.tree, "dock.channels.tree"),
                (self.poll_params_btn, "dock.channels.poll_params_btn"),
                (self.dynamic_watch_btn, "dock.channels.dynamic_watch_btn"),
                (self.virtuals_btn, "dock.channels.virtuals_btn"),
                (self.close_btn, "dock.channels.close_btn"),
            )
        )

        self.set_theme(DARK_THEME)

    def _build_header_bar(self) -> QWidget:
        self._head_bar = QWidget(self)
        self._head_bar.setObjectName("WidgetHead")
        self._head_bar.setFixedHeight(scaled_px(24))
        header = QHBoxLayout(self._head_bar)
        header.setContentsMargins(9, 0, 4, 0)
        header.setSpacing(6)
        self._title_lbl = QLabel("Channels")
        self._title_lbl.setStyleSheet(f"font-weight: 600; font-size: {scaled_px(12)}px;")
        header.addWidget(self._title_lbl)
        header.addStretch(1)

        self.close_btn = QPushButton()
        self.close_btn.setObjectName("DockCloseBtn")
        self.close_btn.setFixedSize(scaled_px(20), scaled_px(18))
        self.close_btn.setToolTip("Hide Channel Catalog (Ctrl+K)")
        self.close_btn.clicked.connect(self.close_requested.emit)
        header.addWidget(self.close_btn)
        # Hidden when hosted inside DockHost (which provides the side panel header).
        self._head_bar.hide()
        return self._head_bar

    def _build_action_buttons(self) -> QVBoxLayout:
        actions = QVBoxLayout()
        actions.setSpacing(4)
        self.poll_params_btn = QPushButton("Poll Parameters...")
        self.poll_params_btn.setToolTip(
            "Choose which ECU parameters to poll in the active diagnostic session"
        )
        self.poll_params_btn.clicked.connect(self.poll_params_requested.emit)
        self.poll_params_btn.hide()
        actions.addWidget(self.poll_params_btn)
        self.dynamic_watch_btn = QPushButton("Dynamic Watch...")
        self.dynamic_watch_btn.setToolTip("Configure live Dynamic Watch channels")
        self.dynamic_watch_btn.clicked.connect(self.dynamic_watch_requested.emit)
        self.dynamic_watch_btn.hide()
        actions.addWidget(self.dynamic_watch_btn)
        self.virtuals_btn = QPushButton("fx Virtual Parameters...")
        self.virtuals_btn.setToolTip("Create and edit virtual (fx) parameters (Alt+Shift+V)")
        self.virtuals_btn.clicked.connect(self.virtuals_requested.emit)
        actions.addWidget(self.virtuals_btn)
        return actions

    def set_dynamic_watch_summary(
        self,
        *,
        available: bool,
        active: bool = False,
        signal_count: int = 0,
        enabled: bool = True,
    ) -> None:
        """Show or hide the Dynamic Watch button when watch providers are registered."""
        if not available:
            self.dynamic_watch_btn.hide()
            return
        lbl = (
            f"Dynamic Watch ({signal_count} ch)..."
            if active and signal_count > 0
            else "Dynamic Watch..."
        )
        if self.dynamic_watch_btn.text() != lbl:
            self.dynamic_watch_btn.setText(lbl)
        self.dynamic_watch_btn.setEnabled(bool(enabled))
        self.dynamic_watch_btn.show()

    def set_protocol_poll_summary(
        self,
        *,
        active: bool,
        selected_count: int = 0,
        total_count: int = 0,
        enabled: bool = True,
    ) -> None:
        """Show or hide the Poll Parameters button in the Channels dock during protocol polling."""
        if not active:
            self.poll_params_btn.hide()
            return
        lbl = (
            f"Poll Parameters ({selected_count} / {total_count})..."
            if total_count > 0
            else "Poll Parameters..."
        )
        if self.poll_params_btn.text() != lbl:
            self.poll_params_btn.setText(lbl)
        self.poll_params_btn.setEnabled(bool(enabled))
        self.poll_params_btn.show()

    def _open_channel_context_menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(key, str) or not key:
            return

        menu = QMenu(self)
        menu.addAction("Add to Active Tab", lambda k=key: self.channel_add_requested.emit(k))
        win = self.window()
        agent_plugin = getattr(win, "agent_plugin", None)
        if agent_plugin is not None:

            def _attach_ch(k: str = key) -> None:
                from nulz.qt_ui.agent.element_picker import (  # noqa: PLC0415
                    build_channel_attachment,
                )

                agent_plugin.attach_to_chat(build_channel_attachment(win, k))

            menu.addSeparator()
            menu.addAction("Attach to AI Chat", _attach_ch)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._head_bar.setFixedHeight(scaled_px(24))
        self._title_lbl.setStyleSheet(f"font-weight: 600; font-size: {scaled_px(12)}px;")
        self.close_btn.setFixedSize(scaled_px(20), scaled_px(18))
        self.tree.setColumnWidth(1, scaled_px(70))
        self.close_btn.setIcon(render_icon("close", theme.soft, scaled_px(13)))
        self._rebuild_tree()

    def _schedule_search_rebuild(self, _text: str = "") -> None:
        self._search_timer.start()

    def set_catalog(self, catalog: ChannelCatalog | None) -> None:
        self._search_timer.stop()
        self._deferred_refresh_timer.stop()
        self._catalog = catalog
        self._rebuild_tree()

    def _matches(self, spec: ChannelSpec, needle: str) -> bool:
        if not needle:
            return True
        return (
            needle in spec.label.lower()
            or needle in spec.key.lower()
            or needle in spec.alias.lower()
            or needle in spec.group.lower()
        )

    def _capture_expanded_groups(self) -> None:
        if self._last_needle or self.tree.topLevelItemCount() == 0:
            return
        for idx in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(idx)
            if top is None:
                continue
            gname = top.data(0, _GROUP_TITLE_ROLE)
            if isinstance(gname, str) and gname:
                if top.isExpanded():
                    self._expanded_groups.add(gname)
                else:
                    self._expanded_groups.discard(gname)

    def _add_catalog_group(
        self,
        title: str,
        specs: list[ChannelSpec],
        *,
        expanded: bool,
        needle: str,
    ) -> None:
        if not specs:
            return
        t = self._theme
        parent = QTreeWidgetItem([f"{title} ({len(specs)})", ""])
        parent.setData(0, _GROUP_TITLE_ROLE, title)
        parent.setFlags(Qt.ItemFlag.ItemIsEnabled)
        rows: list[tuple[str, QTreeWidgetItem, ChannelSpec]] = []
        for spec in specs:
            child = QTreeWidgetItem([spec.label, ""])
            child.setData(0, Qt.ItemDataRole.UserRole, spec.key)
            child.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if spec.is_virtual:
                child.setIcon(0, render_icon("fx", t.cyan, 13))
                child.setForeground(0, QColor(t.cyan))
            child.setForeground(1, QColor(t.muted))
            child.setToolTip(
                0,
                f"{spec.label}\nKey: {spec.key} | Alias: {spec.alias}"
                + (f" | Unit: {spec.unit}" if spec.unit else "")
                + (f"\n{spec.description}" if spec.description else ""),
            )
            parent.addChild(child)
            self._channel_items[spec.key] = (child, spec)
            rows.append((spec.key, child, spec))
        self.tree.addTopLevelItem(parent)
        self._group_rows.append((parent, rows))
        parent.setExpanded(expanded or bool(needle))

    def _rebuild_tree(self, *, refresh_expanded: bool = True) -> None:
        self._search_timer.stop()
        self._rebuilding_tree = True
        try:
            self._capture_expanded_groups()
            self.tree.clear()
            self._channel_items.clear()
            self._group_rows.clear()
            if self._catalog is None:
                self._had_dynamic_watch_group = False
                self._last_needle = ""
                return
            needle = self.search_input.text().strip().lower()
            groups: dict[str, list[ChannelSpec]] = {}
            virtual_specs: list[ChannelSpec] = []
            for spec in self._catalog:
                if not self._matches(spec, needle):
                    continue
                if spec.is_virtual:
                    virtual_specs.append(spec)
                else:
                    groups.setdefault(spec.group, []).append(spec)
            has_watch_group = "Dynamic Watch" in groups
            if has_watch_group and not self._had_dynamic_watch_group:
                self._expanded_groups.add("Dynamic Watch")
            self._had_dynamic_watch_group = has_watch_group
            self._add_catalog_group(
                "Virtual (fx)",
                virtual_specs,
                expanded=("Virtual (fx)" in self._expanded_groups),
                needle=needle,
            )
            if "Dynamic Watch" in groups:
                self._add_catalog_group(
                    "Dynamic Watch",
                    groups.pop("Dynamic Watch"),
                    expanded=("Dynamic Watch" in self._expanded_groups),
                    needle=needle,
                )
            for group_name, specs in groups.items():
                self._add_catalog_group(
                    group_name,
                    specs,
                    expanded=(group_name in self._expanded_groups),
                    needle=needle,
                )
            self._last_needle = needle
        finally:
            self._rebuilding_tree = False
        if (
            refresh_expanded
            and self._last_controller is not None
            and self._last_controller.catalog is self._catalog
        ):
            self._refresh_expanded_groups(self._last_controller)

    @staticmethod
    def _refresh_rows(
        controller: DashboardController,
        rows: list[tuple[str, QTreeWidgetItem, ChannelSpec]],
    ) -> None:
        for key, item, spec in rows:
            txt = _format_catalog_value(controller.metric_value(key), spec)
            if item.text(1) != txt:
                item.setText(1, txt)

    def _refresh_expanded_groups(self, controller: DashboardController) -> None:
        for parent, rows in self._group_rows:
            if not parent.isExpanded():
                continue
            self._refresh_rows(controller, rows)

    def _run_deferred_refresh(self) -> None:
        if self._last_controller is not None:
            self.refresh_values(self._last_controller)

    def _on_group_expanded(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding_tree or self._last_controller is None:
            return
        if self._last_controller.catalog is not self._catalog:
            self._deferred_refresh_timer.start()
            return
        for parent, rows in self._group_rows:
            if parent is item:
                self._refresh_rows(self._last_controller, rows)
                return

    def refresh_values(self, controller: DashboardController) -> None:
        """Update live value column for expanded catalog rows without rebuilding the tree."""
        self._last_controller = controller
        self._deferred_refresh_timer.stop()
        if controller.catalog is not self._catalog:
            self._search_timer.stop()
            self._catalog = controller.catalog
            self._rebuild_tree(refresh_expanded=False)
        if not self._group_rows:
            return
        self._refresh_expanded_groups(controller)
