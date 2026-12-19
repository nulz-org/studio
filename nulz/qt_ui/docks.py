"""Channel catalog dock and two-side workbench DockHost."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from functools import lru_cache
import json
import math
from typing import Callable

import PySide6QtAds as QtAds
from PySide6.QtCore import (
    QByteArray,
    QEvent,
    QFile,
    QMimeData,
    QObject,
    QPoint,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QContextMenuEvent,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QEnterEvent,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPixmap,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QToolButton,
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
DOCK_MIME_TYPE = "application/x-vq-dock-id"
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
        # Hidden when hosted inside DockHost (which provides the side panel header).
        self._head_bar.hide()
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


def _dock_palette(theme: ThemeTokens) -> dict[str, str]:
    """Return neutral monochrome surface and accent colors for dock chrome."""
    if theme.is_dark:
        return {
            "bg": "#161616",
            "rail_bg": "#121212",
            "title_bg": "#1a1a1a",
            "tab_idle_bg": "transparent",
            "tab_active_bg": "#262626",
            "tab_hover_bg": "#1f1f1f",
            "border": "#282828",
            "hover_accent": "#555555",
            "active_accent": "#7a7a7a",
            "text_idle": theme.muted,
            "text_active": theme.text,
            "splitter_bg": "#242424",
            "title_btn_hover": "rgba(255, 255, 255, 32)",
            "title_btn_press": "rgba(255, 255, 255, 64)",
            "drop_bg": "rgba(122, 122, 122, 36)",
            "drop_hover_bg": "rgba(160, 160, 160, 72)",
            "drop_border": "#8a8a8a",
        }
    return {
        "bg": "#f2f2f2",
        "rail_bg": "#eaeaea",
        "title_bg": "#eaeaea",
        "tab_idle_bg": "transparent",
        "tab_active_bg": "#ffffff",
        "tab_hover_bg": "rgba(0, 0, 0, 0.06)",
        "border": "#d0d0d0",
        "hover_accent": "#999999",
        "active_accent": "#666666",
        "text_idle": theme.muted,
        "text_active": theme.text,
        "splitter_bg": "#d0d0d0",
        "title_btn_hover": "rgba(0, 0, 0, 20)",
        "title_btn_press": "rgba(0, 0, 0, 40)",
        "drop_bg": "rgba(80, 80, 80, 24)",
        "drop_hover_bg": "rgba(80, 80, 80, 56)",
        "drop_border": "#666666",
    }


@lru_cache(maxsize=32)
def _render_ads_svg(resource_path: str, size: int = 14) -> QIcon:
    """Render a QtAds bundled SVG resource via QSvgRenderer into a HiDPI QIcon.

    Rendering directly via ``QSvgRenderer`` preserves the exact native QtAds
    button glyphs while guaranteeing they never disappear if Qt's ``qsvg``
    imageformat plugin is absent.
    """
    qfile = QFile(resource_path)
    if not qfile.open(QFile.OpenModeFlag.ReadOnly):
        return QIcon()
    data = bytes(qfile.readAll())
    qfile.close()
    renderer = QSvgRenderer(QByteArray(data))
    if not renderer.isValid():
        return QIcon()
    icon = QIcon()
    for scale in (1, 2):
        px = max(1, int(size) * scale)
        pm = QPixmap(px, px)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
        painter.end()
        pm.setDevicePixelRatio(float(scale))
        icon.addPixmap(pm)
    return icon


def _extract_dock_id(mime: QMimeData | None) -> str | None:
    if mime is None or not mime.hasFormat(DOCK_MIME_TYPE):
        return None
    raw = bytes(mime.data(DOCK_MIME_TYPE)).decode("utf-8", "ignore").strip()
    return raw or None


def _start_dock_drag(
    source: QWidget,
    dock_id: str,
    on_start: Callable[[str], None],
    on_end: Callable[[], None],
) -> None:
    on_start(dock_id)
    try:
        drag = QDrag(source)
        mime = QMimeData()
        mime.setData(DOCK_MIME_TYPE, dock_id.encode("utf-8"))
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)
    finally:
        on_end()


@dataclass
class _DockEntry:
    dock_id: str
    widget: QWidget
    title: str
    icon: QIcon
    side: str
    order: int
    action: QAction


class _DockRailTab(QtAds.ads.CPushButton):
    """Native QtAds vertical tab button with drag-to-move and hover support."""

    tab_clicked = Signal(str)
    hovered = Signal(str)
    context_menu_requested = Signal(str, QPoint)

    def __init__(
        self,
        dock_id: str,
        side: str,
        title: str,
        icon: QIcon | None,
        *,
        on_drag_start: Callable[[str], None],
        on_drag_end: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.dock_id = dock_id
        self.side = side
        self._active = False
        self._press_pos: QPoint | None = None
        self._dragged = False
        self._on_drag_start = on_drag_start
        self._on_drag_end = on_drag_end

        self.setObjectName(f"DockRailTab_{dock_id}")
        self.setProperty("dockRailTab", True)
        self.setProperty("side", side)
        self.setProperty("activeTab", False)
        self._apply_orientation(side)
        self.setText(title)
        if icon is not None and not icon.isNull():
            self.setIcon(icon)
        self.clicked.connect(self._on_clicked)
        self.setToolTip(title)

    def _apply_orientation(self, side: str) -> None:
        orient = (
            QtAds.ads.CPushButton.Orientation.VerticalTopToBottom
            if side == "left"
            else QtAds.ads.CPushButton.Orientation.VerticalBottomToTop
        )
        self.setButtonOrientation(orient)

    def _on_clicked(self, _checked: bool = False) -> None:
        if self._dragged:
            self._dragged = False
            return
        self.tab_clicked.emit(self.dock_id)

    def set_state(
        self,
        *,
        title: str | None = None,
        icon: QIcon | None = None,
        active: bool | None = None,
        side: str | None = None,
    ) -> None:
        repolish = False
        if title is not None and title != self.text():
            self.setText(title)
            self.setToolTip(title)
        if icon is not None:
            self.setIcon(icon)
        if active is not None and bool(active) != self._active:
            self._active = bool(active)
            self.setProperty("activeTab", self._active)
            repolish = True
        if side is not None and side != self.side:
            self.side = side
            self.setProperty("side", side)
            self._apply_orientation(side)
            repolish = True
        if repolish:
            st = self.style()
            if st is not None:
                st.unpolish(self)
                st.polish(self)
            self.update()

    def is_active(self) -> bool:
        return self._active

    def enterEvent(self, event: QEnterEvent) -> None:
        self.hovered.emit(self.dock_id)
        super().enterEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint()
            self._dragged = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._press_pos is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
            and (event.position().toPoint() - self._press_pos).manhattanLength() >= 6
        ):
            self._press_pos = None
            self._dragged = True
            self.setDown(False)
            try:
                _start_dock_drag(
                    self,
                    self.dock_id,
                    self._on_drag_start,
                    self._on_drag_end,
                )
            finally:
                self._dragged = False
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._press_pos = None
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.context_menu_requested.emit(self.dock_id, event.globalPos())
        event.accept()


class _DockSideRail(QFrame):
    """Persistent left or right sidebar rail supporting drag-and-drop reordering and side moves."""

    tab_clicked = Signal(str)
    tab_hovered = Signal(str)
    tab_context_menu = Signal(str, QPoint)
    dock_dropped = Signal(str, str, int)

    def __init__(
        self,
        side: str,
        *,
        on_drag_start: Callable[[str], None],
        on_drag_end: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.side = side
        self._on_drag_start = on_drag_start
        self._on_drag_end = on_drag_end
        self.setObjectName(f"DockSideRail_{side}")
        self.setAcceptDrops(True)
        self._theme: ThemeTokens = DARK_THEME
        self._tabs: dict[str, _DockRailTab] = {}
        self._order: list[str] = []
        self._drop_indicator_y: int | None = None

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._layout.addStretch(1)

        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.set_theme(DARK_THEME)
        self.hide()

    def tab_ids(self) -> tuple[str, ...]:
        return tuple(self._order)

    def tab_widget(self, dock_id: str) -> _DockRailTab | None:
        return self._tabs.get(dock_id)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        pal = _dock_palette(theme)
        border_side = "border-right" if self.side == "left" else "border-left"
        icon_px = scaled_px(12)
        font_px = scaled_px(11)
        min_h = scaled_px(20)
        self.setStyleSheet(
            f"""
