"""Channel catalog dock and DockRegistry-backed extensible dock host."""

from __future__ import annotations

import math

from PySide6.QtCore import QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QSplitterHandle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import ChannelCatalog, ChannelSpec
from tools.can_dashboard.extensions import DockRegistry, default_dock_registry
from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px

CHANNEL_MIME_TYPE = "application/x-vq-channel-key"
PAGE_HEADER_ROLE = Qt.ItemDataRole.UserRole + 1


class _DraggableChannelTree(QTreeWidget):
    """QTreeWidget that starts a QDrag carrying ``CHANNEL_MIME_TYPE`` for channel rows."""

    channel_activated = Signal(str)
    page_header_clicked = Signal()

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
        self.itemClicked.connect(self._on_item_clicked)

    def _on_item_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if item.data(0, PAGE_HEADER_ROLE):
            self.page_header_clicked.emit()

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
                elif item.data(0, PAGE_HEADER_ROLE):
                    self.page_header_clicked.emit()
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
    dynamic_page_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChannelCatalogDock")
        self._theme: ThemeTokens = DARK_THEME
        self._catalog: ChannelCatalog | None = None
        self._active_page_id: int | None = 0
        self._channel_items: dict[str, tuple[QTreeWidgetItem, ChannelSpec]] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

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
        layout.addWidget(self._head_bar)

        inner = QVBoxLayout()
        inner.setContentsMargins(6, 6, 6, 6)
        inner.setSpacing(6)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search channels or aliases...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._rebuild_tree)
        inner.addWidget(self.search_input)

        self.tree = _DraggableChannelTree(self)
        self.tree.channel_activated.connect(self.channel_add_requested.emit)
        self.tree.page_header_clicked.connect(self.dynamic_page_requested.emit)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._open_channel_context_menu)
        inner.addWidget(self.tree, 1)

        actions = QVBoxLayout()
        actions.setSpacing(4)
        self.virtuals_btn = QPushButton("fx Virtual Parameters...")
        self.virtuals_btn.setToolTip("Create and edit virtual (fx) parameters (Alt+V)")
        self.virtuals_btn.clicked.connect(self.virtuals_requested.emit)
        actions.addWidget(self.virtuals_btn)

        self.dyn_page_btn = QPushButton("ECU Dynamic Watch...")
        self.dyn_page_btn.setToolTip("Configure on-the-fly ECU Dynamic Watch RAM slots (Alt+P)")
        self.dyn_page_btn.clicked.connect(self.dynamic_page_requested.emit)
        self.dyn_page_btn.hide()
        actions.addWidget(self.dyn_page_btn)
        inner.addLayout(actions)
        layout.addLayout(inner, 1)

        self.set_theme(DARK_THEME)

    def set_dynamic_watch_available(self, available: bool) -> None:
        self.dyn_page_btn.setVisible(bool(available))

    def _open_channel_context_menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(key, str) or not key:
            return
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        menu.addAction("Add to Active Tab", lambda k=key: self.channel_add_requested.emit(k))
        agent_plugin = getattr(self.window(), "agent_plugin", None)
        if agent_plugin is not None:
            def _attach_ch(k=key) -> None:
                from tools.can_dashboard.qt_ui.agent.element_picker import build_channel_attachment

                agent_plugin.attach_to_chat(build_channel_attachment(self.window(), k))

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
        self.dyn_page_btn.setIcon(render_icon("dynPage", theme.soft, scaled_px(14)))
        self._rebuild_tree()

    def set_catalog(
        self,
        catalog: ChannelCatalog | None,
        *,
        active_page_id: int | None = 0,
    ) -> None:
        self._catalog = catalog
        self._active_page_id = active_page_id
        self._rebuild_tree()

    def set_active_page(self, active_page_id: int | None) -> None:
        if active_page_id != self._active_page_id:
            self._active_page_id = active_page_id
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

    def _rebuild_tree(self) -> None:
        self.tree.clear()
        self._channel_items.clear()
        if self._catalog is None:
            return
        t = self._theme
        needle = self.search_input.text().strip().lower()
        groups: dict[str, list[ChannelSpec]] = {}
        virtual_specs: list[ChannelSpec] = []
        dynamic_by_page: dict[str, tuple[bool, list[ChannelSpec]]] = {}

        for spec in self._catalog:
            if not self._matches(spec, needle):
                continue
            if spec.is_virtual:
                virtual_specs.append(spec)
                continue
            if spec.dynamic_config_ids and spec.dynamic_config_ids != (0,):
                page_label = spec.dynamic_page_labels[0] if spec.dynamic_page_labels else "Dynamic"
                is_active = (
                    self._active_page_id is not None
                    and self._active_page_id in spec.dynamic_config_ids
                )
                entry = dynamic_by_page.setdefault(page_label, (is_active, []))
                dynamic_by_page[page_label] = (entry[0] or is_active, entry[1])
                entry[1].append(spec)
                continue
            groups.setdefault(spec.group, []).append(spec)

        def _add_group(
            title: str,
            specs: list[ChannelSpec],
            *,
            expanded: bool = False,
            is_page_group: bool = False,
        ) -> None:
            if not specs:
                return
            parent = QTreeWidgetItem([f"{title} ({len(specs)})", ""])
            parent.setFlags(Qt.ItemFlag.ItemIsEnabled)
            if is_page_group:
                parent.setData(0, PAGE_HEADER_ROLE, True)
                parent.setToolTip(0, "Click to switch active ECU Dynamic Page (Alt+P)")
                parent.setForeground(0, QColor(t.cyan if "[ON]" in title else t.amber))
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
            self.tree.addTopLevelItem(parent)
            parent.setExpanded(expanded or bool(needle))

        _add_group("Virtual (fx)", virtual_specs, expanded=True)
        for page_label, (is_active, specs) in sorted(dynamic_by_page.items()):
            badge = "ON" if is_active else "OFF"
            _add_group(
                f"Pg · {page_label} [{badge}]",
                specs,
                expanded=is_active,
                is_page_group=True,
            )
        for group_name, specs in groups.items():
            _add_group(group_name, specs, expanded=(group_name in {"Engine", "Fuel", "Airflow"}))

    def refresh_values(self, controller) -> None:
        """Update live value column for visible catalog rows without rebuilding the tree."""
        if controller.catalog is not self._catalog:
            self.set_catalog(controller.catalog, active_page_id=self._active_page_id)
        if not self._channel_items:
            return
        for key, (item, spec) in self._channel_items.items():
            inactive = (
                self._catalog.inactive_dynamic_page(key, self._active_page_id)
                if self._catalog is not None
                else None
            )
            if inactive:
                txt = "N/A"
            else:
                val = controller.metric_value(key)
                if val is None:
                    txt = "--"
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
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
                    txt = txt[:9] + "\u2026"
            if item.text(1) != txt:
                item.setText(1, txt)


