"""Channel catalog dock and DockRegistry-backed extensible dock host."""

from __future__ import annotations

import base64
import json
import math

import PySide6QtAds as QtAds
from PySide6.QtCore import QByteArray, QMimeData, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QContextMenuEvent,
    QDrag,
    QEnterEvent,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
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


def _is_qt_valid(obj: object | None) -> bool:
    """Return True when ``obj`` is a live Qt wrapper whose C++ object still exists."""
    if obj is None:
        return False
    try:
        import shiboken6

        return bool(shiboken6.isValid(obj))
    except Exception:
        return True


def _rail_palette(theme: ThemeTokens) -> dict[str, str]:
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
            "pin_dot": "#8e8e8e",
            "text_idle": theme.muted,
            "text_active": theme.text,
            "splitter_bg": "#242424",
            "title_btn_hover": "rgba(255, 255, 255, 26)",
            "title_btn_press": "rgba(255, 255, 255, 52)",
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
        "pin_dot": "#555555",
        "text_idle": theme.muted,
        "text_active": theme.text,
        "splitter_bg": "#d0d0d0",
        "title_btn_hover": "rgba(0, 0, 0, 18)",
        "title_btn_press": "rgba(0, 0, 0, 36)",
    }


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
        QtAds.CDockManager.eConfigFlag.DockAreaHasTabsMenuButton, False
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
        | QtAds.CDockManager.eAutoHideFlag.AutoHideHasCloseButton
        | QtAds.CDockManager.eAutoHideFlag.AutoHideCloseButtonCollapsesDock
        | QtAds.CDockManager.eAutoHideFlag.AutoHideCloseOnOutsideMouseClick
    )
    _ADS_CONFIGURED = True


