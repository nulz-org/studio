"""Multi-pane pure CPU-raster QPainter Time plot widget with min/max decimation, Dual-Y, normalized 0-100%, gap shading, alert thresholds, synchronized hover crosshair, clickable legend, and per-pane channel drop."""

from __future__ import annotations

from array import array
from bisect import bisect_left
from functools import lru_cache
import math
import time

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from tools.can_dashboard.channels import parse_numeric
from tools.can_dashboard.events import (
    EventRecord,
    SeriesWindow,
    decimate_minmax_anchored,
)
from tools.can_dashboard.qt_ui.card_base import display_threshold_value
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    current_ui_scale,
    format_axis_value as _fmt_axis_val,
    scaled_px,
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


def _draw_crisp_polyline(
    painter: QPainter,
    pts: list[QPointF],
    color: QColor,
    width: float,
    dpr: float,
) -> None:
    """Draw a smooth antialiased polyline using Qt's fast cosmetic 1px rasterizer.

    Non-cosmetic thick QPolygonF strokes trigger Qt's QStroker span-buffer
    bottleneck at DPR=2, while per-segment drawLines(SquareCap) introduces
    protruding corner artifacts at every vertex. Four centered subpixel passes
    of a 1px cosmetic antialiased polyline bypass QStroker completely while
    delivering uniform Retina stroke weight with zero joint artifacts.
    """
    n = len(pts)
    if n < 2:
        return
    poly = QPolygonF(pts)
    if color.alpha() < 255 or width <= 1.0 / max(1.0, dpr):
        pen = QPen(color, width)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawPolyline(poly)
        return
    pen = QPen(color, 1.0)
    pen.setCosmetic(True)
    painter.setPen(pen)
    eff_dpr = max(1.0, float(dpr))
    d_phys = min(1.0, max(0.0, width * eff_dpr - 1.0))
    if d_phys <= 0.05:
        painter.drawPolyline(poly)
        return
    d = d_phys / eff_dpr
    h = d * 0.5
    painter.save()
    painter.translate(-h, -h)
    painter.drawPolyline(poly)
    painter.translate(d, 0.0)
    painter.drawPolyline(poly)
    painter.translate(0.0, d)
    painter.drawPolyline(poly)
    painter.translate(-d, 0.0)
    painter.drawPolyline(poly)
    painter.restore()


@lru_cache(maxsize=64)
def _mono_fm(px: int, *, bold: bool = False) -> QFontMetrics:
    return QFontMetrics(_mono_font(px, bold=bold))


def _fmt_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    return f"{total // 60:02d}:{total % 60:02d}"


