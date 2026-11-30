"""28..112 column configurable workspace grid, draggable tab bar, and widget factory registry."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import ChannelCatalog, eval_alert_rule
from tools.can_dashboard.extensions import WidgetRegistry, default_widget_registry
from tools.can_dashboard.qt_ui.docks import CHANNEL_MIME_TYPE
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.workspace import (
    GRID_COLS,
    GRID_MAX_COLS,
    GRID_MAX_ROWS,
    GridRect,
    TabSpec,
    WidgetSpec,
    Workspace,
    compute_move_layout,
    compute_resize_layout,
    compute_swap_layout,
    grid_cols_for,
)

GRID_MIN_COLS = GRID_COLS
GRID_CELL_PX = 24
GRID_GAP_PX = 6
CELL_STRIDE = GRID_CELL_PX + GRID_GAP_PX


@dataclass
class WidgetRenderContext:
    """Data bundle passed to every widget card on each UI paint tick."""

    controller: object
    catalog: ChannelCatalog | None
    theme: ThemeTokens
    colors: dict[str, str]
    active_page_id: int | None
    replay_active: bool


class WidgetCardBase(QFrame):
    """Base interactive frame for any widget placed on the 28..112 grid."""

    move_started = Signal(str, QPoint)
    move_updated = Signal(str, QPoint)
    move_finished = Signal(str)
    resize_started = Signal(str, QPoint)
    resize_updated = Signal(str, QPoint)
    resize_finished = Signal(str)
    edit_requested = Signal(str)
    duplicate_requested = Signal(str)
    remove_requested = Signal(str)
    selected_changed = Signal(str)
    channel_dropped = Signal(str, str, QPoint)
    options_updated = Signal(str, dict)

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = spec
        self._theme: ThemeTokens = DARK_THEME
        self._selected = False
        self._alert_active = False
        self._dragging = False
        self._resizing = False
        self.setObjectName("WidgetCard")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAcceptDrops(True)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(6, 4, 6, 6)
        self._root.setSpacing(4)

        self._header = QWidget(self)
        self._header.setCursor(Qt.CursorShape.OpenHandCursor)
        hbox = QHBoxLayout(self._header)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(4)

        self._title_label = QLabel(spec.title or spec.type.title())
        self._title_label.setStyleSheet("font-size: 11px; font-weight: 600;")
        hbox.addWidget(self._title_label, 1)

        self._menu_btn = QToolButton(self._header)
        self._menu_btn.setText("...")
        self._menu_btn.setFixedSize(22, 18)
        self._menu_btn.setToolTip("Widget actions")
        self._menu_btn.clicked.connect(self._open_context_menu)
        hbox.addWidget(self._menu_btn)

        self._root.addWidget(self._header)

        self.body = QWidget(self)
        self._root.addWidget(self.body, 1)

        self._grip = QLabel("", self)
        self._grip.setFixedSize(12, 12)
        self._grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._grip.setToolTip("Drag to resize widget")

    def update_spec(self, spec: WidgetSpec) -> None:
        self.spec = spec
        self._title_label.setText(spec.title or spec.type.title())

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_selected(self, selected: bool) -> None:
        if self._selected == selected:
            return
        self._selected = selected
        self.setProperty("selected", "true" if selected else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def set_alert_active(self, active: bool) -> None:
        if self._alert_active == active:
            return
        self._alert_active = active
        self.setProperty("alert", "true" if active else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def evaluate_alerts(self, ctx: WidgetRenderContext) -> bool:
        alerts = self.spec.alerts
        if not alerts:
            return False
        for rule in alerts:
            targets = self.spec.ids if rule.channel == "*" else (rule.channel,)
            for key in targets:
                if ctx.catalog is not None and ctx.catalog.inactive_dynamic_page(
                    key, ctx.active_page_id
                ):
                    continue
                val = ctx.controller.metric_value(key)
                if eval_alert_rule(rule, val):
                    return True
        return False

    def refresh(self, ctx: WidgetRenderContext) -> None:
        """Override in subclasses to repaint live telemetry values."""
        self.set_alert_active(self.evaluate_alerts(ctx))

    def extra_menu_actions(self, menu: QMenu) -> None:
        """Override in subclasses to inject widget-type quick actions."""

    def _open_context_menu(self) -> None:
        menu = QMenu(self)
        edit_act = menu.addAction("Widget Settings...")
        edit_act.triggered.connect(lambda: self.edit_requested.emit(self.spec.id))
        self.extra_menu_actions(menu)
        menu.addSeparator()
        dup_act = menu.addAction("Duplicate")
        dup_act.triggered.connect(lambda: self.duplicate_requested.emit(self.spec.id))
        del_act = menu.addAction("Remove")
        del_act.triggered.connect(lambda: self.remove_requested.emit(self.spec.id))
        menu.exec(self._menu_btn.mapToGlobal(QPoint(0, self._menu_btn.height())))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._grip.move(self.width() - self._grip.width() - 2, self.height() - self._grip.height() - 2)
        self._grip.raise_()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        pen = QPen(QColor(self._theme.muted), 1.2)
        painter.setPen(pen)
        w, h = self.width(), self.height()
        painter.drawLine(w - 9, h - 3, w - 3, h - 9)
        painter.drawLine(w - 5, h - 3, w - 3, h - 5)
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected_changed.emit(self.spec.id)
            pos = event.position().toPoint()
            if pos.x() >= self.width() - 16 and pos.y() >= self.height() - 16:
                self._resizing = True
                self.resize_started.emit(self.spec.id, event.globalPosition().toPoint())
                event.accept()
                return
            if pos.y() <= self._header.height() + 8:
                self._dragging = True
                self._header.setCursor(Qt.CursorShape.ClosedHandCursor)
                self.move_started.emit(self.spec.id, event.globalPosition().toPoint())
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._resizing:
            self.resize_updated.emit(self.spec.id, event.globalPosition().toPoint())
            event.accept()
            return
        if self._dragging:
            self.move_updated.emit(self.spec.id, event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._resizing:
                self._resizing = False
                self.resize_finished.emit(self.spec.id)
                event.accept()
                return
            if self._dragging:
                self._dragging = False
                self._header.setCursor(Qt.CursorShape.OpenHandCursor)
                self.move_finished.emit(self.spec.id)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasFormat(CHANNEL_MIME_TYPE):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasFormat(CHANNEL_MIME_TYPE):
            raw = bytes(event.mimeData().data(CHANNEL_MIME_TYPE)).decode("utf-8", "ignore")
            if raw:
                self.channel_dropped.emit(self.spec.id, raw, event.position().toPoint())
                event.acceptProposedAction()
                return
        super().dropEvent(event)


class PlaceholderWidgetCard(WidgetCardBase):
    """Default lightweight telemetry readout card used until specialized widgets register."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        box = QVBoxLayout(self.body)
        box.setContentsMargins(2, 2, 2, 2)
        box.setSpacing(2)
        self._summary_label = QLabel("")
        self._summary_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._summary_label.setWordWrap(True)
        box.addWidget(self._summary_label, 1)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        lines: list[str] = []
        for key in self.spec.ids[:6]:
            spec = ctx.catalog.get(key) if ctx.catalog is not None else None
            label = spec.label if spec is not None else key
            inactive = (
                ctx.catalog.inactive_dynamic_page(key, ctx.active_page_id)
                if ctx.catalog is not None
                else None
            )
            if inactive is not None:
                lines.append(f"{label}: N/A ({inactive})")
                continue
            val = ctx.controller.metric_value(key)
            if val is None:
                text = "--"
            elif isinstance(val, float):
                digits = spec.digits if spec is not None else 2
                text = f"{val:.0f}" if digits == 0 else f"{val:.{digits}f}"
            else:
                text = str(val)
            unit = f" {spec.unit}" if spec is not None and spec.unit and text != "--" else ""
            lines.append(f"{label}: {text}{unit}")
        if not lines:
            lines.append(f"[{self.spec.type}]")
        self._summary_label.setText("\n".join(lines))


