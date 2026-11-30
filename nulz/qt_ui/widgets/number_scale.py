"""Number (readout + sparkline) and Scale (readout + segmented bar) QPainter widgets."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QVBoxLayout, QWidget

from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.workspace import WidgetSpec


def _format_val(value, digits: int, hexadecimal: bool = False) -> str:
    if value is None:
        return "--"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not math.isfinite(value):
        return "--"
    if hexadecimal:
        width = 4 if int(value) > 0xFF else 2
        return f"0x{int(value):0{width}X}"
    if digits <= 0:
        return f"{value:.0f}"
    return f"{value:.{digits}f}"


class _NumberScaleCanvas(QWidget):
    """Pure QPainter face shared by Number (sparkline) and Scale (30-segment bar)."""

    def __init__(self, *, mode: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode = mode  # "number" | "scale"
        self._theme: ThemeTokens = DARK_THEME
        self._value_text: str = "--"
        self._numeric: float | None = None
        self._unit: str = ""
        self._color: QColor = QColor(DARK_THEME.cyan)
        self._series: tuple[float | None, ...] = ()
        self._show_sparkline: bool = True
        self._inactive_page: str | None = None
        self._alert_active: bool = False
        self._min_val: float | None = None
        self._max_val: float | None = None
        self._seen_min: float | None = None
        self._seen_max: float | None = None
        self._font_px: int = 24

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_data(
        self,
        *,
        value_text: str,
        numeric: float | None,
        unit: str,
        color: QColor,
        series: tuple[float | None, ...],
        show_sparkline: bool,
        inactive_page: str | None,
        alert_active: bool,
        min_val: float | None = None,
        max_val: float | None = None,
    ) -> None:
        self._value_text = value_text
        self._numeric = numeric
        self._unit = unit
        self._color = color
        self._series = series
        self._show_sparkline = show_sparkline
        self._inactive_page = inactive_page
        self._alert_active = alert_active
        self._min_val = min_val
        self._max_val = max_val
        if numeric is not None and math.isfinite(numeric):
            if self._seen_min is None or numeric < self._seen_min:
                self._seen_min = numeric
            if self._seen_max is None or numeric > self._seen_max:
                self._seen_max = numeric
        self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Container-proportional readout font scaling.
        by_w = int(self.width() * 0.19)
        by_h = int(self.height() * 0.42)
        self._font_px = max(14, min(46, min(by_w, by_h)))

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        w, h = self.width(), self.height()
        if w <= 4 or h <= 4:
            painter.end()
            return

        if self._inactive_page is not None:
            font = QFont()
            font.setPixelSize(max(13, min(26, self._font_px)))
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor(t.muted))
            painter.drawText(QRectF(4, 2, w - 8, h * 0.52), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "N/A")
            badge_font = QFont()
            badge_font.setPixelSize(10)
            painter.setFont(badge_font)
            badge_rect = QRectF(4, h * 0.56, min(w - 8, 160), 18)
            painter.setPen(QPen(QColor(t.amber), 1.0))
            painter.drawRoundedRect(badge_rect, 3.0, 3.0)
            painter.setPen(QColor(t.amber))
            painter.drawText(badge_rect.adjusted(4, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter, f"Page: {self._inactive_page}")
            painter.end()
            return

        val_color = QColor(t.red) if self._alert_active else self._color
        font = QFont()
        font.setPixelSize(self._font_px)
        font.setBold(True)
        painter.setFont(font)
        fm = painter.fontMetrics()
        val_w = fm.horizontalAdvance(self._value_text)
        top_h = h * (0.55 if (self._mode == "scale" or self._show_sparkline) else 0.92)
        painter.setPen(val_color)
        painter.drawText(
            QRectF(4, 0, max(10.0, w - 8), top_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._value_text,
        )

        if self._unit:
            ufont = QFont()
            ufont.setPixelSize(max(9, min(13, self._font_px // 2)))
            painter.setFont(ufont)
            painter.setPen(QColor(t.muted))
            ux = min(w - 36, 10 + val_w)
            painter.drawText(
                QRectF(ux, 0, max(10.0, w - ux - 4), top_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                self._unit,
            )

        if self._mode == "scale":
            self._paint_scale(painter, QRectF(4, top_h + 2, w - 8, max(8.0, h - top_h - 4)))
        elif self._show_sparkline and h >= 44:
            self._paint_sparkline(painter, QRectF(2, top_h + 2, w - 4, max(12.0, h - top_h - 4)))
        painter.end()

    def _paint_sparkline(self, painter: QPainter, area: QRectF) -> None:
        t = self._theme
        finite = [v for v in self._series if v is not None and math.isfinite(v)]
        # Baseline grid line.
        painter.setPen(QPen(QColor(t.thin), 0.8))
        painter.drawLine(QPointF(area.left(), area.center().y()), QPointF(area.right(), area.center().y()))
        if len(finite) < 2:
            return
        lo = min(finite)
        hi = max(finite)
        span = (hi - lo) if hi > lo else 1.0
        stroke = 1.8 if self.height() >= 110 else 1.4
        pen = QPen(QColor(t.red) if self._alert_active else self._color, stroke)
        painter.setPen(pen)

        path = QPainterPath()
        started = False
        n = len(self._series)
        for idx, val in enumerate(self._series):
            if val is None or not math.isfinite(val):
                started = False
                continue
            x = area.left() + (idx / max(1, n - 1)) * area.width()
            y = area.bottom() - ((val - lo) / span) * (area.height() - 4.0) - 2.0
            if not started:
                path.moveTo(x, y)
                started = True
            else:
                path.lineTo(x, y)
        painter.drawPath(path)

    def _paint_scale(self, painter: QPainter, area: QRectF) -> None:
        t = self._theme
        lo = self._min_val if self._min_val is not None else (self._seen_min if self._seen_min is not None else 0.0)
        hi = self._max_val if self._max_val is not None else (self._seen_max if self._seen_max is not None else 100.0)
        if hi <= lo:
            hi = lo + 1.0
        frac = 0.0
        if self._numeric is not None and math.isfinite(self._numeric):
            frac = max(0.0, min(1.0, (self._numeric - lo) / (hi - lo)))
        segments = 30
        lit = int(round(frac * segments))
        bar_h = min(12.0, max(6.0, area.height() - 12.0))
        gap = 2.0
        seg_w = max(2.0, (area.width() - gap * (segments - 1)) / segments)
        active_col = QColor(t.red) if self._alert_active else self._color
        inactive_col = QColor(t.line)
        painter.setPen(Qt.PenStyle.NoPen)
        for idx in range(segments):
            painter.setBrush(active_col if idx < lit else inactive_col)
            x = area.left() + idx * (seg_w + gap)
            painter.drawRect(QRectF(x, area.top(), seg_w, bar_h))

        # Min / Max tick labels.
        if area.height() >= 20:
            tf = QFont()
            tf.setPixelSize(9)
            painter.setFont(tf)
            painter.setPen(QColor(t.muted))
            tick_y = area.top() + bar_h + 1
            painter.drawText(QRectF(area.left(), tick_y, area.width() / 2, 12), Qt.AlignmentFlag.AlignLeft, f"{lo:g}")
            painter.drawText(QRectF(area.center().x(), tick_y, area.width() / 2, 12), Qt.AlignmentFlag.AlignRight, f"{hi:g}")


class NumberWidgetCard(WidgetCardBase):
    """Single-channel Number readout with optional live/replay QPainter sparkline."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _NumberScaleCanvas(mode="number", parent=self.body)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._canvas.set_theme(theme)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        key = self.spec.ids[0] if self.spec.ids else ""
        spec = ctx.catalog.get(key) if ctx.catalog is not None else None
        inactive = (
            ctx.catalog.inactive_dynamic_page(key, ctx.active_page_id)
            if ctx.catalog is not None and key
            else None
        )
        val = None if inactive else (ctx.controller.metric_value(key) if key else None)
        digits = spec.digits if spec is not None else 2
        hex_flag = spec.hexadecimal if spec is not None else False
        numeric = float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) else None
        show_spark = self.spec.options.get("face", "history") != "plain" and self.spec.options.get("sparkline", True)
        series: tuple[float | None, ...] = ()
        if show_spark and key and inactive is None:
            win = ctx.controller.series_window((key,), window_seconds=30.0, max_points=120)
            series = win.series.get(key, ())
        color = ctx.theme.trace_color(ctx.colors.get(key))
        self._canvas.set_data(
            value_text=_format_val(val, digits, hex_flag),
            numeric=numeric,
            unit=spec.unit if spec is not None else "",
            color=color,
            series=series,
            show_sparkline=bool(show_spark),
            inactive_page=inactive,
            alert_active=alert,
        )