QFrame#{self.objectName()} {{
    background-color: {pal["rail_bg"]};
    border: none;
    {border_side}: 1px solid {pal["border"]};
}}
ads--CPushButton[dockRailTab="true"] {{
    qproperty-iconSize: {icon_px}px {icon_px}px;
    background-color: {pal["tab_idle_bg"]};
    border: none;
    border-top: 2px solid transparent;
    border-bottom: 2px solid transparent;
    padding: 4px 10px;
    min-height: {min_h}px;
    text-align: center;
    color: {pal["text_idle"]};
    font-size: {font_px}px;
    font-weight: 500;
}}
ads--CPushButton[dockRailTab="true"][side="left"] {{
    border-right: 1px solid {pal["border"]};
}}
ads--CPushButton[dockRailTab="true"][side="right"] {{
    border-left: 1px solid {pal["border"]};
}}
ads--CPushButton[dockRailTab="true"]:hover {{
    background-color: {pal["tab_hover_bg"]};
    color: {pal["text_active"]};
    border-bottom: 2px solid {pal["hover_accent"]};
}}
ads--CPushButton[dockRailTab="true"][activeTab="true"] {{
    background-color: {pal["tab_active_bg"]};
    color: {pal["text_active"]};
    border-bottom: 2px solid {pal["active_accent"]};
}}
"""
        )

    def sync_tabs(
        self,
        entries: list[tuple[str, str, QIcon, bool]],
    ) -> None:
        """Synchronize ordered ``(dock_id, title, icon, active)`` tabs."""
        wanted_ids = [item[0] for item in entries]
        wanted_set = set(wanted_ids)

        for stale_id in [did for did in self._tabs if did not in wanted_set]:
            tab = self._tabs.pop(stale_id)
            self._layout.removeWidget(tab)
            tab.hide()
            tab.deleteLater()

        needs_reorder = wanted_ids != self._order
        if needs_reorder:
            for tab in self._tabs.values():
                self._layout.removeWidget(tab)

        for idx, (dock_id, title, icon, active) in enumerate(entries):
            tab = self._tabs.get(dock_id)
            if tab is None:
                tab = _DockRailTab(
                    dock_id,
                    self.side,
                    title,
                    icon,
                    on_drag_start=self._on_drag_start,
                    on_drag_end=self._on_drag_end,
                    parent=self,
                )
                tab.tab_clicked.connect(self.tab_clicked.emit)
                tab.hovered.connect(self.tab_hovered.emit)
                tab.context_menu_requested.connect(self.tab_context_menu.emit)
                self._tabs[dock_id] = tab
                self._layout.insertWidget(idx, tab)
            elif needs_reorder:
                self._layout.insertWidget(idx, tab)
            tab.set_state(title=title, icon=icon, active=active, side=self.side)

        self._order = wanted_ids
        self.setVisible(bool(entries))

    def _drop_index_for_y(self, y: float) -> tuple[int, int]:
        for idx, did in enumerate(self._order):
            tab = self._tabs.get(did)
            if tab is None:
                continue
            mid = tab.y() + tab.height() / 2.0
            if y < mid:
                return idx, tab.y()
        if self._order:
            last = self._tabs.get(self._order[-1])
            if last is not None:
                return len(self._order), last.y() + last.height()
        return 0, 0

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if _extract_dock_id(event.mimeData()) is not None:
            event.acceptProposedAction()
            _, line_y = self._drop_index_for_y(event.position().y())
            self._drop_indicator_y = line_y
            self.update()
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if _extract_dock_id(event.mimeData()) is not None:
            event.acceptProposedAction()
            _, line_y = self._drop_index_for_y(event.position().y())
            if line_y != self._drop_indicator_y:
                self._drop_indicator_y = line_y
                self.update()
            return
        event.ignore()

    def dragLeaveEvent(self, _event: QDragLeaveEvent) -> None:
        self._drop_indicator_y = None
        self.update()

    def dropEvent(self, event: QDropEvent) -> None:
        dock_id = _extract_dock_id(event.mimeData())
        self._drop_indicator_y = None
        self.update()
        if dock_id is None:
            event.ignore()
            return
        idx, _ = self._drop_index_for_y(event.position().y())
        event.acceptProposedAction()
        self.dock_dropped.emit(dock_id, self.side, idx)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._drop_indicator_y is not None:
            painter = QPainter(self)
            pal = _dock_palette(self._theme)
            y = max(1, min(self.height() - 2, self._drop_indicator_y))
            painter.fillRect(0, y - 1, self.width(), 2, QColor(pal["drop_border"]))
            painter.end()


class _DropZoneOverlay(QFrame):
    """Edge drop target shown during dock drags so tabs can move onto an empty side."""

    dock_dropped = Signal(str, str)

    def __init__(self, side: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.side = side
        self.setObjectName(f"DockDropZone_{side}")
        self.setAcceptDrops(True)
        self._theme: ThemeTokens = DARK_THEME
        self._hovered = False
        self._apply_style()
        self.hide()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_style()

    def _apply_style(self) -> None:
        pal = _dock_palette(self._theme)
        bg = pal["drop_hover_bg"] if self._hovered else pal["drop_bg"]
        edge = "border-right" if self.side == "left" else "border-left"
        self.setStyleSheet(
            f"QFrame#{self.objectName()} {{"
            f" background-color: {bg};"
            f" border: none;"
            f" {edge}: 2px solid {pal['drop_border']};"
            f" }}"
        )

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if _extract_dock_id(event.mimeData()) is not None:
            self._hovered = True
            self._apply_style()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if _extract_dock_id(event.mimeData()) is not None:
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, _event: QDragLeaveEvent) -> None:
        self._hovered = False
        self._apply_style()

    def dropEvent(self, event: QDropEvent) -> None:
        self._hovered = False
        self._apply_style()
        dock_id = _extract_dock_id(event.mimeData())
        if dock_id is None:
            event.ignore()
            return
        event.acceptProposedAction()
        self.dock_dropped.emit(dock_id, self.side)


class _OverlayResizeHandle(QWidget):
    """Thin drag handle on the workspace-facing edge of an unpinned overlay panel."""

    resize_delta = Signal(int)

    def __init__(self, side: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.side = side
        self.setFixedWidth(5)
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self._drag_origin_x: int | None = None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin_x = int(event.globalPosition().x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_origin_x is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cur_x = int(event.globalPosition().x())
            dx = cur_x - self._drag_origin_x
            if dx != 0:
                self._drag_origin_x = cur_x
                delta = dx if self.side == "left" else -dx
                self.resize_delta.emit(delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_origin_x = None
        super().mouseReleaseEvent(event)


class _SidePanelHeader(QFrame):
    """Draggable dock header matching stock QtAds titlebar appearance and buttons."""

    pin_clicked = Signal()
    close_clicked = Signal()

    def __init__(
        self,
        *,
        get_active_dock_id: Callable[[], str | None],
        on_drag_start: Callable[[str], None],
        on_drag_end: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("DockPanelTitleBar")
        self._get_active_dock_id = get_active_dock_id
        self._on_drag_start = on_drag_start
        self._on_drag_end = on_drag_end
        self._press_pos: QPoint | None = None
        self._theme: ThemeTokens = DARK_THEME
        self._pinned = False

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 0, 4, 0)
        row.setSpacing(2)

        self.title_label = QLabel("", self)
        self.title_label.setObjectName("DockPanelTitleLabel")
        row.addWidget(self.title_label, 1)

        self.pin_btn = QToolButton(self)
        self.pin_btn.setObjectName("dockAreaAutoHideButton")
        self.pin_btn.setAutoRaise(True)
        self.pin_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pin_btn.clicked.connect(self.pin_clicked.emit)
        row.addWidget(self.pin_btn)

        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("dockAreaCloseButton")
        self.close_btn.setAutoRaise(True)
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.setToolTip("Hide")
        self.close_btn.clicked.connect(self.close_clicked.emit)
        row.addWidget(self.close_btn)

        self.set_theme(DARK_THEME)

    def set_header(self, title: str, *, pinned: bool) -> None:
        self.title_label.setText(title)
        self._pinned = bool(pinned)
        self._update_icons()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        pal = _dock_palette(theme)
        title_h = scaled_px(29)
        self.setFixedHeight(title_h)
        self.setStyleSheet(
            f"""
