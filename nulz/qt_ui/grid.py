"""28..112 column adaptive workspace grid canvas and scroll container."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui._card_scroll import WorkspaceScrollCoordinator
from nulz.qt_ui._grid_canvas import WorkspaceGridCanvas
from nulz.qt_ui.card_base import (
    COMPACT_WIDGET_TYPES,
    GRID_BASE_ROWS,
    GRID_GAP_PX,
    GRID_MAX_ROW_H,
    GRID_MIN_COLS,
    GRID_MIN_ROW_H,
    GRID_MIN_WIDTH_PX,
    GRID_PAD_X,
    GRID_PAD_Y,
    PlaceholderWidgetCard,
    WidgetCardBase,
    WidgetFactory,
    WidgetFactoryRegistry,
    WidgetRenderContext,
)
from nulz.qt_ui.tab_bar import WorkspaceTabBar
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QResizeEvent

    from nulz.workspace import Workspace

__all__ = [
    "COMPACT_WIDGET_TYPES",
    "GRID_BASE_ROWS",
    "GRID_GAP_PX",
    "GRID_MAX_ROW_H",
    "GRID_MIN_COLS",
    "GRID_MIN_ROW_H",
    "GRID_MIN_WIDTH_PX",
    "GRID_PAD_X",
    "GRID_PAD_Y",
    "PlaceholderWidgetCard",
    "WidgetCardBase",
    "WidgetFactory",
    "WidgetFactoryRegistry",
    "WidgetRenderContext",
    "WorkspaceArea",
    "WorkspaceGridCanvas",
    "WorkspaceTabBar",
]


class WorkspaceArea(QWidget):
    """QScrollArea-hosted 28..112 adaptive grid and empty-workspace / empty-tab prompts."""

    load_preset_requested = Signal()
    new_tab_requested = Signal()
    add_widget_requested = Signal()
    scroll: QScrollArea  # ty: ignore[incompatible-attribute-override]

    def __init__(
        self,
        factory_registry: WidgetFactoryRegistry,
        parent: QWidget | None = None,
        *,
        tab_bar: WorkspaceTabBar | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme: ThemeTokens = DARK_THEME
        self._empty_tab_active: bool = False
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        self._owns_tab_bar = tab_bar is None
        self.tab_bar = tab_bar if tab_bar is not None else WorkspaceTabBar(self)
        self.tab_bar.new_tab_requested.connect(self.new_tab_requested.emit)
        if self._owns_tab_bar:
            self._layout.addWidget(self.tab_bar)

        self._scroll_area = QScrollArea(self)
        self._scroll_area.setObjectName("WorkspaceScroll")
        self._scroll_area.setWidgetResizable(False)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll = self._scroll_area
        self.canvas = WorkspaceGridCanvas(factory_registry, self._scroll_area, self)
        self.canvas.setObjectName("WorkspaceCanvas")
        self._scroll_area.setWidget(self.canvas)
        self._scroll_coordinator = WorkspaceScrollCoordinator(self)
        self._scroll_coordinator.attach_workspace(self, self._scroll_area)
        self._scroll_area.viewport().installEventFilter(self)
        self._scroll_area.verticalScrollBar().installEventFilter(self)
        self._layout.addWidget(self._scroll_area, 1)

        self.empty_tab_banner = self._build_empty_tab_banner()
        self.empty_state = self._build_empty_state()
        self._layout.addWidget(self.empty_state, 1)
        set_ui_ids(
            (
                (self, "workspace.area"),
                (self._scroll_area, "workspace.scroll"),
                (self.canvas, "workspace.canvas"),
                (self.empty_tab_banner, "workspace.empty_tab.banner"),
                (self.empty_tab_add_btn, "workspace.empty_tab.add_btn"),
                (self.empty_state, "workspace.empty.state"),
                (self.load_preset_btn, "workspace.empty.load_preset_btn"),
                (self.empty_new_tab_btn, "workspace.empty.new_tab_btn"),
            )
        )
        self._apply_empty_banner_theme()

    def _build_empty_tab_banner(self) -> QFrame:
        # Empty-tab dashed prompt card centered over the canvas (does not intercept drag-and-drop).
        banner = QFrame(self.canvas)
        banner.setObjectName("EmptyTabBanner")
        banner.setAcceptDrops(False)
        eb_layout = QVBoxLayout(banner)
        eb_layout.setContentsMargins(28, 22, 28, 22)
        eb_layout.setSpacing(8)
        eb_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_tab_title = QLabel('No widgets on "Tab" yet', banner)
        self._empty_tab_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_tab_title.setStyleSheet("font-size: 13px; font-weight: 700; border: none;")
        self._empty_tab_desc = QLabel(
            "Add a gauge, time plot, signal table, bar group, "
            "or drag a channel from the Channels panel.",
            banner,
        )
        self._empty_tab_desc.setProperty("role", "muted")
        self._empty_tab_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_tab_desc.setWordWrap(True)
        self._empty_tab_desc.setStyleSheet("border: none;")
        self.empty_tab_add_btn = QPushButton("Add the first widget", banner)
        self.empty_tab_add_btn.setProperty("accent", "true")
        self.empty_tab_add_btn.clicked.connect(self.add_widget_requested.emit)
        eb_layout.addWidget(self._empty_tab_title)
        eb_layout.addWidget(self._empty_tab_desc)
        eb_btn_row = QHBoxLayout()
        eb_btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        eb_btn_row.addWidget(self.empty_tab_add_btn)
        eb_layout.addLayout(eb_btn_row)
        banner.setFixedSize(370, 146)
        banner.hide()
        return banner

    def _build_empty_state(self) -> QFrame:
        state = QFrame(self)
        empty_layout = QVBoxLayout(state)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(10)
        title = QLabel("Empty workspace")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        desc = QLabel(
            "Load the built-in Demo Preset session "
            "or create a blank tab to place telemetry widgets."
        )
        desc.setProperty("role", "muted")
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)
        empty_layout.addWidget(title)
        empty_layout.addWidget(desc)
        btn_row = QHBoxLayout()
        btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        btn_row.setSpacing(8)
        self.load_preset_btn = QPushButton("Load Session...")
        self.load_preset_btn.setProperty("accent", "true")
        self.load_preset_btn.clicked.connect(self.load_preset_requested.emit)
        self.empty_new_tab_btn = QPushButton("New Tab")
        self.empty_new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        btn_row.addWidget(self.load_preset_btn)
        btn_row.addWidget(self.empty_new_tab_btn)
        empty_layout.addLayout(btn_row)
        state.hide()
        return state

    def _apply_empty_banner_theme(self) -> None:
        t = self._theme
        self.empty_tab_banner.setStyleSheet(
            f"QFrame#EmptyTabBanner {{ background-color: {t.bg}; "
            f"border: 1px dashed {t.line}; border-radius: 4px; }}"
        )
        self._empty_tab_title.setStyleSheet(
            f"color: {t.text}; font-size: {scaled_px(13)}px; font-weight: 700; "
            "border: none; background: transparent;"
        )
        self._empty_tab_desc.setStyleSheet(
            f"color: {t.muted}; font-size: {scaled_px(11)}px; "
            "border: none; background: transparent;"
        )

    def _position_empty_tab_banner(self) -> None:
        if not self._empty_tab_active:
            self.empty_tab_banner.hide()
            return
        vp = self._scroll_area.viewport()
        vw = vp.width()
        vh = max(self.empty_tab_banner.height() + 24, vp.height())
        if self.canvas.height() < vh:
            self.canvas.setMinimumHeight(vh)
            self.canvas.resize(self.canvas.width(), vh)
        x = max(12, (vw - self.empty_tab_banner.width()) // 2)
        y = max(24, (vh - self.empty_tab_banner.height()) // 2)
        self.empty_tab_banner.move(x, y)
        self.empty_tab_banner.show()
        self.empty_tab_banner.raise_()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if (obj is self._scroll_area.viewport() and event.type() == QEvent.Type.Resize) or (
            obj is self._scroll_area.verticalScrollBar()
            and event.type() in (QEvent.Type.Show, QEvent.Type.Hide)
        ):
            self.canvas.set_viewport_width(self._scroll_area.viewport().width())
            self._position_empty_tab_banner()
        return super().eventFilter(obj, event)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.canvas.set_theme(theme)
        self.tab_bar.set_theme(theme)
        self._apply_empty_banner_theme()

    def sync_workspace(self, workspace: Workspace) -> None:
        self.tab_bar.set_tabs(workspace.tabs, workspace.active_tab_id)
        active = workspace.active_tab
        valid_ids = {w.id for tab in workspace.tabs for w in tab.widgets}
        if active is None:
            self._empty_tab_active = False
            self.empty_tab_banner.hide()
            self._scroll_area.hide()
            self.empty_state.show()
            self.canvas.set_widgets((), valid_ids=valid_ids)
        else:
            self.empty_state.hide()
            self._scroll_area.show()
            self.canvas.set_widgets(active.widgets, valid_ids=valid_ids)
            self.canvas.set_viewport_width(self._scroll_area.viewport().width())
            self._empty_tab_active = len(active.widgets) == 0
            if self._empty_tab_active:
                self._empty_tab_title.setText(f'No widgets on "{active.name}" yet')
            self._position_empty_tab_banner()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.canvas.set_viewport_width(self._scroll_area.viewport().width())
        self._position_empty_tab_banner()
