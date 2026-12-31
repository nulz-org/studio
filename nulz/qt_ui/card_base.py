"""Base widget card frame, render context, placeholder card, and widget factory registry."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QEnterEvent,
    QFont,
    QHideEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
    QWheelEvent,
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

from nulz.channels import ChannelCatalog, evaluate_alert_rules
from nulz.extensions import WidgetRegistry, default_widget_registry
from nulz.qt_ui._card_scroll import (
    CardScrollWatcher,
    WorkspaceScrollCoordinator,
    resolve_scroll_coordinator,
)
from nulz.qt_ui.docks import CHANNEL_MIME_TYPE
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    scaled_px,
)
from nulz.qt_ui.ui_ids import set_ui_id, set_ui_ids
from nulz.workspace import GRID_COLS, WidgetSpec

if TYPE_CHECKING:
    from nulz.controller import DashboardController

GRID_MIN_COLS = GRID_COLS
GRID_MIN_WIDTH_PX = 1060
GRID_BASE_ROWS = 26
GRID_MIN_ROW_H = 18.0
GRID_MAX_ROW_H = 34.0
GRID_GAP_PX = 4
GRID_PAD_X = 6
GRID_PAD_Y = 3
COMPACT_WIDGET_TYPES = frozenset({"instrument", "scale"})
QUICK_CLOSE_WIDGET_TYPES = frozenset({"rom3d", "rom2d", "romparams"})


class _EdgeResizeHandle(QWidget):
    """Thin invisible resize handle along a card edge or corner."""

    _CURSORS: ClassVar[dict[str, Qt.CursorShape]] = {
        "l": Qt.CursorShape.SizeHorCursor,
        "r": Qt.CursorShape.SizeHorCursor,
        "t": Qt.CursorShape.SizeVerCursor,
        "b": Qt.CursorShape.SizeVerCursor,
        "tl": Qt.CursorShape.SizeFDiagCursor,
        "br": Qt.CursorShape.SizeFDiagCursor,
        "tr": Qt.CursorShape.SizeBDiagCursor,
        "bl": Qt.CursorShape.SizeBDiagCursor,
    }

    def __init__(self, card: WidgetCardBase, edge: str) -> None:
        super().__init__(card)
        self._card = card
        self._edge = edge
        self._active = False
        self.setCursor(self._CURSORS[edge])
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, on=True)

    @property
    def is_active(self) -> bool:
        return self._active

    def paintEvent(self, _event: QPaintEvent) -> None:
        return

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._active = True
            self._card.selected_changed.emit(self._card.spec.id)
            self._card.resize_started.emit(
                self._card.spec.id, event.globalPosition().toPoint(), self._edge
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._active:
            self._card.resize_updated.emit(self._card.spec.id, event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._active:
            self._active = False
            self._card.resize_finished.emit(self._card.spec.id)
            event.accept()
            return
        super().mouseReleaseEvent(event)


@dataclass
class WidgetRenderContext:
    """Data bundle passed to every widget card on each UI paint tick."""

    controller: DashboardController
    catalog: ChannelCatalog | None
    theme: ThemeTokens
    colors: dict[str, str]
    replay_active: bool


def base_metric_value(controller: DashboardController, key: str) -> object:
    """Fetch canonical base-unit value for alert evaluation (fallback for test stubs)."""
    try:
        return controller.metric_value(key, convert_units=False)
    except TypeError:
        return controller.metric_value(key)


def display_threshold_value(controller: DashboardController, key: str, base_value: float) -> float:
    """Convert a base-unit threshold or axis limit into active display units."""
    fn = getattr(controller, "convert_display_value", None)
    if callable(fn):
        return float(fn(key, base_value))
    return float(base_value)


class _ElidedTitleLabel(QLabel):
    """Single-line card header title that stays tight to its text and elides when constrained."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._color: QColor | None = None
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    def set_text_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(min(24, base.width()), base.height())

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        pen_col = (
            self._color if self._color is not None else self.palette().color(self.foregroundRole())
        )
        painter.setPen(pen_col)
        rect = self.contentsRect()
        elided = self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideRight, max(1, rect.width())
        )
        painter.drawText(rect, int(self.alignment()), elided)
        painter.end()


