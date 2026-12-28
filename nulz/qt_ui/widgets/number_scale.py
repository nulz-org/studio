"""Number (readout + sparkline) and Scale (readout + segmented bar) QPainter widgets."""

from __future__ import annotations

import math
import time
import zlib
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent, QPen, QPixmap, QResizeEvent
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from nulz.channels import numeric_alert_thresholds
from nulz.events import SparklineData
from nulz.qt_ui.card_base import display_threshold_value
from nulz.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    current_ui_scale,
)
from nulz.qt_ui.widgets._common import as_controller, controller_monotonic
from nulz.qt_ui.widgets.time_plot import (
    _draw_crisp_polyline,
    _min_span_for_units,
)

if TYPE_CHECKING:
    from nulz.workspace import WidgetSpec

_SPARK_HYSTERESIS_SECONDS = 2.5
_SPARKLINE_MIN_INTERVAL_S = 1.0 / 12.0


def _norm_sig_val(val: float | None) -> float | None:
    return None if (val is None or math.isnan(val)) else val


@lru_cache(maxsize=128)
def _mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(8, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _format_val(value: object, digits: int, *, hexadecimal: bool = False) -> str:
    if value is None:
        return "--"
    if isinstance(value, str):
        return value
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return str(value)
    if not math.isfinite(value):
        return "--"
    if hexadecimal:
        width = 4 if int(value) > 0xFF else 2
        return f"0x{int(value):0{width}X}"
    return f"{value:.0f}" if digits <= 0 else f"{value:.{digits}f}"


@dataclass(frozen=True)
class _SparkStyle:
    bounds: tuple[float, float]
    size: tuple[int, int]
    color: QColor
    stroke: float
    dpr: float


def _draw_sparkline_runs(
    painter: QPainter,
    series: SparklineData | tuple[float | None, ...],
    style: _SparkStyle,
) -> None:
    aw, ah = style.size
    b_lo, b_hi = style.bounds
    color = style.color
    stroke = style.stroke
    dpr = style.dpr
    span = (b_hi - b_lo) if b_hi > b_lo else 1.0
    inv_span = max(1.0, ah - 3.0) / span
    max_dy = ah - 3.0
    bottom = ah - 1.5
    run: list[QPointF] = []
    append_pt = run.append
    if isinstance(series, SparklineData) and series.t_end > series.t_start:
        t0 = series.t_start
        inv_dt = aw / (series.t_end - t0)
        for ts, val in zip(series.times, series.values, strict=False):
            if val is None or math.isnan(val):
                if len(run) >= 2:
                    _draw_crisp_polyline(painter, run, color, stroke, dpr)
                run.clear()
                continue
            dx = (ts - t0) * inv_dt
            px = 0.0 if dx < 0.0 else min(dx, float(aw))
            dy = (val - b_lo) * inv_span
            py = bottom - (0.0 if dy < 0.0 else min(dy, max_dy))
            append_pt(QPointF(px, py))
    else:
        vals = series.values if isinstance(series, SparklineData) else series
        inv_n = aw / max(1, len(vals) - 1)
        for idx, val in enumerate(vals):
            if val is None or math.isnan(val):
                if len(run) >= 2:
                    _draw_crisp_polyline(painter, run, color, stroke, dpr)
                run.clear()
                continue
            px = idx * inv_n
            dy = (val - b_lo) * inv_span
            py = bottom - (0.0 if dy < 0.0 else min(dy, max_dy))
            append_pt(QPointF(px, py))
    if len(run) >= 2:
        _draw_crisp_polyline(painter, run, color, stroke, dpr)


class _NumberScaleCanvas(QWidget):
    """Pure QPainter face matching the prototype's compact instrument tiles."""

    def __init__(self, *, mode: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, on=True)
        self._mode = mode  # "number" | "scale"
        self._theme: ThemeTokens = DARK_THEME
        self._value_text: str = "--"
        self._numeric: float | None = None
        self._unit: str = ""
        self._color: QColor = QColor(DARK_THEME.cyan)
        self._series: SparklineData | tuple[float | None, ...] = ()
        self._show_sparkline: bool = True
        self._inactive_page: str | None = None
        self._alert_active: bool = False
        self._alert_thresholds: tuple[float, ...] = ()
        self._min_val: float | None = None
        self._max_val: float | None = None
        self._seen_min: float | None = None
        self._seen_max: float | None = None
        self._held_spark_bounds: tuple[float, float, float | None] | None = None
        self._last_spark_unit: str = ""
        self._font_px: int = 22
        self._last_render_sig: tuple[object, ...] | None = None
        self._spark_pixmap: QPixmap | None = None
        self._spark_key: tuple[object, ...] | None = None
        self._now_mono: float | None = None

    def pending_hysteresis_deadline(self) -> float | None:
        held = self._held_spark_bounds
        if held is not None and held[2] is not None:
            return held[2] + _SPARK_HYSTERESIS_SECONDS
        return None

    def has_expired_hysteresis(self, now_mono: float) -> bool:
        due = self.pending_hysteresis_deadline()
        return due is not None and now_mono >= due

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_render_sig = None
        self._spark_key = None
        self.update()

    def set_data(  # noqa: PLR0913
        self,
        *,
        value_text: str,
        numeric: float | None,
        unit: str,
        color: QColor,
        series: SparklineData | tuple[float | None, ...],
        show_sparkline: bool,
        inactive_page: str | None,
        alert_active: bool,
        min_val: float | None = None,
        max_val: float | None = None,
        alert_thresholds: tuple[float, ...] = (),
        now_mono: float | None = None,
    ) -> None:
        self._now_mono = now_mono
        if unit != self._last_spark_unit:
            self._last_spark_unit = unit
            self._seen_min = None
            self._seen_max = None
            self._held_spark_bounds = None
            self._spark_key = None
        if numeric is not None and math.isfinite(numeric):
            if self._seen_min is None or numeric < self._seen_min:
                self._seen_min = numeric
            if self._seen_max is None or numeric > self._seen_max:
                self._seen_max = numeric
        if not show_sparkline or inactive_page is not None:
            self._held_spark_bounds = None
        if isinstance(series, SparklineData):
            series_sig: tuple[object, ...] = (
                len(series.values),
                round(series.t_start, 3),
                round(series.t_end, 3),
                _norm_sig_val(series.values[0]) if series.values else None,
                _norm_sig_val(series.values[-1]) if series.values else None,
            )
        else:
            series_sig = (
                len(series),
                _norm_sig_val(series[0]) if series else None,
                _norm_sig_val(series[-1]) if series else None,
            )
        sig: tuple[object, ...] = (
            value_text,
            numeric,
            unit,
            color.rgba(),
            show_sparkline,
            inactive_page,
            alert_active,
            alert_thresholds,
            min_val,
            max_val,
            series_sig,
        )
        hysteresis_due = self.has_expired_hysteresis(
            time.monotonic() if now_mono is None else now_mono
        )
        if sig == self._last_render_sig:
            if hysteresis_due:
                self._spark_key = None
                self.update()
            return
        self._last_render_sig = sig
        if hysteresis_due:
            self._spark_key = None
        self._value_text = value_text
        self._numeric = numeric
        self._unit = unit
        self._color = color
        self._series = series
        self._show_sparkline = show_sparkline
        self._inactive_page = inactive_page
        self._alert_active = alert_active
        self._alert_thresholds = alert_thresholds
        self._min_val = min_val
        self._max_val = max_val
        self.update()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._last_render_sig = None
        self._spark_key = None

    def _fit_font_px(self, w: int, h: int, *, has_footer: bool) -> int:
        top_h = h * (0.56 if has_footer else 0.88)
        by_h = int(top_h * 0.76)
        n_chars = max(3, len(self._value_text))
        unit_extra = max(0.0, len(self._unit) * 0.36 + 0.5) if self._unit else 0.0
        pad_x = max(8.0, min(16.0, w * 0.045))
        avail_w = max(20.0, w - 2.0 * pad_x)
        # Monospace glyph advance is ~0.62 * pixel_size.
        by_w = int(avail_w / max(1.5, (n_chars + unit_extra) * 0.63))
        return max(14, min(140, by_w, by_h))

    def _paint_inactive(self, painter: QPainter, pad_x: float, w: int, h: int) -> None:
        t = self._theme
        painter.setFont(_mono_font(max(13, min(28, self._font_px)), bold=True))
        painter.setPen(QColor(t.muted))
        painter.drawText(
            QRectF(pad_x, 0, w - 2 * pad_x, h * 0.54),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "N/A",
        )
        painter.setFont(_mono_font(9, bold=True))
        badge_rect = QRectF(pad_x, h * 0.56, min(w - 2 * pad_x, 150), 16)
        painter.setPen(QPen(QColor(t.amber), 1.0))
        painter.drawRoundedRect(badge_rect, 2.0, 2.0)
        painter.setPen(QColor(t.amber))
        painter.drawText(
            badge_rect.adjusted(4, 0, -4, 0),
            Qt.AlignmentFlag.AlignVCenter,
            self._inactive_page or "",
        )

    def _paint_readout(self, painter: QPainter, pad_x: float, w: int, top_h: float) -> float:
        t = self._theme
        val_color = QColor(t.red) if self._alert_active else QColor(t.trace_neutral)
        val_font = _mono_font(self._font_px, bold=True)
        painter.setFont(val_font)
        fm = painter.fontMetrics()
        val_w = fm.horizontalAdvance(self._value_text)
        u_px = max(10, min(28, int(self._font_px * 0.34)))
        u_gap = max(4.0, min(10.0, self._font_px * 0.14))
        u_w = 0.0
        if self._unit:
            painter.setFont(_mono_font(u_px, bold=False))
            u_w = painter.fontMetrics().horizontalAdvance(self._unit) + u_gap
            painter.setFont(val_font)
        avail_w = max(16.0, w - 2.0 * pad_x)
        if val_w + u_w > avail_w and self._font_px > 14:
            scale = avail_w / max(1.0, val_w + u_w)
            self._font_px = max(14, int(self._font_px * scale))
            val_font = _mono_font(self._font_px, bold=True)
            painter.setFont(val_font)
            fm = painter.fontMetrics()
            val_w = fm.horizontalAdvance(self._value_text)
            u_px = max(10, min(28, int(self._font_px * 0.34)))
            u_gap = max(4.0, min(10.0, self._font_px * 0.14))

        baseline_y = max(fm.ascent() + 2.0, (top_h + fm.ascent() - fm.descent()) * 0.52)
        painter.setPen(val_color)
        painter.drawText(QPointF(pad_x, baseline_y), self._value_text)
        if self._unit:
            painter.setFont(_mono_font(u_px, bold=False))
            painter.setPen(QColor(t.muted))
            painter.drawText(QPointF(pad_x + val_w + u_gap, baseline_y), self._unit)
        return baseline_y

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        t = self._theme
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor(t.cell))
        if w <= 4 or h <= 4:
            if self._mode == "number":
                self._held_spark_bounds = None
            painter.end()
            return

        pad_x = max(8.0, min(16.0, w * 0.045))
        has_footer = self._mode == "scale" or (self._show_sparkline and h >= 36)
        self._font_px = self._fit_font_px(w, h, has_footer=has_footer)

        if self._inactive_page is not None:
            self._paint_inactive(painter, pad_x, w, h)
            painter.end()
            return

        top_h = h * (0.58 if has_footer else 0.90)
        baseline_y = self._paint_readout(painter, pad_x, w, top_h)

        if self._mode == "scale":
            bar_h = max(7.0, min(14.0, h * 0.18))
            bar_y = h - bar_h - max(5.0, h * 0.10)
            self._paint_scale(painter, QRectF(pad_x, bar_y, max(16.0, w - 2 * pad_x), bar_h))
        elif self._show_sparkline and h >= 36:
            spark_top = float(math.ceil(max(top_h, baseline_y + 3.0)))
            spark_h = max(10.0, float(int(h - spark_top - 3.0)))
            self._paint_sparkline(painter, QRectF(3.0, spark_top, max(12.0, float(w - 6)), spark_h))
        elif self._mode == "number":
            self._held_spark_bounds = None
        painter.end()

    def _resolve_spark_bounds(self, lo: float, hi: float) -> tuple[float, float]:
        """Apply unit-aware minimum span and shrink hysteresis so sparklines stay stable."""
        mid = (lo + hi) * 0.5
        min_span = _min_span_for_units((self._unit,), mid) * 0.5
        raw_span = hi - lo
        if raw_span < min_span:
            t_lo = mid - min_span * 0.5
            t_hi = mid + min_span * 0.5
        else:
            pad = raw_span * 0.08
            t_lo = lo - pad
            t_hi = hi + pad
        now_mono = time.monotonic() if self._now_mono is None else self._now_mono
        held = self._held_spark_bounds
        if held is None:
            self._held_spark_bounds = (t_lo, t_hi, None)
            return (t_lo, t_hi)
        cur_lo, cur_hi, shrink_since = held
        if lo < cur_lo or hi > cur_hi:
            new_lo = min(cur_lo, t_lo)
            new_hi = max(cur_hi, t_hi)
            self._held_spark_bounds = (new_lo, new_hi, None)
            return (new_lo, new_hi)
        cur_span = max(1e-9, cur_hi - cur_lo)
        target_span = max(1e-9, t_hi - t_lo)
        if target_span < cur_span * 0.65:
            if shrink_since is None or now_mono < shrink_since:
                self._held_spark_bounds = (cur_lo, cur_hi, now_mono)
                return (cur_lo, cur_hi)
            if now_mono >= shrink_since + _SPARK_HYSTERESIS_SECONDS:
                self._held_spark_bounds = (t_lo, t_hi, None)
                return (t_lo, t_hi)
            return (cur_lo, cur_hi)
        if shrink_since is not None:
            self._held_spark_bounds = (cur_lo, cur_hi, None)
        return (cur_lo, cur_hi)

    def _render_sparkline_pixmap(self, aw: int, ah: int, dpr: float) -> QPixmap:
        t = self._theme
        series = self._series
        vals = series.values if isinstance(series, SparklineData) else series
        pw = max(1, round(aw * dpr))
        ph = max(1, round(ah * dpr))
        pm = self._spark_pixmap
        if (
            pm is None
            or pm.width() != pw
            or pm.height() != ph
            or round(pm.devicePixelRatio(), 2) != round(dpr, 2)
        ):
            pm = QPixmap(pw, ph)
            pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        sp = QPainter(pm)
        lo = math.inf
        hi = -math.inf
        cnt = 0
        for v in vals:
            if v is not None and not math.isnan(v):
                lo = min(lo, v)
                hi = max(hi, v)
                cnt += 1
        if cnt < 2:
            self._held_spark_bounds = None
            sp.setPen(QPen(QColor(t.thin), 0.8))
            sp.drawLine(QPointF(0.0, ah - 2.0), QPointF(float(aw), ah - 2.0))
        else:
            bounds = self._resolve_spark_bounds(lo, hi)
            stroke = 1.5 if self.height() >= 100 else 1.3
            sp.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
            spark_col = QColor(t.red) if self._alert_active else self._color
            _draw_sparkline_runs(
                sp,
                series,
                _SparkStyle(
                    bounds=bounds,
                    size=(aw, ah),
                    color=spark_col,
                    stroke=stroke,
                    dpr=dpr,
                ),
            )
        sp.end()
        return pm

    def _paint_sparkline(self, painter: QPainter, area: QRectF) -> None:
        t = self._theme
        series = self._series
        aw = max(1, math.ceil(area.width()))
        ah = max(1, math.ceil(area.height()))
        dpr = max(1.0, float(self.devicePixelRatioF()))
        is_timed = isinstance(series, SparklineData)
        vals = series.values if is_timed else series
        if is_timed:
            s_sig: tuple[object, ...] = (
                len(vals),
                round(series.t_start, 3),
                round(series.t_end, 3),
                _norm_sig_val(vals[0]) if vals else None,
                _norm_sig_val(vals[-1]) if vals else None,
            )
        else:
            s_sig = (
                id(series),
                len(vals),
                _norm_sig_val(vals[0]) if vals else None,
                _norm_sig_val(vals[-1]) if vals else None,
            )
        s_key: tuple[object, ...] = (
            aw,
            ah,
            round(dpr, 2),
            t.name,
            self._unit,
            self._alert_active,
            self._color.rgba(),
            s_sig,
        )
        if self._spark_pixmap is None or self._spark_key != s_key:
            self._spark_pixmap = self._render_sparkline_pixmap(aw, ah, dpr)
            self._spark_key = s_key
        painter.drawPixmap(QPointF(area.left(), area.top()), self._spark_pixmap)

    def _paint_scale(self, painter: QPainter, area: QRectF) -> None:
        t = self._theme
        lo = (
            self._min_val
            if self._min_val is not None
            else (self._seen_min if self._seen_min is not None else 0.0)
        )
        hi = (
            self._max_val
            if self._max_val is not None
            else (self._seen_max if self._seen_max is not None else 100.0)
        )
        if hi <= lo:
            hi = lo + 1.0
        frac = 0.0
        if self._numeric is not None and math.isfinite(self._numeric):
            frac = max(0.0, min(1.0, (self._numeric - lo) / (hi - lo)))
        # Prototype .meter: 16 segments separated by 1px cell gaps.
        segments = 16
        lit_w = frac * area.width()
        active_col = QColor(t.red) if self._alert_active else self._color
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.line))
        painter.drawRect(area)
        if lit_w > 0.5:
            painter.setBrush(active_col)
            painter.drawRect(QRectF(area.left(), area.top(), lit_w, area.height()))
        # Draw crisp 1px segment dividers in background color.
        painter.setPen(QPen(QColor(t.cell), 1.5))
        step = area.width() / segments
        for idx in range(1, segments):
            x = area.left() + idx * step
            painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
        if self._alert_thresholds:
            painter.setPen(QPen(QColor(t.red), 1.5))
            for th in self._alert_thresholds:
                if lo <= th <= hi:
                    th_x = area.left() + ((th - lo) / (hi - lo)) * area.width()
                    painter.drawLine(
                        QPointF(th_x, area.top() - 2.0), QPointF(th_x, area.bottom() + 2.0)
                    )


