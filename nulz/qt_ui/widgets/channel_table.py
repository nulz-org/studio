"""Channel table widget matching the prototype's clean borderless signal rows."""

from __future__ import annotations

from functools import lru_cache
import math
import re
import time
import zlib

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHeaderView,
    QMenu,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import bank_part, eval_alert_rule
from tools.can_dashboard.events import ChannelStats, SparklineData
from tools.can_dashboard.qt_ui.card_base import base_metric_value
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    current_ui_scale,
    scaled_px,
)
from tools.can_dashboard.qt_ui.widgets.time_plot import _draw_crisp_polyline
from tools.can_dashboard.workspace import WidgetSpec

SPARKLINE_ROLE = Qt.ItemDataRole.UserRole + 10
COLOR_ROLE = Qt.ItemDataRole.UserRole + 11
ALERT_ROLE = Qt.ItemDataRole.UserRole + 12
STATS_CACHE_SECONDS = 0.25
SPARK_CACHE_SECONDS = 0.20

_BANK_SUFFIX_RE = re.compile(r"\s*(?:bank\s*[12]|b[12])$", re.IGNORECASE)


@lru_cache(maxsize=32)
def _mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(9, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _clean_paired_label(label1: str, fallback: str) -> str:
    cleaned = _BANK_SUFFIX_RE.sub("", label1.strip()).strip()
    return cleaned if cleaned else fallback


def _fmt(val, digits: int, hexadecimal: bool = False) -> str:
    if val is None:
        return "--"
    if isinstance(val, str):
        if len(val) > 18 and val.lower().startswith("not observed"):
            return "N/A"
        return val
    if isinstance(val, (int, float)) and not math.isfinite(val):
        return "--"
    if hexadecimal:
        return f"0x{int(val):02X}"
    return f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}"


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
        self._sparklines: dict[int, tuple[QColor, SparklineData | tuple[float | None, ...], float, float]] = {}
        self._spark_pixmaps: dict[int, tuple[tuple, QPixmap]] = {}

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._divider_pen = QPen(QColor(theme.thin), 1.0)
        self._alert_color = QColor(theme.red)
        self._cyan_color = QColor(theme.cyan)

    def set_spark_col(self, col: int) -> None:
        self._spark_col = int(col)

    def set_row_alert(self, row: int, alerted: bool) -> None:
        self._alerts[row] = bool(alerted)

    def set_row_sparkline(self, row: int, color: QColor, series: SparklineData | tuple[float | None, ...]) -> None:
        vals = series.values if isinstance(series, SparklineData) else series
        if not vals or len(vals) < 2:
            self._sparklines.pop(row, None)
            return
        lo = math.inf
        hi = -math.inf
        cnt = 0
        for v in vals:
            if v is not None and v == v:
                if v < lo:
                    lo = v
                if v > hi:
                    hi = v
                cnt += 1
        if cnt < 2:
            self._sparklines.pop(row, None)
            return
        raw_span = hi - lo
        if raw_span <= 1e-9:
            pad = max(0.5, abs(lo) * 0.05)
            lo -= pad
            hi += pad
        else:
            pad = raw_span * 0.08
            lo -= pad
            hi += pad
        span = (hi - lo) if hi > lo else 1.0
        self._sparklines[row] = (color, series, lo, span)

    def clear_row_state(self) -> None:
        self._alerts.clear()
        self._sparklines.clear()
        self._spark_pixmaps.clear()

    def paint(self, painter: QPainter, option, index) -> None:
        super().paint(painter, option, index)
        rect = option.rect
        col = index.column()
        row = index.row()

        painter.setPen(self._divider_pen)
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        if col == 0 and self._alerts.get(row):
            painter.fillRect(rect.left(), rect.top(), 2, rect.height(), self._alert_color)

        if col == self._spark_col:
            entry = self._sparklines.get(row)
            if entry is not None:
                qcol, series, lo, span = entry
                srect = rect.adjusted(4, 3, -4, -3)
                sw_i = srect.width()
                sh_i = srect.height()
                if sw_i > 4 and sh_i > 4:
                    dpr = max(1.0, float(painter.device().devicePixelRatioF()))
                    is_timed = isinstance(series, SparklineData)
                    vals = series.values if is_timed else series
                    s_sig = (
                        len(vals),
                        round(series.t_start, 3) if is_timed else id(series),
                        round(series.t_end, 3) if is_timed else 0,
                        vals[0] if vals else None,
                        vals[-1] if vals else None,
                    )
                    pm_key = (sw_i, sh_i, round(dpr, 2), qcol.rgba(), round(lo, 4), round(span, 4), s_sig)
                    cached_pm = self._spark_pixmaps.get(row)
                    if cached_pm is not None and cached_pm[0] == pm_key:
                        pm = cached_pm[1]
                    else:
                        pw = max(1, int(round(sw_i * dpr)))
                        ph = max(1, int(round(sh_i * dpr)))
                        pm = cached_pm[1] if (
                            cached_pm is not None
                            and cached_pm[1].width() == pw
                            and cached_pm[1].height() == ph
                            and round(cached_pm[1].devicePixelRatio(), 2) == round(dpr, 2)
                        ) else QPixmap(pw, ph)
                        pm.setDevicePixelRatio(dpr)
                        pm.fill(Qt.GlobalColor.transparent)
                        sp = QPainter(pm)
                        sp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                        inv_span = max(1.0, sh_i - 2.0) / span
                        sw = float(sw_i)
                        bottom = float(sh_i) - 1.0
                        run: list[QPointF] = []
                        append_pt = run.append
                        if is_timed and series.t_end > series.t_start:
                            t0 = series.t_start
                            inv_dt = sw / (series.t_end - t0)
                            for ts, val in zip(series.times, vals):
                                if val is None or val != val:
                                    if len(run) >= 2:
                                        _draw_crisp_polyline(sp, run, qcol, 1.3, dpr)
                                    run.clear()
                                    continue
                                dx = (ts - t0) * inv_dt
                                px = 0.0 if dx < 0.0 else (sw if dx > sw else dx)
                                py = bottom - (val - lo) * inv_span
                                append_pt(QPointF(px, py))
                        else:
                            inv_n = sw / max(1, len(vals) - 1)
                            for idx, val in enumerate(vals):
                                if val is None or val != val:
                                    if len(run) >= 2:
                                        _draw_crisp_polyline(sp, run, qcol, 1.3, dpr)
                                    run.clear()
                                    continue
                                px = idx * inv_n
                                py = bottom - (val - lo) * inv_span
                                append_pt(QPointF(px, py))
                        if len(run) >= 2:
                            _draw_crisp_polyline(sp, run, qcol, 1.3, dpr)
                        sp.end()
                        self._spark_pixmaps[row] = (pm_key, pm)
                    painter.drawPixmap(srect.left(), srect.top(), pm)