class WidgetCardBase(QFrame):
    """Base interactive frame for any widget placed on the 28..112 grid."""

    move_started = Signal(str, QPoint)
    move_updated = Signal(str, QPoint)
    move_finished = Signal(str)
    resize_started = Signal(str, QPoint, str)
    resize_updated = Signal(str, QPoint)
    resize_finished = Signal(str)
    edit_requested = Signal(str)
    duplicate_requested = Signal(str)
    remove_requested = Signal(str)
    quick_close_requested = Signal(str)
    selected_changed = Signal(str)
    channel_dropped = Signal(str, str, QPoint)
    options_updated = Signal(str, dict)
    type_change_requested = Signal(str, str)
    color_pick_requested = Signal(str)
    collapse_toggled = Signal(str)

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = spec
        self._theme: ThemeTokens = DARK_THEME
        self._selected = False
        self._alert_active = False
        self._dragging = False
        self._resizing = False
        self._is_compact = spec.type in COMPACT_WIDGET_TYPES
        self._card_collapsed = bool(spec.options.get("collapsed", False))
        self._title_accent: str | None = None
        self._nulz_factory_ref: WidgetFactory | None = None
        self._standalone_scroll_coordinator = WorkspaceScrollCoordinator(self)

        self.setObjectName("WidgetCard")
        self.setProperty("compact", "true" if self._is_compact else "false")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAcceptDrops(True)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(1, 1, 1, 1)
        self._root.setSpacing(0)

        self._header = self._build_header(spec)
        self._root.addWidget(self._header)

        self.body = QWidget(self)
        self._root.addWidget(self.body, 1)
        self._scroll_watcher = CardScrollWatcher(self, self.body, self._resolve_scroll_coordinator)

        # All-edge + all-corner resize handles overlaid along the card perimeter.
        self._resize_handles: dict[str, _EdgeResizeHandle] = {
            edge: _EdgeResizeHandle(self, edge)
            for edge in ("l", "r", "t", "b", "tl", "tr", "bl", "br")
        }
        for edge, handle in self._resize_handles.items():
            set_ui_id(handle, f"card.{spec.id}.resize.{edge}")
            handle.hide()
        self._grip = self._resize_handles["br"]
        self._grip.setToolTip("Drag any edge or corner to resize widget")
        set_ui_ids(
            (
                (self, f"card.{spec.id}"),
                (self._header, f"card.{spec.id}.header"),
                (self._title_label, f"card.{spec.id}.title"),
                (self.body, f"card.{spec.id}.body"),
                (self._collapse_btn, f"card.{spec.id}.collapse"),
                (self._menu_btn, f"card.{spec.id}.menu"),
                (self._close_btn, f"card.{spec.id}.close"),
            )
        )

        self._apply_title_style()
        self._apply_collapsed_state()

    def set_factory_ref(self, factory: WidgetFactory | None) -> None:
        """Record the factory that created this card for live-replacement tracking."""
        self._nulz_factory_ref = factory

    @property
    def factory_ref(self) -> WidgetFactory | None:
        return self._nulz_factory_ref

    @property
    def header_height(self) -> int:
        return self._header.height()

    @property
    def theme(self) -> ThemeTokens:
        return self._theme

    def _build_header(self, spec: WidgetSpec) -> QWidget:
        header = QWidget(self)
        header.setObjectName("WidgetHead")
        header.setProperty("compact", "true" if self._is_compact else "false")
        header.setFixedHeight(20 if self._is_compact else 26)
        header.setCursor(Qt.CursorShape.OpenHandCursor)

        hbox = QHBoxLayout(header)
        hbox.setContentsMargins(
            8 if self._is_compact else 9,
            0,
            5,
            0 if self._is_compact else 1,
        )
        hbox.setSpacing(5)

        self._title_label = _ElidedTitleLabel(self._format_title(spec), header)
        hbox.addWidget(self._title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        hbox.addStretch(1)

        self._collapse_btn = QToolButton(header)
        self._collapse_btn.setObjectName("WidgetMenuBtn")
        self._collapse_btn.setFixedSize(18, 18)
        self._collapse_btn.setIconSize(QSize(11, 11))
        self._collapse_btn.setCursor(Qt.CursorShape.ArrowCursor)
        self._collapse_btn.setToolTip("Collapse widget")
        self._collapse_btn.clicked.connect(
            lambda _c=False: self.collapse_toggled.emit(self.spec.id)
        )
        hbox.addWidget(self._collapse_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._menu_btn = QToolButton(header)
        self._menu_btn.setObjectName("WidgetMenuBtn")
        self._menu_btn.setFixedSize(20, 18)
        self._menu_btn.setIconSize(QSize(14, 14))
        self._menu_btn.setCursor(Qt.CursorShape.ArrowCursor)
        self._menu_btn.setToolTip("Widget actions")
        self._menu_btn.clicked.connect(self._open_context_menu)
        hbox.addWidget(self._menu_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._close_btn: QToolButton | None = None
        if spec.type in QUICK_CLOSE_WIDGET_TYPES:
            self._close_btn = QToolButton(header)
            self._close_btn.setObjectName("WidgetMenuBtn")
            self._close_btn.setFixedSize(18, 18)
            self._close_btn.setIconSize(QSize(11, 11))
            self._close_btn.setCursor(Qt.CursorShape.ArrowCursor)
            self._close_btn.setToolTip("Close widget (Ctrl+W)")
            self._close_btn.clicked.connect(
                lambda _c=False: self.quick_close_requested.emit(self.spec.id)
            )
            hbox.addWidget(self._close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        return header

    @property
    def is_collapsed(self) -> bool:
        return self._card_collapsed

    def _apply_collapsed_state(self) -> None:
        self.body.setVisible(not self._card_collapsed)
        prop_val = "true" if self._card_collapsed else "false"
        self.setProperty("collapsed", prop_val)
        self._header.setProperty("collapsed", prop_val)
        self._header.style().unpolish(self._header)
        self._header.style().polish(self._header)
        ico_col = scaled_px(11)
        self._collapse_btn.setFixedSize(scaled_px(18), scaled_px(18))
        self._collapse_btn.setIconSize(QSize(ico_col, ico_col))
        self._collapse_btn.setIcon(
            render_icon(
                "right" if self._card_collapsed else "down",
                self._theme.muted,
                ico_col,
            )
        )
        self._collapse_btn.setToolTip(
            "Expand widget" if self._card_collapsed else "Collapse widget"
        )
        if self._card_collapsed:
            for edge in ("t", "b", "tl", "tr", "bl", "br"):
                h = self._resize_handles.get(edge)
                if h is not None and not h.is_active:
                    h.hide()
        self.update()

    def _format_title(self, spec: WidgetSpec) -> str:
        raw = spec.title or spec.type.title()
        return raw.upper() if self._is_compact else raw

    def _apply_title_style(self) -> None:
        self._header.setFixedHeight(scaled_px(20 if self._is_compact else 26))
        if self._is_compact:
            color = (
                self._theme.red if self._alert_active else (self._title_accent or self._theme.cyan)
            )
            font = QFont(MONO_FONT_FAMILIES[0])
            font.setStyleHint(QFont.StyleHint.Monospace)
            font.setPixelSize(scaled_px(10))
            font.setWeight(QFont.Weight.DemiBold)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.4)
            self._title_label.setFont(font)
            self._title_label.set_text_color(color)
        else:
            color = self._theme.red if self._alert_active else self._theme.text
            font = QFont(self.font())
            font.setPixelSize(scaled_px(13))
            font.setWeight(QFont.Weight.Bold)
            self._title_label.setFont(font)
            self._title_label.set_text_color(color)
        ico_menu = scaled_px(14)
        self._menu_btn.setFixedSize(scaled_px(20), scaled_px(18))
        self._menu_btn.setIconSize(QSize(ico_menu, ico_menu))
        self._menu_btn.setIcon(render_icon("ellipsis", self._theme.muted, ico_menu))
        ico_col = scaled_px(11)
        self._collapse_btn.setFixedSize(scaled_px(18), scaled_px(18))
        self._collapse_btn.setIconSize(QSize(ico_col, ico_col))
        self._collapse_btn.setIcon(
            render_icon(
                "right" if self._card_collapsed else "down",
                self._theme.muted,
                ico_col,
            )
        )
        if self._close_btn is not None:
            ico_close = scaled_px(11)
            self._close_btn.setFixedSize(scaled_px(18), scaled_px(18))
            self._close_btn.setIconSize(QSize(ico_close, ico_close))
            self._close_btn.setIcon(render_icon("close", self._theme.muted, ico_close))

    def _update_title_color_only(self) -> None:
        if self._is_compact:
            color = (
                self._theme.red if self._alert_active else (self._title_accent or self._theme.cyan)
            )
        else:
            color = self._theme.red if self._alert_active else self._theme.text
        self._title_label.set_text_color(color)

    def set_title_color(self, color_hex: str | None) -> None:
        if color_hex != self._title_accent:
            self._title_accent = color_hex
            self._update_title_color_only()

    def update_spec(self, spec: WidgetSpec) -> None:
        self.spec = spec
        self._title_label.setText(self._format_title(spec))
        new_collapsed = bool(spec.options.get("collapsed", False))
        if new_collapsed != self._card_collapsed:
            self._card_collapsed = new_collapsed
            self._apply_collapsed_state()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_title_style()
        self._apply_collapsed_state()

    def set_selected(self, selected: bool) -> None:  # noqa: FBT001
        if self._selected == selected:
            return
        self._selected = selected
        self.setProperty("selected", "true" if selected else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def set_alert_active(self, active: bool) -> None:  # noqa: FBT001
        if self._alert_active == active:
            return
        self._alert_active = active
        self.setProperty("alert", "true" if active else "false")
        self.style().unpolish(self)
        self.style().polish(self)
        self._update_title_color_only()

    def evaluate_alerts(self, ctx: WidgetRenderContext) -> bool:
        return evaluate_alert_rules(
            self.spec.alerts,
            lambda key: base_metric_value(ctx.controller, key),
            widget_channels=self.spec.ids,
            mode=self.spec.alert_mode,
        )

    def refresh(self, ctx: WidgetRenderContext) -> None:
        """Override in subclasses to repaint live telemetry values."""
        self.set_alert_active(self.evaluate_alerts(ctx))

    def pending_refresh_deadline(self) -> float | None:
        """Return monotonic timestamp when this card next needs a refresh without new data.

        Returns ``None`` when up to date with no throttled refresh or active hysteresis
        (including sample-driven cards such as ``AccelTimersWidgetCard``), ``0.0`` if a
        custom card requires continuous wall-clock refreshes without new samples, or a
        future monotonic deadline when a deferred update or shrink hysteresis is due.
        """
        return None

    def extra_menu_actions(self, menu: QMenu) -> None:
        """Override in subclasses to inject widget-type quick actions."""

    def _open_context_menu(self) -> None:
        menu = QMenu(self)
        edit_act = menu.addAction("Widget Settings...")
        edit_act.triggered.connect(lambda: self.edit_requested.emit(self.spec.id))
        col_act = menu.addAction("Expand widget" if self._card_collapsed else "Collapse widget")
        col_act.triggered.connect(lambda: self.collapse_toggled.emit(self.spec.id))
        before_count = len(menu.actions())
        self.extra_menu_actions(menu)
        if len(menu.actions()) > before_count:
            menu.insertSeparator(menu.actions()[before_count])
        menu.addSeparator()
        agent_plugin = getattr(self.window(), "agent_plugin", None)
        if agent_plugin is not None:

            def _attach_widget() -> None:
                from nulz.qt_ui.agent.element_picker import (  # noqa: PLC0415
                    build_widget_attachment,
                )

                agent_plugin.attach_to_chat(build_widget_attachment(self))

            menu.addAction("Attach to AI Chat", _attach_widget)
            menu.addSeparator()
        dup_act = menu.addAction("Duplicate")
        dup_act.triggered.connect(lambda: self.duplicate_requested.emit(self.spec.id))
        del_act = menu.addAction("Remove")
        del_act.triggered.connect(lambda: self.remove_requested.emit(self.spec.id))
        menu.exec(self._menu_btn.mapToGlobal(QPoint(0, self._menu_btn.height())))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        w, h = self.width(), self.height()
        e = 4
        c = 11
        self._resize_handles["l"].setGeometry(0, c, e, max(1, h - 2 * c))
        self._resize_handles["r"].setGeometry(max(0, w - e), c, e, max(1, h - 2 * c))
        self._resize_handles["t"].setGeometry(c, 0, max(1, w - 2 * c), e)
        self._resize_handles["b"].setGeometry(c, max(0, h - e), max(1, w - 2 * c), e)
        self._resize_handles["tl"].setGeometry(0, 0, c, c)
        self._resize_handles["tr"].setGeometry(max(0, w - c), 0, c, c)
        self._resize_handles["bl"].setGeometry(0, max(0, h - c), c, c)
        self._resize_handles["br"].setGeometry(max(0, w - c), max(0, h - c), c, c)
        for handle in self._resize_handles.values():
            handle.raise_()

    def _set_resize_handles_visible(self, *, visible: bool) -> None:
        for edge, handle in self._resize_handles.items():
            if visible and self._card_collapsed and edge not in ("l", "r"):
                if not handle.is_active and handle.isVisible():
                    handle.hide()
                continue
            if visible:
                if not handle.isVisible():
                    handle.show()
                    handle.raise_()
            elif not handle.is_active and handle.isVisible():
                handle.hide()

    def _resolve_scroll_coordinator(self) -> WorkspaceScrollCoordinator:
        return resolve_scroll_coordinator(self, self._standalone_scroll_coordinator)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._scroll_watcher.sync_descendants()

    def enterEvent(self, event: QEnterEvent) -> None:
        super().enterEvent(event)
        self._scroll_watcher.sync_descendants()
        self._set_resize_handles_visible(visible=True)

    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        self._standalone_scroll_coordinator.reset()
        if not any(h.is_active for h in self._resize_handles.values()):
            self._set_resize_handles_visible(visible=False)

    def hideEvent(self, event: QHideEvent) -> None:
        self._standalone_scroll_coordinator.reset()
        super().hideEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        """Keep active inner scroll isolated; hand off fresh boundary scrolls to parent."""
        self._scroll_watcher.watch_at(event.position().toPoint())
        if self._resolve_scroll_coordinator().should_accept_card_wheel(self, event):
            event.accept()
            return
        super().wheelEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._card_collapsed:
            return
        painter = QPainter(self)
        grip_color = QColor(self._theme.muted)
        grip_color.setAlpha(130)
        painter.setPen(QPen(grip_color, 1.4))
        w, h = self.width(), self.height()
        painter.drawLine(w - 8, h - 3, w - 3, h - 3)
        painter.drawLine(w - 3, h - 8, w - 3, h - 3)
        painter.end()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and event.position().y() <= self._header.height() + 4
        ):
            self.collapse_toggled.emit(self.spec.id)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected_changed.emit(self.spec.id)
            pos = event.position().toPoint()
            if (
                not self._card_collapsed
                and pos.x() >= self.width() - 14
                and pos.y() >= self.height() - 14
            ):
                self._resizing = True
                self.resize_started.emit(self.spec.id, event.globalPosition().toPoint(), "br")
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

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasFormat(CHANNEL_MIME_TYPE):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasFormat(CHANNEL_MIME_TYPE):
            raw = bytes(event.mimeData().data(CHANNEL_MIME_TYPE).data()).decode("utf-8", "ignore")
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

    def unregister(self, type_id: str) -> None:
        self._factories.pop(type_id, None)

    def has(self, type_id: str) -> bool:
        return type_id in self._factories

    def factory_for(self, type_id: str) -> WidgetFactory | None:
        return self._factories.get(type_id)

    def create(self, spec: WidgetSpec, parent: QWidget | None = None) -> WidgetCardBase:
        factory = self._factories.get(spec.type)
        card = factory(spec, parent) if factory is not None else PlaceholderWidgetCard(spec, parent)
        card.set_factory_ref(factory)
        return card
