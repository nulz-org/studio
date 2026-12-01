"""Channel table widget matching the prototype's clean borderless signal rows."""

from __future__ import annotations

import math
import re
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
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
from tools.can_dashboard.events import ChannelStats
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_FONT_FAMILIES, ThemeTokens
from tools.can_dashboard.workspace import WidgetSpec

SPARKLINE_ROLE = Qt.ItemDataRole.UserRole + 10
COLOR_ROLE = Qt.ItemDataRole.UserRole + 11
ALERT_ROLE = Qt.ItemDataRole.UserRole + 12
STATS_CACHE_SECONDS = 0.25

_BANK_SUFFIX_RE = re.compile(r"\s*(?:bank\s*[12]|b[12])$", re.IGNORECASE)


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

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme

    def paint(self, painter: QPainter, option, index) -> None:
        super().paint(painter, option, index)
        t = self._theme
        rect = option.rect

        painter.save()
        # Thin horizontal divider under every row (prototype .signal-table td border-bottom).
        painter.setPen(QPen(QColor(t.thin), 1.0))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        # Left 2px red indicator strip on alerted rows in column 0.
        if index.column() == 0 and index.data(ALERT_ROLE):
            painter.fillRect(rect.left(), rect.top(), 2, rect.height(), QColor(t.red))

        # Optional inline sparkline when SPARKLINE_ROLE carries a numeric series.
        series = index.data(SPARKLINE_ROLE)
        if series and len(series) >= 2:
            finite = [v for v in series if v is not None and math.isfinite(v)]
            if len(finite) >= 2:
                color = index.data(COLOR_ROLE)
                qcol = color if isinstance(color, QColor) else QColor(t.cyan)
                lo = min(finite)
                hi = max(finite)
                span = (hi - lo) if hi > lo else 1.0
                srect = QRectF(rect.adjusted(4, 3, -4, -3))
                if srect.width() > 4 and srect.height() > 4:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    painter.setPen(QPen(qcol, 1.3))
                    path = QPainterPath()
                    started = False
                    n = len(series)
                    for idx, val in enumerate(series):
                        if val is None or not math.isfinite(val):
                            started = False
                            continue
                        x = srect.left() + (idx / max(1, n - 1)) * srect.width()
                        y = srect.bottom() - ((val - lo) / span) * srect.height()
                        if not started:
                            path.moveTo(x, y)
                            started = True
                        else:
                            path.lineTo(x, y)
                    painter.drawPath(path)
        painter.restore()


