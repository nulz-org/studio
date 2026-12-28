"""Pure QPainter multi-pane canvas for TimePlotWidgetCard."""

from __future__ import annotations

import math
import time
from bisect import bisect_left
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QMouseEvent, QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import QWidget

from nulz.events import (
    EventRecord,
    SeriesWindow,
    decimate_minmax_anchored,
    decimate_minmax_anchored_tail,
)
from nulz.events import (
    series_minmax as _series_minmax,
)
from nulz.qt_ui.theme import (
    DARK_THEME,
    ThemeTokens,
    current_ui_scale,
    scaled_px,
)
from nulz.qt_ui.theme import (
    format_axis_value as _fmt_axis_val,
)
from nulz.qt_ui.widgets.time_plot_render import (
    _draw_crisp_polyline,
    _min_span_for_units,
    _mono_fm,
    _mono_font,
    _nice_bounds,
    _PlotLayout,
    _PlotRenderState,
    paint_background_layer,
    paint_hover_overlay,
    paint_legend_layer,
    paint_replay_and_time_axis,
    time_to_x,
    x_to_time,
)

if TYPE_CHECKING:
    from array import array
    from collections.abc import Sequence


_SHRINK_HYSTERESIS_SECONDS = 2.0


class _TimePlotCanvas(QWidget):
    """Pure QPainter multi-pane plot surface with pixel-column min/max decimation."""

    seek_requested = Signal(float)
    legend_channel_clicked = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, on=True)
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
        self._pad_layout_sig: tuple[object, ...] | None = None
        self._held_bounds: dict[tuple[str, ...], tuple[float, float, float | None]] = {}
        self._legend_hits: list[tuple[QRectF, str]] = []
        self._dec_cache_win_id: int = 0
        self._dec_cache: dict[tuple[str, int], tuple[Sequence[float], Sequence[float | None]]] = {}
        self._bounds_cache: dict[tuple[str, ...], tuple[float, float]] = {}
        self._bg_pixmap: QPixmap | None = None
        self._bg_key: tuple[object, ...] | None = None
        self._traces_pixmap: QPixmap | None = None
        self._traces_layout_key: tuple[object, ...] | None = None
        self._traces_t_end: float | None = None
        self._last_state_sig: tuple[object, ...] | None = None
        self._now_mono: float | None = None

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._bg_key = None
        self._traces_layout_key = None
        self._traces_t_end = None
        self._last_state_sig = None
        self._pad_layout_sig = None
        self.update()

    def set_state(  # noqa: PLR0913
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
        now_mono: float | None = None,
    ) -> None:
        self._now_mono = now_mono
        win_id = id(window)
        norm_y = y_mode if y_mode in ("auto", "dual", "normalized") else "auto"
        latest_dict = dict(latest or {})
        marker_sig = tuple((round(m.time, 3), m.label) for m in markers)
        units_sig = tuple((k, units.get(k, "")) for p in panes for k in p)
        state_sig: tuple[object, ...] = (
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
        hysteresis_due = self.has_expired_hysteresis(
            time.monotonic() if now_mono is None else now_mono
        )
        if state_sig == self._last_state_sig:
            if hysteresis_due:
                self._bounds_cache.clear()
                self.update()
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
        elif hysteresis_due:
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

    def _render_state(self) -> _PlotRenderState:
        return _PlotRenderState(
            theme=self._theme,
            window=self._window,
            panes=self._panes,
            colors=self._colors,
            labels=self._labels,
            units=self._units,
            digits=self._digits,
            latest=self._latest,
            inactive=self._inactive,
            thresholds=self._thresholds,
            y_mode=self._y_mode,
            replay_active=self._replay_active,
            replay_pos=self._replay_pos,
            loop_in=self._loop_in,
            loop_out=self._loop_out,
            loop_enabled=self._loop_enabled,
            markers=self._markers,
        )

    def pane_index_at(self, local_y: float) -> int:
        for idx, rect in enumerate(self._pane_rects):
            if local_y <= rect.bottom() + 6.0:
                return idx
        return max(0, len(self._pane_rects) - 1)

    def pending_hysteresis_deadline(self) -> float | None:
        """Return monotonic deadline for any pending Y-axis shrink hysteresis, else None."""
        return min(
            (
                s + _SHRINK_HYSTERESIS_SECONDS
                for _, _, s in self._held_bounds.values()
                if s is not None
            ),
            default=None,
        )

    def has_expired_hysteresis(self, now_mono: float) -> bool:
        due = self.pending_hysteresis_deadline()
        return due is not None and now_mono >= due

    def _apply_bounds_hysteresis(
        self,
        keys: tuple[str, ...],
        raw_lo: float,
        raw_hi: float,
        min_span: float,
    ) -> tuple[float, float]:
        target_lo, target_hi = _nice_bounds(raw_lo, raw_hi, min_span=min_span)
        now_mono = time.monotonic() if self._now_mono is None else self._now_mono
        held = self._held_bounds.get(keys)
        if held is None:
            self._held_bounds[keys] = (target_lo, target_hi, None)
            return (target_lo, target_hi)
        cur_lo, cur_hi, shrink_since = held
        if raw_lo < cur_lo or raw_hi > cur_hi:
            new_lo = min(cur_lo, target_lo) if (raw_lo < cur_lo and raw_hi <= cur_hi) else target_lo
            new_hi = max(cur_hi, target_hi) if (raw_hi > cur_hi and raw_lo >= cur_lo) else target_hi
            res = _nice_bounds(new_lo, new_hi, min_span=min_span)
            if res[0] > raw_lo or res[1] < raw_hi:
                res = (target_lo, target_hi)
            self._held_bounds[keys] = (res[0], res[1], None)
            return res
        cur_span = max(1e-9, cur_hi - cur_lo)
        tgt_span = max(1e-9, target_hi - target_lo)
        if tgt_span < cur_span * 0.55:
            if shrink_since is None or now_mono < shrink_since:
                self._held_bounds[keys] = (cur_lo, cur_hi, now_mono)
                return (cur_lo, cur_hi)
            if now_mono >= shrink_since + _SHRINK_HYSTERESIS_SECONDS:
                self._held_bounds[keys] = (target_lo, target_hi, None)
                return (target_lo, target_hi)
            return (cur_lo, cur_hi)
        if shrink_since is not None:
            self._held_bounds[keys] = (cur_lo, cur_hi, None)
        return (cur_lo, cur_hi)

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
                vals = win.series.get(key, ())
                if vals:
                    v_lo, v_hi = _series_minmax(vals)
                    lo = min(lo, v_lo)
                    hi = max(hi, v_hi)
                for th in self._thresholds.get(key, ()):
                    lo = min(lo, th)
                    hi = max(hi, th)
        if not math.isfinite(lo) or not math.isfinite(hi):
            self._held_bounds.pop(keys, None)
            res = (0.0, 1.0)
            self._bounds_cache[keys] = res
            return res
        units = tuple(self._units.get(k, "") for k in keys)
        min_span = _min_span_for_units(units, (lo + hi) * 0.5)
        res = self._apply_bounds_hysteresis(keys, lo, hi, min_span)
        self._bounds_cache[keys] = res
        return res

    def _compute_pane_bounds_and_widths(
        self, axis_fm: QFontMetrics
    ) -> tuple[list[dict[str, tuple[float, float]]], int, int]:
        max_left_w = axis_fm.horizontalAdvance("100%")
        max_right_w = 0
        pane_bounds_list: list[dict[str, tuple[float, float]]] = []
        for pane_keys in self._panes:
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
                    max_right_w = max(
                        max_right_w, axis_fm.horizontalAdvance(_fmt_axis_val(v, r_span))
                    )
            else:
                shared_b = self._series_bounds(pane_keys)
                for key in pane_keys:
                    bmap[key] = shared_b
            pane_bounds_list.append(bmap)
            if self._y_mode != "normalized" and pane_keys:
                l_lo, l_hi = bmap[pane_keys[0]]
                l_span = l_hi - l_lo
                for v in (l_lo, (l_lo + l_hi) * 0.5, l_hi):
                    max_left_w = max(
                        max_left_w, axis_fm.horizontalAdvance(_fmt_axis_val(v, l_span))
                    )
        return pane_bounds_list, max_left_w, max_right_w

    def _compute_layout(self, w: int, h: int) -> _PlotLayout:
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
        pad_sig: tuple[object, ...] = (
            t.name,
            round(current_ui_scale(), 2),
            self._panes,
            self._y_mode,
        )
        if pad_sig != self._pad_layout_sig:
            self._pad_layout_sig = pad_sig
            self._sticky_left_pad = baseline_left
            self._sticky_right_pad = baseline_right if self._y_mode == "dual" else 10.0

        pane_bounds_list, max_left_w, max_right_w = self._compute_pane_bounds_and_widths(axis_fm)

        self._sticky_left_pad = max(self._sticky_left_pad, baseline_left, float(max_left_w) + 14.0)
        left_pad = self._sticky_left_pad
        if self._y_mode == "dual":
            self._sticky_right_pad = max(
                self._sticky_right_pad, baseline_right, float(max_right_w) + 12.0
            )
            right_pad = self._sticky_right_pad
        else:
            right_pad = 10.0

        pane_rects = [
            QRectF(
                left_pad,
                2.0 + p_idx * (pane_total_h + pane_gap) + legend_h,
                max(20.0, w - left_pad - right_pad),
                max(16.0, pane_total_h - legend_h - 2.0),
            )
            for p_idx in range(pane_count)
        ]
        self._left_pad = left_pad
        self._pane_rects = pane_rects
        self._pane_bounds_list = pane_bounds_list
        return _PlotLayout(
            pane_rects=pane_rects,
            pane_bounds_list=pane_bounds_list,
            left_pad=left_pad,
            right_pad=right_pad,
            font_axis=font_axis,
            axis_fm=axis_fm,
            legend_h=legend_h,
            pane_total_h=pane_total_h,
            pane_gap=pane_gap,
        )

    def _ensure_bg_pixmap(
        self,
        w: int,
        h: int,
        dpr: float,
        layout: _PlotLayout,
        state: _PlotRenderState,
    ) -> QPixmap:
        t = self._theme
        bounds_sig = tuple(
            tuple((k, bmap[k]) for k in pk)
            for pk, bmap in zip(self._panes, layout.pane_bounds_list, strict=True)
        )
        bg_key: tuple[object, ...] = (
            w,
            h,
            round(dpr, 2),
            t.name,
            round(current_ui_scale(), 2),
            self._panes,
            self._y_mode,
            round(layout.left_pad, 2),
            round(layout.right_pad, 2),
            bounds_sig,
            tuple((k, self._units.get(k, "")) for p in self._panes for k in p),
            tuple((k, self._thresholds.get(k, ())) for p in self._panes for k in p),
            tuple((k, self._inactive.get(k, "")) for p in self._panes for k in p),
        )
        if self._bg_pixmap is not None and self._bg_key == bg_key:
            return self._bg_pixmap

        pw = max(1, round(w * dpr))
        ph = max(1, round(h * dpr))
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
        paint_background_layer(painter, layout, state)
        painter.end()
        self._bg_pixmap = pm
        self._bg_key = bg_key
        return pm

    def _decimate_series(
        self,
        win: SeriesWindow,
        key: str,
        vals: tuple[float | None, ...] | array[float],
        max_pts: int,
        *,
        dirty_t_start: float | None = None,
    ) -> tuple[Sequence[float], Sequence[float | None]]:
        dec_key = (key, max_pts)
        cached_dec = self._dec_cache.get(dec_key)
        if cached_dec is not None:
            return cached_dec
        provider = win.decimate_provider
        res: tuple[Sequence[float], Sequence[float | None]]
        dec_fn = (
            getattr(provider[0], "decimate_anchored", None)
            if isinstance(provider, tuple) and len(provider) == 2
            else None
        )
        if callable(dec_fn) and isinstance(provider, tuple):
            res = cast(
                "tuple[Sequence[float], Sequence[float | None]]",
                dec_fn(key, win.t_start, win.t_end, max_pts, virtual_engine=provider[1]),
            )
            if dirty_t_start is None:
                self._dec_cache[dec_key] = res
            return res
        if dirty_t_start is not None:
            return decimate_minmax_anchored_tail(
                win.times,
                vals,
                max_pts,
                win.t_start,
                win.t_end,
                dirty_t_start=dirty_t_start,
            )
        res = decimate_minmax_anchored(win.times, vals, max_pts, win.t_start, win.t_end)
        self._dec_cache[dec_key] = res
        return res

    def _draw_pane_traces(  # noqa: PLR0913, PLR0917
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

            dec_t, dec_v = self._decimate_series(
                win, key, vals, max_pts, dirty_t_start=dirty_t_start
            )
            n_pts = len(dec_t)
            if n_pts < 2:
                continue
            start_i = (
                max(0, bisect_left(dec_t, dirty_t_start) - 2) if dirty_t_start is not None else 0
            )
            trace_col = self._colors.get(key, cyan_col)
            run: list[QPointF] = []
            append_pt = run.append
            for idx in range(start_i, n_pts):
                val = dec_v[idx]
                if val is None or math.isnan(val):
                    if len(run) >= 2:
                        _draw_crisp_polyline(painter, run, trace_col, 1.45, dpr)
                    run.clear()
                    continue
                dx = (dec_t[idx] - t0_win) * inv_dt
                px = p_left + (0.0 if dx < 0.0 else min(dx, p_w))
                dy = (val - lo) * inv_span
                py = p_bottom - (0.0 if dy < 0.0 else min(dy, p_h))
                append_pt(QPointF(px, py))
            if len(run) >= 2:
                _draw_crisp_polyline(painter, run, trace_col, 1.45, dpr)

    def _try_scroll_traces_pixmap(
        self,
        pm: QPixmap,
        layout: _PlotLayout,
        win: SeriesWindow,
        size: tuple[int, int, float],
    ) -> bool:
        w, h, dpr = size
        pw = max(1, round(w * dpr))
        ph = max(1, round(h * dpr))
        p0 = layout.pane_rects[0]
        p_left = p0.left()
        p_w = p0.width()
        window_span = win.t_end - win.t_start
        if self._traces_t_end is None or win.t_end < self._traces_t_end - 1e-9:
            return False
        pixel_dt = window_span / max(1.0, p_w * dpr)
        shift_phys = math.floor((win.t_end - self._traces_t_end) / pixel_dt)
        max_shift = max(4, int(p_w * dpr * 0.25))
        if shift_phys == 0:
            return True
        if not (1 <= shift_phys <= max_shift):
            return False

        clip_x_phys = max(0, math.floor(p_left * dpr))
        clip_r_phys = min(pw, math.ceil((p_left + p_w) * dpr))
        clip_w_phys = max(1, clip_r_phys - clip_x_phys)
        pm.scroll(-shift_phys, 0, QRect(clip_x_phys, 0, clip_w_phys, ph))

        max_pts = max(32, min(640, int(p_w * 0.7)))
        new_t_end = self._traces_t_end + shift_phys * pixel_dt
        new_t_start = new_t_end - window_span
        bin_px = p_w / max(1.0, max_pts * 0.5)
        dirty_w = min(p_w, max(shift_phys / dpr, bin_px) + 3.0)
        dirty_left = max(p_left, math.floor((p_left + p_w - dirty_w) * dpr) / dpr)
        dirty_t_start = new_t_start + ((dirty_left - p_left) / p_w) * window_span
        inv_dt = p_w / window_span
        cyan_col = QColor(self._theme.cyan)

        painter = QPainter(pm)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        painter.fillRect(
            QRectF(dirty_left, 0.0, p_left + p_w - dirty_left + 1.0, float(h)),
            Qt.GlobalColor.transparent,
        )
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        for pane_keys, plot_rect, bounds_by_key in zip(
            self._panes, layout.pane_rects, layout.pane_bounds_list, strict=True
        ):
            painter.save()
            painter.setClipRect(
                QRectF(dirty_left, plot_rect.top(), p_left + p_w - dirty_left, plot_rect.height())
            )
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
        return True

    def _ensure_traces_pixmap(
        self,
        w: int,
        h: int,
        dpr: float,
        layout: _PlotLayout,
    ) -> QPixmap:
        t = self._theme
        win = self._window
        pw = max(1, round(w * dpr))
        ph = max(1, round(h * dpr))
        p0 = layout.pane_rects[0]
        p_left = p0.left()
        p_w = p0.width()
        window_span = (win.t_end - win.t_start) if win is not None else 0.0
        has_gaps = bool(win.gaps) if win is not None else False
        bounds_sig = tuple(
            tuple((k, bmap[k]) for k in pk)
            for pk, bmap in zip(self._panes, layout.pane_bounds_list, strict=True)
        )
        layout_key: tuple[object, ...] = (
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
            tuple(
                (k, self._colors[k].rgba() if k in self._colors else 0)
                for p in self._panes
                for k in p
            ),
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

        if (
            win is not None
            and window_span > 0.0
            and not has_gaps
            and self._traces_layout_key == layout_key
            and self._try_scroll_traces_pixmap(pm, layout, win, (w, h, dpr))
        ):
            return pm

        pm.fill(Qt.GlobalColor.transparent)
        if win is not None and window_span > 0.0:
            cyan_col = QColor(t.cyan)
            max_pts = max(32, min(640, int(p_w * 0.7)))
            painter = QPainter(pm)
            if has_gaps:
                gap_col = QColor(t.amber)
                gap_col.setAlpha(36)
                for plot_rect in layout.pane_rects:
                    p_top = plot_rect.top()
                    p_h = plot_rect.height()
                    for g0, g1 in win.gaps:
                        gx0 = time_to_x(win, g0, plot_rect)
                        gx1 = time_to_x(win, g1, plot_rect)
                        if gx1 > gx0:
                            painter.fillRect(QRectF(gx0, p_top, gx1 - gx0, p_h), gap_col)
            inv_dt = p_w / window_span
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
            for pane_keys, plot_rect, bounds_by_key in zip(
                self._panes, layout.pane_rects, layout.pane_bounds_list, strict=True
            ):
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

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        t = self._theme
        w, h = self.width(), self.height()
        if not self._panes or w <= 24 or h <= 24:
            self._pane_rects = []
            self._legend_hits = []
            self._held_bounds.clear()
            self._bounds_cache.clear()
            painter.fillRect(event.rect(), QColor(t.cell))
            painter.setPen(QColor(t.muted))
            painter.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter, "Drop channels here to plot"
            )
            painter.end()
            return

        dpr = max(1.0, float(self.devicePixelRatioF()))
        layout = self._compute_layout(w, h)
        state = self._render_state()
        bg_pm = self._ensure_bg_pixmap(w, h, dpr, layout, state)
        traces_pm = self._ensure_traces_pixmap(w, h, dpr, layout)
        dirty = event.rect().intersected(self.rect())
        if dirty == self.rect() or dirty.isEmpty():
            painter.drawPixmap(0, 0, bg_pm)
            painter.drawPixmap(0, 0, traces_pm)
        else:
            src_dirty = QRect(
                round(dirty.x() * dpr),
                round(dirty.y() * dpr),
                round(dirty.width() * dpr),
                round(dirty.height() * dpr),
            )
            painter.drawPixmap(dirty, bg_pm, src_dirty)
            painter.drawPixmap(dirty, traces_pm, src_dirty)

        self._legend_hits = paint_legend_layer(painter, layout, state)
        if state.window is None:
            painter.end()
            return
        paint_replay_and_time_axis(painter, layout, state)
        if self._hover_pos is not None:
            paint_hover_overlay(painter, layout, state, self._hover_pos, (w, h))
        painter.end()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._hover_pos = event.position()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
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
                        self.seek_requested.emit(x_to_time(self._window, pos.x(), rect))
                        event.accept()
                        return
        super().mousePressEvent(event)
