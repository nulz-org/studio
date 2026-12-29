"""Adaptive 28..112 column workspace grid canvas."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QMenu, QScrollArea, QWidget

from nulz.qt_ui.card_base import (
    GRID_BASE_ROWS,
    GRID_GAP_PX,
    GRID_MAX_ROW_H,
    GRID_MIN_COLS,
    GRID_MIN_ROW_H,
    GRID_PAD_X,
    GRID_PAD_Y,
    WidgetCardBase,
    WidgetFactoryRegistry,
    WidgetRenderContext,
)
from nulz.qt_ui.docks import CHANNEL_MIME_TYPE
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens
from nulz.workspace import (
    GRID_MAX_COLS,
    GRID_MAX_ROWS,
    GridRect,
    WidgetSpec,
    compute_move_layout,
    compute_resize_layout,
    compute_swap_layout,
    grid_cols_for,
)

if TYPE_CHECKING:
    from collections.abc import Callable


class WorkspaceGridCanvas(QWidget):
    """Adaptive 28..112 column grid canvas matching the prototype's fluid proportions."""

    layout_committed = Signal(tuple)  # tuple[WidgetSpec, ...]
    widgets_swapped = Signal(str, str)  # (title_a, title_b)
    edit_widget_requested = Signal(str)
    duplicate_widget_requested = Signal(str)
    remove_widget_requested = Signal(str)
    quick_close_widget_requested = Signal(str)
    collapse_widget_requested = Signal(str)
    channel_dropped_on_widget = Signal(str, str, QPoint)
    channel_dropped_on_canvas = Signal(str, int, int)
    widget_options_updated = Signal(str, dict)
    widget_type_change_requested = Signal(str, str)
    color_pick_requested = Signal(str)
    plot_seek_requested = Signal(float)
    add_widget_requested = Signal()
    selection_changed = Signal(object)
    viewport_scrolled = Signal()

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
        self._cached_cards: dict[str, WidgetCardBase] = {}
        self._selected_id: str | None = None
        self._drop_handlers: dict[str, Callable[[bytes, int, int], None]] = {}

        self._drag_id: str | None = None
        self._drag_origin_global: QPoint | None = None
        self._drag_initial_widgets: list[WidgetSpec] = []
        self._drag_preview_rects: dict[str, GridRect] | None = None
        self._drag_mode: str = ""  # "move" | "resize"
        self._resize_edge: str = "br"
        self._swap_target_id: str | None = None
        self._last_pointer_global: QPoint | None = None
        self._relayouting: bool = False
        self._pending_relayout: bool = False

        self._autoscroll_timer = QTimer(self)
        self._autoscroll_timer.setInterval(30)
        self._autoscroll_timer.timeout.connect(self._tick_autoscroll)

        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, on=True)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_canvas_menu)
        self._scroll_area.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        self._scroll_area.horizontalScrollBar().valueChanged.connect(self._on_scroll_changed)

    def _on_scroll_changed(self, _value: int) -> None:
        self.viewport_scrolled.emit()

    @property
    def cols(self) -> int:
        return self._cols

    def _cell_w(self) -> float:
        vp_w = max(0, self._scroll_area.viewport().width() - 2 * GRID_PAD_X)
        if vp_w <= 0:
            return 1.0
        return float(vp_w) / float(GRID_MIN_COLS)

    def _row_h(self) -> float:
        vp_h = max(0, self._scroll_area.viewport().height() - 2 * GRID_PAD_Y)
        if vp_h <= 0:
            return 24.0
        return max(GRID_MIN_ROW_H, min(GRID_MAX_ROW_H, float(vp_h) / float(GRID_BASE_ROWS)))

    def _open_canvas_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("Add Widget...", self.add_widget_requested.emit)
        menu.exec(self.mapToGlobal(pos))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        for card in self._cards.values():
            card.set_theme(theme)
            card.style().unpolish(card)
            card.style().polish(card)
            card.update()
        self._relayout_cards()
        self.update()

    def set_viewport_width(self, _width: int) -> None:
        new_cols = grid_cols_for(self._widgets, min_cols=GRID_MIN_COLS)
        self._cols = new_cols
        self._relayout_cards()

    def _prune_inactive_cards(self, keep_ids: set[str], retain_ids: set[str]) -> None:
        for wid in list(self._cards):
            if wid not in keep_ids:
                card = self._cards.pop(wid)
                card.hide()
                if wid in retain_ids:
                    self._cached_cards[wid] = card
                else:
                    card.setParent(None)
                    card.deleteLater()
        for wid in list(self._cached_cards):
            if wid not in retain_ids:
                card = self._cached_cards.pop(wid)
                card.hide()
                card.setParent(None)
                card.deleteLater()

    def _create_and_wire_card(self, spec: WidgetSpec) -> WidgetCardBase:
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
        card.quick_close_requested.connect(self.quick_close_widget_requested.emit)
        card.collapse_toggled.connect(self.collapse_widget_requested.emit)
        card.selected_changed.connect(self.select_widget)
        card.channel_dropped.connect(self.channel_dropped_on_widget.emit)
        card.options_updated.connect(self.widget_options_updated.emit)
        card.type_change_requested.connect(self.widget_type_change_requested.emit)
        card.color_pick_requested.connect(self.color_pick_requested.emit)
        seek_sig = getattr(card, "seek_requested", None)
        if seek_sig is not None:
            seek_sig.connect(self.plot_seek_requested.emit)
        card.show()
        return card

    def _sync_single_widget(self, spec: WidgetSpec) -> WidgetCardBase:
        existing = self._cards.get(spec.id)
        reused_from_cache = False
        if existing is None:
            existing = self._cached_cards.pop(spec.id, None)
            reused_from_cache = existing is not None
        expected_factory = self._factory_registry.factory_for(spec.type)
        if (
            existing is not None
            and existing.spec.type == spec.type
            and existing.factory_ref is expected_factory
        ):
            if existing.theme is not self._theme:
                existing.set_theme(self._theme)
            if reused_from_cache or existing.spec != spec:
                existing.update_spec(spec)
            if reused_from_cache or existing.isHidden():
                existing.show()
            return existing
        if existing is not None:
            existing.hide()
            existing.setParent(None)
            existing.deleteLater()
        return self._create_and_wire_card(spec)

    def set_widgets(
        self,
        widgets: tuple[WidgetSpec, ...],
        *,
        valid_ids: set[str] | None = None,
    ) -> None:
        self._widgets = list(widgets)
        keep_ids = {w.id for w in widgets}
        retain_ids = keep_ids if valid_ids is None else (valid_ids | keep_ids)
        self.setUpdatesEnabled(False)
        try:
            self._prune_inactive_cards(keep_ids, retain_ids)
            for spec in widgets:
                self._cards[spec.id] = self._sync_single_widget(spec)
            prev_selected = self._selected_id
            if self._selected_id not in keep_ids:
                self._selected_id = None
            self._cols = grid_cols_for(self._widgets, min_cols=GRID_MIN_COLS)
            self._relayout_cards()
        finally:
            self.setUpdatesEnabled(True)
        if prev_selected != self._selected_id:
            self.selection_changed.emit(self._selected_id)

    def select_widget(self, widget_id: str | None, *, scroll_into_view: bool = False) -> None:
        changed = widget_id != self._selected_id
        self._selected_id = widget_id
        for wid, card in self._cards.items():
            card.set_selected(wid == widget_id)
        if scroll_into_view and widget_id is not None and widget_id in self._cards:
            self._scroll_area.ensureWidgetVisible(self._cards[widget_id])
        if changed:
            self.selection_changed.emit(self._selected_id)

    def card(self, widget_id: str) -> WidgetCardBase | None:
        return self._cards.get(widget_id)

    def cards(self) -> tuple[WidgetCardBase, ...]:
        return tuple(self._cards.values())

    def all_cards(self) -> tuple[WidgetCardBase, ...]:
        return (*self._cards.values(), *self._cached_cards.values())

    def visible_viewport_rect(self, margin_y: int = 80, margin_x: int = 40) -> QRect | None:
        """Return the visible canvas rectangle in canvas coordinates, or None if unshown."""
        if not self.isVisible():
            return None
        vp = self._scroll_area.viewport()
        if vp.width() <= 0 or vp.height() <= 0:
            return None
        sx = self._scroll_area.horizontalScrollBar().value()
        sy = self._scroll_area.verticalScrollBar().value()
        return QRect(
            sx - margin_x,
            sy - margin_y,
            vp.width() + 2 * margin_x,
            vp.height() + 2 * margin_y,
        )

    def refresh_all(self, ctx: WidgetRenderContext, *, visible_only: bool = True) -> None:
        vis_rect = self.visible_viewport_rect() if visible_only else None
        for card in self._cards.values():
            if vis_rect is not None and not card.geometry().intersects(vis_rect):
                continue
            if card.is_collapsed:
                card.set_alert_active(card.evaluate_alerts(ctx))
                continue
            card.refresh(ctx)

    def has_due_card_refresh(self, now_mono: float, *, visible_only: bool = True) -> bool:
        """Return True if any visible card has a deferred or wall-clock refresh due."""
        vis_rect: QRect | None = None
        vis_resolved = not visible_only
        for card in self._cards.values():
            if card.is_collapsed:
                continue
            due = card.pending_refresh_deadline()
            if due is None or due > now_mono:
                continue
            if not vis_resolved:
                vis_rect = self.visible_viewport_rect()
                vis_resolved = True
            if vis_rect is not None and not card.geometry().intersects(vis_rect):
                continue
            return True
        return False

    def refresh_due(
        self,
        ctx: WidgetRenderContext,
        now_mono: float,
        *,
        visible_only: bool = True,
    ) -> int:
        """Refresh only visible non-collapsed cards whose deferred or wall-clock deadline is due."""
        vis_rect: QRect | None = None
        vis_resolved = not visible_only
        refreshed = 0
        for card in self._cards.values():
            if card.is_collapsed:
                continue
            due = card.pending_refresh_deadline()
            if due is None or due > now_mono:
                continue
            if not vis_resolved:
                vis_rect = self.visible_viewport_rect()
                vis_resolved = True
            if vis_rect is not None and not card.geometry().intersects(vis_rect):
                continue
            card.refresh(ctx)
            refreshed += 1
        return refreshed

    def _rect_to_px(self, rect: GridRect) -> QRect:
        cw = self._cell_w()
        rh = self._row_h()
        half_gap = GRID_GAP_PX // 2
        x1 = GRID_PAD_X + round(rect.x * cw) + half_gap
        y1 = GRID_PAD_Y + round(rect.y * rh) + half_gap
        x2 = GRID_PAD_X + round((rect.x + rect.w) * cw) - half_gap
        y2 = GRID_PAD_Y + round((rect.y + rect.h) * rh) - half_gap
        return QRect(x1, y1, max(24, x2 - x1), max(24, y2 - y1))

    def _px_to_cell(self, pos: QPoint) -> tuple[int, int]:
        cw = max(1.0, self._cell_w())
        rh = max(1.0, self._row_h())
        col = max(0, min(self._cols - 1, int((pos.x() - GRID_PAD_X) / cw)))
        row = max(0, min(GRID_MAX_ROWS - 1, int((pos.y() - GRID_PAD_Y) / rh)))
        return col, row

    @property
    def selected_widget_id(self) -> str | None:
        return self._selected_id

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.select_widget(None)
        super().mousePressEvent(event)

    def _apply_relayout_pass(self) -> None:
        cw = self._cell_w()
        rh = self._row_h()
        max_bottom = 0
        max_right = self._cols
        for spec in self._widgets:
            rect = (
                self._drag_preview_rects.get(spec.id, spec.rect)
                if self._drag_preview_rects is not None
                else spec.rect
            )
            card = self._cards.get(spec.id)
            if card is not None:
                px_rect = self._rect_to_px(rect)
                if card.is_collapsed:
                    min_hdr_h = card.header_height + 4
                    if px_rect.height() < min_hdr_h:
                        px_rect.setHeight(min_hdr_h)
                card.setGeometry(px_rect)
            max_bottom = max(max_bottom, rect.bottom)
            max_right = max(max_right, rect.right)
        needs_hscroll = max_right > GRID_MIN_COLS
        desired_hpolicy = (
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if needs_hscroll
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        if self._scroll_area.horizontalScrollBarPolicy() != desired_hpolicy:
            self._scroll_area.setHorizontalScrollBarPolicy(desired_hpolicy)
        vp = self._scroll_area.viewport()
        vp_w = max(0, vp.width())
        vp_h = max(0, vp.height())
        if needs_hscroll:
            content_w = 2 * GRID_PAD_X + round(max_right * cw)
            width = max(vp_w, content_w)
        else:
            width = vp_w
        # Always keep 300px of vertical overscroll room below the lowest widget.
        overscroll_y = 300 if self._widgets else 0
        content_h = 2 * GRID_PAD_Y + round(max_bottom * rh) + overscroll_y
        height = max(vp_h, content_h)
        self.setMinimumSize(width, height)
        self.resize(width, height)
        self.update()

    def _consume_pending_relayout(self) -> bool:
        pending = self._pending_relayout
        self._pending_relayout = False
        return pending

    def _relayout_cards(self) -> None:
        if self._relayouting:
            self._pending_relayout = True
            return
        self._relayouting = True
        try:
            for _ in range(3):
                self._pending_relayout = False
                prev_vp_w = self._scroll_area.viewport().width()
                self._apply_relayout_pass()
                cur_vp_w = self._scroll_area.viewport().width()
                if not self._consume_pending_relayout() and cur_vp_w == prev_vp_w:
                    break
        finally:
            self._relayouting = False
            self._pending_relayout = False

    def _set_swap_target(self, target_id: str | None) -> None:
        if target_id == self._swap_target_id:
            return
        if self._swap_target_id is not None:
            old_card = self._cards.get(self._swap_target_id)
            if old_card is not None:
                old_card.setStyleSheet("")
        self._swap_target_id = target_id
        if target_id is not None:
            new_card = self._cards.get(target_id)
            if new_card is not None:
                new_card.setStyleSheet(
                    f"QFrame#WidgetCard {{ border: 2px solid {self._theme.amber}; }}"
                )

    def _on_move_started(self, widget_id: str, global_pos: QPoint) -> None:
        self._drag_id = widget_id
        self._drag_mode = "move"
        self._set_swap_target(None)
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
        cw = max(1.0, self._cell_w())
        rh = max(1.0, self._row_h())
        dx_cells = round((global_pos.x() - self._drag_origin_global.x()) / cw)
        dy_cells = round((global_pos.y() - self._drag_origin_global.y()) / rh)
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
                self._set_swap_target(target_swap)
                self._relayout_cards()
                return

        self._set_swap_target(None)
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

    def _on_resize_started(self, widget_id: str, global_pos: QPoint, edge: str = "br") -> None:
        self._drag_id = widget_id
        self._drag_mode = "resize"
        self._resize_edge = edge or "br"
        self._drag_origin_global = global_pos
        self._last_pointer_global = global_pos
        self._drag_initial_widgets = list(self._widgets)
        self._drag_preview_rects = {w.id: w.rect for w in self._widgets}
        self._autoscroll_timer.start()

    def _on_resize_updated(self, widget_id: str, global_pos: QPoint) -> None:
        if self._drag_id != widget_id or self._drag_origin_global is None:
            return
        self._last_pointer_global = global_pos
        cw = max(1.0, self._cell_w())
        rh = max(1.0, self._row_h())
        dx_cells = round((global_pos.x() - self._drag_origin_global.x()) / cw)
        dy_cells = round((global_pos.y() - self._drag_origin_global.y()) / rh)
        initial = next((w for w in self._drag_initial_widgets if w.id == widget_id), None)
        if initial is None:
            return
        spec = self._factory_registry.widget_registry.get(initial.type)
        min_w = spec.min_w if spec is not None else 4
        min_h = spec.min_h if spec is not None else 3
        edge = self._resize_edge

        nx, ny, nw, nh = initial.x, initial.y, initial.w, initial.h
        if "r" in edge:
            nw = max(min_w, min(GRID_MAX_COLS - initial.x, initial.w + dx_cells))
        if "l" in edge:
            right_edge = initial.x + initial.w
            nx = max(0, min(right_edge - min_w, initial.x + dx_cells))
            nw = right_edge - nx
        if "b" in edge:
            nh = max(min_h, min(GRID_MAX_ROWS - initial.y, initial.h + dy_cells))
        if "t" in edge:
            bottom_edge = initial.y + initial.h
            ny = max(0, min(bottom_edge - min_h, initial.y + dy_cells))
            nh = bottom_edge - ny

        initial_rects = {w.id: w.rect for w in self._drag_initial_widgets}
        if nx == initial.x and ny == initial.y:
            resized = compute_resize_layout(
                initial,
                nw,
                nh,
                initial_rects,
                self._drag_initial_widgets,
                registry=self._factory_registry.widget_registry,
            )
        else:
            candidate = initial.with_rect(GridRect(nx, ny, nw, nh))
            mod_rects = dict(initial_rects)
            mod_rects[widget_id] = candidate.rect
            mod_widgets = [
                candidate if w.id == widget_id else w for w in self._drag_initial_widgets
            ]
            resized = compute_move_layout(candidate, nx, ny, mod_rects, mod_widgets)
        if resized is not None:
            self._drag_preview_rects = resized
            self._relayout_cards()

    def _on_drag_finished(self, widget_id: str) -> None:
        self._autoscroll_timer.stop()
        swapped_id = self._swap_target_id
        self._set_swap_target(None)
        if self._drag_id != widget_id or self._drag_preview_rects is None:
            self._drag_id = None
            return
        preview = self._drag_preview_rects
        self._drag_id = None
        self._drag_mode = ""
        self._drag_origin_global = None
        self._drag_preview_rects = None
        updated = tuple(w.with_rect(preview.get(w.id, w.rect)) for w in self._drag_initial_widgets)
        self._widgets = list(updated)
        self._cols = grid_cols_for(self._widgets, min_cols=GRID_MIN_COLS)
        self._relayout_cards()
        self.layout_committed.emit(updated)
        if swapped_id is not None:
            a = next(
                (w.title for w in self._drag_initial_widgets if w.id == widget_id),
                widget_id,
            )
            b = next(
                (w.title for w in self._drag_initial_widgets if w.id == swapped_id),
                swapped_id,
            )
            self.widgets_swapped.emit(a, b)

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
                        rects = compute_move_layout(target, nx, ny, initial_rects, self._widgets)
                    if rects is not None:
                        updated = tuple(w.with_rect(rects.get(w.id, w.rect)) for w in self._widgets)
                        self._widgets = list(updated)
                        self._cols = grid_cols_for(self._widgets, min_cols=GRID_MIN_COLS)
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
            raw = bytes(mime.data(CHANNEL_MIME_TYPE).data()).decode("utf-8", "ignore")
            if raw:
                col, row = self._px_to_cell(event.position().toPoint())
                self.channel_dropped_on_canvas.emit(raw, col, row)
                event.acceptProposedAction()
                return
        for fmt, handler in self._drop_handlers.items():
            if mime.hasFormat(fmt):
                col, row = self._px_to_cell(event.position().toPoint())
                handler(bytes(mime.data(fmt).data()), col, row)
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(event.rect(), QColor(self._theme.bg))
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