class NumberWidgetCard(WidgetCardBase):
    """Single-channel Number readout with optional live/replay QPainter sparkline."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_spark_key: tuple[object, ...] | None = None
        self._last_spark_at: float = -1.0
        self._last_refresh_bucket: int = -1
        self._last_cfg_sig: tuple[object, ...] | None = None
        self._bucket_deferred_at: float | None = None
        self._spark_deferred_at: float | None = None
        self._phase_offset: float = (zlib.crc32(spec.id.encode("utf-8")) % 2) * 0.0167
        self._cached_series: SparklineData | tuple[float | None, ...] = ()
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _NumberScaleCanvas(mode="number", parent=self.body)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._last_cfg_sig = None
        self._canvas.set_theme(theme)

    def pending_refresh_deadline(self) -> float | None:
        deadlines = (
            d
            for d in (
                self._bucket_deferred_at,
                self._spark_deferred_at,
                self._canvas.pending_hysteresis_deadline(),
            )
            if d is not None
        )
        return min(deadlines, default=None)

    def extra_menu_actions(self, menu: QMenu) -> None:
        num_act = menu.addAction("Number + trend")
        num_act.setCheckable(True)
        num_act.setChecked(True)
        scale_act = menu.addAction("Scale bar")
        scale_act.setCheckable(True)
        scale_act.setChecked(False)
        scale_act.triggered.connect(lambda: self.type_change_requested.emit(self.spec.id, "scale"))
        if self.spec.ids:
            menu.addSeparator()
            menu.addAction(
                "Channel color...",
                lambda: self.color_pick_requested.emit(self.spec.ids[0]),
            )

    def refresh(self, ctx: WidgetRenderContext) -> None:
        ctrl = as_controller(ctx.controller)
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        key = self.spec.ids[0] if self.spec.ids else ""
        player = getattr(ctrl, "player", None)
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        data_epoch = getattr(ctrl, "data_epoch", 0)
        paused_pos = (
            player.position
            if (ctx.replay_active and player is not None and not replay_playing)
            else None
        )
        cfg_sig: tuple[object, ...] = (
            key,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            alert,
            self.spec.alerts,
            self.spec.alert_mode,
            data_epoch,
            ctx.replay_active,
            paused_pos,
        )
        now_mono = controller_monotonic(ctrl)
        # Stagger card refreshes across 2 phases at ~30 Hz for smooth readouts.
        bucket = int((now_mono + self._phase_offset) * 30.0)
        due_sub = (
            self._spark_deferred_at is not None and now_mono >= self._spark_deferred_at
        ) or self._canvas.has_expired_hysteresis(now_mono)
        if (
            not due_sub
            and streaming
            and cfg_sig == self._last_cfg_sig
            and bucket == self._last_refresh_bucket
        ):
            self._bucket_deferred_at = (bucket + 1) / 30.0 - self._phase_offset + 1e-4
            return
        self._bucket_deferred_at = None
        self._last_cfg_sig = cfg_sig
        self._last_refresh_bucket = bucket

        spec = ctx.catalog.get(key) if ctx.catalog is not None else None
        val = ctrl.metric_value(key) if key else None
        digits = spec.digits if spec is not None else 2
        hex_flag = spec.hexadecimal if spec is not None else False
        numeric = (
            float(val)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)
            else None
        )
        show_spark = self.spec.options.get("face", "history") != "plain" and self.spec.options.get(
            "sparkline", True
        )
        series: SparklineData | tuple[float | None, ...] = ()
        if show_spark and key:
            hist_ver = getattr(ctrl.history, "version", None)
            replay_pos = player.position if (ctx.replay_active and player is not None) else None
            unit_sig = (
                ctrl.settings.unit_system,
                spec.unit if spec is not None else "",
            )
            spark_key: tuple[object, ...] = (key, hist_ver, replay_pos, ctx.replay_active, unit_sig)
            spark_changed = hist_ver is None or spark_key != self._last_spark_key
            spark_meta_changed = (
                self._last_spark_key is None
                or self._last_spark_key[0] != key
                or self._last_spark_key[3] != ctx.replay_active
                or self._last_spark_key[4] != unit_sig
            )
            spark_due = (
                self._last_spark_at < 0.0
                or spark_meta_changed
                or now_mono < self._last_spark_at
                or (ctx.replay_active and not replay_playing)
                or now_mono >= self._last_spark_at + _SPARKLINE_MIN_INTERVAL_S
            )
            if spark_changed and spark_due:
                windows = ctrl.sparkline_windows((key,), window_seconds=30.0, max_points=128)
                self._cached_series = windows.get(key, ())
                self._last_spark_key = spark_key
                self._last_spark_at = now_mono
                self._spark_deferred_at = None
            elif spark_changed:
                self._spark_deferred_at = self._last_spark_at + _SPARKLINE_MIN_INTERVAL_S
            else:
                self._spark_deferred_at = None
            series = self._cached_series
        else:
            self._spark_deferred_at = None
        color = ctx.theme.trace_color(ctx.colors.get(key))
        self.set_title_color(color.name())
        self._canvas.set_data(
            value_text=_format_val(val, digits, hexadecimal=hex_flag),
            numeric=numeric,
            unit=spec.unit if spec is not None else "",
            color=color,
            series=series,
            show_sparkline=bool(show_spark),
            inactive_page=None,
            alert_active=alert,
            now_mono=now_mono,
        )


class ScaleWidgetCard(WidgetCardBase):
    """Single-channel Scale readout with segmented QPainter gauge bar."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_refresh_bucket: int = -1
        self._last_cfg_sig: tuple[object, ...] | None = None
        self._deferred_refresh_at: float | None = None
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _NumberScaleCanvas(mode="scale", parent=self.body)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._last_cfg_sig = None
        self._canvas.set_theme(theme)

    def pending_refresh_deadline(self) -> float | None:
        return self._deferred_refresh_at

    def extra_menu_actions(self, menu: QMenu) -> None:
        num_act = menu.addAction("Number + trend")
        num_act.setCheckable(True)
        num_act.setChecked(False)
        num_act.triggered.connect(
            lambda: self.type_change_requested.emit(self.spec.id, "instrument")
        )
        scale_act = menu.addAction("Scale bar")
        scale_act.setCheckable(True)
        scale_act.setChecked(True)
        if self.spec.ids:
            menu.addSeparator()
            menu.addAction(
                "Channel color...",
                lambda: self.color_pick_requested.emit(self.spec.ids[0]),
            )

    def refresh(self, ctx: WidgetRenderContext) -> None:
        ctrl = as_controller(ctx.controller)
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        key = self.spec.ids[0] if self.spec.ids else ""
        player = getattr(ctrl, "player", None)
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        data_epoch = getattr(ctrl, "data_epoch", 0)
        paused_pos = (
            player.position
            if (ctx.replay_active and player is not None and not replay_playing)
            else None
        )
        cfg_sig: tuple[object, ...] = (
            key,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            alert,
            self.spec.alerts,
            self.spec.alert_mode,
            data_epoch,
            ctx.replay_active,
            paused_pos,
        )
        now_mono = controller_monotonic(ctrl)
        bucket = int(now_mono * 7.5)
        if streaming and cfg_sig == self._last_cfg_sig and bucket == self._last_refresh_bucket:
            self._deferred_refresh_at = (bucket + 1) / 7.5 + 1e-4
            return
        self._deferred_refresh_at = None
        self._last_cfg_sig = cfg_sig
        self._last_refresh_bucket = bucket
        spec = ctx.catalog.get(key) if ctx.catalog is not None else None
        val = ctrl.metric_value(key) if key else None
        digits = spec.digits if spec is not None else 2
        hex_flag = spec.hexadecimal if spec is not None else False
        numeric = (
            float(val)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)
            else None
        )
        opt_min = self.spec.options.get("min")
        opt_max = self.spec.options.get("max")
        min_v = (
            float(opt_min) if isinstance(opt_min, (int, float)) and math.isfinite(opt_min) else None
        )
        max_v = (
            float(opt_max) if isinstance(opt_max, (int, float)) and math.isfinite(opt_max) else None
        )
        if key:
            if min_v is not None:
                min_v = display_threshold_value(ctrl, key, min_v)
            if max_v is not None:
                max_v = display_threshold_value(ctrl, key, max_v)
        if min_v is None and max_v is None and key == "rpm":
            min_v, max_v = 0.0, 8000.0
        alert_thresholds = (
            tuple(
                dict.fromkeys(
                    display_threshold_value(ctrl, key, num)
                    for _rule, num in numeric_alert_thresholds(self.spec.alerts, key)
                )
            )
            if key
            else ()
        )
        color = ctx.theme.trace_color(ctx.colors.get(key))
        self.set_title_color(color.name())
        self._canvas.set_data(
            value_text=_format_val(val, digits, hexadecimal=hex_flag),
            numeric=numeric,
            unit=spec.unit if spec is not None else "",
            color=color,
            series=(),
            show_sparkline=False,
            inactive_page=None,
            alert_active=alert,
            min_val=min_v,
            max_val=max_v,
            alert_thresholds=alert_thresholds,
            now_mono=now_mono,
        )
