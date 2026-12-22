"""Shared color ramps, typography, and toolbar button styling for ROM calibration widgets."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtGui import QColor, QFont

from nulz.qt_ui.theme import MONO_FONT_FAMILIES, ThemeTokens

if TYPE_CHECKING:
    from PySide6.QtWidgets import QPushButton


def rom_mono_font(px: int, *, bold: bool = False) -> QFont:
    font = QFont(MONO_FONT_FAMILIES[0])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPixelSize(max(8, int(px)))
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def set_tb_active(btn: QPushButton, active: bool) -> None:  # noqa: FBT001
    val = "true" if active else "false"
    if btn.property("active") != val:
        btn.setProperty("active", val)
        btn.style().unpolish(btn)
        btn.style().polish(btn)


def heatmap_color(t: float, theme: ThemeTokens, *, ramp: str = "ign") -> QColor:
    """PCLink-style high-contrast pastel stops: coral-red -> peach -> soft yellow -> fresh green."""
    del theme
    u = max(0.0, min(1.0, float(t)))
    if ramp == "afr":
        u = 1.0 - u
    stops = (
        (244, 152, 152),
        (248, 198, 146),
        (244, 240, 156),
        (154, 238, 154),
    )
    pos = u * (len(stops) - 1)
    idx = min(len(stops) - 2, int(pos))
    frac = pos - idx
    c0, c1 = stops[idx], stops[idx + 1]
    return QColor(
        round(c0[0] + (c1[0] - c0[0]) * frac),
        round(c0[1] + (c1[1] - c0[1]) * frac),
        round(c0[2] + (c1[2] - c0[2]) * frac),
    )


def delta_color(delta: float, scale: float, theme: ThemeTokens) -> QColor:
    """Diverging pastel green (positive) / neutral / coral-red (negative) for Delta / % Diff."""
    if abs(delta) < 1e-6 or scale <= 1e-9:
        return QColor(theme.cell)
    mag = min(1.0, abs(delta) / scale)
    lo = (216, 245, 220) if delta > 0 else (251, 218, 218)
    hi = (130, 232, 138) if delta > 0 else (244, 152, 152)
    return QColor(
        round(lo[0] + (hi[0] - lo[0]) * mag),
        round(lo[1] + (hi[1] - lo[1]) * mag),
        round(lo[2] + (hi[2] - lo[2]) * mag),
    )
