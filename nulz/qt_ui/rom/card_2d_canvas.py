"""Pure QPainter interactive 2D ROM calibration curve canvas."""

from __future__ import annotations

import contextlib
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPainterPath, QPaintEvent, QPen
from PySide6.QtWidgets import QWidget

from nulz.qt_ui.rom.heatmap import rom_mono_font
from nulz.qt_ui.rom.table_canvas import classify_nudge_key
from nulz.qt_ui.rom.ui_helpers import push_window_toast
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens, format_axis_value
from nulz.rom.ops import TableViewMode, compute_view_matrix, nudge_selection
from nulz.rom.tracker import RomLiveTracker, interpolate_map_output

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.rom.defs import ScalingDef, TableDef
    from nulz.rom.engine import RomSession


@dataclass(frozen=True)
class _CurvePlotData:
    tbl: TableDef
    cur_vals: Sequence[float]
    cmp_vals: Sequence[float]
    x_vals: Sequence[float | str]
    tbl_scaling: ScalingDef
    x_scaling: ScalingDef | None
    lo: float
    hi: float
    rect: QRectF
    left_pad: float
    hi_txt: str
    mid_txt: str
    lo_txt: str
    x_caption: str


class _Rom2DCurveCanvas(QWidget):
    """Pure QPainter interactive 2D calibration curve with multi-point drag and live marker."""

    edited = Signal()
    math_requested = Signal(str)
    view_toggle_requested = Signal()

    def __init__(  # noqa: PLR0913
        self,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        table_id: str,
        *,
        get_selected: Callable[[], list[tuple[int, int]]] | None = None,
        set_selected: Callable[[list[tuple[int, int]], tuple[int, int] | None], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._get_selected = get_selected
        self._set_selected = set_selected
        self._table_id = table_id
        self._theme: ThemeTokens = DARK_THEME
        self._view_mode: TableViewMode = "current"
        self._show_live: bool = True
        self._anchor_idx: int = 0
        self._cursor_idx: int = 0
        self._selected_indices: set[int] = {0}
        self._hover_idx: int | None = None
        self._drag_idx: int | None = None
        self._drag_start_y: float = 0.0
        self._drag_vspan: float = 1.0
        self._drag_start_vals: dict[int, float] = {}
        self._drag_last_delta: float = 0.0
        self._plot_rect = QRectF()
        self._vmin = 0.0
        self._vmax = 1.0
        self._point_coords: list[QPointF] = []
        self.setMinimumHeight(110)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def set_show_live(self, *, enabled: bool) -> None:
        self._show_live = enabled
        self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self._view_mode = mode
        if mode != "current":
            self._drag_idx = None
            self._drag_start_vals.clear()
            self.unsetCursor()
        self.update()

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._anchor_idx = 0
        self._cursor_idx = 0
        self._selected_indices = {0}
        self._hover_idx = None
        self._drag_idx = None
        self._drag_start_vals.clear()
        self.update()

    def _sync_selection_from_table(self, n: int) -> set[int]:
        raw_sel = self._get_selected() if self._get_selected is not None else []
        if self._get_selected is not None:
            cols = {c for _r, c in raw_sel if 0 <= c < n}
            if cols:
                self._selected_indices = cols
        valid = {i for i in self._selected_indices if 0 <= i < n}
        if not valid and n > 0:
            valid = {0}
        self._selected_indices = valid
        if n <= 0:
            self._anchor_idx = 0
            self._cursor_idx = 0
        else:
            fallback_idx = min(valid) if valid else 0
            if not (0 <= self._anchor_idx < n):
                self._anchor_idx = fallback_idx
            if not (0 <= self._cursor_idx < n):
                self._cursor_idx = fallback_idx
        if self._set_selected is not None and valid and any(not (0 <= c < n) for _r, c in raw_sel):
            self._set_selected([(0, i) for i in sorted(valid)], (0, min(valid)))
        return valid

    def _commit_selection(self, indices: set[int], anchor: int, cursor: int) -> None:
        self._selected_indices = set(indices)
        self._anchor_idx = anchor
        self._cursor_idx = cursor
        if self._set_selected is not None:
            self._set_selected([(0, i) for i in sorted(indices)], (0, cursor))
        self.update()

    def _hit_point(self, pt: QPointF, max_dist: float = 12.0) -> int | None:
        best: int | None = None
        best_d = max_dist
        for idx, p in enumerate(self._point_coords):
            d = math.hypot(p.x() - pt.x(), p.y() - pt.y())
            if d < best_d:
                best_d = d
                best = idx
        return best

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._point_coords:
            best = self._hit_point(event.position())
            if best is not None:
                if best not in self._selected_indices:
                    self._commit_selection({best}, best, best)
                self.math_requested.emit("")
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def _begin_point_drag(self, best: int, pt_y: float) -> None:
        session = self._get_session()
        if session is None or self._view_mode != "current":
            return
        try:
            scaling = session.active_scaling(self._table_id)
            if not scaling.is_writable:
                push_window_toast(self, f"Read-only scaling ({scaling.units}): cannot drag curve")
                return
            anchor_val = session.read_cell(self._table_id, 0, best)
        except (KeyError, ValueError, IndexError):
            anchor_val = math.nan
        if not math.isfinite(anchor_val):
            return
        self._drag_idx = best
        self._drag_start_y = pt_y
        self._drag_vspan = max(1e-9, float(self._vmax - self._vmin))
        self._drag_last_delta = 0.0
        self._drag_start_vals = {}
        for idx in sorted(self._selected_indices):
            try:
                val = session.read_cell(self._table_id, 0, idx)
            except (KeyError, ValueError, IndexError):
                continue
            if math.isfinite(val):
                self._drag_start_vals[idx] = val
        self.setCursor(Qt.CursorShape.SizeVerCursor)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._point_coords:
            self.setFocus()
            pt = event.position()
            best = self._hit_point(pt)
            if best is not None:
                n_pts = len(self._point_coords)
                if not (0 <= self._anchor_idx < n_pts):
                    self._anchor_idx = best
                if not (0 <= self._cursor_idx < n_pts):
                    self._cursor_idx = best
                shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                if shift:
                    lo, hi = min(self._anchor_idx, best), max(self._anchor_idx, best)
                    self._commit_selection(set(range(lo, hi + 1)), self._anchor_idx, best)
                elif best not in self._selected_indices:
                    self._commit_selection({best}, best, best)
                else:
                    self._cursor_idx = best
                self._begin_point_drag(best, float(pt.y()))
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pt = event.position()
        if self._drag_idx is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            session = self._get_session()
            if session is not None and self._plot_rect.height() > 1 and self._drag_start_vals:
                dy_px = self._drag_start_y - float(pt.y())
                delta = (dy_px / self._plot_rect.height()) * self._drag_vspan
                self._drag_last_delta = delta
                updates = {
                    (0, idx): base_val + delta
                    for idx, base_val in self._drag_start_vals.items()
                    if math.isfinite(base_val + delta)
                }
                if updates:
                    with contextlib.suppress(
                        KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError
                    ):
                        if session.write_table_cells(
                            self._table_id,
                            updates,
                            label="2D curve drag",
                        ):
                            self.edited.emit()
                self.update()
            event.accept()
            return
        hovered = self._hit_point(pt)
        if hovered != self._hover_idx:
            self._hover_idx = hovered
            self.update()
        self.setCursor(
            Qt.CursorShape.SizeVerCursor if hovered is not None else Qt.CursorShape.ArrowCursor
        )
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_idx = None
        self._drag_start_vals.clear()
        self.setCursor(
            Qt.CursorShape.SizeVerCursor
            if self._hover_idx is not None
            else Qt.CursorShape.ArrowCursor
        )
        self.update()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if self._hover_idx is not None:
            self._hover_idx = None
            self.update()
        super().leaveEvent(event)

    def _nudge_points(
        self, session: RomSession, tbl: TableDef, steps: int, *, coarse: bool
    ) -> None:
        if not session.active_scaling(tbl.id).is_writable:
            return
        cells = {(0, i) for i in self._sync_selection_from_table(tbl.cols)}
        with contextlib.suppress(ValueError, ZeroDivisionError, IndexError):
            if nudge_selection(session, tbl.id, cells, steps=steps, coarse=coarse):
                self.edited.emit()
                self.update()

    def _handle_key_navigation_or_edit(
        self, event: QKeyEvent, session: RomSession, tbl: TableDef
    ) -> bool:
        n = tbl.cols
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            if n > 0:
                self._sync_selection_from_table(n)
                dc = -1 if key == Qt.Key.Key_Left else 1
                nxt = max(0, min(n - 1, self._cursor_idx + dc))
                if shift:
                    lo, hi = min(self._anchor_idx, nxt), max(self._anchor_idx, nxt)
                    self._commit_selection(set(range(lo, hi + 1)), self._anchor_idx, nxt)
                else:
                    self._commit_selection({nxt}, nxt, nxt)
            return True
        if not ctrl and not alt and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            if self._view_mode != "current":
                return False
            self._nudge_points(session, tbl, 1 if key == Qt.Key.Key_Up else -1, coarse=shift)
            return True
        nudge = classify_nudge_key(event)
        if nudge is not None and self._view_mode == "current":
            steps, coarse = nudge
            self._nudge_points(session, tbl, steps, coarse=coarse)
            return True
        return self._handle_key_commands(event, session, n)

    def _handle_key_commands(
        self,
        event: QKeyEvent,
        session: RomSession,
        n: int,
    ) -> bool:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        handled = False
        if ctrl and key == Qt.Key.Key_A:
            self._commit_selection(set(range(n)), 0, max(0, n - 1))
            handled = True
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            self.math_requested.emit("")
            handled = True
        elif not ctrl and key == Qt.Key.Key_K:
            self.view_toggle_requested.emit()
            handled = True
        elif ctrl and key in (Qt.Key.Key_Z, Qt.Key.Key_Y):
            do_redo = key == Qt.Key.Key_Y or shift
            if (session.redo() if do_redo else session.undo()) is not None:
                self.edited.emit()
                self.update()
            handled = True
        elif not ctrl and not alt:
            typed = event.text()
            if typed and len(typed) == 1 and (typed.isdigit() or typed in (".", "*", "/", "%")):
                self.math_requested.emit(typed)
                handled = True
        return handled

    def keyPressEvent(self, event: QKeyEvent) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            super().keyPressEvent(event)
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            super().keyPressEvent(event)
            return
        if self._handle_key_navigation_or_edit(event, session, tbl):
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        try:
            self._paint_curve(painter)
        finally:
            painter.end()

    def _prepare_plot_data(
        self, painter: QPainter, session: RomSession, tbl: TableDef
    ) -> _CurvePlotData:
        cur_vals = session.read_table_matrix_cached(tbl.id)[0]
        x_vals = session.read_axis_values_cached(tbl.id, "x")
        try:
            if session.has_compare:
                cmp_rows = compute_view_matrix(session, tbl.id, "compare")
                cmp_vals: Sequence[float] = (
                    tuple(float(v) if v is not None else math.nan for v in cmp_rows[0])
                    if cmp_rows
                    else ()
                )
            else:
                cmp_vals = session.read_table_matrix_cached(tbl.id, source="stock")[0]
        except (ValueError, IndexError):
            cmp_vals = ()
        all_vals = [v for v in (*cur_vals, *cmp_vals) if math.isfinite(v)]
        lo = min(all_vals) if all_vals else 0.0
        hi = max(all_vals) if all_vals else 1.0
        pad = max(1e-3, (hi - lo) * 0.14)
        self._vmin = lo - pad
        self._vmax = hi + pad
        tbl_scaling = session.active_scaling(tbl.id)
        x_scaling = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None

        span = max(1e-9, hi - lo)
        hi_txt = format_axis_value(hi, span)
        mid_txt = format_axis_value((hi + lo) * 0.5, span)
        lo_txt = format_axis_value(lo, span)
        painter.setFont(rom_mono_font(9, bold=False))
        fm = painter.fontMetrics()
        max_ytw = max(
            fm.horizontalAdvance(hi_txt),
            fm.horizontalAdvance(mid_txt),
            fm.horizontalAdvance(lo_txt),
        )
        left_pad = max(36.0, float(max_ytw) + 10.0)
        x_caption = ""
        if tbl.x_axis is not None and self.height() >= 155:
            xu = x_scaling.units if x_scaling is not None else ""
            x_caption = tbl.x_axis.name
            if xu and xu not in x_caption:
                x_caption = f"{x_caption} ({xu})"
        bottom_pad = 32.0 if x_caption else 20.0
        rect = QRectF(
            left_pad,
            10.0,
            max(20.0, self.width() - left_pad - 12.0),
            max(20.0, self.height() - bottom_pad - 10.0),
        )
        self._plot_rect = rect
        return _CurvePlotData(
            tbl=tbl,
            cur_vals=cur_vals,
            cmp_vals=cmp_vals,
            x_vals=x_vals,
            tbl_scaling=tbl_scaling,
            x_scaling=x_scaling,
            lo=lo,
            hi=hi,
            rect=rect,
            left_pad=left_pad,
            hi_txt=hi_txt,
            mid_txt=mid_txt,
            lo_txt=lo_txt,
            x_caption=x_caption,
        )

    def _value_to_point(self, idx: int, val: float, n: int, data: _CurvePlotData) -> QPointF:
        x = data.rect.left() + (idx / max(1, n - 1)) * data.rect.width()
        safe_val = val if math.isfinite(val) else data.lo
        frac = (safe_val - self._vmin) / max(1e-9, self._vmax - self._vmin)
        y = data.rect.bottom() - frac * data.rect.height()
        return QPointF(x, y)

    def _paint_compare_trace(self, painter: QPainter, data: _CurvePlotData) -> None:
        cmp_vals = data.cmp_vals
        cur_vals = data.cur_vals
        cmp_differs = bool(cmp_vals) and (
            len(cmp_vals) != len(cur_vals)
            or any(
                (a != b) and not (math.isnan(a) and math.isnan(b))
                for a, b in zip(cmp_vals, cur_vals, strict=True)
            )
        )
        if not cmp_differs:
            return
        n = len(cur_vals)
        path = QPainterPath()
        started = False
        for i, v in enumerate(cmp_vals):
            if not math.isfinite(v):
                started = False
                continue
            p = self._value_to_point(i, v, n, data)
            if not started:
                path.moveTo(p)
                started = True
            else:
                path.lineTo(p)
        painter.setPen(QPen(QColor(self._theme.muted), 1.1, Qt.PenStyle.DashLine))
        painter.drawPath(path)

    def _paint_curve_points_and_badge(self, painter: QPainter, data: _CurvePlotData) -> None:
        t = self._theme
        n = len(data.cur_vals)
        self._point_coords = [
            self._value_to_point(i, v, n, data) for i, v in enumerate(data.cur_vals)
        ]
        sel_set = self._sync_selection_from_table(n)
        sel_idx = (
            self._drag_idx
            if self._drag_idx is not None
            else (self._cursor_idx if self._cursor_idx in sel_set else min(sel_set, default=0))
        )
        if self._point_coords:
            path = QPainterPath()
            started = False
            for i, p in enumerate(self._point_coords):
                if not math.isfinite(data.cur_vals[i]):
                    started = False
                    continue
                if not started:
                    path.moveTo(p)
                    started = True
                else:
                    path.lineTo(p)
            painter.setPen(QPen(QColor(t.soft), 1.6))
            painter.drawPath(path)

            for i, p in enumerate(self._point_coords):
                is_sel = i in sel_set
                is_primary = i == sel_idx
                is_hover = i == self._hover_idx
                if is_primary:
                    col = QColor(t.amber if self._drag_idx is not None else t.cyan)
                    painter.setPen(QPen(col, 1.6))
                    painter.setBrush(col)
                    radius = 4.6
                elif is_sel:
                    painter.setPen(QPen(QColor(t.cyan), 1.4))
                    painter.setBrush(QColor(t.cyan))
                    radius = 3.8
                else:
                    painter.setPen(QPen(QColor(t.bg), 1.2))
                    painter.setBrush(QColor(t.trace_neutral))
                    radius = 2.8
                painter.drawEllipse(p, radius, radius)
                if is_hover and not is_primary:
                    painter.setPen(QPen(QColor(t.text), 1.4))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawEllipse(p, 5.5, 5.5)
            painter.setBrush(Qt.BrushStyle.NoBrush)

        if data.cur_vals and 0 <= sel_idx < len(data.cur_vals):
            self._paint_selection_badge(painter, data, sel_set, sel_idx)

    def _paint_selection_badge(
        self,
        painter: QPainter,
        data: _CurvePlotData,
        sel_set: set[int],
        sel_idx: int,
    ) -> None:
        t = self._theme
        x_u = data.x_scaling.units if data.x_scaling is not None else ""
        z_u = data.tbl_scaling.units or ""
        xv_raw = data.x_vals[sel_idx] if sel_idx < len(data.x_vals) else None
        xv_txt = (
            data.x_scaling.format_value(xv_raw)
            if (data.x_scaling is not None and isinstance(xv_raw, (int, float)))
            else str(sel_idx)
        )
        zv_txt = data.tbl_scaling.format_value(data.cur_vals[sel_idx])
        xu_sfx = f" {x_u}" if x_u else ""
        zu_sfx = f" {z_u}" if z_u else ""
        if self._drag_idx is not None:
            n_pts = len(self._drag_start_vals)
            sfx = f" ({n_pts} pts)" if n_pts > 1 else ""
            badge_txt = f"{xv_txt}{xu_sfx} -> {zv_txt}{zu_sfx} ({self._drag_last_delta:+.2f}){sfx}"
            bcol = QColor(t.amber)
        else:
            sfx = f" [{len(sel_set)} pts]" if len(sel_set) > 1 else ""
            badge_txt = f"{xv_txt}{xu_sfx} -> {zv_txt}{zu_sfx}{sfx}"
            bcol = QColor(t.cyan)
        painter.setFont(rom_mono_font(9, bold=True))
        bw = painter.fontMetrics().horizontalAdvance(badge_txt) + 10.0
        if self._drag_idx is not None and 0 <= self._drag_idx < len(self._point_coords):
            dp = self._point_coords[self._drag_idx]
            bx = max(data.rect.left() + 4.0, min(data.rect.right() - bw - 4.0, dp.x() - bw * 0.5))
            by = max(data.rect.top() + 4.0, dp.y() - 24.0)
            brect = QRectF(bx, by, bw, 16.0)
        else:
            brect = QRectF(data.rect.left() + 6.0, data.rect.top() + 4.0, bw, 15.0)
        painter.setPen(QPen(bcol, 1.0))
        painter.setBrush(QColor(t.bg))
        painter.drawRoundedRect(brect, 2.0, 2.0)
        painter.setPen(bcol)
        painter.drawText(brect, Qt.AlignmentFlag.AlignCenter, badge_txt)

    def _paint_live_marker(
        self, painter: QPainter, session: RomSession, data: _CurvePlotData
    ) -> None:
        if not self._show_live:
            return
        tracker = self._get_tracker()
        if tracker.session is not session:
            return
        state = tracker.state_for(data.tbl.id)
        if not (
            state.fx is not None
            and state.interpolated_output is not None
            and math.isfinite(state.fx)
            and math.isfinite(state.interpolated_output)
        ):
            return
        t = self._theme
        n = len(data.cur_vals)
        live_out_calc = interpolate_map_output((data.cur_vals,), 0.0, state.fx)
        live_out = (
            live_out_calc
            if (live_out_calc is not None and math.isfinite(live_out_calc))
            else state.interpolated_output
        )
        lx = data.rect.left() + (state.fx / max(1, n - 1)) * data.rect.width()
        frac = (live_out - self._vmin) / max(1e-9, self._vmax - self._vmin)
        ly = data.rect.bottom() - frac * data.rect.height()
        cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
        trail_col = QColor("#ff4f79" if t.is_dark else "#d62849")
        painter.setPen(QPen(cross_col, 1.2, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(lx, data.rect.top()), QPointF(lx, data.rect.bottom()))
        painter.drawLine(QPointF(data.rect.left(), ly), QPointF(data.rect.right(), ly))
        painter.setPen(QPen(trail_col, 2.0))
        painter.setBrush(QColor(t.bg))
        painter.drawEllipse(QPointF(lx, ly), 4.5, 4.5)
        painter.setBrush(Qt.BrushStyle.NoBrush)

    def _paint_axes_and_labels(self, painter: QPainter, data: _CurvePlotData) -> None:
        t = self._theme
        rect = data.rect
        axis_font = rom_mono_font(9, bold=False)
        painter.setFont(axis_font)
        fm = painter.fontMetrics()
        painter.setPen(QColor(t.wb_axis))
        painter.drawText(
            QRectF(2, rect.top() - 5, data.left_pad - 6, 12),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            data.hi_txt,
        )
        if rect.height() >= 54.0:
            painter.drawText(
                QRectF(2, rect.top() + rect.height() * 0.5 - 6, data.left_pad - 6, 12),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                data.mid_txt,
            )
        painter.drawText(
            QRectF(2, rect.bottom() - 7, data.left_pad - 6, 12),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            data.lo_txt,
        )

        n = len(data.cur_vals)
        if n >= 2 and data.x_vals:
            step = max(1, math.ceil(n / max(2, int(rect.width() // 56))))
            indices = list(range(0, n, step))
            if (n - 1) not in indices:
                if indices and ((n - 1 - indices[-1]) / max(1, n - 1)) * rect.width() < 34.0:
                    indices[-1] = n - 1
                else:
                    indices.append(n - 1)
            for idx in indices:
                px = rect.left() + (idx / max(1, n - 1)) * rect.width()
                xv = data.x_vals[idx] if idx < len(data.x_vals) else idx
                xlbl = (
                    data.x_scaling.format_value(xv)
                    if (data.x_scaling is not None and isinstance(xv, (int, float)))
                    else str(xv)
                )
                tw = max(24.0, float(fm.horizontalAdvance(xlbl)) + 4.0)
                tx = max(rect.left(), min(rect.right() - tw, px - tw * 0.5))
                painter.drawText(
                    QRectF(tx, rect.bottom() + 2, tw, 13),
                    Qt.AlignmentFlag.AlignCenter,
                    xlbl,
                )
        if data.x_caption:
            painter.setPen(QColor(t.muted))
            painter.drawText(
                QRectF(rect.left(), rect.bottom() + 16, rect.width(), 13),
                Qt.AlignmentFlag.AlignCenter,
                data.x_caption,
            )

    def _paint_curve(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.bg))
        self._point_coords = []

        session = self._get_session()
        if session is None or not self._table_id:
            painter.setPen(QColor(t.muted))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) for 2D curve"
            )
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Table not in loaded ROM")
            return
        try:
            data = self._prepare_plot_data(painter, session, tbl)
        except (ValueError, IndexError) as exc:
            painter.setPen(QColor(t.muted))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, f"Cannot render table: {exc}"
            )
            return

        painter.setPen(QPen(QColor(t.plot_rule), 0.8))
        painter.drawRect(data.rect)
        for frac in (0.25, 0.5, 0.75):
            gy = data.rect.top() + frac * data.rect.height()
            painter.drawLine(QPointF(data.rect.left(), gy), QPointF(data.rect.right(), gy))

        self._paint_compare_trace(painter, data)
        self._paint_curve_points_and_badge(painter, data)
        self._paint_live_marker(painter, session, data)
        self._paint_axes_and_labels(painter, data)
