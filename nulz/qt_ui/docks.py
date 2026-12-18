"""Channel catalog dock and DockRegistry-backed extensible dock host."""

from __future__ import annotations

import base64
import math

import PySide6QtAds as QtAds
from PySide6.QtCore import QByteArray, QMimeData, QPoint, Qt, Signal
from PySide6.QtGui import QAction, QColor, QDrag, QIcon, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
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
        # Hidden when hosted inside a PySide6-QtAds CDockWidget (which provides native title, Pin, Float, Close).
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


_ADS_CONFIGURED = False


def _configure_ads_once() -> None:
    """Configure process-wide PySide6-QtAds flags before creating a CDockManager."""
    global _ADS_CONFIGURED
    if _ADS_CONFIGURED:
        return
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.OpaqueSplitterResize, True
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.DisableStylesheet, True
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.XmlCompressionEnabled, False
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.FocusHighlighting, True
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.DockAreaHasUndockButton, False
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.DockAreaHasTabsMenuButton, True
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.DockAreaDynamicTabsMenuButtonVisibility, True
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.ActiveTabHasCloseButton, False
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.AllTabsHaveCloseButton, False
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.DockAreaHasCloseButton, True
    )
    QtAds.CDockManager.setConfigFlag(
        QtAds.CDockManager.eConfigFlag.AlwaysShowTabs, False
    )
    QtAds.CDockManager.setAutoHideConfigFlags(
        QtAds.CDockManager.eAutoHideFlag.AutoHideFeatureEnabled
        | QtAds.CDockManager.eAutoHideFlag.DockAreaHasAutoHideButton
        | QtAds.CDockManager.eAutoHideFlag.AutoHideButtonCheckable
        | QtAds.CDockManager.eAutoHideFlag.AutoHideHasCloseButton
        | QtAds.CDockManager.eAutoHideFlag.AutoHideCloseOnOutsideMouseClick
    )
    _ADS_CONFIGURED = True