class _DockSplitterHandle(QSplitterHandle):
    """Splitter handle supporting double-click width reset and Arrow/Shift+Arrow/Home keyboard resize."""

    def __init__(self, orientation: Qt.Orientation, parent: DockHost) -> None:
        super().__init__(orientation, parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("Drag to resize · Double-click or Home to reset · Left/Right arrows resize")

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            host = self.splitter()
            if isinstance(host, DockHost):
                host.reset_visible_dock_width()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        host = self.splitter()
        if not isinstance(host, DockHost):
            super().keyPressEvent(event)
            return
        key = event.key()
        if key == Qt.Key.Key_Home:
            host.reset_visible_dock_width()
            event.accept()
            return
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            step = 36 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 12
            delta = -step if key == Qt.Key.Key_Left else step
            if host.visible_dock_side() == "right":
                delta = -delta
            host.nudge_visible_dock_width(delta)
            event.accept()
            return
        super().keyPressEvent(event)


class DockHost(QSplitter):
    """Splitter hosting left/right DockRegistry side docks around a central workspace."""

    dock_width_changed = Signal(str, int)

    def __init__(
        self,
        center: QWidget,
        *,
        registry: DockRegistry | None = None,
        initial_widths: dict[str, int] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setChildrenCollapsible(False)
        self.setHandleWidth(4)
        self.registry = registry or default_dock_registry()
        self._widths: dict[str, int] = dict(initial_widths or {})
        self._dock_widgets: dict[str, QWidget] = {}
        self._center = center
        self._center.setMinimumWidth(240)
        self.addWidget(center)
        self.splitterMoved.connect(self._on_splitter_moved)

    def register_dock_widget(
        self,
        dock_id: str,
        widget: QWidget,
        *,
        visible: bool = False,
    ) -> None:
        spec = self.registry.get(dock_id)
        if spec is None:
            raise KeyError(f"dock {dock_id!r} is not registered in DockRegistry")
        widget.setMinimumWidth(spec.min_width)
        widget.setMaximumWidth(spec.max_width)
        width = self.registry.clamp_width(
            dock_id,
            self._widths.get(dock_id, spec.default_width),
        )
        self._widths[dock_id] = width
        self._dock_widgets[dock_id] = widget
        if spec.side == "left":
            self.insertWidget(0, widget)
        else:
            self.addWidget(widget)
        widget.setVisible(visible)
        self._apply_sizes()

    def dock_widget(self, dock_id: str) -> QWidget | None:
        return self._dock_widgets.get(dock_id)

    def unregister_dock_widget(self, dock_id: str) -> bool:
        widget = self._dock_widgets.pop(dock_id, None)
        if widget is None:
            return False
        self._widths.pop(dock_id, None)
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()
        self._apply_sizes()
        return True

    def is_dock_visible(self, dock_id: str) -> bool:
        widget = self._dock_widgets.get(dock_id)
        return widget is not None and not widget.isHidden()

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:
        widget = self._dock_widgets.get(dock_id)
        if widget is None:
            return False
        if visible:
            spec = self.registry.get(dock_id)
            if spec is not None:
                for other_id, other_widget in self._dock_widgets.items():
                    if other_id == dock_id:
                        continue
                    other_spec = self.registry.get(other_id)
                    if other_spec is not None and other_spec.side == spec.side:
                        other_widget.setVisible(False)
        widget.setVisible(visible)
        self._apply_sizes()
        return True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_sizes()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_sizes()

    def toggle_dock(self, dock_id: str) -> bool:
        now_visible = not self.is_dock_visible(dock_id)
        self.set_dock_visible(dock_id, now_visible)
        return now_visible

    def createHandle(self) -> QSplitterHandle:
        return _DockSplitterHandle(self.orientation(), self)

    def reset_visible_dock_width(self) -> None:
        for dock_id, widget in self._dock_widgets.items():
            if not widget.isHidden():
                spec = self.registry.get(dock_id)
                if spec is not None:
                    self._widths[dock_id] = spec.default_width
                    self._apply_sizes()
                    self.dock_width_changed.emit(dock_id, spec.default_width)
                return

    def visible_dock_side(self) -> str:
        for dock_id, widget in self._dock_widgets.items():
            if not widget.isHidden():
                spec = self.registry.get(dock_id)
                if spec is not None:
                    return spec.side
        return "left"

    def nudge_visible_dock_width(self, delta_px: int) -> None:
        for dock_id, widget in self._dock_widgets.items():
            if not widget.isHidden():
                spec = self.registry.get(dock_id)
                cur = self._widths.get(dock_id, spec.default_width if spec else 244)
                clamped = self.registry.clamp_width(dock_id, cur + delta_px)
                if clamped != cur:
                    self._widths[dock_id] = clamped
                    self._apply_sizes()
                    self.dock_width_changed.emit(dock_id, clamped)
                return

    def dock_widths(self) -> dict[str, int]:
        return dict(self._widths)

    def _apply_sizes(self) -> None:
        total = self.width() if self.width() > 0 else 960
        sizes: list[int] = []
        used = 0
        min_center = 260
        for idx in range(self.count()):
            widget = self.widget(idx)
            if widget is self._center:
                sizes.append(-1)
                continue
            dock_id = self._id_for_widget(widget)
            if widget.isHidden() or dock_id is None:
                sizes.append(0)
            else:
                w = self.registry.clamp_width(
                    dock_id, self._widths.get(dock_id, 280)
                )
                max_avail = max(widget.minimumWidth(), total - used - min_center)
                w = min(w, max_avail)
                sizes.append(w)
                used += w
        center_w = max(min_center, total - used)
        self.setSizes([center_w if s < 0 else s for s in sizes])

    def _id_for_widget(self, widget: QWidget) -> str | None:
        for dock_id, item in self._dock_widgets.items():
            if item is widget:
                return dock_id
        return None

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self.sizes()
        for idx, size in enumerate(sizes):
            widget = self.widget(idx)
            dock_id = self._id_for_widget(widget)
            if dock_id is None or widget.isHidden() or size <= 0:
                continue
            clamped = self.registry.clamp_width(dock_id, size)
            if clamped != self._widths.get(dock_id):
                self._widths[dock_id] = clamped
                self.dock_width_changed.emit(dock_id, clamped)
