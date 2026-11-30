"""Channel table widget with sticky header, Pair B1/B2, Min/Max, Mean (250 ms cache), and QPainter sparklines."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QHeaderView,
    QMenu,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.channels import bank_part, eval_alert_rule
from tools.can_dashboard.events import ChannelStats
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.workspace import WidgetSpec

SPARKLINE_ROLE = Qt.ItemDataRole.UserRole + 10
COLOR_ROLE = Qt.ItemDataRole.UserRole + 11
STATS_CACHE_SECONDS = 0.25


class _SparklineDelegate(QStyledItemDelegate):
    """Lightweight QPainter sparkline delegate for Channel table rows."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme: ThemeTokens = DARK_THEME

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme

    def paint(self, painter: QPainter, option, index) -> None:
        super().paint(painter, option, index)
        series = index.data(SPARKLINE_ROLE)
        if not series or len(series) < 2:
            return
        finite = [v for v in series if v is not None and math.isfinite(v)]
        if len(finite) < 2:
            return
        color = index.data(COLOR_ROLE)
        qcol = color if isinstance(color, QColor) else QColor(self._theme.cyan)
        lo = min(finite)
        hi = max(finite)
        span = (hi - lo) if hi > lo else 1.0
        rect = QRectF(option.rect.adjusted(4, 3, -4, -3))
        if rect.width() <= 4 or rect.height() <= 4:
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(qcol, 1.3))
        path = QPainterPath()
        started = False
        n = len(series)
        for idx, val in enumerate(series):
            if val is None or not math.isfinite(val):
                started = False
                continue
            x = rect.left() + (idx / max(1, n - 1)) * rect.width()
            y = rect.bottom() - ((val - lo) / span) * rect.height()
            if not started:
                path.moveTo(x, y)
                started = True
            else:
                path.lineTo(x, y)
        painter.drawPath(path)
        painter.restore()


def _fmt(val, digits: int, hexadecimal: bool = False) -> str:
    if val is None:
        return "--"
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float)) and not math.isfinite(val):
        return "--"
    if hexadecimal:
        return f"0x{int(val):02X}"
    return f"{val:.0f}" if digits <= 0 else f"{val:.{digits}f}"


