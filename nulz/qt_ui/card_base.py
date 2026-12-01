"""Base widget card frame, render context, placeholder card, and widget factory registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import ChannelCatalog, eval_alert_rule
from tools.can_dashboard.extensions import WidgetRegistry, default_widget_registry
from tools.can_dashboard.qt_ui.docks import CHANNEL_MIME_TYPE
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens
from tools.can_dashboard.workspace import GRID_COLS, WidgetSpec

GRID_MIN_COLS = GRID_COLS
GRID_MIN_WIDTH_PX = 1060
GRID_BASE_ROWS = 26
GRID_MIN_ROW_H = 18.0
GRID_MAX_ROW_H = 34.0
GRID_GAP_PX = 4
GRID_PAD_X = 6
GRID_PAD_Y = 3
COMPACT_WIDGET_TYPES = frozenset({"instrument", "scale"})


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
    type_change_requested = Signal(str, str)
    color_pick_requested = Signal(str)

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = spec
        self._theme: ThemeTokens = DARK_THEME
        self._selected = False
        self._alert_active = False
        self._dragging = False
        self._resizing = False
        self._is_compact = spec.type in COMPACT_WIDGET_TYPES
        self._title_accent: str | None = None

        self.setObjectName("WidgetCard")
        self.setProperty("compact", "true" if self._is_compact else "false")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAcceptDrops(True)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(1, 1, 1, 1)
        self._root.setSpacing(0)

        self._header = QWidget(self)
        self._header.setObjectName("WidgetHead")
        self._header.setProperty("compact", "true" if self._is_compact else "false")
        self._header.setFixedHeight(19 if self._is_compact else 23)
        self._header.setCursor(Qt.CursorShape.OpenHandCursor)

        hbox = QHBoxLayout(self._header)
        hbox.setContentsMargins(8 if self._is_compact else 9, 0, 4, 0)
        hbox.setSpacing(4)

        self._title_label = QLabel(self._format_title(spec))
        self._title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        hbox.addWidget(self._title_label, 1)

        self._menu_btn = QToolButton(self._header)
        self._menu_btn.setObjectName("WidgetMenuBtn")
        self._menu_btn.setText("\u00b7\u00b7\u00b7")
        self._menu_btn.setFixedSize(20, 16)
        self._menu_btn.setToolTip("Widget actions")
        self._menu_btn.clicked.connect(self._open_context_menu)
        hbox.addWidget(self._menu_btn)

        self._root.addWidget(self._header)

        self.body = QWidget(self)
        self._root.addWidget(self.body, 1)

        self._grip = QLabel("", self)
        self._grip.setFixedSize(11, 11)
        self._grip.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self._grip.setToolTip("Drag to resize widget")

        self._apply_title_style()

    def _format_title(self, spec: WidgetSpec) -> str:
        raw = spec.title or spec.type.title()
        return raw.upper() if self._is_compact else raw

    def _apply_title_style(self) -> None:
        if self._is_compact:
            color = (
                self._theme.red
                if self._alert_active
                else (self._title_accent or self._theme.cyan)
            )
            self._title_label.setStyleSheet(
                f"color: {color}; font-family: {MONO_CSS}; "
                "font-size: 10px; font-weight: 600; letter-spacing: 0.4px;"
            )
        else:
            color = self._theme.red if self._alert_active else self._theme.text
            self._title_label.setStyleSheet(
                f"color: {color}; font-size: 12px; font-weight: 600;"
            )

    def set_title_color(self, color_hex: str | None) -> None:
        if color_hex != self._title_accent:
            self._title_accent = color_hex
            self._apply_title_style()

    def update_spec(self, spec: WidgetSpec) -> None:
        self.spec = spec
        self._title_label.setText(self._format_title(spec))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_title_style()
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
        self._apply_title_style()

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
        before_count = len(menu.actions())
        self.extra_menu_actions(menu)
        if len(menu.actions()) > before_count:
            menu.insertSeparator(menu.actions()[before_count])
        menu.addSeparator()
        dup_act = menu.addAction("Duplicate")
        dup_act.triggered.connect(lambda: self.duplicate_requested.emit(self.spec.id))
        del_act = menu.addAction("Remove")
        del_act.triggered.connect(lambda: self.remove_requested.emit(self.spec.id))
        menu.exec(self._menu_btn.mapToGlobal(QPoint(0, self._menu_btn.height())))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._grip.move(
            self.width() - self._grip.width() - 1,
            self.height() - self._grip.height() - 1,
        )
        self._grip.raise_()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        grip_color = QColor(self._theme.muted)
        grip_color.setAlpha(130)
        painter.setPen(QPen(grip_color, 1.4))
        w, h = self.width(), self.height()
        painter.drawLine(w - 8, h - 3, w - 3, h - 3)
        painter.drawLine(w - 3, h - 8, w - 3, h - 3)
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected_changed.emit(self.spec.id)
            pos = event.position().toPoint()
            if pos.x() >= self.width() - 14 and pos.y() >= self.height() - 14:
                self._resizing = True
                self.resize_started.emit(self.spec.id, event.globalPosition().toPoint())
                event.accept()
                return
            if pos.y() <= self._header.height() + 4:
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
        box.setContentsMargins(6, 4, 6, 4)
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