class _DockRailTab(QWidget):
    """Persistent vertical sidebar tab button with active highlight and pinned dot."""

    clicked = Signal(str)
    hovered = Signal(str)
    context_menu_requested = Signal(str, QPoint)

    def __init__(
        self,
        dock_id: str,
        side: str,
        title: str,
        icon: QIcon | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.dock_id = dock_id
        self.side = side
        self._title = title
        self._icon = QIcon(icon) if icon is not None else QIcon()
        self._active = False
        self._pinned = False
        self._hovered = False
        self._pressed = False
        self._theme: ThemeTokens = DARK_THEME
        self.setObjectName(f"DockRailTab_{dock_id}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._update_tooltip()
        self.updateGeometry()

    def _font(self) -> QFont:
        f = QFont(self.font())
        f.setPixelSize(scaled_px(11))
        f.setWeight(QFont.Weight.DemiBold if self._active else QFont.Weight.Medium)
        return f

    def _update_tooltip(self) -> None:
        state = "Pinned" if self._pinned else "Auto-Hide"
        self.setToolTip(f"{self._title} ({state})\nClick to show/hide · Right-click for options")

    def set_state(
        self,
        *,
        title: str | None = None,
        icon: QIcon | None = None,
        active: bool | None = None,
        pinned: bool | None = None,
        side: str | None = None,
    ) -> None:
        geo_dirty = False
        paint_dirty = False
        if title is not None and title != self._title:
            self._title = title
            geo_dirty = True
            paint_dirty = True
        if icon is not None:
            had_icon = not self._icon.isNull()
            has_icon = not icon.isNull()
            self._icon = QIcon(icon)
            if had_icon != has_icon:
                geo_dirty = True
            paint_dirty = True
        if active is not None and bool(active) != self._active:
            self._active = bool(active)
            paint_dirty = True
        if pinned is not None and bool(pinned) != self._pinned:
            self._pinned = bool(pinned)
            paint_dirty = True
        if side is not None and side != self.side:
            self.side = side
            paint_dirty = True
        if paint_dirty:
            self._update_tooltip()
            if geo_dirty:
                self.updateGeometry()
            self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.updateGeometry()
        self.update()

    def is_active(self) -> bool:
        return self._active

    def is_pinned(self) -> bool:
        return self._pinned

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self._font())
        text_len = fm.horizontalAdvance(self._title)
        icon_sz = scaled_px(13) if not self._icon.isNull() else 0
        icon_gap = scaled_px(5) if icon_sz > 0 and text_len > 0 else 0
        top_pad = scaled_px(10)
        bottom_pad = scaled_px(12)
        h = max(scaled_px(58), top_pad + icon_sz + icon_gap + text_len + bottom_pad)
        w = scaled_px(28)
        return QSize(w, h)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        self.update()
        self.hovered.emit(self.dock_id)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._pressed:
            self._pressed = False
            inside = self.rect().contains(event.position().toPoint())
            self.update()
            if inside:
                self.clicked.emit(self.dock_id)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.context_menu_requested.emit(self.dock_id, event.globalPos())
        event.accept()

    def paintEvent(self, _event: QPaintEvent) -> None:
        pal = _rail_palette(self._theme)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = self.rect()
        w, h = rect.width(), rect.height()

        # Background fill
        if self._active:
            painter.fillRect(rect, QColor(pal["tab_active_bg"]))
        elif self._hovered:
            if pal["tab_hover_bg"].startswith("rgba("):
                painter.fillRect(rect, QColor(0, 0, 0, 15))
            else:
                painter.fillRect(rect, QColor(pal["tab_hover_bg"]))

        # Outer edge accent strip (2px)
        bar_w = scaled_px(2)
        bar_x = 0 if self.side == "left" else w - bar_w
        if self._active:
            painter.fillRect(QRect(bar_x, 0, bar_w, h), QColor(pal["active_accent"]))
        elif self._hovered:
            painter.fillRect(QRect(bar_x, 0, bar_w, h), QColor(pal["hover_accent"]))

        # Bottom divider line
        painter.setPen(QColor(pal["border"]))
        painter.drawLine(0, h - 1, w - 1, h - 1)

        # Icon + rotated vertical text centered vertically inside tab
        font = self._font()
        painter.setFont(font)
        fm = QFontMetrics(font)
        text_len = fm.horizontalAdvance(self._title)
        has_icon = not self._icon.isNull()
        icon_sz = scaled_px(13) if has_icon else 0
        icon_gap = scaled_px(5) if has_icon and text_len > 0 else 0
        dot_reserve = scaled_px(6) if self._pinned else 0
        content_h = icon_sz + icon_gap + text_len
        y = max(scaled_px(6), (h - dot_reserve - content_h) // 2)

        if has_icon:
            ix = (w - icon_sz) // 2
            mode = QIcon.Mode.Active if (self._active or self._hovered) else QIcon.Mode.Normal
            pm = self._icon.pixmap(QSize(icon_sz, icon_sz), mode, QIcon.State.Off)
            if not pm.isNull():
                painter.drawPixmap(ix, y, icon_sz, icon_sz, pm)
            y += icon_sz + icon_gap

        if self._title:
            painter.save()
            painter.setPen(
                QColor(pal["text_active"] if (self._active or self._hovered) else pal["text_idle"])
            )
            center_x = w / 2.0
            baseline_offset = (fm.ascent() - fm.descent()) / 2.0
            if self.side == "left":
                painter.translate(center_x, float(y))
                painter.rotate(90.0)
                painter.drawText(0, int(round(baseline_offset)), self._title)
            else:
                painter.translate(center_x, float(y + text_len))
                painter.rotate(-90.0)
                painter.drawText(0, int(round(baseline_offset)), self._title)
            painter.restore()

        # Subtle pinned indicator dot near bottom of tab so pinned tabs stay recognizable
        if self._pinned:
            dot_d = max(4, scaled_px(4))
            dot_x = (w - dot_d) // 2
            dot_y = h - dot_d - scaled_px(4)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(
                QColor(pal["text_active"] if self._active else pal["pin_dot"])
            )
            painter.drawEllipse(dot_x, dot_y, dot_d, dot_d)

        painter.end()


class _DockSideRail(QFrame):
    """Persistent vertical rail hosting all registered dock tabs on one side."""

    tab_clicked = Signal(str)
    tab_hovered = Signal(str)
    tab_context_menu = Signal(str, QPoint)

    def __init__(self, side: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.side = side
        self.setObjectName(f"DockSideRail_{side}")
        self._theme: ThemeTokens = DARK_THEME
        self._tabs: dict[str, _DockRailTab] = {}
        self._order: list[str] = []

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
        pal = _rail_palette(theme)
        border_side = "border-right" if self.side == "left" else "border-left"
        self.setStyleSheet(
            f"QFrame#{self.objectName()} {{"
            f" background-color: {pal['rail_bg']};"
            f" border: none;"
            f" {border_side}: 1px solid {pal['border']};"
            f" }}"
        )
        for tab in self._tabs.values():
            tab.set_theme(theme)

    def sync_tabs(
        self,
        entries: list[tuple[str, str, QIcon, bool, bool]],
    ) -> None:
        """Synchronize ordered ``(dock_id, title, icon, active, pinned)`` rail entries."""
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

        for idx, (dock_id, title, icon, active, pinned) in enumerate(entries):
            tab = self._tabs.get(dock_id)
            if tab is None:
                tab = _DockRailTab(dock_id, self.side, title, icon, self)
                tab.set_theme(self._theme)
                tab.clicked.connect(self.tab_clicked.emit)
                tab.hovered.connect(self.tab_hovered.emit)
                tab.context_menu_requested.connect(self.tab_context_menu.emit)
                self._tabs[dock_id] = tab
                self._layout.insertWidget(idx, tab)
            elif needs_reorder:
                self._layout.insertWidget(idx, tab)
            tab.set_state(
                title=title,
                icon=icon,
                active=active,
                pinned=pinned,
                side=self.side,
            )

        self._order = wanted_ids
        self.setVisible(bool(entries))


class DockHost(QWidget):
    """PySide6-QtAds dock manager with persistent side rails and single-slot pinned switching."""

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
        self._theme: ThemeTokens = DARK_THEME
        self._hover_open: bool = bool(hover_open)
        self._widths: dict[str, int] = dict(initial_widths or {})
        self._dock_widgets: dict[str, QWidget] = {}
        self._cdocks: dict[str, QtAds.CDockWidget] = {}
        self._dock_sides: dict[str, str] = {}
        self._dock_icons: dict[str, QIcon] = {}
        self._pinned_docks: set[str] = set()
        self._toggle_actions: dict[str, QAction] = {}
        self._last_visible: dict[str, bool] = {}
        self._syncing: bool = False
        self._center = center
        self._center.setMinimumWidth(240)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._left_rail = _DockSideRail("left", self)
        self._left_rail.tab_clicked.connect(self._on_rail_tab_clicked)
        self._left_rail.tab_hovered.connect(self._on_rail_tab_hovered)
        self._left_rail.tab_context_menu.connect(self._on_rail_tab_context_menu)
        root.addWidget(self._left_rail)

        self.manager = QtAds.CDockManager(self)
        root.addWidget(self.manager, 1)

        self._right_rail = _DockSideRail("right", self)
        self._right_rail.tab_clicked.connect(self._on_rail_tab_clicked)
        self._right_rail.tab_hovered.connect(self._on_rail_tab_hovered)
        self._right_rail.tab_context_menu.connect(self._on_rail_tab_context_menu)
        root.addWidget(self._right_rail)

        self._central_dock = self.manager.createDockWidget("Workspace")
        self._central_dock.setObjectName("Dock_WorkspaceCentral")
        self._central_dock.setFeature(
            QtAds.CDockWidget.DockWidgetFeature.NoTab, True
        )
        self._central_dock.setWidget(center)
        self._central_area = self.manager.setCentralWidget(self._central_dock)
        self._central_area.setAllowedAreas(QtAds.OuterDockAreas)

        self.manager.autoHideWidgetCreated.connect(self._on_auto_hide_created)
        self.manager.dockAreaCreated.connect(self._on_dock_area_created)
        self.manager.dockAreasAdded.connect(self._on_manager_structure_changed)
        self.manager.dockAreasRemoved.connect(self._on_manager_structure_changed)
        self.manager.stateRestored.connect(self._on_state_restored)

        self.set_hover_open(hover_open)
        self.set_theme(DARK_THEME)

    def _sidebar_for_side(self, side: str):
        return QtAds.SideBarLeft if side == "left" else QtAds.SideBarRight

    def _dock_area_for_side(self, side: str):
        return (
            QtAds.LeftDockWidgetArea
            if side == "left"
            else QtAds.RightDockWidgetArea
        )

    def _side_for_dock(self, dock_id: str) -> str:
        side = self._dock_sides.get(dock_id)
        if side in ("left", "right"):
            return side
        spec = self.registry.get(dock_id)
        return spec.side if spec is not None and spec.side in ("left", "right") else "left"

    def rail_for_side(self, side: str) -> _DockSideRail:
        """Return the persistent vertical tab rail widget for ``left`` or ``right``."""
        return self._left_rail if side == "left" else self._right_rail

    def set_hover_open(self, enabled: bool) -> None:
        """Toggle Visual Studio style open-on-hover for Auto-Hide sidebar tabs."""
        self._hover_open = bool(enabled)
        QtAds.CDockManager.setAutoHideConfigFlag(
            QtAds.CDockManager.eAutoHideFlag.AutoHideShowOnMouseOver,
            self._hover_open,
        )

    def _collapse_native_sidebars(self) -> None:
        """Hide QtAds's vanishing built-in left/right Auto-Hide tab strips."""
        mgr = getattr(self, "manager", None)
        if not _is_qt_valid(mgr):
            return
        for loc in (QtAds.SideBarLeft, QtAds.SideBarRight):
            try:
                sb = mgr.autoHideSideBar(loc)
            except Exception:
                sb = None
            if _is_qt_valid(sb):
                sb.setFixedWidth(0)

    def _is_bar_in_auto_hide(self, title_bar: QWidget) -> bool:
        parent = title_bar.parentWidget()
        while parent is not None:
            if parent.metaObject().className() == "ads::CAutoHideDockContainer":
                return True
            parent = parent.parentWidget()
        return False

    def _dock_id_for_title_bar(self, title_bar: QWidget) -> str | None:
        parent = title_bar.parentWidget()
        target_cdock = None
        while parent is not None:
            cname = parent.metaObject().className()
            if cname == "ads::CAutoHideDockContainer":
                try:
                    target_cdock = parent.dockWidget()
                except Exception:
                    target_cdock = None
                break
            if cname == "ads::CDockAreaWidget":
                try:
                    target_cdock = parent.currentDockWidget()
                except Exception:
                    target_cdock = None
                break
            parent = parent.parentWidget()
        if target_cdock is None:
            return None
        for did, cd in self._cdocks.items():
            if cd is target_cdock:
                return did
        return None

    def _style_title_bar(self, bar: QWidget) -> None:
        """Apply crisp QSvgRenderer-backed icons and custom Pin/Hide wiring to a title bar."""
        if not _is_qt_valid(bar):
            return
        t = self._theme
        is_auto_hide = self._is_bar_in_auto_hide(bar)
        btn_sz = scaled_px(22)
        icon_sz = scaled_px(13)

        pin_btn = bar.findChild(QAbstractButton, "dockAreaAutoHideButton")
        if _is_qt_valid(pin_btn):
            pin_btn.setCheckable(False)
            pin_btn.setChecked(False)
            pin_btn.setFixedSize(btn_sz, btn_sz)
            pin_btn.setIconSize(QSize(icon_sz, icon_sz))
            if is_auto_hide:
                pin_btn.setIcon(render_icon("pinTilted", t.muted, icon_sz))
                pin_btn.setToolTip("Pin panel")
            else:
                pin_btn.setIcon(render_icon("pin", t.text, icon_sz))
                pin_btn.setToolTip("Unpin panel (Auto-Hide)")
            if not pin_btn.property("_vq_pin_wired"):
                try:
                    pin_btn.clicked.disconnect()
                except Exception:
                    pass
                pin_btn.clicked.connect(
                    lambda _checked=False, b=bar: self._on_titlebar_pin_clicked(b)
                )
                pin_btn.setProperty("_vq_pin_wired", True)

        close_btn = bar.findChild(QAbstractButton, "dockAreaCloseButton")
        if _is_qt_valid(close_btn):
            close_btn.setFixedSize(btn_sz, btn_sz)
            close_btn.setIconSize(QSize(icon_sz, icon_sz))
            close_btn.setIcon(render_icon("close", t.muted, icon_sz))
            close_btn.setToolTip("Hide panel")
            if not close_btn.property("_vq_close_wired"):
                try:
                    close_btn.clicked.disconnect()
                except Exception:
                    pass
                close_btn.clicked.connect(
                    lambda _checked=False, b=bar: self._on_titlebar_close_clicked(b)
                )
                close_btn.setProperty("_vq_close_wired", True)

        tabs_btn = bar.findChild(QAbstractButton, "tabsMenuButton")
        if _is_qt_valid(tabs_btn):
            tabs_btn.setFixedSize(btn_sz, btn_sz)
            tabs_btn.setIconSize(QSize(icon_sz, icon_sz))
            tabs_btn.setIcon(render_icon("chevronDown", t.muted, icon_sz))

        min_btn = bar.findChild(QAbstractButton, "dockAreaMinimizeButton")
        if _is_qt_valid(min_btn):
            min_btn.setFixedSize(btn_sz, btn_sz)
            min_btn.setIconSize(QSize(icon_sz, icon_sz))
            min_btn.setIcon(render_icon("chevronDown", t.muted, icon_sz))

    def _style_all_title_bars(self) -> None:
        mgr = getattr(self, "manager", None)
        if not _is_qt_valid(mgr):
            return
        for widget in mgr.findChildren(QWidget):
            if widget.metaObject().className() == "ads::CDockAreaTitleBar":
                self._style_title_bar(widget)

    def _on_titlebar_pin_clicked(self, bar: QWidget) -> None:
        did = self._dock_id_for_title_bar(bar)
        if did is not None:
            self.set_dock_pinned(did, not self.is_dock_pinned(did))

    def _on_titlebar_close_clicked(self, bar: QWidget) -> None:
        did = self._dock_id_for_title_bar(bar)
        if did is not None:
            self.set_dock_visible(did, False)

    def set_theme(self, theme: ThemeTokens) -> None:
        """Apply monochrome dock chrome, rail theme, and QSvgRenderer titlebar icons."""
        self._theme = theme
        self._left_rail.set_theme(theme)
        self._right_rail.set_theme(theme)
        mgr = getattr(self, "manager", None)
        if not _is_qt_valid(mgr):
            return
        pal = _rail_palette(theme)
        title_h = scaled_px(29)
        btn_sz = scaled_px(22)
        override = f"""
ads--CDockContainerWidget,
ads--CDockAreaWidget,
ads--CAutoHideDockContainer,
ads--CDockWidget,
QScrollArea#dockWidgetScrollArea {{
    background: {pal["bg"]};
    border: none;
}}
ads--CAutoHideDockContainer[sideBarLocation="1"] {{
    border-right: 1px solid {pal["border"]};
}}
ads--CAutoHideDockContainer[sideBarLocation="2"] {{
    border-left: 1px solid {pal["border"]};
}}
ads--CDockAreaTitleBar {{
    background: {pal["title_bg"]};
    border: none;
    border-bottom: 1px solid {pal["border"]};
    padding: 0px 4px;
    min-height: {title_h}px;
}}
ads--CDockWidgetTab {{
    background: {pal["title_bg"]};
    border: none;
    padding: 4px 8px;
    color: {pal["text_idle"]};
}}
ads--CDockWidgetTab QLabel {{
    color: {pal["text_idle"]};
    font-weight: 500;
}}
ads--CDockWidgetTab:hover {{
    background: {pal["title_bg"]};
    color: {pal["text_active"]};
}}
ads--CDockWidgetTab:hover QLabel {{
    color: {pal["text_active"]};
}}
ads--CDockWidgetTab[activeTab="true"] {{
    background: {pal["title_bg"]};
    border: none;
    color: {pal["text_active"]};
}}
ads--CDockWidgetTab[activeTab="true"] QLabel {{
    color: {pal["text_active"]};
    font-weight: 600;
}}
ads--CAutoHideSideBar {{
    background-color: {pal["rail_bg"]};
    border: none;
    qproperty-spacing: 0;
    padding: 0px;
}}
ads--CAutoHideSideBar[sideBarLocation="1"],
ads--CAutoHideSideBar[sideBarLocation="2"] {{
    max-width: 0px;
    min-width: 0px;
    border: none;
    padding: 0px;
    margin: 0px;
}}
ads--CAutoHideDockContainer ads--CDockAreaTitleBar,
ads--CAutoHideDockContainer ads--CDockAreaWidget[focused="true"] ads--CDockAreaTitleBar {{
    background: {pal["title_bg"]};
    border: none;
    border-bottom: 1px solid {pal["border"]};
    padding: 0px 4px;
    min-height: {title_h}px;
}}
ads--CAutoHideDockContainer #autoHideTitleLabel,
ads--CAutoHideDockContainer ads--CDockAreaTitleBar QLabel {{
    padding-left: 4px;
    color: {pal["text_active"]};
    font-weight: 600;
}}
#tabsMenuButton::menu-indicator {{
    image: none;
}}
ads--CTitleBarButton {{
    min-width: {btn_sz}px;
    max-width: {btn_sz}px;
    min-height: {btn_sz}px;
    max-height: {btn_sz}px;
    padding: 0px;
    margin: 2px 1px;
    border: none;
    border-radius: 4px;
    background: transparent;
}}
ads--CAutoHideDockContainer ads--CTitleBarButton:hover,
ads--CDockAreaTitleBar ads--CTitleBarButton:hover {{
    background: {pal["title_btn_hover"]};
}}
ads--CAutoHideDockContainer ads--CTitleBarButton:pressed,
ads--CDockAreaTitleBar ads--CTitleBarButton:pressed {{
    background: {pal["title_btn_press"]};
}}
ads--CResizeHandle {{
    background: {pal["bg"]};
}}
ads--CAutoHideDockContainer[sideBarLocation="0"] ads--CResizeHandle {{
    border-top: 1px solid {pal["border"]};
}}
ads--CAutoHideDockContainer[sideBarLocation="1"] ads--CResizeHandle {{
    border-left: 1px solid {pal["border"]};
}}
ads--CAutoHideDockContainer[sideBarLocation="2"] ads--CResizeHandle {{
    border-right: 1px solid {pal["border"]};
}}
ads--CAutoHideDockContainer[sideBarLocation="3"] ads--CResizeHandle {{
    border-top: 1px solid {pal["border"]};
}}
#sideTabsContainerWidget {{
    background: transparent;
}}
ads--CDockContainerWidget ads--CDockSplitter::handle {{
    background: {pal["splitter_bg"]};
}}
"""
        mgr.setStyleSheet(override)
        self._collapse_native_sidebars()
        self._style_all_title_bars()
        self._refresh_rails()
        mgr.update()

    def _on_auto_hide_created(self, _container) -> None:
        self._collapse_native_sidebars()
        self._style_all_title_bars()
        if not self._syncing:
            self._reconcile_external_state()

    def _on_dock_area_created(self, area) -> None:
        if _is_qt_valid(area):
            try:
                area.currentChanged.connect(self._on_area_current_changed)
            except Exception:
                pass
        self._style_all_title_bars()
        if not self._syncing:
            self._reconcile_external_state()

    def _on_area_current_changed(self, _idx: int) -> None:
        self._refresh_rails()
        self._emit_visibility_deltas()

    def _on_manager_structure_changed(self) -> None:
        self._collapse_native_sidebars()
        self._style_all_title_bars()
        if not self._syncing:
            self._reconcile_external_state()

    def _on_state_restored(self) -> None:
        self._collapse_native_sidebars()
        self._style_all_title_bars()
        if not self._syncing:
            self._reconcile_external_state()

    def _infer_docked_side(self, cdock: QtAds.CDockWidget, fallback: str) -> str:
        """Infer whether a docked widget sits left or right of the central workspace."""
        if cdock.isAutoHide():
            cont = cdock.autoHideDockContainer()
            if _is_qt_valid(cont):
                loc = cont.sideBarLocation()
                if loc == QtAds.SideBarLeft:
                    return "left"
                if loc == QtAds.SideBarRight:
                    return "right"
            return fallback
        area = cdock.dockAreaWidget()
        if (
            _is_qt_valid(area)
            and _is_qt_valid(self._central_area)
            and area is not self._central_area
            and not cdock.isFloating()
            and area.isVisible()
            and self._central_area.isVisible()
        ):
            try:
                area_x = area.mapTo(self.manager, QPoint(0, 0)).x()
                center_x = self._central_area.mapTo(self.manager, QPoint(0, 0)).x()
                return "right" if area_x > center_x else "left"
            except Exception:
                pass
        return fallback

    def _reconcile_external_state(self) -> None:
        """Sync ``_pinned_docks`` and ``_dock_sides`` after external QtAds changes."""
        for did, cdock in list(self._cdocks.items()):
            if not _is_qt_valid(cdock):
                continue
            if cdock.isAutoHide():
                self._pinned_docks.discard(did)
            else:
                self._pinned_docks.add(did)
            self._dock_sides[did] = self._infer_docked_side(cdock, self._side_for_dock(did))
        self._refresh_rails()
        self._emit_visibility_deltas()

    def _on_cdock_visibility_changed(self, dock_id: str) -> None:
        self._refresh_rails()
        self._emit_visibility_deltas(only_dock_id=dock_id)

    def _emit_visibility_deltas(self, *, only_dock_id: str | None = None) -> None:
        ids = (only_dock_id,) if only_dock_id is not None else tuple(self._cdocks.keys())
        for did in ids:
            if did not in self._cdocks:
                continue
            vis = self.is_dock_visible(did)
            act = self._toggle_actions.get(did)
            if act is not None and act.isChecked() != vis:
                act.blockSignals(True)
                act.setChecked(vis)
                act.blockSignals(False)
            prev = self._last_visible.get(did)
            if prev is None or prev != vis:
                self._last_visible[did] = vis
                self.dock_visibility_changed.emit(did, vis)

    def _ordered_ids_for_side(self, side: str) -> list[str]:
        rows: list[tuple[int, str]] = []
        for did in self._cdocks:
            if self._side_for_dock(did) != side:
                continue
            spec = self.registry.get(did)
            order = spec.order if spec is not None else 100
            rows.append((order, did))
        rows.sort(key=lambda item: (item[0], item[1]))
        return [did for _order, did in rows]

    def _refresh_rails(self) -> None:
        for side, rail in (("left", self._left_rail), ("right", self._right_rail)):
            entries: list[tuple[str, str, QIcon, bool, bool]] = []
            for did in self._ordered_ids_for_side(side):
                cdock = self._cdocks.get(did)
                if not _is_qt_valid(cdock):
                    continue
                icon = self._dock_icons.get(did)
                if icon is None or icon.isNull():
                    icon = cdock.icon()
                entries.append(
                    (
                        did,
                        cdock.windowTitle(),
                        icon,
                        self.is_dock_visible(did),
                        self.is_dock_pinned(did),
                    )
                )
            rail.sync_tabs(entries)

    def _pinned_area_for_side(
        self,
        side: str,
        *,
        exclude_dock_id: str | None = None,
    ) -> QtAds.CDockAreaWidget | None:
        """Return the shared docked ``CDockAreaWidget`` for pinned docks on ``side``."""
        for did, cdock in self._cdocks.items():
            if did == exclude_dock_id or self._side_for_dock(did) != side:
                continue
            if not _is_qt_valid(cdock) or cdock.isAutoHide() or cdock.isFloating():
                continue
            area = cdock.dockAreaWidget()
            if _is_qt_valid(area) and area is not self._central_area:
                return area
        return None

    def _capture_width(self, dock_id: str) -> int:
        spec = self.registry.get(dock_id)
        fallback = spec.default_width if spec is not None else 260
        cdock = self._cdocks.get(dock_id)
        if _is_qt_valid(cdock):
            if cdock.isAutoHide():
                cont = cdock.autoHideDockContainer()
                if _is_qt_valid(cont) and not cont.isHidden() and cont.width() > 0:
                    self._widths[dock_id] = self.registry.clamp_width(dock_id, cont.width())
            else:
                area = cdock.dockAreaWidget()
                if _is_qt_valid(area) and area.isVisible() and area.width() > 0:
                    self._widths[dock_id] = self.registry.clamp_width(dock_id, area.width())
        return self.registry.clamp_width(dock_id, self._widths.get(dock_id, fallback))

    def _collapse_unpinned_overlays(
        self,
        side: str,
        *,
        exclude_dock_id: str | None = None,
    ) -> bool:
        """Collapse open Auto-Hide overlays on ``side``; return True if any collapsed."""
        collapsed_any = False
        for other_id, other_cdock in self._cdocks.items():
            if other_id == exclude_dock_id or self._side_for_dock(other_id) != side:
                continue
            if not _is_qt_valid(other_cdock) or not other_cdock.isAutoHide():
                continue
            cont = other_cdock.autoHideDockContainer()
            if _is_qt_valid(cont) and not cont.isHidden():
                cont.collapseView(True)
                collapsed_any = True
        return collapsed_any

    def _on_rail_tab_clicked(self, dock_id: str) -> None:
        if dock_id not in self._cdocks:
            return
        side = self._side_for_dock(dock_id)
        if self.is_dock_pinned(dock_id):
            if self.is_dock_visible(dock_id):
                # If an unpinned overlay sits on top of this pinned panel, dismiss the overlay first.
                if self._collapse_unpinned_overlays(side):
                    self._refresh_rails()
                    self._emit_visibility_deltas()
                    return
                self.set_dock_visible(dock_id, False)
            else:
                self._collapse_unpinned_overlays(side)
                self.set_dock_visible(dock_id, True)
        else:
            self.toggle_dock(dock_id)

    def _on_rail_tab_hovered(self, dock_id: str) -> None:
        if not self._hover_open:
            return
        if dock_id not in self._cdocks or self.is_dock_pinned(dock_id):
            return
        if not self.is_dock_visible(dock_id):
            self.set_dock_visible(dock_id, True)

    def _on_rail_tab_context_menu(self, dock_id: str, global_pos: QPoint) -> None:
        if dock_id not in self._cdocks:
            return
        menu = QMenu(self)
        pinned = self.is_dock_pinned(dock_id)
        if pinned:
            menu.addAction("Unpin (Auto-Hide)", lambda did=dock_id: self.set_dock_pinned(did, False))
        else:
            menu.addAction("Pin Panel", lambda did=dock_id: self.set_dock_pinned(did, True))
        cur_side = self._side_for_dock(dock_id)
        other_side = "right" if cur_side == "left" else "left"
        other_label = "Right" if other_side == "right" else "Left"
        menu.addAction(
            f"Move to {other_label} Sidebar",
            lambda did=dock_id, s=other_side: self.set_dock_side(did, s),
        )
        if self.is_dock_visible(dock_id):
            menu.addSeparator()
            menu.addAction("Hide Panel", lambda did=dock_id: self.set_dock_visible(did, False))
        menu.exec(global_pos)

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
        self._dock_sides[dock_id] = spec.side if spec.side in ("left", "right") else "left"
        self._dock_icons[dock_id] = QIcon(icon) if icon is not None else QIcon()

        cdock = self.manager.createDockWidget(spec.title)
        cdock.setObjectName(f"Dock_{dock_id}")
        if icon is not None and not icon.isNull():
            cdock.setIcon(icon)
        cdock.setWidget(widget)
        cdock.viewToggled.connect(
            lambda _open, did=dock_id: self._on_cdock_visibility_changed(did)
        )
        cdock.visibilityChanged.connect(
            lambda _vis, did=dock_id: self._on_cdock_visibility_changed(did)
        )
        self._cdocks[dock_id] = cdock

        action = QAction(spec.title, self)
        action.setCheckable(True)
        action.setChecked(bool(visible))
        action.triggered.connect(lambda _chk=False, did=dock_id: self.toggle_dock(did))
        self._toggle_actions[dock_id] = action

        side_loc = self._sidebar_for_side(self._dock_sides[dock_id])
        self._syncing = True
        try:
            container = self.manager.addAutoHideDockWidget(side_loc, cdock)
            if container is not None:
                container.setSize(width)
                container.collapseView(not bool(visible))
            self._collapse_native_sidebars()
            self._style_all_title_bars()
        finally:
            self._syncing = False
        self._last_visible[dock_id] = self.is_dock_visible(dock_id)
        self._refresh_rails()

    def dock_widget(self, dock_id: str) -> QWidget | None:
        return self._dock_widgets.get(dock_id)

    def cdock_widget(self, dock_id: str) -> QtAds.CDockWidget | None:
        return self._cdocks.get(dock_id)

    def all_dock_ids(self) -> tuple[str, ...]:
        return tuple(self._cdocks.keys())

    def toggle_view_action(self, dock_id: str) -> QAction | None:
        return self._toggle_actions.get(dock_id)

    def set_dock_title(self, dock_id: str, title: str) -> None:
        cdock = self._cdocks.get(dock_id)
        if cdock is not None and cdock.windowTitle() != title:
            cdock.setWindowTitle(title)
            act = self._toggle_actions.get(dock_id)
            if act is not None:
                act.setText(title)
            self._refresh_rails()

    def dock_title(self, dock_id: str) -> str:
        cdock = self._cdocks.get(dock_id)
        return cdock.windowTitle() if cdock is not None else ""

    def set_dock_icon(self, dock_id: str, icon: QIcon) -> None:
        self._dock_icons[dock_id] = QIcon(icon)
        cdock = self._cdocks.get(dock_id)
        if cdock is not None:
            cdock.setIcon(icon)
        self._refresh_rails()

    def dock_side(self, dock_id: str) -> str:
        return self._side_for_dock(dock_id)

    def is_dock_pinned(self, dock_id: str) -> bool:
        cdock = self._cdocks.get(dock_id)
        if not _is_qt_valid(cdock):
            return False
        if dock_id in self._pinned_docks:
            return True
        return not cdock.isAutoHide()

    def set_dock_pinned(self, dock_id: str, pinned: bool) -> bool:
        """Pin ``dock_id`` into its side's shared docked slot, or unpin back to Auto-Hide."""
        cdock = self._cdocks.get(dock_id)
        if not _is_qt_valid(cdock):
            return False
        want = bool(pinned)
        side = self._side_for_dock(dock_id)
        width = self._capture_width(dock_id)

        self._syncing = True
        try:
            if want:
                self._pinned_docks.add(dock_id)
                self._collapse_unpinned_overlays(side, exclude_dock_id=dock_id)
                existing_area = self._pinned_area_for_side(side, exclude_dock_id=dock_id)
                if existing_area is not None:
                    was_area_empty = existing_area.openDockWidgetsCount() == 0
                    if cdock.isAutoHide() or cdock.dockAreaWidget() is not existing_area:
                        self.manager.addDockWidgetTabToArea(cdock, existing_area)
                    if cdock.isClosed():
                        cdock.toggleView(True)
                    existing_area.setCurrentDockWidget(cdock)
                    # Keep only the active pinned panel open in the shared area so the
                    # header stays clean and rail switching never duplicates tabs.
                    for other_id, other_cdock in self._cdocks.items():
                        if other_id == dock_id or not _is_qt_valid(other_cdock):
                            continue
                        if (
                            not other_cdock.isAutoHide()
                            and other_cdock.dockAreaWidget() is existing_area
                            and not other_cdock.isClosed()
                        ):
                            other_cdock.toggleView(False)
                    if was_area_empty:
                        self.set_dock_width(dock_id, width)
                else:
                    if cdock.isAutoHide():
                        cdock.setAutoHide(False)
                    if cdock.isClosed():
                        cdock.toggleView(True)
                    self.set_dock_width(dock_id, width)
            else:
                self._pinned_docks.discard(dock_id)
                side_loc = self._sidebar_for_side(side)
                if not cdock.isAutoHide():
                    cdock.setAutoHide(True, side_loc)
                if cdock.isClosed():
                    cdock.toggleView(True)
                cont = cdock.autoHideDockContainer()
                if _is_qt_valid(cont):
                    cont.setSize(width)
                    cont.collapseView(False)
            self._collapse_native_sidebars()
            self._style_all_title_bars()
        finally:
            self._syncing = False

        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def set_dock_side(self, dock_id: str, side: str) -> bool:
        """Move ``dock_id`` between the ``left`` and ``right`` persistent sidebars."""
        if side not in ("left", "right"):
            return False
        cdock = self._cdocks.get(dock_id)
        if not _is_qt_valid(cdock):
            return False
        if self._side_for_dock(dock_id) == side:
            return True

        was_visible = self.is_dock_visible(dock_id)
        was_pinned = self.is_dock_pinned(dock_id)
        width = self._capture_width(dock_id)
        self._dock_sides[dock_id] = side

        self._syncing = True
        try:
            if was_pinned:
                existing_area = self._pinned_area_for_side(side, exclude_dock_id=dock_id)
                if existing_area is not None:
                    self.manager.addDockWidgetTabToArea(cdock, existing_area)
                    if was_visible:
                        cdock.toggleView(True)
                        existing_area.setCurrentDockWidget(cdock)
                        for other_id, other_cdock in self._cdocks.items():
                            if other_id == dock_id or not _is_qt_valid(other_cdock):
                                continue
                            if (
                                not other_cdock.isAutoHide()
                                and other_cdock.dockAreaWidget() is existing_area
                                and not other_cdock.isClosed()
                            ):
                                other_cdock.toggleView(False)
                    else:
                        cdock.toggleView(False)
                else:
                    self.manager.addDockWidget(self._dock_area_for_side(side), cdock)
                    if was_visible:
                        cdock.toggleView(True)
                        self.set_dock_width(dock_id, width)
                    else:
                        cdock.toggleView(False)
            else:
                cdock.setAutoHide(True, self._sidebar_for_side(side))
                cont = cdock.autoHideDockContainer()
                if _is_qt_valid(cont):
                    cont.setSize(width)
                    cont.collapseView(not was_visible)
            self._collapse_native_sidebars()
            self._style_all_title_bars()
        finally:
            self._syncing = False

        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def unregister_dock_widget(self, dock_id: str) -> bool:
        widget = self._dock_widgets.pop(dock_id, None)
        cdock = self._cdocks.pop(dock_id, None)
        self._dock_sides.pop(dock_id, None)
        self._dock_icons.pop(dock_id, None)
        self._pinned_docks.discard(dock_id)
        self._last_visible.pop(dock_id, None)
        act = self._toggle_actions.pop(dock_id, None)
        if act is not None:
            act.deleteLater()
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
        self._refresh_rails()
        return True

    def is_dock_visible(self, dock_id: str) -> bool:
        cdock = self._cdocks.get(dock_id)
        if not _is_qt_valid(cdock) or cdock.isClosed():
            return False
        if cdock.isAutoHide():
            container = cdock.autoHideDockContainer()
            return _is_qt_valid(container) and not container.isHidden()
        area = cdock.dockAreaWidget()
        if _is_qt_valid(area) and area.currentDockWidget() is not cdock:
            return False
        return not cdock.isHidden()

    def set_dock_visible(self, dock_id: str, visible: bool) -> bool:
        cdock = self._cdocks.get(dock_id)
        if not _is_qt_valid(cdock):
            return False
        want = bool(visible)
        side = self._side_for_dock(dock_id)

        self._syncing = True
        try:
            if want:
                if self.is_dock_pinned(dock_id):
                    # Preserve current pinned slot width before switching active panel.
                    shared_width = self._capture_width(dock_id)
                    existing_area = self._pinned_area_for_side(side)
                    if _is_qt_valid(existing_area) and existing_area.isVisible() and existing_area.width() > 0:
                        shared_width = self.registry.clamp_width(dock_id, existing_area.width())

                    if cdock.isAutoHide():
                        self._syncing = False
                        return self.set_dock_pinned(dock_id, True)

                    area = cdock.dockAreaWidget()
                    if existing_area is not None and area is not existing_area:
                        self.manager.addDockWidgetTabToArea(cdock, existing_area)
                        area = existing_area

                    was_collapsed = _is_qt_valid(area) and area.openDockWidgetsCount() == 0
                    if cdock.isClosed():
                        cdock.toggleView(True)
                    if _is_qt_valid(area):
                        area.setCurrentDockWidget(cdock)
                        for other_id, other_cdock in self._cdocks.items():
                            if other_id == dock_id or not _is_qt_valid(other_cdock):
                                continue
                            if (
                                not other_cdock.isAutoHide()
                                and other_cdock.dockAreaWidget() is area
                                and not other_cdock.isClosed()
                            ):
                                other_cdock.toggleView(False)
                    else:
                        cdock.raise_()
                    if was_collapsed:
                        self.set_dock_width(dock_id, shared_width)
                else:
                    if cdock.isClosed():
                        cdock.toggleView(True)
                    self._collapse_unpinned_overlays(side, exclude_dock_id=dock_id)
                    container = cdock.autoHideDockContainer()
                    if _is_qt_valid(container):
                        container.collapseView(False)
            else:
                if cdock.isAutoHide():
                    container = cdock.autoHideDockContainer()
                    if _is_qt_valid(container):
                        container.collapseView(True)
                else:
                    self._capture_width(dock_id)
                    cdock.toggleView(False)
            self._collapse_native_sidebars()
            self._style_all_title_bars()
        finally:
            self._syncing = False

        self._refresh_rails()
        self._emit_visibility_deltas()
        return True

    def toggle_dock(self, dock_id: str) -> bool:
        now_visible = not self.is_dock_visible(dock_id)
        self.set_dock_visible(dock_id, now_visible)
        return self.is_dock_visible(dock_id)

    def set_dock_width(self, dock_id: str, width: int) -> bool:
        cdock = self._cdocks.get(dock_id)
        if not _is_qt_valid(cdock):
            return False
        clamped = self.registry.clamp_width(dock_id, int(width))
        self._widths[dock_id] = clamped
        if cdock.isAutoHide():
            container = cdock.autoHideDockContainer()
            if _is_qt_valid(container):
                container.setSize(clamped)
                return True
        area = cdock.dockAreaWidget()
        if _is_qt_valid(area):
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
                if not _is_qt_valid(cdock):
                    continue
                if cdock.isAutoHide():
                    c = cdock.autoHideDockContainer()
                    if _is_qt_valid(c) and not c.isHidden() and c.width() > 0:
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
        """Return base64-encoded dock layout state (QtAds geometry + pinned/side metadata)."""
        if not _is_qt_valid(self.manager):
            return ""
        ads_raw = bytes(self.manager.saveState())
        if not ads_raw:
            return ""
        payload = {
            "v": 2,
            "ads": base64.b64encode(ads_raw).decode("ascii"),
            "pinned": sorted(did for did in self._pinned_docks if did in self._cdocks),
            "sides": {
                did: self._side_for_dock(did)
                for did in sorted(self._cdocks)
            },
        }
        return base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")

    def restore_layout_state(self, state_b64: str) -> bool:
        """Restore a saved v2 or legacy raw base64 PySide6-QtAds layout state."""
        cleaned = (state_b64 or "").strip()
        if not cleaned or not _is_qt_valid(self.manager):
            return False
        try:
            raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
        except Exception:
            return False
        if not raw:
            return False

        saved_pinned: list[str] | None = None
        saved_sides: dict[str, str] | None = None
        ads_bytes = raw
        if raw.startswith(b"{"):
            try:
                doc = json.loads(raw.decode("utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("ads"), str):
                    ads_bytes = base64.b64decode(doc["ads"].encode("ascii"), validate=True)
                    if isinstance(doc.get("pinned"), list):
                        saved_pinned = [str(x) for x in doc["pinned"]]
                    if isinstance(doc.get("sides"), dict):
                        saved_sides = {
                            str(k): str(v)
                            for k, v in doc["sides"].items()
                            if v in ("left", "right")
                        }
            except Exception:
                return False

        self._syncing = True
        try:
            ok = bool(self.manager.restoreState(QByteArray(ads_bytes)))
            if ok:
                if saved_sides is not None:
                    for did, side in saved_sides.items():
                        if did in self._cdocks:
                            self._dock_sides[did] = side
                if saved_pinned is not None:
                    self._pinned_docks = {did for did in saved_pinned if did in self._cdocks}
                else:
                    self._pinned_docks = {
                        did
                        for did, cd in self._cdocks.items()
                        if _is_qt_valid(cd) and not cd.isAutoHide()
                    }
                for did, cd in self._cdocks.items():
                    if _is_qt_valid(cd) and not cd.isAutoHide():
                        self._pinned_docks.add(did)
                self._collapse_native_sidebars()
                self._style_all_title_bars()
        finally:
            self._syncing = False

        self._refresh_rails()
        self._emit_visibility_deltas()
        return ok

    def reset_layout(self) -> None:
        """Return every registered dock to its default collapsed Auto-Hide sidebar."""
        self._syncing = True
        try:
            self._pinned_docks.clear()
            for dock_id, cdock in list(self._cdocks.items()):
                spec = self.registry.get(dock_id)
                side = spec.side if spec is not None and spec.side in ("left", "right") else "left"
                self._dock_sides[dock_id] = side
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
                if _is_qt_valid(container):
                    container.setSize(width)
                    container.collapseView(True)
            self._collapse_native_sidebars()
            self._style_all_title_bars()
        finally:
            self._syncing = False
        self._refresh_rails()
        self._emit_visibility_deltas()

    def shutdown(self) -> None:
        """Destroy the underlying CDockManager and its hidden overlay windows."""
        self._cdocks.clear()
        self._dock_widgets.clear()
        self._pinned_docks.clear()
        self._dock_sides.clear()
        self._dock_icons.clear()
        self._toggle_actions.clear()
        self._last_visible.clear()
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
