"""3D ROM calibration card: heatmap table, 3D surface viewer, compact toolbar, and live readout."""

from __future__ import annotations

import math
import textwrap
import time
from typing import Any, Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPen, QPolygonF, QWheelEvent
from PySide6.QtWidgets import (
    QFrame,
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
from nulz.qt_ui.rom.heatmap import heatmap_color, rom_mono_font, set_tb_active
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
    scaled_px,
)
from nulz.rom.defs import ScalingDef
from nulz.rom.engine import RomSession
from nulz.rom.live_tuning import LiveSyncState
from nulz.rom.ops import TableViewMode, compute_view_matrix, nudge_selection
from nulz.rom.tracker import RomLiveTracker, convert_axis_live_value
from nulz.workspace import WidgetSpec


class _Rom3DSurfaceCanvas(QWidget):
    """Interactive pure-QPainter 3D surface viewer supporting Persp/Iso, wheel zoom, and Orbit/Edit Z-drag."""

    edited = Signal()
    math_requested = Signal(str)
    projection_toggled = Signal()
    edit_mode_toggled = Signal()
    view_toggle_requested = Signal()

    DEFAULT_YAW = -0.68
    DEFAULT_PITCH = 0.55
    DEFAULT_ZOOM = 1.0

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
        self._projection: str = "iso"  # "iso" | "persp"
        self._mode: str = "orbit"  # "orbit" | "edit"
        self._view_mode: TableViewMode = "current"
        self._yaw = self.DEFAULT_YAW
        self._pitch = self.DEFAULT_PITCH
        self._zoom = self.DEFAULT_ZOOM
        self._drag_last: QPoint | None = None
        self._box_start: QPointF | None = None
        self._box_cur: QPointF | None = None
        self._hover_node: tuple[int, int] | None = None
        self._edit_node: tuple[int, int] | None = None
        self._edit_start_vals: dict[tuple[int, int], float] = {}
        self._edit_start_y: float = 0.0
        self._edit_last_delta: float = 0.0
        self._projected_nodes: dict[tuple[int, int], QPointF] = {}
        self.setMinimumHeight(140)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def set_table_id(self, table_id: str) -> None:
        self._table_id = table_id
        self._edit_node = None
        self._hover_node = None
        self._edit_start_vals.clear()
        self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_projection(self, proj: str) -> None:
        self._projection = "iso" if proj == "iso" else "persp"
        self.update()

    def set_interaction_mode(self, mode: str) -> None:
        self._mode = "edit" if mode == "edit" else "orbit"
        self._sync_cursor()
        self.update()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self._view_mode = mode
        if mode != "current":
            self._edit_node = None
            self._edit_start_vals.clear()
        self._sync_cursor()
        self.update()

    def reset_camera(self) -> None:
        self._yaw = self.DEFAULT_YAW
        self._pitch = self.DEFAULT_PITCH
        self._zoom = self.DEFAULT_ZOOM
        self.update()

    def _selected_set(self) -> set[tuple[int, int]]:
        if self._get_selected is None:
            return set()
        return set(self._get_selected())

    def _anchor_cell(self) -> tuple[int, int] | None:
        if self._get_selected is None:
            return None
        cells = self._get_selected()
        return cells[0] if cells else None

    def _hit_vertex(self, pt: QPointF, max_dist: float = 14.0) -> tuple[int, int] | None:
        best: tuple[int, int] | None = None
        best_dist = max_dist
        for coord, scr in self._projected_nodes.items():
            d = math.hypot(scr.x() - pt.x(), scr.y() - pt.y())
            if d < best_dist:
                best_dist = d
                best = coord
        return best

    def _sync_cursor(self, mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
        if self._edit_node is not None:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            return
        if self._box_start is not None:
            self.setCursor(Qt.CursorShape.CrossCursor)
            return
        if self._drag_last is not None:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        if self._hover_node is not None:
            want_edit = self._view_mode == "current" and (
                (self._mode == "edit" and not alt and not shift)
                or (self._mode == "orbit" and not shift and self._hover_node in self._selected_set())
            )
            self.setCursor(
                Qt.CursorShape.SizeVerCursor if want_edit else Qt.CursorShape.PointingHandCursor
            )
        elif shift or (self._mode == "edit" and not alt):
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.OpenHandCursor)

    def _project_point(
        self, nx: float, ny: float, nz: float, w: float, h: float
    ) -> QPointF:
        cx = nx * 2.0 - 1.0
        cy = ny * 2.0 - 1.0
        cz = nz * 1.15 - 0.45
        cos_y, sin_y = math.cos(self._yaw), math.sin(self._yaw)
        cos_p, sin_p = math.cos(self._pitch), math.sin(self._pitch)

        rx = cx * cos_y - cy * sin_y
        ry = cx * sin_y + cy * cos_y
        rz = cz * cos_p - ry * sin_p
        depth = cz * sin_p + ry * cos_p

        scale = min(w, h) * 0.24 * self._zoom
        if self._projection == "persp":
            persp = 3.2 / max(1.2, 3.2 - depth * 0.85)
            scale *= persp
        return QPointF(w * 0.56 + rx * scale, h * 0.46 - rz * scale)

    def wheelEvent(self, event: QWheelEvent) -> None:
        dy = event.angleDelta().y()
        if dy != 0:
            factor = 1.1 if dy > 0 else (1.0 / 1.1)
            self._zoom = max(0.55, min(1.85, self._zoom * factor))
            self.update()
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        session = self._get_session()
        if not ctrl and key == Qt.Key.Key_P:
            self.projection_toggled.emit()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_E:
            self.edit_mode_toggled.emit()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_K:
            self.view_toggle_requested.emit()
            event.accept()
            return
        if not ctrl and key == Qt.Key.Key_R:
            self.reset_camera()
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F2):
            self.math_requested.emit("")
            event.accept()
            return
        nudge = classify_nudge_key(event)
        if nudge is not None and session is not None and self._table_id and self._view_mode == "current":
            steps, coarse = nudge
            sel = self._selected_set() or {(0, 0)}
            try:
                if session.active_scaling(self._table_id).is_writable and nudge_selection(
                    session, self._table_id, sel, steps=steps, coarse=coarse
                ):
                    self.edited.emit()
                    self.update()
            except (KeyError, ValueError, ZeroDivisionError, IndexError):
                pass
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Z and session is not None:
            if shift:
                if session.redo() is not None:
                    self.edited.emit()
                    self.update()
            elif session.undo() is not None:
                self.edited.emit()
                self.update()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Y and session is not None:
            if session.redo() is not None:
                self.edited.emit()
                self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            best = self._hit_vertex(event.position())
            if best is not None:
                if self._set_selected is not None and best not in self._selected_set():
                    self._set_selected([best], best)
                self.math_requested.emit("")
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setFocus()
        pt = event.position()
        mods = event.modifiers()
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier))
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        best = self._hit_vertex(pt)

        # Ctrl/Cmd+Click toggles a single vertex in/out of the multi-cell selection.
        if ctrl and best is not None and self._set_selected is not None:
            sel = self._selected_set()
            if best in sel and len(sel) > 1:
                sel.remove(best)
                next_anchor = self._anchor_cell()
                if next_anchor not in sel:
                    next_anchor = sorted(sel)[0]
                self._set_selected(sorted(sel), next_anchor)
            else:
                sel.add(best)
                self._set_selected(sorted(sel), best)
            self.update()
            event.accept()
            return

        # Shift+Click on a vertex selects the full rectangular cell range from anchor to vertex.
        if shift and best is not None and self._set_selected is not None:
            anchor = self._anchor_cell() or best
            r0, r1 = min(anchor[0], best[0]), max(anchor[0], best[0])
            c0, c1 = min(anchor[1], best[1]), max(anchor[1], best[1])
            cells = [(r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)]
            self._set_selected(cells, anchor)
            self.update()
            event.accept()
            return

        # Shift+Drag or Edit-mode drag on empty space starts a rubber-band box multi-select.
        if (shift and best is None) or (self._mode == "edit" and not alt and best is None):
            self._box_start = pt
            self._box_cur = pt
            self._sync_cursor(mods)
            self.update()
            event.accept()
            return

        want_z_edit = (
            self._view_mode == "current"
            and best is not None
            and not alt
            and (
                self._mode == "edit"
                or best in self._selected_set()
            )
        )
        if want_z_edit and best is not None:
            session = self._get_session()
            if session is not None:
                try:
                    scaling = session.active_scaling(self._table_id)
                except KeyError:
                    scaling = None
                if scaling is not None and not scaling.is_writable:
                    win = self.window()
                    if hasattr(win, "toasts"):
                        win.toasts.push(
                            f"Read-only scaling ({scaling.units}): cannot drag surface"
                        )
                    event.accept()
                    return
                sel = self._selected_set()
                if best in sel and len(sel) > 1:
                    targets = sorted(sel)
                else:
                    targets = [best]
                    if self._set_selected is not None:
                        self._set_selected(targets, best)
                try:
                    anchor_val = session.read_cell(self._table_id, best[0], best[1])
                except (KeyError, ValueError, IndexError):
                    anchor_val = math.nan
                if not math.isfinite(anchor_val):
                    event.accept()
                    return
                self._edit_node = best
                self._edit_start_vals = {}
                for cell in targets:
                    try:
                        val = session.read_cell(self._table_id, cell[0], cell[1])
                    except (KeyError, ValueError, IndexError):
                        continue
                    if math.isfinite(val):
                        self._edit_start_vals[cell] = val
                self._edit_start_y = float(pt.y())
                self._edit_last_delta = 0.0
                self._sync_cursor(mods)
                self.update()
                event.accept()
                return
        if best is not None and not alt and self._set_selected is not None:
            self._set_selected([best], best)
        self._drag_last = pt.toPoint()
        self._sync_cursor(mods)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pt = event.position()
        mods = event.modifiers()
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            hovered = self._hit_vertex(pt)
            if hovered != self._hover_node:
                self._hover_node = hovered
                self.update()
            self._sync_cursor(mods)
            return
        if self._box_start is not None:
            self._box_cur = pt
            box = QRectF(self._box_start, self._box_cur).normalized()
            if self._set_selected is not None:
                picked = [
                    coord
                    for coord, scr in self._projected_nodes.items()
                    if box.contains(scr)
                ]
                if picked:
                    picked.sort()
                    self._set_selected(picked, picked[0])
            self.update()
            event.accept()
            return
        if self._edit_node is not None and self._edit_start_vals:
            session = self._get_session()
            if session is not None:
                try:
                    scaling = session.active_scaling(self._table_id)
                    dy = self._edit_start_y - float(pt.y())
                    delta = (dy / 12.0) * scaling.fine_step()
                    self._edit_last_delta = delta
                    updates = {
                        cell: base_val + delta
                        for cell, base_val in self._edit_start_vals.items()
                        if math.isfinite(base_val + delta)
                    }
                    if updates and session.write_table_cells(
                        self._table_id,
                        updates,
                        label="3D surface drag",
                    ):
                        self.edited.emit()
                except (KeyError, ValueError, ZeroDivisionError, IndexError, OverflowError):
                    pass
                self.update()
            event.accept()
            return
        if self._drag_last is not None:
            pt_i = pt.toPoint()
            dx = pt_i.x() - self._drag_last.x()
            dy = pt_i.y() - self._drag_last.y()
            self._yaw += dx * 0.012
            self._pitch = max(0.15, min(1.35, self._pitch + dy * 0.01))
            self._drag_last = pt_i
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_last = None
        self._box_start = None
        self._box_cur = None
        self._edit_node = None
        self._edit_start_vals.clear()
        self._sync_cursor(event.modifiers())
        self.update()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:
        if self._hover_node is not None:
            self._hover_node = None
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        try:
            self._paint_surface(painter)
        finally:
            painter.end()

    def _paint_surface(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.surface))
        self._projected_nodes.clear()

        session = self._get_session()
        if session is None or not self._table_id:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) for 3D surface")
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Table not in loaded ROM")
            return

        try:
            if self._view_mode == "current":
                mat = session.read_table_matrix_cached(tbl.id)
            else:
                raw_view = compute_view_matrix(session, tbl.id, self._view_mode)
                mat = tuple(
                    tuple(float(v) if v is not None else math.nan for v in row)
                    for row in raw_view
                )
            x_vals = session.read_axis_values_cached(tbl.id, "x")
            y_vals = session.read_axis_values_cached(tbl.id, "y")
        except (ValueError, IndexError) as exc:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, f"Cannot render surface: {exc}")
            return
        rows, cols = tbl.rows, tbl.cols
        vals = [v for row in mat for v in row if math.isfinite(v)]
        vmin = min(vals) if vals else 0.0
        vmax = max(vals) if vals else 1.0
        vspan = (vmax - vmin) if abs(vmax - vmin) > 1e-9 else 1.0
        scaling = session.active_scaling(tbl.id)
        x_scaling = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        y_scaling = session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
        unit = "%" if self._view_mode == "pct_diff" else (scaling.units or "")

        def _fmt_z(val: float, *, with_unit: bool = False) -> str:
            if not math.isfinite(val):
                return "--"
            if self._view_mode == "pct_diff":
                return f"{val:+.1f}%"
            txt = scaling.format_value(val)
            if with_unit and unit and not txt.endswith(unit):
                return f"{txt} {unit}"
            return txt

        def _fmt_ax(ax_sc, values, idx: int) -> str:
            if ax_sc is not None and 0 <= idx < len(values) and isinstance(values[idx], (int, float)):
                return ax_sc.format_value(values[idx])
            return str(idx)

        w, h = float(self.width()), float(self.height())
        # Base floor grid (z = 0) matching prototype 3D surface stage.
        floor_pen = QPen(QColor(t.thin), 0.9)
        painter.setPen(floor_pen)
        grid_steps = 4
        for gi in range(grid_steps + 1):
            gf = gi / grid_steps
            painter.drawLine(
                self._project_point(gf, 0.0, 0.0, w, h),
                self._project_point(gf, 1.0, 0.0, w, h),
            )
            painter.drawLine(
                self._project_point(0.0, gf, 0.0, w, h),
                self._project_point(1.0, gf, 0.0, w, h),
            )

        # Colored 3D coordinate axes (Z neutral, Y orange, X cyan) with tick values and captions.
        z0 = self._project_point(0.0, 0.0, 0.0, w, h)
        z_mid = self._project_point(0.0, 0.0, 0.5, w, h)
        z1 = self._project_point(0.0, 0.0, 1.0, w, h)
        y1 = self._project_point(0.0, 1.0, 0.0, w, h)
        x1 = self._project_point(1.0, 1.0, 0.0, w, h)

        # Z axis vertical rule + 3 ticks.
        painter.setPen(QPen(QColor(t.muted), 1.1))
        painter.drawLine(z0, z1)
        painter.setFont(rom_mono_font(9, bold=False))
        z_mid_val = 0.5 * (vmin + vmax)
        z_ticks = (
            (z1, _fmt_z(vmax, with_unit=True)),
            (z_mid, _fmt_z(z_mid_val)),
            (z0, _fmt_z(vmin)),
        )
        for zpt, ztxt in z_ticks:
            painter.setPen(QPen(QColor(t.muted), 1.0))
            painter.drawLine(QPointF(zpt.x() - 4.0, zpt.y()), zpt)
            painter.setPen(QColor(t.soft))
            tw = painter.fontMetrics().horizontalAdvance(ztxt)
            painter.drawText(
                QRectF(zpt.x() - tw - 8.0, zpt.y() - 7.0, tw + 2.0, 14.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ztxt,
            )

        # Orange Y axis (nx=0, ny=0..1, nz=0).
        y_col = QColor(t.trace_orange)
        painter.setPen(QPen(y_col, 1.6))
        painter.drawLine(z0, y1)
        y_mid_pt = self._project_point(0.0, 0.5, 0.0, w, h)
        painter.setFont(rom_mono_font(9, bold=False))
        painter.setPen(QColor(t.soft))
        for ny_i, ypt in ((0, z0), (rows // 2, y_mid_pt), (rows - 1, y1)):
            ytxt = _fmt_ax(y_scaling, y_vals, ny_i)
            tw = painter.fontMetrics().horizontalAdvance(ytxt)
            painter.drawText(
                QRectF(ypt.x() - tw - 6.0, ypt.y() + 2.0, tw + 4.0, 13.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ytxt,
            )
        y_axis_name = tbl.y_axis.name if tbl.y_axis else "Y"
        if y_scaling is not None and y_scaling.units and y_scaling.units not in y_axis_name:
            y_axis_name = f"{y_axis_name} ({y_scaling.units})"
        painter.setFont(rom_mono_font(10, bold=True))
        painter.setPen(y_col)
        yw = painter.fontMetrics().horizontalAdvance(y_axis_name)
        painter.drawText(
            QRectF(y_mid_pt.x() - yw - 12.0, y_mid_pt.y() + 14.0, yw + 6.0, 15.0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            y_axis_name,
        )

        # Cyan X axis (nx=0..1, ny=1, nz=0).
        x_col = QColor(t.cyan)
        painter.setPen(QPen(x_col, 1.6))
        painter.drawLine(y1, x1)
        x_mid_pt = self._project_point(0.5, 1.0, 0.0, w, h)
        painter.setFont(rom_mono_font(9, bold=False))
        painter.setPen(QColor(t.soft))
        for nx_i, xpt in ((0, y1), (cols // 2, x_mid_pt), (cols - 1, x1)):
            xtxt = _fmt_ax(x_scaling, x_vals, nx_i)
            tw = painter.fontMetrics().horizontalAdvance(xtxt)
            painter.drawText(
                QRectF(xpt.x() + 5.0, xpt.y() + 2.0, tw + 4.0, 13.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                xtxt,
            )
        x_axis_name = tbl.x_axis.name if tbl.x_axis else "X"
        if x_scaling is not None and x_scaling.units and x_scaling.units not in x_axis_name:
            x_axis_name = f"{x_axis_name} ({x_scaling.units})"
        painter.setFont(rom_mono_font(10, bold=True))
        painter.setPen(x_col)
        xw = painter.fontMetrics().horizontalAdvance(x_axis_name)
        painter.drawText(
            QRectF(x_mid_pt.x() + 10.0, x_mid_pt.y() + 14.0, xw + 6.0, 15.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            x_axis_name,
        )

        pts: list[list[QPointF]] = []
        self._projected_nodes.clear()
        for r in range(rows):
            ny = r / max(1, rows - 1)
            row_pts: list[QPointF] = []
            for c in range(cols):
                nx = c / max(1, cols - 1)
                raw_v = mat[r][c]
                nz = ((raw_v - vmin) / vspan) if math.isfinite(raw_v) else 0.0
                p = self._project_point(nx, ny, nz, w, h)
                row_pts.append(p)
                self._projected_nodes[(r, c)] = p
            pts.append(row_pts)

        quads = []
        for r in range(rows - 1):
            for c in range(cols - 1):
                corners = (mat[r][c], mat[r][c + 1], mat[r + 1][c], mat[r + 1][c + 1])
                if not all(math.isfinite(v) for v in corners):
                    continue
                avg_val = 0.25 * sum(corners)
                poly = QPolygonF([
                    pts[r][c],
                    pts[r][c + 1],
                    pts[r + 1][c + 1],
                    pts[r + 1][c],
                ])
                sort_y = 0.25 * (
                    pts[r][c].y() + pts[r][c + 1].y() + pts[r + 1][c + 1].y() + pts[r + 1][c].y()
                )
                quads.append((sort_y, (avg_val - vmin) / vspan, poly))
        quads.sort(key=lambda item: item[0])

        wire_pen = QPen(QColor("#181b20" if t.is_dark else t.line), 0.75)
        for _sy, norm_v, poly in quads:
            fill = heatmap_color(norm_v, t)
            fill.setAlpha(225)
            painter.setBrush(fill)
            painter.setPen(wire_pen)
            painter.drawPolygon(poly)

        # Draw selected and hovered vertices (prototype blue-ring white handle).
        sel_cells = self._selected_set()
        anchor = self._anchor_cell()
        for cell in sel_cells:
            scr = self._projected_nodes.get(cell)
            if scr is None:
                continue
            is_anchor = cell == anchor or cell == self._edit_node
            if is_anchor:
                painter.setPen(QPen(QColor("#ffffff" if t.is_dark else t.text), 1.8))
                painter.setBrush(QColor(t.trace_blue))
                painter.drawEllipse(scr, 4.8, 4.8)
            else:
                painter.setPen(QPen(QColor(t.cyan), 1.4))
                painter.setBrush(QColor(t.cyan))
                painter.drawEllipse(scr, 3.0, 3.0)

        if self._hover_node is not None and self._hover_node != self._edit_node:
            hscr = self._projected_nodes.get(self._hover_node)
            if hscr is not None:
                painter.setPen(QPen(QColor("#ffffff" if t.is_dark else t.text), 1.6))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(hscr, 6.0, 6.0)

        # Live operating point + pink trail on the 3D surface (current view only).
        tracker = self._get_tracker()
        live_line = ""
        if self._view_mode == "current" and tracker.session is session:
            state = tracker.state_for(tbl.id)
            if (
                state.fx is not None
                and state.fy is not None
                and state.interpolated_output is not None
                and math.isfinite(state.fx)
                and math.isfinite(state.fy)
                and math.isfinite(state.interpolated_output)
            ):
                from nulz.rom.tracker import interpolate_map_output

                trail_pts = []
                for tp in state.trail:
                    nx = tp.fx / max(1, cols - 1)
                    ny = tp.fy / max(1, rows - 1)
                    tp_z = interpolate_map_output(mat, tp.fy, tp.fx)
                    z_val = tp_z if (tp_z is not None and math.isfinite(tp_z)) else state.interpolated_output
                    nz = (z_val - vmin) / vspan
                    trail_pts.append(self._project_point(nx, ny, nz, w, h))
                if len(trail_pts) >= 2:
                    painter.setPen(QPen(QColor("#f46b92"), 2.0))
                    for i in range(len(trail_pts) - 1):
                        painter.drawLine(trail_pts[i], trail_pts[i + 1])
                lx = state.fx / max(1, cols - 1)
                ly = state.fy / max(1, rows - 1)
                live_z_calc = interpolate_map_output(mat, state.fy, state.fx)
                live_out = (
                    live_z_calc
                    if (live_z_calc is not None and math.isfinite(live_z_calc))
                    else state.interpolated_output
                )
                lz = (live_out - vmin) / vspan
                lp = self._project_point(lx, ly, lz, w, h)
                painter.setPen(QPen(QColor("#101216" if t.is_dark else "#ffffff"), 1.6))
                painter.setBrush(QColor(t.trace_cyan))
                painter.drawEllipse(lp, 4.8, 4.8)
                x_base = tbl.x_axis.scaling if tbl.x_axis is not None else None
                y_base = tbl.y_axis.scaling if tbl.y_axis is not None else None
                if state.x_val is not None and math.isfinite(state.x_val):
                    disp_x, xu = convert_axis_live_value(state.x_val, x_base, x_scaling)
                    xv_s = f"{disp_x:.0f}{' ' + xu if xu else ''}"
                else:
                    xv_s = "--"
                if state.y_val is not None and math.isfinite(state.y_val):
                    disp_y, yu = convert_axis_live_value(state.y_val, y_base, y_scaling)
                    yv_s = f"{disp_y:.1f}{' ' + yu if yu else ''}"
                else:
                    yv_s = "--"
                live_line = f"Live: {xv_s} \u00b7 {yv_s} -> {scaling.format_value(live_out)}"

        # Floating drag tooltip near edited vertex.
        if self._edit_node is not None:
            er, ec = self._edit_node
            escr = self._projected_nodes.get(self._edit_node)
            xv = _fmt_ax(x_scaling, x_vals, ec)
            yv = _fmt_ax(y_scaling, y_vals, er)
            cur_v = mat[er][ec]
            n_cells = len(self._edit_start_vals)
            suffix = f" ({n_cells} cells)" if n_cells > 1 else ""
            tip = f"{xv} \u00b7 {yv} -> {scaling.format_value(cur_v)} ({self._edit_last_delta:+.2f}){suffix}"
            if escr is not None:
                painter.setFont(rom_mono_font(9, bold=True))
                tw = painter.fontMetrics().horizontalAdvance(tip) + 12.0
                tx = max(6.0, min(w - tw - 6.0, escr.x() + 10.0))
                ty = max(22.0, min(h - 36.0, escr.y() - 24.0))
                trect = QRectF(tx, ty, tw, 18.0)
                painter.setPen(QPen(QColor(t.amber), 1.0))
                painter.setBrush(QColor(t.bg))
                painter.drawRoundedRect(trect, 2.0, 2.0)
                painter.setPen(QColor(t.amber))
                painter.drawText(trect, Qt.AlignmentFlag.AlignCenter, tip)

        # Rubber-band multi-select marquee box.
        if self._box_start is not None and self._box_cur is not None:
            box = QRectF(self._box_start, self._box_cur).normalized()
            fill = QColor(t.cyan)
            fill.setAlpha(45)
            painter.setBrush(fill)
            painter.setPen(QPen(QColor(t.cyan), 1.3, Qt.PenStyle.DashLine))
            painter.drawRect(box)

        # Prototype top-left inspector info box (Y, X, Value, Selection, Live).
        focus_cell = self._edit_node or self._hover_node or anchor or (0, 0)
        fr = max(0, min(rows - 1, focus_cell[0]))
        fc = max(0, min(cols - 1, focus_cell[1]))
        val_str = _fmt_z(mat[fr][fc])
        val_label = (
            f"Value: {val_str}"
            if self._view_mode == "pct_diff" or not unit
            else f"Value ({unit}): {val_str}"
        )
        info_rows: list[tuple[QColor, str]] = [
            (y_col, f"{y_axis_name}: {_fmt_ax(y_scaling, y_vals, fr)}"),
            (x_col, f"{x_axis_name}: {_fmt_ax(x_scaling, x_vals, fc)}"),
            (QColor(t.text), val_label),
        ]
        if len(sel_cells) > 1:
            info_rows.append((QColor(t.amber), f"Selected: {len(sel_cells)} cells"))
        if live_line:
            info_rows.append((QColor(t.trace_cyan), live_line))
        painter.setFont(rom_mono_font(10, bold=True))
        fm_info = painter.fontMetrics()
        box_w = max(fm_info.horizontalAdvance(txt) for _c, txt in info_rows) + 18.0
        box_h = len(info_rows) * 16.0 + 10.0
        info_rect = QRectF(10.0, 8.0, min(box_w, max(120.0, w * 0.48)), box_h)
        bg_box = QColor(t.bg)
        bg_box.setAlpha(215)
        painter.setBrush(bg_box)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(info_rect, 2.0, 2.0)
        for i, (col, txt) in enumerate(info_rows):
            painter.setPen(col)
            painter.drawText(
                QRectF(info_rect.left() + 8.0, info_rect.top() + 5.0 + i * 16.0, info_rect.width() - 14.0, 16.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                txt,
            )

        # Prototype bottom-left bordered shortcut hint bar.
        hint_txt = "Shift+click/drag: select \u00b7 Ctrl+click: toggle \u00b7 Drag handle: Z edit \u00b7 Drag: orbit \u00b7 P proj \u00b7 K table"
        painter.setFont(rom_mono_font(9, bold=False))
        hw = min(w - 20.0, painter.fontMetrics().horizontalAdvance(hint_txt) + 16.0)
        hrect = QRectF(10.0, h - 25.0, hw, 18.0)
        painter.setBrush(bg_box)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(hrect, 2.0, 2.0)
        painter.setPen(QColor(t.muted))
        painter.drawText(hrect.adjusted(7, 0, -7, 0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hint_txt)


class Rom3DWidgetCard(WidgetCardBase):
    """3D ROM calibration widget card matching the prototype's compact chips, axis captions, and live readout."""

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
        self._hit_cycle = ("hits", "avg", "off")
        self._hit_idx = 0
        self._last_meta_sig: tuple | None = None

        # Table help (?) badge immediately to the right of card title.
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

        self.surface_btn = QPushButton("3D", self._toolbar_wrap)
        self.surface_btn.setObjectName("RomTbBtn")
        self.surface_btn.setCheckable(True)
        self.surface_btn.setToolTip("Toggle 3D Surface / Table view (K)")
        self.surface_btn.toggled.connect(self._on_surface_toggled)
        bar.addWidget(self.surface_btn)

        self.heat_btn = QPushButton("Heat", self._toolbar_wrap)
        self.heat_btn.setObjectName("RomTbBtn")
        self.heat_btn.setCheckable(True)
        self.heat_btn.setChecked(True)
        self.heat_btn.setToolTip("Toggle heatmap gradient (H)")
        self.heat_btn.toggled.connect(self._on_heat_toggled)
        bar.addWidget(self.heat_btn)

        self.cross_btn = QPushButton("Cross", self._toolbar_wrap)
        self.cross_btn.setObjectName("RomTbBtn")
        self.cross_btn.setCheckable(True)
        self.cross_btn.setChecked(True)
        self.cross_btn.setToolTip("Logged value crosshairs")
        self.cross_btn.toggled.connect(self._on_cross_toggled)
        bar.addWidget(self.cross_btn)

        self.trail_btn = QPushButton("Trail", self._toolbar_wrap)
        self.trail_btn.setObjectName("RomTbBtn")
        self.trail_btn.setCheckable(True)
        self.trail_btn.setChecked(True)
        self.trail_btn.setToolTip("Snake trail")
        self.trail_btn.toggled.connect(self._on_trail_toggled)
        bar.addWidget(self.trail_btn)

        self.hits_btn = QPushButton("Hits", self._toolbar_wrap)
        self.hits_btn.setObjectName("RomTbBtn")
        self.hits_btn.setToolTip("Cycle cell overlay: Hits / Log Avg / Off")
        self.hits_btn.clicked.connect(self._cycle_hits)
        bar.addWidget(self.hits_btn)

        self.fit_btn = QPushButton("Fit", self._toolbar_wrap)
        self.fit_btn.setObjectName("RomTbBtn")
        self.fit_btn.setCheckable(True)
        self.fit_btn.setChecked(self._fit_to_card)
        self.fit_btn.setToolTip("Scale table to fit card instead of scrolling")
        self.fit_btn.toggled.connect(self._on_fit_toggled)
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

        self.cmp_pill = QLabel("", self._toolbar_wrap)
        self.cmp_pill.hide()
        bar.addWidget(self.cmp_pill)

        self.unit_label = QPushButton("", self._toolbar_wrap)
        self.unit_label.setObjectName("RomUnitBtn")
        self.unit_label.setFlat(True)
        self.unit_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.unit_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.unit_label.setToolTip("Click to switch display units (Metric / Imperial / Raw)")
        self.unit_label.clicked.connect(self._open_unit_menu)
        bar.addWidget(self.unit_label)

        self.dirty_label = QLabel("", self._toolbar_wrap)
        self.dirty_label.hide()
        bar.addWidget(self.dirty_label)

        self.live_readout = QLabel("", self._toolbar_wrap)
        bar.addWidget(self.live_readout)

        vbox.addWidget(self._toolbar_wrap)

        self._caption_wrap = QWidget(self.body)
        self._caption_wrap.setObjectName("RomCaptionWrap")
        cap = QHBoxLayout(self._caption_wrap)
        cap.setContentsMargins(8, 2, 8, 2)
        cap.setSpacing(5)
        self._cap_left = QLabel("", self._caption_wrap)
        self._cap_right = QLabel("", self._caption_wrap)
        self._x_help_btn = QPushButton("?", self._caption_wrap)
        self._x_help_btn.setObjectName("HelpBadgeBtn")
        self._x_help_btn.setFixedSize(16, 16)
        self._x_help_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._x_help_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._x_help_btn.clicked.connect(self._show_x_axis_help)
        cap.addWidget(self._cap_left, 1)
        cap.addWidget(self._cap_right)
        cap.addWidget(self._x_help_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        vbox.addWidget(self._caption_wrap)

        self.stack = QStackedWidget(self.body)

        # Table page wrapped in a QScrollArea for optional overscroll vs fit-to-card scaling.
        self._table_scroll = QScrollArea(self.stack)
        self._table_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._table_scroll.setWidgetResizable(self._fit_to_card)
        self._table_scroll.viewport().installEventFilter(self)

        self.table_canvas = _RomTableCanvas(
            get_session,
            get_tracker,
            self._table_id,
            self._table_scroll,
            cell_live_state_fn=self._cell_live_state,
        )
        self.table_canvas.edited.connect(self._handle_edited)
        self.table_canvas.math_requested.connect(self.open_math_dialog)
        self.table_canvas.axis_setup_requested.connect(self.open_axis_dialog)
        self.table_canvas.view_toggle_requested.connect(self._toggle_surface_view)
        self.table_canvas.projection_requested.connect(self._apply_projection_from_menu)
        self.table_canvas.overlay_changed.connect(self._sync_buttons_from_canvas)
        self._table_scroll.setWidget(self.table_canvas)

        # 3D Surface page with prototype top-right segmented overlay: [Orbit|Edit] [Persp|Iso] [Reset].
        self.surface_canvas = _Rom3DSurfaceCanvas(
            get_session,
            get_tracker,
            self._table_id,
            get_selected=lambda: self.table_canvas.selected_cells,
            set_selected=lambda cells, anchor: self.table_canvas.select_cells(cells, anchor=anchor),
            parent=self.stack,
        )
        self.surface_canvas.edited.connect(self._handle_edited)
        self.surface_canvas.math_requested.connect(self.open_math_dialog)
        self.surface_canvas.projection_toggled.connect(
            lambda: self.proj_btn.setChecked(not self.proj_btn.isChecked())
        )
        self.surface_canvas.edit_mode_toggled.connect(
            lambda: self.edit_mode_btn.setChecked(not self.edit_mode_btn.isChecked())
        )
        self.surface_canvas.view_toggle_requested.connect(self._toggle_surface_view)

        self._cam_overlay = QWidget(self.surface_canvas)
        cam_row = QHBoxLayout(self._cam_overlay)
        cam_row.setContentsMargins(0, 0, 0, 0)
        cam_row.setSpacing(6)

        # Orbit | Edit segmented pair
        mode_seg = QHBoxLayout()
        mode_seg.setSpacing(0)
        self._orbit_seg_btn = QPushButton("Orbit", self._cam_overlay)
        self._orbit_seg_btn.setFixedHeight(22)
        self._orbit_seg_btn.clicked.connect(lambda: self.edit_mode_btn.setChecked(False))
        self.edit_mode_btn = QPushButton("Edit", self._cam_overlay)
        self.edit_mode_btn.setCheckable(True)
        self.edit_mode_btn.setFixedHeight(22)
        self.edit_mode_btn.setToolTip("Toggle Orbit / Edit Z drag mode (E)")
        self.edit_mode_btn.toggled.connect(self._on_edit_mode_toggled)
        mode_seg.addWidget(self._orbit_seg_btn)
        mode_seg.addWidget(self.edit_mode_btn)
        cam_row.addLayout(mode_seg)

        # Persp | Iso segmented pair
        proj_seg = QHBoxLayout()
        proj_seg.setSpacing(0)
        self._persp_seg_btn = QPushButton("Persp", self._cam_overlay)
        self._persp_seg_btn.setFixedHeight(22)
        self._persp_seg_btn.clicked.connect(lambda: self.proj_btn.setChecked(False))
        self.proj_btn = QPushButton("Iso", self._cam_overlay)
        self.proj_btn.setCheckable(True)
        self.proj_btn.setChecked(True)
        self.proj_btn.setFixedHeight(22)
        self.proj_btn.setToolTip("Toggle Perspective / Isometric projection (P)")
        self.proj_btn.toggled.connect(self._on_proj_toggled)
        proj_seg.addWidget(self._persp_seg_btn)
        proj_seg.addWidget(self.proj_btn)
        cam_row.addLayout(proj_seg)

        self.reset_cam_btn = QPushButton("Reset", self._cam_overlay)
        self.reset_cam_btn.setFixedHeight(22)
        self.reset_cam_btn.setToolTip("Reset 3D camera orbit and zoom (R)")
        self.reset_cam_btn.clicked.connect(self.surface_canvas.reset_camera)
        cam_row.addWidget(self.reset_cam_btn)
        self._cam_overlay.adjustSize()
        self.surface_canvas.installEventFilter(self)

        self.stack.addWidget(self._table_scroll)
        self.stack.addWidget(self.surface_canvas)
        vbox.addWidget(self.stack, 1)

        self._sync_tb_styles()
        self._ensure_watched()
        self._update_meta()
        self._sync_table_canvas_size()

    def set_view_mode(self, mode: TableViewMode) -> None:
        self.table_canvas.set_view_mode(mode)
        self.surface_canvas.set_view_mode(mode)
        self._last_meta_sig = None
        self._update_meta()

    def extra_menu_actions(self, menu: QMenu) -> None:
        menu.addAction("Edit Value...\tEnter", self.open_math_dialog)
        menu.addAction("Axis Setup...\tX", self.open_axis_dialog)
        menu.addAction("Table Properties & Raw Hex...", self.open_properties_dialog)
        units_menu = menu.addMenu("Display Units")
        self._populate_unit_menu(units_menu)
        menu.addSeparator()
        menu.addAction(
            "Switch to Table View\tK" if self.surface_btn.isChecked() else "Switch to Graphic View\tK",
            self._toggle_surface_view,
        )
        for label, checked, cb in (
            ("Fit Table to Card (Scale)", self._fit_to_card, self.fit_btn.setChecked),
            ("Colour Gradient\tH", self.table_canvas._gradient, self.table_canvas.set_gradient),
            ("Reverse Load Axis", self.table_canvas._reverse_y, self.table_canvas.set_reverse_y),
            ("Logged Value Cross Hairs", self.table_canvas._crosshair, self.table_canvas.set_crosshair),
            ("Snake Trail", self.table_canvas._snake_trail, self.table_canvas.set_snake_trail),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(checked)
            act.triggered.connect(lambda c=False, fn=cb: fn(bool(c)))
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

    def _toggle_surface_view(self) -> None:
        self.surface_btn.setChecked(not self.surface_btn.isChecked())

    def _apply_projection_from_menu(self, proj: str) -> None:
        self.proj_btn.setChecked(proj == "iso")

    def _sync_buttons_from_canvas(self) -> None:
        for btn, val in (
            (self.heat_btn, self.table_canvas._gradient),
            (self.cross_btn, self.table_canvas._crosshair),
            (self.trail_btn, self.table_canvas._snake_trail),
        ):
            if btn.isChecked() != val:
                btn.blockSignals(True)
                btn.setChecked(val)
                btn.blockSignals(False)
        hm = self.table_canvas._hit_mode
        if hm in self._hit_cycle:
            self._hit_idx = self._hit_cycle.index(hm)
        self.hits_btn.setText("Hits" if hm == "hits" else ("Log Avg" if hm == "avg" else "Hits:Off"))
        self._sync_tb_styles()

    def _sync_tb_styles(self) -> None:
        set_tb_active(self.surface_btn, self.surface_btn.isChecked())
        set_tb_active(self.heat_btn, self.heat_btn.isChecked())
        set_tb_active(self.cross_btn, self.cross_btn.isChecked())
        set_tb_active(self.trail_btn, self.trail_btn.isChecked())
        set_tb_active(self.hits_btn, self._hit_cycle[self._hit_idx] != "off")
        set_tb_active(self.fit_btn, self.fit_btn.isChecked())
        self._style_cam_overlay()

    def _style_cam_overlay(self) -> None:
        t = self._theme
        is_edit = self.edit_mode_btn.isChecked()
        is_iso = self.proj_btn.isChecked()

        def _seg_css(active: bool) -> str:
            bot = t.cyan if active else t.line
            fg = t.cyan if active else t.muted
            return (
                f"background-color: {t.bg}; color: {fg}; border: 1px solid {t.line}; "
                f"border-bottom: 2px solid {bot}; border-radius: 0; padding: 0 8px; "
                f"font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
            )

        self._orbit_seg_btn.setStyleSheet(_seg_css(not is_edit))
        self.edit_mode_btn.setStyleSheet(_seg_css(is_edit))
        self._persp_seg_btn.setStyleSheet(_seg_css(not is_iso))
        self.proj_btn.setStyleSheet(_seg_css(is_iso))
        self.reset_cam_btn.setStyleSheet(
            f"background-color: {t.bg}; color: {t.text}; border: 1px solid {t.line}; "
            f"border-radius: 2px; padding: 0 8px; font-family: {MONO_CSS}; font-size: 10px; font-weight: 600;"
        )
        self._cam_overlay.adjustSize()
        self._position_cam_overlay()

    def _position_cam_overlay(self) -> None:
        w = self.surface_canvas.width()
        ow = self._cam_overlay.width()
        self._cam_overlay.move(max(8, w - ow - 10), 8)
        self._cam_overlay.raise_()

    def _on_fit_toggled(self, checked: bool) -> None:
        self._fit_to_card = bool(checked)
        self._sync_table_canvas_size()
        self._sync_tb_styles()
        opts = dict(self.spec.options)
        if opts.get("fit_to_card") != self._fit_to_card:
            opts["fit_to_card"] = self._fit_to_card
            self.options_updated.emit(self.spec.id, opts)

    def _sync_table_canvas_size(self) -> None:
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
        vp = self._table_scroll.viewport()
        pref_w, pref_h = self.table_canvas.preferred_size()
        target_w = max(vp.width(), pref_w)
        target_h = max(vp.height(), pref_h)
        self.table_canvas.setFixedSize(target_w, target_h)
        self.table_canvas.update()

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Resize:
            if obj is self._table_scroll.viewport():
                self._sync_table_canvas_size()
            elif obj is self.surface_canvas:
                self._position_cam_overlay()
        return super().eventFilter(obj, event)

    def _show_table_help(self) -> None:
        tip = getattr(self, "_table_help_text", "")
        if tip:
            show_help_popover(self._title_help_btn, tip, theme=self._theme)

    def _show_x_axis_help(self) -> None:
        tip = getattr(self, "_x_axis_help_text", "")
        if tip:
            show_help_popover(self._x_help_btn, tip, theme=self._theme)

    def _show_mirror_popover(self) -> None:
        tip = getattr(self, "_mirror_help_text", "")
        if tip:
            show_help_popover(self.mirror_badge, tip, theme=self._theme)

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        new_tid = str(spec.options.get("table_id", ""))
        if new_tid != self._table_id:
            self._table_id = new_tid
            self.table_canvas.set_table_id(new_tid)
            self.surface_canvas.set_table_id(new_tid)
        self._last_meta_sig = None
        self._last_render_sig = None
        self._ensure_watched()
        self._update_meta()
        self.table_canvas.update()
        self.surface_canvas.update()

    def _on_heat_toggled(self, checked: bool) -> None:
        self.table_canvas.set_gradient(checked)
        self._sync_tb_styles()

    def _on_cross_toggled(self, checked: bool) -> None:
        self.table_canvas.set_crosshair(checked)
        self._sync_tb_styles()

    def _on_trail_toggled(self, checked: bool) -> None:
        self.table_canvas.set_snake_trail(checked)
        self._sync_tb_styles()

    def _cycle_hits(self) -> None:
        self._hit_idx = (self._hit_idx + 1) % len(self._hit_cycle)
        mode = self._hit_cycle[self._hit_idx]
        self.hits_btn.setText("Hits" if mode == "hits" else ("Log Avg" if mode == "avg" else "Hits:Off"))
        self.table_canvas.set_hit_mode(mode)
        self._sync_tb_styles()

    def _on_proj_toggled(self, checked: bool) -> None:
        proj = "iso" if checked else "persp"
        self.surface_canvas.set_projection(proj)
        self.table_canvas.set_projection_state(proj)
        self._sync_tb_styles()

    def _on_edit_mode_toggled(self, checked: bool) -> None:
        self.surface_canvas.set_interaction_mode("edit" if checked else "orbit")
        self._sync_tb_styles()

    def _ensure_watched(self) -> None:
        session = self._get_session()
        tracker = self._get_tracker()
        if session is not None and self._table_id and tracker.session is session:
            try:
                tracker.watch_table(self._table_id)
            except KeyError:
                pass

    def _on_surface_toggled(self, checked: bool) -> None:
        self.surface_btn.setText("Table" if checked else "3D")
        self.stack.setCurrentIndex(1 if checked else 0)
        self._caption_wrap.setVisible(not checked)
        self.fit_btn.setVisible(not checked)
        if checked:
            self._position_cam_overlay()
            self.surface_canvas.setFocus()
        else:
            self._sync_table_canvas_size()
            self.table_canvas.setFocus()
        self._sync_tb_styles()

    def _handle_edited(self) -> None:
        self._on_rom_edited()
        self._last_meta_sig = None
        self._update_meta()
        self.table_canvas.update()
        self.surface_canvas.update()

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
            self.table_canvas.update()
            self.surface_canvas.update()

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
        self.table_canvas.update()
        self.surface_canvas.update()

    def _clear_stale_meta(self) -> None:
        self._last_meta_sig = None
        self.unit_label.setText("")
        self.unit_label.hide()
        self.cmp_pill.hide()
        self.dirty_label.setText("")
        self.dirty_label.hide()
        self.mirror_badge.hide()
        self.live_sync_badge.setText("")
        self.live_sync_badge.hide()
        self._table_help_text = ""
        self._x_axis_help_text = ""
        self._mirror_help_text = ""
        self._title_help_btn.hide()
        self._x_help_btn.hide()
        self._cap_left.setText("")
        self._cap_right.setText("")
        self._last_live_txt = ""
        if hasattr(self, "live_readout"):
            self.live_readout.setText("")

    def _update_meta(self) -> None:
        t = self._theme
        session = self._get_session()
        if session is None or not self._table_id:
            self._clear_stale_meta()
            self._sync_table_canvas_size()
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            self._clear_stale_meta()
            self._sync_table_canvas_size()
            return
        tracker = self._get_tracker()
        vm = self.table_canvas._view_mode
        mod_n = len(session._modified_cells_cached(tbl.id))
        rom_has_lt = session.definition.live_tuning is not None
        lt_state = self._table_live_state(tbl) if rom_has_lt else LiveSyncState.IDLE
        lt_mgr = self._get_live_tuning() if self._get_live_tuning is not None else None
        lt_armed = bool(
            rom_has_lt and lt_mgr is not None and lt_mgr.session is session and lt_mgr.armed
        )
        sig = (
            id(session),
            session.revision,
            t.name,
            round(current_ui_scale(), 2),
            vm,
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
            y_sc = session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
            unit = active_sc.units if active_sc else ""
            self.unit_label.setText(unit or "raw")
            self.unit_label.show()

            if not (self.spec.title or "").strip():
                self._title_label.setText(tbl.name)
                self._title_label.setToolTip(tbl.name)

            cap_l = f"{tbl.name} ({unit})" if unit else tbl.name
            x_name = tbl.x_axis.name if tbl.x_axis else ""
            if x_sc is not None and x_sc.units:
                x_name = f"{x_name} ({x_sc.units})"
            self._cap_left.setText(cap_l)
            self._cap_right.setText(x_name)

            # Populate table & X-axis (?) click tooltips (wrapped cleanly, click-only).
            tbl_parts = [f"{tbl.name} ({tbl.rows}x{tbl.cols} {tbl.storage_type})"]
            if isinstance(tbl.address, int):
                tbl_parts.append(f"ROM 0x{tbl.address:06X}" + (f" \u00b7 Unit: {unit}" if unit else ""))
            if tbl.has_mirrors:
                tbl_parts.extend(tbl.mirror_summary_lines())
            if tbl.description:
                tbl_parts.append(textwrap.fill(tbl.description, width=64))
            if tbl.y_axis is not None:
                yax = tbl.y_axis
                y_desc = getattr(yax, "description", "")
                if yax.address is not None:
                    y_addr = f"ROM 0x{yax.address:06X}"
                    if yax.mirrors:
                        y_addr += " + " + ", ".join(f"0x{m:06X}" for m in yax.mirrors)
                else:
                    y_addr = "Static axis"
                y_unit = f" ({y_sc.units})" if (y_sc is not None and y_sc.units) else ""
                y_line = f"Y Axis: {yax.name}{y_unit} \u00b7 {y_addr}"
                if y_desc:
                    y_line += "\n" + textwrap.fill(y_desc, width=64)
                tbl_parts.append(y_line)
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

            if tbl.x_axis is not None:
                ax = tbl.x_axis
                x_parts = [f"X Axis: {ax.name}" + (f" ({x_sc.units})" if (x_sc is not None and x_sc.units) else "")]
                ax_desc = getattr(ax, "description", "")
                if ax_desc:
                    x_parts.append(textwrap.fill(ax_desc, width=64))
                if ax.address is not None:
                    x_addr = f"ROM 0x{ax.address:06X}"
                    if ax.mirrors:
                        x_addr += " + " + ", ".join(f"0x{m:06X}" for m in ax.mirrors)
                    x_parts.append(f"{x_addr} \u00b7 {ax.length} breakpoints ({ax.storage_type})")
                else:
                    x_parts.append(f"Static axis \u00b7 {ax.length} breakpoints")
                if tracker.session is session:
                    b = tracker.binding_for(tbl.id)
                    if b.x_channel:
                        x_parts.append(f"Live channel: {b.x_channel}")
                self._x_axis_help_text = "\n".join(x_parts)
                self._x_help_btn.setToolTip("")
                self._x_help_btn.setAccessibleDescription(self._x_axis_help_text)
                self._x_help_btn.show()
            else:
                self._x_axis_help_text = ""
                self._x_help_btn.hide()
            self._sync_table_canvas_size()

            if vm != "current":
                pill_txt = {"compare": "CMP", "delta": "DELTA", "pct_diff": "%DIFF"}.get(vm, vm)
                self.cmp_pill.setText(pill_txt)
                self.cmp_pill.show()
            else:
                self.cmp_pill.hide()

            if mod_n > 0:
                self.dirty_label.setText(f"*{mod_n}")
                self.dirty_label.show()
            else:
                self.dirty_label.hide()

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
                    if st.fx is not None and st.fy is not None and math.isfinite(st.fx) and math.isfinite(st.fy):
                        from nulz.rom.tracker import interpolate_map_output

                        try:
                            cur_mat = session.read_table_matrix_cached(tbl.id)
                            recalc_out = interpolate_map_output(cur_mat, st.fy, st.fx)
                            if recalc_out is not None and math.isfinite(recalc_out):
                                live_out = recalc_out
                        except (IndexError, ValueError):
                            pass
                    x_base = tbl.x_axis.scaling if tbl.x_axis is not None else None
                    x_act = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
                    disp_x, _xu = convert_axis_live_value(st.x_val, x_base, x_act)
                    if st.y_val is not None and math.isfinite(st.y_val):
                        y_base = tbl.y_axis.scaling if tbl.y_axis is not None else None
                        y_act = session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
                        disp_y, _yu = convert_axis_live_value(st.y_val, y_base, y_act)
                        yv = f" / {disp_y:.1f}"
                    else:
                        yv = ""
                    out_txt = session.active_scaling(tbl.id).format_value(live_out)
                    live_txt = f"{disp_x:.0f}{yv} -> {out_txt}"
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
        for ax_key, ax_label, ax in (("x", "X Axis Units", tbl.x_axis), ("y", "Y Axis Units", tbl.y_axis)):
            if ax is None or ax.kind != "rom" or ax.address is None:
                continue
            ax_avail = list(ax.available_scalings)
            if len(ax_avail) <= 1 and ax.scaling.units.strip().lower() == "raw":
                continue
            ax_sub = menu.addMenu(ax_label)
            cur_ax = session.active_axis_scaling(tbl.id, ax_key)  # type: ignore[arg-type]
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
                    lambda _c=False, a=ax_key, i=idx: self._select_axis_scaling(a, i)
                )
            if not ax_has_raw:
                ra = ax_sub.addAction("Raw (unscaled)")
                ra.setCheckable(True)
                ra.setChecked(
                    cur_ax.expression.strip().lower() in ("", "x")
                    and cur_ax.units.strip().lower() == "raw"
                )
                ra.triggered.connect(
                    lambda _c=False, a=ax_key: self._select_axis_scaling(a, "raw")
                )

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
        self.table_canvas.update()
        self.surface_canvas.update()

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
        self.table_canvas.update()
        self.surface_canvas.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._toolbar_wrap.setStyleSheet(
            f"QWidget#RomToolbarWrap {{ background-color: {theme.panel_head}; border-bottom: 1px solid {theme.thin}; }}"
        )
        self._caption_wrap.setStyleSheet(
            f"QWidget#RomCaptionWrap {{ background-color: {theme.bg}; border-bottom: 1px solid {theme.thin}; }}"
        )
        cap_style = f"color: {theme.soft}; font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; border: none; background: transparent;"
        self._cap_left.setStyleSheet(cap_style)
        self._cap_right.setStyleSheet(cap_style)
        fs10 = scaled_px(10)
        fs9 = scaled_px(9)
        min_uh = scaled_px(16)
        max_uh = scaled_px(20)
        self.unit_label.setStyleSheet(
            f"QPushButton#RomUnitBtn {{ color: {theme.muted}; font-family: {MONO_CSS}; "
            f"font-size: {fs10}px; background: transparent; border: 1px solid transparent; "
            f"border-radius: 2px; padding: 0px 4px; min-height: {min_uh}px; max-height: {max_uh}px; }} "
            f"QPushButton#RomUnitBtn:hover {{ background-color: {theme.raised}; border-color: {theme.line}; }}"
        )
        self.cmp_pill.setStyleSheet(
            f"color: {theme.amber}; border: 1px solid {theme.amber}; border-radius: 2px; "
            f"padding: 0 4px; font-family: {MONO_CSS}; font-size: {fs9}px; font-weight: 700;"
        )
        self.dirty_label.setStyleSheet(
            f"color: {theme.amber}; font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 700;"
        )
        self.live_readout.setStyleSheet(
            f"color: {theme.cyan}; font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 600;"
        )
        btn_s = scaled_px(16)
        self._title_help_btn.setFixedSize(btn_s, btn_s)
        self._x_help_btn.setFixedSize(btn_s, btn_s)
        self._title_help_btn.setStyleSheet("")
        self._x_help_btn.setStyleSheet("")
        self._style_cam_overlay()
        self.table_canvas.set_theme(theme)
        self.surface_canvas.set_theme(theme)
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
                    if st.x_val is not None or st.y_val is not None:
                        live_sig = (
                            round(st.x_val, 2) if st.x_val is not None else None,
                            round(st.y_val, 2) if st.y_val is not None else None,
                            len(st.trail),
                        )
                except KeyError:
                    pass
        sig = (static_sig, live_sig)
        if sig == getattr(self, "_last_render_sig", None):
            return
        self._last_render_sig = sig
        if self.stack.currentIndex() == 0:
            self.table_canvas.update()
        else:
            self.surface_canvas.update()