class ChannelTableWidgetCard(WidgetCardBase):
    """Multi-channel table widget with Pair B1/B2, Min/Max, 250 ms cached Mean, and sparklines."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_stats_at: float = -1.0
        self._stats_cache: dict[str, ChannelStats] = {}
        self._delegate = _SparklineDelegate(self)

        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 2, self.body)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setShowGrid(True)
        layout.addWidget(self.table)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._delegate.set_theme(theme)

    def extra_menu_actions(self, menu: QMenu) -> None:
        for opt_key, label in (
            ("paired", "Toggle Pair B1 / B2"),
            ("minMax", "Toggle Min / Max Columns"),
            ("mean", "Toggle Mean Column"),
            ("sparkline", "Toggle Sparkline Column"),
        ):
            menu.addAction(
                label,
                lambda k=opt_key: self._toggle_option(k),
            )

    def _toggle_option(self, key: str) -> None:
        opts = dict(self.spec.options)
        opts[key] = not bool(opts.get(key, False))
        self.options_updated.emit(self.spec.id, opts)

    def _row_alert(self, key: str, value) -> bool:
        for rule in self.spec.alerts:
            if rule.channel in ("*", key) and eval_alert_rule(rule, value):
                return True
        return False

    def _build_rows_plan(self, ctx: WidgetRenderContext) -> list[tuple[str, str, str | None]]:
        """Return list of ``(display_label, key1, key2_or_None)`` honoring Pair B1/B2."""
        paired = bool(self.spec.options.get("paired", False))
        ids = list(self.spec.ids)
        if not paired:
            return [
                (
                    ctx.catalog.label_for(k) if ctx.catalog is not None else k,
                    k,
                    None,
                )
                for k in ids
            ]
        consumed: set[str] = set()
        bank_lookup: dict[tuple[str, int], str] = {}
        for k in ids:
            lbl = ctx.catalog.label_for(k) if ctx.catalog is not None else k
            part = bank_part(k, lbl)
            if part is not None:
                bank_lookup[(part[0], part[1])] = k

        rows: list[tuple[str, str, str | None]] = []
        for k in ids:
            if k in consumed:
                continue
            lbl = ctx.catalog.label_for(k) if ctx.catalog is not None else k
            part = bank_part(k, lbl)
            if part is not None and part[1] == 1 and (part[0], 2) in bank_lookup:
                k2 = bank_lookup[(part[0], 2)]
                consumed.add(k)
                consumed.add(k2)
                rows.append((part[0], k, k2))
            elif part is not None and part[1] == 2 and (part[0], 1) in bank_lookup:
                continue
            else:
                consumed.add(k)
                rows.append((lbl, k, None))
        return rows

    def refresh(self, ctx: WidgetRenderContext) -> None:
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        opts = self.spec.options
        paired = bool(opts.get("paired", False))
        show_minmax = bool(opts.get("minMax", opts.get("show_min_max", False)))
        show_mean = bool(opts.get("mean", opts.get("show_mean", False)))
        show_spark = bool(opts.get("sparkline", opts.get("show_sparkline", False)))

        headers = ["Channel"]
        if paired:
            headers.extend(["B1", "B2"])
        else:
            headers.append("Value")
        if show_minmax:
            headers.extend(["Min", "Max"])
        if show_mean:
            headers.append("Mean")
        if show_spark:
            headers.append("Trend")

        if self.table.columnCount() != len(headers):
            self.table.setColumnCount(len(headers))
            self.table.setHorizontalHeaderLabels(headers)
            hdr = self.table.horizontalHeader()
            hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for col in range(1, len(headers)):
                hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
            if show_spark:
                self.table.setItemDelegateForColumn(len(headers) - 1, self._delegate)
        else:
            self.table.setHorizontalHeaderLabels(headers)

        now = time.monotonic()
        if (show_minmax or show_mean) and (
            self._last_stats_at < 0 or (now - self._last_stats_at) >= STATS_CACHE_SECONDS
        ):
            self._stats_cache = ctx.controller.range_stats(self.spec.ids, window_seconds=30.0)
            self._last_stats_at = now

        spark_win = (
            ctx.controller.series_window(self.spec.ids, window_seconds=30.0, max_points=60)
            if show_spark and self.spec.ids
            else None
        )

        rows_plan = self._build_rows_plan(ctx)
        self.table.setRowCount(len(rows_plan))
        red_fg = QColor(ctx.theme.red)
        amber_fg = QColor(ctx.theme.amber)
        soft_fg = QColor(ctx.theme.soft)

        for r_idx, (label, k1, k2) in enumerate(rows_plan):
            spec1 = ctx.catalog.get(k1) if ctx.catalog is not None else None
            d1 = spec1.digits if spec1 is not None else 2
            u1 = spec1.unit if spec1 is not None else ""
            inact1 = ctx.catalog.inactive_dynamic_page(k1, ctx.active_page_id) if ctx.catalog else None
            v1 = None if inact1 else ctx.controller.metric_value(k1)
            row_alert = (inact1 is None and self._row_alert(k1, v1))

            inact2 = None
            v2 = None
            if k2 is not None:
                inact2 = ctx.catalog.inactive_dynamic_page(k2, ctx.active_page_id) if ctx.catalog else None
                v2 = None if inact2 else ctx.controller.metric_value(k2)
                row_alert = row_alert or (inact2 is None and self._row_alert(k2, v2))

            name_item = QTableWidgetItem(f"{label} ({u1})" if u1 else label)
            name_item.setForeground(red_fg if row_alert else soft_fg)
            self.table.setItem(r_idx, 0, name_item)

            col = 1
            if inact1 is not None:
                it1 = QTableWidgetItem(f"N/A · {inact1}")
                it1.setForeground(amber_fg)
            else:
                it1 = QTableWidgetItem(_fmt(v1, d1, spec1.hexadecimal if spec1 else False))
                it1.setForeground(red_fg if row_alert else ctx.theme.trace_color(ctx.colors.get(k1)))
            it1.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(r_idx, col, it1)
            col += 1

            if paired:
                if k2 is None:
                    it2 = QTableWidgetItem("")
                elif inact2 is not None:
                    it2 = QTableWidgetItem(f"N/A · {inact2}")
                    it2.setForeground(amber_fg)
                else:
                    spec2 = ctx.catalog.get(k2) if ctx.catalog is not None else None
                    d2 = spec2.digits if spec2 is not None else d1
                    it2 = QTableWidgetItem(_fmt(v2, d2, spec2.hexadecimal if spec2 else False))
                    it2.setForeground(red_fg if row_alert else ctx.theme.trace_color(ctx.colors.get(k2)))
                it2.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r_idx, col, it2)
                col += 1

            st = self._stats_cache.get(k1)
            if show_minmax:
                min_it = QTableWidgetItem(_fmt(st.minimum if st else None, d1))
                max_it = QTableWidgetItem(_fmt(st.maximum if st else None, d1))
                min_it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                max_it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r_idx, col, min_it)
                self.table.setItem(r_idx, col + 1, max_it)
                col += 2

            if show_mean:
                mean_it = QTableWidgetItem(_fmt(st.mean if st else None, d1))
                mean_it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r_idx, col, mean_it)
                col += 1

            if show_spark:
                sp_item = QTableWidgetItem("")
                series = spark_win.series.get(k1, ()) if spark_win is not None and inact1 is None else ()
                sp_item.setData(SPARKLINE_ROLE, series)
                sp_item.setData(COLOR_ROLE, ctx.theme.trace_color(ctx.colors.get(k1)))
                self.table.setItem(r_idx, col, sp_item)