WidgetFactory = Callable[[WidgetSpec, QWidget | None], WidgetCardBase]


class WidgetFactoryRegistry:
    """Maps ``WidgetRegistry`` type IDs to PySide6 widget card factories."""

    def __init__(self, widget_registry: WidgetRegistry | None = None) -> None:
        self.widget_registry = widget_registry or default_widget_registry()
        self._factories: dict[str, WidgetFactory] = {}

    def register(self, type_id: str, factory: WidgetFactory) -> None:
        self._factories[type_id] = factory

    def create(self, spec: WidgetSpec, parent: QWidget | None = None) -> WidgetCardBase:
        factory = self._factories.get(spec.type)
        if factory is not None:
            return factory(spec, parent)
        return PlaceholderWidgetCard(spec, parent)


class WorkspaceTabBar(QFrame):
    """Draggable tab strip with context menu (Rename, Duplicate, Add widget, Delete) and + button."""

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
        self._tabs: tuple[TabSpec, ...] = ()
        self._active_id: str | None = None
        self._buttons: dict[str, QPushButton] = {}
        self._drag_tab_id: str | None = None
        self._drag_start: QPoint | None = None

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 4, 10, 4)
        self._layout.setSpacing(6)

        self._tabs_box = QHBoxLayout()
        self._tabs_box.setSpacing(4)
        self._layout.addLayout(self._tabs_box)

        self.new_tab_btn = QToolButton(self)
        self.new_tab_btn.setText("+")
        self.new_tab_btn.setToolTip("New tab (Alt+T)")
        self.new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        self._layout.addWidget(self.new_tab_btn)

        self._layout.addStretch(1)

        self.add_widget_btn = QPushButton("+ Add Widget")
        self.add_widget_btn.setToolTip("Add a widget to the active tab (Alt+A)")
        self.add_widget_btn.clicked.connect(self.add_widget_requested.emit)
        self._layout.addWidget(self.add_widget_btn)

    def set_tabs(self, tabs: tuple[TabSpec, ...], active_tab_id: str | None) -> None:
        self._tabs = tabs
        self._active_id = active_tab_id
        while self._tabs_box.count():
            item = self._tabs_box.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._buttons.clear()

        for tab in tabs:
            btn = QPushButton(tab.name, self)
            btn.setProperty("active", "true" if tab.id == active_tab_id else "false")
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.clicked.connect(lambda _checked=False, tid=tab.id: self.tab_selected.emit(tid))
            btn.customContextMenuRequested.connect(
                lambda pos, tid=tab.id, b=btn: self._show_tab_menu(tid, b.mapToGlobal(pos))
            )
            btn.installEventFilter(self)
            btn.setProperty("tab_id", tab.id)
            self._tabs_box.addWidget(btn)
            self._buttons[tab.id] = btn
        self.add_widget_btn.setEnabled(bool(tabs))

    def eventFilter(self, obj, event) -> bool:
        tab_id = obj.property("tab_id") if isinstance(obj, QPushButton) else None
        if isinstance(tab_id, str):
            if event.type() == event.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_tab_id = tab_id
                self._drag_start = event.globalPosition().toPoint()
            elif event.type() == event.Type.MouseMove and self._drag_tab_id == tab_id and self._drag_start is not None:
                delta = event.globalPosition().toPoint() - self._drag_start
                if abs(delta.x()) > 24:
                    local_x = self.mapFromGlobal(event.globalPosition().toPoint()).x()
                    target_idx = 0
                    for idx, t in enumerate(self._tabs):
                        b = self._buttons.get(t.id)
                        if b is not None and local_x > b.x() + b.width() / 2:
                            target_idx = idx
                    cur_idx = next((i for i, t in enumerate(self._tabs) if t.id == tab_id), -1)
                    if cur_idx >= 0 and target_idx != cur_idx:
                        self._drag_start = event.globalPosition().toPoint()
                        self.tab_reordered.emit(tab_id, target_idx)
            elif event.type() == event.Type.MouseButtonRelease:
                self._drag_tab_id = None
                self._drag_start = None
        return super().eventFilter(obj, event)

    def _show_tab_menu(self, tab_id: str, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("Rename Tab...", lambda: self.rename_tab_requested.emit(tab_id))
        menu.addAction("Duplicate Tab", lambda: self.duplicate_tab_requested.emit(tab_id))
        menu.addAction("Add Widget...", self.add_widget_requested.emit)
        menu.addSeparator()
        menu.addAction("Delete Tab", lambda: self.delete_tab_requested.emit(tab_id))
        menu.exec(global_pos)


class WorkspaceGridCanvas(QWidget):
    """28..112 column grid canvas backed by ``workspace.py`` collision/swap/resize solvers."""

    layout_committed = Signal(tuple)  # tuple[WidgetSpec, ...]
    edit_widget_requested = Signal(str)
    duplicate_widget_requested = Signal(str)
    remove_widget_requested = Signal(str)
    channel_dropped_on_widget = Signal(str, str, QPoint)
    channel_dropped_on_canvas = Signal(str, int, int)
    widget_options_updated = Signal(str, dict)
    color_pick_requested = Signal(str)
    plot_seek_requested = Signal(float)

    def __init__(
        self,
        factory_registry: WidgetFactoryRegistry,
        scroll_area: QScrollArea,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._factory_registry = factory_registry
        self._scroll_area = scroll_area
        self._theme: ThemeTokens = DARK_THEME
        self._cols = GRID_MIN_COLS
        self._widgets: list[WidgetSpec] = []
        self._cards: dict[str, WidgetCardBase] = {}
        self._selected_id: str | None = None
        self._drop_handlers: dict[str, Callable[[bytes, int, int], None]] = {}

        self._drag_id: str | None = None
        self._drag_origin_global: QPoint | None = None
        self._drag_initial_widgets: list[WidgetSpec] = []
        self._drag_preview_rects: dict[str, GridRect] | None = None
        self._drag_mode: str = ""  # "move" | "resize"
        self._last_pointer_global: QPoint | None = None

        self._autoscroll_timer = QTimer(self)
        self._autoscroll_timer.setInterval(30)
        self._autoscroll_timer.timeout.connect(self._tick_autoscroll)

        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    @property
    def cols(self) -> int:
        return self._cols

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        for card in self._cards.values():
            card.set_theme(theme)
        self.update()

    def set_viewport_width(self, width: int) -> None:
        vp_cols = max(GRID_MIN_COLS, min(GRID_MAX_COLS, max(1, width - 16) // CELL_STRIDE))
        new_cols = grid_cols_for(self._widgets, min_cols=vp_cols)
        if new_cols != self._cols:
            self._cols = new_cols
            self._relayout_cards()

    def set_widgets(self, widgets: tuple[WidgetSpec, ...]) -> None:
        self._widgets = list(widgets)
        keep_ids = {w.id for w in widgets}
        for wid in list(self._cards):
            if wid not in keep_ids:
                card = self._cards.pop(wid)
                card.deleteLater()
        for spec in widgets:
            existing = self._cards.get(spec.id)
            if existing is not None and existing.spec.type == spec.type:
                existing.update_spec(spec)
                continue
            if existing is not None:
                existing.deleteLater()
            card = self._factory_registry.create(spec, self)
            card.set_theme(self._theme)
            card.move_started.connect(self._on_move_started)
            card.move_updated.connect(self._on_move_updated)
            card.move_finished.connect(self._on_drag_finished)
            card.resize_started.connect(self._on_resize_started)
            card.resize_updated.connect(self._on_resize_updated)
            card.resize_finished.connect(self._on_drag_finished)
            card.edit_requested.connect(self.edit_widget_requested.emit)
            card.duplicate_requested.connect(self.duplicate_widget_requested.emit)
            card.remove_requested.connect(self.remove_widget_requested.emit)
            card.selected_changed.connect(self.select_widget)
            card.channel_dropped.connect(self.channel_dropped_on_widget.emit)
            card.options_updated.connect(self.widget_options_updated.emit)
            if hasattr(card, "color_pick_requested"):
                card.color_pick_requested.connect(self.color_pick_requested.emit)
            if hasattr(card, "seek_requested"):
                card.seek_requested.connect(self.plot_seek_requested.emit)
            card.show()
            self._cards[spec.id] = card
        if self._selected_id not in keep_ids:
            self._selected_id = None
        self._relayout_cards()

    def select_widget(self, widget_id: str | None) -> None:
        self._selected_id = widget_id
        for wid, card in self._cards.items():
            card.set_selected(wid == widget_id)

    def card(self, widget_id: str) -> WidgetCardBase | None:
        return self._cards.get(widget_id)

    def refresh_all(self, ctx: WidgetRenderContext) -> None:
        for card in self._cards.values():
            card.refresh(ctx)

    def _rect_to_px(self, rect: GridRect) -> QRect:
        margin = 8
        x = margin + rect.x * CELL_STRIDE
        y = margin + rect.y * CELL_STRIDE
        w = max(GRID_CELL_PX, rect.w * CELL_STRIDE - GRID_GAP_PX)
        h = max(GRID_CELL_PX, rect.h * CELL_STRIDE - GRID_GAP_PX)
        return QRect(x, y, w, h)

    def _px_to_cell(self, pos: QPoint) -> tuple[int, int]:
        col = max(0, min(self._cols - 1, (pos.x() - 8) // CELL_STRIDE))
        row = max(0, min(GRID_MAX_ROWS - 1, (pos.y() - 8) // CELL_STRIDE))
        return col, row

    def _relayout_cards(self) -> None:
        max_bottom = 16
        max_right = self._cols
        for spec in self._widgets:
            rect = (
                self._drag_preview_rects.get(spec.id, spec.rect)
                if self._drag_preview_rects is not None
                else spec.rect
            )
            card = self._cards.get(spec.id)
            if card is not None:
                card.setGeometry(self._rect_to_px(rect))
            max_bottom = max(max_bottom, rect.bottom + 4)
            max_right = max(max_right, rect.right)
        width = max(self._scroll_area.viewport().width(), 16 + max_right * CELL_STRIDE)
        height = max(self._scroll_area.viewport().height(), 16 + max_bottom * CELL_STRIDE)
        self.setMinimumSize(width, height)
        self.resize(width, height)
        self.update()

    def _on_move_started(self, widget_id: str, global_pos: QPoint) -> None:
        self._drag_id = widget_id
        self._drag_mode = "move"
        self._drag_origin_global = global_pos
        self._last_pointer_global = global_pos
        self._drag_initial_widgets = list(self._widgets)
        self._drag_preview_rects = {w.id: w.rect for w in self._widgets}
        card = self._cards.get(widget_id)
        if card is not None:
            card.raise_()
        self._autoscroll_timer.start()

    def _on_move_updated(self, widget_id: str, global_pos: QPoint) -> None:
        if self._drag_id != widget_id or self._drag_origin_global is None:
            return
        self._last_pointer_global = global_pos
        dx_cells = round((global_pos.x() - self._drag_origin_global.x()) / CELL_STRIDE)
        dy_cells = round((global_pos.y() - self._drag_origin_global.y()) / CELL_STRIDE)
        initial = next((w for w in self._drag_initial_widgets if w.id == widget_id), None)
        if initial is None:
            return
        local_ptr = self.mapFromGlobal(global_pos)
        target_swap = None
        for other in self._drag_initial_widgets:
            if other.id == widget_id:
                continue
            other_px = self._rect_to_px(other.rect)
            inner = other_px.adjusted(
                int(other_px.width() * 0.2),
                int(other_px.height() * 0.2),
                -int(other_px.width() * 0.2),
                -int(other_px.height() * 0.2),
            )
            if inner.contains(local_ptr):
                target_swap = other.id
                break

        initial_rects = {w.id: w.rect for w in self._drag_initial_widgets}
        if target_swap is not None:
            target_widget = next(
                (w for w in self._drag_initial_widgets if w.id == target_swap),
                None,
            )
            swapped = (
                compute_swap_layout(
                    initial,
                    target_widget,
                    initial_rects,
                    self._drag_initial_widgets,
                )
                if target_widget is not None
                else None
            )
            if swapped is not None:
                self._drag_preview_rects = swapped
                self._relayout_cards()
                return

        nx = max(0, min(GRID_MAX_COLS - initial.w, initial.x + dx_cells))
        ny = max(0, min(GRID_MAX_ROWS - initial.h, initial.y + dy_cells))
        moved = compute_move_layout(
            initial,
            nx,
            ny,
            initial_rects,
            self._drag_initial_widgets,
        )
        if moved is not None:
            self._drag_preview_rects = moved
            self._relayout_cards()

    def _on_resize_started(self, widget_id: str, global_pos: QPoint) -> None:
        self._drag_id = widget_id
        self._drag_mode = "resize"
        self._drag_origin_global = global_pos
        self._last_pointer_global = global_pos
        self._drag_initial_widgets = list(self._widgets)
        self._drag_preview_rects = {w.id: w.rect for w in self._widgets}
        self._autoscroll_timer.start()

    def _on_resize_updated(self, widget_id: str, global_pos: QPoint) -> None:
        if self._drag_id != widget_id or self._drag_origin_global is None:
            return
        self._last_pointer_global = global_pos
        dw_cells = round((global_pos.x() - self._drag_origin_global.x()) / CELL_STRIDE)
        dh_cells = round((global_pos.y() - self._drag_origin_global.y()) / CELL_STRIDE)
        initial = next((w for w in self._drag_initial_widgets if w.id == widget_id), None)
        if initial is None:
            return
        spec = self._factory_registry.widget_registry.get(initial.type)
        min_w = spec.min_w if spec is not None else 4
        min_h = spec.min_h if spec is not None else 3
        target_w = max(min_w, min(GRID_MAX_COLS - initial.x, initial.w + dw_cells))
        target_h = max(min_h, min(GRID_MAX_ROWS - initial.y, initial.h + dh_cells))
        initial_rects = {w.id: w.rect for w in self._drag_initial_widgets}
        resized = compute_resize_layout(
            initial,
            target_w,
            target_h,
            initial_rects,
            self._drag_initial_widgets,
            registry=self._factory_registry.widget_registry,
        )
        if resized is not None:
            self._drag_preview_rects = resized
            self._relayout_cards()

    def _on_drag_finished(self, widget_id: str) -> None:
        self._autoscroll_timer.stop()
        if self._drag_id != widget_id or self._drag_preview_rects is None:
            self._drag_id = None
            return
        preview = self._drag_preview_rects
        self._drag_id = None
        self._drag_mode = ""
        self._drag_origin_global = None
        self._drag_preview_rects = None
        updated = tuple(
            w.with_rect(preview.get(w.id, w.rect)) for w in self._drag_initial_widgets
        )
        self._widgets = list(updated)
        self._relayout_cards()
        self.layout_committed.emit(updated)

    def _tick_autoscroll(self) -> None:
        if self._drag_id is None or self._last_pointer_global is None:
            return
        vp = self._scroll_area.viewport()
        pt = vp.mapFromGlobal(self._last_pointer_global)
        margin = 36
        step = 18
        vbar = self._scroll_area.verticalScrollBar()
        hbar = self._scroll_area.horizontalScrollBar()
        if pt.y() < margin:
            vbar.setValue(vbar.value() - step)
        elif pt.y() > vp.height() - margin:
            vbar.setValue(vbar.value() + step)
        if pt.x() < margin:
            hbar.setValue(hbar.value() - step)
        elif pt.x() > vp.width() - margin:
            hbar.setValue(hbar.value() + step)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._selected_id is not None:
            target = next((w for w in self._widgets if w.id == self._selected_id), None)
            if target is not None:
                key = event.key()
                dx = -1 if key == Qt.Key.Key_Left else 1 if key == Qt.Key.Key_Right else 0
                dy = -1 if key == Qt.Key.Key_Up else 1 if key == Qt.Key.Key_Down else 0
                if dx or dy:
                    initial_rects = {w.id: w.rect for w in self._widgets}
                    if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                        spec = self._factory_registry.widget_registry.get(target.type)
                        min_w = spec.min_w if spec is not None else 4
                        min_h = spec.min_h if spec is not None else 3
                        nw = max(min_w, min(GRID_MAX_COLS - target.x, target.w + dx))
                        nh = max(min_h, min(GRID_MAX_ROWS - target.y, target.h + dy))
                        rects = compute_resize_layout(
                            target,
                            nw,
                            nh,
                            initial_rects,
                            self._widgets,
                            registry=self._factory_registry.widget_registry,
                        )
                    else:
                        nx = max(0, min(GRID_MAX_COLS - target.w, target.x + dx))
                        ny = max(0, min(GRID_MAX_ROWS - target.h, target.y + dy))
                        rects = compute_move_layout(
                            target, nx, ny, initial_rects, self._widgets
                        )
                    if rects is not None:
                        updated = tuple(w.with_rect(rects.get(w.id, w.rect)) for w in self._widgets)
                        self._widgets = list(updated)
                        self._relayout_cards()
                        self.layout_committed.emit(updated)
                    event.accept()
                    return
        super().keyPressEvent(event)

    def register_drop_handler(
        self, mime_type: str, handler: Callable[[bytes, int, int], None]
    ) -> None:
        """Register an extension drag-and-drop handler on the workspace grid."""
        self._drop_handlers[mime_type] = handler

    def select_widget(self, widget_id: str | None) -> None:
        self._selected_id = widget_id
        for wid, card in self._cards.items():
            card.set_selected(wid == widget_id)
        if widget_id and widget_id in self._cards:
            self._scroll_area.ensureWidgetVisible(self._cards[widget_id])

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime.hasFormat(CHANNEL_MIME_TYPE) or any(
            mime.hasFormat(fmt) for fmt in self._drop_handlers
        ):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        mime = event.mimeData()
        if mime.hasFormat(CHANNEL_MIME_TYPE) or any(
            mime.hasFormat(fmt) for fmt in self._drop_handlers
        ):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        mime = event.mimeData()
        if mime.hasFormat(CHANNEL_MIME_TYPE):
            raw = bytes(mime.data(CHANNEL_MIME_TYPE)).decode("utf-8", "ignore")
            if raw:
                col, row = self._px_to_cell(event.position().toPoint())
                self.channel_dropped_on_canvas.emit(raw, col, row)
                event.acceptProposedAction()
                return
        for fmt, handler in self._drop_handlers.items():
            if mime.hasFormat(fmt):
                col, row = self._px_to_cell(event.position().toPoint())
                handler(bytes(mime.data(fmt)), col, row)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self._theme.bg))
        if self._drag_preview_rects is not None and self._drag_id is not None:
            rect = self._drag_preview_rects.get(self._drag_id)
            if rect is not None:
                px = self._rect_to_px(rect)
                fill = QColor(self._theme.cyan)
                fill.setAlpha(35)
                painter.fillRect(px, fill)
                painter.setPen(QPen(QColor(self._theme.cyan), 1.5, Qt.PenStyle.DashLine))
                painter.drawRect(px)
        painter.end()


class WorkspaceArea(QWidget):
    """Combines WorkspaceTabBar, QScrollArea-hosted 28..112 grid, and empty-workspace prompt."""

    load_preset_requested = Signal()
    new_tab_requested = Signal()

    def __init__(
        self,
        factory_registry: WidgetFactoryRegistry,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        self.tab_bar = WorkspaceTabBar(self)
        self.tab_bar.new_tab_requested.connect(self.new_tab_requested.emit)
        self._layout.addWidget(self.tab_bar)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(False)
        self.canvas = WorkspaceGridCanvas(factory_registry, self.scroll, self)
        self.scroll.setWidget(self.canvas)
        self._layout.addWidget(self.scroll, 1)

        self.empty_state = QFrame(self)
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(10)
        title = QLabel("Empty workspace")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        desc = QLabel(
            "Load the built-in VQ HR Standard preset or create a blank tab to place telemetry widgets."
        )
        desc.setProperty("role", "muted")
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)
        empty_layout.addWidget(title)
        empty_layout.addWidget(desc)
        btn_row = QHBoxLayout()
        btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        btn_row.setSpacing(8)
        self.load_preset_btn = QPushButton("Load Preset...")
        self.load_preset_btn.setProperty("accent", "true")
        self.load_preset_btn.clicked.connect(self.load_preset_requested.emit)
        self.empty_new_tab_btn = QPushButton("New Tab")
        self.empty_new_tab_btn.clicked.connect(self.new_tab_requested.emit)
        btn_row.addWidget(self.load_preset_btn)
        btn_row.addWidget(self.empty_new_tab_btn)
        empty_layout.addLayout(btn_row)
        self.empty_state.hide()
        self._layout.addWidget(self.empty_state, 1)

    def set_theme(self, theme: ThemeTokens) -> None:
        self.canvas.set_theme(theme)

    def sync_workspace(self, workspace: Workspace) -> None:
        self.tab_bar.set_tabs(workspace.tabs, workspace.active_tab_id)
        active = workspace.active_tab
        if active is None:
            self.scroll.hide()
            self.empty_state.show()
            self.canvas.set_widgets(())
        else:
            self.empty_state.hide()
            self.scroll.show()
            self.canvas.set_viewport_width(self.scroll.viewport().width())
            self.canvas.set_widgets(active.widgets)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.canvas.set_viewport_width(self.scroll.viewport().width())