class ChannelTableWidgetCard(WidgetCardBase):
    """Multi-channel table widget with Pair B1/B2, Min/Max, 250 ms cached Mean, and sparklines."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._last_stats_at: float = -1.0
        self._stats_cache: dict[str, ChannelStats] = {}
        self._delegate = _SignalRowDelegate(self)
        self._last_headers: tuple[str, ...] = ()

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
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setStyleSheet(
            "QTableWidget { border: none; background: transparent; } "
            "QTableWidget::item { padding: 0 5px; border: none; }"
        )
        layout.addWidget(self.table)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._delegate.set_theme(theme)
        self.table.viewport().update()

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
                rows.append((_clean_paired_label(lbl, part[0]), k, k2))
            elif part is not None and part[1] == 2 and (part[0], 1) in bank_lookup:
                continue
            else:
                consumed.add(k)
                rows.append((lbl, k, None))
        return rows

    def _configure_columns(self, headers: tuple[str, ...], *, show_header: bool) -> None:
        if self._last_headers != headers:
            self._last_headers = headers
            self.table.setColumnCount(len(headers))
            self.table.setHorizontalHeaderLabels(list(headers))
            hdr = self.table.horizontalHeader()
            hdr.setStretchLastSection(False)
            hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for col in range(1, len(headers)):
                hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
            if "Trend" in headers:
                tcol = headers.index("Trend")
                hdr.setSectionResizeMode(tcol, QHeaderView.ResizeMode.Fixed)
                self.table.setColumnWidth(tcol, 58)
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

    def refresh(self, ctx: WidgetRenderContext) -> None:
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        opts = self.spec.options
        paired = bool(opts.get("paired", False))
        show_minmax = bool(opts.get("minMax", opts.get("extrema", opts.get("show_min_max", False))))
        show_mean = bool(opts.get("mean", opts.get("show_mean", False)))
        show_spark = bool(opts.get("sparkline", opts.get("history", opts.get("show_sparkline", False))))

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
        show_header = paired or show_minmax or show_mean or show_spark
        self._configure_columns(headers, show_header=show_header)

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

        # Fit rows cleanly inside the card height (matches prototype dense console rows).
        avail_h = max(60, self.body.height() - (20 if show_header else 0) - 2)
        if rows_plan:
            row_h = max(18, min(25, avail_h // len(rows_plan)))
            self.table.verticalHeader().setDefaultSectionSize(row_h)

        t = ctx.theme
        red_fg = QColor(t.red)
        amber_fg = QColor(t.amber)
        text_fg = QColor(t.text)
        muted_fg = QColor(t.muted)
        val_font = _mono_font(12, bold=True)
        unit_font = _mono_font(10, bold=False)

        for r_idx, (label, k1, k2) in enumerate(rows_plan):
            spec1 = ctx.catalog.get(k1) if ctx.catalog is not None else None
            d1 = spec1.digits if spec1 is not None else 2
            u1 = spec1.unit if spec1 is not None else ""
            inact1 = ctx.catalog.inactive_dynamic_page(k1, ctx.active_page_id) if ctx.catalog else None
            v1 = None if inact1 else ctx.controller.metric_value(k1)
            row_alert = inact1 is None and self._row_alert(k1, v1)

            inact2 = None
            v2 = None
            if k2 is not None:
                inact2 = ctx.catalog.inactive_dynamic_page(k2, ctx.active_page_id) if ctx.catalog else None
                v2 = None if inact2 else ctx.controller.metric_value(k2)
                row_alert = row_alert or (inact2 is None and self._row_alert(k2, v2))

            c1_spec = ctx.colors.get(k1)
            has_color1 = bool(c1_spec and c1_spec not in ("neutral", "white"))
            c1 = ctx.theme.trace_color(c1_spec) if has_color1 else text_fg

            name_item = QTableWidgetItem(label)
            name_item.setForeground(red_fg if row_alert else (c1 if has_color1 else text_fg))
            name_item.setData(ALERT_ROLE, row_alert)
            self.table.setItem(r_idx, 0, name_item)

            col = 1
            if inact1 is not None:
                it1 = QTableWidgetItem(f"N/A \u00b7 {inact1}")
                it1.setForeground(amber_fg)
            else:
                it1 = QTableWidgetItem(_fmt(v1, d1, spec1.hexadecimal if spec1 else False))
                it1.setForeground(red_fg if row_alert else c1)
            it1.setFont(val_font)
            it1.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(r_idx, col, it1)
            col += 1

            if paired:
                if k2 is None:
                    it2 = QTableWidgetItem("")
                elif inact2 is not None:
                    it2 = QTableWidgetItem(f"N/A \u00b7 {inact2}")
                    it2.setForeground(amber_fg)
                else:
                    spec2 = ctx.catalog.get(k2) if ctx.catalog is not None else None
                    d2 = spec2.digits if spec2 is not None else d1
                    c2_spec = ctx.colors.get(k2)
                    c2 = ctx.theme.trace_color(c2_spec) if (c2_spec and c2_spec not in ("neutral", "white")) else text_fg
                    it2 = QTableWidgetItem(_fmt(v2, d2, spec2.hexadecimal if spec2 else False))
                    it2.setForeground(red_fg if row_alert else c2)
                it2.setFont(val_font)
                it2.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r_idx, col, it2)
                col += 1

            st = self._stats_cache.get(k1)
            if show_minmax:
                for stat_val in (st.minimum if st else None, st.maximum if st else None):
                    sit = QTableWidgetItem(_fmt(stat_val, d1))
                    sit.setFont(val_font)
                    sit.setForeground(muted_fg)
                    sit.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.table.setItem(r_idx, col, sit)
                    col += 1

            if show_mean:
                mean_it = QTableWidgetItem(_fmt(st.mean if st else None, d1))
                mean_it.setFont(val_font)
                mean_it.setForeground(muted_fg)
                mean_it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r_idx, col, mean_it)
                col += 1

            if show_spark:
                sp_item = QTableWidgetItem("")
                series = spark_win.series.get(k1, ()) if spark_win is not None and inact1 is None else ()
                sp_item.setData(SPARKLINE_ROLE, series)
                sp_item.setData(COLOR_ROLE, c1)
                self.table.setItem(r_idx, col, sp_item)
                col += 1

            # Dedicated compact Unit column (matches prototype .signal-table .u).
            u_item = QTableWidgetItem(u1)
            u_item.setFont(unit_font)
            u_item.setForeground(red_fg if row_alert else muted_fg)
            u_item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(r_idx, col, u_item)