QFrame#DockPanelTitleBar {{
    background: {pal["title_bg"]};
    border: none;
    border-bottom: 1px solid {pal["border"]};
}}
QLabel#DockPanelTitleLabel {{
    color: {pal["text_active"]};
    font-weight: 600;
    background: transparent;
}}
QFrame#DockPanelTitleBar QToolButton {{
    padding: 0px 2px;
    border: none;
    background: transparent;
}}
QFrame#DockPanelTitleBar QToolButton:hover {{
    background: {pal["title_btn_hover"]};
}}
QFrame#DockPanelTitleBar QToolButton:pressed {{
    background: {pal["title_btn_press"]};
}}
"""
        )
        self._update_icons()

    def _update_icons(self) -> None:
        sz = scaled_px(14)
        self.pin_btn.setIconSize(QSize(sz, sz))
        self.close_btn.setIconSize(QSize(sz, sz))
        if self._theme.is_dark:
            pin_res = (
                ":/ads/images/vs-pin-button_dark.svg"
                if self._pinned
                else ":/ads/images/vs-pin-button-pinned_dark.svg"
            )
            close_res = ":/ads/images/close-button-focused.svg"
        else:
            pin_res = (
                ":/ads/images/vs-pin-button.svg"
                if self._pinned
                else ":/ads/images/vs-pin-button-pinned.svg"
            )
            close_res = ":/ads/images/close-button.svg"
        self.pin_btn.setIcon(_render_ads_svg(pin_res, sz))
        self.close_btn.setIcon(_render_ads_svg(close_res, sz))
        self.pin_btn.setToolTip(
            "Unpin Sidebar (Auto-Hide)" if self._pinned else "Pin Sidebar"
        )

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
            self._press_pos = None
            did = self._get_active_dock_id()
            if did is not None:
                _start_dock_drag(
                    self,
                    did,
                    self._on_drag_start,
                    self._on_drag_end,
                )
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._press_pos = None
        super().mouseReleaseEvent(event)


class _SidePanelFrame(QFrame):
    """Self-contained panel widget for one side (header + stacked content + overlay resize handle)."""

    def __init__(
        self,
        side: str,
        *,
        get_active_dock_id: Callable[[], str | None],
        on_drag_start: Callable[[str], None],
        on_drag_end: Callable[[], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.side = side
        self.setObjectName(f"DockSidePanel_{side}")
        self._theme: ThemeTokens = DARK_THEME

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.resize_handle = _OverlayResizeHandle(side, self)
        self.resize_handle.hide()

        col_host = QWidget(self)
        col = QVBoxLayout(col_host)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        self.header = _SidePanelHeader(
            get_active_dock_id=get_active_dock_id,
            on_drag_start=on_drag_start,
            on_drag_end=on_drag_end,
            parent=col_host,
        )
        col.addWidget(self.header)

        self.stack = QStackedWidget(col_host)
        col.addWidget(self.stack, 1)

        if side == "left":
            outer.addWidget(col_host, 1)
            outer.addWidget(self.resize_handle)
        else:
            outer.addWidget(self.resize_handle)
            outer.addWidget(col_host, 1)

        self.set_theme(DARK_THEME)

    def set_header(self, title: str, *, pinned: bool) -> None:
        self.header.set_header(title, pinned=pinned)

    def set_overlay_mode(self, overlay: bool) -> None:
        self.resize_handle.setVisible(bool(overlay))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        pal = _dock_palette(theme)
        edge = "border-right" if self.side == "left" else "border-left"
        self.setStyleSheet(
            f"QFrame#{self.objectName()} {{"
            f" background: {pal['bg']};"
            f" border: none;"
            f" {edge}: 1px solid {pal['border']};"
            f" }}"
        )
        self.header.set_theme(theme)


@dataclass
class _SidePane:
    """Physically independent state and widgets for one sidebar side (``left`` or ``right``)."""

    side: str
    rail: _DockSideRail
    dock_slot: QWidget
    dock_slot_layout: QVBoxLayout
    panel: _SidePanelFrame
    drop_zone: _DropZoneOverlay
    pinned: bool = False
    active_dock_id: str | None = None
    width_px: int = 260


class DockHost(QWidget):
    """Two-side IDE workbench host with independent left/right rails, per-side pinning, and drag-and-drop."""

    dock_width_changed = Signal(str, int)
    dock_visibility_changed = Signal(str, bool)

    def __init__(
        self,
        center: QWidget,
        *,
        registry: DockRegistry | None = None,
        initial_widths: dict[str, int] | None = None,
        hover_open: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.registry = registry or default_dock_registry()
        self._theme: ThemeTokens = DARK_THEME
        self._hover_open: bool = bool(hover_open)
        self._widths: dict[str, int] = dict(initial_widths or {})
        self._docks: dict[str, _DockEntry] = {}
        self._last_visible: dict[str, bool] = {}
        self._center = center
        self._center.setMinimumWidth(240)
        self._dragging_dock_id: str | None = None

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        left_rail = _DockSideRail(
            "left",
            on_drag_start=self._begin_dock_drag,
            on_drag_end=self._end_dock_drag,
            parent=self,
        )
        root.addWidget(left_rail)

        self._body = QWidget(self)
        self._body.setObjectName("DockHostBody")
        self._body.installEventFilter(self)
        body_layout = QVBoxLayout(self._body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        self._splitter = QSplitter(Qt.Orientation.Horizontal, self._body)
        self._splitter.setObjectName("DockHostSplitter")
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(2)
        self._splitter.splitterMoved.connect(self._on_splitter_moved)
        body_layout.addWidget(self._splitter, 1)
        root.addWidget(self._body, 1)

        right_rail = _DockSideRail(
            "right",
            on_drag_start=self._begin_dock_drag,
            on_drag_end=self._end_dock_drag,
            parent=self,
        )
        root.addWidget(right_rail)

        self._panes: dict[str, _SidePane] = {}
        left_slot, left_slot_layout = self._make_dock_slot("left")
        right_slot, right_slot_layout = self._make_dock_slot("right")
        self._splitter.addWidget(left_slot)
        self._splitter.addWidget(self._center)
        self._splitter.addWidget(right_slot)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setStretchFactor(2, 0)

        for side, rail, slot, slot_layout in (
            ("left", left_rail, left_slot, left_slot_layout),
            ("right", right_rail, right_slot, right_slot_layout),
        ):
            panel = _SidePanelFrame(
                side,
                get_active_dock_id=lambda s=side: self._panes[s].active_dock_id,
                on_drag_start=self._begin_dock_drag,
                on_drag_end=self._end_dock_drag,
                parent=self._body,
            )
            panel.hide()
            panel.header.pin_clicked.connect(
                lambda s=side: self.set_side_pinned(s, not self._panes[s].pinned)
            )
            panel.header.close_clicked.connect(lambda s=side: self._collapse_side(s))
            panel.resize_handle.resize_delta.connect(
                lambda delta, s=side: self._on_overlay_resize_delta(s, delta)
            )

            drop_zone = _DropZoneOverlay(side, self._body)
            drop_zone.dock_dropped.connect(
                lambda did, target: self.set_dock_side(did, target)
            )

            rail.tab_clicked.connect(self._on_rail_tab_clicked)
            rail.tab_hovered.connect(self._on_rail_tab_hovered)
            rail.tab_context_menu.connect(self._on_rail_tab_context_menu)
            rail.dock_dropped.connect(self._on_rail_dock_dropped)

            self._panes[side] = _SidePane(
                side=side,
                rail=rail,
                dock_slot=slot,
                dock_slot_layout=slot_layout,
                panel=panel,
                drop_zone=drop_zone,
            )

        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        self.set_theme(DARK_THEME)

    def _make_dock_slot(self, side: str) -> tuple[QWidget, QVBoxLayout]:
        slot = QWidget(self._splitter)
        slot.setObjectName(f"DockSlot_{side}")
        layout = QVBoxLayout(slot)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        slot.hide()
        return slot, layout

    def rail_for_side(self, side: str) -> _DockSideRail:
        """Return the persistent vertical tab rail for ``left`` or ``right``."""
        return self._panes["right" if side == "right" else "left"].rail

    def panel_for_side(self, side: str) -> _SidePanelFrame:
        """Return the panel frame hosting active content on ``left`` or ``right``."""
        return self._panes["right" if side == "right" else "left"].panel

    def set_hover_open(self, enabled: bool) -> None:
        """Toggle open-on-hover for unpinned Auto-Hide sidebar tabs."""
        self._hover_open = bool(enabled)

    def set_theme(self, theme: ThemeTokens) -> None:
        """Apply monochrome dock chrome to rails, panels, splitter, and drop zones."""
        self._theme = theme
        pal = _dock_palette(theme)
        self._splitter.setStyleSheet(
            f"QSplitter#DockHostSplitter::handle {{ background: {pal['splitter_bg']}; }}"
        )
        for pane in self._panes.values():
            pane.rail.set_theme(theme)
            pane.panel.set_theme(theme)
            pane.drop_zone.set_theme(theme)
        self._refresh_rails()

    def _begin_dock_drag(self, dock_id: str) -> None:
        self._dragging_dock_id = dock_id
        self._position_drop_zones()
        entry = self._docks.get(dock_id)
        source_side = entry.side if entry is not None else None
        for side, pane in self._panes.items():
            if side != source_side:
                pane.drop_zone.show()
                pane.drop_zone.raise_()
            else:
                pane.drop_zone.hide()

    def _end_dock_drag(self) -> None:
        self._dragging_dock_id = None
        for pane in self._panes.values():
            pane.drop_zone.hide()

    def _position_drop_zones(self) -> None:
        bw = max(0, self._body.width())
        bh = max(0, self._body.height())
        zw = min(scaled_px(48), max(24, bw // 4))
        self._panes["left"].drop_zone.setGeometry(0, 0, zw, bh)
        self._panes["right"].drop_zone.setGeometry(max(0, bw - zw), 0, zw, bh)

    def _clamp_side_width(self, dock_id: str, width: int) -> int:
        clamped = self.registry.clamp_width(dock_id, int(width))
        max_avail = max(180, self._body.width() - 240) if self._body.width() > 420 else clamped
        return min(clamped, max_avail)

    def _position_overlay(self, side: str) -> None:
        pane = self._panes[side]
        bw = max(0, self._body.width())
        bh = max(0, self._body.height())
        active_id = pane.active_dock_id
        if active_id is None:
            return
        w = self._clamp_side_width(active_id, pane.width_px)
        if bw >= 300:
            w = min(w, bw)
        x = 0 if side == "left" else max(0, bw - w)
        pane.panel.setGeometry(x, 0, w, bh)

    def _apply_splitter_sizes(self) -> None:
        left = self._panes["left"]
        right = self._panes["right"]
        total = max(self._splitter.width(), self._body.width(), 640)
        lw = left.width_px if (left.pinned and left.active_dock_id is not None) else 0
        rw = right.width_px if (right.pinned and right.active_dock_id is not None) else 0
        if lw + rw > total - 240:
            avail = max(180, total - 240)
            if lw > 0 and rw > 0:
                lw = min(lw, avail // 2)
                rw = min(rw, avail - lw)
            elif lw > 0:
                lw = min(lw, avail)
            else:
                rw = min(rw, avail)
        cw = max(240, total - lw - rw)
        self._splitter.setSizes([lw, cw, rw])

    def _record_side_width(self, side: str, width: int) -> None:
        """Apply a user-chosen side width across every dock on ``side`` to prevent tab-switch jumps."""
        pane = self._panes[side]
        pane.width_px = int(width)
        for entry in self._docks.values():
            if entry.side == side:
                self._widths[entry.dock_id] = self.registry.clamp_width(entry.dock_id, width)

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self._splitter.sizes()
        if len(sizes) != 3:
            return
        for idx, side in ((0, "left"), (2, "right")):
            pane = self._panes[side]
            if pane.pinned and pane.active_dock_id is not None and sizes[idx] > 0:
                did = pane.active_dock_id
                clamped = self.registry.clamp_width(did, sizes[idx])
                self._record_side_width(side, clamped)
                self.dock_width_changed.emit(did, clamped)

    def _on_overlay_resize_delta(self, side: str, delta: int) -> None:
        pane = self._panes[side]
        did = pane.active_dock_id
        if pane.pinned or did is None:
            return
        new_w = self._clamp_side_width(did, pane.width_px + int(delta))
        if new_w != pane.width_px:
            self._record_side_width(side, new_w)
            self._position_overlay(side)
            self.dock_width_changed.emit(did, new_w)

    def _sync_pane(self, side: str) -> None:
        """Reconcile a side's panel, splitter slot, and overlay geometry from state."""
        pane = self._panes[side]
        active_id = pane.active_dock_id
        if active_id is not None:
            entry = self._docks.get(active_id)
            if entry is None or entry.side != side:
                active_id = None
                pane.active_dock_id = None

        if active_id is None:
            pane.panel.hide()
            pane.dock_slot.hide()
            self._apply_splitter_sizes()
            return

        entry = self._docks[active_id]
        pane.panel.set_header(entry.title, pinned=pane.pinned)
        if pane.panel.stack.indexOf(entry.widget) < 0:
            pane.panel.stack.addWidget(entry.widget)
        pane.panel.stack.setCurrentWidget(entry.widget)

        desired_w = self._widths.get(active_id, pane.width_px)
        pane.width_px = self.registry.clamp_width(active_id, desired_w)

        if pane.pinned:
            pane.panel.set_overlay_mode(False)
            if pane.panel.parentWidget() is not pane.dock_slot:
                pane.panel.setParent(pane.dock_slot)
                pane.dock_slot_layout.addWidget(pane.panel)
            pane.panel.show()
            pane.dock_slot.show()
            self._apply_splitter_sizes()
        else:
            pane.dock_slot.hide()
            if pane.panel.parentWidget() is not self._body:
                pane.dock_slot_layout.removeWidget(pane.panel)
                pane.panel.setParent(self._body)
            pane.panel.set_overlay_mode(True)
            self._position_overlay(side)
            pane.panel.show()
            pane.panel.raise_()
            self._apply_splitter_sizes()

    def _ordered_entries_for_side(self, side: str) -> list[_DockEntry]:
        entries = [e for e in self._docks.values() if e.side == side]
        entries.sort(key=lambda e: (e.order, e.dock_id))
        return entries

    def _refresh_rails(self) -> None:
        for side, pane in self._panes.items():
            rows = [
                (
                    entry.dock_id,
                    entry.title,
                    entry.icon,
                    pane.active_dock_id == entry.dock_id,
                )
                for entry in self._ordered_entries_for_side(side)
            ]
            pane.rail.sync_tabs(rows)

    def _emit_visibility_deltas(self) -> None:
        for did, entry in list(self._docks.items()):
            vis = self.is_dock_visible(did)
            if entry.action.isChecked() != vis:
                entry.action.blockSignals(True)
                entry.action.setChecked(vis)
                entry.action.blockSignals(False)
            prev = self._last_visible.get(did)
            if prev is None or prev != vis:
                self._last_visible[did] = vis
                self.dock_visibility_changed.emit(did, vis)

    def _collapse_side(self, side: str) -> None:
        pane = self._panes[side]
        if pane.active_dock_id is None:
            return
        pane.active_dock_id = None
        self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()

    def _on_rail_tab_clicked(self, dock_id: str) -> None:
        if dock_id not in self._docks:
            return
        self.toggle_dock(dock_id)

    def _on_rail_tab_hovered(self, dock_id: str) -> None:
        if not self._hover_open:
            return
        entry = self._docks.get(dock_id)
        if entry is None or self._panes[entry.side].pinned:
            return
        if not self.is_dock_visible(dock_id):
            self.set_dock_visible(dock_id, True)

    def _on_rail_dock_dropped(self, dock_id: str, side: str, insert_index: int) -> None:
        self.set_dock_side(dock_id, side, insert_index=insert_index)

    def _on_rail_tab_context_menu(self, dock_id: str, global_pos: QPoint) -> None:
        entry = self._docks.get(dock_id)
        if entry is None:
            return
        side = entry.side
        side_label = "Right" if side == "right" else "Left"
        other_side = "right" if side == "left" else "left"
        other_label = "Right" if other_side == "right" else "Left"

        menu = QMenu(self)
        if self._panes[side].pinned:
            menu.addAction(
                f"Unpin {side_label} Sidebar (Auto-Hide)",
                lambda s=side, did=dock_id: self.set_side_pinned(s, False, active_dock_id=did),
            )
        else:
            menu.addAction(
                f"Pin {side_label} Sidebar",
                lambda s=side, did=dock_id: self.set_side_pinned(s, True, active_dock_id=did),
            )
        menu.addAction(
            f"Move to {other_label} Sidebar",
            lambda did=dock_id, s=other_side: self.set_dock_side(did, s),
        )
        if self.is_dock_visible(dock_id):
            menu.addSeparator()
            menu.addAction("Hide Panel", lambda did=dock_id: self.set_dock_visible(did, False))
        menu.exec(global_pos)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._body and event.type() == QEvent.Type.Resize:
            for side, pane in self._panes.items():
                if not pane.pinned and pane.active_dock_id is not None:
                    self._position_overlay(side)
            if self._dragging_dock_id is not None:
                self._position_drop_zones()
            return False

        if event.type() == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
            if not self.isVisible() or not isinstance(watched, QWidget):
                return False
            open_overlays = [
                side
                for side, pane in self._panes.items()
                if not pane.pinned and pane.active_dock_id is not None
            ]
            if not open_overlays:
                return False
            target = watched
            # Ignore clicks inside popups/menus/dialogs so dropdowns inside an overlay keep it open.
            if target.window() is not self.window() or isinstance(target, QMenu):
                return False
            for side in open_overlays:
                pane = self._panes[side]
                inside_panel = target is pane.panel or pane.panel.isAncestorOf(target)
                inside_rail = target is pane.rail or pane.rail.isAncestorOf(target)
                if not inside_panel and not inside_rail:
                    self._collapse_side(side)
        return False

    def register_dock_widget(
        self,
        dock_id: str,
        widget: QWidget,
        *,
        visible: bool = False,
        icon: QIcon | None = None,
    ) -> None:
        spec = self.registry.get(dock_id)
        if spec is None:
            raise KeyError(f"dock {dock_id!r} is not registered in DockRegistry")
        if dock_id in self._docks:
            self.unregister_dock_widget(dock_id)

        widget.setMinimumWidth(spec.min_width)
        width = self.registry.clamp_width(
            dock_id,
            self._widths.get(dock_id, spec.default_width),
        )
        self._widths[dock_id] = width
        side = spec.side if spec.side in ("left", "right") else "left"

        action = QAction(spec.title, self)
        action.setCheckable(True)
        action.setChecked(bool(visible))
        action.triggered.connect(lambda _chk=False, did=dock_id: self.toggle_dock(did))

        entry = _DockEntry(
            dock_id=dock_id,
            widget=widget,
            title=spec.title,
            icon=QIcon(icon) if icon is not None else QIcon(),
            side=side,
            order=int(spec.order),
            action=action,
        )
        self._docks[dock_id] = entry

        pane = self._panes[side]
        pane.panel.stack.addWidget(widget)
        if visible:
            pane.active_dock_id = dock_id
            pane.width_px = width
        self._sync_pane(side)
        self._refresh_rails()
        self._last_visible[dock_id] = self.is_dock_visible(dock_id)

    def unregister_dock_widget(self, dock_id: str) -> bool:
        entry = self._docks.pop(dock_id, None)
        self._last_visible.pop(dock_id, None)
        self._widths.pop(dock_id, None)
        if entry is None:
            return False
        pane = self._panes[entry.side]
        pane.panel.stack.removeWidget(entry.widget)
        was_visible = pane.active_dock_id == dock_id
        if was_visible:
            pane.active_dock_id = None
        entry.action.deleteLater()
        entry.widget.hide()
        entry.widget.setParent(None)
        entry.widget.deleteLater()
        self._sync_pane(entry.side)
        self._refresh_rails()
        if was_visible:
            self.dock_visibility_changed.emit(dock_id, False)
        return True

    def dock_widget(self, dock_id: str) -> QWidget | None:
        entry = self._docks.get(dock_id)
        return entry.widget if entry is not None else None

    def all_dock_ids(self) -> tuple[str, ...]:
        return tuple(self._docks.keys())

    def toggle_view_action(self, dock_id: str) -> QAction | None:
        entry = self._docks.get(dock_id)
        return entry.action if entry is not None else None

    def set_dock_title(self, dock_id: str, title: str) -> None:
        entry = self._docks.get(dock_id)
        if entry is None or entry.title == title:
            return
        entry.title = title
        entry.action.setText(title)
        pane = self._panes[entry.side]
        if pane.active_dock_id == dock_id:
            pane.panel.set_header(title, pinned=pane.pinned)
        self._refresh_rails()

    def dock_title(self, dock_id: str) -> str:
        entry = self._docks.get(dock_id)
        return entry.title if entry is not None else ""

    def set_dock_icon(self, dock_id: str, icon: QIcon) -> None:
        entry = self._docks.get(dock_id)
        if entry is None:
            return
        entry.icon = QIcon(icon)
        self._refresh_rails()

    def dock_side(self, dock_id: str) -> str:
        entry = self._docks.get(dock_id)
        return entry.side if entry is not None else "left"

    def is_side_pinned(self, side: str) -> bool:
        return side in self._panes and self._panes[side].pinned

    def is_dock_pinned(self, dock_id: str) -> bool:
        entry = self._docks.get(dock_id)
        return entry is not None and self._panes[entry.side].pinned

    def set_side_pinned(
        self,
        side: str,
        pinned: bool,
        *,
        active_dock_id: str | None = None,
    ) -> bool:
        """Pin or unpin an entire sidebar (``left`` or ``right``) independently."""
        if side not in self._panes:
            return False
        pane = self._panes[side]
        pane.pinned = bool(pinned)
        if active_dock_id is not None:
            entry = self._docks.get(active_dock_id)
            if entry is not None and entry.side == side:
                pane.active_dock_id = active_dock_id
        self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def set_dock_pinned(self, dock_id: str, pinned: bool) -> bool:
        """Pin or unpin the entire sidebar containing ``dock_id``."""
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        return self.set_side_pinned(entry.side, pinned, active_dock_id=dock_id)

    def set_dock_side(
        self,
        dock_id: str,
        side: str,
        *,
        insert_index: int | None = None,
    ) -> bool:
        """Move ``dock_id`` to ``left`` or ``right`` (or reorder within its current side)."""
        if side not in self._panes:
            return False
        entry = self._docks.get(dock_id)
        if entry is None:
            return False

        old_side = entry.side
        if old_side == side:
            if insert_index is not None:
                ordered = self._ordered_entries_for_side(side)
                old_idx = next(
                    (i for i, e in enumerate(ordered) if e.dock_id == dock_id),
                    None,
                )
                target_idx = int(insert_index)
                if old_idx is not None and target_idx > old_idx:
                    target_idx -= 1
                siblings = [e for e in ordered if e.dock_id != dock_id]
                idx = max(0, min(len(siblings), target_idx))
                siblings.insert(idx, entry)
                for pos, item in enumerate(siblings):
                    item.order = pos * 10
                self._refresh_rails()
            return True

        old_pane = self._panes[old_side]
        new_pane = self._panes[side]
        was_visible = old_pane.active_dock_id == dock_id

        old_pane.panel.stack.removeWidget(entry.widget)
        if was_visible:
            old_pane.active_dock_id = None

        entry.side = side
        siblings = [e for e in self._ordered_entries_for_side(side) if e.dock_id != dock_id]
        if insert_index is not None:
            idx = max(0, min(len(siblings), int(insert_index)))
            siblings.insert(idx, entry)
        else:
            siblings.append(entry)
        for pos, item in enumerate(siblings):
            item.order = pos * 10

        new_pane.panel.stack.addWidget(entry.widget)
        if was_visible:
            new_pane.active_dock_id = dock_id
            new_pane.width_px = self._widths.get(dock_id, new_pane.width_px)

        self._sync_pane(old_side)
        self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def is_dock_visible(self, dock_id: str) -> bool:
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        return self._panes[entry.side].active_dock_id == dock_id

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        pane = self._panes[entry.side]
        if visible:
            was_open = pane.active_dock_id is not None
            pane.active_dock_id = dock_id
            if not was_open:
                pane.width_px = self._widths.get(dock_id, pane.width_px)
            else:
                pane.width_px = self.registry.clamp_width(dock_id, pane.width_px)
                self._widths[dock_id] = pane.width_px
        elif pane.active_dock_id == dock_id:
            pane.active_dock_id = None
        self._sync_pane(entry.side)
        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def toggle_dock(self, dock_id: str) -> bool:
        now_visible = not self.is_dock_visible(dock_id)
        self.set_dock_visible(dock_id, now_visible)
        return self.is_dock_visible(dock_id)

    def set_dock_width(self, dock_id: str, width: int) -> bool:
        entry = self._docks.get(dock_id)
        if entry is None:
            return False
        clamped = self.registry.clamp_width(dock_id, int(width))
        self._widths[dock_id] = clamped
        pane = self._panes[entry.side]
        if pane.active_dock_id == dock_id:
            pane.width_px = clamped
            if pane.pinned:
                self._apply_splitter_sizes()
            else:
                self._position_overlay(entry.side)
        return True

    def dock_widths(self) -> dict[str, int]:
        if self.isVisible() and self._body.width() >= 300:
            for pane in self._panes.values():
                did = pane.active_dock_id
                if did is None or did not in self._docks or not pane.panel.isVisible():
                    continue
                actual = pane.panel.width()
                if actual > 0:
                    clamped = self.registry.clamp_width(did, actual)
                    pane.width_px = clamped
                    self._widths[did] = clamped
        return dict(self._widths)

    def nudge_visible_dock_width(self, delta_px: int) -> None:
        for side in ("left", "right"):
            did = self._panes[side].active_dock_id
            if did is not None and did in self._docks:
                spec = self.registry.get(did)
                cur = self._widths.get(did, spec.default_width if spec else 244)
                clamped = self.registry.clamp_width(did, cur + int(delta_px))
                if clamped != cur:
                    self.set_dock_width(did, clamped)
                    self.dock_width_changed.emit(did, clamped)
                return

    def reset_visible_dock_width(self) -> None:
        for side in ("left", "right"):
            did = self._panes[side].active_dock_id
            if did is not None and did in self._docks:
                spec = self.registry.get(did)
                if spec is not None:
                    self.set_dock_width(did, spec.default_width)
                    self.dock_width_changed.emit(did, spec.default_width)
                return

    def save_layout_state(self) -> str:
        """Return base64-encoded workbench layout state (sides, tab order, pin, active, widths)."""
        widths = self.dock_widths()
        payload = {
            "v": 3,
            "pinned_sides": sorted(s for s, p in self._panes.items() if p.pinned),
            "sides": {did: e.side for did, e in sorted(self._docks.items())},
            "order": {did: e.order for did, e in sorted(self._docks.items())},
            "widths": {did: int(w) for did, w in sorted(widths.items())},
            "active": {
                s: p.active_dock_id
                for s, p in self._panes.items()
                if p.pinned and p.active_dock_id is not None
            },
        }
        return base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")

    def restore_layout_state(self, state_b64: str) -> bool:
        """Restore a saved v3 (or v2 JSON) dock layout state."""
        cleaned = (state_b64 or "").strip()
        if not cleaned:
            return False
        try:
            raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
            if not raw.startswith(b"{"):
                return False
            doc = json.loads(raw.decode("utf-8"))
        except Exception:
            return False
        if not isinstance(doc, dict) or not any(
            k in doc for k in ("pinned_sides", "pinned", "sides", "order", "widths", "active")
        ):
            return False

        sides_map = doc.get("sides") if isinstance(doc.get("sides"), dict) else {}
        order_map = doc.get("order") if isinstance(doc.get("order"), dict) else {}
        widths_map = doc.get("widths") if isinstance(doc.get("widths"), dict) else {}
        active_map = doc.get("active") if isinstance(doc.get("active"), dict) else {}

        pinned_sides: set[str] = set()
        if isinstance(doc.get("pinned_sides"), list):
            pinned_sides = {str(s) for s in doc["pinned_sides"] if s in self._panes}
        elif isinstance(doc.get("pinned"), list):
            for did in doc["pinned"]:
                key = str(did)
                if key in self._docks:
                    pinned_sides.add(str(sides_map.get(key, self._docks[key].side)))

        for did, w in widths_map.items():
            if did in self._docks and isinstance(w, (int, float)):
                self._widths[did] = self.registry.clamp_width(did, int(w))

        for did, entry in list(self._docks.items()):
            target_side = sides_map.get(did)
            if target_side in self._panes and target_side != entry.side:
                self._panes[entry.side].panel.stack.removeWidget(entry.widget)
                entry.side = target_side
                self._panes[target_side].panel.stack.addWidget(entry.widget)
            if did in order_map and isinstance(order_map[did], int):
                entry.order = int(order_map[did])

        for side, pane in self._panes.items():
            pane.pinned = side in pinned_sides
            want_active = active_map.get(side)
            if (
                pane.pinned
                and isinstance(want_active, str)
                and want_active in self._docks
                and self._docks[want_active].side == side
            ):
                pane.active_dock_id = want_active
                pane.width_px = self._widths.get(want_active, pane.width_px)
            else:
                pane.active_dock_id = None
            self._sync_pane(side)

        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def reset_layout(self) -> None:
        """Return every registered dock to its default side, order, and collapsed Auto-Hide state."""
        for side, pane in self._panes.items():
            pane.pinned = False
            pane.active_dock_id = None

        for did, entry in list(self._docks.items()):
            spec = self.registry.get(did)
            default_side = (
                spec.side if spec is not None and spec.side in ("left", "right") else "left"
            )
            default_order = int(spec.order) if spec is not None else 100
            default_width = self.registry.clamp_width(
                did,
                spec.default_width if spec is not None else 280,
            )
            if entry.side != default_side:
                self._panes[entry.side].panel.stack.removeWidget(entry.widget)
                entry.side = default_side
                self._panes[default_side].panel.stack.addWidget(entry.widget)
            entry.order = default_order
            self._widths[did] = default_width

        for side in self._panes:
            self._sync_pane(side)
        self._refresh_rails()
        self._emit_visibility_deltas()

    def shutdown(self) -> None:
        """Remove global event filter and release registered dock entries cleanly."""
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        self._docks.clear()
        self._last_visible.clear()
        for pane in self._panes.values():
            pane.active_dock_id = None
            pane.pinned = False