class ChannelTableWidgetCard(WidgetCardBase):
    """Multi-channel table widget with Pair B1/B2, Min/Max, 250 ms cached Mean, and sparklines."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_stats_at: float = -1.0
        self._last_spark_at: float = -1.0
        self._last_spark_sig: tuple | None = None
        self._spark_cache: dict[str, SparklineData | tuple[float | None, ...]] = {}
        self._last_refresh_bucket: int = -1
        self._phase_offset: float = (zlib.crc32(spec.id.encode("utf-8")) % 5) * 0.033
        self._last_refresh_at: float = -1.0
        self._last_refresh_sig: tuple | None = None
        self._stats_cache: dict[str, ChannelStats] = {}
        self._delegate = _SignalRowDelegate(self)
        self._last_headers: tuple[str, ...] = ()
        self._last_show_header: bool | None = None
        self._last_row_h: int = -1
        self._col_widths: dict[int, int] = {}
        self._user_resized_cols: set[int] = set()
        self._programmatic_resize: bool = False
        self._rows_plan_key: tuple | None = None
        self._rows_plan: list[tuple[str, str, str | None]] = []
        self._cell_cache: dict[tuple[int, int], tuple] = {}
        self._sync_scaled_fonts()

        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 3, self.body)
        self.table.setFrameShape(QFrame.Shape.NoFrame)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setShowGrid(False)
        self.table.setItemDelegate(self._delegate)
        self._lazy_batch_active = False
        self._lazy_updates_disabled = False
        self._col_widths_dirty = False
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.horizontalHeader().sectionResized.connect(self._on_section_resized)
        self.table.setStyleSheet(
            f"QTableWidget {{ border: none; background-color: {DARK_THEME.surface}; }} "
            "QTableWidget::item { padding: 0 3px; border: none; }"
        )
        self.table.viewport().setAutoFillBackground(True)
        layout.addWidget(self.table)

    def _fit_signal_col_width(self) -> None:
        if 0 in self._user_resized_cols or self.table.columnCount() <= 0:
            return
        vp_w = self.table.viewport().width()
        if vp_w <= 0:
            return
        n_cols = self.table.columnCount()
        other_w = sum(self.table.columnWidth(c) for c in range(1, n_cols))
        avail = max(40, vp_w - 2)
        if not self._user_resized_cols and n_cols > 1 and other_w + 56 > avail:
            # Shrink non-signal columns proportionally so no horizontal scrollbar appears.
            target_other = max(24 * (n_cols - 1), avail - 56)
            scale = target_other / max(1, other_w)
            self._programmatic_resize = True
            try:
                new_other = 0
                for c in range(1, n_cols):
                    w_c = max(24, int(self.table.columnWidth(c) * scale))
                    self.table.setColumnWidth(c, w_c)
                    self._col_widths[c] = w_c
                    new_other += w_c
                other_w = new_other
            finally:
                self._programmatic_resize = False
        sig_w = max(48, avail - other_w)
        if abs(self.table.columnWidth(0) - sig_w) > 1:
            self._programmatic_resize = True
            try:
                self.table.setColumnWidth(0, sig_w)
                self._col_widths[0] = sig_w
            finally:
                self._programmatic_resize = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_signal_col_width()

    def _on_section_resized(self, logical_index: int, _old: int, new_size: int) -> None:
        if self._programmatic_resize:
            return
        self._user_resized_cols.add(logical_index)
        self._col_widths[logical_index] = new_size
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    def _sync_scaled_fonts(self) -> None:
        self._val_font = _mono_font(scaled_px(12), bold=True)
        self._unit_font = _mono_font(scaled_px(10), bold=False)
        self._val_fm_w = max(7.6 * current_ui_scale(), QFontMetricsF(self._val_font).horizontalAdvance("0") * 1.06)
        self._unit_fm_w = max(6.4 * current_ui_scale(), QFontMetricsF(self._unit_font).horizontalAdvance("m") * 1.06)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._sync_scaled_fonts()
        self._delegate.set_theme(theme)
        self.table.setStyleSheet(
            f"QTableWidget {{ border: none; background-color: {theme.surface}; }} "
            "QTableWidget::item { padding: 0 3px; border: none; }"
        )
        self._cell_cache.clear()
        self._col_widths.clear()
        self._last_headers = ()
        self._last_row_h = -1
        self._last_refresh_sig = None
        self._last_refresh_bucket = -1
        self.table.viewport().update()

    def _flag_enabled(self, primary: str, *aliases: str) -> bool:
        opts = self.spec.options
        if primary in opts:
            return bool(opts[primary])
        for alias in aliases:
            if alias in opts:
                return bool(opts[alias])
        return False

    def extra_menu_actions(self, menu: QMenu) -> None:
        items = (
            ("paired", (), "Pair B1 / B2"),
            ("extrema", ("minMax", "show_min_max"), "Min / Max"),
            ("mean", ("show_mean",), "Mean"),
            ("history", ("sparkline", "show_sparkline"), "History sparkline"),
        )
        for opt_key, aliases, label in items:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(self._flag_enabled(opt_key, *aliases))
            act.triggered.connect(
                lambda _checked=False, k=opt_key, al=aliases: self._toggle_option(k, al)
            )
        if self.spec.ids:
            menu.addSeparator()
            menu.addAction(
                "Channel color...",
                lambda: self.color_pick_requested.emit(self.spec.ids[0]),
            )

    def _toggle_option(self, key: str, aliases: tuple[str, ...] = ()) -> None:
        opts = dict(self.spec.options)
        cur = self._flag_enabled(key, *aliases)
        for alias in aliases:
            opts.pop(alias, None)
        opts[key] = not cur
        self.options_updated.emit(self.spec.id, opts)

    def _on_cell_clicked(self, row: int, col: int) -> None:
        if col == 0 and 0 <= row < len(self._rows_plan):
            _lbl, k1, _k2 = self._rows_plan[row]
            self.color_pick_requested.emit(k1)

    def _on_table_context_menu(self, pos: QPoint) -> None:
        row = self.table.rowAt(pos.y())
        if not (0 <= row < len(self._rows_plan)):
            return
        lbl, k1, k2 = self._rows_plan[row]
        menu = QMenu(self)
        if k2 is not None:
            menu.addAction(
                f"Color: {lbl} B1...",
                lambda k=k1: self.color_pick_requested.emit(k),
            )
            menu.addAction(
                f"Color: {lbl} B2...",
                lambda k=k2: self.color_pick_requested.emit(k),
            )
        else:
            menu.addAction(
                f"Channel color ({lbl})...",
                lambda k=k1: self.color_pick_requested.emit(k),
            )
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _row_alert(self, key: str, value) -> bool:
        for rule in self.spec.alerts:
            if rule.channel in ("*", key) and eval_alert_rule(rule, value):
                return True
        return False

    def _build_rows_plan(self, ctx: WidgetRenderContext) -> list[tuple[str, str, str | None]]:
        """Return list of ``(display_label, key1, key2_or_None)`` honoring Pair B1/B2."""
        paired = bool(self.spec.options.get("paired", False))
        plan_key = (self.spec.ids, paired, id(ctx.catalog))
        if plan_key == self._rows_plan_key:
            return self._rows_plan
        ids = list(self.spec.ids)
        if not paired:
            rows = [
                (
                    ctx.catalog.label_for(k) if ctx.catalog is not None else k,
                    k,
                    None,
                )
                for k in ids
            ]
        else:
            consumed: set[str] = set()
            bank_lookup: dict[tuple[str, int], str] = {}
            for k in ids:
                lbl = ctx.catalog.label_for(k) if ctx.catalog is not None else k
                part = bank_part(k, lbl)
                if part is not None:
                    bank_lookup[(part[0], part[1])] = k

            rows = []
            for k in ids:
                if k in consumed:
                    continue
                lbl = ctx.catalog.label_for(k) if ctx.catalog is not None else k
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
        self._rows_plan_key = plan_key
        self._rows_plan = rows
        return rows

    def _configure_columns(self, headers: tuple[str, ...], *, show_header: bool) -> None:
        if self._last_headers != headers:
            self._last_headers = headers
            self._cell_cache.clear()
            self._col_widths.clear()
            self._user_resized_cols.clear()
            self.table.clearContents()
            self.table.setColumnCount(len(headers))
            self.table.setHorizontalHeaderLabels(list(headers))
            hdr = self.table.horizontalHeader()
            hdr.setStretchLastSection(False)
            hdr.setMinimumSectionSize(28)
            base_widths = {
                "Signal": 120,
                "Value": 60,
                "B1": 54,
                "B2": 54,
                "Min": 48,
                "Max": 48,
                "Mean": 48,
                "Trend": 60,
                "Unit": 38,
            }
            self._programmatic_resize = True
            try:
                for col in range(len(headers)):
                    w_init = base_widths.get(headers[col], 52)
                    hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
                    self.table.setColumnWidth(col, w_init)
                    self._col_widths[col] = w_init
            finally:
                self._programmatic_resize = False
            self._fit_signal_col_width()
            self._last_show_header = None
        if self._last_show_header != show_header:
            self._last_show_header = show_header
            self.table.horizontalHeader().setVisible(show_header)
            if show_header:
                self.table.horizontalHeader().setFixedHeight(20)
                for col, htext in enumerate(headers):
                    item = self.table.horizontalHeaderItem(col)
                    if item is not None:
                        align = (
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                            if col == 0 or htext == "Unit"
                            else Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                        )
                        item.setTextAlignment(align)

    def _ensure_cell(self, row: int, col: int) -> QTableWidgetItem:
        item = self.table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            self.table.setItem(row, col, item)
        return item

    def _update_cell(
        self,
        row: int,
        col: int,
        text: str,
        fg: QColor,
        *,
        font: QFont | None = None,
        align: Qt.AlignmentFlag | None = None,
        alert: bool | None = None,
    ) -> bool:
        font_tag = 0 if font is None else (1 if font is self._val_font else 2)
        sig = (text, fg.rgba(), font_tag, int(align) if align is not None else 0, alert)
        if self._cell_cache.get((row, col)) == sig:
            return False
        self._cell_cache[(row, col)] = sig
        item = self._ensure_cell(row, col)
        if item.text() != text:
            item.setText(text)
        if item.foreground().color() != fg:
            item.setForeground(fg)
        if font is not None and item.font() != font:
            item.setFont(font)
        if align is not None and item.textAlignment() != int(align):
            item.setTextAlignment(align)
        if alert is not None and col == 0:
            self._delegate.set_row_alert(row, alert)
        # Grow auto-sized non-label columns lazily unless the user manually resized them.
        if col > 0 and text and col not in self._user_resized_cols:
            char_w = self._val_fm_w if font is self._val_font else self._unit_fm_w
            needed = min(scaled_px(140), int(math.ceil(len(text) * char_w)) + scaled_px(16))
            cur_w = self._col_widths.get(col, 0)
            if needed > cur_w:
                self._col_widths[col] = needed
                self._programmatic_resize = True
                try:
                    self.table.setColumnWidth(col, needed)
                finally:
                    self._programmatic_resize = False
                if self._lazy_batch_active:
                    self._col_widths_dirty = True
                else:
                    self._fit_signal_col_width()
        return True

    def refresh(self, ctx: WidgetRenderContext) -> None:
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        paired = self._flag_enabled("paired")
        show_minmax = self._flag_enabled("extrema", "minMax", "show_min_max")
        show_mean = self._flag_enabled("mean", "show_mean")
        show_spark = self._flag_enabled("history", "sparkline", "show_sparkline")

        now = time.monotonic()
        data_epoch = getattr(ctx.controller, "data_epoch", 0)
        player = getattr(ctx.controller, "player", None)
        replay_playing = bool(ctx.replay_active and player is not None and player.playing)
        streaming = (not ctx.replay_active) or replay_playing
        unit_system = getattr(getattr(ctx.controller, "settings", None), "unit_system", "metric")
        cat_id = id(ctx.catalog)
        cfg_sig = (
            self.spec.ids,
            paired,
            show_minmax,
            show_mean,
            show_spark,
            ctx.active_page_id,
            ctx.theme.name,
            round(current_ui_scale(), 2),
            data_epoch,
            unit_system,
            cat_id,
            self.body.height(),
            player.position if (ctx.replay_active and player is not None and not replay_playing) else None,
        )
        cfg_changed = cfg_sig != self._last_refresh_sig
        bucket = int((now + self._phase_offset) * 5.0)
        if not cfg_changed and streaming and bucket == self._last_refresh_bucket:
            return
        self._last_refresh_sig = cfg_sig
        self._last_refresh_bucket = bucket
        self._last_refresh_at = now

        headers_list = ["Signal"]
        if paired:
            headers_list.extend(["B1", "B2"])
        else:
            headers_list.append("Value")
        if show_minmax:
            headers_list.extend(["Min", "Max"])
        if show_mean:
            headers_list.append("Mean")
        if show_spark:
            headers_list.append("Trend")
        headers_list.append("Unit")

        headers = tuple(headers_list)
        self._delegate.set_spark_col(headers.index("Trend") if "Trend" in headers else -1)
        show_header = paired or show_minmax or show_mean or show_spark
        self._configure_columns(headers, show_header=show_header)

        if (show_minmax or show_mean) and (
            self._last_stats_at < 0
            or cfg_changed
            or (now - self._last_stats_at) >= STATS_CACHE_SECONDS
        ):
            self._stats_cache = ctx.controller.range_stats(self.spec.ids, window_seconds=30.0)
            self._last_stats_at = now

        spark_series_map: dict[str, SparklineData | tuple[float | None, ...]] = {}
        if show_spark and self.spec.ids:
            hist_ver = getattr(ctx.controller.history, "version", None)
            player = getattr(ctx.controller, "player", None)
            replay_pos = player.position if (ctx.replay_active and player is not None) else None
            replay_playing = bool(ctx.replay_active and player is not None and player.playing)
            sp_sig_key = (
                self.spec.ids,
                data_epoch,
                unit_system,
                cat_id,
                hist_ver,
                replay_pos,
                ctx.replay_active,
            )
            spark_due = (
                self._last_spark_at < 0
                or self._last_spark_sig is None
                or self._last_spark_sig[:4] != sp_sig_key[:4]
                or (ctx.replay_active and not replay_playing and sp_sig_key != self._last_spark_sig)
                or (now - self._last_spark_at) >= SPARK_CACHE_SECONDS
            )
            if spark_due and (hist_ver is None or sp_sig_key != self._last_spark_sig):
                self._spark_cache = ctx.controller.sparkline_windows(
                    self.spec.ids, window_seconds=30.0, max_points=48
                )
                self._last_spark_sig = sp_sig_key
                self._last_spark_at = now
            spark_series_map = self._spark_cache
        else:
            self._spark_cache = {}
            self._last_spark_sig = None

        rows_plan = self._build_rows_plan(ctx)
        if self.table.rowCount() != len(rows_plan):
            self.table.setRowCount(len(rows_plan))
            self._cell_cache.clear()
            self._delegate.clear_row_state()

        avail_h = max(60, self.body.height() - (scaled_px(20) if show_header else 0) - 2)
        if rows_plan:
            min_rh = scaled_px(18)
            max_rh = scaled_px(26)
            row_h = max(min_rh, min(max_rh, avail_h // len(rows_plan)))
            if row_h != self._last_row_h:
                self._last_row_h = row_h
                self.table.verticalHeader().setDefaultSectionSize(row_h)

        t = ctx.theme
        red_fg = QColor(t.red)
        amber_fg = QColor(t.amber)
        text_fg = QColor(t.text)
        muted_fg = QColor(t.muted)
        right_align = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        left_align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

        spark_dirty = False
        self._lazy_batch_active = True
        self._lazy_updates_disabled = False
        self._col_widths_dirty = False
        try:
            for r_idx, (label, k1, k2) in enumerate(rows_plan):
                spec1 = ctx.catalog.get(k1) if ctx.catalog is not None else None
                d1 = spec1.digits if spec1 is not None else 2
                u1 = spec1.unit if spec1 is not None else ""
                inact1 = ctx.catalog.inactive_dynamic_page(k1, ctx.active_page_id) if ctx.catalog else None
                v1 = None if inact1 else ctx.controller.metric_value(k1)
                v1_base = None if inact1 else base_metric_value(ctx.controller, k1)
                row_alert = inact1 is None and self._row_alert(k1, v1_base)

                inact2 = None
                v2 = None
                if k2 is not None:
                    inact2 = ctx.catalog.inactive_dynamic_page(k2, ctx.active_page_id) if ctx.catalog else None
                    v2 = None if inact2 else ctx.controller.metric_value(k2)
                    v2_base = None if inact2 else base_metric_value(ctx.controller, k2)
                    row_alert = row_alert or (inact2 is None and self._row_alert(k2, v2_base))

                c1_spec = ctx.colors.get(k1)
                has_color1 = bool(c1_spec and c1_spec not in ("neutral", "white"))
                c1 = ctx.theme.trace_color(c1_spec) if has_color1 else text_fg

                self._update_cell(
                    r_idx,
                    0,
                    label,
                    red_fg if row_alert else (c1 if has_color1 else text_fg),
                    alert=row_alert,
                )

                col = 1
                if inact1 is not None:
                    self._update_cell(
                        r_idx, col, f"N/A \u00b7 {inact1}", amber_fg,
                        font=self._val_font, align=right_align,
                    )
                else:
                    self._update_cell(
                        r_idx, col, _fmt(v1, d1, spec1.hexadecimal if spec1 else False),
                        red_fg if row_alert else c1,
                        font=self._val_font, align=right_align,
                    )
                col += 1

                if paired:
                    if k2 is None:
                        self._update_cell(
                            r_idx, col, "", muted_fg, font=self._val_font, align=right_align
                        )
                    elif inact2 is not None:
                        self._update_cell(
                            r_idx, col, f"N/A \u00b7 {inact2}", amber_fg,
                            font=self._val_font, align=right_align,
                        )
                    else:
                        spec2 = ctx.catalog.get(k2) if ctx.catalog is not None else None
                        d2 = spec2.digits if spec2 is not None else d1
                        c2_spec = ctx.colors.get(k2)
                        c2 = ctx.theme.trace_color(c2_spec) if (c2_spec and c2_spec not in ("neutral", "white")) else text_fg
                        self._update_cell(
                            r_idx, col, _fmt(v2, d2, spec2.hexadecimal if spec2 else False),
                            red_fg if row_alert else c2,
                            font=self._val_font, align=right_align,
                        )
                    col += 1

                st = self._stats_cache.get(k1)
                if show_minmax:
                    for stat_val in (st.minimum if st else None, st.maximum if st else None):
                        self._update_cell(
                            r_idx, col, _fmt(stat_val, d1), muted_fg,
                            font=self._val_font, align=right_align,
                        )
                        col += 1

                if show_mean:
                    self._update_cell(
                        r_idx, col, _fmt(st.mean if st else None, d1), muted_fg,
                        font=self._val_font, align=right_align,
                    )
                    col += 1

                if show_spark:
                    series = spark_series_map.get(k1, ()) if inact1 is None else ()
                    if isinstance(series, SparklineData):
                        sp_sig = ("spark", round(series.t_start, 3), round(series.t_end, 3), len(series.values), c1.rgba())
                    else:
                        sp_sig = ("spark", id(series), len(series), c1.rgba())
                    if self._cell_cache.get((r_idx, col)) != sp_sig:
                        self._cell_cache[(r_idx, col)] = sp_sig
                        sp_item = self._ensure_cell(r_idx, col)
                        if sp_item.text():
                            sp_item.setText("")
                        self._delegate.set_row_sparkline(r_idx, c1, series)
                        spark_dirty = True
                    col += 1

                self._update_cell(
                    r_idx, col, u1, red_fg if row_alert else muted_fg,
                    font=self._unit_font, align=left_align,
                )
        finally:
            self._lazy_batch_active = False
            if self._col_widths_dirty:
                self._col_widths_dirty = False
                self._fit_signal_col_width()
            if self._lazy_updates_disabled:
                self._lazy_updates_disabled = False
                self.table.setUpdatesEnabled(True)
        if spark_dirty:
            self.table.viewport().update()
