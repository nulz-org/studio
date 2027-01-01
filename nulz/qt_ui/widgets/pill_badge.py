"""Cross-platform optically centered QPainter pill badge widget."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, ThemeTokens, scaled_px

if TYPE_CHECKING:
    from PySide6.QtGui import QEnterEvent

PillVariant = Literal["neutral", "ok", "warn", "error", "accent"]


def _pill_palette(
    theme: ThemeTokens,
    variant: PillVariant,
    *,
    hovered: bool,
) -> tuple[QColor, QColor, QColor]:
    """Return ``(foreground, background, border)`` colors for ``variant``."""
    dark = theme.is_dark
    if variant == "ok":
        hex_c = theme.green
        bg_a = (0.22 if hovered else 0.14) if dark else (0.18 if hovered else 0.11)
        bd_a = 0.36 if dark else 0.32
    elif variant == "warn":
        hex_c = theme.amber
        bg_a = (0.23 if hovered else 0.13) if dark else (0.19 if hovered else 0.10)
        bd_a = 0.36 if dark else 0.32
    elif variant == "error":
        hex_c = theme.red
        bg_a = (0.23 if hovered else 0.14) if dark else (0.18 if hovered else 0.10)
        bd_a = 0.38 if dark else 0.32
    elif variant == "accent":
        hex_c = theme.cyan
        bg_a = (0.23 if hovered else 0.14) if dark else (0.19 if hovered else 0.11)
        bd_a = 0.38 if dark else 0.32
    else:
        fg = QColor(theme.soft)
        base = QColor(theme.text)
        bg = QColor(base)
        bg.setAlphaF((0.15 if hovered else 0.08) if dark else (0.12 if hovered else 0.06))
        bd = QColor(base)
        bd.setAlphaF(0.22 if dark else 0.18)
        return fg, bg, bd

    fg = QColor(hex_c)
    bg = QColor(hex_c)
    bg.setAlphaF(bg_a)
    bd = QColor(hex_c)
    bd.setAlphaF(bd_a)
    return fg, bg, bd


class PillBadge(QWidget):
    """Optically cap-height-centered badge supporting static and clickable pill variants."""

    clicked = Signal()

    def __init__(
        self,
        text: str = "",
        *,
        variant: PillVariant = "neutral",
        clickable: bool = False,
        theme: ThemeTokens | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._text = text
        self._variant: PillVariant = variant
        self._clickable = bool(clickable)
        self._theme: ThemeTokens | None = theme
        self._hovered = False
        self._pressed = False
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, on=True)
        if self._clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self.updateGeometry()
            self.update()

    def set_variant(self, variant: PillVariant) -> None:
        if variant != self._variant:
            self._variant = variant
            self.update()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def click(self) -> None:
        """Trigger ``clicked`` programmatically (matches ``QPushButton.click``)."""
        if self._clickable and self.isEnabled():
            self.clicked.emit()

    def _badge_font(self) -> QFont:
        f = QFont(self.font())
        f.setPixelSize(max(9, scaled_px(10)))
        f.setWeight(QFont.Weight.DemiBold)
        return f

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self._badge_font())
        text_w = fm.horizontalAdvance(self._text) if self._text else 0.0
        cap_h = fm.capHeight()
        if cap_h <= 0.0:
            cap_h = fm.ascent() * 0.72
        h_pad = scaled_px(8)
        v_pad = scaled_px(5)
        cap_px = max(6, round(cap_h))
        w = max(scaled_px(24), math.ceil(text_w) + h_pad * 2)
        h = cap_px + v_pad * 2
        if h % 2 != cap_px % 2:
            h += 1
        return QSize(w, h)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def enterEvent(self, event: QEnterEvent) -> None:
        if self._clickable and self.isEnabled():
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if self._hovered or self._pressed:
            self._hovered = False
            self._pressed = False
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._clickable and self.isEnabled() and event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._clickable and self._pressed and event.button() == Qt.MouseButton.LeftButton:
            self._pressed = False
            inside = self.rect().contains(event.position().toPoint())
            self.update()
            if inside and self.isEnabled():
                self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _resolved_theme(self) -> ThemeTokens:
        if self._theme is not None:
            return self._theme
        return DARK_THEME if self.palette().window().color().lightness() < 96 else DAY_THEME

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if rect.width() <= 2.0 or rect.height() <= 2.0:
            painter.end()
            return

        fg, bg, bd = _pill_palette(
            self._resolved_theme(),
            self._variant,
            hovered=self._hovered or self._pressed,
        )
        if not self.isEnabled():
            fg.setAlphaF(0.5)
            bg.setAlphaF(bg.alphaF() * 0.6)
            bd.setAlphaF(bd.alphaF() * 0.6)

        radius = 3.5
        painter.setPen(QPen(bd, 1.0))
        painter.setBrush(QBrush(bg))
        painter.drawRoundedRect(rect, radius, radius)

        if self._text:
            font = self._badge_font()
            painter.setFont(font)
            painter.setPen(fg)
            fm = QFontMetricsF(font)
            cap_h = fm.capHeight()
            if cap_h <= 0.0:
                cap_h = fm.ascent() * 0.72
            text_w = fm.horizontalAdvance(self._text)
            x = (self.width() - text_w) / 2.0
            baseline_y = (self.height() + cap_h) / 2.0
            painter.drawText(QPointF(x, baseline_y), self._text)
        painter.end()


__all__ = ["PillBadge", "PillVariant"]
