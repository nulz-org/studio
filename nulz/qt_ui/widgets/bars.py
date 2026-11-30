"""Combined bars QPainter widget supporting vertical/horizontal orientation, auto/fixed/per-channel scaling, and bipolar zero."""

from __future__ import annotations

from dataclasses import dataclass
import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QMenu, QVBoxLayout, QWidget

from tools.can_dashboard.channels import parse_numeric
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetRenderContext
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
from tools.can_dashboard.workspace import WidgetSpec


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


class _BarsCanvas(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme: ThemeTokens = DARK_THEME
        self._items: tuple[_BarItem, ...] = ()
        self._orientation: str = "vertical"
        self._scale_mode: str = "auto"  # "auto" | "fixed" | "per_channel"
        self._fixed_min: float = 0.0
        self._fixed_max: float = 100.0
        self._seen: dict[str, tuple[float, float]] = {}

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_state(
        self,
        *,
        items: tuple[_BarItem, ...],
        orientation: str,
        scale_mode: str,
        fixed_min: float,
        fixed_max: float,
    ) -> None:
        self._items = items
        self._orientation = orientation if orientation in ("vertical", "horizontal") else "vertical"
        self._scale_mode = scale_mode if scale_mode in ("auto", "fixed", "per_channel") else "auto"
        self._fixed_min = fixed_min
        self._fixed_max = fixed_max
        for item in items:
            if item.value is not None and math.isfinite(item.value):
                lo, hi = self._seen.get(item.key, (item.value, item.value))
                self._seen[item.key] = (min(lo, item.value), max(hi, item.value))
        self.update()

    def _bounds_for(self, item: _BarItem, shared: tuple[float, float]) -> tuple[float, float]:
        if self._scale_mode == "fixed":
            lo, hi = self._fixed_min, self._fixed_max
        elif self._scale_mode == "per_channel":
            lo, hi = self._seen.get(item.key, (0.0, 1.0))
            lo = min(0.0, lo)
            hi = max(0.0, hi)
        else:
            lo, hi = shared
        if hi <= lo:
            hi = lo + 1.0
        return lo, hi

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        w, h = self.width(), self.height()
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

        if self._orientation == "horizontal":
            self._paint_horizontal(painter, shared)
        else:
            self._paint_vertical(painter, shared)
        painter.end()

    def _paint_vertical(self, painter: QPainter, shared: tuple[float, float]) -> None:
        t = self._theme
        w, h = self.width(), self.height()
        n = len(self._items)
        top_pad = 16.0
        bottom_pad = 22.0
        plot_h = max(12.0, h - top_pad - bottom_pad)
        col_w = max(18.0, (w - 8.0) / n)
        font = QFont()
        font.setPixelSize(10)
        painter.setFont(font)

        for idx, item in enumerate(self._items):
            lo, hi = self._bounds_for(item, shared)
            x0 = 4.0 + idx * col_w
            bar_w = max(8.0, col_w * 0.62)
            bar_x = x0 + (col_w - bar_w) / 2.0
            track = QRectF(bar_x, top_pad, bar_w, plot_h)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.raised))
            painter.drawRoundedRect(track, 2.0, 2.0)

            zero_frac = max(0.0, min(1.0, (0.0 - lo) / (hi - lo)))
            zero_y = track.bottom() - zero_frac * track.height()

            if item.inactive_page is not None:
                painter.setPen(QColor(t.amber))
                painter.drawText(track, Qt.AlignmentFlag.AlignCenter, "N/A")
            elif item.value is not None and math.isfinite(item.value):
                val_frac = max(0.0, min(1.0, (item.value - lo) / (hi - lo)))
                val_y = track.bottom() - val_frac * track.height()
                fill_top = min(zero_y, val_y)
                fill_h = max(2.0, abs(val_y - zero_y))
                painter.setBrush(item.color)
                painter.drawRect(QRectF(bar_x, fill_top, bar_w, fill_h))
                val_text = f"{item.value:.0f}" if item.digits <= 0 else f"{item.value:.{item.digits}f}"
                painter.setPen(QColor(t.text))
                painter.drawText(QRectF(x0, 0, col_w, top_pad), Qt.AlignmentFlag.AlignCenter, val_text)
            else:
                painter.setPen(QColor(t.muted))
                painter.drawText(QRectF(x0, 0, col_w, top_pad), Qt.AlignmentFlag.AlignCenter, "--")

            # Bipolar zero line when range crosses zero.
            if lo < 0.0 < hi:
                painter.setPen(QPen(QColor(t.muted), 1.0))
                painter.drawLine(QPointF(bar_x - 2, zero_y), QPointF(bar_x + bar_w + 2, zero_y))

            # Alert threshold dashed lines.
            for th in item.alert_thresholds:
                if lo <= th <= hi:
                    th_y = track.bottom() - ((th - lo) / (hi - lo)) * track.height()
                    painter.setPen(QPen(QColor(t.red), 1.2, Qt.PenStyle.DashLine))
                    painter.drawLine(QPointF(bar_x - 2, th_y), QPointF(bar_x + bar_w + 2, th_y))

            # Channel label at bottom.
            painter.setPen(QColor(t.soft))
            short = item.label if len(item.label) <= 12 else item.label[:11] + "."
            painter.drawText(
                QRectF(x0, h - bottom_pad + 2, col_w, bottom_pad - 2),
                Qt.AlignmentFlag.AlignCenter,
                short,
            )

    def _paint_horizontal(self, painter: QPainter, shared: tuple[float, float]) -> None:
        t = self._theme
        w, h = self.width(), self.height()
        n = len(self._items)
        row_h = max(18.0, (h - 6.0) / n)
        label_w = min(120.0, w * 0.34)
        val_w = 56.0
        bar_x = label_w + 6.0
        bar_w = max(20.0, w - bar_x - val_w - 6.0)
        font = QFont()
        font.setPixelSize(10)
        painter.setFont(font)

        for idx, item in enumerate(self._items):
            lo, hi = self._bounds_for(item, shared)
            y0 = 3.0 + idx * row_h
            bh = min(14.0, max(6.0, row_h * 0.58))
            by = y0 + (row_h - bh) / 2.0
            track = QRectF(bar_x, by, bar_w, bh)

            painter.setPen(QColor(t.soft))
            painter.drawText(
                QRectF(4.0, y0, label_w, row_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                item.label,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.raised))
            painter.drawRoundedRect(track, 2.0, 2.0)

            zero_frac = max(0.0, min(1.0, (0.0 - lo) / (hi - lo)))
            zero_x = track.left() + zero_frac * track.width()

            if item.inactive_page is not None:
                painter.setPen(QColor(t.amber))
                painter.drawText(
                    QRectF(w - val_w - 2, y0, val_w, row_h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    "N/A",
                )
            elif item.value is not None and math.isfinite(item.value):
                val_frac = max(0.0, min(1.0, (item.value - lo) / (hi - lo)))
                val_x = track.left() + val_frac * track.width()
                painter.setBrush(item.color)
                painter.drawRect(QRectF(min(zero_x, val_x), by, max(2.0, abs(val_x - zero_x)), bh))
                val_text = f"{item.value:.0f}" if item.digits <= 0 else f"{item.value:.{item.digits}f}"
                painter.setPen(QColor(t.text))
                painter.drawText(
                    QRectF(w - val_w - 2, y0, val_w, row_h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    val_text,
                )
            else:
                painter.setPen(QColor(t.muted))
                painter.drawText(
                    QRectF(w - val_w - 2, y0, val_w, row_h),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    "--",
                )

            if lo < 0.0 < hi:
                painter.setPen(QPen(QColor(t.muted), 1.0))
                painter.drawLine(QPointF(zero_x, by - 2), QPointF(zero_x, by + bh + 2))
            for th in item.alert_thresholds:
                if lo <= th <= hi:
                    th_x = track.left() + ((th - lo) / (hi - lo)) * track.width()
                    painter.setPen(QPen(QColor(t.red), 1.2, Qt.PenStyle.DashLine))
                    painter.drawLine(QPointF(th_x, by - 2), QPointF(th_x, by + bh + 2))


class CombinedBarsWidgetCard(WidgetCardBase):
    """Multi-channel Combined Bars widget rendered with QPainter."""

    def __init__(self, spec: WidgetSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        layout = QVBoxLayout(self.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self._canvas = _BarsCanvas(self.body)
        layout.addWidget(self._canvas)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._canvas.set_theme(theme)

    def extra_menu_actions(self, menu: QMenu) -> None:
        cur_orient = self.spec.options.get("orientation", "vertical")
        next_orient = "horizontal" if cur_orient == "vertical" else "vertical"
        menu.addAction(
            f"Switch to {next_orient.title()} Bars",
            lambda: self._update_option("orientation", next_orient),
        )

    def _update_option(self, key: str, value) -> None:
        opts = dict(self.spec.options)
        opts[key] = value
        self.options_updated.emit(self.spec.id, opts)

    def refresh(self, ctx: WidgetRenderContext) -> None:
        alert = self.evaluate_alerts(ctx)
        self.set_alert_active(alert)
        alerts = self.spec.alerts
        items: list[_BarItem] = []
        for key in self.spec.ids:
            spec = ctx.catalog.get(key) if ctx.catalog is not None else None
            inactive = (
                ctx.catalog.inactive_dynamic_page(key, ctx.active_page_id)
                if ctx.catalog is not None
                else None
            )
            val = None if inactive else ctx.controller.metric_value(key)
            numeric = (
                float(val)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)
                else None
            )
            thresholds = tuple(
                num
                for rule in alerts
                if rule.channel in ("*", key) and (num := parse_numeric(rule.value)) is not None
            )
            items.append(
                _BarItem(
                    key=key,
                    label=spec.label if spec is not None else key,
                    unit=spec.unit if spec is not None else "",
                    digits=spec.digits if spec is not None else 2,
                    value=numeric,
                    color=ctx.theme.trace_color(ctx.colors.get(key)),
                    inactive_page=inactive,
                    alert_thresholds=thresholds,
                )
            )
        opts = self.spec.options
        self._canvas.set_state(
            items=tuple(items),
            orientation=str(opts.get("orientation", "vertical")),
            scale_mode=str(opts.get("scaleMode", opts.get("scale_mode", "auto"))),
            fixed_min=float(opts.get("min", 0.0)),
            fixed_max=float(opts.get("max", 100.0)),
        )
