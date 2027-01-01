"""Design tokens, QPalette, and QSS generation for Dark Instrument and Daylight themes."""

from __future__ import annotations

import contextlib
import math
import sys
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import QApplication, QFormLayout

from nulz.qt_ui._theme_qss import (
    build_qpalette,
    build_stylesheet_for_tokens,
    scale_stylesheet,
)
from nulz.qt_ui._theme_style import (
    ElidedToolTipFilter,
    NoFocusRectStyle,
    WorkbenchFusionStyle,
    ensure_fusion_style,
    install_app_polish,
)
from nulz.settings import normalize_theme, normalize_ui_scale

__all__ = [
    "DARK_THEME",
    "DAY_THEME",
    "MONO_CSS",
    "MONO_FONT_FAMILIES",
    "THEMES",
    "ElidedToolTipFilter",
    "NoFocusRectStyle",
    "ThemeTokens",
    "WorkbenchFusionStyle",
    "apply_theme",
    "build_qpalette",
    "build_stylesheet",
    "configure_form_layout",
    "current_ui_scale",
    "ensure_fusion_style",
    "format_axis_value",
    "install_app_polish",
    "scale_stylesheet",
    "scaled_px",
    "theme_tokens",
]

_TRACE_COLOR_CACHE: dict[tuple[str, str], QColor] = {}


@dataclass
class _ThemeRuntimeState:
    ui_scale: float = 1.0
    base_app_font_pt: float | None = None


_RUNTIME_STATE = _ThemeRuntimeState()
_scale_stylesheet = scale_stylesheet


def current_ui_scale() -> float:
    """Return the active live UI scale factor (1.0 = 100%)."""
    return _RUNTIME_STATE.ui_scale


def scaled_px(px: float, scale: float | None = None, *, minimum: int = 1) -> int:
    """Scale a logical pixel metric by the active live UI scale factor."""
    s = _RUNTIME_STATE.ui_scale if scale is None else normalize_ui_scale(scale)
    if px == 0:
        return 0
    val = round(float(px) * s)
    return max(minimum, val) if px > 0 else min(-minimum, val)


@dataclass(frozen=True)
class ThemeTokens:
    """Color and typography tokens matching the finalized workbench design system."""

    name: str
    is_dark: bool
    bg: str
    dialog_bg: str
    surface: str
    cell: str
    raised: str
    panel_head: str
    plot_rule: str
    wb_axis: str
    line: str
    thin: str
    text: str
    soft: str
    muted: str
    cyan: str
    green: str
    amber: str
    red: str
    trace_neutral: str
    trace_blue: str
    trace_yellow: str
    trace_green: str
    trace_orange: str
    trace_cyan: str
    trace_violet: str
    trace_red: str

    def trace_color(self, spec: str | None) -> QColor:
        """Resolve a trace token name (e.g. ``blue``, ``neutral``) or hex string to QColor."""
        norm_spec = spec.strip().lower() if spec is not None else ""
        key = (self.name, norm_spec)
        cached = _TRACE_COLOR_CACHE.get(key)
        if cached is not None:
            return cached
        if not norm_spec:
            color = QColor(self.cyan)
        else:
            token_map = {
                "neutral": self.trace_neutral,
                "white": self.trace_neutral,
                "blue": self.trace_blue,
                "yellow": self.trace_yellow,
                "green": self.trace_green,
                "orange": self.trace_orange,
                "cyan": self.trace_cyan,
                "violet": self.trace_violet,
                "red": self.trace_red,
            }
            hex_value = token_map.get(norm_spec, spec.strip() if spec is not None else "")
            color = QColor(hex_value)
            if not color.isValid():
                color = QColor(self.cyan)
        _TRACE_COLOR_CACHE[key] = color
        return color

    def role_color(self, role: str) -> str:
        return {
            "green": self.green,
            "amber": self.amber,
            "red": self.red,
            "cyan": self.cyan,
            "muted": self.muted,
        }.get(role, self.muted)


DARK_THEME = ThemeTokens(
    name="dark",
    is_dark=True,
    bg="#000000",
    dialog_bg="#1a1c20",
    surface="#000000",
    cell="#000000",
    raised="#242424",
    panel_head="#000000",
    plot_rule="#292929",
    wb_axis="#969696",
    line="#383838",
    thin="#252525",
    text="#e4e4e4",
    soft="#bdbdbd",
    muted="#969696",
    cyan="#69a9ed",
    green="#62ca63",
    amber="#ffc34c",
    red="#ff5752",
    trace_neutral="#ffffff",
    trace_blue="#429aff",
    trace_yellow="#e8dc28",
    trace_green="#50d934",
    trace_orange="#f39c29",
    trace_cyan="#38cccc",
    trace_violet="#cc6ce0",
    trace_red="#ff5752",
)