class ScaleWidgetCard(WidgetCardBase):
    """Single-channel Scale readout with 30-segment QPainter gauge bar."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _NumberScaleCanvas(mode="scale", parent=self.body)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._canvas.set_theme(theme)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        key = self.spec.ids[0] if self.spec.ids else ""
        spec = ctx.catalog.get(key) if ctx.catalog is not None else None
        inactive = (
            ctx.catalog.inactive_dynamic_page(key, ctx.active_page_id)
            if ctx.catalog is not None and key
            else None
        )
        val = None if inactive else (ctx.controller.metric_value(key) if key else None)
        digits = spec.digits if spec is not None else 2
        hex_flag = spec.hexadecimal if spec is not None else False
        numeric = float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) else None
        opt_min = self.spec.options.get("min")
        opt_max = self.spec.options.get("max")
        min_v = float(opt_min) if isinstance(opt_min, (int, float)) and math.isfinite(opt_min) else None
        max_v = float(opt_max) if isinstance(opt_max, (int, float)) and math.isfinite(opt_max) else None
        color = ctx.theme.trace_color(ctx.colors.get(key))
        self._canvas.set_data(
            value_text=_format_val(val, digits, hex_flag),
            numeric=numeric,
            unit=spec.unit if spec is not None else "",
            color=color,
            series=(),
            show_sparkline=False,
            inactive_page=inactive,
            alert_active=alert,
            min_val=min_v,
            max_val=max_v,
        )