def _fmt_mmss_cs(sec: float) -> str:
    total = max(0.0, float(sec))
    mins = int(total // 60)
    rem = total - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


def _nice_step(raw_step: float) -> float:
    """Round ``raw_step`` up to a clean 1 / 2 / 2.5 / 5 * 10^k tick step."""
    if not math.isfinite(raw_step) or raw_step <= 0.0:
        return 1.0
    exp = math.floor(math.log10(raw_step))
    base = 10.0 ** exp
    scaled = raw_step / base
    for mult in (1.0, 2.0, 2.5, 5.0, 10.0):
        if scaled <= mult + 1e-12:
            return mult * base
    return 10.0 * base


def _min_span_for_units(units: tuple[str, ...], center: float) -> float:
    """Return a sensible minimum Y-axis span so idle noise does not over-zoom."""
    joined = " ".join(u.lower() for u in units if u)
    if "rpm" in joined:
        return 100.0
    if "afr" in joined:
        return 0.5
    if "lambda" in joined:
        return 0.05
    if "km/h" in joined or "kph" in joined or "mph" in joined:
        return 10.0
    if "kpa" in joined:
        return 10.0
    if "%" in joined:
        return 5.0
    if "deg" in joined or "°c" in joined or "°" in joined:
        return 4.0
    if "ms" in joined:
        return 1.0
    if "v" in joined.split():
        return 0.5
    return max(0.2, abs(center) * 0.02)


def _nice_bounds(lo: float, hi: float, *, min_span: float) -> tuple[float, float]:
    """Expand ``[lo, hi]`` with breathing room and snap to clean nice-number boundaries."""
    if not math.isfinite(lo) or not math.isfinite(hi):
        return (0.0, 1.0)
    mid = (lo + hi) * 0.5
    span = hi - lo
    if span < min_span:
        lo = mid - min_span * 0.5
        hi = mid + min_span * 0.5
        span = min_span
    pad = span * 0.08
    lo_p = lo - pad
    hi_p = hi + pad
    # Aim for ~4 nice intervals across the pane so top/mid/bottom ticks are clean.
    step = _nice_step((hi_p - lo_p) / 4.0)
    snapped_lo = math.floor(lo_p / step) * step
    snapped_hi = math.ceil(hi_p / step) * step
    if snapped_hi <= snapped_lo:
        snapped_hi = snapped_lo + step
    # Clean floating-point noise like -0.0 or 14.600000000000001.
    snapped_lo = round(snapped_lo, 9)
    snapped_hi = round(snapped_hi, 9)
    if snapped_lo == 0.0:
        snapped_lo = 0.0
    if snapped_hi == 0.0:
        snapped_hi = 0.0
    return (snapped_lo, snapped_hi)


class _TimePlotCanvas(QWidget):
    """Pure QPainter multi-pane plot surface with pixel-column min/max decimation."""

    seek_requested = Signal(float)
    legend_channel_clicked = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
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
        self._loop_in: float | None = None
        self._loop_out: float | None = None
        self._loop_enabled: bool = False
        self._markers: tuple[EventRecord, ...] = ()
        self._hover_pos: QPointF | None = None
        self._pane_rects: list[QRectF] = []
        self._pane_bounds_list: list[dict[str, tuple[float, float]]] = []
        self._left_pad: float = 58.0
        self._sticky_left_pad: float = 0.0
        self._sticky_right_pad: float = 0.0
        self._pad_layout_sig: tuple | None = None
        self._held_bounds: dict[tuple[str, ...], tuple[float, float, float | None]] = {}
        self._legend_hits: list[tuple[QRectF, str]] = []
        self._dec_cache_win_id: int = 0
        self._dec_cache: dict[tuple[str, int], tuple[tuple[float, ...], tuple[float | None, ...]]] = {}
        self._bounds_cache: dict[tuple[str, ...], tuple[float, float]] = {}
        self._bg_pixmap: QPixmap | None = None
        self._bg_key: tuple | None = None
        self._traces_pixmap: QPixmap | None = None
        self._traces_layout_key: tuple | None = None
        self._traces_t_end: float | None = None
        self._last_state_sig: tuple | None = None

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._bg_key = None
        self._traces_layout_key = None
        self._traces_t_end = None
        self._last_state_sig = None
        self._pad_layout_sig = None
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
        loop_in: float | None = None,
        loop_out: float | None = None,
        loop_enabled: bool = False,
        markers: tuple[EventRecord, ...] = (),
    ) -> None:
        win_id = id(window)
        norm_y = y_mode if y_mode in ("auto", "dual", "normalized") else "auto"
        latest_dict = dict(latest or {})
        marker_sig = tuple((round(m.time, 3), m.label) for m in markers)
        units_sig = tuple((k, units.get(k, "")) for p in panes for k in p)
        state_sig = (
            win_id,
            panes,
            norm_y,
            bool(replay_active),
            None if replay_pos is None else round(float(replay_pos), 3),
            None if loop_in is None else round(float(loop_in), 3),
            None if loop_out is None else round(float(loop_out), 3),
            bool(loop_enabled),
            marker_sig,
            units_sig,
            tuple((k, latest_dict.get(k, "")) for p in panes for k in p),
            tuple((k, inactive.get(k, "")) for p in panes for k in p),
            tuple((k, colors[k].rgba() if k in colors else 0) for p in panes for k in p),
            tuple((k, thresholds.get(k, ())) for p in panes for k in p),
        )
        if state_sig == self._last_state_sig:
            return
        self._last_state_sig = state_sig
        if (
            panes != self._panes
            or norm_y != self._y_mode
            or bool(replay_active) != self._replay_active
            or units != self._units
        ):
            self._held_bounds.clear()
            self._pad_layout_sig = None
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
        self._latest = latest_dict
        self._inactive = inactive
        self._thresholds = thresholds
        self._y_mode = norm_y
        self._replay_active = replay_active
        self._replay_pos = replay_pos
        self._loop_in = loop_in
        self._loop_out = loop_out
        self._loop_enabled = bool(loop_enabled)
        self._markers = markers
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
            inf = math.inf
            neg_inf = -math.inf
            for key in keys:
                if key in self._inactive:
                    continue
                vals = win.series.get(key, ())
                if vals:
                    if isinstance(vals, array):
                        c_min = min(vals)
                        c_max = max(vals)
                        if c_min == c_min and c_max == c_max and c_min != neg_inf and c_max != inf:
                            if c_min < lo:
                                lo = c_min
                            if c_max > hi:
                                hi = c_max
                        else:
                            for v in vals:
                                if v == v and v != inf and v != neg_inf:
                                    if v < lo:
                                        lo = v
                                    if v > hi:
                                        hi = v
                    else:
                        for v in vals:
                            if v is not None and v == v and v != inf and v != neg_inf:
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
            self._bounds_cache[keys] = res
            return res

        units = tuple(self._units.get(k, "") for k in keys)
        min_span = _min_span_for_units(units, (lo + hi) * 0.5)
        target_lo, target_hi = _nice_bounds(lo, hi, min_span=min_span)

        # Hysteresis prevents Y-axis pumping on noisy live signals while expanding immediately.
        now_mono = time.monotonic()
        held = self._held_bounds.get(keys)
        if held is None:
            res = (target_lo, target_hi)
            self._held_bounds[keys] = (target_lo, target_hi, None)
        else:
            cur_lo, cur_hi, shrink_since = held
            if lo < cur_lo or hi > cur_hi:
                # Data escaped current bounds -> expand immediately to fit cleanly.
                new_lo = min(cur_lo, target_lo) if (lo < cur_lo and hi <= cur_hi) else target_lo
                new_hi = max(cur_hi, target_hi) if (hi > cur_hi and lo >= cur_lo) else target_hi
                res = _nice_bounds(new_lo, new_hi, min_span=min_span)
                # Ensure the actual raw data is strictly contained after snapping.
                if res[0] > lo or res[1] < hi:
                    res = (target_lo, target_hi)
                self._held_bounds[keys] = (res[0], res[1], None)
            else:
                cur_span = max(1e-9, cur_hi - cur_lo)
                tgt_span = max(1e-9, target_hi - target_lo)
                # Only shrink after data stays within <55% of the current range for >= 2.0s.
                if tgt_span < cur_span * 0.55:
                    if shrink_since is None:
                        self._held_bounds[keys] = (cur_lo, cur_hi, now_mono)
                        res = (cur_lo, cur_hi)
                    elif (now_mono - shrink_since) >= 2.0:
                        res = (target_lo, target_hi)
                        self._held_bounds[keys] = (target_lo, target_hi, None)
                    else:
                        res = (cur_lo, cur_hi)
                else:
                    if shrink_since is not None:
                        self._held_bounds[keys] = (cur_lo, cur_hi, None)
                    res = (cur_lo, cur_hi)
        self._bounds_cache[keys] = res
        return res

    def _compute_layout(self, w: int, h: int) -> tuple:
        t = self._theme
        pane_count = len(self._panes)
        bottom_axis_h = float(scaled_px(16))
        pane_gap = 6.0
        legend_h = float(scaled_px(20))
        usable_h = max(24.0, h - bottom_axis_h - pane_gap * (pane_count - 1) - 4.0)
        pane_total_h = usable_h / pane_count
        axis_px = scaled_px(10)
        font_axis = _mono_font(axis_px, bold=False)
        axis_fm = _mono_fm(axis_px, bold=False)

        baseline_left = max(56.0, float(axis_fm.horizontalAdvance("-1000.0")) + 14.0)
        baseline_right = max(48.0, float(axis_fm.horizontalAdvance("-100.0")) + 12.0)
        pad_sig = (t.name, round(current_ui_scale(), 2), self._panes, self._y_mode)
        if pad_sig != self._pad_layout_sig:
            self._pad_layout_sig = pad_sig
            self._sticky_left_pad = baseline_left
            self._sticky_right_pad = baseline_right if self._y_mode == "dual" else 10.0

        max_left_w = axis_fm.horizontalAdvance("100%")
        max_right_w = 0
        pane_bounds_list: list[dict[str, tuple[float, float]]] = []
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

        needed_left = max(baseline_left, float(max_left_w) + 14.0)
        if needed_left > self._sticky_left_pad:
            self._sticky_left_pad = needed_left
        left_pad = self._sticky_left_pad
        if self._y_mode == "dual":
            needed_right = max(baseline_right, float(max_right_w) + 12.0)
            if needed_right > self._sticky_right_pad:
                self._sticky_right_pad = needed_right
            right_pad = self._sticky_right_pad
        else:
            right_pad = 10.0

        pane_rects: list[QRectF] = []
        for p_idx in range(pane_count):
            top_y = 2.0 + p_idx * (pane_total_h + pane_gap)
            pane_rects.append(
                QRectF(
                    left_pad,
                    top_y + legend_h,
                    max(20.0, w - left_pad - right_pad),
                    max(16.0, pane_total_h - legend_h - 2.0),
                )
            )
        self._left_pad = left_pad
        self._pane_rects = pane_rects
        self._pane_bounds_list = pane_bounds_list
        return (
            pane_rects,
            pane_bounds_list,
            left_pad,
            right_pad,
            font_axis,
            axis_fm,
            legend_h,
            pane_total_h,
            pane_gap,
        )

    def _ensure_bg_pixmap(
        self,
        w: int,
        h: int,
        dpr: float,
        pane_rects: list[QRectF],
        pane_bounds_list: list[dict[str, tuple[float, float]]],
        left_pad: float,
        right_pad: float,
        font_axis: QFont,
        axis_fm: QFontMetrics,
        legend_h: float,
        pane_total_h: float,
        pane_gap: float,
    ) -> QPixmap:
        t = self._theme
        bounds_sig = tuple(
            tuple((k, bmap[k]) for k in pk)
            for pk, bmap in zip(self._panes, pane_bounds_list)
        )
        bg_key = (
            w,
            h,
            round(dpr, 2),
            t.name,
            round(current_ui_scale(), 2),
            self._panes,
            self._y_mode,
            round(left_pad, 2),
            round(right_pad, 2),
            bounds_sig,
            tuple((k, self._units.get(k, "")) for p in self._panes for k in p),
            tuple((k, self._thresholds.get(k, ())) for p in self._panes for k in p),
            tuple((k, self._inactive.get(k, "")) for p in self._panes for k in p),
        )
        if self._bg_pixmap is not None and self._bg_key == bg_key:
            return self._bg_pixmap

        pw = max(1, int(round(w * dpr)))
        ph = max(1, int(round(h * dpr)))
        pm = self._bg_pixmap
        if (
            pm is None
            or pm.width() != pw
            or pm.height() != ph
            or round(pm.devicePixelRatio(), 2) != round(dpr, 2)
        ):
            pm = QPixmap(pw, ph)
            pm.setDevicePixelRatio(dpr)
        pm.fill(QColor(t.cell))

        painter = QPainter(pm)
        rule_pen = QPen(QColor(t.plot_rule), 0.9)
        red_dash_pen = QPen(QColor(t.red), 1.1, Qt.PenStyle.DashLine)
        axis_col = QColor(t.wb_axis)

        for p_idx, (pane_keys, plot_rect) in enumerate(zip(self._panes, pane_rects)):
            top_y = 2.0 + p_idx * (pane_total_h + pane_gap)
            pane_units = list(dict.fromkeys(self._units.get(k, "") for k in pane_keys if self._units.get(k, "")))
            unit_tag = " / ".join(pane_units[:2])
            if unit_tag:
                painter.setFont(font_axis)
                uw = axis_fm.horizontalAdvance(unit_tag)
                painter.setPen(axis_col)
                painter.drawText(
                    QRectF(plot_rect.right() - uw - 2.0, top_y, uw + 2.0, legend_h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    unit_tag,
                )

            painter.setPen(rule_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(plot_rect)
            p_left = plot_rect.left()
            p_right = plot_rect.right()
            p_top = plot_rect.top()
            p_bottom = plot_rect.bottom()
            p_w = plot_rect.width()
            p_h = plot_rect.height()
            for frac in (0.25, 0.5, 0.75):
                gy = p_top + frac * p_h
                painter.drawLine(QPointF(p_left, gy), QPointF(p_right, gy))
                gx = p_left + frac * p_w
                painter.drawLine(QPointF(gx, p_top), QPointF(gx, p_bottom))

            bounds_by_key = pane_bounds_list[p_idx]
            painter.setFont(font_axis)
            painter.setPen(axis_col)
            compact_y = p_h < 42.0
            if self._y_mode == "normalized":
                ticks_norm = (("100%", p_top), ("0%", p_bottom)) if compact_y else (
                    ("100%", p_top), ("50%", plot_rect.center().y()), ("0%", p_bottom)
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
                l_ticks = ((l_hi, p_top), (l_lo, p_bottom)) if compact_y else (
                    (l_hi, p_top), (l_mid, plot_rect.center().y()), (l_lo, p_bottom)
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
                    r_ticks = ((r_hi, p_top), (r_lo, p_bottom)) if compact_y else (
                        (r_hi, p_top), (r_mid, plot_rect.center().y()), (r_lo, p_bottom)
                    )
                    for val, ypos in r_ticks:
                        painter.drawText(
                            QRectF(p_right + 5, ypos - 6, right_pad - 6, 12),
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                            _fmt_axis_val(val, r_span),
                        )

            for key in pane_keys:
                if key in self._inactive:
                    continue
                lo, hi = bounds_by_key[key]
                span = hi - lo if hi > lo else 1.0
                inv_span = p_h / span
                for th in self._thresholds.get(key, ()):
                    if lo <= th <= hi:
                        ty = p_bottom - (th - lo) * inv_span
                        painter.setPen(red_dash_pen)
                        painter.drawLine(QPointF(p_left, ty), QPointF(p_left + p_w, ty))

        painter.end()
        self._bg_pixmap = pm
        self._bg_key = bg_key
        return pm

    def _draw_pane_traces(
        self,
        painter: QPainter,
        pane_keys: tuple[str, ...],
        plot_rect: QRectF,
        bounds_by_key: dict[str, tuple[float, float]],
        win: SeriesWindow,
        max_pts: int,
        t0_win: float,
        inv_dt: float,
        cyan_col: QColor,
        dpr: float,
        *,
        dirty_t_start: float | None = None,
    ) -> None:
        p_left = plot_rect.left()
        p_w = plot_rect.width()
        p_bottom = plot_rect.bottom()
        p_h = plot_rect.height()
        for key in pane_keys:
            if key in self._inactive:
                continue
            vals = win.series.get(key, ())
            if not vals or not win.times:
                continue
            lo, hi = bounds_by_key[key]
            span = hi - lo if hi > lo else 1.0
            inv_span = p_h / span

            dec_key = (key, max_pts)
            cached_dec = self._dec_cache.get(dec_key)
            if cached_dec is None:
                provider = win.decimate_provider
                if provider is not None:
                    rs_src, rs_ve = provider
                    cached_dec = rs_src.decimate_anchored(
                        key, win.t_start, win.t_end, max_pts, virtual_engine=rs_ve
                    )
                else:
                    cached_dec = decimate_minmax_anchored(
                        win.times, vals, max_pts, win.t_start, win.t_end
                    )
                self._dec_cache[dec_key] = cached_dec
            dec_t, dec_v = cached_dec
            n_pts = len(dec_t)
            if n_pts < 2:
                continue
            if dirty_t_start is not None:
                start_i = max(0, bisect_left(dec_t, dirty_t_start) - 2)
            else:
                start_i = 0

            trace_col = self._colors.get(key, cyan_col)
            run: list[QPointF] = []
            append_pt = run.append
            for idx in range(start_i, n_pts):
                val = dec_v[idx]
                if val is None or val != val:
                    if len(run) >= 2:
                        _draw_crisp_polyline(painter, run, trace_col, 1.45, dpr)
                    run.clear()
                    continue
                dx = (dec_t[idx] - t0_win) * inv_dt
                px = p_left + (0.0 if dx < 0.0 else (p_w if dx > p_w else dx))
                dy = (val - lo) * inv_span
                py = p_bottom - (0.0 if dy < 0.0 else (p_h if dy > p_h else dy))
                append_pt(QPointF(px, py))
            if len(run) >= 2:
                _draw_crisp_polyline(painter, run, trace_col, 1.45, dpr)

    def _ensure_traces_pixmap(
        self,
        w: int,
        h: int,
        dpr: float,
        pane_rects: list[QRectF],
        pane_bounds_list: list[dict[str, tuple[float, float]]],
    ) -> QPixmap:
        t = self._theme
        win = self._window
        pw = max(1, int(round(w * dpr)))
        ph = max(1, int(round(h * dpr)))
        p0 = pane_rects[0]
        p_left = p0.left()
        p_w = p0.width()
        window_span = (win.t_end - win.t_start) if win is not None else 0.0
        has_gaps = bool(win.gaps) if win is not None else False
        bounds_sig = tuple(
            tuple((k, bmap[k]) for k in pk)
            for pk, bmap in zip(self._panes, pane_bounds_list)
        )
        layout_key = (
            w,
            h,
            round(dpr, 2),
            t.name,
            self._panes,
            self._y_mode,
            round(p_left, 2),
            round(p_w, 2),
            bounds_sig,
            tuple((k, self._units.get(k, "")) for p in self._panes for k in p),
            tuple((k, self._inactive.get(k, "")) for p in self._panes for k in p),
            tuple((k, self._colors[k].rgba() if k in self._colors else 0) for p in self._panes for k in p),
            round(window_span, 6),
            has_gaps,
        )

        pm = self._traces_pixmap
        if (
            pm is None
            or pm.width() != pw
            or pm.height() != ph
            or round(pm.devicePixelRatio(), 2) != round(dpr, 2)
        ):
            pm = QPixmap(pw, ph)
            pm.setDevicePixelRatio(dpr)
            self._traces_pixmap = pm
            self._traces_layout_key = None
            self._traces_t_end = None

        cyan_col = QColor(t.cyan)
        max_pts = max(32, min(640, int(p_w * 0.7)))

        # Incremental horizontal scroll-blit fast path during continuous streaming/playback.
        if (
            win is not None
            and window_span > 0.0
            and not has_gaps
            and self._traces_layout_key == layout_key
            and self._traces_t_end is not None
            and win.t_end >= self._traces_t_end - 1e-9
        ):
            pixel_dt = window_span / max(1.0, p_w * dpr)
            shift_phys = int(math.floor((win.t_end - self._traces_t_end) / pixel_dt))
            max_shift = max(4, int(p_w * dpr * 0.25))
            if shift_phys == 0:
                return pm
            if 1 <= shift_phys <= max_shift:
                clip_x_phys = max(0, int(math.floor(p_left * dpr)))
                clip_r_phys = min(pw, int(math.ceil((p_left + p_w) * dpr)))
                clip_w_phys = max(1, clip_r_phys - clip_x_phys)
                pm.scroll(-shift_phys, 0, QRect(clip_x_phys, 0, clip_w_phys, ph))

                new_t_end = self._traces_t_end + shift_phys * pixel_dt
                new_t_start = new_t_end - window_span
                bin_px = p_w / max(1.0, max_pts * 0.5)
                dirty_w = min(p_w, max(shift_phys / dpr, bin_px) + 3.0)
                dirty_left = max(p_left, math.floor((p_left + p_w - dirty_w) * dpr) / dpr)
                dirty_t_start = new_t_start + ((dirty_left - p_left) / p_w) * window_span
                inv_dt = p_w / window_span

                painter = QPainter(pm)
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
                painter.fillRect(QRectF(dirty_left, 0.0, p_left + p_w - dirty_left + 1.0, float(h)), Qt.GlobalColor.transparent)
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                for pane_keys, plot_rect, bounds_by_key in zip(self._panes, pane_rects, pane_bounds_list):
                    painter.save()
                    painter.setClipRect(QRectF(dirty_left, plot_rect.top(), p_left + p_w - dirty_left, plot_rect.height()))
                    self._draw_pane_traces(
                        painter,
                        pane_keys,
                        plot_rect,
                        bounds_by_key,
                        win,
                        max_pts,
                        new_t_start,
                        inv_dt,
                        cyan_col,
                        dpr,
                        dirty_t_start=dirty_t_start,
                    )
                    painter.restore()
                painter.end()
                self._traces_t_end = new_t_end
                return pm

        # Full redraw using multi-pass cosmetic antialiased polylines (crisp Retina quality without QStroker blowup).
        pm.fill(Qt.GlobalColor.transparent)
        if win is not None and window_span > 0.0:
            painter = QPainter(pm)
            if has_gaps:
                gap_col = QColor(t.amber)
                gap_col.setAlpha(36)
                for plot_rect in pane_rects:
                    p_top = plot_rect.top()
                    p_h = plot_rect.height()
                    for g0, g1 in win.gaps:
                        gx0 = self._time_to_x(g0, plot_rect)
                        gx1 = self._time_to_x(g1, plot_rect)
                        if gx1 > gx0:
                            painter.fillRect(QRectF(gx0, p_top, gx1 - gx0, p_h), gap_col)
            inv_dt = p_w / window_span
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            for pane_keys, plot_rect, bounds_by_key in zip(self._panes, pane_rects, pane_bounds_list):
                painter.save()
                painter.setClipRect(plot_rect)
                self._draw_pane_traces(
                    painter,
                    pane_keys,
                    plot_rect,
                    bounds_by_key,
                    win,
                    max_pts,
                    win.t_start,
                    inv_dt,
                    cyan_col,
                    dpr,
                )
                painter.restore()
            painter.end()

        self._traces_layout_key = layout_key
        self._traces_t_end = win.t_end if win is not None else None
        return pm

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        t = self._theme
        w, h = self.width(), self.height()
        if not self._panes or w <= 24 or h <= 24:
            self._pane_rects = []
            self._legend_hits = []
            painter.fillRect(event.rect(), QColor(t.cell))
            painter.setPen(QColor(t.muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Drop channels here to plot")
            painter.end()
            return

        dpr = max(1.0, float(self.devicePixelRatioF()))
        (
            pane_rects,
            pane_bounds_list,
            left_pad,
            right_pad,
            font_axis,
            axis_fm,
            legend_h,
            pane_total_h,
            pane_gap,
        ) = self._compute_layout(w, h)

        bg_pm = self._ensure_bg_pixmap(
            w, h, dpr, pane_rects, pane_bounds_list, left_pad, right_pad,
            font_axis, axis_fm, legend_h, pane_total_h, pane_gap,
        )
        traces_pm = self._ensure_traces_pixmap(w, h, dpr, pane_rects, pane_bounds_list)
        dirty = event.rect().intersected(self.rect())
        if dirty == self.rect() or dirty.isEmpty():
            painter.drawPixmap(0, 0, bg_pm)
            painter.drawPixmap(0, 0, traces_pm)
        else:
            src_dirty = QRect(
                int(round(dirty.x() * dpr)),
                int(round(dirty.y() * dpr)),
                int(round(dirty.width() * dpr)),
                int(round(dirty.height() * dpr)),
            )
            painter.drawPixmap(dirty, bg_pm, src_dirty)
            painter.drawPixmap(dirty, traces_pm, src_dirty)

        # Lightweight live legend readouts (drawn on top so changing numbers never dirty traces).
        leg_px = scaled_px(11)
        font_leg = _mono_font(leg_px, bold=False)
        font_leg_val = _mono_font(leg_px, bold=True)
        leg_fm = _mono_fm(leg_px, bold=False)
        leg_val_fm = _mono_fm(leg_px, bold=True)
        amber_col = QColor(t.amber)
        cyan_col = QColor(t.cyan)
        axis_col = QColor(t.wb_axis)
        self._legend_hits = []

        for p_idx, (pane_keys, plot_rect) in enumerate(zip(self._panes, pane_rects)):
            top_y = 2.0 + p_idx * (pane_total_h + pane_gap)
            pane_units = list(dict.fromkeys(self._units.get(k, "") for k in pane_keys if self._units.get(k, "")))
            unit_tag = " / ".join(pane_units[:2])
            unit_reserve = (axis_fm.horizontalAdvance(unit_tag) + 10.0) if unit_tag else 0.0
            lx = left_pad
            max_lx = plot_rect.right() - unit_reserve - 4.0
            for key in pane_keys:
                col = self._colors.get(key, cyan_col)
                lbl = self._labels.get(key, key)
                is_inact = key in self._inactive
                val_str = f"N/A ({self._inactive[key]})" if is_inact else self._latest.get(key, "")
                lw = leg_fm.horizontalAdvance(lbl)
                vw = leg_val_fm.horizontalAdvance(val_str) if val_str else 0
                item_w = 18.0 + lw + (5.0 + vw if val_str else 0.0)
                hit_rect = QRectF(lx, top_y + 1.0, item_w, legend_h - 2.0)
                if lx > left_pad and hit_rect.right() > max_lx:
                    break
                painter.setPen(QPen(col, 2.0))
                cy = top_y + legend_h * 0.5
                painter.drawLine(QPointF(lx, cy), QPointF(lx + 14.0, cy))
                painter.setFont(font_leg)
                painter.setPen(amber_col if is_inact else col)
                painter.drawText(
                    QRectF(lx + 18.0, top_y, lw + 4.0, legend_h),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    lbl,
                )
                if val_str:
                    painter.setFont(font_leg_val)
                    painter.setPen(amber_col if is_inact else col)
                    painter.drawText(
                        QRectF(lx + 18.0 + lw + 5.0, top_y, vw + 4.0, legend_h),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        val_str,
                    )
                self._legend_hits.append((hit_rect, key))
                lx += item_w + 14.0

        win = self._window
        if win is None:
            painter.end()
            return

        # Replay loop [IN..OUT] highlight region and manual markers (drawn over traces).
        has_loop = self._replay_active and (self._loop_in is not None or self._loop_out is not None)
        if has_loop or self._markers:
            mk_pen = QPen(QColor(t.green), 1.1, Qt.PenStyle.DashLine) if self._markers else None
            for p_idx, plot_rect in enumerate(pane_rects):
                p_left = plot_rect.left()
                p_right = plot_rect.right()
                p_top = plot_rect.top()
                p_bottom = plot_rect.bottom()
                p_h = plot_rect.height()
                if has_loop:
                    l_in = win.t_start if self._loop_in is None else self._loop_in
                    l_out = win.t_end if self._loop_out is None else self._loop_out
                    if l_out > win.t_start and l_in < win.t_end:
                        lx0 = self._time_to_x(max(l_in, win.t_start), plot_rect)
                        lx1 = self._time_to_x(min(l_out, win.t_end), plot_rect)
                        if lx1 > lx0:
                            loop_fill = QColor(t.cyan if self._loop_enabled else t.muted)
                            loop_fill.setAlpha(28 if self._loop_enabled else 14)
                            painter.fillRect(QRectF(lx0, p_top, lx1 - lx0, p_h), loop_fill)
                        loop_pen = QPen(QColor(t.cyan if self._loop_enabled else t.muted), 1.2)
                        painter.setPen(loop_pen)
                        if self._loop_in is not None and win.t_start <= self._loop_in <= win.t_end:
                            ix = self._time_to_x(self._loop_in, plot_rect)
                            painter.drawLine(QPointF(ix, p_top), QPointF(ix, p_bottom))
                            if p_idx == 0:
                                painter.setFont(font_axis)
                                painter.drawText(
                                    QRectF(ix + 3.0, p_top + 1.0, 24.0, 12.0),
                                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                                    "IN",
                                )
                        if self._loop_out is not None and win.t_start <= self._loop_out <= win.t_end:
                            ox = self._time_to_x(self._loop_out, plot_rect)
                            painter.drawLine(QPointF(ox, p_top), QPointF(ox, p_bottom))
                            if p_idx == 0:
                                painter.setFont(font_axis)
                                painter.drawText(
                                    QRectF(max(p_left, ox - 28.0), p_top + 1.0, 25.0, 12.0),
                                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                    "OUT",
                                )
                if self._markers and mk_pen is not None:
                    last_tag_right = -1e9
                    for mk in self._markers:
                        if not (win.t_start <= mk.time <= win.t_end):
                            continue
                        mx = self._time_to_x(mk.time, plot_rect)
                        painter.setPen(mk_pen)
                        painter.drawLine(QPointF(mx, p_top), QPointF(mx, p_bottom))
                        if p_idx == 0 and mk.label:
                            painter.setFont(font_axis)
                            short_lbl = mk.label if len(mk.label) <= 24 else (mk.label[:23] + "\u2026")
                            tw = float(axis_fm.horizontalAdvance(short_lbl)) + 8.0
                            tx = min(p_right - tw - 2.0, mx + 3.0)
                            if tx >= last_tag_right + 4.0 and tx >= p_left:
                                tag_rect = QRectF(tx, p_top + 2.0, tw, 13.0)
                                tag_bg = QColor(t.cell)
                                tag_bg.setAlpha(220)
                                painter.setBrush(tag_bg)
                                painter.setPen(QPen(QColor(t.green), 0.9))
                                painter.drawRoundedRect(tag_rect, 2.0, 2.0)
                                painter.setPen(QColor(t.green))
                                painter.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, short_lbl)
                                last_tag_right = tag_rect.right()
                    painter.setBrush(Qt.BrushStyle.NoBrush)

        # Bottom time axis labels.
        if pane_rects:
            last_rect = pane_rects[-1]
            painter.setFont(font_axis)
            painter.setPen(axis_col)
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

        if self._replay_active and self._replay_pos is not None:
            replay_pen = QPen(QColor(t.soft), 1.1, Qt.PenStyle.DashLine)
            painter.setPen(replay_pen)
            for plot_rect in self._pane_rects:
                rx = self._time_to_x(self._replay_pos, plot_rect)
                painter.drawLine(QPointF(rx, plot_rect.top()), QPointF(rx, plot_rect.bottom()))

        if self._hover_pos is None:
            painter.end()
            return

        hover_time: float | None = None
        hover_x: float | None = None
        hover_idx: int | None = None
        hover_pane_idx: int | None = None
        hover_y: float | None = None
        hx = self._hover_pos.x()
        hy = self._hover_pos.y()
        for p_idx, plot_rect in enumerate(self._pane_rects):
            if plot_rect.left() <= hx <= plot_rect.right():
                if hover_time is None:
                    hover_x = hx
                    hover_time = self._x_to_time(hx, plot_rect)
                    if win.times:
                        idx = bisect_left(win.times, hover_time)
                        if idx >= len(win.times):
                            idx = len(win.times) - 1
                        elif idx > 0 and abs(win.times[idx - 1] - hover_time) < abs(win.times[idx] - hover_time):
                            idx -= 1
                        hover_idx = idx
                if plot_rect.top() <= hy <= plot_rect.bottom():
                    hover_pane_idx = p_idx
                    hover_y = hy

        if hover_x is not None:
            font_axis = _mono_font(10, bold=False)
            cross_pen = QPen(QColor(t.cyan), 1.0, Qt.PenStyle.DashLine)
            left_pad = self._left_pad
            for p_idx, (pane_keys, plot_rect) in enumerate(zip(self._panes, self._pane_rects)):
                bounds_by_key = self._pane_bounds_list[p_idx]
                snap_x = (
                    self._time_to_x(win.times[hover_idx], plot_rect)
                    if (hover_idx is not None and win.times)
                    else hover_x
                )
                painter.setPen(cross_pen)
                painter.drawLine(QPointF(snap_x, plot_rect.top()), QPointF(snap_x, plot_rect.bottom()))

                if hover_pane_idx == p_idx and hover_y is not None:
                    painter.drawLine(QPointF(plot_rect.left(), hover_y), QPointF(plot_rect.right(), hover_y))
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

                if hover_idx is not None:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    for key in pane_keys:
                        if key in self._inactive:
                            continue
                        vals = win.series.get(key, ())
                        if hover_idx >= len(vals):
                            continue
                        sval = vals[hover_idx]
                        if sval is None or sval != sval:
                            continue
                        lo, hi = bounds_by_key[key]
                        span = hi - lo if hi > lo else 1.0
                        sy = plot_rect.bottom() - ((sval - lo) / span) * plot_rect.height()
                        sy = max(plot_rect.top(), min(plot_rect.bottom(), sy))
                        col = self._colors.get(key, QColor(t.cyan))
                        painter.setBrush(QColor(t.cell))
                        painter.setPen(QPen(col, 1.8))
                        painter.drawEllipse(QPointF(snap_x, sy), 3.6, 3.6)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

            if hover_idx is not None and win.times:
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
                vtext = "--" if (val is None or val != val) else (f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}")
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
        player = ctx.controller.player
        replay_pos = player.position if player is not None else None
        replay_playing = bool(player is not None and player.playing)
        unit_sig = (
            ctx.controller.settings.unit_system,
            tuple(sorted(ctx.controller.settings.channel_units.items())),
        )
        win_key = (all_keys, window_s, hist_ver, replay_pos, ctx.replay_active, unit_sig)
        if hist_ver is None or win_key != self._last_win_key or self._cached_window is None:
            # Avoid pre-decimation stride aliasing in SeriesStore; let the canvas run one
            # world-time-anchored min/max decimation pass. Cap only huge multi-hour windows.
            self._cached_window = ctx.controller.series_window(
                all_keys, window_seconds=window_s, max_points=4000
            )
            self._last_win_key = win_key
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
                display_threshold_value(ctx.controller, key, num)
                for rule in alerts
                if rule.channel in ("*", key) and (num := parse_numeric(rule.value)) is not None
            )

        y_mode = str(self.spec.options.get("yMode", self.spec.options.get("y_mode", "auto")))
        replay_pos = player.position if player is not None else None
        loop_in = player.loop_in if player is not None else None
        loop_out = player.loop_out if player is not None else None
        loop_enabled = bool(player is not None and player.loop)
        all_events = ctx.controller.events()
        ev_cache_key = (id(all_events), len(all_events))
        if ev_cache_key != getattr(self, "_manual_markers_key", None):
            self._manual_markers_key = ev_cache_key
            self._manual_markers_cache = tuple(ev for ev in all_events if ev.is_manual)
        manual_markers = self._manual_markers_cache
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
            loop_in=loop_in,
            loop_out=loop_out,
            loop_enabled=loop_enabled,
            markers=manual_markers,
        )