DAY_THEME = ThemeTokens(
    name="day",
    is_dark=False,
    bg="#ffffff",
    dialog_bg="#f5f6f8",
    surface="#ffffff",
    cell="#ffffff",
    raised="#ebebeb",
    panel_head="#f4f4f4",
    plot_rule="#e0e0e0",
    wb_axis="#5c5c5c",
    line="#c2c2c2",
    thin="#e2e2e2",
    text="#141414",
    soft="#3a3a3a",
    muted="#5e5e5e",
    cyan="#0a5da8",
    green="#156e32",
    amber="#854d00",
    red="#c62828",
    trace_neutral="#141414",
    trace_blue="#1155a3",
    trace_yellow="#736000",
    trace_green="#266a10",
    trace_orange="#924a00",
    trace_cyan="#00676a",
    trace_violet="#842596",
    trace_red="#c62828",
)

THEMES: dict[str, ThemeTokens] = {
    "dark": DARK_THEME,
    "day": DAY_THEME,
}

if sys.platform == "darwin":
    MONO_FONT_FAMILIES = ("Menlo", "Monaco", "Consolas", "Liberation Mono", "monospace")
    MONO_CSS = "Menlo, Monaco, Consolas, 'Liberation Mono', monospace"
elif sys.platform == "win32":
    MONO_FONT_FAMILIES = ("Consolas", "Cascadia Mono", "Liberation Mono", "Menlo", "monospace")
    MONO_CSS = "Consolas, 'Cascadia Mono', 'Liberation Mono', Menlo, monospace"
else:
    MONO_FONT_FAMILIES = ("Liberation Mono", "DejaVu Sans Mono", "Consolas", "Menlo", "monospace")
    MONO_CSS = "'Liberation Mono', 'DejaVu Sans Mono', Consolas, Menlo, monospace"


def format_axis_value(val: float, span: float) -> str:
    """Format numeric axis/scale ticks cleanly without scientific notation."""
    if not math.isfinite(val):
        return "--"
    if abs(val) < 1e-9:
        val = 0.0
    mag = max(abs(span), abs(val))
    if abs(span) >= 50.0 or mag >= 1000.0:
        return f"{val:.0f}"
    if abs(span) >= 5.0:
        return f"{val:.1f}".removesuffix(".0")
    if abs(span) >= 0.5:
        text = f"{val:.2f}".rstrip("0").rstrip(".")
        return text if text != "-0" else "0"
    text = f"{val:.3f}".rstrip("0").rstrip(".")
    return text if text != "-0" else "0"


def configure_form_layout(form: QFormLayout, *, spacing: int = 8) -> QFormLayout:
    """Apply consistent left-aligned expanding-field QFormLayout policy across platforms."""
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    form.setHorizontalSpacing(12)
    form.setVerticalSpacing(spacing)
    return form


def theme_tokens(name: str) -> ThemeTokens:
    """Return ThemeTokens for ``dark`` or ``day`` (normalizing legacy ``light``)."""
    return THEMES[normalize_theme(name)]


def build_stylesheet(tokens: ThemeTokens, *, ui_scale: float | None = None) -> str:
    """Generate targeted hybrid QSS for instrument cards, badges, and custom chrome."""
    scale = _RUNTIME_STATE.ui_scale if ui_scale is None else normalize_ui_scale(ui_scale)
    return build_stylesheet_for_tokens(tokens, mono_css=MONO_CSS, scale=scale)


def apply_theme(app_or_widget: object, name: str, *, ui_scale: float | None = None) -> ThemeTokens:
    """Apply ``dark`` or ``day`` hybrid native theme and live ``ui_scale``."""
    if ui_scale is not None:
        _RUNTIME_STATE.ui_scale = normalize_ui_scale(ui_scale)
    scale = _RUNTIME_STATE.ui_scale
    tokens = theme_tokens(name)
    qss = build_stylesheet(tokens, ui_scale=scale)
    app = QApplication.instance()
    if isinstance(app, QApplication):
        install_app_polish(app)
        ensure_fusion_style(app)
        with contextlib.suppress(AttributeError, RuntimeError):
            scheme = Qt.ColorScheme.Dark if tokens.is_dark else Qt.ColorScheme.Light
            app.styleHints().setColorScheme(scheme)
        base_font = app.font()
        if _RUNTIME_STATE.base_app_font_pt is None:
            pt = float(base_font.pointSizeF())
            _RUNTIME_STATE.base_app_font_pt = pt if pt > 0 else 12.0
        scaled_font = QFont(base_font)
        scaled_font.setPointSizeF(round(_RUNTIME_STATE.base_app_font_pt * scale, 1))
        app.setFont(scaled_font)
    set_palette = getattr(app_or_widget, "setPalette", None)
    if callable(set_palette):
        set_palette(build_qpalette(tokens))
    set_qss = getattr(app_or_widget, "setStyleSheet", None)
    if callable(set_qss):
        set_qss(qss)
    return tokens
