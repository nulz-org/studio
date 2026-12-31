"""Delegate and formatting helpers for ChannelTableWidgetCard."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QStyledItemDelegate, QStyleOptionViewItem, QWidget

from nulz.channels import bank_part
from nulz.events import SparklineData
from nulz.qt_ui.theme import DARK_THEME, MONO_FONT_FAMILIES, ThemeTokens, scaled_px
from nulz.qt_ui.widgets.time_plot import _draw_crisp_polyline

_BANK_SUFFIX_RE = re.compile(
    r"(?:\s*(?:\(\s*)?(?:bank\s*[12]|b[12])(?:\s*\))?|\s+[01])$",
    re.IGNORECASE,
)


@lru_cache(maxsize=32)
def _mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(9, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _clean_paired_label(label1: str, fallback: str) -> str:
    cleaned = _BANK_SUFFIX_RE.sub("", label1.strip()).strip()
    return cleaned or fallback


def _needed_column_width(
    text: str,
    *,
    header: str,
    fm: QFontMetricsF,
    is_value_font: bool,
) -> int:
    pad = scaled_px(20) if is_value_font else scaled_px(14)
    max_w = (
        scaled_px(320)
        if header == "Value"
        else (scaled_px(180) if header in {"B1", "B2"} else scaled_px(140))
    )
    min_w = scaled_px(34) if header == "Unit" else 0
    return min(max_w, max(min_w, math.ceil(fm.horizontalAdvance(text)) + pad))


def _base_column_widths(*, show_header: bool) -> dict[str, int]:
    return {
        "Signal": scaled_px(120),
        "Value": scaled_px(60),
        "B1": scaled_px(54),
        "B2": scaled_px(54),
        "Min": scaled_px(48),
        "Max": scaled_px(48),
        "Mean": scaled_px(48),
        "Trend": scaled_px(60),
        "Unit": scaled_px(38) if show_header else scaled_px(8),
    }


def _plan_table_rows(
    ids: tuple[str, ...],
    catalog: object | None,
    *,
    paired: bool,
) -> list[tuple[str, str, str | None]]:
    label_fn = getattr(catalog, "label_for", None)
    labels = {k: (label_fn(k) if callable(label_fn) else k) for k in ids}
    if not paired:
        return [(labels[k], k, None) for k in ids]
    bank_lookup: dict[tuple[str, int], str] = {}
    for k in ids:
        part = bank_part(k, labels[k])
        if part is not None:
            bank_lookup[(part[0], part[1])] = k
    consumed: set[str] = set()
    rows: list[tuple[str, str, str | None]] = []
    for k in ids:
        if k in consumed:
            continue
        lbl = labels[k]
        part = bank_part(k, lbl)
        if part is not None and part[1] == 1 and (part[0], 2) in bank_lookup:
            k2 = bank_lookup[(part[0], 2)]
            consumed.add(k)
            consumed.add(k2)
            rows.append((_clean_paired_label(lbl, part[0]), k, k2))
        elif part is not None and part[1] == 2 and (part[0], 1) in bank_lookup:
            continue
        else:
            consumed.add(k)
            rows.append((lbl, k, None))
    return rows


def _measure_signal_width(
    rows: list[tuple[str, str, str | None]],
    font: QFont,
) -> int:
    if not rows:
        return 0
    fm = QFontMetricsF(font)
    pad = scaled_px(20)
    return max(math.ceil(fm.horizontalAdvance(lbl)) + pad for lbl, _k1, _k2 in rows)


def _compute_fitted_column_widths(
    *,
    vp_w: int,
    desired_signal_w: int,
    target_non_signal: dict[int, int],
    has_user_resizes: bool,
    min_section_w: int = 8,
) -> dict[int, int]:
    """Compute column widths fitting ``vp_w`` while respecting ``min_section_w``."""
    n_cols = len(target_non_signal) + 1
    avail = max(40, vp_w - 2)
    sec_min = max(1, int(min_section_w))
    widths = {c: max(sec_min, int(w)) for c, w in target_non_signal.items()}
    other_w = sum(widths.values())
    sig_desired = max(scaled_px(56), sec_min, desired_signal_w)
    if not has_user_resizes and n_cols > 1 and sig_desired + other_w > avail:
        min_sig = min(sig_desired, max(scaled_px(56), sec_min, int(avail * 0.42)))
        budget_other = max(0, avail - min_sig)
        if other_w > budget_other and other_w > 0:
            soft_floor = max(sec_min, scaled_px(24))
            floor_by_col = {c: max(sec_min, min(widths[c], soft_floor)) for c in range(1, n_cols)}
            floor_sum = sum(floor_by_col.values())
            if budget_other >= floor_sum:
                extra_budget = budget_other - floor_sum
                extra_want = sum(max(0, widths[c] - floor_by_col[c]) for c in range(1, n_cols))
                if extra_want > 0:
                    for c in range(1, n_cols):
                        want_c = max(0, widths[c] - floor_by_col[c])
                        widths[c] = floor_by_col[c] + int(extra_budget * (want_c / extra_want))
                else:
                    widths = dict(floor_by_col)
            else:
                hard_sum = sec_min * (n_cols - 1)
                rem = max(0, budget_other - hard_sum)
                want_over_hard = sum(max(0, widths[c] - sec_min) for c in range(1, n_cols))
                if want_over_hard > 0 and rem > 0:
                    for c in range(1, n_cols):
                        widths[c] = sec_min + int(
                            rem * (max(0, widths[c] - sec_min) / want_over_hard)
                        )
                else:
                    for c in range(1, n_cols):
                        widths[c] = sec_min
        other_w = sum(widths.values())
    widths[0] = max(min(48, sec_min) if avail - other_w < 48 else 48, sec_min, avail - other_w)
    return widths


def _fmt(val: object, digits: int, *, hexadecimal: bool = False) -> str:
    if val is None:
        return "--"
    if isinstance(val, str):
        return "N/A" if (len(val) > 18 and val.lower().startswith("not observed")) else val
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return str(val)
    if not math.isfinite(val):
        return "--"
    if hexadecimal:
        return f"0x{int(val):02X}"
    return f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}"


@dataclass(frozen=True)
class _CellStyle:
    fg: QColor
    font: QFont | None = None
    align: Qt.AlignmentFlag | None = None
    alert: bool | None = None


@dataclass(frozen=True)
class _RowFlags:
    paired: bool
    show_minmax: bool
    show_mean: bool
    show_spark: bool


def _headers_for_flags(flags: _RowFlags) -> tuple[str, ...]:
    headers_list = ["Signal"]
    if flags.paired:
        headers_list.extend(["B1", "B2"])
    else:
        headers_list.append("Value")
    if flags.show_minmax:
        headers_list.extend(["Min", "Max"])
    if flags.show_mean:
        headers_list.append("Mean")
    if flags.show_spark:
        headers_list.append("Trend")
    headers_list.append("Unit")
    return tuple(headers_list)


@dataclass(frozen=True)
class _RowSparkParams:
    lo: float
    span: float
    size: tuple[int, int]
    color: QColor
    dpr: float


def _draw_row_spark_runs(
    painter: QPainter,
    series: SparklineData | tuple[float | None, ...],
    params: _RowSparkParams,
) -> None:
    sw_i, sh_i = params.size
    lo = params.lo
    span = params.span
    color = params.color
    dpr = params.dpr
    inv_span = max(1.0, sh_i - 2.0) / span
    sw = float(sw_i)
    bottom = float(sh_i) - 1.0
    run: list[QPointF] = []
    append_pt = run.append
    if isinstance(series, SparklineData) and series.t_end > series.t_start:
        t0 = series.t_start
        inv_dt = sw / (series.t_end - t0)
        for ts, val in zip(series.times, series.values, strict=False):
            if val is None or math.isnan(val):
                if len(run) >= 2:
                    _draw_crisp_polyline(painter, run, color, 1.3, dpr)
                run.clear()
                continue
            dx = (ts - t0) * inv_dt
            px = 0.0 if dx < 0.0 else min(dx, sw)
            py = bottom - (val - lo) * inv_span
            append_pt(QPointF(px, py))
    else:
        vals = series.values if isinstance(series, SparklineData) else series
        inv_n = sw / max(1, len(vals) - 1)
        for idx, val in enumerate(vals):
            if val is None or math.isnan(val):
                if len(run) >= 2:
                    _draw_crisp_polyline(painter, run, color, 1.3, dpr)
                run.clear()
                continue
            px = idx * inv_n
            py = bottom - (val - lo) * inv_span
            append_pt(QPointF(px, py))
    if len(run) >= 2:
        _draw_crisp_polyline(painter, run, color, 1.3, dpr)


class _SignalRowDelegate(QStyledItemDelegate):
    """Paints thin horizontal row dividers, 2px left alert bars, and optional sparklines."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme: ThemeTokens = DARK_THEME
        self._divider_pen = QPen(QColor(DARK_THEME.thin), 1.0)
        self._alert_color = QColor(DARK_THEME.red)
        self._cyan_color = QColor(DARK_THEME.cyan)
        self._spark_col: int = -1
        self._alerts: dict[int, bool] = {}
        self._sparklines: dict[
            int, tuple[QColor, SparklineData | tuple[float | None, ...], float, float]
        ] = {}
        self._spark_pixmaps: dict[int, tuple[tuple[object, ...], QPixmap]] = {}

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._divider_pen = QPen(QColor(theme.thin), 1.0)
        self._alert_color = QColor(theme.red)
        self._cyan_color = QColor(theme.cyan)

    def set_spark_col(self, col: int) -> None:
        self._spark_col = int(col)

    def set_row_alert(self, row: int, *, alerted: bool) -> None:
        self._alerts[row] = bool(alerted)

    def set_row_sparkline(
        self,
        row: int,
        color: QColor,
        series: SparklineData | tuple[float | None, ...],
    ) -> None:
        vals = series.values if isinstance(series, SparklineData) else series
        if not vals or len(vals) < 2:
            self._sparklines.pop(row, None)
            return
        lo = math.inf
        hi = -math.inf
        cnt = 0
        for v in vals:
            if v is not None and not math.isnan(v):
                lo = min(lo, v)
                hi = max(hi, v)
                cnt += 1
        if cnt < 2:
            self._sparklines.pop(row, None)
            return
        raw_span = hi - lo
        pad = max(0.5, abs(lo) * 0.05) if raw_span <= 1e-9 else raw_span * 0.08
        lo -= pad
        hi += pad
        span = (hi - lo) if hi > lo else 1.0
        self._sparklines[row] = (color, series, lo, span)

    def clear_row_state(self) -> None:
        self._alerts.clear()
        self._sparklines.clear()
        self._spark_pixmaps.clear()

    def _get_spark_pixmap(self, row: int, sw_i: int, sh_i: int, dpr: float) -> QPixmap | None:
        entry = self._sparklines.get(row)
        if entry is None:
            return None
        qcol, series, lo, span = entry
        is_timed = isinstance(series, SparklineData)
        vals = series.values if is_timed else series
        v0 = vals[0] if vals else None
        v1 = vals[-1] if vals else None
        s_sig = (
            len(vals),
            round(series.t_start, 3) if is_timed else id(series),
            round(series.t_end, 3) if is_timed else 0,
            None if (v0 is None or math.isnan(v0)) else v0,
            None if (v1 is None or math.isnan(v1)) else v1,
        )
        pm_key: tuple[object, ...] = (
            sw_i,
            sh_i,
            round(dpr, 2),
            qcol.rgba(),
            round(lo, 4),
            round(span, 4),
            s_sig,
        )
        cached_pm = self._spark_pixmaps.get(row)
        if cached_pm is not None and cached_pm[0] == pm_key:
            return cached_pm[1]
        pw = max(1, round(sw_i * dpr))
        ph = max(1, round(sh_i * dpr))
        pm = (
            cached_pm[1]
            if (
                cached_pm is not None
                and cached_pm[1].width() == pw
                and cached_pm[1].height() == ph
                and round(cached_pm[1].devicePixelRatio(), 2) == round(dpr, 2)
            )
            else QPixmap(pw, ph)
        )
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        sp = QPainter(pm)
        sp.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        _draw_row_spark_runs(
            sp,
            series,
            _RowSparkParams(
                lo=lo,
                span=span,
                size=(sw_i, sh_i),
                color=qcol,
                dpr=dpr,
            ),
        )
        sp.end()
        self._spark_pixmaps[row] = (pm_key, pm)
        return pm

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        super().paint(painter, option, index)
        rect = option.rect
        col = index.column()
        row = index.row()

        painter.setPen(self._divider_pen)
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        if col == 0 and self._alerts.get(row, False):
            painter.fillRect(rect.left(), rect.top(), 2, rect.height(), self._alert_color)

        if col == self._spark_col:
            srect = rect.adjusted(4, 3, -4, -3)
            sw_i = srect.width()
            sh_i = srect.height()
            if sw_i > 4 and sh_i > 4:
                dpr = max(1.0, float(painter.device().devicePixelRatioF()))
                pm = self._get_spark_pixmap(row, sw_i, sh_i, dpr)
                if pm is not None:
                    painter.drawPixmap(srect.left(), srect.top(), pm)
