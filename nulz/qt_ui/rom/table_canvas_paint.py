"""Static-layer QPixmap caching and live-overlay painting for ``_RomTableCanvas``."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen, QPixmap, QPolygonF

from nulz.qt_ui.rom.compare_ui import (
    format_axis_tick,
    read_baseline_axis_values,
)
from nulz.qt_ui.rom.heatmap import delta_color, heatmap_color, rom_mono_font
from nulz.qt_ui.rom.table_canvas_core import (
    LIVE_SYNC_INDICATOR_COLORS,
    _RomTableCanvasBase,
    _StaticCacheKey,
)
from nulz.qt_ui.theme import scaled_px
from nulz.rom.ops import (
    compare_table_status,
    compute_view_matrix,
    format_delta_value,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.rom.defs import ScalingDef, TableDef
    from nulz.rom.engine import RomSession
    from nulz.rom.tracker import MapTrackingState


@dataclass(frozen=True)
class _GridRects:
    left: float
    top: float
    cell_w: float
    cell_h: float
    rail_w: float
    width: int
    height: int


@dataclass(frozen=True)
class _CellPaintStats:
    vmin: float
    vmax: float
    vspan: float
    max_abs: float
    ramp: str
    has_finite: bool


@dataclass(frozen=True)
class _TableRenderSnapshot:
    tbl: TableDef
    matrix: Sequence[Sequence[float | None]]
    x_vals: Sequence[float | str]
    y_vals: Sequence[float | str]
    scaling: ScalingDef
    x_scaling: ScalingDef | None
    y_scaling: ScalingDef | None
    modified: set[tuple[int, int]]
    rects: _GridRects
    x_diff_indices: frozenset[int] = frozenset()
    y_diff_indices: frozenset[int] = frozenset()


def _axis_value_differs(a: float | str, b: float | str) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        fa, fb = float(a), float(b)
        a_fin, b_fin = math.isfinite(fa), math.isfinite(fb)
        if not (a_fin and b_fin):
            return (a_fin != b_fin) or (not (math.isnan(fa) and math.isnan(fb)) and fa != fb)
        return abs(fa - fb) > 1e-9
    return str(a) != str(b)


def _differing_axis_indices(
    compare_vals: Sequence[float | str],
    primary_vals: Sequence[float | str],
    count: int,
) -> frozenset[int]:
    diffs: set[int] = set()
    for idx in range(count):
        in_cmp = idx < len(compare_vals)
        in_pri = idx < len(primary_vals)
        if in_cmp != in_pri or (
            in_cmp and _axis_value_differs(compare_vals[idx], primary_vals[idx])
        ):
            diffs.add(idx)
    return frozenset(diffs)


class _RomTableCanvasPaintBase(_RomTableCanvasBase):
    """QPainter rendering and static-pixmap cache layer for ``_RomTableCanvas``."""

    def _static_cache_key(self, session: RomSession, tbl: TableDef) -> _StaticCacheKey:
        w, h = max(1, self.width()), max(1, self.height())
        dpr = max(1.0, float(self.devicePixelRatioF()))
        cmp_sess = session.compare_session
        return (
            id(session),
            session.revision,
            id(cmp_sess) if cmp_sess is not None else 0,
            cmp_sess.revision if cmp_sess is not None else -1,
            id(session.compare_bytes) if session.compare_bytes is not None else 0,
            tbl.id,
            w,
            h,
            dpr,
            self._view_mode,
            self._gradient,
            self._reverse_y,
            self._theme.name,
            frozenset(self._selected),
        )

    def _paint_y_rail_and_corner(
        self,
        p: QPainter,
        snap: _TableRenderSnapshot,
        axis_bg: QColor,
        grid_line: QColor,
    ) -> None:
        t = self._theme
        tbl = snap.tbl
        rects = snap.rects
        p.fillRect(QRectF(0, 0, rects.rail_w, rects.height), QColor(t.bg))
        p.setPen(QPen(QColor(t.thin), 1.0))
        p.drawLine(QPointF(rects.rail_w, 0), QPointF(rects.rail_w, rects.height))

        y_title = tbl.y_axis.name if (tbl.y_axis is not None and tbl.y_axis.name) else "Y"
        if snap.y_scaling is not None and snap.y_scaling.units:
            y_title = f"{y_title} ({snap.y_scaling.units})"
        p.save()
        p.translate(rects.rail_w * 0.5, rects.top + (rects.height - rects.top) * 0.5)
        p.rotate(-90.0)
        p.setFont(rom_mono_font(scaled_px(9), bold=False))
        p.setPen(QColor(t.muted))
        p.drawText(
            QRectF(
                -(rects.height - rects.top) * 0.5,
                -rects.rail_w * 0.5,
                rects.height - rects.top,
                rects.rail_w,
            ),
            Qt.AlignmentFlag.AlignCenter,
            y_title,
        )
        p.restore()

        corner = QRectF(rects.rail_w, 0, rects.left - rects.rail_w, rects.top)
        p.fillRect(corner, axis_bg)
        p.setPen(QPen(grid_line, 0.8))
        p.drawRect(corner)
        p.setFont(rom_mono_font(scaled_px(9), bold=False))
        p.setPen(QColor(t.muted))
        p.drawText(
            corner,
            Qt.AlignmentFlag.AlignCenter,
            "\u2191" if self._reverse_y else "\u2193",
        )

    def _paint_axis_headers(self, p: QPainter, snap: _TableRenderSnapshot) -> None:
        t = self._theme
        tbl = snap.tbl
        rects = snap.rects
        axis_bg = QColor("#2e3238" if t.is_dark else "#e8ecf1")
        axis_sel_bg = QColor("#2b6fd6" if t.is_dark else "#0a5da8")
        axis_ink = QColor("#e4e4e4" if t.is_dark else "#141414")
        grid_line = QColor("#22262c" if t.is_dark else "#c8ced6")
        sel_rows = {r for r, _c in self._selected}
        sel_cols = {c for _r, c in self._selected}

        if tbl.is_3d:
            self._paint_y_rail_and_corner(p, snap, axis_bg, grid_line)
        self._sync_y_help_btn()

        hdr_px = max(8, min(11, int(min(rects.cell_h, rects.cell_w * 0.34, 15) * 0.72)))
        p.setFont(rom_mono_font(hdr_px, bold=True))
        diff_bar_col = QColor(t.amber)
        for c in range(tbl.cols):
            rect = QRectF(rects.left + c * rects.cell_w, 0, rects.cell_w, rects.top)
            is_sel_c = c in sel_cols
            p.fillRect(rect, axis_sel_bg if is_sel_c else axis_bg)
            p.setPen(QPen(grid_line, 0.8))
            p.drawRect(rect)
            label = format_axis_tick(snap.x_vals, c, snap.x_scaling)
            p.setPen(QColor("#ffffff") if is_sel_c else axis_ink)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
            if c in snap.x_diff_indices:
                p.fillRect(
                    QRectF(
                        rect.left() + 1.0,
                        rect.bottom() - 2.0,
                        max(0.0, rect.width() - 2.0),
                        2.0,
                    ),
                    diff_bar_col,
                )

        if tbl.is_3d:
            for r in range(tbl.rows):
                disp_r = self._disp_row(r, tbl.rows, is_3d=True)
                rect = QRectF(
                    rects.rail_w,
                    rects.top + disp_r * rects.cell_h,
                    rects.left - rects.rail_w,
                    rects.cell_h,
                )
                is_sel_r = r in sel_rows
                p.fillRect(rect, axis_sel_bg if is_sel_r else axis_bg)
                p.setPen(QPen(grid_line, 0.8))
                p.drawRect(rect)
                label = format_axis_tick(snap.y_vals, r, snap.y_scaling)
                p.setPen(QColor("#ffffff") if is_sel_r else axis_ink)
                p.drawText(
                    rect.adjusted(2, 0, -4, 0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                    label,
                )
                if r in snap.y_diff_indices:
                    p.fillRect(
                        QRectF(
                            rect.left() + 1.0,
                            rect.bottom() - 2.0,
                            max(0.0, rect.width() - 2.0),
                            2.0,
                        ),
                        diff_bar_col,
                    )

    def _format_cell_text(self, val: float, scaling: ScalingDef) -> str:
        if self._view_mode == "pct_diff":
            return format_delta_value(val, scaling, mode="pct_diff")
        if self._view_mode == "delta":
            return format_delta_value(val, scaling, mode="delta")
        return scaling.format_value(val)

    def _format_cell_appearance(
        self,
        val: float | None,
        scaling: ScalingDef,
        stats: _CellPaintStats,
    ) -> tuple[QColor, str, bool]:
        t = self._theme
        if val is None or not math.isfinite(val):
            return QColor(t.cell), "--", False
        if self._view_mode in ("delta", "pct_diff"):
            bg = delta_color(val, stats.max_abs, t)
            txt = self._format_cell_text(val, scaling)
            return bg, txt, abs(val) >= 1e-6
        if self._gradient:
            return (
                heatmap_color((val - stats.vmin) / stats.vspan, t, ramp=stats.ramp),
                scaling.format_value(val),
                True,
            )
        return QColor(t.cell), scaling.format_value(val), False

    def _paint_cells(self, p: QPainter, snap: _TableRenderSnapshot) -> list[list[bool]]:
        t = self._theme
        tbl = snap.tbl
        rects = snap.rects
        scaling = snap.scaling
        finite_vals = [v for row in snap.matrix for v in row if v is not None and math.isfinite(v)]
        vmin = min(finite_vals) if finite_vals else 0.0
        vmax = max(finite_vals) if finite_vals else 1.0
        is_afr = (
            "afr" in tbl.name.lower()
            or "a/f" in tbl.name.lower()
            or scaling.units.strip() in (":1", "AFR")
        )
        stats = _CellPaintStats(
            vmin=vmin,
            vmax=vmax,
            vspan=(vmax - vmin) if abs(vmax - vmin) > 1e-9 else 1.0,
            max_abs=max((abs(v) for v in finite_vals), default=1.0) or 1.0,
            ramp="afr" if is_afr else "ign",
            has_finite=bool(finite_vals),
        )

        if stats.has_finite:
            sample_txt = self._format_cell_text(vmax, scaling)
            min_txt_len = len(self._format_cell_text(vmin, scaling))
            max_chars = max(3, len(sample_txt), min_txt_len)
        else:
            max_chars = 3
        by_width = int((rects.cell_w - 4.0) / (max_chars * 0.72))
        cell_px = max(7, min(11, int(rects.cell_h * 0.62), by_width))
        cell_font = rom_mono_font(cell_px, bold=True)
        grid_line = QColor("#22262c" if t.is_dark else "#c8ced6")
        border_pen = QPen(grid_line, 0.7)
        sel_pen = QPen(QColor("#388bff" if t.is_dark else "#0a5da8"), 2.0)
        heat_ink = QColor("#101216")
        mod_dot = QColor("#ff9f1c" if t.is_dark else "#b45309")

        heat_flags: list[list[bool]] = [[False] * tbl.cols for _ in range(tbl.rows)]
        for r in range(tbl.rows):
            disp_r = self._disp_row(r, tbl.rows, is_3d=tbl.is_3d)
            for c in range(tbl.cols):
                rect = QRectF(
                    rects.left + c * rects.cell_w,
                    rects.top + disp_r * rects.cell_h,
                    rects.cell_w,
                    rects.cell_h,
                )
                bg, txt, use_heat_ink = self._format_cell_appearance(
                    snap.matrix[r][c], scaling, stats
                )
                heat_flags[r][c] = use_heat_ink

                p.fillRect(rect, bg)
                p.setPen(border_pen)
                p.drawRect(rect)

                p.setFont(cell_font)
                p.setPen(heat_ink if use_heat_ink else QColor(t.text))
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)

                if (r, c) in snap.modified:
                    tri = QPolygonF(
                        [
                            QPointF(rect.right(), rect.top()),
                            QPointF(rect.right() - 5.0, rect.top()),
                            QPointF(rect.right(), rect.top() + 5.0),
                        ]
                    )
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(mod_dot)
                    p.drawPolygon(tri)
                    p.setBrush(Qt.BrushStyle.NoBrush)

                if (r, c) in self._selected:
                    p.setPen(sel_pen)
                    p.drawRect(rect.adjusted(1.0, 1.0, -1.0, -1.0))
        return heat_flags

    def _paint_unavailable_banner(self, p: QPainter, rects: _GridRects, reason: str) -> None:
        t = self._theme
        grid_rect = QRectF(
            rects.left,
            rects.top,
            max(20.0, rects.width - rects.left - 1.0),
            max(20.0, rects.height - rects.top - 1.0),
        )
        font = rom_mono_font(scaled_px(10), bold=True)
        p.setFont(font)
        fm = p.fontMetrics()
        max_pill_w = max(40.0, grid_rect.width() - 16.0)
        elided = fm.elidedText(
            reason,
            Qt.TextElideMode.ElideRight,
            int(max(12.0, max_pill_w - 20.0)),
        )
        pill_w = min(max_pill_w, float(fm.horizontalAdvance(elided)) + 20.0)
        pill_h = max(24.0, float(fm.height()) + 10.0)
        pill_rect = QRectF(
            grid_rect.center().x() - pill_w * 0.5,
            grid_rect.center().y() - pill_h * 0.5,
            pill_w,
            pill_h,
        )
        bg = QColor(t.dialog_bg if t.is_dark else t.bg)
        bg.setAlpha(235)
        p.setBrush(bg)
        p.setPen(QPen(QColor(t.amber), 1.2))
        p.drawRoundedRect(pill_rect, 4.0, 4.0)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QColor(t.amber))
        p.drawText(pill_rect.adjusted(8.0, 0.0, -8.0, 0.0), Qt.AlignmentFlag.AlignCenter, elided)

    def _resolve_axis_display(
        self,
        session: RomSession,
        tbl: TableDef,
    ) -> tuple[Sequence[float | str], Sequence[float | str], frozenset[int], frozenset[int]]:
        primary_x = session.read_axis_values_cached(tbl.id, "x")
        primary_y: Sequence[float | str] = (
            session.read_axis_values_cached(tbl.id, "y") if tbl.is_3d else ()
        )
        if self._view_mode == "current":
            return primary_x, primary_y, frozenset(), frozenset()
        base_x = read_baseline_axis_values(session, tbl.id, "x")
        x_diffs: frozenset[int] = (
            _differing_axis_indices(base_x, primary_x, tbl.cols)
            if base_x is not None
            else frozenset()
        )
        x_vals: Sequence[float | str] = (
            base_x if (self._view_mode == "compare" and base_x is not None) else primary_x
        )
        y_vals: Sequence[float | str] = primary_y
        y_diffs: frozenset[int] = frozenset()
        if tbl.is_3d:
            base_y = read_baseline_axis_values(session, tbl.id, "y")
            if base_y is not None:
                y_diffs = _differing_axis_indices(base_y, primary_y, tbl.rows)
                if self._view_mode == "compare":
                    y_vals = base_y
        return x_vals, y_vals, x_diffs, y_diffs

    def _ensure_static_pixmap(self, session: RomSession, tbl: TableDef) -> QPixmap:
        w, h = max(1, self.width()), max(1, self.height())
        dpr = max(1.0, float(self.devicePixelRatioF()))
        key = self._static_cache_key(session, tbl)
        if self._static_pixmap is not None and self._static_key == key:
            return self._static_pixmap

        pix = QPixmap(round(w * dpr), round(h * dpr))
        pix.setDevicePixelRatio(dpr)
        t = self._theme
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(QRectF(0, 0, w, h), QColor(t.bg))

        self._clamp_selection(tbl)
        left, top, cell_w, cell_h = self._grid_geometry(tbl)
        rects = _GridRects(
            left=left,
            top=top,
            cell_w=cell_w,
            cell_h=cell_h,
            rail_w=self._rail_w if tbl.is_3d else 0.0,
            width=w,
            height=h,
        )
        try:
            matrix: Sequence[Sequence[float | None]] = (
                session.read_table_matrix_cached(tbl.id)
                if self._view_mode == "current"
                else compute_view_matrix(session, tbl.id, self._view_mode)
            )
            x_vals, y_vals, x_diffs, y_diffs = self._resolve_axis_display(session, tbl)
        except (ValueError, IndexError) as exc:
            p.setPen(QColor(t.muted))
            p.drawText(
                QRectF(0, 0, w, h),
                Qt.AlignmentFlag.AlignCenter,
                f"Cannot render table: {exc}",
            )
            p.end()
            self._static_pixmap = pix
            self._static_key = key
            return pix

        snap = _TableRenderSnapshot(
            tbl=tbl,
            matrix=matrix,
            x_vals=x_vals,
            y_vals=y_vals,
            scaling=session.active_scaling(tbl.id),
            x_scaling=(
                session.active_axis_scaling(tbl.id, "x") if tbl.x_axis is not None else None
            ),
            y_scaling=(
                session.active_axis_scaling(tbl.id, "y") if tbl.y_axis is not None else None
            ),
            modified=session.modified_cells(tbl.id),
            rects=rects,
            x_diff_indices=x_diffs,
            y_diff_indices=y_diffs,
        )

        self._paint_axis_headers(p, snap)
        heat_flags = self._paint_cells(p, snap)
        if self._view_mode != "current" and session.has_compare:
            status = compare_table_status(session, tbl.id)
            if not status.available and status.reason:
                banner = (
                    status.reason
                    if status.reason.startswith("N/A")
                    else f"N/A \u00b7 {status.reason}"
                )
                self._paint_unavailable_banner(p, rects, banner)

        p.end()
        self._static_pixmap = pix
        self._static_key = key
        self._heat_flags = heat_flags
        return pix

    def _paint_live_sync_corners(self, painter: QPainter, tbl: TableDef, rects: _GridRects) -> None:
        if not self._live_tuning_active:
            return
        is_live_tbl = bool(tbl.live_tuning is not None and tbl.live_tuning.is_live_tunable)
        if not (
            is_live_tbl
            and self._cell_live_state_fn is not None
            and rects.cell_w >= 8
            and rects.cell_h >= 8
        ):
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tri_sz = min(6.0, max(4.5, min(rects.cell_w, rects.cell_h) * 0.28))
        halo = QColor("#101216" if self._theme.is_dark else "#ffffff")
        halo.setAlpha(185)
        halo_pen = QPen(halo, 0.8)
        for r in range(tbl.rows):
            disp_r = self._disp_row(r, tbl.rows, is_3d=tbl.is_3d)
            for c in range(tbl.cols):
                live_st = self._cell_live_state(tbl, r, c)
                col_hex = LIVE_SYNC_INDICATOR_COLORS.get(live_st)
                if col_hex is None:
                    continue
                x0 = rects.left + c * rects.cell_w
                y0 = rects.top + disp_r * rects.cell_h
                tri = QPolygonF(
                    [
                        QPointF(x0, y0),
                        QPointF(x0 + tri_sz, y0),
                        QPointF(x0, y0 + tri_sz),
                    ]
                )
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(col_hex))
                painter.drawPolygon(tri)
                painter.setPen(halo_pen)
                painter.drawLine(QPointF(x0 + tri_sz, y0), QPointF(x0, y0 + tri_sz))
        painter.setBrush(Qt.BrushStyle.NoBrush)

    def _paint_hit_or_avg_overlay(
        self,
        painter: QPainter,
        tbl: TableDef,
        state: MapTrackingState,
        rects: _GridRects,
    ) -> None:
        if self._hit_mode == "off" or rects.cell_w < 24 or rects.cell_h < 14:
            return
        t = self._theme
        cell_px = max(8, min(11, int(min(rects.cell_h * 0.62, rects.cell_w * 0.34))))
        painter.setFont(rom_mono_font(max(7, cell_px - 3), bold=False))
        heat_ink = QColor("#101216")
        if self._hit_mode == "hits":
            for r in range(tbl.rows):
                row_hits = state.hits[r]
                disp_r = self._disp_row(r, tbl.rows, is_3d=tbl.is_3d)
                for c in range(tbl.cols):
                    hits = row_hits[c]
                    if hits <= 0:
                        continue
                    use_heat = (
                        r < len(self._heat_flags)
                        and c < len(self._heat_flags[r])
                        and self._heat_flags[r][c]
                    )
                    sub_col = QColor(heat_ink if use_heat else t.muted)
                    sub_col.setAlpha(185)
                    painter.setPen(sub_col)
                    rect = QRectF(
                        rects.left + c * rects.cell_w,
                        rects.top + disp_r * rects.cell_h,
                        rects.cell_w,
                        rects.cell_h,
                    )
                    htxt = f"{hits // 1000}k" if hits >= 10000 else str(hits)
                    painter.drawText(
                        rect.adjusted(1, 0, -2, -1),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                        htxt,
                    )
        elif self._hit_mode == "avg" and rects.cell_w >= 26:
            for r in range(tbl.rows):
                disp_r = self._disp_row(r, tbl.rows, is_3d=tbl.is_3d)
                for c in range(tbl.cols):
                    mean = state.overlay_mean(r, c)
                    if mean is None:
                        continue
                    use_heat = (
                        r < len(self._heat_flags)
                        and c < len(self._heat_flags[r])
                        and self._heat_flags[r][c]
                    )
                    painter.setPen(
                        QColor("#8b0000" if mean < 0 else (heat_ink if use_heat else t.muted))
                    )
                    rect = QRectF(
                        rects.left + c * rects.cell_w,
                        rects.top + disp_r * rects.cell_h,
                        rects.cell_w,
                        rects.cell_h,
                    )
                    painter.drawText(
                        rect.adjusted(1, 0, -2, -1),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                        f"{mean:+.1f}",
                    )

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        t = self._theme

        session = self._get_session()
        tbl = self._table_def()
        if session is None or tbl is None:
            self._y_help_btn.hide()
            painter.fillRect(self.rect(), QColor(t.bg))
            painter.setPen(QColor(t.muted))
            msg = "Open a ROM (.bin) to edit" if session is None else "Table not in loaded ROM"
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, msg)
            painter.end()
            return

        pix = self._ensure_static_pixmap(session, tbl)
        painter.drawPixmap(0, 0, pix)

        left, top, cell_w, cell_h = self._grid_geometry(tbl)
        rects = _GridRects(
            left=left,
            top=top,
            cell_w=cell_w,
            cell_h=cell_h,
            rail_w=self._rail_w if tbl.is_3d else 0.0,
            width=self.width(),
            height=self.height(),
        )
        self._paint_live_sync_corners(painter, tbl, rects)

        tracker = self._get_tracker()
        state: MapTrackingState | None = None
        if tracker.session is session:
            try:
                state = tracker.state_for(tbl.id)
            except KeyError:
                state = None

        if state is None:
            painter.end()
            return

        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._paint_hit_or_avg_overlay(painter, tbl, state, rects)

        if state.fx is not None and (self._crosshair or self._snake_trail):
            cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
            if self._crosshair:
                live_c = max(0, min(tbl.cols - 1, round(state.fx)))
                x_rect = QRectF(rects.left + live_c * rects.cell_w, 0, rects.cell_w, rects.top)
                painter.setPen(QPen(cross_col, 1.8))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(x_rect.adjusted(1.0, 1.0, -1.0, -1.0))
                if tbl.is_3d and state.fy is not None:
                    live_r = max(0, min(tbl.rows - 1, round(state.fy)))
                    disp_live_r = self._disp_row(live_r, tbl.rows, is_3d=True)
                    y_rect = QRectF(
                        rects.rail_w,
                        rects.top + disp_live_r * rects.cell_h,
                        rects.left - rects.rail_w,
                        rects.cell_h,
                    )
                    painter.drawRect(y_rect.adjusted(1.0, 1.0, -1.0, -1.0))

            self._paint_live_overlay(painter, state, tbl, rects)

        painter.end()

    def _paint_live_overlay(
        self,
        painter: QPainter,
        state: MapTrackingState,
        tbl: TableDef,
        rects: _GridRects,
    ) -> None:
        t = self._theme
        cross_col = QColor("#00e5ff" if t.is_dark else "#0067a5")
        trail_col = QColor("#ff4f79" if t.is_dark else "#d62849")

        if self._snake_trail:
            pts = list(state.trail)
            if len(pts) >= 2:
                for idx in range(len(pts) - 1):
                    p0 = pts[idx]
                    p1 = pts[idx + 1]
                    alpha = int(50 + 195 * ((idx + 1) / len(pts)))
                    col = QColor(trail_col)
                    col.setAlpha(alpha)
                    painter.setPen(QPen(col, 2.0))
                    x0 = rects.left + (p0.fx + 0.5) * rects.cell_w
                    y0 = (
                        rects.top
                        + (self._disp_row_f(p0.fy, tbl.rows, is_3d=tbl.is_3d) + 0.5) * rects.cell_h
                    )
                    x1 = rects.left + (p1.fx + 0.5) * rects.cell_w
                    y1 = (
                        rects.top
                        + (self._disp_row_f(p1.fy, tbl.rows, is_3d=tbl.is_3d) + 0.5) * rects.cell_h
                    )
                    painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))

        if self._crosshair and state.fx is not None:
            fy = state.fy if state.fy is not None else 0.0
            disp_fy = self._disp_row_f(fy, tbl.rows, is_3d=tbl.is_3d)
            cx = rects.left + (state.fx + 0.5) * rects.cell_w
            cy = rects.top + (disp_fy + 0.5) * rects.cell_h
            grid_w = tbl.cols * rects.cell_w
            grid_h = tbl.rows * rects.cell_h
            painter.setPen(QPen(cross_col, 1.3, Qt.PenStyle.DashLine))
            if tbl.is_3d:
                painter.drawLine(QPointF(rects.left, cy), QPointF(rects.left + grid_w, cy))
            painter.drawLine(QPointF(cx, rects.top), QPointF(cx, rects.top + grid_h))

            rc = max(0, min(tbl.cols - 1, round(state.fx)))
            rr = max(0, min(tbl.rows - 1, round(fy)))
            disp_rr = self._disp_row(rr, tbl.rows, is_3d=tbl.is_3d)
            cell_rect = QRectF(
                rects.left + rc * rects.cell_w,
                rects.top + disp_rr * rects.cell_h,
                rects.cell_w,
                rects.cell_h,
            )
            painter.setPen(QPen(cross_col, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(cell_rect.adjusted(1.0, 1.0, -1.0, -1.0))

            painter.setPen(QPen(QColor("#ffffff"), 1.2))
            painter.setBrush(trail_col)
            painter.drawEllipse(QPointF(cx, cy), 3.6, 3.6)
            painter.setBrush(Qt.BrushStyle.NoBrush)
