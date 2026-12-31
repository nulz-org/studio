"""Combined bars QPainter widget with scale header, Y-axis, threshold pill, and alert outlines."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from nulz.channels import (
    RANGE_ALERT_OPS,
    is_channel_alerted,
    numeric_alert_thresholds,
    parse_numeric,
)
from nulz.qt_ui.card_base import (
    base_metric_value,
    display_threshold_value,
)
from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    current_ui_scale,
    format_axis_value,
    scaled_px,
)
from nulz.qt_ui.widgets._common import as_controller, controller_monotonic
from nulz.units import normalize_unit_key

if TYPE_CHECKING:
    from nulz.workspace import WidgetSpec

_CH_NUM_RE = re.compile(r"\bch\s*(\d+)\b", re.IGNORECASE)

_PER_CHANNEL_MIN_SPAN_BY_UNIT: dict[str, float] = {
    "%": 10.0,
    "v": 1.0,
    "afr": 2.0,
    "lambda": 0.2,
    "g": 1.0,
    "kpa": 100.0,
    "kpag": 100.0,
    "psi": 15.0,
    "psig": 15.0,
    "bar": 1.0,
    "barg": 1.0,
    "mbar": 1000.0,
    "inhg": 30.0,
    "mmhg": 750.0,
    "deg": 10.0,
    "degca": 10.0,
    "degbtdc": 10.0,
    "deg/s": 30.0,
    "degc": 50.0,
    "degf": 100.0,
    "rpm": 1000.0,
    "km/h": 50.0,
    "mph": 50.0,
    "ms": 5.0,
    "g/s": 20.0,
    "lb/min": 5.0,
    "kg/h": 75.0,
    "nm": 50.0,
    "lb-ft": 40.0,
    "kw": 50.0,
    "hp": 50.0,
}
_PER_CHANNEL_DEFAULT_MIN_SPAN: float = 1.0
_PER_CHANNEL_HEADROOM: float = 1.15


@lru_cache(maxsize=32)
def _mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(8, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _short_bar_label(label: str) -> str:
    m = _CH_NUM_RE.search(label)
    if m:
        return f"CH {m.group(1)}"
    return label


@dataclass(frozen=True)
class _BarItem:
    key: str
    label: str
    unit: str
    digits: int
    value: float | None
    color: QColor
    inactive_page: str | None
    alert_thresholds: tuple[float, ...]
    alerted: bool


@dataclass(frozen=True)
class _BarsState:
    items: tuple[_BarItem, ...]
    orientation: str
    scale_mode: str
    fixed_min: float
    fixed_max: float
    threshold_badge: str = ""
    any_alerted: bool = False


@dataclass(frozen=True)
class _VerticalBarLayout:
    track: QRectF
    top_offset: float
    val_row_h: float
    lbl_row_h: float
    gap: float


@dataclass(frozen=True)
class _HorizontalRowLayout:
    y0: float
    row_h: float
    label_w: float
    bar_x: float
    bar_w: float
    val_w: float
    lbl_font: QFont


class _BarsCanvas(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, on=True)
        self._theme: ThemeTokens = DARK_THEME
        self._items: tuple[_BarItem, ...] = ()
        self._orientation: str = "vertical"
        self._scale_mode: str = "auto"  # "auto" | "fixed" | "per_channel"
        self._fixed_min: float = 0.0
        self._fixed_max: float = 100.0
        self._threshold_badge: str = ""
        self._any_alerted: bool = False
        self._seen: dict[str, tuple[float, float]] = {}
        self._seen_units: dict[str, str] = {}
        self._last_sig: tuple[object, ...] | None = None

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sig = None
        self.update()

    def set_state(self, state: _BarsState) -> None:
        norm_orient = (
            state.orientation if state.orientation in ("vertical", "horizontal") else "vertical"
        )
        norm_mode = (
            "per-channel"
            if state.scale_mode in ("per-channel", "per_channel")
            else (state.scale_mode if state.scale_mode in ("auto", "fixed") else "auto")
        )
        for item in state.items:
            if self._seen_units.get(item.key) != item.unit:
                self._seen_units[item.key] = item.unit
                self._seen.pop(item.key, None)
            if item.value is not None and math.isfinite(item.value):
                lo, hi = self._seen.get(item.key, (item.value, item.value))
                self._seen[item.key] = (min(lo, item.value), max(hi, item.value))
        sig: tuple[object, ...] = (
            state.items,
            norm_orient,
            norm_mode,
            state.fixed_min,
            state.fixed_max,
            state.threshold_badge,
            state.any_alerted,
            self._theme.name,
            round(current_ui_scale(), 2),
        )
        if sig == self._last_sig:
            return
        self._last_sig = sig
        self._items = state.items
        self._orientation = norm_orient
        self._scale_mode = norm_mode
        self._fixed_min = state.fixed_min
        self._fixed_max = state.fixed_max
        self._threshold_badge = state.threshold_badge
        self._any_alerted = state.any_alerted
        self.update()

    def _per_channel_bounds(self, item: _BarItem) -> tuple[float, float]:
        unit_key = normalize_unit_key(item.unit) or item.unit.strip().lower()
        min_span = _PER_CHANNEL_MIN_SPAN_BY_UNIT.get(
            unit_key,
            _PER_CHANNEL_DEFAULT_MIN_SPAN,
        )
        seen = self._seen.get(item.key)
        lo = seen[0] if seen is not None else 0.0
        hi = seen[1] if seen is not None else 0.0
        for th in item.alert_thresholds:
            lo = min(lo, th)
            hi = max(hi, th)
        if lo < 0.0:
            peak = max(abs(lo), abs(hi))
            bound = max(min_span, peak * _PER_CHANNEL_HEADROOM)
            return -bound, bound
        return 0.0, max(min_span, hi * _PER_CHANNEL_HEADROOM)

    def _bounds_for(self, item: _BarItem, shared: tuple[float, float]) -> tuple[float, float]:
        if self._scale_mode == "fixed":
            lo, hi = self._fixed_min, self._fixed_max
        elif self._scale_mode in ("per-channel", "per_channel"):
            lo, hi = self._per_channel_bounds(item)
        else:
            lo, hi = shared
        if hi <= lo:
            hi = lo + 1.0
        return lo, hi

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        t = self._theme
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(t.surface))
        if not self._items or w <= 8 or h <= 8:
            painter.end()
            return

        finite_vals = [
            it.value for it in self._items if it.value is not None and math.isfinite(it.value)
        ]
        shared_lo = min(0.0, *(finite_vals or [0.0]))
        shared_hi = max(0.0, *(finite_vals or [1.0]))
        for it in self._items:
            for th in it.alert_thresholds:
                shared_lo = min(shared_lo, th)
                shared_hi = max(shared_hi, th)
        if shared_hi <= shared_lo:
            shared_hi = shared_lo + 1.0
        shared = (shared_lo, shared_hi)

        # Prototype .bars-meta row: range tag on left, threshold badge pill on right.
        meta_h = 18.0
        self._paint_meta_row(painter, shared, meta_h)

        if self._orientation == "horizontal":
            self._paint_horizontal(painter, shared, top_offset=meta_h + 2.0)
        else:
            self._paint_vertical(painter, shared, top_offset=meta_h + 2.0)
        painter.end()

    def _format_scale_label(self, shared: tuple[float, float]) -> str:
        units = {it.unit.strip() for it in self._items}
        unit = next(iter(units)) if len(units) == 1 else ""
        u_suffix = f" {unit}" if unit else ""
        if self._scale_mode == "fixed":
            fspan = abs(self._fixed_max - self._fixed_min)
            return (
                f"{format_axis_value(self._fixed_min, fspan)}.."
                f"{format_axis_value(self._fixed_max, fspan)}{u_suffix}"
            )
        if self._scale_mode in ("per-channel", "per_channel"):
            return f"Per-ch{u_suffix}"
        sspan = abs(shared[1] - shared[0])
        return (
            f"{format_axis_value(shared[0], sspan)}.."
            f"{format_axis_value(shared[1], sspan)}{u_suffix}"
        )

    def _paint_meta_row(
        self, painter: QPainter, shared: tuple[float, float], meta_h: float
    ) -> None:
        t = self._theme
        w = self.width()
        scale_text = self._format_scale_label(shared)

        painter.setFont(_mono_font(scaled_px(10), bold=False))
        painter.setPen(QColor(t.muted))
        painter.drawText(
            QRectF(6.0, 2.0, w * 0.55, meta_h - 2.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            scale_text,
        )

        if self._threshold_badge:
            painter.setFont(_mono_font(scaled_px(10), bold=True))
            fm = painter.fontMetrics()
            bw = fm.horizontalAdvance(self._threshold_badge) + 12.0
            pill = QRectF(max(6.0, w - bw - 6.0), 2.0, bw, meta_h - 3.0)
            col = QColor(t.red if self._any_alerted else t.soft)
            border_col = QColor(t.red if self._any_alerted else t.line)
            painter.setPen(QPen(border_col, 1.0))
            painter.setBrush(QColor(t.cell))
            painter.drawRoundedRect(pill, 2.0, 2.0)
            painter.setPen(col)
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, self._threshold_badge)

    def _compute_vertical_axis(
        self,
        painter: QPainter,
        shared: tuple[float, float],
        plot_top: float,
        plot_h: float,
    ) -> tuple[float, list[tuple[str, float]]]:
        lo, hi = (self._fixed_min, self._fixed_max) if self._scale_mode == "fixed" else shared
        span = abs(hi - lo)
        mid = (lo + hi) * 0.5
        painter.setFont(_mono_font(9, bold=False))
        fm = painter.fontMetrics()
        max_tw = 0
        axis_ticks: list[tuple[str, float]] = []
        for val, y_pos in (
            (hi, plot_top),
            (mid, plot_top + plot_h * 0.5),
            (lo, plot_top + plot_h),
        ):
            txt = format_axis_value(val, span)
            max_tw = max(max_tw, fm.horizontalAdvance(txt))
            axis_ticks.append((txt, y_pos))
        return max(26.0, float(max_tw) + 8.0), axis_ticks

    def _paint_vertical_bar(
        self,
        painter: QPainter,
        item: _BarItem,
        shared: tuple[float, float],
        layout: _VerticalBarLayout,
    ) -> None:
        t = self._theme
        lo, hi = self._bounds_for(item, shared)
        track = layout.track
        x0 = track.left()
        col_w = track.width()

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.raised))
        painter.drawRect(track)

        zero_frac = max(0.0, min(1.0, (0.0 - lo) / (hi - lo)))
        zero_y = track.bottom() - zero_frac * track.height()
        bar_color = QColor(t.red) if item.alerted else item.color

        if item.inactive_page is not None:
            painter.setFont(_mono_font(9, bold=True))
            painter.setPen(QColor(t.amber))
            painter.drawText(track, Qt.AlignmentFlag.AlignCenter, "N/A")
        elif item.value is not None and math.isfinite(item.value):
            val_frac = max(0.0, min(1.0, (item.value - lo) / (hi - lo)))
            val_y = track.bottom() - val_frac * track.height()
            fill_top = min(zero_y, val_y)
            fill_h = max(2.0, abs(val_y - zero_y))
            painter.setBrush(bar_color)
            painter.drawRect(QRectF(x0, fill_top, col_w, fill_h))

            val_text = f"{item.value:.0f}" if item.digits <= 0 else f"{item.value:.{item.digits}f}"
            painter.setFont(_mono_font(10, bold=True))
            painter.setPen(bar_color)
            painter.drawText(
                QRectF(x0 - 2.0, layout.top_offset, col_w + 4.0, layout.val_row_h),
                Qt.AlignmentFlag.AlignCenter,
                val_text,
            )
        else:
            painter.setFont(_mono_font(10, bold=False))
            painter.setPen(QColor(t.muted))
            painter.drawText(
                QRectF(x0, layout.top_offset, col_w, layout.val_row_h),
                Qt.AlignmentFlag.AlignCenter,
                "--",
            )

        if item.alerted:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(t.red), 1.2))
            painter.drawRect(track.adjusted(0.5, 0.5, -0.5, -0.5))

        if lo < 0.0 < hi:
            painter.setPen(QPen(QColor(t.muted), 1.0))
            painter.drawLine(QPointF(x0, zero_y), QPointF(x0 + col_w, zero_y))

        painter.setFont(_mono_font(9, bold=item.alerted))
        painter.setPen(QColor(t.red if item.alerted else t.muted))
        short = _short_bar_label(item.label)
        elided = painter.fontMetrics().elidedText(
            short, Qt.TextElideMode.ElideRight, int(col_w + layout.gap)
        )
        painter.drawText(
            QRectF(x0 - 2.0, track.bottom() + 2.0, col_w + 4.0, layout.lbl_row_h),
            Qt.AlignmentFlag.AlignCenter,
            elided,
        )

    def _paint_vertical(
        self, painter: QPainter, shared: tuple[float, float], *, top_offset: float
    ) -> None:
        t = self._theme
        w, h = self.width(), self.height()
        n = len(self._items)
        has_axis = self._scale_mode not in ("per-channel", "per_channel")
        val_row_h = 14.0
        lbl_row_h = 15.0
        plot_top = top_offset + val_row_h + 2.0
        plot_h = max(14.0, h - plot_top - lbl_row_h - 3.0)

        axis_ticks: list[tuple[str, float]] = []
        axis_w = 6.0
        if has_axis:
            axis_w, axis_ticks = self._compute_vertical_axis(painter, shared, plot_top, plot_h)

        area_x = axis_w + 2.0
        area_w = max(24.0, w - area_x - 6.0)
        gap = 5.0
        col_w = max(10.0, (area_w - gap * max(0, n - 1)) / n)

        if has_axis and axis_ticks:
            painter.setFont(_mono_font(9, bold=False))
            painter.setPen(QColor(t.wb_axis))
            for txt, y_pos in axis_ticks:
                painter.drawText(
                    QRectF(2.0, y_pos - 6.0, axis_w - 4.0, 12.0),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    txt,
                )

        all_thresholds: set[float] = set()
        for idx, item in enumerate(self._items):
            x0 = area_x + idx * (col_w + gap)
            self._paint_vertical_bar(
                painter,
                item,
                shared,
                _VerticalBarLayout(
                    track=QRectF(x0, plot_top, col_w, plot_h),
                    top_offset=top_offset,
                    val_row_h=val_row_h,
                    lbl_row_h=lbl_row_h,
                    gap=gap,
                ),
            )
            all_thresholds.update(item.alert_thresholds)

        if has_axis and all_thresholds:
            lo, hi = (self._fixed_min, self._fixed_max) if self._scale_mode == "fixed" else shared
            if hi > lo:
                painter.setPen(QPen(QColor(t.red), 1.1, Qt.PenStyle.DashLine))
                for th in sorted(all_thresholds):
                    if lo <= th <= hi:
                        th_y = plot_top + plot_h - ((th - lo) / (hi - lo)) * plot_h
                        painter.drawLine(QPointF(area_x, th_y), QPointF(area_x + area_w, th_y))

    def _horizontal_label_width(self, w: float, val_w: float, max_lbl_w: float) -> float:
        base_cap = min(float(scaled_px(130)), w * 0.36)
        min_bar_w = float(scaled_px(96))
        adaptive_cap = min(
            float(scaled_px(260)),
            w * 0.50,
            max(0.0, w - val_w - min_bar_w - 18.0),
        )
        max_cap = max(base_cap, adaptive_cap)
        return min(max_cap, max(float(scaled_px(64)), max_lbl_w))

    def _paint_horizontal_row(
        self,
        painter: QPainter,
        item: _BarItem,
        shared: tuple[float, float],
        layout: _HorizontalRowLayout,
    ) -> None:
        t = self._theme
        w = self.width()
        lo, hi = self._bounds_for(item, shared)
        bh = min(13.0, max(6.0, layout.row_h * 0.56))
        by = layout.y0 + (layout.row_h - bh) / 2.0
        track = QRectF(layout.bar_x, by, layout.bar_w, bh)
        bar_color = QColor(t.red) if item.alerted else item.color
        val_rect = QRectF(w - layout.val_w - 4.0, layout.y0, layout.val_w, layout.row_h)

        painter.setFont(layout.lbl_font)
        painter.setPen(QColor(t.red if item.alerted else t.soft))
        elided = painter.fontMetrics().elidedText(
            item.label, Qt.TextElideMode.ElideRight, math.ceil(layout.label_w)
        )
        painter.drawText(
            QRectF(6.0, layout.y0, layout.label_w, layout.row_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided,
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.raised))
        painter.drawRect(track)

        zero_frac = max(0.0, min(1.0, (0.0 - lo) / (hi - lo)))
        zero_x = track.left() + zero_frac * track.width()

        val_align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        if item.inactive_page is not None:
            painter.setPen(QColor(t.amber))
            painter.drawText(val_rect, val_align, "N/A")
        elif item.value is not None and math.isfinite(item.value):
            val_frac = max(0.0, min(1.0, (item.value - lo) / (hi - lo)))
            val_x = track.left() + val_frac * track.width()
            painter.setBrush(bar_color)
            painter.drawRect(QRectF(min(zero_x, val_x), by, max(2.0, abs(val_x - zero_x)), bh))
            val_text = f"{item.value:.0f}" if item.digits <= 0 else f"{item.value:.{item.digits}f}"
            painter.setFont(_mono_font(scaled_px(10), bold=True))
            painter.setPen(bar_color)
            painter.drawText(val_rect, val_align, val_text)
        else:
            painter.setPen(QColor(t.muted))
            painter.drawText(val_rect, val_align, "--")

        if item.alerted:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(t.red), 1.1))
            painter.drawRect(track.adjusted(0.5, 0.5, -0.5, -0.5))

        if lo < 0.0 < hi:
            painter.setPen(QPen(QColor(t.muted), 1.0))
            painter.drawLine(QPointF(zero_x, by - 2), QPointF(zero_x, by + bh + 2))
        for th in item.alert_thresholds:
            if lo <= th <= hi:
                th_x = track.left() + ((th - lo) / (hi - lo)) * track.width()
                painter.setPen(QPen(QColor(t.red), 1.1, Qt.PenStyle.DashLine))
                painter.drawLine(QPointF(th_x, by - 2), QPointF(th_x, by + bh + 2))

    def _paint_horizontal(
        self, painter: QPainter, shared: tuple[float, float], *, top_offset: float
    ) -> None:
        w, h = self.width(), self.height()
        n = len(self._items)
        avail_h = max(20.0, h - top_offset - 4.0)
        row_h = max(16.0, avail_h / n)
        lbl_font = _mono_font(scaled_px(10), bold=False)
        painter.setFont(lbl_font)
        lbl_fm = painter.fontMetrics()
        max_lbl_w = (
            max((float(lbl_fm.horizontalAdvance(it.label)) for it in self._items), default=60.0)
            + 4.0
        )
        val_w = float(scaled_px(54))
        label_w = self._horizontal_label_width(float(w), val_w, max_lbl_w)
        bar_x = 6.0 + label_w + 6.0
        bar_w = max(20.0, w - bar_x - val_w - 8.0)

        for idx, item in enumerate(self._items):
            self._paint_horizontal_row(
                painter,
                item,
                shared,
                _HorizontalRowLayout(
                    y0=top_offset + idx * row_h,
                    row_h=row_h,
                    label_w=label_w,
                    bar_x=bar_x,
                    bar_w=bar_w,
                    val_w=val_w,
                    lbl_font=lbl_font,
                ),
            )


class CombinedBarsWidgetCard(WidgetCardBase):
    """Multi-channel Combined Bars widget rendered with QPainter."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_cfg_sig: tuple[object, ...] | None = None
        self._last_refresh_bucket: int = -1
        self._deferred_refresh_at: float | None = None
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _BarsCanvas(self.body)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._canvas.set_theme(theme)

    def pending_refresh_deadline(self) -> float | None:
        return self._deferred_refresh_at

    def extra_menu_actions(self, menu: QMenu) -> None:
        cur_orient = str(self.spec.options.get("orientation", "vertical"))
        for orient, label in (
            ("vertical", "Vertical columns"),
            ("horizontal", "Horizontal bars"),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_orient == orient)
            act.triggered.connect(
                lambda _checked=False, o=orient: self._update_option("orientation", o)
            )
        menu.addSeparator()
        cur_mode = str(
            self.spec.options.get("scaleMode", self.spec.options.get("scale_mode", "auto"))
        )
        if cur_mode == "per_channel":
            cur_mode = "per-channel"
        for mode, label in (
            ("auto", "Scale: Shared auto"),
            ("fixed", "Scale: Fixed min / max"),
            ("per-channel", "Scale: Per channel"),
        ):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_mode == mode)
            act.triggered.connect(lambda _checked=False, m=mode: self._update_scale_mode(m))

    def _update_scale_mode(self, mode: str) -> None:
        opts = dict(self.spec.options)
        opts.pop("scale_mode", None)
        opts["scaleMode"] = mode
        if mode == "fixed":
            opts.setdefault("min", 0.0)
            opts.setdefault("max", 50.0)
        self.options_updated.emit(self.spec.id, opts)

    def _update_option(self, key: str, value: object) -> None:
        opts = dict(self.spec.options)
        opts[key] = value
        self.options_updated.emit(self.spec.id, opts)

    def _format_alert_badge(self, ctx: WidgetRenderContext, first_unit: str) -> str:
        alerts = self.spec.alerts
        if not alerts:
            return ""
        ctrl = as_controller(ctx.controller)
        r0 = alerts[0]
        ref_key = self.spec.ids[0] if (r0.channel == "*" and self.spec.ids) else r0.channel
        ref_spec = ctx.catalog.get(ref_key) if (ctx.catalog is not None and ref_key) else None
        ref_digits = max(1, ref_spec.digits if ref_spec is not None else 1)

        def _fmt_bound(raw_text: str) -> str:
            num = parse_numeric(raw_text)
            if num is not None and ref_key:
                disp = display_threshold_value(ctrl, ref_key, num)
                return f"{disp:.{ref_digits}f}".rstrip("0").rstrip(".")
            return raw_text

        if r0.op in RANGE_ALERT_OPS and r0.value_max:
            thr_txt = f"{_fmt_bound(r0.value)}..{_fmt_bound(r0.value_max)}"
        else:
            thr_txt = _fmt_bound(r0.value)
        ref_unit = ref_spec.unit if ref_spec is not None else first_unit
        u_sfx = f" {ref_unit}" if ref_unit else ""
        return f"{r0.op} {thr_txt}{u_sfx}"

    def refresh(self, ctx: WidgetRenderContext) -> None:
        ctrl = as_controller(ctx.controller)
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        player = getattr(ctrl, "player", None)
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        data_epoch = getattr(ctrl, "data_epoch", 0)
        replay_pos = (
            player.position
            if (ctx.replay_active and player is not None and not replay_playing)
            else None
        )
        alerts = self.spec.alerts
        alert_mode = self.spec.alert_mode
        cfg_sig = (
            self.spec.ids,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            alert,
            alerts,
            alert_mode,
            data_epoch,
            ctx.replay_active,
            replay_pos,
        )
        now_mono = controller_monotonic(ctrl)
        bucket = int(now_mono * 7.5)
        if streaming and cfg_sig == self._last_cfg_sig and bucket == self._last_refresh_bucket:
            self._deferred_refresh_at = (bucket + 1) / 7.5 + 1e-4
            return
        self._deferred_refresh_at = None
        self._last_cfg_sig = cfg_sig
        self._last_refresh_bucket = bucket
        items: list[_BarItem] = []
        first_unit = ""
        for key in self.spec.ids:
            spec = ctx.catalog.get(key) if ctx.catalog is not None else None
            unit = spec.unit if spec is not None else ""
            if not first_unit and unit:
                first_unit = unit
            val = ctrl.metric_value(key)
            val_base = base_metric_value(ctrl, key)
            numeric = (
                float(val)
                if isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
                else None
            )
            thresholds = tuple(
                dict.fromkeys(
                    display_threshold_value(ctrl, key, num)
                    for _rule, num in numeric_alert_thresholds(alerts, key)
                )
            )
            item_alerted = alert and is_channel_alerted(alerts, key, val_base, mode=alert_mode)
            items.append(
                _BarItem(
                    key=key,
                    label=spec.label if spec is not None else key,
                    unit=unit,
                    digits=spec.digits if spec is not None else 2,
                    value=numeric,
                    color=ctx.theme.trace_color(ctx.colors.get(key)),
                    inactive_page=None,
                    alert_thresholds=thresholds,
                    alerted=item_alerted,
                )
            )

        badge = self._format_alert_badge(ctx, first_unit)
        opts = self.spec.options
        fixed_min = float(opts.get("min", 0.0))
        fixed_max = float(opts.get("max", 100.0))
        if self.spec.ids:
            ref_scale_key = self.spec.ids[0]
            fixed_min = display_threshold_value(ctrl, ref_scale_key, fixed_min)
            fixed_max = display_threshold_value(ctrl, ref_scale_key, fixed_max)
        self._canvas.set_state(
            _BarsState(
                items=tuple(items),
                orientation=str(opts.get("orientation", "vertical")),
                scale_mode=str(opts.get("scaleMode", opts.get("scale_mode", "auto"))),
                fixed_min=fixed_min,
                fixed_max=fixed_max,
                threshold_badge=badge,
                any_alerted=alert,
            )
        )
