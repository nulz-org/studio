"""Multi-pane pure CPU-raster QPainter Time plot widget with min/max decimation, Dual-Y, normalized 0-100%, gap shading, alert thresholds, synchronized hover crosshair, clickable legend, and per-pane channel drop."""

from __future__ import annotations

from bisect import bisect_left
from functools import lru_cache
import math
import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from tools.can_dashboard.channels import parse_numeric
from tools.can_dashboard.events import SeriesWindow, decimate_minmax
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    format_axis_value as _fmt_axis_val,
)
from tools.can_dashboard.workspace import (
    WidgetSpec,
    group_ids_by_unit,
    resolve_plot_panes,
)


@lru_cache(maxsize=64)
def _mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(8, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _fmt_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    return f"{total // 60:02d}:{total % 60:02d}"


def _fmt_mmss_cs(sec: float) -> str:
    total = max(0.0, float(sec))
    mins = int(total // 60)
    rem = total - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


class _TimePlotCanvas(QWidget):
    """Pure QPainter multi-pane plot surface with pixel-column min/max decimation."""

    seek_requested = Signal(float)
    legend_channel_clicked = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self._theme: ThemeTokens = DARK_THEME
        self._window: SeriesWindow | None = None
        self._panes: tuple[tuple[str, ...], ...] = ()
        self._colors: dict[str, QColor] = {}
        self._labels: dict[str, str] = {}
        self._units: dict[str, str] = {}
        self._digits: dict[str, int] = {}
        self._latest: dict[str, str] = {}
        self._inactive: dict[str, str] = {}
        self._thresholds: dict[str, tuple[float, ...]] = {}
        self._y_mode: str = "auto"  # "auto" | "dual" | "normalized"
        self._replay_active: bool = False
        self._replay_pos: float | None = None
        self._hover_pos: QPointF | None = None
        self._pane_rects: list[QRectF] = []
        self._legend_hits: list[tuple[QRectF, str]] = []
        self._dec_cache_win_id: int = 0
        self._dec_cache: dict[tuple[str, int], tuple[tuple[float, ...], tuple[float | None, ...]]] = {}
        self._bounds_cache: dict[tuple[str, ...], tuple[float, float]] = {}

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_state(
        self,
        *,
        window: SeriesWindow,
        panes: tuple[tuple[str, ...], ...],
        colors: dict[str, QColor],
        labels: dict[str, str],
        units: dict[str, str],
        digits: dict[str, int],
        latest: dict[str, str] | None = None,
        inactive: dict[str, str],
        thresholds: dict[str, tuple[float, ...]],
        y_mode: str,
        replay_active: bool,
        replay_pos: float | None,
    ) -> None:
        win_id = id(window)
        if win_id != self._dec_cache_win_id:
            self._dec_cache_win_id = win_id
            self._dec_cache.clear()
            self._bounds_cache.clear()
        self._window = window
        self._panes = panes
        self._colors = colors
        self._labels = labels
        self._units = units
        self._digits = digits
        self._latest = dict(latest or {})
        self._inactive = inactive
        self._thresholds = thresholds
        self._y_mode = y_mode if y_mode in ("auto", "dual", "normalized") else "auto"
        self._replay_active = replay_active
        self._replay_pos = replay_pos
        self.update()

    def pane_index_at(self, local_y: float) -> int:
        for idx, rect in enumerate(self._pane_rects):
            if local_y <= rect.bottom() + 6.0:
                return idx
        return max(0, len(self._pane_rects) - 1)

    def _time_to_x(self, t_val: float, rect: QRectF) -> float:
        win = self._window
        if win is None or win.t_end <= win.t_start:
            return rect.left()
        frac = (t_val - win.t_start) / (win.t_end - win.t_start)
        return rect.left() + max(0.0, min(1.0, frac)) * rect.width()

    def _x_to_time(self, x: float, rect: QRectF) -> float:
        win = self._window
        if win is None or rect.width() <= 0.0:
            return 0.0
        frac = max(0.0, min(1.0, (x - rect.left()) / rect.width()))
        return win.t_start + frac * (win.t_end - win.t_start)

    def _series_bounds(self, keys: tuple[str, ...]) -> tuple[float, float]:
        cached = self._bounds_cache.get(keys)
        if cached is not None:
            return cached
        win = self._window
        lo = math.inf
        hi = -math.inf
        if win is not None:
            for key in keys:
                if key in self._inactive:
                    continue
                for v in win.series.get(key, ()):
                    if v is not None and math.isfinite(v):
                        if v < lo:
                            lo = v
                        if v > hi:
                            hi = v
                for th in self._thresholds.get(key, ()):
                    if th < lo:
                        lo = th
                    if th > hi:
                        hi = th
        if not math.isfinite(lo) or not math.isfinite(hi):
            res = (0.0, 1.0)
        elif hi <= lo:
            pad = max(1.0, abs(lo) * 0.1)
            res = (lo - pad, hi + pad)
        else:
            pad = (hi - lo) * 0.06
            res = (lo - pad, hi + pad)
        self._bounds_cache[keys] = res
        return res

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        t = self._theme
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(t.cell))
        self._pane_rects = []
        self._legend_hits = []
        if not self._panes or w <= 24 or h <= 24:
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Drop channels here to plot")
            painter.end()
            return

        win = self._window
        pane_count = len(self._panes)
        bottom_axis_h = 16.0
        pane_gap = 6.0
        legend_h = 20.0
        usable_h = max(24.0, h - bottom_axis_h - pane_gap * (pane_count - 1) - 4.0)
        pane_total_h = usable_h / pane_count
        font_axis = _mono_font(10, bold=False)
        font_leg = _mono_font(11, bold=False)
        font_leg_val = _mono_font(11, bold=True)

        # Precompute per-pane bounds and dynamic left/right axis gutters so ticks never clip.
        pane_bounds_list: list[dict[str, tuple[float, float]]] = []
        painter.setFont(font_axis)
        axis_fm = painter.fontMetrics()
        max_left_w = axis_fm.horizontalAdvance("100%")
        max_right_w = 0
        for pane_keys in self._panes:
            shared_b = self._series_bounds(pane_keys)
            bmap: dict[str, tuple[float, float]] = {}
            if self._y_mode == "normalized":
                for key in pane_keys:
                    bmap[key] = self._series_bounds((key,))
            elif self._y_mode == "dual" and len(pane_keys) >= 2:
                bmap[pane_keys[0]] = self._series_bounds((pane_keys[0],))
                right_b = self._series_bounds(pane_keys[1:])
                for key in pane_keys[1:]:
                    bmap[key] = right_b
                r_span = right_b[1] - right_b[0]
                for v in (right_b[0], (right_b[0] + right_b[1]) * 0.5, right_b[1]):
                    max_right_w = max(max_right_w, axis_fm.horizontalAdvance(_fmt_axis_val(v, r_span)))
            else:
                for key in pane_keys:
                    bmap[key] = shared_b
            pane_bounds_list.append(bmap)
            if self._y_mode != "normalized" and pane_keys:
                l_lo, l_hi = bmap[pane_keys[0]]
                l_span = l_hi - l_lo
                for v in (l_lo, (l_lo + l_hi) * 0.5, l_hi):
                    max_left_w = max(max_left_w, axis_fm.horizontalAdvance(_fmt_axis_val(v, l_span)))

        left_pad = max(46.0, float(max_left_w) + 14.0)
        right_pad = max(44.0, float(max_right_w) + 12.0) if self._y_mode == "dual" else 10.0

        hover_time: float | None = None
        hover_x: float | None = None
        hover_idx: int | None = None
        hover_pane_idx: int | None = None
        hover_y: float | None = None

        for p_idx, pane_keys in enumerate(self._panes):
            top_y = 2.0 + p_idx * (pane_total_h + pane_gap)
            plot_rect = QRectF(
                left_pad,
                top_y + legend_h,
                max(20.0, w - left_pad - right_pad),
                max(16.0, pane_total_h - legend_h - 2.0),
            )
            self._pane_rects.append(plot_rect)

            if self._hover_pos is not None:
                if plot_rect.left() <= self._hover_pos.x() <= plot_rect.right():
                    if hover_time is None:
                        hover_x = self._hover_pos.x()
                        hover_time = self._x_to_time(hover_x, plot_rect)
                        if win is not None and win.times:
                            idx = bisect_left(win.times, hover_time)
                            if idx >= len(win.times):
                                idx = len(win.times) - 1
                            elif idx > 0 and abs(win.times[idx - 1] - hover_time) < abs(win.times[idx] - hover_time):
                                idx -= 1
                            hover_idx = idx
                    if plot_rect.top() <= self._hover_pos.y() <= plot_rect.bottom():
                        hover_pane_idx = p_idx
                        hover_y = self._hover_pos.y()

            # Clickable prototype legend row above pane: line swatch + name + live readout, unit on right.
            pane_units = list(dict.fromkeys(self._units.get(k, "") for k in pane_keys if self._units.get(k, "")))
            unit_tag = " / ".join(pane_units[:2])
            unit_reserve = 0.0
            if unit_tag:
                painter.setFont(font_axis)
                uw = painter.fontMetrics().horizontalAdvance(unit_tag)
                unit_reserve = uw + 10.0
                painter.setPen(QColor(t.wb_axis))
                painter.drawText(
                    QRectF(plot_rect.right() - uw - 2.0, top_y, uw + 2.0, legend_h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    unit_tag,
                )

            lx = left_pad
            max_lx = plot_rect.right() - unit_reserve - 4.0
            for key in pane_keys:
                col = self._colors.get(key, QColor(t.cyan))
                lbl = self._labels.get(key, key)
                is_inact = key in self._inactive
                val_str = f"N/A ({self._inactive[key]})" if is_inact else self._latest.get(key, "")

                painter.setFont(font_leg)
                lw = painter.fontMetrics().horizontalAdvance(lbl)
                painter.setFont(font_leg_val)
                vw = painter.fontMetrics().horizontalAdvance(val_str) if val_str else 0
                item_w = 18.0 + lw + (5.0 + vw if val_str else 0.0)
                hit_rect = QRectF(lx, top_y + 1.0, item_w, legend_h - 2.0)
                if lx > left_pad and hit_rect.right() > max_lx:
                    break

                # Prototype 14x2px horizontal trace line swatch.
                painter.setPen(QPen(col, 2.0))
                cy = top_y + legend_h * 0.5
                painter.drawLine(QPointF(lx, cy), QPointF(lx + 14.0, cy))

                painter.setFont(font_leg)
                painter.setPen(QColor(t.amber if is_inact else col))
                painter.drawText(
                    QRectF(lx + 18.0, top_y, lw + 4.0, legend_h),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    lbl,
                )
                if val_str:
                    painter.setFont(font_leg_val)
                    painter.setPen(QColor(t.amber if is_inact else col))
                    painter.drawText(
                        QRectF(lx + 18.0 + lw + 5.0, top_y, vw + 4.0, legend_h),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        val_str,
                    )
                self._legend_hits.append((hit_rect, key))
                lx += item_w + 14.0

            # Pane border & subtle horizontal + vertical grid (prototype .plot-grid).
            painter.setPen(QPen(QColor(t.plot_rule), 0.9))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(plot_rect)
            for frac in (0.25, 0.5, 0.75):
                gy = plot_rect.top() + frac * plot_rect.height()
                painter.drawLine(QPointF(plot_rect.left(), gy), QPointF(plot_rect.right(), gy))
                gx = plot_rect.left() + frac * plot_rect.width()
                painter.drawLine(QPointF(gx, plot_rect.top()), QPointF(gx, plot_rect.bottom()))

            if win is None:
                continue

            # Gap shading.
            gap_col = QColor(t.amber)
            gap_col.setAlpha(36)
            for g0, g1 in win.gaps:
                gx0 = self._time_to_x(g0, plot_rect)
                gx1 = self._time_to_x(g1, plot_rect)
                if gx1 > gx0:
                    painter.fillRect(QRectF(gx0, plot_rect.top(), gx1 - gx0, plot_rect.height()), gap_col)

            # Use precomputed Y bounds per channel according to y_mode.
            bounds_by_key = pane_bounds_list[p_idx]

            # Draw Y axis ticks (3 ticks when tall, 2 ticks when compact so labels never overlap).
            painter.setFont(font_axis)
            painter.setPen(QColor(t.wb_axis))
            compact_y = plot_rect.height() < 42.0
            if self._y_mode == "normalized":
                ticks_norm = (("100%", plot_rect.top()), ("0%", plot_rect.bottom())) if compact_y else (
                    ("100%", plot_rect.top()), ("50%", plot_rect.center().y()), ("0%", plot_rect.bottom())
                )
                for txt, ypos in ticks_norm:
                    painter.drawText(
                        QRectF(2, ypos - 6, left_pad - 8, 12),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                        txt,
                    )
            else:
                l_lo, l_hi = bounds_by_key[pane_keys[0]]
                l_span = l_hi - l_lo
                l_mid = (l_lo + l_hi) * 0.5
                l_ticks = ((l_hi, plot_rect.top()), (l_lo, plot_rect.bottom())) if compact_y else (
                    (l_hi, plot_rect.top()), (l_mid, plot_rect.center().y()), (l_lo, plot_rect.bottom())
                )
                for val, ypos in l_ticks:
                    painter.drawText(
                        QRectF(2, ypos - 6, left_pad - 8, 12),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                        _fmt_axis_val(val, l_span),
                    )
                if self._y_mode == "dual" and len(pane_keys) >= 2:
                    r_lo, r_hi = bounds_by_key[pane_keys[1]]
                    r_span = r_hi - r_lo
                    r_mid = (r_lo + r_hi) * 0.5
                    r_ticks = ((r_hi, plot_rect.top()), (r_lo, plot_rect.bottom())) if compact_y else (
                        (r_hi, plot_rect.top()), (r_mid, plot_rect.center().y()), (r_lo, plot_rect.bottom())
                    )
                    for val, ypos in r_ticks:
                        painter.drawText(
                            QRectF(plot_rect.right() + 5, ypos - 6, right_pad - 6, 12),
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                            _fmt_axis_val(val, r_span),
                        )

            # Draw traces using pixel-column min/max decimation with precomputed linear factors.
            max_pts = max(32, int(plot_rect.width()) * 2)
            p_left = plot_rect.left()
            p_w = plot_rect.width()
            p_bottom = plot_rect.bottom()
            p_h = plot_rect.height()
            t0_win = win.t_start
            dt_win = win.t_end - t0_win
            inv_dt = (p_w / dt_win) if dt_win > 0.0 else 0.0
            for key in pane_keys:
                if key in self._inactive:
                    continue
                vals = win.series.get(key, ())
                lo, hi = bounds_by_key[key]
                span = hi - lo if hi > lo else 1.0
                inv_span = p_h / span

                # Red dashed alert threshold lines.
                for th in self._thresholds.get(key, ()):
                    if lo <= th <= hi:
                        ty = p_bottom - (th - lo) * inv_span
                        painter.setPen(QPen(QColor(t.red), 1.1, Qt.PenStyle.DashLine))
                        painter.drawLine(QPointF(p_left, ty), QPointF(p_left + p_w, ty))

                if not vals or not win.times:
                    continue
                dec_key = (key, max_pts)
                cached_dec = self._dec_cache.get(dec_key)
                if cached_dec is None:
                    cached_dec = decimate_minmax(win.times, vals, max_pts)
                    self._dec_cache[dec_key] = cached_dec
                dec_t, dec_v = cached_dec
                path = QPainterPath()
                started = False
                isfinite = math.isfinite
                for ts, val in zip(dec_t, dec_v):
                    if val is None or not isfinite(val):
                        started = False
                        continue
                    dx = (ts - t0_win) * inv_dt
                    px = p_left + (0.0 if dx < 0.0 else (p_w if dx > p_w else dx))
                    dy = (val - lo) * inv_span
                    py = p_bottom - (0.0 if dy < 0.0 else (p_h if dy > p_h else dy))
                    if not started:
                        path.moveTo(px, py)
                        started = True
                    else:
                        path.lineTo(px, py)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setPen(QPen(self._colors.get(key, QColor(t.cyan)), 1.6))
                painter.drawPath(path)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

            # Replay cursor line.
            if self._replay_active and self._replay_pos is not None:
                rx = self._time_to_x(self._replay_pos, plot_rect)
                painter.setPen(QPen(QColor(t.soft), 1.1, Qt.PenStyle.DashLine))
                painter.drawLine(QPointF(rx, plot_rect.top()), QPointF(rx, plot_rect.bottom()))

            # Synchronized hover crosshair + horizontal rule + Y-axis badge + sample dots.
            if hover_x is not None:
                snap_x = (
                    self._time_to_x(win.times[hover_idx], plot_rect)
                    if (hover_idx is not None and win.times)
                    else hover_x
                )
                cross_pen = QPen(QColor(t.cyan), 1.0, Qt.PenStyle.DashLine)
                painter.setPen(cross_pen)
                painter.drawLine(QPointF(snap_x, plot_rect.top()), QPointF(snap_x, plot_rect.bottom()))

                if hover_pane_idx == p_idx and hover_y is not None:
                    painter.drawLine(QPointF(plot_rect.left(), hover_y), QPointF(plot_rect.right(), hover_y))
                    # Left Y-axis cyan value pill matching prototype crosshair readout.
                    frac_y = 1.0 - max(0.0, min(1.0, (hover_y - plot_rect.top()) / max(1.0, plot_rect.height())))
                    if self._y_mode == "normalized":
                        pill_txt = f"{frac_y * 100.0:.0f}%"
                    else:
                        l_lo, l_hi = bounds_by_key[pane_keys[0]]
                        pill_txt = _fmt_axis_val(l_lo + frac_y * (l_hi - l_lo), l_hi - l_lo)
                    painter.setFont(font_axis)
                    pw = max(28.0, float(painter.fontMetrics().horizontalAdvance(pill_txt)) + 8.0)
                    pill_rect = QRectF(max(2.0, left_pad - pw - 5.0), hover_y - 8.0, pw, 16.0)
                    painter.setBrush(QColor(t.cell))
                    painter.setPen(QPen(QColor(t.cyan), 1.2))
                    painter.drawRoundedRect(pill_rect, 2.0, 2.0)
                    painter.setPen(QColor(t.text))
                    painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, pill_txt)

                # Circular ring markers on each curve at the hovered timestamp.
                if hover_idx is not None:
                    for key in pane_keys:
                        if key in self._inactive:
                            continue
                        vals = win.series.get(key, ())
                        if hover_idx >= len(vals):
                            continue
                        sval = vals[hover_idx]
                        if sval is None or not math.isfinite(sval):
                            continue
                        lo, hi = bounds_by_key[key]
                        span = hi - lo if hi > lo else 1.0
                        sy = plot_rect.bottom() - ((sval - lo) / span) * plot_rect.height()
                        sy = max(plot_rect.top(), min(plot_rect.bottom(), sy))
                        col = self._colors.get(key, QColor(t.cyan))
                        painter.setBrush(QColor(t.cell))
                        painter.setPen(QPen(col, 1.8))
                        painter.drawEllipse(QPointF(snap_x, sy), 3.6, 3.6)

        # Bottom time axis labels (5 evenly spaced MM:SS ticks like prototype .x-axis).
        if win is not None and self._pane_rects:
            last_rect = self._pane_rects[-1]
            painter.setFont(font_axis)
            painter.setPen(QColor(t.wb_axis))
            ticks = 5 if last_rect.width() >= 280 else 3
            for i in range(ticks):
                frac = i / max(1, ticks - 1)
                ts = win.t_start + frac * (win.t_end - win.t_start)
                tx = last_rect.left() + frac * last_rect.width()
                if i == 0:
                    painter.drawText(QRectF(tx, last_rect.bottom() + 2, 54, 14), Qt.AlignmentFlag.AlignLeft, _fmt_mmss(ts))
                elif i == ticks - 1:
                    painter.drawText(QRectF(tx - 54, last_rect.bottom() + 2, 54, 14), Qt.AlignmentFlag.AlignRight, _fmt_mmss(ts))
                else:
                    painter.drawText(QRectF(tx - 27, last_rect.bottom() + 2, 54, 14), Qt.AlignmentFlag.AlignCenter, _fmt_mmss(ts))

        # Floating hover tooltip with nearest values across all panes.
        if hover_x is not None and hover_idx is not None and win is not None and win.times:
            self._paint_hover_tooltip(painter, hover_x, hover_y, hover_idx, win)

        painter.end()

    def _paint_hover_tooltip(
        self,
        painter: QPainter,
        hover_x: float,
        hover_y: float | None,
        idx: int,
        win: SeriesWindow,
    ) -> None:
        t = self._theme
        time_str = _fmt_mmss_cs(win.times[idx])
        rows: list[tuple[QColor, str, str, str]] = []
        for pane_keys in self._panes:
            for key in pane_keys:
                lbl = self._labels.get(key, key).upper()
                col = self._colors.get(key, QColor(t.text))
                if key in self._inactive:
                    rows.append((QColor(t.amber), lbl, "N/A", ""))
                    continue
                vals = win.series.get(key, ())
                val = vals[idx] if idx < len(vals) else None
                digits = self._digits.get(key, 2)
                unit = self._units.get(key, "")
                vtext = "--" if val is None else (f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}")
                rows.append((col, lbl, vtext, unit if vtext != "--" else ""))

        f_time = _mono_font(10, bold=True)
        f_lbl = _mono_font(10, bold=False)
        f_val = _mono_font(11, bold=True)
        f_unit = _mono_font(9, bold=False)

        painter.setFont(f_time)
        max_w = float(painter.fontMetrics().horizontalAdvance(time_str))
        for _col, lbl, vtext, unit in rows:
            painter.setFont(f_lbl)
            lw = painter.fontMetrics().horizontalAdvance(lbl)
            painter.setFont(f_val)
            vw = painter.fontMetrics().horizontalAdvance(vtext)
            painter.setFont(f_unit)
            uw = painter.fontMetrics().horizontalAdvance(unit) if unit else 0
            row_w = 14.0 + lw + 8.0 + vw + (4.0 + uw if uw else 0.0)
            max_w = max(max_w, row_w)

        pad_x = 10.0
        box_w = max_w + 2.0 * pad_x
        row_h = 16.0
        header_h = 20.0
        box_h = header_h + 4.0 + len(rows) * row_h + 6.0

        tx = hover_x + 12.0
        if tx + box_w > self.width() - 8.0:
            tx = max(8.0, hover_x - box_w - 12.0)
        ty = (hover_y - box_h * 0.5) if hover_y is not None else 22.0
        ty = max(22.0, min(self.height() - box_h - 20.0, ty))

        box = QRectF(tx, ty, box_w, box_h)
        bg = QColor(t.dialog_bg if t.is_dark else t.surface)
        bg.setAlpha(242)
        painter.setBrush(bg)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(box, 3.0, 3.0)

        painter.setFont(f_time)
        painter.setPen(QColor(t.soft))
        painter.drawText(
            QRectF(box.left() + pad_x, box.top() + 3.0, box_w - 2.0 * pad_x, header_h - 2.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            time_str,
        )
        sep_y = box.top() + header_h + 1.0
        painter.setPen(QPen(QColor(t.thin), 1.0))
        painter.drawLine(QPointF(box.left() + pad_x, sep_y), QPointF(box.right() - pad_x, sep_y))

        for i, (col, lbl, vtext, unit) in enumerate(rows):
            ry = sep_y + 4.0 + i * row_h
            cy = ry + row_h * 0.5
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(col)
            painter.drawEllipse(QPointF(box.left() + pad_x + 3.0, cy), 3.0, 3.0)

            cx = box.left() + pad_x + 12.0
            painter.setFont(f_lbl)
            painter.setPen(QColor(t.soft))
            lw = painter.fontMetrics().horizontalAdvance(lbl)
            painter.drawText(QRectF(cx, ry, lw + 4.0, row_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, lbl)
            cx += lw + 8.0

            painter.setFont(f_val)
            painter.setPen(col)
            vw = painter.fontMetrics().horizontalAdvance(vtext)
            painter.drawText(QRectF(cx, ry, vw + 4.0, row_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, vtext)
            if unit:
                cx += vw + 4.0
                painter.setFont(f_unit)
                painter.setPen(QColor(t.muted))
                painter.drawText(QRectF(cx, ry, box.right() - cx - pad_x + 4.0, row_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, unit)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._hover_pos = event.position()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover_pos = None
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            for rect, key in self._legend_hits:
                if rect.contains(pos):
                    self.legend_channel_clicked.emit(key)
                    event.accept()
                    return
            if self._replay_active and self._pane_rects:
                for rect in self._pane_rects:
                    if rect.contains(pos):
                        self.seek_requested.emit(self._x_to_time(pos.x(), rect))
                        event.accept()
                        return
        super().mousePressEvent(event)


class TimePlotWidgetCard(WidgetCardBase):
    """Multi-pane Time plot widget with click-to-seek, clickable legend color picker, and pane D&D."""

    color_pick_requested = Signal(str)
    seek_requested = Signal(float)

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._catalog = None
        self._last_win_key: tuple | None = None
        self._last_refresh_at: float = -1.0
        self._cached_window: SeriesWindow | None = None
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _TimePlotCanvas(self.body)
        self._canvas.seek_requested.connect(self.seek_requested.emit)
        self._canvas.legend_channel_clicked.connect(self.color_pick_requested.emit)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._canvas.set_theme(theme)

    def extra_menu_actions(self, menu: QMenu) -> None:
        multi = len(self.spec.ids) >= 2
        for label, cb in (
            ("Combine all panes", self._combine_panes),
            ("Separate all panes", self._separate_panes),
            ("Group by unit", self._group_by_unit),
        ):
            act = menu.addAction(label, cb)
            act.setEnabled(multi)
        menu.addSeparator()
        cur_y = str(self.spec.options.get("yMode", self.spec.options.get("y_mode", "auto")))
        for mode, label in (
            ("auto", "Y-Axis: Shared auto"),
            ("dual", "Y-Axis: Dual-Y"),
            ("normalized", "Y-Axis: Normalized 0-100%"),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_y == mode)
            act.triggered.connect(lambda _checked=False, m=mode: self._set_y_mode(m))
        if self.spec.ids:
            menu.addSeparator()
            menu.addAction(
                "Channel colors...",
                lambda: self.color_pick_requested.emit(self.spec.ids[0]),
            )

    def _combine_panes(self) -> None:
        opts = dict(self.spec.options)
        opts["panes"] = [list(self.spec.ids)] if self.spec.ids else []
        self.options_updated.emit(self.spec.id, opts)

    def _separate_panes(self) -> None:
        opts = dict(self.spec.options)
        opts["panes"] = [[k] for k in self.spec.ids]
        self.options_updated.emit(self.spec.id, opts)

    def _group_by_unit(self) -> None:
        opts = dict(self.spec.options)
        if self._catalog is not None:
            groups = group_ids_by_unit(self.spec.ids, self._catalog)
            opts["panes"] = [list(g) for g in groups]
        self.options_updated.emit(self.spec.id, opts)

    def _set_y_mode(self, mode: str) -> None:
        opts = dict(self.spec.options)
        opts["yMode"] = mode
        self.options_updated.emit(self.spec.id, opts)

    def handle_channel_drop_options(
        self,
        options: dict,
        channel_key: str,
        local_pos: QPoint,
    ) -> dict:
        """Route a dropped channel into the exact sub-pane under ``local_pos``."""
        panes = (
            [list(p) for p in resolve_plot_panes(self.spec, self._catalog)]
            if self._catalog is not None
            else ([list(self.spec.ids)] if self.spec.ids else [])
        )
        if not panes:
            panes = [[channel_key]]
        else:
            canvas_y = max(0.0, float(local_pos.y() - self._header.height() - 6))
            pane_idx = self._canvas.pane_index_at(canvas_y)
            pane_idx = max(0, min(len(panes) - 1, pane_idx))
            for pane in panes:
                if channel_key in pane:
                    pane.remove(channel_key)
            panes[pane_idx].append(channel_key)
            panes = [p for p in panes if p]
        updated = dict(options)
        updated["panes"] = panes
        return updated

    def refresh(self, ctx: WidgetRenderContext) -> None:
        self._catalog = ctx.catalog
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        raw_panes = (
            resolve_plot_panes(self.spec, ctx.catalog)
            if ctx.catalog is not None
            else ([list(self.spec.ids)] if self.spec.ids else [])
        )
        panes = tuple(tuple(p) for p in raw_panes if p)
        all_keys = tuple(dict.fromkeys(k for pane in panes for k in pane))
        window_s = float(self.spec.options.get("windowSeconds", 30.0))
        hist_ver = getattr(ctx.controller.history, "version", None)
        replay_pos = ctx.controller.player.position if ctx.controller.player is not None else None
        win_key = (all_keys, window_s, hist_ver, replay_pos, ctx.replay_active)
        now_mono = time.monotonic()
        if (
            self._cached_window is not None
            and not ctx.replay_active
            and self._last_win_key is not None
            and self._last_win_key[:2] == win_key[:2]
            and (now_mono - self._last_refresh_at) < 0.032
        ):
            return
        if hist_ver is None or win_key != self._last_win_key or self._cached_window is None:
            self._cached_window = ctx.controller.series_window(all_keys, window_seconds=window_s)
            self._last_win_key = win_key
        self._last_refresh_at = now_mono
        window = self._cached_window

        colors: dict[str, QColor] = {}
        labels: dict[str, str] = {}
        units: dict[str, str] = {}
        digits: dict[str, int] = {}
        latest: dict[str, str] = {}
        inactive: dict[str, str] = {}
        thresholds: dict[str, tuple[float, ...]] = {}
        alerts = self.spec.alerts

        for key in all_keys:
            spec = ctx.catalog.get(key) if ctx.catalog is not None else None
            colors[key] = ctx.theme.trace_color(ctx.colors.get(key))
            labels[key] = spec.label if spec is not None else key
            units[key] = spec.unit if spec is not None else ""
            d = spec.digits if spec is not None else 2
            digits[key] = d
            inact = ctx.catalog.inactive_dynamic_page(key, ctx.active_page_id) if ctx.catalog else None
            if inact is not None:
                inactive[key] = inact
            else:
                val = ctx.controller.metric_value(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                    latest[key] = f"{val:.0f}" if d <= 0 else f"{val:.{d}f}"
            thresholds[key] = tuple(
                num
                for rule in alerts
                if rule.channel in ("*", key) and (num := parse_numeric(rule.value)) is not None
            )

        y_mode = str(self.spec.options.get("yMode", self.spec.options.get("y_mode", "auto")))
        replay_pos = ctx.controller.player.position if ctx.controller.player is not None else None
        self._canvas.set_state(
            window=window,
            panes=panes,
            colors=colors,
            labels=labels,
            units=units,
            digits=digits,
            latest=latest,
            inactive=inactive,
            thresholds=thresholds,
            y_mode=y_mode,
            replay_active=ctx.replay_active,
            replay_pos=replay_pos,
        )
