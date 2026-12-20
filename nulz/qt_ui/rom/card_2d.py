"""2D ROM calibration card: interactive curve canvas, table view toggle, and live marker."""

from __future__ import annotations

from dataclasses import replace
import math
import textwrap
import time
from typing import Any, Callable

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.rom.dialogs import AxisSetupDialog, PclinkMathDialog
from nulz.qt_ui.rom.heatmap import rom_mono_font, set_tb_active
from nulz.qt_ui.rom.help_popover import show_help_popover
from nulz.qt_ui.rom.table_canvas import (
    _RomTableCanvas,
    classify_nudge_key,
    live_badge_presentation,
)
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    ThemeTokens,
    current_ui_scale,
    format_axis_value,
    scaled_px,
)
from nulz.rom.defs import ScalingDef
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.ops import TableViewMode, compute_view_matrix, nudge_selection
from nulz.rom.tracker import RomLiveTracker, convert_axis_live_value
from nulz.workspace import WidgetSpec


class _Rom2DCurveCanvas(QWidget):
    """Pure QPainter interactive 2D calibration curve with multi-point drag, keyboard stepping, and live marker."""

    edited = Signal()
    math_requested = Signal(str)
    view_toggle_requested = Signal()

    def __init__(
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
        self._drag_start_vals: dict[int, float] = {}
        self._drag_last_delta: float = 0.0
        self._plot_rect = QRectF()
        self._vmin = 0.0
        self._vmax = 1.0
        self._point_coords: list[QPointF] = []
        self.setMinimumHeight(110)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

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
        if (
            self._set_selected is not None
            and valid
            and any(not (0 <= c < n) for _r, c in raw_sel)
        ):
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
                session = self._get_session()
                if session is not None and self._view_mode == "current":
                    try:
                        scaling = session.active_scaling(self._table_id)
                        if not scaling.is_writable:
                            win = self.window()
                            if hasattr(win, "toasts"):
                                win.toasts.push(
                                    f"Read-only scaling ({scaling.units}): cannot drag curve"
                                )
                            event.accept()
                            return
                        anchor_val = session.read_cell(self._table_id, 0, best)
                    except (KeyError, ValueError, IndexError):
                        anchor_val = math.nan
                    if math.isfinite(anchor_val):
                        self._drag_idx = best
                        self._drag_start_y = float(pt.y())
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
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pt = event.position()
        if self._drag_idx is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            session = self._get_session()
            if session is not None and self._plot_rect.height() > 1 and self._drag_start_vals:
                dy_px = self._drag_start_y - float(pt.y())
                vspan = getattr(self, "_drag_vspan", max(1e-9, float(self._vmax - self._vmin)))
                delta = (dy_px / self._plot_rect.height()) * vspan
                self._drag_last_delta = delta
                updates = {
                    (0, idx): base_val + delta
                    for idx, base_val in self._drag_start_vals.items()
                    if math.isfinite(base_val + delta)
                }
                if updates:
                    try:
                        if session.write_table_cells(
                            self._table_id,
                            updates,
                            label="2D curve drag",
                        ):
                            self.edited.emit()
                    except (KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError):
                        pass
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
            Qt.CursorShape.SizeVerCursor if self._hover_idx is not None else Qt.CursorShape.ArrowCursor
        )
        self.update()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_idx is not None:
            self._hover_idx = None
            self.update()
        super().leaveEvent(event)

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
        n = tbl.cols
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            if n <= 0:
                event.accept()
                return
            self._sync_selection_from_table(n)
            dc = -1 if key == Qt.Key.Key_Left else 1
            nxt = max(0, min(n - 1, self._cursor_idx + dc))
            if shift:
                lo, hi = min(self._anchor_idx, nxt), max(self._anchor_idx, nxt)
                self._commit_selection(set(range(lo, hi + 1)), self._anchor_idx, nxt)
            else:
                self._commit_selection({nxt}, nxt, nxt)
            event.accept()
            return
        if not ctrl and not alt and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            if self._view_mode != "current":
                super().keyPressEvent(event)
                return
            steps = 1 if key == Qt.Key.Key_Up else -1
            coarse = shift
            if not session.active_scaling(tbl.id).is_writable:
                event.accept()
                return
            cells = {(0, i) for i in self._sync_selection_from_table(n)}
            try:
                if nudge_selection(session, tbl.id, cells, steps=steps, coarse=coarse):
                    self.edited.emit()
                    self.update()
            except (ValueError, ZeroDivisionError, IndexError):
                pass
            event.accept()
            return
        nudge = classify_nudge_key(event)
        if nudge is not None and self._view_mode == "current":
            steps, coarse = nudge
            if not session.active_scaling(tbl.id).is_writable:
                event.accept()
                return
            cells = {(0, i) for i in self._sync_selection_from_table(n)}
            try:
                if nudge_selection(session, tbl.id, cells, steps=steps, coarse=coarse):
                    self.edited.emit()
                    self.update()
            except (ValueError, ZeroDivisionError, IndexError):
                pass
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_A:
            self._commit_selection(set(range(n)), 0, max(0, n - 1))
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            self.math_requested.emit("")
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_K:
            self.view_toggle_requested.emit()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Z:
            if shift:
                if session.redo() is not None:
                    self.edited.emit()
                    self.update()
            elif session.undo() is not None:
                self.edited.emit()
                self.update()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Y:
            if session.redo() is not None:
                self.edited.emit()
                self.update()
            event.accept()
            return
        if not ctrl and not alt:
            typed = event.text()
            if typed and len(typed) == 1 and (typed.isdigit() or typed in (".", "*", "/", "%")):
                self.math_requested.emit(typed)
                event.accept()
                return
        super().keyPressEvent(event)

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._anchor_idx = 0
        self._cursor_idx = 0
        self._selected_indices = {0}
        self._hover_idx = None
        self._drag_idx = None
        self._drag_start_vals.clear()
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        try:
            self._paint_curve(painter)
        finally:
            painter.end()

    def _paint_curve(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.bg))
        self._point_coords = []

        session = self._get_session()
        if session is None or not self._table_id:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) for 2D curve")
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Table not in loaded ROM")
            return

        try:
            cur_vals = session.read_table_matrix_cached(tbl.id)[0]
            x_vals = session.read_axis_values_cached(tbl.id, "x")
        except (ValueError, IndexError) as exc:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, f"Cannot render table: {exc}")
            return
        try:
            if session.has_compare:
                cmp_rows = compute_view_matrix(session, tbl.id, "compare")
                cmp_vals = (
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
        mid = (hi + lo) * 0.5
        hi_txt = format_axis_value(hi, span)
        mid_txt = format_axis_value(mid, span)
        lo_txt = format_axis_value(lo, span)
        axis_font = rom_mono_font(9, bold=False)
        painter.setFont(axis_font)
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

        painter.setPen(QPen(QColor(t.plot_rule), 0.8))
        painter.drawRect(rect)
        for frac in (0.25, 0.5, 0.75):
            gy = rect.top() + frac * rect.height()
            painter.drawLine(QPointF(rect.left(), gy), QPointF(rect.right(), gy))

        n = len(cur_vals)

        def _to_pt(idx: int, val: float) -> QPointF:
            x = rect.left() + (idx / max(1, n - 1)) * rect.width()
            safe_val = val if math.isfinite(val) else lo
            frac = (safe_val - self._vmin) / max(1e-9, self._vmax - self._vmin)
            y = rect.bottom() - frac * rect.height()
            return QPointF(x, y)

        cmp_differs = bool(cmp_vals) and (
            len(cmp_vals) != len(cur_vals)
            or any(
                (a != b) and not (math.isnan(a) and math.isnan(b))
                for a, b in zip(cmp_vals, cur_vals)
            )
        )
        if cmp_differs:
            path = QPainterPath()
            started = False
            for i, v in enumerate(cmp_vals):
                if not math.isfinite(v):
                    started = False
                    continue
                p = _to_pt(i, v)
                if not started:
                    path.moveTo(p)
                    started = True
                else:
                    path.lineTo(p)
            painter.setPen(QPen(QColor(t.muted), 1.1, Qt.PenStyle.DashLine))
            painter.drawPath(path)

        self._point_coords = [_to_pt(i, v) for i, v in enumerate(cur_vals)]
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
                if not math.isfinite(cur_vals[i]):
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
                    painter.setPen(QPen(QColor(t.amber if self._drag_idx is not None else t.cyan), 1.6))
                    painter.setBrush(QColor(t.amber if self._drag_idx is not None else t.cyan))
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

        if cur_vals and 0 <= sel_idx < len(cur_vals):
            x_u = x_scaling.units if x_scaling is not None else ""
            z_u = tbl_scaling.units or ""
            xv_txt = (
                x_scaling.format_value(x_vals[sel_idx])
                if (x_scaling is not None and sel_idx < len(x_vals) and isinstance(x_vals[sel_idx], (int, float)))
                else str(sel_idx)
            )
            zv_txt = tbl_scaling.format_value(cur_vals[sel_idx])
            if self._drag_idx is not None:
                n_pts = len(self._drag_start_vals)
                sfx = f" ({n_pts} pts)" if n_pts > 1 else ""
                badge_txt = f"{xv_txt}{' ' + x_u if x_u else ''} -> {zv_txt}{' ' + z_u if z_u else ''} ({self._drag_last_delta:+.2f}){sfx}"
                bcol = QColor(t.amber)
            else:
                sfx = f" [{len(sel_set)} pts]" if len(sel_set) > 1 else ""
                badge_txt = f"{xv_txt}{' ' + x_u if x_u else ''} -> {zv_txt}{' ' + z_u if z_u else ''}{sfx}"
                bcol = QColor(t.cyan)
            painter.setFont(rom_mono_font(9, bold=True))
            bw = painter.fontMetrics().horizontalAdvance(badge_txt) + 10.0
            if self._drag_idx is not None and 0 <= self._drag_idx < len(self._point_coords):
                dp = self._point_coords[self._drag_idx]
                bx = max(rect.left() + 4.0, min(rect.right() - bw - 4.0, dp.x() - bw * 0.5))
                by = max(rect.top() + 4.0, dp.y() - 24.0)
                brect = QRectF(bx, by, bw, 16.0)
            else:
                brect = QRectF(rect.left() + 6.0, rect.top() + 4.0, bw, 15.0)
            painter.setPen(QPen(bcol, 1.0))
            painter.setBrush(QColor(t.bg))
            painter.drawRoundedRect(brect, 2.0, 2.0)
            painter.setPen(bcol)
            painter.drawText(brect, Qt.AlignmentFlag.AlignCenter, badge_txt)

        if self._show_live:
            tracker = self._get_tracker()
            if tracker.session is session:
                state = tracker.state_for(tbl.id)
                if (
                    state.fx is not None
                    and state.interpolated_output is not None
                    and math.isfinite(state.fx)
                    and math.isfinite(state.interpolated_output)
                ):
                    from nulz.rom.tracker import interpolate_map_output

                    live_out_calc = interpolate_map_output((cur_vals,), 0.0, state.fx)
                    live_out = (
                        live_out_calc
                        if (live_out_calc is not None and math.isfinite(live_out_calc))
                        else state.interpolated_output
                    )
                    lx = rect.left() + (state.fx / max(1, n - 1)) * rect.width()
                    frac = (live_out - self._vmin) / max(
                        1e-9, self._vmax - self._vmin
                    )
                    ly = rect.bottom() - frac * rect.height()
                    cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
                    trail_col = QColor("#ff4f79" if t.is_dark else "#d62849")
                    painter.setPen(QPen(cross_col, 1.2, Qt.PenStyle.DashLine))
                    painter.drawLine(QPointF(lx, rect.top()), QPointF(lx, rect.bottom()))
                    painter.drawLine(QPointF(rect.left(), ly), QPointF(rect.right(), ly))
                    painter.setPen(QPen(trail_col, 2.0))
                    painter.setBrush(QColor(t.bg))
                    painter.drawEllipse(QPointF(lx, ly), 4.5, 4.5)
                    painter.setBrush(Qt.BrushStyle.NoBrush)

        painter.setFont(axis_font)
        painter.setPen(QColor(t.wb_axis))
        painter.drawText(
            QRectF(2, rect.top() - 5, left_pad - 6, 12),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            hi_txt,
        )
        if rect.height() >= 54.0:
            painter.drawText(
                QRectF(2, rect.top() + rect.height() * 0.5 - 6, left_pad - 6, 12),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                mid_txt,
            )
        painter.drawText(
            QRectF(2, rect.bottom() - 7, left_pad - 6, 12),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            lo_txt,
        )

        if n >= 2 and x_vals:
            step = max(1, math.ceil(n / max(2, int(rect.width() // 56))))
            indices = list(range(0, n, step))
            if (n - 1) not in indices:
                if indices and ((n - 1 - indices[-1]) / max(1, n - 1)) * rect.width() < 34.0:
                    indices[-1] = n - 1
                else:
                    indices.append(n - 1)
            for idx in indices:
                px = rect.left() + (idx / max(1, n - 1)) * rect.width()
                xv = x_vals[idx] if idx < len(x_vals) else idx
                xlbl = (
                    x_scaling.format_value(xv)
                    if (x_scaling is not None and isinstance(xv, (int, float)))
                    else str(xv)
                )
                tw = max(24.0, float(fm.horizontalAdvance(xlbl)) + 4.0)
                tx = max(rect.left(), min(rect.right() - tw, px - tw * 0.5))
                painter.drawText(
                    QRectF(tx, rect.bottom() + 2, tw, 13),
                    Qt.AlignmentFlag.AlignCenter,
                    xlbl,
                )
        if x_caption:
            painter.setPen(QColor(t.muted))
            painter.drawText(
                QRectF(rect.left(), rect.bottom() + 16, rect.width(), 13),
                Qt.AlignmentFlag.AlignCenter,
                x_caption,
            )


class Rom2DWidgetCard(WidgetCardBase):
    """2D ROM calibration widget card matching the prototype's [Table][Live] curve/table toggle."""

    def __init__(
        self,
        spec: WidgetSpec,
        *,
        get_session: Callable[[], RomSession | None],
        get_tracker: Callable[[], RomLiveTracker],
        get_catalog: Callable[[], object | None],
        on_rom_edited: Callable[[], None],
        get_live_tuning: Callable[[], Any | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._get_session = get_session
        self._get_tracker = get_tracker
        self._get_catalog = get_catalog
        self._on_rom_edited = on_rom_edited
        self._get_live_tuning = get_live_tuning
        self._table_id = str(spec.options.get("table_id", ""))
        self._fit_to_card: bool = bool(spec.options.get("fit_to_card", False))
        self._last_meta_sig: tuple | None = None

        # Inline help badge immediately to the right of card title.
        self._title_help_btn = QPushButton("?", self._header)
        self._title_help_btn.setObjectName("HelpBadgeBtn")
        self._title_help_btn.setFixedSize(16, 16)
        self._title_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._title_help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._title_help_btn.clicked.connect(self._show_table_help)
        self._title_help_btn.hide()
        hdr_layout = self._header.layout()
        if hdr_layout is not None:
            hdr_layout.insertWidget(1, self._title_help_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        vbox = QVBoxLayout(self.body)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self._toolbar_wrap = QWidget(self.body)
        self._toolbar_wrap.setObjectName("RomToolbarWrap")
        bar = QHBoxLayout(self._toolbar_wrap)
        bar.setContentsMargins(6, 4, 6, 4)
        bar.setSpacing(4)

        self.view_toggle_btn = QPushButton("Table", self._toolbar_wrap)
        self.view_toggle_btn.setObjectName("RomTbBtn")
        self.view_toggle_btn.setCheckable(True)
        self.view_toggle_btn.setToolTip("Switch between 2D curve and cell table (K)")
        self.view_toggle_btn.toggled.connect(self._on_view_toggled)
        bar.addWidget(self.view_toggle_btn)

        self.live_btn = QPushButton("Live", self._toolbar_wrap)
        self.live_btn.setObjectName("RomTbBtn")
        self.live_btn.setCheckable(True)
        self.live_btn.setChecked(True)
        self.live_btn.setToolTip("Toggle live telemetry crosshair")
        self.live_btn.toggled.connect(self._on_live_toggled)
        bar.addWidget(self.live_btn)

        self.fit_btn = QPushButton("Fit", self._toolbar_wrap)
        self.fit_btn.setObjectName("RomTbBtn")
        self.fit_btn.setCheckable(True)
        self.fit_btn.setChecked(self._fit_to_card)
        self.fit_btn.setToolTip("Scale table to fit card instead of horizontal scrolling")
        self.fit_btn.toggled.connect(self._on_fit_toggled)
        self.fit_btn.setVisible(False)
        bar.addWidget(self.fit_btn)

        bar.addStretch(1)

        self.live_sync_badge = QLabel("", self._toolbar_wrap)
        self.live_sync_badge.setObjectName("RomLiveSyncBadge")
        self.live_sync_badge.hide()
        bar.addWidget(self.live_sync_badge)

        self.mirror_badge = QPushButton("", self._toolbar_wrap)
        self.mirror_badge.setObjectName("RomMirrorBadge")
        self.mirror_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mirror_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mirror_badge.clicked.connect(self._show_mirror_popover)
        self.mirror_badge.hide()
        bar.addWidget(self.mirror_badge)

        self.unit_label = QPushButton("", self._toolbar_wrap)
        self.unit_label.setObjectName("RomUnitBtn")
        self.unit_label.setFlat(True)
        self.unit_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.unit_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.unit_label.setToolTip("Click to switch display units (Metric / Imperial / Raw)")
        self.unit_label.clicked.connect(self._open_unit_menu)
        bar.addWidget(self.unit_label)

        self.live_readout = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.live_readout)
        vbox.addWidget(self._toolbar_wrap)

        self.stack = QStackedWidget(self.body)
        self._table_scroll = QScrollArea(self.stack)
        self._table_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._table_scroll.setWidgetResizable(self._fit_to_card)
        self._table_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            if self._fit_to_card
            else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._table_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            if self._fit_to_card
            else Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.table_canvas = _RomTableCanvas(
            get_session,
            get_tracker,
            self._table_id,
            self._table_scroll,
            cell_live_state_fn=self._cell_live_state,
        )
        self._table_scroll.setWidget(self.table_canvas)
        self.curve_canvas = _Rom2DCurveCanvas(
            get_session,
            get_tracker,
            self._table_id,
            get_selected=lambda: self.table_canvas.selected_cells,
            set_selected=lambda cells, anchor: self.table_canvas.select_cells(cells, anchor=anchor),
            parent=self.stack,
        )
        self.curve_canvas.edited.connect(self._handle_edited)
        self.curve_canvas.math_requested.connect(self.open_math_dialog)
        self.curve_canvas.view_toggle_requested.connect(
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked())
        )
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.table_canvas.view_toggle_requested.connect(
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked())
        )
        self.table_canvas.overlay_changed.connect(self._sync_live_from_canvas)
        self.stack.addWidget(self.curve_canvas)
        self.stack.addWidget(self._table_scroll)
        vbox.addWidget(self.stack, 1)

        self._sync_tb_styles()
        self._ensure_watched()
        self._update_meta()
        self._sync_table_canvas_geometry()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self.table_canvas.set_view_mode(mode)
        self.curve_canvas.set_view_mode(mode)

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("Edit Value...\tEnter", self.open_math_dialog)
        menu.addAction("Axis Setup...\tX", self.open_axis_dialog)
        menu.addAction("Table Properties & Raw Hex...", self.open_properties_dialog)
        units_menu = menu.addMenu("Display Units")
        self._populate_unit_menu(units_menu)
        menu.addSeparator()
        menu.addAction(
            "Switch to Curve View\tK" if self.view_toggle_btn.isChecked() else "Switch to Table View\tK",
            lambda: self.view_toggle_btn.setChecked(not self.view_toggle_btn.isChecked()),
        )
        live_act = menu.addAction("Logged Value Cross Hairs")
        live_act.setCheckable(True)
        live_act.setChecked(self.live_btn.isChecked())
        live_act.triggered.connect(lambda c=False: self.live_btn.setChecked(bool(c)))
        fit_act = menu.addAction("Fit Table to Card (Scale)")
        fit_act.setCheckable(True)
        fit_act.setChecked(self._fit_to_card)
        fit_act.triggered.connect(lambda c=False: self.fit_btn.setChecked(bool(c)))
        menu.addSeparator()
        cur_vm = self.table_canvas._view_mode
        for label, mode in (
            ("View: Current", "current"),
            ("View: Compare ROM", "compare"),
            ("View: Delta", "delta"),
            ("View: % Diff", "pct_diff"),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_vm == mode)
            act.triggered.connect(lambda _c=False, m=mode: self.set_view_mode(m))
        menu.addSeparator()
        menu.addAction("Reset Live Trail & Hits", self._reset_tracking)
        menu.addAction("Revert Entire Table to Stock", self._revert_table)

    def _sync_tb_styles(self) -> None:
        set_tb_active(self.view_toggle_btn, self.view_toggle_btn.isChecked())
        set_tb_active(self.live_btn, self.live_btn.isChecked())
        set_tb_active(self.fit_btn, self.fit_btn.isChecked())

    def _on_view_toggled(self, checked: bool) -> None:
        self.view_toggle_btn.setText("Curve" if checked else "Table")
        self.fit_btn.setVisible(checked)
        self.stack.setCurrentIndex(1 if checked else 0)
        self._sync_tb_styles()
        if checked:
            self._sync_table_canvas_geometry()

    def _on_fit_toggled(self, checked: bool) -> None:
        self._fit_to_card = bool(checked)
        self._sync_table_canvas_geometry()
        self._sync_tb_styles()
        opts = dict(self.spec.options)
        if opts.get("fit_to_card") != self._fit_to_card:
            opts["fit_to_card"] = self._fit_to_card
            self.spec = replace(self.spec, options=opts)
            self.options_updated.emit(self.spec.id, opts)

    def _sync_table_canvas_geometry(self) -> None:
        if self._fit_to_card:
            self.table_canvas.setMinimumSize(0, 0)
            self.table_canvas.setMaximumSize(16777215, 16777215)
            self._table_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._table_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._table_scroll.setWidgetResizable(True)
            vp = self._table_scroll.viewport().size()
            if vp.width() > 0 and vp.height() > 0:
                self.table_canvas.resize(vp)
            self.table_canvas.updateGeometry()
            self.table_canvas.update()
            return
        self._table_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._table_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._table_scroll.setWidgetResizable(False)
        pw, ph = self.table_canvas.preferred_size()
        vp = self._table_scroll.viewport().size()
        target_w = max(pw, vp.width())
        target_h = max(ph, vp.height())
        self.table_canvas.setFixedSize(target_w, target_h)
        self.table_canvas.update()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._sync_table_canvas_geometry()

    def _show_table_help(self) -> None:
        tip = getattr(self, "_table_help_text", "")
        if tip:
            show_help_popover(self._title_help_btn, tip, theme=self._theme)

    def _show_mirror_popover(self) -> None:
        tip = getattr(self, "_mirror_help_text", "")
        if tip:
            show_help_popover(self.mirror_badge, tip, theme=self._theme)

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        new_tid = str(spec.options.get("table_id", ""))
        if new_tid != self._table_id:
            self._table_id = new_tid
            self.curve_canvas.set_table_id(new_tid)
            self.table_canvas.set_table_id(new_tid)
        self._last_meta_sig = None
        self._last_render_sig = None
        self._ensure_watched()
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def _on_live_toggled(self, checked: bool) -> None:
        self.curve_canvas._show_live = checked
        self.table_canvas.set_crosshair(checked)
        self.curve_canvas.update()
        self._sync_tb_styles()

    def _sync_live_from_canvas(self) -> None:
        val = bool(self.table_canvas._crosshair)
        self.curve_canvas._show_live = val
        if self.live_btn.isChecked() != val:
            self.live_btn.blockSignals(True)
            self.live_btn.setChecked(val)
            self.live_btn.blockSignals(False)
        self.curve_canvas.update()
        self._sync_tb_styles()

    def _ensure_watched(self) -> None:
        session = self._get_session()
        tracker = self._get_tracker()
        if session is not None and self._table_id and tracker.session is session:
            try:
                tracker.watch_table(self._table_id)
            except KeyError:
                pass

    def _handle_edited(self) -> None:
        self._on_rom_edited()
        self._last_meta_sig = None
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def _revert_table(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            if session.revert_table(self._table_id):
                self._handle_edited()
        except (KeyError, ValueError, IndexError):
            pass

    def _reset_tracking(self) -> None:
        if self._table_id:
            self._get_tracker().reset(self._table_id, scope="all")
            self.curve_canvas.update()
            self.table_canvas.update()

    def _active_live_manager(self) -> Any | None:
        if self._get_live_tuning is None:
            return None
        mgr = self._get_live_tuning()
        if mgr is None or mgr.session is not self._get_session():
            return None
        return mgr

    def _cell_live_state(self, addr: int) -> LiveSyncState:
        mgr = self._active_live_manager()
        if mgr is None:
            return LiveSyncState.IDLE
        return mgr.cell_state(addr)

    def _table_live_state(self, tbl: Any) -> LiveSyncState:
        mgr = self._active_live_manager()
        if mgr is None:
            return LiveSyncState.IDLE
        try:
            return mgr.table_state(tbl)
        except TypeError:
            try:
                return mgr.table_state(tbl.id)
            except KeyError:
                return LiveSyncState.IDLE
        except KeyError:
            return LiveSyncState.IDLE

    def refresh_live_state(self) -> None:
        self._last_meta_sig = None
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def _clear_stale_meta(self) -> None:
        self._last_meta_sig = None
        self.unit_label.setText("")
        self.unit_label.hide()
        self.mirror_badge.hide()
        self.live_sync_badge.setText("")
        self.live_sync_badge.hide()
        self._table_help_text = ""
        self._mirror_help_text = ""
        self._title_help_btn.hide()
        self._last_live_txt = ""
        if hasattr(self, "live_readout"):
            self.live_readout.setText("")

    def _update_meta(self) -> None:
        t = self._theme
        session = self._get_session()
        if session is None or not self._table_id:
            self._clear_stale_meta()
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            self._clear_stale_meta()
            return
        tracker = self._get_tracker()
        rom_has_lt = session.definition.live_tuning is not None
        lt_state = self._table_live_state(tbl) if rom_has_lt else LiveSyncState.IDLE
        mod_n = len(session._modified_cells_cached(tbl.id))
        lt_mgr = self._get_live_tuning() if self._get_live_tuning is not None else None
        lt_armed = bool(
            rom_has_lt and lt_mgr is not None and lt_mgr.session is session and lt_mgr.armed
        )
        sig = (
            id(session),
            session.revision,
            t.name,
            round(current_ui_scale(), 2),
            mod_n,
            rom_has_lt,
            lt_state,
            lt_armed,
        )
        if sig != self._last_meta_sig:
            self._last_meta_sig = sig
            if rom_has_lt:
                lt_lbl, lt_accent, lt_tip = live_badge_presentation(
                    tbl,
                    lt_state,
                    t,
                    is_modified=mod_n > 0,
                    live_armed=lt_armed,
                )
                self.live_sync_badge.setText(lt_lbl)
                self.live_sync_badge.setToolTip(lt_tip)
                self.live_sync_badge.setStyleSheet(
                    f"color: {lt_accent}; border: 1px solid {lt_accent}; border-radius: 3px; "
                    f"background: transparent; padding: 0px 5px; font-family: {MONO_CSS}; "
                    f"font-size: {scaled_px(9)}px; font-weight: 700;"
                )
                self.live_sync_badge.show()
            else:
                self.live_sync_badge.hide()
            active_sc = session.active_scaling(tbl.id)
            x_sc = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
            unit = active_sc.units if active_sc else ""
            self.unit_label.setText(unit or "raw")
            self.unit_label.show()

            if not (self.spec.title or "").strip():
                self._title_label.setText(tbl.name)
                self._title_label.setToolTip(tbl.name)

            # Populate inline ? click tooltip with wrapped table & axis metadata.
            tbl_parts = [f"{tbl.name} ({tbl.cols} pts {tbl.storage_type})"]
            if isinstance(tbl.address, int):
                tbl_parts.append(f"ROM 0x{tbl.address:06X}" + (f" \u00b7 Unit: {unit}" if unit else ""))
            if tbl.has_mirrors:
                tbl_parts.extend(tbl.mirror_summary_lines())
            if tbl.description:
                tbl_parts.append(textwrap.fill(tbl.description, width=64))
            if tbl.x_axis is not None:
                ax = tbl.x_axis
                x_desc = getattr(ax, "description", "")
                x_addr = f"0x{ax.address:06X}" if ax.address is not None else "static"
                x_u_lbl = (x_sc.units if x_sc is not None else "") or "raw"
                tbl_parts.append(
                    f"X Axis: {ax.name} ({x_u_lbl}) \u00b7 {x_addr}"
                    + (f"\n{textwrap.fill(x_desc, width=64)}" if x_desc else "")
                )
            self._table_help_text = "\n".join(tbl_parts)
            self._title_help_btn.setToolTip("")
            self._title_help_btn.setAccessibleDescription(self._table_help_text)
            self._title_help_btn.show()

            if tbl.has_mirrors:
                mismatches = session.check_mirror_parity(table_id=tbl.id)
                label = (
                    f"{tbl.copy_count}x Diverged"
                    if mismatches
                    else (f"{tbl.copy_count}x Sync" if tbl.mirrors else "Axis Sync")
                )
                accent = t.amber if mismatches else t.cyan
                self.mirror_badge.setText(label)
                self.mirror_badge.setStyleSheet(
                    f"color: {accent}; border: 1px solid {accent}; border-radius: 3px; "
                    f"background: transparent; padding: 0px 5px; font-family: {MONO_CSS}; "
                    f"font-size: {scaled_px(10)}px; font-weight: 600;"
                )
                pop_lines = [
                    f"Synchronized copies ({tbl.name})",
                    *tbl.mirror_summary_lines(),
                    (
                        f"Status: DIVERGED ({len(mismatches)} region(s) differ). "
                        "Use ROM Info & Checksums to resync."
                        if mismatches
                        else "Status: In sync (edits write all copies atomically)."
                    ),
                ]
                self._mirror_help_text = "\n".join(pop_lines)
                self.mirror_badge.setToolTip("Click to inspect synchronized ROM addresses")
                self.mirror_badge.show()
            else:
                self._mirror_help_text = ""
                self.mirror_badge.hide()
            self._sync_table_canvas_geometry()

        live_txt = ""
        if tracker.session is session:
            try:
                st = tracker.state_for(tbl.id)
                if (
                    st.x_val is not None
                    and st.interpolated_output is not None
                    and math.isfinite(st.x_val)
                    and math.isfinite(st.interpolated_output)
                ):
                    live_out = st.interpolated_output
                    if st.fx is not None and math.isfinite(st.fx):
                        from nulz.rom.tracker import interpolate_map_output

                        try:
                            cur_mat = session.read_table_matrix_cached(tbl.id)
                            recalc_out = interpolate_map_output(cur_mat, 0.0, st.fx)
                            if recalc_out is not None and math.isfinite(recalc_out):
                                live_out = recalc_out
                        except (IndexError, ValueError):
                            pass
                    x_base = tbl.x_axis.scaling if tbl.x_axis is not None else None
                    x_act = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
                    disp_x, xu = convert_axis_live_value(st.x_val, x_base, x_act)
                    out_txt = session.active_scaling(tbl.id).format_value(live_out)
                    live_txt = f"{disp_x:.0f}{' ' + xu if xu else ''} -> {out_txt}"
            except KeyError:
                pass
        if live_txt != getattr(self, "_last_live_txt", None):
            self._last_live_txt = live_txt
            self.live_readout.setText(live_txt)

    def open_math_dialog(self, initial_text: str = "") -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.table(self._table_id)
        except KeyError:
            return
        self.table_canvas._clamp_selection()
        dlg = PclinkMathDialog(
            session,
            self._table_id,
            self.table_canvas.selected_cells,
            parent=self,
            initial_text=initial_text or None,
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.applied_count > 0:
            self._handle_edited()

    def open_axis_dialog(self) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.table(self._table_id)
            dlg = AxisSetupDialog(
                session, self._get_tracker(), self._table_id, self._get_catalog(), parent=self
            )
        except (KeyError, IndexError, ValueError):
            return
        if dlg.exec() == dlg.DialogCode.Accepted:
            self._handle_edited()

    def open_properties_dialog(self) -> None:
        from nulz.qt_ui.rom.dialogs import TablePropertiesDialog

        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            dlg = TablePropertiesDialog(session, self._table_id, parent=self)
        except (KeyError, IndexError, ValueError):
            return
        dlg.exec()

    def _populate_unit_menu(self, menu: QMenu) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            act = menu.addAction("(No ROM loaded)")
            act.setEnabled(False)
            return
        try:
            tbl = session.table(self._table_id)
            active = session.active_scaling(tbl.id)
        except KeyError:
            return
        avail = list(tbl.available_scalings)
        has_raw = any(
            s.expression.strip().lower() in ("", "x")
            and (s.units.strip().lower() == "raw" or s.name.strip().lower() == "raw")
            for s in avail
        )
        for idx, sc in enumerate(avail):
            label = sc.units or sc.name or f"Scaling {idx + 1}"
            if sc.name and sc.units and sc.name.lower() != sc.units.lower():
                label = f"{sc.units} ({sc.name})"
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(sc == active)
            act.triggered.connect(lambda _c=False, i=idx: self._select_table_scaling(i))
        if not has_raw:
            raw_act = menu.addAction("Raw (unscaled)")
            raw_act.setCheckable(True)
            raw_act.setChecked(
                active.expression.strip().lower() in ("", "x")
                and active.units.strip().lower() == "raw"
            )
            raw_act.triggered.connect(lambda _c=False: self._select_table_scaling("raw"))
        if tbl.x_axis is not None and tbl.x_axis.kind == "rom" and tbl.x_axis.address is not None:
            ax_avail = list(tbl.x_axis.available_scalings)
            if len(ax_avail) > 1 or tbl.x_axis.scaling.units.strip().lower() != "raw":
                ax_sub = menu.addMenu("X Axis Units")
                cur_ax = session.active_axis_scaling(tbl.id, "x")
                ax_has_raw = any(
                    s.expression.strip().lower() in ("", "x")
                    and (s.units.strip().lower() == "raw" or s.name.strip().lower() == "raw")
                    for s in ax_avail
                )
                for idx, sc in enumerate(ax_avail):
                    act = ax_sub.addAction(sc.units or sc.name or f"Scaling {idx + 1}")
                    act.setCheckable(True)
                    act.setChecked(sc == cur_ax)
                    act.triggered.connect(
                        lambda _c=False, i=idx: self._select_axis_scaling("x", i)
                    )
                if not ax_has_raw:
                    ra = ax_sub.addAction("Raw (unscaled)")
                    ra.setCheckable(True)
                    ra.setChecked(
                        cur_ax.expression.strip().lower() in ("", "x")
                        and cur_ax.units.strip().lower() == "raw"
                    )
                    ra.triggered.connect(lambda _c=False: self._select_axis_scaling("x", "raw"))

    def _open_unit_menu(self) -> None:
        menu = QMenu(self)
        self._populate_unit_menu(menu)
        menu.exec(self.unit_label.mapToGlobal(self.unit_label.rect().bottomLeft()))

    def _select_table_scaling(self, selector: int | str) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.set_table_scaling(self._table_id, selector)
        except (KeyError, IndexError, ValueError):
            return
        self._last_meta_sig = None
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def _select_axis_scaling(self, axis: str, selector: int | str) -> None:
        session = self._get_session()
        if session is None or not self._table_id:
            return
        try:
            session.set_axis_scaling(self._table_id, axis, selector)  # type: ignore[arg-type]
        except (KeyError, IndexError, ValueError):
            return
        self._last_meta_sig = None
        self._update_meta()
        self.curve_canvas.update()
        self.table_canvas.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._toolbar_wrap.setStyleSheet(
            f"QWidget#RomToolbarWrap {{ background-color: {theme.panel_head}; border-bottom: 1px solid {theme.thin}; }}"
        )
        fs10 = scaled_px(10)
        min_uh = scaled_px(16)
        max_uh = scaled_px(20)
        self.unit_label.setStyleSheet(
            f"QPushButton#RomUnitBtn {{ color: {theme.muted}; font-family: {MONO_CSS}; "
            f"font-size: {fs10}px; background: transparent; border: 1px solid transparent; "
            f"border-radius: 2px; padding: 0px 4px; min-height: {min_uh}px; max-height: {max_uh}px; }} "
            f"QPushButton#RomUnitBtn:hover {{ background-color: {theme.raised}; border-color: {theme.line}; }}"
        )
        self.live_readout.setStyleSheet(
            f"color: {theme.cyan}; font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 600;"
        )
        btn_s = scaled_px(16)
        self._title_help_btn.setFixedSize(btn_s, btn_s)
        self._title_help_btn.setStyleSheet("")
        self.curve_canvas.set_theme(theme)
        self.table_canvas.set_theme(theme)
        self._last_meta_sig = None
        self._last_render_sig = None
        self._update_meta()

    def refresh(self, ctx: WidgetRenderContext) -> None:
        super().refresh(ctx)
        self.render_tick(ctx)

    def render_tick(self, ctx: WidgetRenderContext) -> None:
        self._ensure_watched()
        session = self._get_session()
        rev = session.revision if session is not None else -1
        cmp_sess = session.compare_session if session is not None else None
        static_sig = (
            id(session) if session is not None else 0,
            rev,
            id(cmp_sess) if cmp_sess is not None else 0,
            cmp_sess.revision if cmp_sess is not None else -1,
            id(session.compare_bytes) if (session is not None and session.compare_bytes is not None) else 0,
            self.stack.currentIndex(),
            self._table_id,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            ctx.controller.data_epoch,
            self.table_canvas._view_mode,
        )
        player = getattr(ctx.controller, "player", None)
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        bucket = int(time.monotonic() * 10.0)
        static_changed = static_sig != getattr(self, "_last_static_sig", None)
        if not static_changed and streaming and bucket == getattr(self, "_last_render_bucket", -1):
            return
        self._last_static_sig = static_sig
        self._last_render_bucket = bucket
        self._update_meta()

        live_sig = None
        if session is not None and self._table_id:
            tracker = self._get_tracker()
            if tracker.session is session:
                try:
                    st = tracker.state_for(self._table_id)
                    if st.x_val is not None:
                        live_sig = round(st.x_val, 2)
                except KeyError:
                    pass
        sig = (static_sig, live_sig)
        if sig == getattr(self, "_last_render_sig", None):
            return
        self._last_render_sig = sig
        if self.stack.currentIndex() == 0:
            self.curve_canvas.update()
        else:
            self.table_canvas.update()
