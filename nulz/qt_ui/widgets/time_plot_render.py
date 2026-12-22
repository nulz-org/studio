"""Pure QPainter rendering helpers, math utilities, and overlays for TimePlotWidgetCard."""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPolygonF

from nulz.qt_ui.theme import (
    MONO_FONT_FAMILIES,
    ThemeTokens,
    scaled_px,
)
from nulz.qt_ui.theme import (
    format_axis_value as _fmt_axis_val,
)

if TYPE_CHECKING:
    from nulz.events import EventRecord, SeriesWindow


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
    total = max(0, round(sec))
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
    base = 10.0**exp
    scaled = raw_step / base
    for mult in (1.0, 2.0, 2.5, 5.0, 10.0):
        if scaled <= mult + 1e-12:
            return mult * base
    return 10.0 * base


def _min_span_for_units(units: tuple[str, ...], center: float) -> float:
    """Return a sensible minimum Y-axis span so idle noise does not over-zoom."""
    joined = " ".join(u.lower() for u in units if u)
    for tokens, span in (
        (("rpm",), 100.0),
        (("afr",), 0.5),
        (("lambda",), 0.05),
        (("km/h", "kph", "mph"), 10.0),
        (("kpa",), 10.0),
        (("%",), 5.0),
        (("deg", "°c", "°"), 4.0),
        (("ms",), 1.0),
    ):
        if any(tok in joined for tok in tokens):
            return span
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
    snapped_lo = round(math.floor(lo_p / step) * step, 9)
    snapped_hi = round(math.ceil(hi_p / step) * step, 9)
    if snapped_hi <= snapped_lo:
        snapped_hi = round(snapped_lo + step, 9)
    snapped_lo = 0.0 if snapped_lo == 0.0 else snapped_lo
    snapped_hi = 0.0 if snapped_hi == 0.0 else snapped_hi
    return (snapped_lo, snapped_hi)


def time_to_x(win: SeriesWindow | None, t_val: float, rect: QRectF) -> float:
    if win is None or win.t_end <= win.t_start:
        return rect.left()
    frac = (t_val - win.t_start) / (win.t_end - win.t_start)
    return rect.left() + max(0.0, min(1.0, frac)) * rect.width()


def x_to_time(win: SeriesWindow | None, x: float, rect: QRectF) -> float:
    if win is None or rect.width() <= 0.0:
        return 0.0
    frac = max(0.0, min(1.0, (x - rect.left()) / rect.width()))
    return win.t_start + frac * (win.t_end - win.t_start)


@dataclass(frozen=True)
class _PlotLayout:
    pane_rects: list[QRectF]
    pane_bounds_list: list[dict[str, tuple[float, float]]]
    left_pad: float
    right_pad: float
    font_axis: QFont
    axis_fm: QFontMetrics
    legend_h: float
    pane_total_h: float
    pane_gap: float


@dataclass(frozen=True)
class _PlotRenderState:
    theme: ThemeTokens
    window: SeriesWindow | None
    panes: tuple[tuple[str, ...], ...]
    colors: dict[str, QColor]
    labels: dict[str, str]
    units: dict[str, str]
    digits: dict[str, int]
    latest: dict[str, str]
    inactive: dict[str, str]
    thresholds: dict[str, tuple[float, ...]]
    y_mode: str
    replay_active: bool
    replay_pos: float | None
    loop_in: float | None
    loop_out: float | None
    loop_enabled: bool
    markers: tuple[EventRecord, ...]


