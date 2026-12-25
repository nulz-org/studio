"""Optional FPS and frametime sparkline HUD overlay."""

from __future__ import annotations

import time
from collections import deque
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from nulz.qt_ui.theme import DARK_THEME, MONO_FONT_FAMILIES, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from PySide6.QtGui import QPaintEvent


class FpsOverlay(QWidget):
    """Optional HUD showing live UI FPS (or IDLE state) and frametime sparkline.

    When ``inline=True`` (the default inside the workspace tab bar), the widget
    renders as a compact horizontal pill that never overlaps ``QScrollArea``,
    preserving Qt's backing-store scroll-blit fast path.
    """

    def __init__(self, parent: QWidget, *, inline: bool = False) -> None:
        super().__init__(parent)
        set_ui_id(self, "status.fps_overlay")
        self._inline: bool = bool(inline)
        if not self._inline:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=True)
        self._theme: ThemeTokens = DARK_THEME
        self._frame_times_ms: deque[float] = deque(maxlen=60)
        self._tick_stamps: deque[float] = deque(maxlen=128)
        self._fps: float = 0.0
        self._avg_ms: float = 0.0
        self._idle: bool = True
        self._last_repaint: float = 0.0
        self._apply_size()
        self.hide()

    def _apply_size(self) -> None:
        if self._inline:
            self.setFixedSize(scaled_px(164), scaled_px(20))
        else:
            self.setFixedSize(scaled_px(148), scaled_px(48))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_size()
        self.reposition()
        if self.isVisible():
            self.update()

    def record_frame(
        self,
        work_ms: float,
        now_mono: float | None = None,
        *,
        idle: bool = False,
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        idle_flag = bool(idle)
        mode_changed = idle_flag != self._idle
        if mode_changed:
            self._idle = idle_flag
            self._tick_stamps.clear()
            self._fps = 0.0
        self._frame_times_ms.append(max(0.0, float(work_ms)))
        self._tick_stamps.append(now)
        # Keep a 1-second sliding window so FPS responds immediately to mode/rate changes.
        cutoff = now - 1.0
        while len(self._tick_stamps) > 2 and self._tick_stamps[0] < cutoff:
            self._tick_stamps.popleft()
        if len(self._tick_stamps) >= 2:
            span = self._tick_stamps[-1] - self._tick_stamps[0]
            if span > 0.001:
                self._fps = (len(self._tick_stamps) - 1) / span
        if self._frame_times_ms:
            self._avg_ms = sum(self._frame_times_ms) / len(self._frame_times_ms)
        if self.isVisible() and (mode_changed or (now - self._last_repaint >= 0.125)):
            self._last_repaint = now
            self.update()

    def reposition(self) -> None:
        if self._inline:
            return
        parent = self.parentWidget()
        if parent is None:
            return
        x = max(8, parent.width() - self.width() - 12)
        y = 8
        self.move(x, y)
        self.raise_()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        t = self._theme
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        bg = QColor(t.cell if self._inline else (t.dialog_bg if t.is_dark else t.surface))
        if not self._inline:
            bg.setAlpha(220)
        painter.setBrush(bg)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(rect, 3.0, 3.0)

        font = QFont(MONO_FONT_FAMILIES[0])
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPixelSize(scaled_px(10))
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)

        if self._idle:
            fps_col = QColor(t.soft)
            fps_text = "IDLE"
        else:
            fps_col = QColor(
                t.green if self._fps >= 50.0 else (t.amber if self._fps >= 28.0 else t.red)
            )
            fps_text = f"{self._fps:4.1f} FPS" if self._fps > 0.0 else "-- FPS"

        plot = self._paint_header(painter, fps_col, fps_text)
        self._paint_sparkline(painter, plot)
        painter.end()

    def _paint_header(self, painter: QPainter, fps_col: QColor, fps_text: str) -> QRectF:
        t = self._theme
        pad_x = float(scaled_px(6))
        if self._inline:
            h = float(self.height())
            fps_w = float(scaled_px(56))
            ms_w = float(scaled_px(44))
            painter.setPen(fps_col)
            painter.drawText(
                QRectF(pad_x, 0.0, fps_w, h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fps_text,
            )
            painter.setPen(QColor(t.soft))
            painter.drawText(
                QRectF(pad_x + fps_w, 0.0, ms_w, h),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{self._avg_ms:4.1f}ms",
            )
            plot_x = pad_x + fps_w + ms_w + 6.0
            return QRectF(plot_x, 3.0, max(12.0, self.width() - plot_x - pad_x), max(8.0, h - 6.0))
        header_h = float(scaled_px(15))
        top_y = float(scaled_px(3))
        painter.setPen(fps_col)
        painter.drawText(
            QRectF(pad_x, top_y, self.width() * 0.52, header_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            fps_text,
        )
        painter.setPen(QColor(t.soft))
        painter.drawText(
            QRectF(self.width() * 0.48, top_y, self.width() * 0.52 - pad_x, header_h),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            f"{self._avg_ms:4.1f} ms",
        )
        plot_top = top_y + header_h + 2.0
        return QRectF(
            pad_x,
            plot_top,
            self.width() - 2.0 * pad_x,
            max(8.0, self.height() - plot_top - 4.0),
        )

    def _paint_sparkline(self, painter: QPainter, plot: QRectF) -> None:
        t = self._theme
        ceiling = max(20.0, max(self._frame_times_ms, default=16.7) * 1.15)
        ref_y = plot.bottom() - (16.7 / ceiling) * plot.height()
        painter.setPen(QPen(QColor(t.muted), 1.0, Qt.PenStyle.DotLine))
        painter.drawLine(QPointF(plot.left(), ref_y), QPointF(plot.right(), ref_y))

        samples = list(self._frame_times_ms)
        if len(samples) < 2:
            return
        path = QPainterPath()
        n = len(samples)
        for i, ms in enumerate(samples):
            px = plot.left() + (i / max(1, n - 1)) * plot.width()
            py = plot.bottom() - min(1.0, ms / ceiling) * plot.height()
            if i == 0:
                path.moveTo(px, py)
            else:
                path.lineTo(px, py)
        line_col = QColor(
            t.green if self._avg_ms <= 8.0 else (t.amber if self._avg_ms <= 16.7 else t.red)
        )
        painter.setPen(QPen(line_col, 1.3))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