class DockHost(QWidget):
    """PySide6-QtAds dock manager hosting Auto-Hide/Pin sidebars around a central workspace."""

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
        _configure_ads_once()
        self.registry = registry or default_dock_registry()
        self._widths: dict[str, int] = dict(initial_widths or {})
        self._dock_widgets: dict[str, QWidget] = {}
        self._cdocks: dict[str, QtAds.CDockWidget] = {}
        self._center = center
        self._center.setMinimumWidth(240)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.manager = QtAds.CDockManager(self)
        root.addWidget(self.manager, 1)

        self._central_dock = self.manager.createDockWidget("Workspace")
        self._central_dock.setObjectName("Dock_WorkspaceCentral")
        self._central_dock.setFeature(
            QtAds.CDockWidget.DockWidgetFeature.NoTab, True
        )
        self._central_dock.setWidget(center)
        self._central_area = self.manager.setCentralWidget(self._central_dock)
        self._central_area.setAllowedAreas(QtAds.OuterDockAreas)
        self.set_hover_open(hover_open)

    def _sidebar_for_side(self, side: str):
        return QtAds.SideBarLeft if side == "left" else QtAds.SideBarRight

    def _dock_area_for_side(self, side: str):
        return (
            QtAds.LeftDockWidgetArea
            if side == "left"
            else QtAds.RightDockWidgetArea
        )

    def set_hover_open(self, enabled: bool) -> None:
        """Toggle Visual Studio style open-on-hover for Auto-Hide sidebar tabs."""
        QtAds.CDockManager.setAutoHideConfigFlag(
            QtAds.CDockManager.eAutoHideFlag.AutoHideShowOnMouseOver,
            bool(enabled),
        )

    def set_theme(self, theme: ThemeTokens) -> None:
        """Apply refined Auto-Hide tab chrome and theme surfaces to PySide6-QtAds."""
        mgr = getattr(self, "manager", None)
        if mgr is None:
            return
        if theme.is_dark:
            bg = "#161616"
            rail_bg = "#121212"
            title_bg = "#1a1a1a"
            tab_idle_bg = "transparent"
            tab_active_bg = "#262626"
            tab_hover_bg = "#1f1f1f"
            border = "#282828"
            hover_accent = "#555555"
            active_accent = "#7a7a7a"
            text_idle = theme.muted
            text_active = theme.text
            splitter_bg = "#242424"
            title_btn_hover = "rgba(255, 255, 255, 32)"
            title_btn_press = "rgba(255, 255, 255, 64)"
            pin_icon = "url(:/ads/images/vs-pin-button-pinned-focused.svg)"
            close_icon = "url(:/ads/images/close-button-focused.svg)"
            min_icon = "url(:/ads/images/minimize-button-focused.svg)"
            tabs_icon = "url(:/ads/images/tabs-menu-button_dark.svg)"
        else:
            bg = "#f2f2f2"
            rail_bg = "#eaeaea"
            title_bg = "#eaeaea"
            tab_idle_bg = "transparent"
            tab_active_bg = "#ffffff"
            tab_hover_bg = "rgba(0, 0, 0, 0.06)"
            border = "#d0d0d0"
            hover_accent = "#999999"
            active_accent = "#666666"
            text_idle = theme.muted
            text_active = theme.text
            splitter_bg = "#d0d0d0"
            title_btn_hover = "rgba(0, 0, 0, 20)"
            title_btn_press = "rgba(0, 0, 0, 40)"
            pin_icon = "url(:/ads/images/vs-pin-button.svg)"
            close_icon = "url(:/ads/images/close-button.svg)"
            min_icon = "url(:/ads/images/minimize-button.svg)"
            tabs_icon = "url(:/ads/images/tabs-menu-button.svg)"

        title_h = scaled_px(29)
        override = f"""
ads--CDockContainerWidget,
ads--CDockAreaWidget,
ads--CAutoHideDockContainer,
ads--CDockWidget,
QScrollArea#dockWidgetScrollArea {{
    background: {bg};
    border: none;
}}
ads--CAutoHideDockContainer[sideBarLocation="1"] {{
    border-right: 1px solid {border};
}}
ads--CAutoHideDockContainer[sideBarLocation="2"] {{
    border-left: 1px solid {border};
}}
ads--CDockAreaTitleBar {{
    background: {title_bg};
    border: none;
    border-bottom: 1px solid {border};
    padding: 0px 4px;
    min-height: {title_h}px;
}}
ads--CDockWidgetTab {{
    background: {title_bg};
    border: none;
    border-right: 1px solid {border};
    border-bottom: 2px solid transparent;
    padding: 4px 10px;
    color: {text_idle};
}}
ads--CDockWidgetTab QLabel {{
    color: {text_idle};
}}
ads--CDockWidgetTab:hover {{
    background: {tab_hover_bg};
    color: {text_active};
}}
ads--CDockWidgetTab:hover QLabel {{
    color: {text_active};
}}
ads--CDockWidgetTab[activeTab="true"] {{
    background: {tab_active_bg};
    border-bottom: 2px solid {active_accent};
    color: {text_active};
}}
ads--CDockWidgetTab[activeTab="true"] QLabel {{
    color: {text_active};
}}
ads--CAutoHideSideBar {{
    background-color: {rail_bg};
    border: none;
    qproperty-spacing: 0;
    padding: 0px;
}}
ads--CAutoHideSideBar[sideBarLocation="0"] {{
    border-bottom: 1px solid {border};
}}
ads--CAutoHideSideBar[sideBarLocation="1"] {{
    border-right: 1px solid {border};
}}
ads--CAutoHideSideBar[sideBarLocation="2"] {{
    border-left: 1px solid {border};
}}
ads--CAutoHideSideBar[sideBarLocation="3"] {{
    border-top: 1px solid {border};
}}
ads--CAutoHideTab {{
    qproperty-iconSize: 12px 12px;
    background-color: {tab_idle_bg};
    border: none;
    padding: 4px 10px;
    min-height: 20px;
    text-align: center;
    color: {text_idle};
    font-size: 11px;
    font-weight: 500;
}}
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="0"],
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="2"] {{
    border-top: 2px solid transparent;
    border-bottom: 2px solid transparent;
    border-right: 1px solid {border};
}}
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="1"],
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="3"] {{
    border-bottom: 2px solid transparent;
    border-top: 2px solid transparent;
    border-right: 1px solid {border};
}}
ads--CAutoHideTab[iconOnly="true"][sideBarLocation="0"] {{
    border-top: 2px solid transparent;
}}
ads--CAutoHideTab[iconOnly="true"][sideBarLocation="1"] {{
    border-left: 2px solid transparent;
}}
ads--CAutoHideTab[iconOnly="true"][sideBarLocation="2"] {{
    border-right: 2px solid transparent;
}}
ads--CAutoHideTab[iconOnly="true"][sideBarLocation="3"] {{
    border-bottom: 2px solid transparent;
}}
ads--CAutoHideTab:hover {{
    background-color: {tab_hover_bg};
    color: {text_active};
}}
ads--CAutoHideTab:hover[iconOnly="false"][sideBarLocation="0"],
ads--CAutoHideTab:hover[iconOnly="false"][sideBarLocation="2"] {{
    border-top: 2px solid {hover_accent};
}}
ads--CAutoHideTab:hover[iconOnly="false"][sideBarLocation="1"],
ads--CAutoHideTab:hover[iconOnly="false"][sideBarLocation="3"] {{
    border-bottom: 2px solid {hover_accent};
}}
ads--CAutoHideTab[activeTab="true"] {{
    background-color: {tab_active_bg};
    color: {text_active};
}}
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="0"][activeTab="true"],
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="2"][activeTab="true"] {{
    border-top: 2px solid {active_accent};
}}
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="1"][activeTab="true"],
ads--CAutoHideTab[iconOnly="false"][sideBarLocation="3"][activeTab="true"] {{
    border-bottom: 2px solid {active_accent};
}}
ads--CAutoHideDockContainer ads--CDockAreaTitleBar,
ads--CAutoHideDockContainer ads--CDockAreaWidget[focused="true"] ads--CDockAreaTitleBar {{
    background: {title_bg};
    border: none;
    border-bottom: 1px solid {border};
    padding: 0px 4px;
    min-height: {title_h}px;
}}
ads--CAutoHideDockContainer #autoHideTitleLabel,
ads--CAutoHideDockContainer ads--CDockAreaTitleBar QLabel {{
    padding-left: 4px;
    color: {text_active};
    font-weight: 600;
}}
ads--CAutoHideDockContainer #dockAreaAutoHideButton,
ads--CDockAreaTitleBar #dockAreaAutoHideButton {{
    qproperty-icon: {pin_icon};
    qproperty-iconSize: 14px;
}}
ads--CAutoHideDockContainer #dockAreaCloseButton,
ads--CDockAreaTitleBar #dockAreaCloseButton {{
    qproperty-icon: {close_icon};
    qproperty-iconSize: 14px;
}}
ads--CAutoHideDockContainer #dockAreaMinimizeButton {{
    qproperty-icon: {min_icon};
    qproperty-iconSize: 14px;
}}
#tabsMenuButton {{
    qproperty-icon: {tabs_icon};
    qproperty-iconSize: 14px;
}}
#tabsMenuButton::menu-indicator {{
    image: none;
}}
ads--CTitleBarButton {{
    padding: 0px 0px;
    border: none;
    background: transparent;
}}
ads--CAutoHideDockContainer ads--CTitleBarButton:hover,
ads--CDockAreaTitleBar ads--CTitleBarButton:hover {{
    background: {title_btn_hover};
}}
ads--CAutoHideDockContainer ads--CTitleBarButton:pressed,
ads--CDockAreaTitleBar ads--CTitleBarButton:pressed {{
    background: {title_btn_press};
}}
ads--CResizeHandle {{
    background: {bg};
}}
ads--CAutoHideDockContainer[sideBarLocation="0"] ads--CResizeHandle {{
    border-top: 1px solid {border};
}}
ads--CAutoHideDockContainer[sideBarLocation="1"] ads--CResizeHandle {{
    border-left: 1px solid {border};
}}
ads--CAutoHideDockContainer[sideBarLocation="2"] ads--CResizeHandle {{
    border-right: 1px solid {border};
}}
ads--CAutoHideDockContainer[sideBarLocation="3"] ads--CResizeHandle {{
    border-top: 1px solid {border};
}}
#sideTabsContainerWidget {{
    background: transparent;
}}
ads--CDockContainerWidget ads--CDockSplitter::handle {{
    background: {splitter_bg};
}}
"""
        mgr.setStyleSheet(override)
        mgr.update()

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
        if dock_id in self._cdocks:
            self.unregister_dock_widget(dock_id)
        widget.setMinimumWidth(spec.min_width)
        width = self.registry.clamp_width(
            dock_id,
            self._widths.get(dock_id, spec.default_width),
        )
        self._widths[dock_id] = width
        self._dock_widgets[dock_id] = widget

        cdock = self.manager.createDockWidget(spec.title)
        cdock.setObjectName(f"Dock_{dock_id}")
        if icon is not None and not icon.isNull():
            cdock.setIcon(icon)
        cdock.setWidget(widget)
        cdock.viewToggled.connect(
            lambda _open, did=dock_id: self.dock_visibility_changed.emit(
                did, self.is_dock_visible(did)
            )
        )
        self._cdocks[dock_id] = cdock

        side_loc = self._sidebar_for_side(spec.side)
        container = self.manager.addAutoHideDockWidget(side_loc, cdock)
        if container is not None:
            container.setSize(width)
            container.collapseView(not bool(visible))
        self._sync_sidebar_order(spec.side)

    def _sync_sidebar_order(self, side: str) -> None:
        """Order Auto-Hide tabs on ``side`` strictly by ``(DockSpec.order, dock_id)``."""
        ordered: list[tuple[int, str, QtAds.CDockWidget]] = []
        for did, cdock in self._cdocks.items():
            spec = self.registry.get(did)
            if spec is not None and spec.side == side and cdock.isAutoHide():
                ordered.append((spec.order, did, cdock))
        if len(ordered) < 2:
            return
        ordered.sort(key=lambda item: (item[0], item[1]))
        sb = None
        tabs = []
        for _order, _did, cdock in ordered:
            cont = cdock.autoHideDockContainer()
            if cont is None:
                continue
            tab = cont.autoHideTab()
            if tab is None:
                continue
            if sb is None:
                sb = cont.autoHideSideBar()
            if sb is not None and cont.autoHideSideBar() is sb:
                tabs.append(tab)
        if sb is None or len(tabs) < 2:
            return
        for idx, tab in enumerate(tabs):
            if sb.indexOfTab(tab) != idx:
                sb.insertTab(idx, tab)

    def dock_widget(self, dock_id: str) -> QWidget | None:
        return self._dock_widgets.get(dock_id)

    def cdock_widget(self, dock_id: str) -> QtAds.CDockWidget | None:
        return self._cdocks.get(dock_id)

    def all_dock_ids(self) -> tuple[str, ...]:
        return tuple(self._cdocks.keys())

    def toggle_view_action(self, dock_id: str) -> QAction | None:
        cdock = self._cdocks.get(dock_id)
        if cdock is None:
            return None
        return cdock.toggleViewAction()

    def set_dock_title(self, dock_id: str, title: str) -> None:
        cdock = self._cdocks.get(dock_id)
        if cdock is not None and cdock.windowTitle() != title:
            cdock.setWindowTitle(title)

    def dock_title(self, dock_id: str) -> str:
        cdock = self._cdocks.get(dock_id)
        return cdock.windowTitle() if cdock is not None else ""

    def set_dock_icon(self, dock_id: str, icon: QIcon) -> None:
        cdock = self._cdocks.get(dock_id)
        if cdock is not None:
            cdock.setIcon(icon)

    def unregister_dock_widget(self, dock_id: str) -> bool:
        widget = self._dock_widgets.pop(dock_id, None)
        cdock = self._cdocks.pop(dock_id, None)
        if widget is None and cdock is None:
            return False
        self._widths.pop(dock_id, None)
        if cdock is not None:
            try:
                cdock.takeWidget()
            except Exception:
                pass
            try:
                self.manager.removeDockWidget(cdock)
            except Exception:
                pass
            cdock.deleteLater()
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        return True

    def is_dock_visible(self, dock_id: str) -> bool:
        cdock = self._cdocks.get(dock_id)
        if cdock is None or cdock.isClosed():
            return False
        if cdock.isAutoHide():
            container = cdock.autoHideDockContainer()
            return container is not None and not container.isHidden()
        return not cdock.isHidden()

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:
        cdock = self._cdocks.get(dock_id)
        if cdock is None:
            return False
        want = bool(visible)
        if want:
            if cdock.isClosed():
                cdock.toggleView(True)
            if cdock.isAutoHide():
                spec = self.registry.get(dock_id)
                if spec is not None:
                    for other_id, other_cdock in self._cdocks.items():
                        if other_id == dock_id or not other_cdock.isAutoHide():
                            continue
                        other_spec = self.registry.get(other_id)
                        if other_spec is not None and other_spec.side == spec.side:
                            other_c = other_cdock.autoHideDockContainer()
                            if other_c is not None and not other_c.isHidden():
                                other_c.collapseView(True)
                container = cdock.autoHideDockContainer()
                if container is not None:
                    container.collapseView(False)
            else:
                cdock.raise_()
        else:
            if cdock.isAutoHide():
                container = cdock.autoHideDockContainer()
                if container is not None:
                    container.collapseView(True)
            else:
                cdock.toggleView(False)
        self.dock_visibility_changed.emit(dock_id, self.is_dock_visible(dock_id))
        return True

    def toggle_dock(self, dock_id: str) -> bool:
        now_visible = not self.is_dock_visible(dock_id)
        self.set_dock_visible(dock_id, now_visible)
        return now_visible

    def set_dock_width(self, dock_id: str, width: int) -> bool:
        cdock = self._cdocks.get(dock_id)
        if cdock is None:
            return False
        clamped = self.registry.clamp_width(dock_id, int(width))
        self._widths[dock_id] = clamped
        if cdock.isAutoHide():
            container = cdock.autoHideDockContainer()
            if container is not None:
                container.setSize(clamped)
                return True
        area = cdock.dockAreaWidget()
        if area is not None:
            parent = area.parentWidget()
            if isinstance(parent, QSplitter):
                idx = parent.indexOf(area)
                if idx >= 0:
                    sizes = list(parent.sizes())
                    total = sum(sizes)
                    if total > 0:
                        sizes[idx] = clamped
                        others = [i for i in range(len(sizes)) if i != idx and sizes[i] > 0]
                        if others:
                            sizes[others[0]] = max(
                                200,
                                total - clamped - sum(sizes[i] for i in others[1:]),
                            )
                        parent.setSizes(sizes)
                        return True
        widget = self._dock_widgets.get(dock_id)
        if widget is not None:
            widget.resize(clamped, widget.height())
            return True
        return False

    def dock_widths(self) -> dict[str, int]:
        if self.isVisible():
            for dock_id, cdock in self._cdocks.items():
                if cdock.isAutoHide():
                    c = cdock.autoHideDockContainer()
                    if c is not None and not c.isHidden() and c.width() > 0:
                        self._widths[dock_id] = self.registry.clamp_width(dock_id, c.width())
                elif not cdock.isClosed() and not cdock.isHidden() and cdock.width() > 0:
                    self._widths[dock_id] = self.registry.clamp_width(dock_id, cdock.width())
        return dict(self._widths)

    def nudge_visible_dock_width(self, delta_px: int) -> None:
        for dock_id in self._cdocks:
            if self.is_dock_visible(dock_id):
                spec = self.registry.get(dock_id)
                cur = self._widths.get(dock_id, spec.default_width if spec else 244)
                clamped = self.registry.clamp_width(dock_id, cur + int(delta_px))
                if clamped != cur:
                    self.set_dock_width(dock_id, clamped)
                    self.dock_width_changed.emit(dock_id, clamped)
                return

    def reset_visible_dock_width(self) -> None:
        for dock_id in self._cdocks:
            if self.is_dock_visible(dock_id):
                spec = self.registry.get(dock_id)
                if spec is not None:
                    self.set_dock_width(dock_id, spec.default_width)
                    self.dock_width_changed.emit(dock_id, spec.default_width)
                return

    def save_layout_state(self) -> str:
        """Return base64-encoded PySide6-QtAds layout state (docks, auto-hide, pin, sizes)."""
        raw = bytes(self.manager.saveState())
        if not raw:
            return ""
        return base64.b64encode(raw).decode("ascii")

    def restore_layout_state(self, state_b64: str) -> bool:
        """Restore a previously saved base64 PySide6-QtAds layout state."""
        cleaned = (state_b64 or "").strip()
        if not cleaned:
            return False
        try:
            raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
        except Exception:
            return False
        if not raw:
            return False
        return bool(self.manager.restoreState(QByteArray(raw)))

    def reset_layout(self) -> None:
        """Return every registered dock to its default collapsed Auto-Hide sidebar."""
        sides: set[str] = set()
        for dock_id, cdock in list(self._cdocks.items()):
            spec = self.registry.get(dock_id)
            side = spec.side if spec is not None else "left"
            sides.add(side)
            width = self.registry.clamp_width(
                dock_id,
                spec.default_width if spec is not None else 280,
            )
            self._widths[dock_id] = width
            side_loc = self._sidebar_for_side(side)
            if cdock.isClosed():
                cdock.toggleView(True)
            cdock.setAutoHide(True, side_loc)
            container = cdock.autoHideDockContainer()
            if container is not None:
                container.setSize(width)
                container.collapseView(True)
        for side in sides:
            self._sync_sidebar_order(side)

    def shutdown(self) -> None:
        """Destroy the underlying CDockManager and its hidden overlay windows."""
        self._cdocks.clear()
        self._dock_widgets.clear()
        mgr = getattr(self, "manager", None)
        if mgr is None:
            return
        try:
            import shiboken6

            if shiboken6.isValid(mgr):
                mgr.setStyleSheet("")
                shiboken6.delete(mgr)
        except Exception:
            try:
                mgr.deleteLater()
            except Exception:
                pass
        self.manager = None  # type: ignore[assignment]