def _paint_pane_y_ticks(
    painter: QPainter,
    layout: _PlotLayout,
    state: _PlotRenderState,
    p_idx: int,
) -> None:
    pane_keys = state.panes[p_idx]
    plot_rect = layout.pane_rects[p_idx]
    bounds_by_key = layout.pane_bounds_list[p_idx]
    p_top = plot_rect.top()
    p_bottom = plot_rect.bottom()
    p_right = plot_rect.right()
    compact_y = plot_rect.height() < 42.0

    painter.setFont(layout.font_axis)
    painter.setPen(QColor(state.theme.wb_axis))
    if state.y_mode == "normalized":
        ticks_norm = (
            (("100%", p_top), ("0%", p_bottom))
            if compact_y
            else (("100%", p_top), ("50%", plot_rect.center().y()), ("0%", p_bottom))
        )
        for txt, ypos in ticks_norm:
            painter.drawText(
                QRectF(2, ypos - 6, layout.left_pad - 8, 12),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                txt,
            )
        return

    l_lo, l_hi = bounds_by_key[pane_keys[0]]
    l_span = l_hi - l_lo
    l_mid = (l_lo + l_hi) * 0.5
    l_ticks = (
        ((l_hi, p_top), (l_lo, p_bottom))
        if compact_y
        else ((l_hi, p_top), (l_mid, plot_rect.center().y()), (l_lo, p_bottom))
    )
    for val, ypos in l_ticks:
        painter.drawText(
            QRectF(2, ypos - 6, layout.left_pad - 8, 12),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            _fmt_axis_val(val, l_span),
        )
    if state.y_mode == "dual" and len(pane_keys) >= 2:
        r_lo, r_hi = bounds_by_key[pane_keys[1]]
        r_span = r_hi - r_lo
        r_mid = (r_lo + r_hi) * 0.5
        r_ticks = (
            ((r_hi, p_top), (r_lo, p_bottom))
            if compact_y
            else ((r_hi, p_top), (r_mid, plot_rect.center().y()), (r_lo, p_bottom))
        )
        for val, ypos in r_ticks:
            painter.drawText(
                QRectF(p_right + 5, ypos - 6, layout.right_pad - 6, 12),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                _fmt_axis_val(val, r_span),
            )


