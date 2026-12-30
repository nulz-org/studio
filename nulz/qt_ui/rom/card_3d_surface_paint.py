"""Pure QPainter 3D surface rendering layer for ``_Rom3DSurfaceCanvas``."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen, QPolygonF

from nulz.qt_ui.rom.card_3d_surface import _Rom3DSurfaceCanvasBase
from nulz.qt_ui.rom.compare_ui import (
    COMPARE_FALLBACK_SYMBOL,
    format_axis_tick,
    read_baseline_axis_values,
)
from nulz.qt_ui.rom.heatmap import delta_color, heatmap_color, rom_mono_font
from nulz.rom.ops import (
    compare_table_status,
    compute_view_matrix,
    format_delta_value,
)
from nulz.rom.tracker import convert_axis_live_value, interpolate_map_output

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.rom.defs import ScalingDef, TableDef
    from nulz.rom.engine import RomSession


@dataclass(frozen=True)
class _SurfaceSceneData:
    tbl: TableDef
    mat: tuple[tuple[float, ...], ...]
    x_vals: Sequence[float | str]
    y_vals: Sequence[float | str]
    scaling: ScalingDef
    x_scaling: ScalingDef | None
    y_scaling: ScalingDef | None
    vmin: float
    vmax: float
    vspan: float
    unit: str
    w: float
    h: float
    x_axis_name: str
    y_axis_name: str


class _Rom3DSurfaceCanvas(_Rom3DSurfaceCanvasBase):
    """Interactive pure-QPainter 3D surface viewer supporting Persp/Iso and Orbit/Edit Z-drag."""

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        try:
            self._paint_surface(painter)
        finally:
            painter.end()

    def _fmt_z(self, scene: _SurfaceSceneData, val: float, *, with_unit: bool = False) -> str:
        if not math.isfinite(val):
            return "--"
        if self._view_mode == "pct_diff":
            return format_delta_value(val, scene.scaling, mode="pct_diff")
        if self._view_mode == "delta":
            txt = format_delta_value(val, scene.scaling, mode="delta")
            if with_unit and scene.unit and not txt.endswith(scene.unit):
                return f"{txt} {scene.unit}"
            return txt
        txt = scene.scaling.format_value(val)
        if with_unit and scene.unit and not txt.endswith(scene.unit):
            return f"{txt} {scene.unit}"
        return txt

    def _prepare_scene(self, session: RomSession, tbl: TableDef) -> _SurfaceSceneData:
        if self._view_mode == "current":
            mat = session.read_table_matrix_cached(tbl.id)
        else:
            raw_view = compute_view_matrix(session, tbl.id, self._view_mode)
            mat = tuple(
                tuple(float(v) if v is not None else math.nan for v in row) for row in raw_view
            )
        x_vals: Sequence[float | str] = session.read_axis_values_cached(tbl.id, "x")
        y_vals: Sequence[float | str] = session.read_axis_values_cached(tbl.id, "y")
        if self._view_mode == "compare":
            base_x = read_baseline_axis_values(session, tbl.id, "x")
            if base_x is not None:
                x_vals = base_x
            base_y = read_baseline_axis_values(session, tbl.id, "y")
            if base_y is not None:
                y_vals = base_y
        vals = [v for row in mat for v in row if math.isfinite(v)]
        vmin = min(vals) if vals else 0.0
        vmax = max(vals) if vals else 1.0
        vspan = (vmax - vmin) if abs(vmax - vmin) > 1e-9 else 1.0
        scaling = session.active_scaling(tbl.id)
        x_scaling = session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
        y_scaling = session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
        unit = "%" if self._view_mode == "pct_diff" else (scaling.units or "")

        y_axis_name = tbl.y_axis.name if tbl.y_axis else "Y"
        if y_scaling is not None and y_scaling.units and y_scaling.units not in y_axis_name:
            y_axis_name = f"{y_axis_name} ({y_scaling.units})"
        x_axis_name = tbl.x_axis.name if tbl.x_axis else "X"
        if x_scaling is not None and x_scaling.units and x_scaling.units not in x_axis_name:
            x_axis_name = f"{x_axis_name} ({x_scaling.units})"

        return _SurfaceSceneData(
            tbl=tbl,
            mat=mat,
            x_vals=x_vals,
            y_vals=y_vals,
            scaling=scaling,
            x_scaling=x_scaling,
            y_scaling=y_scaling,
            vmin=vmin,
            vmax=vmax,
            vspan=vspan,
            unit=unit,
            w=float(self.width()),
            h=float(self.height()),
            x_axis_name=x_axis_name,
            y_axis_name=y_axis_name,
        )

    def _paint_stage_and_axes(self, painter: QPainter, scene: _SurfaceSceneData) -> None:
        t = self._theme
        w, h = scene.w, scene.h
        rows, cols = scene.tbl.rows, scene.tbl.cols

        painter.setPen(QPen(QColor(t.thin), 0.9))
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

        z0 = self._project_point(0.0, 0.0, 0.0, w, h)
        z_mid = self._project_point(0.0, 0.0, 0.5, w, h)
        z1 = self._project_point(0.0, 0.0, 1.0, w, h)
        y1 = self._project_point(0.0, 1.0, 0.0, w, h)
        x1 = self._project_point(1.0, 1.0, 0.0, w, h)

        # Z axis vertical rule + 3 ticks.
        painter.setPen(QPen(QColor(t.muted), 1.1))
        painter.drawLine(z0, z1)
        painter.setFont(rom_mono_font(9, bold=False))
        z_ticks = (
            (z1, self._fmt_z(scene, scene.vmax, with_unit=True)),
            (z_mid, self._fmt_z(scene, 0.5 * (scene.vmin + scene.vmax))),
            (z0, self._fmt_z(scene, scene.vmin)),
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
            ytxt = format_axis_tick(scene.y_vals, ny_i, scene.y_scaling)
            tw = painter.fontMetrics().horizontalAdvance(ytxt)
            painter.drawText(
                QRectF(ypt.x() - tw - 6.0, ypt.y() + 2.0, tw + 4.0, 13.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ytxt,
            )
        painter.setFont(rom_mono_font(10, bold=True))
        painter.setPen(y_col)
        yw = painter.fontMetrics().horizontalAdvance(scene.y_axis_name)
        painter.drawText(
            QRectF(y_mid_pt.x() - yw - 12.0, y_mid_pt.y() + 14.0, yw + 6.0, 15.0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            scene.y_axis_name,
        )

        # Cyan X axis (nx=0..1, ny=1, nz=0).
        x_col = QColor(t.cyan)
        painter.setPen(QPen(x_col, 1.6))
        painter.drawLine(y1, x1)
        x_mid_pt = self._project_point(0.5, 1.0, 0.0, w, h)
        painter.setFont(rom_mono_font(9, bold=False))
        painter.setPen(QColor(t.soft))
        for nx_i, xpt in ((0, y1), (cols // 2, x_mid_pt), (cols - 1, x1)):
            xtxt = format_axis_tick(scene.x_vals, nx_i, scene.x_scaling)
            tw = painter.fontMetrics().horizontalAdvance(xtxt)
            painter.drawText(
                QRectF(xpt.x() + 5.0, xpt.y() + 2.0, tw + 4.0, 13.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                xtxt,
            )
        painter.setFont(rom_mono_font(10, bold=True))
        painter.setPen(x_col)
        xw = painter.fontMetrics().horizontalAdvance(scene.x_axis_name)
        painter.drawText(
            QRectF(x_mid_pt.x() + 10.0, x_mid_pt.y() + 14.0, xw + 6.0, 15.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            scene.x_axis_name,
        )

    def _paint_mesh_and_handles(self, painter: QPainter, scene: _SurfaceSceneData) -> None:
        t = self._theme
        rows, cols = scene.tbl.rows, scene.tbl.cols
        pts: list[list[QPointF]] = []
        self._projected_nodes.clear()
        for r in range(rows):
            ny = r / max(1, rows - 1)
            row_pts: list[QPointF] = []
            for c in range(cols):
                nx = c / max(1, cols - 1)
                raw_v = scene.mat[r][c]
                nz = ((raw_v - scene.vmin) / scene.vspan) if math.isfinite(raw_v) else 0.0
                p = self._project_point(nx, ny, nz, scene.w, scene.h)
                row_pts.append(p)
                self._projected_nodes[(r, c)] = p
            pts.append(row_pts)

        quads: list[tuple[float, float, QPolygonF]] = []
        for r in range(rows - 1):
            for c in range(cols - 1):
                corners = (
                    scene.mat[r][c],
                    scene.mat[r][c + 1],
                    scene.mat[r + 1][c],
                    scene.mat[r + 1][c + 1],
                )
                if not all(math.isfinite(v) for v in corners):
                    continue
                avg_val = 0.25 * sum(corners)
                poly = QPolygonF(
                    [
                        pts[r][c],
                        pts[r][c + 1],
                        pts[r + 1][c + 1],
                        pts[r + 1][c],
                    ]
                )
                sort_y = 0.25 * (
                    pts[r][c].y() + pts[r][c + 1].y() + pts[r + 1][c + 1].y() + pts[r + 1][c].y()
                )
                quads.append((sort_y, avg_val, poly))
        quads.sort(key=lambda item: item[0])

        is_delta = self._view_mode in ("delta", "pct_diff")
        max_abs = (
            max((abs(v) for row in scene.mat for v in row if math.isfinite(v)), default=1.0) or 1.0
            if is_delta
            else 1.0
        )
        wire_pen = QPen(QColor("#181b20" if t.is_dark else t.line), 0.75)
        for _sy, avg_val, poly in quads:
            fill = (
                delta_color(avg_val, max_abs, t)
                if is_delta
                else heatmap_color((avg_val - scene.vmin) / scene.vspan, t)
            )
            fill.setAlpha(225)
            painter.setBrush(fill)
            painter.setPen(wire_pen)
            painter.drawPolygon(poly)

        self._paint_selected_handles(painter)

    def _paint_selected_handles(self, painter: QPainter) -> None:
        t = self._theme
        sel_cells = self._selected_set()
        anchor = self._anchor_cell()
        for cell in sel_cells:
            scr = self._projected_nodes.get(cell)
            if scr is None:
                continue
            if cell in (anchor, self._edit_node):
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

    def _paint_live_surface_trail(
        self, painter: QPainter, session: RomSession, scene: _SurfaceSceneData
    ) -> str:
        tracker = self._get_tracker()
        if self._view_mode != "current" or tracker.session is not session:
            return ""
        state = tracker.state_for(scene.tbl.id)
        if not (
            state.fx is not None
            and state.fy is not None
            and state.interpolated_output is not None
            and math.isfinite(state.fx)
            and math.isfinite(state.fy)
            and math.isfinite(state.interpolated_output)
        ):
            return ""
        rows, cols = scene.tbl.rows, scene.tbl.cols
        trail_pts: list[QPointF] = []
        for tp in state.trail:
            nx = tp.fx / max(1, cols - 1)
            ny = tp.fy / max(1, rows - 1)
            tp_z = interpolate_map_output(scene.mat, tp.fy, tp.fx)
            z_val = (
                tp_z if (tp_z is not None and math.isfinite(tp_z)) else state.interpolated_output
            )
            nz = (z_val - scene.vmin) / scene.vspan
            trail_pts.append(self._project_point(nx, ny, nz, scene.w, scene.h))
        if len(trail_pts) >= 2:
            painter.setPen(QPen(QColor("#f46b92"), 2.0))
            for i in range(len(trail_pts) - 1):
                painter.drawLine(trail_pts[i], trail_pts[i + 1])

        lx = state.fx / max(1, cols - 1)
        ly = state.fy / max(1, rows - 1)
        live_z_calc = interpolate_map_output(scene.mat, state.fy, state.fx)
        live_out = (
            live_z_calc
            if (live_z_calc is not None and math.isfinite(live_z_calc))
            else state.interpolated_output
        )
        lz = (live_out - scene.vmin) / scene.vspan
        lp = self._project_point(lx, ly, lz, scene.w, scene.h)
        t = self._theme
        painter.setPen(QPen(QColor("#101216" if t.is_dark else "#ffffff"), 1.6))
        painter.setBrush(QColor(t.trace_cyan))
        painter.drawEllipse(lp, 4.8, 4.8)

        x_base = scene.tbl.x_axis.scaling if scene.tbl.x_axis is not None else None
        y_base = scene.tbl.y_axis.scaling if scene.tbl.y_axis is not None else None
        if state.x_val is not None and math.isfinite(state.x_val):
            disp_x, xu = convert_axis_live_value(state.x_val, x_base, scene.x_scaling)
            xu_sfx = f" {xu}" if xu else ""
            xv_s = f"{disp_x:.0f}{xu_sfx}"
        else:
            xv_s = "--"
        if state.y_val is not None and math.isfinite(state.y_val):
            disp_y, yu = convert_axis_live_value(state.y_val, y_base, scene.y_scaling)
            yu_sfx = f" {yu}" if yu else ""
            yv_s = f"{disp_y:.1f}{yu_sfx}"
        else:
            yv_s = "--"
        return f"Live: {xv_s} \u00b7 {yv_s} -> {scene.scaling.format_value(live_out)}"

    def _paint_drag_and_box_overlays(self, painter: QPainter, scene: _SurfaceSceneData) -> None:
        t = self._theme
        w, h = scene.w, scene.h
        if self._edit_node is not None:
            er, ec = self._edit_node
            escr = self._projected_nodes.get(self._edit_node)
            xv = format_axis_tick(scene.x_vals, ec, scene.x_scaling)
            yv = format_axis_tick(scene.y_vals, er, scene.y_scaling)
            cur_v = scene.mat[er][ec]
            n_cells = len(self._edit_start_vals)
            suffix = f" ({n_cells} cells)" if n_cells > 1 else ""
            tip = (
                f"{xv} \u00b7 {yv} -> {scene.scaling.format_value(cur_v)} "
                f"({self._edit_last_delta:+.2f}){suffix}"
            )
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

        if self._box_start is not None and self._box_cur is not None:
            box = QRectF(self._box_start, self._box_cur).normalized()
            fill = QColor(t.cyan)
            fill.setAlpha(45)
            painter.setBrush(fill)
            painter.setPen(QPen(QColor(t.cyan), 1.3, Qt.PenStyle.DashLine))
            painter.drawRect(box)

    def _paint_overlays_and_hud(
        self,
        painter: QPainter,
        scene: _SurfaceSceneData,
        live_line: str,
        *,
        via_base: bool = False,
    ) -> None:
        self._paint_drag_and_box_overlays(painter, scene)
        t = self._theme
        w, h = scene.w, scene.h
        rows, cols = scene.tbl.rows, scene.tbl.cols

        sel_cells = self._selected_set()
        anchor = self._anchor_cell()
        focus_cell = self._edit_node or self._hover_node or anchor or (0, 0)
        fr = max(0, min(rows - 1, focus_cell[0]))
        fc = max(0, min(cols - 1, focus_cell[1]))
        val_str = self._fmt_z(scene, scene.mat[fr][fc])
        val_label = (
            f"Value: {val_str}"
            if self._view_mode == "pct_diff" or not scene.unit
            else f"Value ({scene.unit}): {val_str}"
        )
        val_col = QColor(t.cyan) if via_base else QColor(t.text)
        if via_base:
            val_label = f"{val_label} {COMPARE_FALLBACK_SYMBOL}"
        info_rows: list[tuple[QColor, str]] = [
            (
                QColor(t.trace_orange),
                f"{scene.y_axis_name}: {format_axis_tick(scene.y_vals, fr, scene.y_scaling)}",
            ),
            (
                QColor(t.cyan),
                f"{scene.x_axis_name}: {format_axis_tick(scene.x_vals, fc, scene.x_scaling)}",
            ),
            (val_col, val_label),
        ]
        if len(sel_cells) > 1:
            info_rows.append((QColor(t.amber), f"Selected: {len(sel_cells)} cells"))
        if live_line:
            info_rows.append((QColor(t.trace_cyan), live_line))
        painter.setFont(rom_mono_font(10, bold=True))
        fm_info = painter.fontMetrics()
        row_h = 13.5 if h < 250.0 else 16.0
        pad_y = 4.0 if h < 250.0 else 5.0
        box_w = max(fm_info.horizontalAdvance(txt) for _c, txt in info_rows) + 18.0
        box_h = len(info_rows) * row_h + pad_y * 2.0
        max_info_w = max(110.0, min(w * 0.44, w - 260.0))
        info_rect = QRectF(10.0, 8.0, min(box_w, max_info_w), box_h)
        bg_box = QColor(t.bg)
        bg_box.setAlpha(215)
        painter.setBrush(bg_box)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(info_rect, 2.0, 2.0)
        text_w = max(20, int(info_rect.width() - 14.0))
        for i, (col, txt) in enumerate(info_rows):
            painter.setPen(col)
            elided = fm_info.elidedText(txt, Qt.TextElideMode.ElideRight, text_w)
            painter.drawText(
                QRectF(
                    info_rect.left() + 8.0,
                    info_rect.top() + pad_y + i * row_h,
                    info_rect.width() - 14.0,
                    row_h,
                ),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided,
            )

        hint_txt = (
            "Shift+click/drag: select \u00b7 Ctrl+click: toggle \u00b7 Drag handle: Z edit "
            "\u00b7 Drag: orbit \u00b7 P proj \u00b7 K table"
        )
        painter.setFont(rom_mono_font(9, bold=False))
        fm_hint = painter.fontMetrics()
        hw = min(max(40.0, w - 20.0), fm_hint.horizontalAdvance(hint_txt) + 16.0)
        hrect = QRectF(10.0, h - 25.0, hw, 18.0)
        painter.setBrush(bg_box)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(hrect, 2.0, 2.0)
        painter.setPen(QColor(t.muted))
        elided_hint = fm_hint.elidedText(
            hint_txt, Qt.TextElideMode.ElideRight, max(20, int(hw - 14.0))
        )
        painter.drawText(
            hrect.adjusted(7, 0, -7, 0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_hint,
        )

    def _paint_surface(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        painter.fillRect(self.rect(), QColor(t.surface))
        self._projected_nodes.clear()

        session = self._get_session()
        if session is None or not self._table_id:
            painter.setPen(QColor(t.muted))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, "Open a ROM (.bin) for 3D surface"
            )
            return
        try:
            tbl = session.table(self._table_id)
        except KeyError:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Table not in loaded ROM")
            return
        via_base = False
        if self._view_mode != "current" and session.has_compare:
            status = compare_table_status(session, tbl.id)
            if not status.available and status.reason:
                painter.setPen(QColor(t.amber))
                painter.setFont(rom_mono_font(10, bold=True))
                flags = int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap)
                painter.drawText(
                    self.rect().adjusted(12, 8, -12, -8), flags, f"N/A -- {status.reason}"
                )
                return
            via_base = status.via_base_fallback
        try:
            scene = self._prepare_scene(session, tbl)
        except (ValueError, IndexError) as exc:
            painter.setPen(QColor(t.muted))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, f"Cannot render surface: {exc}"
            )
            return

        self._paint_stage_and_axes(painter, scene)
        self._paint_mesh_and_handles(painter, scene)
        live_line = self._paint_live_surface_trail(painter, session, scene)
        self._paint_overlays_and_hud(painter, scene, live_line, via_base=via_base)
