"""Sidebar rail tabs, drop-zone overlays, panel frames, and dock layout serialization."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

import PySide6QtAds as QtAds
from PySide6.QtCore import QByteArray, QFile, QMimeData, QPoint, QRectF, QSize, Qt, Signal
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
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.e2e import set_e2e_id, set_e2e_ids
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px

if TYPE_CHECKING:
    from collections.abc import Callable

DOCK_MIME_TYPE = "application/x-nulz-dock-id"


def dock_palette(theme: ThemeTokens) -> dict[str, str]:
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
def render_ads_svg(resource_path: str, size: int = 14) -> QIcon:
    """Render a QtAds bundled SVG resource via QSvgRenderer into a HiDPI QIcon.

    Rendering directly via ``QSvgRenderer`` preserves the exact native QtAds
    button glyphs while guaranteeing they never disappear if Qt's ``qsvg``
    imageformat plugin is absent.
    """
    qfile = QFile(resource_path)
    if not qfile.open(QFile.OpenModeFlag.ReadOnly):
        return QIcon()
    data = bytes(qfile.readAll().data())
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
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        renderer.render(painter, QRectF(0.0, 0.0, float(px), float(px)))
        painter.end()
        pm.setDevicePixelRatio(float(scale))
        icon.addPixmap(pm)
    return icon


def extract_dock_id(mime: QMimeData | None) -> str | None:
    if mime is None or not mime.hasFormat(DOCK_MIME_TYPE):
        return None
    raw = bytes(mime.data(DOCK_MIME_TYPE).data()).decode("utf-8", "ignore").strip()
    return raw or None


def start_dock_drag(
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
class DockEntry:
    dock_id: str
    widget: QWidget
    title: str
    icon: QIcon
    side: str
    order: int
    action: QAction


class DockRailTab(QtAds.ads.CPushButton):
    """Native QtAds vertical tab button with drag-to-move and hover support."""

    tab_clicked = Signal(str)
    hovered = Signal(str)
    context_menu_requested = Signal(str, QPoint)

    def __init__(  # noqa: PLR0913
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
        set_e2e_id(self, f"dock.rail_tab.{dock_id}")
        is_rail = True
        is_active = False
        self.setProperty("dockRailTab", is_rail)
        self.setProperty("side", side)
        self.setProperty("activeTab", is_active)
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

    def _on_clicked(self, *, _checked: bool = False) -> None:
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
        return bool(self._active)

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
                start_dock_drag(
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


class DockSideRail(QFrame):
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
        set_e2e_id(self, f"dock.rail.{side}")
        self.setAcceptDrops(True)
        self._theme: ThemeTokens = DARK_THEME
        self._tabs: dict[str, DockRailTab] = {}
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

    def tab_widget(self, dock_id: str) -> DockRailTab | None:
        return self._tabs.get(dock_id)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        pal = dock_palette(theme)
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

    def sync_tabs(self, entries: list[tuple[str, str, QIcon, bool]]) -> None:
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
                tab = DockRailTab(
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
                return idx, int(tab.y())
        if self._order:
            last = self._tabs.get(self._order[-1])
            if last is not None:
                return len(self._order), int(last.y() + last.height())
        return 0, 0

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if extract_dock_id(event.mimeData()) is not None:
            event.acceptProposedAction()
            _, line_y = self._drop_index_for_y(event.position().y())
            self._drop_indicator_y = line_y
            self.update()
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if extract_dock_id(event.mimeData()) is not None:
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
        dock_id = extract_dock_id(event.mimeData())
        self._drop_indicator_y = None
        self.update()
        if dock_id is None:
            event.ignore()
            return
        idx, _ = self._drop_index_for_y(event.position().y())
        event.acceptProposedAction()
        self.dock_dropped.emit(dock_id, self.side, idx)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._drop_indicator_y is not None:
            painter = QPainter(self)
            pal = dock_palette(self._theme)
            y = max(1, min(self.height() - 2, self._drop_indicator_y))
            painter.fillRect(0, y - 1, self.width(), 2, QColor(pal["drop_border"]))
            painter.end()


class DropZoneOverlay(QFrame):
    """Edge drop target shown during dock drags so tabs can move onto an empty side."""

    dock_dropped = Signal(str, str)

    def __init__(self, side: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.side = side
        self.setObjectName(f"DockDropZone_{side}")
        set_e2e_id(self, f"dock.drop_zone.{side}")
        self.setAcceptDrops(True)
        self._theme: ThemeTokens = DARK_THEME
        self._hovered = False
        self._apply_style()
        self.hide()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_style()

    def _apply_style(self) -> None:
        pal = dock_palette(self._theme)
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
        if extract_dock_id(event.mimeData()) is not None:
            self._hovered = True
            self._apply_style()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if extract_dock_id(event.mimeData()) is not None:
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, _event: QDragLeaveEvent) -> None:
        self._hovered = False
        self._apply_style()

    def dropEvent(self, event: QDropEvent) -> None:
        self._hovered = False
        self._apply_style()
        dock_id = extract_dock_id(event.mimeData())
        if dock_id is None:
            event.ignore()
            return
        event.acceptProposedAction()
        self.dock_dropped.emit(dock_id, self.side)


class OverlayResizeHandle(QWidget):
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


class SidePanelHeader(QFrame):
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
        pal = dock_palette(theme)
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
        self.pin_btn.setIcon(render_ads_svg(pin_res, sz))
        self.close_btn.setIcon(render_ads_svg(close_res, sz))
        self.pin_btn.setToolTip("Unpin Sidebar (Auto-Hide)" if self._pinned else "Pin Sidebar")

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
                start_dock_drag(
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


class SidePanelFrame(QFrame):
    """Self-contained panel widget for one side (header, stack, and overlay resize handle)."""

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

        self.resize_handle = OverlayResizeHandle(side, self)
        self.resize_handle.hide()

        col_host = QWidget(self)
        col = QVBoxLayout(col_host)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        self.header = SidePanelHeader(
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
        set_e2e_ids(
            (
                (self, f"dock.panel.{side}"),
                (self.header, f"dock.panel.{side}.header"),
                (self.header.title_label, f"dock.panel.{side}.title"),
                (self.header.pin_btn, f"dock.panel.{side}.pin"),
                (self.header.close_btn, f"dock.panel.{side}.close"),
                (self.resize_handle, f"dock.panel.{side}.resize_handle"),
            )
        )

    def set_header(self, title: str, *, pinned: bool) -> None:
        self.header.set_header(title, pinned=pinned)

    def set_overlay_mode(self, *, overlay: bool) -> None:
        self.resize_handle.setVisible(bool(overlay))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        pal = dock_palette(theme)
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
class SidePane:
    """Physically independent state and widgets for one sidebar side (``left`` or ``right``)."""

    side: str
    rail: DockSideRail
    dock_slot: QWidget
    dock_slot_layout: QVBoxLayout
    panel: SidePanelFrame
    drop_zone: DropZoneOverlay
    pinned: bool = False
    active_dock_id: str | None = None
    width_px: int = 260