def paint_background_layer(
    painter: QPainter,
    layout: _PlotLayout,
    state: _PlotRenderState,
) -> None:
    t = state.theme
    rule_pen = QPen(QColor(t.plot_rule), 0.9)
    red_dash_pen = QPen(QColor(t.red), 1.1, Qt.PenStyle.DashLine)
    axis_col = QColor(t.wb_axis)

    for p_idx, (pane_keys, plot_rect) in enumerate(
        zip(state.panes, layout.pane_rects, strict=True)
    ):
        top_y = 2.0 + p_idx * (layout.pane_total_h + layout.pane_gap)
        pane_units = list(
            dict.fromkeys(state.units.get(k, "") for k in pane_keys if state.units.get(k, ""))
        )
        unit_tag = " / ".join(pane_units[:2])
        if unit_tag:
            painter.setFont(layout.font_axis)
            uw = layout.axis_fm.horizontalAdvance(unit_tag)
            painter.setPen(axis_col)
            painter.drawText(
                QRectF(plot_rect.right() - uw - 2.0, top_y, uw + 2.0, layout.legend_h),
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

        _paint_pane_y_ticks(painter, layout, state, p_idx)

        bounds_by_key = layout.pane_bounds_list[p_idx]
        for key in pane_keys:
            if key in state.inactive:
                continue
            lo, hi = bounds_by_key[key]
            span = hi - lo if hi > lo else 1.0
            inv_span = p_h / span
            for th in state.thresholds.get(key, ()):
                if lo <= th <= hi:
                    ty = p_bottom - (th - lo) * inv_span
                    painter.setPen(red_dash_pen)
                    painter.drawLine(QPointF(p_left, ty), QPointF(p_left + p_w, ty))


def paint_legend_layer(
    painter: QPainter,
    layout: _PlotLayout,
    state: _PlotRenderState,
) -> list[tuple[QRectF, str]]:
    t = state.theme
    leg_px = scaled_px(11)
    font_leg = _mono_font(leg_px, bold=False)
    font_leg_val = _mono_font(leg_px, bold=True)
    leg_fm = _mono_fm(leg_px, bold=False)
    leg_val_fm = _mono_fm(leg_px, bold=True)
    amber_col = QColor(t.amber)
    cyan_col = QColor(t.cyan)
    legend_hits: list[tuple[QRectF, str]] = []

    for p_idx, (pane_keys, plot_rect) in enumerate(
        zip(state.panes, layout.pane_rects, strict=True)
    ):
        top_y = 2.0 + p_idx * (layout.pane_total_h + layout.pane_gap)
        pane_units = list(
            dict.fromkeys(state.units.get(k, "") for k in pane_keys if state.units.get(k, ""))
        )
        unit_tag = " / ".join(pane_units[:2])
        unit_reserve = (layout.axis_fm.horizontalAdvance(unit_tag) + 10.0) if unit_tag else 0.0
        lx = layout.left_pad
        max_lx = plot_rect.right() - unit_reserve - 4.0
        for key in pane_keys:
            col = state.colors.get(key, cyan_col)
            lbl = state.labels.get(key, key)
            is_inact = key in state.inactive
            val_str = f"N/A ({state.inactive[key]})" if is_inact else state.latest.get(key, "")
            lw = leg_fm.horizontalAdvance(lbl)
            vw = leg_val_fm.horizontalAdvance(val_str) if val_str else 0
            item_w = 18.0 + lw + (5.0 + vw if val_str else 0.0)
            hit_rect = QRectF(lx, top_y + 1.0, item_w, layout.legend_h - 2.0)
            if lx > layout.left_pad and hit_rect.right() > max_lx:
                break
            painter.setPen(QPen(col, 2.0))
            cy = top_y + layout.legend_h * 0.5
            painter.drawLine(QPointF(lx, cy), QPointF(lx + 14.0, cy))
            painter.setFont(font_leg)
            painter.setPen(amber_col if is_inact else col)
            painter.drawText(
                QRectF(lx + 18.0, top_y, lw + 4.0, layout.legend_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                lbl,
            )
            if val_str:
                painter.setFont(font_leg_val)
                painter.setPen(amber_col if is_inact else col)
                painter.drawText(
                    QRectF(lx + 18.0 + lw + 5.0, top_y, vw + 4.0, layout.legend_h),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    val_str,
                )
            legend_hits.append((hit_rect, key))
            lx += item_w + 14.0
    return legend_hits


def _paint_loop_region(
    painter: QPainter,
    plot_rect: QRectF,
    p_idx: int,
    layout: _PlotLayout,
    state: _PlotRenderState,
) -> None:
    win = state.window
    if win is None:
        return
    t = state.theme
    l_in = win.t_start if state.loop_in is None else state.loop_in
    l_out = win.t_end if state.loop_out is None else state.loop_out
    if l_out <= win.t_start or l_in >= win.t_end:
        return
    p_left = plot_rect.left()
    p_top = plot_rect.top()
    p_bottom = plot_rect.bottom()
    lx0 = time_to_x(win, max(l_in, win.t_start), plot_rect)
    lx1 = time_to_x(win, min(l_out, win.t_end), plot_rect)
    if lx1 > lx0:
        loop_fill = QColor(t.cyan if state.loop_enabled else t.muted)
        loop_fill.setAlpha(28 if state.loop_enabled else 14)
        painter.fillRect(QRectF(lx0, p_top, lx1 - lx0, plot_rect.height()), loop_fill)
    painter.setPen(QPen(QColor(t.cyan if state.loop_enabled else t.muted), 1.2))
    if state.loop_in is not None and win.t_start <= state.loop_in <= win.t_end:
        ix = time_to_x(win, state.loop_in, plot_rect)
        painter.drawLine(QPointF(ix, p_top), QPointF(ix, p_bottom))
        if p_idx == 0:
            painter.setFont(layout.font_axis)
            painter.drawText(
                QRectF(ix + 3.0, p_top + 1.0, 24.0, 12.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                "IN",
            )
    if state.loop_out is not None and win.t_start <= state.loop_out <= win.t_end:
        ox = time_to_x(win, state.loop_out, plot_rect)
        painter.drawLine(QPointF(ox, p_top), QPointF(ox, p_bottom))
        if p_idx == 0:
            painter.setFont(layout.font_axis)
            painter.drawText(
                QRectF(max(p_left, ox - 28.0), p_top + 1.0, 25.0, 12.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                "OUT",
            )


def _paint_markers_in_pane(
    painter: QPainter,
    plot_rect: QRectF,
    p_idx: int,
    layout: _PlotLayout,
    state: _PlotRenderState,
) -> None:
    win = state.window
    if win is None or not state.markers:
        return
    t = state.theme
    mk_pen = QPen(QColor(t.green), 1.1, Qt.PenStyle.DashLine)
    p_left = plot_rect.left()
    p_right = plot_rect.right()
    p_top = plot_rect.top()
    p_bottom = plot_rect.bottom()
    last_tag_right = -1e9
    for mk in state.markers:
        if not (win.t_start <= mk.time <= win.t_end):
            continue
        mx = time_to_x(win, mk.time, plot_rect)
        painter.setPen(mk_pen)
        painter.drawLine(QPointF(mx, p_top), QPointF(mx, p_bottom))
        if p_idx == 0 and mk.label:
            painter.setFont(layout.font_axis)
            short_lbl = mk.label if len(mk.label) <= 24 else (mk.label[:23] + "\u2026")
            tw = float(layout.axis_fm.horizontalAdvance(short_lbl)) + 8.0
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


def _paint_bottom_time_axis(
    painter: QPainter,
    layout: _PlotLayout,
    state: _PlotRenderState,
    win: SeriesWindow,
) -> None:
    if not layout.pane_rects:
        return
    last_rect = layout.pane_rects[-1]
    painter.setFont(layout.font_axis)
    painter.setPen(QColor(state.theme.wb_axis))
    ticks = 5 if last_rect.width() >= 280 else 3
    for i in range(ticks):
        frac = i / max(1, ticks - 1)
        ts = win.t_start + frac * (win.t_end - win.t_start)
        tx = last_rect.left() + frac * last_rect.width()
        if i == 0:
            rect = QRectF(tx, last_rect.bottom() + 2, 54, 14)
            align = Qt.AlignmentFlag.AlignLeft
        elif i == ticks - 1:
            rect = QRectF(tx - 54, last_rect.bottom() + 2, 54, 14)
            align = Qt.AlignmentFlag.AlignRight
        else:
            rect = QRectF(tx - 27, last_rect.bottom() + 2, 54, 14)
            align = Qt.AlignmentFlag.AlignCenter
        painter.drawText(rect, align, _fmt_mmss(ts))


def paint_replay_and_time_axis(
    painter: QPainter,
    layout: _PlotLayout,
    state: _PlotRenderState,
) -> None:
    win = state.window
    if win is None:
        return
    has_loop = state.replay_active and (state.loop_in is not None or state.loop_out is not None)
    if has_loop or state.markers:
        for p_idx, plot_rect in enumerate(layout.pane_rects):
            if has_loop:
                _paint_loop_region(painter, plot_rect, p_idx, layout, state)
            if state.markers:
                _paint_markers_in_pane(painter, plot_rect, p_idx, layout, state)

    _paint_bottom_time_axis(painter, layout, state, win)

    if state.replay_active and state.replay_pos is not None:
        painter.setPen(QPen(QColor(state.theme.soft), 1.1, Qt.PenStyle.DashLine))
        for plot_rect in layout.pane_rects:
            rx = time_to_x(win, state.replay_pos, plot_rect)
            painter.drawLine(QPointF(rx, plot_rect.top()), QPointF(rx, plot_rect.bottom()))


def _resolve_hover_sample(
    layout: _PlotLayout,
    win: SeriesWindow,
    hover_pos: QPointF,
) -> tuple[float | None, int | None, int | None, float | None]:
    hover_time: float | None = None
    hover_x: float | None = None
    hover_idx: int | None = None
    hover_pane_idx: int | None = None
    hover_y: float | None = None
    hx = hover_pos.x()
    hy = hover_pos.y()
    for p_idx, plot_rect in enumerate(layout.pane_rects):
        if plot_rect.left() <= hx <= plot_rect.right():
            if hover_time is None:
                hover_x = hx
                hover_time = x_to_time(win, hx, plot_rect)
                if win.times:
                    idx = bisect_left(win.times, hover_time)
                    if idx >= len(win.times):
                        idx = len(win.times) - 1
                    elif idx > 0 and abs(win.times[idx - 1] - hover_time) < abs(
                        win.times[idx] - hover_time
                    ):
                        idx -= 1
                    hover_idx = idx
            if plot_rect.top() <= hy <= plot_rect.bottom():
                hover_pane_idx = p_idx
                hover_y = hy
    return hover_x, hover_idx, hover_pane_idx, hover_y


def _collect_tooltip_rows(
    state: _PlotRenderState, win: SeriesWindow, idx: int
) -> list[tuple[QColor, str, str, str]]:
    t = state.theme
    rows: list[tuple[QColor, str, str, str]] = []
    for pane_keys in state.panes:
        for key in pane_keys:
            lbl = state.labels.get(key, key).upper()
            col = state.colors.get(key, QColor(t.text))
            if key in state.inactive:
                rows.append((QColor(t.amber), lbl, "N/A", ""))
                continue
            vals = win.series.get(key, ())
            val = vals[idx] if idx < len(vals) else None
            digits = state.digits.get(key, 2)
            unit = state.units.get(key, "")
            vtext = (
                "--"
                if (val is None or math.isnan(val))
                else (f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}")
            )
            rows.append((col, lbl, vtext, unit if vtext != "--" else ""))
    return rows


def _paint_tooltip_rows(
    painter: QPainter,
    box: QRectF,
    sep_y: float,
    rows: list[tuple[QColor, str, str, str]],
    theme: ThemeTokens,
) -> None:
    f_lbl = _mono_font(10, bold=False)
    f_val = _mono_font(11, bold=True)
    f_unit = _mono_font(9, bold=False)
    pad_x = 10.0
    row_h = 16.0
    for i, (col, lbl, vtext, unit) in enumerate(rows):
        ry = sep_y + 4.0 + i * row_h
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(box.left() + pad_x + 3.0, ry + row_h * 0.5), 3.0, 3.0)
        cx = box.left() + pad_x + 12.0
        painter.setFont(f_lbl)
        painter.setPen(QColor(theme.soft))
        lw = painter.fontMetrics().horizontalAdvance(lbl)
        painter.drawText(
            QRectF(cx, ry, lw + 4.0, row_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            lbl,
        )
        cx += lw + 8.0
        painter.setFont(f_val)
        painter.setPen(col)
        vw = painter.fontMetrics().horizontalAdvance(vtext)
        painter.drawText(
            QRectF(cx, ry, vw + 4.0, row_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            vtext,
        )
        if unit:
            cx += vw + 4.0
            painter.setFont(f_unit)
            painter.setPen(QColor(theme.muted))
            painter.drawText(
                QRectF(cx, ry, box.right() - cx - pad_x + 4.0, row_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                unit,
            )


def paint_hover_tooltip(
    painter: QPainter,
    state: _PlotRenderState,
    hover_pos: tuple[float, float | None],
    idx: int,
    canvas_size: tuple[int, int],
) -> None:
    win = state.window
    if win is None:
        return
    hover_x, hover_y = hover_pos
    canvas_w, canvas_h = canvas_size
    t = state.theme
    time_str = _fmt_mmss_cs(win.times[idx])
    rows = _collect_tooltip_rows(state, win, idx)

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
        max_w = max(max_w, 14.0 + lw + 8.0 + vw + (4.0 + uw if uw else 0.0))

    pad_x, row_h, header_h = 10.0, 16.0, 20.0
    box_w = max_w + 2.0 * pad_x
    box_h = header_h + 4.0 + len(rows) * row_h + 6.0
    tx = hover_x + 12.0
    if tx + box_w > canvas_w - 8.0:
        tx = max(8.0, hover_x - box_w - 12.0)
    ty = max(
        22.0,
        min(canvas_h - box_h - 20.0, (hover_y - box_h * 0.5) if hover_y is not None else 22.0),
    )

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
    _paint_tooltip_rows(painter, box, sep_y, rows, t)


def _paint_hover_dots(
    painter: QPainter,
    pane_keys: tuple[str, ...],
    plot_rect: QRectF,
    bounds_by_key: dict[str, tuple[float, float]],
    hover_info: tuple[_PlotRenderState, SeriesWindow, int, float],
) -> None:
    state, win, hover_idx, snap_x = hover_info
    t = state.theme
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
    for key in pane_keys:
        if key in state.inactive:
            continue
        vals = win.series.get(key, ())
        if hover_idx >= len(vals):
            continue
        sval = vals[hover_idx]
        if sval is None or math.isnan(sval):
            continue
        lo, hi = bounds_by_key[key]
        span = hi - lo if hi > lo else 1.0
        sy = plot_rect.bottom() - ((sval - lo) / span) * plot_rect.height()
        sy = max(plot_rect.top(), min(plot_rect.bottom(), sy))
        col = state.colors.get(key, QColor(t.cyan))
        painter.setBrush(QColor(t.cell))
        painter.setPen(QPen(col, 1.8))
        painter.drawEllipse(QPointF(snap_x, sy), 3.6, 3.6)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=False)


def paint_hover_overlay(
    painter: QPainter,
    layout: _PlotLayout,
    state: _PlotRenderState,
    hover_pos: QPointF,
    canvas_size: tuple[int, int],
) -> None:
    win = state.window
    if win is None:
        return
    hover_x, hover_idx, hover_pane_idx, hover_y = _resolve_hover_sample(layout, win, hover_pos)
    if hover_x is None:
        return
    t = state.theme
    font_axis = _mono_font(10, bold=False)
    cross_pen = QPen(QColor(t.cyan), 1.0, Qt.PenStyle.DashLine)
    for p_idx, (pane_keys, plot_rect) in enumerate(
        zip(state.panes, layout.pane_rects, strict=True)
    ):
        bounds_by_key = layout.pane_bounds_list[p_idx]
        snap_x = (
            time_to_x(win, win.times[hover_idx], plot_rect)
            if (hover_idx is not None and win.times)
            else hover_x
        )
        painter.setPen(cross_pen)
        painter.drawLine(QPointF(snap_x, plot_rect.top()), QPointF(snap_x, plot_rect.bottom()))

        if hover_pane_idx == p_idx and hover_y is not None:
            painter.drawLine(
                QPointF(plot_rect.left(), hover_y), QPointF(plot_rect.right(), hover_y)
            )
            frac_y = 1.0 - max(
                0.0, min(1.0, (hover_y - plot_rect.top()) / max(1.0, plot_rect.height()))
            )
            if state.y_mode == "normalized":
                pill_txt = f"{frac_y * 100.0:.0f}%"
            else:
                l_lo, l_hi = bounds_by_key[pane_keys[0]]
                pill_txt = _fmt_axis_val(l_lo + frac_y * (l_hi - l_lo), l_hi - l_lo)
            painter.setFont(font_axis)
            pw = max(28.0, float(painter.fontMetrics().horizontalAdvance(pill_txt)) + 8.0)
            pill_rect = QRectF(max(2.0, layout.left_pad - pw - 5.0), hover_y - 8.0, pw, 16.0)
            painter.setBrush(QColor(t.cell))
            painter.setPen(QPen(QColor(t.cyan), 1.2))
            painter.drawRoundedRect(pill_rect, 2.0, 2.0)
            painter.setPen(QColor(t.text))
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, pill_txt)

        if hover_idx is not None:
            _paint_hover_dots(
                painter, pane_keys, plot_rect, bounds_by_key, (state, win, hover_idx, snap_x)
            )

    if hover_idx is not None and win.times:
        paint_hover_tooltip(painter, state, (hover_x, hover_y), hover_idx, canvas_size)
