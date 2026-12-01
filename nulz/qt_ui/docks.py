"""Channel catalog dock and DockRegistry-backed extensible dock host."""

from __future__ import annotations

from PySide6.QtCore import QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QDrag, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import ChannelCatalog, ChannelSpec
from tools.can_dashboard.extensions import DockRegistry, default_dock_registry
from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens

CHANNEL_MIME_TYPE = "application/x-vq-channel-key"


class _DraggableChannelTree(QTreeWidget):
    """QTreeWidget that starts a QDrag carrying ``CHANNEL_MIME_TYPE`` for channel rows."""

    channel_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setDragEnabled(True)
        self.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self._press_pos: QPoint | None = None
        self.itemDoubleClicked.connect(self._on_double_click)

    def _on_double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(key, str) and key:
            self.channel_activated.emit(key)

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

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        head_bar = QWidget(self)
        head_bar.setObjectName("WidgetHead")
        head_bar.setFixedHeight(23)
        header = QHBoxLayout(head_bar)
        header.setContentsMargins(9, 0, 4, 0)
        header.setSpacing(6)
        title = QLabel("Channels")
        title.setStyleSheet("font-weight: 600; font-size: 12px;")
        header.addWidget(title)
        header.addStretch(1)

        self.close_btn = QPushButton()
        self.close_btn.setObjectName("DockCloseBtn")
        self.close_btn.setFixedSize(20, 18)
        self.close_btn.setToolTip("Hide Channel Catalog (Ctrl+K)")
        self.close_btn.clicked.connect(self.close_requested.emit)
        header.addWidget(self.close_btn)
        layout.addWidget(head_bar)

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
        inner.addWidget(self.tree, 1)

        actions = QVBoxLayout()
        actions.setSpacing(4)
        self.virtuals_btn = QPushButton("fx Virtual Parameters...")
        self.virtuals_btn.setToolTip("Create and edit virtual (fx) parameters (Alt+V)")
        self.virtuals_btn.clicked.connect(self.virtuals_requested.emit)
        actions.addWidget(self.virtuals_btn)

        self.dyn_page_btn = QPushButton("ECU Dynamic Page...")
        self.dyn_page_btn.setToolTip("Switch active SH7059 dynamic page (Alt+P)")
        self.dyn_page_btn.clicked.connect(self.dynamic_page_requested.emit)
        actions.addWidget(self.dyn_page_btn)
        inner.addLayout(actions)
        layout.addLayout(inner, 1)

        self.set_theme(DARK_THEME)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.close_btn.setIcon(render_icon("close", theme.soft, 13))
        self.dyn_page_btn.setIcon(render_icon("dynPage", theme.cyan, 14))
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
        if self._catalog is None:
            return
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

        def _add_group(title: str, specs: list[ChannelSpec], expanded: bool = False) -> None:
            if not specs:
                return
            parent = QTreeWidgetItem([f"{title} ({len(specs)})"])
            parent.setFlags(Qt.ItemFlag.ItemIsEnabled)
            for spec in specs:
                suffix = f"  [{spec.alias}]" if spec.alias else ""
                unit = f" · {spec.unit}" if spec.unit else ""
                child = QTreeWidgetItem([f"{spec.label}{unit}{suffix}"])
                child.setData(0, Qt.ItemDataRole.UserRole, spec.key)
                child.setToolTip(
                    0,
                    f"{spec.label}\nKey: {spec.key} | Alias: {spec.alias}"
                    + (f"\n{spec.description}" if spec.description else ""),
                )
                parent.addChild(child)
            self.tree.addTopLevelItem(parent)
            parent.setExpanded(expanded or bool(needle))

        _add_group("Virtual (fx)", virtual_specs, expanded=True)
        for page_label, (is_active, specs) in sorted(dynamic_by_page.items()):
            badge = "ACTIVE" if is_active else "INACTIVE"
            _add_group(f"Dynamic · {page_label} [{badge}]", specs, expanded=is_active)
        for group_name, specs in groups.items():
            _add_group(group_name, specs, expanded=(group_name in {"Engine", "Fuel", "Airflow"}))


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

    def dock_widths(self) -> dict[str, int]:
        return dict(self._widths)

    def _apply_sizes(self) -> None:
        total = max(self.width(), 960)
        sizes: list[int] = []
        used = 0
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
                sizes.append(w)
                used += w
        center_w = max(320, total - used)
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
