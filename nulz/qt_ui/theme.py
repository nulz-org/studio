"""Design tokens, QPalette, and QSS generation for Dark Instrument and Daylight themes."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
import sys
import tempfile

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QLabel,
    QProxyStyle,
    QPushButton,
    QStyle,
    QToolTip,
    QWidget,
)

from tools.can_dashboard.qt_ui.icons import render_pixmap
from tools.can_dashboard.settings import normalize_theme, normalize_ui_scale

_TRACE_COLOR_CACHE: dict[tuple[str, str], QColor] = {}
_UI_SCALE: float = 1.0
_BASE_APP_FONT_PT: float | None = None

_SCALABLE_QSS_PROPS = frozenset({
    "font-size",
    "min-height",
    "max-height",
    "min-width",
    "max-width",
    "width",
    "height",
    "padding",
    "padding-top",
    "padding-right",
    "padding-bottom",
    "padding-left",
    "margin",
    "margin-top",
    "margin-right",
    "margin-bottom",
    "margin-left",
    "spacing",
    "left",
    "border-radius",
    "border-top-right-radius",
    "border-bottom-right-radius",
})
_QSS_DECL_RE = re.compile(r"([a-z-]+)\s*:\s*([^;{}\n]+);")
_QSS_PX_RE = re.compile(r"(?<![A-Za-z0-9_.-])(-?\d+(?:\.\d+)?)px\b")


def current_ui_scale() -> float:
    """Return the active live UI scale factor (1.0 = 100%)."""
    return _UI_SCALE


def scaled_px(px: int | float, scale: float | None = None, *, minimum: int = 1) -> int:
    """Scale a logical pixel metric by the active live UI scale factor."""
    s = _UI_SCALE if scale is None else normalize_ui_scale(scale)
    if px == 0:
        return 0
    val = int(round(float(px) * s))
    return max(minimum, val) if px > 0 else min(-minimum, val)


def _scale_stylesheet(qss: str, scale: float) -> str:
    """Scale typography and widget-size px values in QSS while keeping crisp 1px borders."""
    s = normalize_ui_scale(scale)
    if abs(s - 1.0) < 1e-4:
        return qss

    def _replace_decl(match: re.Match[str]) -> str:
        prop = match.group(1).lower()
        val = match.group(2)
        if prop not in _SCALABLE_QSS_PROPS or "px" not in val:
            return match.group(0)
        extra = 2 if (prop == "max-height" and s > 1.0) else 0

        def _replace_px(px_match: re.Match[str]) -> str:
            raw = float(px_match.group(1))
            if raw == 0.0:
                return "0px"
            scaled = int(round(raw * s)) + (extra if raw > 0 else 0)
            if raw > 0 and scaled < 1:
                scaled = 1
            return f"{scaled}px"

        return f"{match.group(1)}: {_QSS_PX_RE.sub(_replace_px, val)};"

    return _QSS_DECL_RE.sub(_replace_decl, qss)


class NoFocusRectStyle(QProxyStyle):
    """Suppress Qt's dotted PE_FrameFocusRect on buttons, checkboxes, combos, and item views."""

    def drawPrimitive(self, element, option, painter, widget=None) -> None:  # type: ignore[override]
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect:
            return
        super().drawPrimitive(element, option, painter, widget)


_TOOLTIP_EVENT = QEvent.Type.ToolTip


class ElidedToolTipFilter(QObject):
    """Show full text as a tooltip whenever hovering an elided or clipped label/button/item."""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() != _TOOLTIP_EVENT or not isinstance(obj, QWidget):
            return False
        # Never intercept tooltip events targeting Qt's own QTipLabel popup (avoids macOS recursion/crash).
        if bool(obj.windowFlags() & Qt.WindowType.ToolTip) or obj.metaObject().className() == "QTipLabel":
            return False
        existing = obj.toolTip().strip()
        if isinstance(obj, QLabel):
            if obj.textFormat() == Qt.TextFormat.RichText:
                return False
            text = obj.text().strip()
            if not text or (existing and len(existing) >= len(text)):
                return False
            avail = obj.contentsRect().width()
            if avail > 0 and obj.fontMetrics().horizontalAdvance(text) > avail + 1:
                QToolTip.showText(event.globalPos(), text, obj)
                return True
        elif isinstance(obj, QPushButton):
            text = obj.text().replace("&&", "&").strip()
            if not text or (existing and len(existing) >= len(text)):
                return False
            avail = obj.contentsRect().width() - 12
            if avail > 0 and obj.fontMetrics().horizontalAdvance(text) > avail:
                QToolTip.showText(event.globalPos(), text, obj)
                return True
        elif isinstance(obj, QComboBox):
            text = obj.currentText().strip()
            if not text or (existing and len(existing) >= len(text)):
                return False
            avail = obj.width() - 26
            if avail > 0 and obj.fontMetrics().horizontalAdvance(text) > avail:
                QToolTip.showText(event.globalPos(), text, obj)
                return True
        elif isinstance(obj.parent(), QAbstractItemView):
            view = obj.parent()
            pos = event.pos()
            index = view.indexAt(pos)
            if index.isValid():
                tip = index.data(Qt.ItemDataRole.ToolTipRole)
                text = index.data(Qt.ItemDataRole.DisplayRole)
                if isinstance(text, str) and text.strip():
                    rect = view.visualRect(index)
                    text_w = view.fontMetrics().horizontalAdvance(text)
                    if (not tip) and rect.width() > 0 and text_w > rect.width() - 8:
                        QToolTip.showText(event.globalPos(), text, view)
                        return True
        return False


def install_app_polish(app: QApplication) -> None:
    """Install the global elided-text tooltip filter once (focus outlines are suppressed via QSS)."""
    if not app.property("_vq_elided_tooltip_installed"):
        flt = ElidedToolTipFilter(app)
        app.installEventFilter(flt)
        app.setProperty("_vq_elided_tooltip_installed", True)
        app.setProperty("_vq_elided_tooltip_filter", flt)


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
        key = (self.name, spec.strip().lower() if spec else "")
        cached = _TRACE_COLOR_CACHE.get(key)
        if cached is not None:
            return cached
        if not key[1]:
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
            hex_value = token_map.get(key[1], spec.strip() if spec else "")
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
        text = f"{val:.1f}"
        return text[:-2] if text.endswith(".0") else text
    if abs(span) >= 0.5:
        text = f"{val:.2f}".rstrip("0").rstrip(".")
        return text if text != "-0" else "0"
    text = f"{val:.3f}".rstrip("0").rstrip(".")
    return text if text != "-0" else "0"


def theme_tokens(name: str) -> ThemeTokens:
    """Return ThemeTokens for ``dark`` or ``day`` (normalizing legacy ``light``)."""
    return THEMES[normalize_theme(name)]


def build_qpalette(tokens: ThemeTokens) -> QPalette:
    """Build a QPalette aligned with ``tokens``."""
    palette = QPalette()
    bg = QColor(tokens.bg)
    surface = QColor(tokens.surface)
    raised = QColor(tokens.raised)
    text = QColor(tokens.text)
    muted = QColor(tokens.muted)
    cyan = QColor(tokens.cyan)
    line = QColor(tokens.line)

    palette.setColor(QPalette.ColorRole.Window, bg)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, surface)
    palette.setColor(QPalette.ColorRole.AlternateBase, raised)
    palette.setColor(QPalette.ColorRole.ToolTipBase, raised)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, surface)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor(tokens.red))
    palette.setColor(QPalette.ColorRole.Link, cyan)
    palette.setColor(QPalette.ColorRole.Highlight, cyan)
    palette.setColor(QPalette.ColorRole.HighlightedText, bg if tokens.is_dark else QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Mid, line)
    palette.setColor(QPalette.ColorRole.Dark, line)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, muted)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, muted)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, muted)
    return palette


def _combo_arrow_png_path(theme_name: str, color: str) -> str:
    """Write and return a POSIX path to a HiDPI PNG chevron (no Qt SVG imageformat plugin needed)."""
    if QApplication.instance() is None:
        return ""
    target = Path(tempfile.gettempdir()) / f"vq_can_combo_down_{theme_name}_v2.png"
    try:
        if not target.is_file() or target.stat().st_size == 0:
            pix = render_pixmap("down", color, size=11, dpr=2.0)
            if not pix.save(str(target), "PNG"):
                return ""
    except OSError:
        return ""
    return target.as_posix()


def build_stylesheet(tokens: ThemeTokens, *, ui_scale: float | None = None) -> str:
    """Generate the application-wide QSS for ``tokens`` scaled live by ``ui_scale``."""
    t = tokens
    scale = _UI_SCALE if ui_scale is None else normalize_ui_scale(ui_scale)
    arrow_path = _combo_arrow_png_path(t.name, t.soft)
    arrow_rule = (
        f"image: url({arrow_path});\n    width: 11px;\n    height: 11px;"
        if arrow_path
        else "width: 10px;\n    height: 10px;"
    )
    raw_qss = f"""
QMainWindow {{
    background-color: {t.bg};
    color: {t.text};
    font-size: 12px;
}}
QDialog, QMessageBox, QInputDialog {{
    background-color: {t.dialog_bg};
    color: {t.text};
    font-size: 12px;
}}
QDialog QGroupBox {{
    background-color: transparent;
}}
QDialog QLabel {{
    background-color: transparent;
}}
*:focus, QAbstractItemView, QPushButton, QToolButton, QCheckBox, QRadioButton, QComboBox {{
    outline: none;
}}
QWidget {{
    color: {t.text};
}}
QToolTip {{
    background-color: {t.dialog_bg if t.is_dark else t.surface};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 4px 7px;
    font-size: 11px;
}}
QMenuBar {{
    background-color: {t.surface};
    color: {t.text};
    border-bottom: 1px solid {t.line};
    padding: 0 4px;
    font-size: 12px;
}}
QMenuBar::item {{
    background: transparent;
    padding: 3px 8px;
    border-radius: 2px;
}}
QMenuBar::item:selected {{
    background-color: {t.raised};
}}
QMenu {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.line};
    padding: 4px;
    font-size: 12px;
}}
QMenu::item {{
    padding: 4px 22px 4px 12px;
    border-radius: 2px;
}}
QMenu::item:selected {{
    background-color: {t.raised};
    color: {t.cyan};
}}
QMenu::item:disabled {{
    color: {t.muted};
}}
QMenu::separator {{
    height: 1px;
    background: {t.thin};
    margin: 4px 6px;
}}
QPushButton, QToolButton {{
    background-color: {t.cell};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 3px 9px;
    min-height: 20px;
    font-size: 12px;
}}
QDialog QPushButton {{
    background-color: {'#22252b' if t.is_dark else t.cell};
}}
QPushButton:hover, QToolButton:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
}}
QPushButton:disabled, QToolButton:disabled {{
    color: {t.muted};
    border-color: {t.thin};
}}
QPushButton[accent="true"], QToolButton[accent="true"] {{
    color: {t.cyan};
    border-color: {t.cyan};
}}
QPushButton[danger="true"], QToolButton[danger="true"] {{
    color: {t.red};
    border-color: {t.red};
}}
QPushButton#RomUnitBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 2px;
    padding: 0px 4px;
    min-height: 16px;
    max-height: 20px;
    font-size: 10px;
}}
QPushButton#RomUnitBtn:hover {{
    background-color: {t.raised};
    border-color: {t.line};
}}
QPushButton[active="true"], QToolButton[active="true"] {{
    color: {t.cyan};
    border-color: {t.cyan};
    background-color: {t.cell};
}}
QPushButton[recording="true"], QToolButton[recording="true"] {{
    color: {t.red};
    border-color: {t.red};
    background-color: {t.cell};
}}

/* Top bar icon controls (24x24 exact prototype geometry) */
QToolButton#IconBarBtn {{
    padding: 0px;
    margin: 0px;
    min-width: 22px;
    max-width: 22px;
    min-height: 22px;
    max-height: 22px;
    border-radius: 3px;
    border: 1px solid {t.line};
    background-color: {t.cell};
}}
QToolButton#IconBarBtn::menu-indicator {{
    image: none;
    width: 0px;
}}
QToolButton#IconBarBtn:hover:!disabled {{
    background-color: {t.raised};
    border-color: {t.muted};
}}
QToolButton#IconBarBtn[state="conn"] {{
    border-color: {t.green};
}}
QToolButton#IconBarBtn[state="stream"] {{
    border-color: {t.cyan};
}}
QToolButton#IconBarBtn[state="rec"] {{
    border-color: {t.red};
}}
QToolButton#IconBarBtn[state="replay"] {{
    border-color: {t.amber};
}}

/* Flat underlined workspace tabs (signal-nav) */
QFrame#WorkspaceTabBar {{
    background-color: {t.surface};
    border-bottom: 1px solid {t.line};
}}
QPushButton#TabBtn {{
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 0;
    padding: 0 11px;
    margin: 0;
    min-height: 28px;
    color: {t.muted};
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#TabBtn:hover {{
    color: {t.text};
    background: transparent;
}}
QPushButton#TabBtn[active="true"] {{
    color: {t.text};
    font-weight: 600;
    border-bottom: 2px solid {t.cyan};
    background: transparent;
}}
QPushButton#TabBtn[dragging="true"] {{
    color: {t.cyan};
    background-color: {t.raised};
}}
QToolButton#NewTabBtn {{
    background: transparent;
    border: none;
    border-radius: 2px;
    padding: 0px;
    min-height: 0px;
    min-width: 0px;
    color: {t.soft};
}}
QToolButton#NewTabBtn:hover {{
    background-color: {t.raised};
    color: {t.text};
}}
QPushButton#DockToolBtn {{
    background-color: {t.cell};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 11px;
    font-weight: 500;
}}
QPushButton#DockToolBtn:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
}}
QPushButton#DockToolBtn[active="true"] {{
    color: {t.cyan};
    border-color: {t.cyan};
    background-color: {t.cell};
}}

/* Header ROM & MCP status pills (identical height & typography) */
QPushButton#RomPillBtn, QPushButton#McpPillBtn {{
    background-color: {t.cell};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 2px;
    padding: 0px 7px;
    min-height: 18px;
    max-height: 20px;
    font-family: {MONO_CSS};
    font-size: 11px;
    font-weight: 500;
}}
QPushButton#McpPillBtn[active="true"] {{
    color: {t.cyan};
}}
QPushButton#McpPillBtn[active="false"] {{
    color: {t.muted};
}}
QPushButton#RomPillBtn:hover, QPushButton#McpPillBtn:hover {{
    border-color: {t.cyan};
    color: {t.cyan};
    background-color: {t.raised};
}}

/* Embedded AI chat dock compact controls */
QComboBox#AgentSessionCombo {{
    background-color: {t.bg};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 2px;
    padding: 0px 22px 0px 6px;
    min-height: 22px;
    max-height: 22px;
    font-size: 11px;
}}
QToolButton#AgentHeadBtn {{
    background-color: {t.cell};
    color: {t.soft};
    border: 1px solid {t.line};
    border-radius: 2px;
    padding: 0px;
    min-height: 22px;
    max-height: 22px;
    min-width: 22px;
    max-width: 22px;
}}
QToolButton#AgentHeadBtn:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
    color: {t.text};
}}
QPushButton#AgentSubBtn, QToolButton#AgentSubBtn {{
    background-color: {t.cell};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 2px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 11px;
    font-weight: 500;
}}
QPushButton#AgentSubBtn:hover, QToolButton#AgentSubBtn:hover {{
    background-color: {t.raised};
    border-color: {t.cyan};
    color: {t.cyan};
}}
QPushButton#AgentMiniBtn, QToolButton#AgentMiniBtn {{
    background-color: {t.cell};
    color: {t.soft};
    border: 1px solid {t.line};
    border-radius: 2px;
    padding: 0px 5px;
    min-height: 20px;
    max-height: 20px;
    font-size: 10px;
    font-weight: 500;
}}
QPushButton#AgentMiniBtn:hover, QToolButton#AgentMiniBtn:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
    color: {t.text};
}}
QPushButton#AgentMiniBtn:disabled, QToolButton#AgentMiniBtn:disabled {{
    color: {t.muted};
    border-color: {t.thin};
}}
QPushButton#AgentMiniBtn[warn="true"] {{
    color: {t.amber};
    border-color: {t.amber};
}}
QPushButton#AgentMiniBtn[busy="true"] {{
    color: {t.cyan};
    border-color: {t.cyan};
}}
QPushButton#AgentMiniBtn:checked, QToolButton#AgentMiniBtn:checked {{
    color: {t.cyan};
    border-color: {t.cyan};
    background-color: {t.raised};
}}
QPushButton#AgentLinkBtn {{
    background: transparent;
    color: {t.cyan};
    border: none;
    border-radius: 0px;
    padding: 0px 2px;
    min-height: 16px;
    max-height: 18px;
    font-size: 11px;
    font-weight: 500;
}}
QPushButton#AgentLinkBtn:hover {{
    color: {t.text};
    text-decoration: underline;
    background: transparent;
}}
QPushButton#AgentLinkBtn:disabled {{
    color: {t.muted};
}}
QPushButton#AgentLinkBtn[warn="true"] {{
    color: {t.amber};
    font-weight: 600;
}}
QPushButton#AgentLinkBtn[busy="true"] {{
    color: {t.muted};
}}
QTextBrowser#AgentMarkdownView {{
    background: transparent;
    border: none;
    padding: 0px;
    margin: 0px;
    min-height: 0px;
    font-size: 12px;
}}
QPushButton#AgentSendBtn {{
    background-color: {t.cell};
    color: {t.soft};
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 0px;
    min-width: 38px;
    max-width: 38px;
    min-height: 62px;
    max-height: 62px;
}}
QPushButton#AgentSendBtn[split="true"] {{
    min-height: 28px;
    max-height: 28px;
}}
QPushButton#AgentSendBtn:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
    color: {t.text};
}}
QPushButton#AgentSendBtn[busy="true"] {{
    color: {t.text};
    border-color: {t.line};
}}
QPushButton#AgentSendBtn[busy="true"]:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
}}
QPushButton#AgentQueueBtn {{
    background-color: {t.cell};
    color: {t.soft};
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 0px;
    min-width: 38px;
    max-width: 38px;
    min-height: 28px;
    max-height: 28px;
}}
QPushButton#AgentQueueBtn:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
    color: {t.text};
}}
QToolButton#AgentScrollLatestBtn {{
    background-color: {t.raised};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 14px;
    padding: 0px;
    min-width: 28px;
    max-width: 28px;
    min-height: 28px;
    max-height: 28px;
}}
QToolButton#AgentScrollLatestBtn:hover {{
    border-color: {t.cyan};
    background-color: {t.cell};
}}
QToolButton#AgentWorkToggleBtn {{
    background: transparent;
    color: {t.muted};
    border: none;
    border-radius: 6px;
    padding: 2px 6px;
    min-height: 20px;
    max-height: 24px;
    font-size: 11px;
    text-align: left;
}}
QToolButton#AgentWorkToggleBtn:hover {{
    background-color: {t.raised};
    color: {t.text};
}}
QToolButton#AgentStepToggleBtn {{
    background: transparent;
    color: {t.soft};
    border: none;
    border-radius: 5px;
    padding: 2px 5px;
    min-height: 19px;
    font-size: 10px;
    text-align: left;
}}
QToolButton#AgentStepToggleBtn:hover {{
    background-color: {t.raised};
    color: {t.text};
}}

/* Widget cards & flat borderless ellipsis menu button */
QFrame#WidgetCard {{
    background-color: {t.surface};
    border: 1px solid {t.line};
    border-radius: 2px;
}}
QFrame#WidgetCard[compact="true"] {{
    background-color: {t.cell};
}}
QFrame#WidgetCard[alert="true"] {{
    border: 1px solid {t.red};
}}
QFrame#WidgetCard[selected="true"] {{
    border: 1px solid {t.muted};
}}
QWidget#WidgetHead {{
    background-color: {t.panel_head};
    border-bottom: 1px solid {t.line};
}}
QWidget#WidgetHead[compact="true"] {{
    background-color: transparent;
    border-bottom: none;
}}
QWidget#WidgetHead[collapsed="true"] {{
    border-bottom: none;
}}
QToolButton#WidgetMenuBtn {{
    background: transparent;
    border: none;
    border-radius: 2px;
    padding: 0px;
    min-height: 0px;
    min-width: 0px;
    color: {t.muted};
}}
QToolButton#WidgetMenuBtn:hover {{
    background-color: {t.raised};
    color: {t.text};
}}
QToolButton#HelpBadgeBtn, QPushButton#HelpBadgeBtn {{
    background: transparent;
    color: {t.muted};
    border: 1px solid {t.line};
    border-radius: 8px;
    padding: 0px;
    margin: 0px;
    min-width: 14px;
    max-width: 14px;
    min-height: 14px;
    max-height: 14px;
    font-family: {MONO_CSS};
    font-size: 9px;
    font-weight: 700;
}}
QToolButton#HelpBadgeBtn:hover, QPushButton#HelpBadgeBtn:hover {{
    color: {t.cyan};
    border-color: {t.cyan};
    background-color: {t.raised};
}}

/* ROM compact toolbar buttons */
QPushButton#RomTbBtn {{
    background-color: {t.bg};
    color: {t.muted};
    border: 1px solid {t.line};
    border-radius: 2px;
    padding: 0px 7px;
    min-height: 18px;
    max-height: 22px;
    font-family: {MONO_CSS};
    font-size: 10px;
    font-weight: 600;
}}
QPushButton#RomTbBtn:hover {{
    background-color: {t.raised};
    color: {t.text};
}}
QPushButton#RomTbBtn[active="true"] {{
    background-color: {t.cell};
    color: {t.cyan};
    border-color: {t.cyan};
}}

/* Footer health toggle */
QToolButton#HealthToggleBtn {{
    padding: 0;
    min-height: 20px;
    border: 1px solid {t.line};
    border-radius: 3px;
    background-color: {t.cell};
}}
QToolButton#HealthToggleBtn:hover {{
    background-color: {t.raised};
    border-color: {t.muted};
}}
QToolButton#HealthToggleBtn:checked {{
    border-color: {t.cyan};
}}

/* Small icon close buttons in docks */
QToolButton#DockCloseBtn, QPushButton#DockCloseBtn {{
    background: transparent;
    border: none;
    padding: 0;
    min-height: 18px;
    border-radius: 2px;
}}
QToolButton#DockCloseBtn:hover, QPushButton#DockCloseBtn:hover {{
    background-color: {t.raised};
}}

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit, QPlainTextEdit {{
    background-color: {t.bg};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 3px 6px;
    min-height: 20px;
    font-size: 12px;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTextEdit:focus, QPlainTextEdit:focus {{
    border-color: {t.cyan};
}}
QDialog QPushButton:focus, QDialog QListWidget:focus, QDialog QTableWidget:focus {{
    border: 1px solid {t.cyan};
}}
QDialog QCheckBox:focus, QDialog QRadioButton:focus {{
    color: {t.cyan};
}}
QTabWidget::pane {{
    border: 1px solid {t.line};
    background-color: {t.dialog_bg if t.is_dark else t.surface};
}}
QTabBar::tab {{
    background-color: {t.bg if t.is_dark else t.panel_head};
    color: {t.muted};
    border: 1px solid {t.line};
    border-bottom: none;
    padding: 5px 12px;
}}
QTabBar::tab:hover {{
    background-color: {t.raised};
    color: {t.text};
}}
QTabBar::tab:selected {{
    background-color: {t.raised if t.is_dark else t.surface};
    color: {t.text};
    font-weight: 600;
    border-bottom: 2px solid {t.cyan};
}}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 20px;
    border-left: 1px solid {t.thin};
    border-top-right-radius: 3px;
    border-bottom-right-radius: 3px;
    background: transparent;
}}
QComboBox::down-arrow {{
    {arrow_rule}
}}
QComboBox QAbstractItemView {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.line};
    selection-background-color: {t.raised};
    selection-color: {t.cyan};
}}
QCheckBox, QRadioButton {{
    spacing: 6px;
    color: {t.text};
}}
QCheckBox:disabled, QRadioButton:disabled {{
    color: {t.muted};
}}
QGroupBox {{
    border: 1px solid {t.line};
    border-radius: 3px;
    margin-top: 10px;
    padding: 10px 8px 8px 8px;
    font-size: 11px;
    color: {t.muted};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 4px;
    color: {t.muted};
}}
QScrollArea {{
    background-color: {t.bg};
    border: none;
}}
QScrollBar:vertical {{
    background: {t.bg};
    width: 7px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {t.line};
    border-radius: 3px;
    min-height: 24px;
}}
QScrollBar:horizontal {{
    background: {t.bg};
    height: 7px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {t.line};
    border-radius: 3px;
    min-width: 24px;
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    height: 0;
    width: 0;
}}
QSplitter::handle {{
    background-color: {t.line};
}}
QSplitter::handle:hover {{
    background-color: {t.cyan};
}}
QTableWidget, QTreeWidget, QListWidget {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.line};
    gridline-color: {t.thin};
    alternate-background-color: {t.raised};
    selection-background-color: {t.raised};
    selection-color: {t.cyan};
}}
QHeaderView::section {{
    background-color: {t.surface};
    color: {t.muted};
    border: none;
    border-right: 1px solid {t.thin};
    border-bottom: 1px solid {t.line};
    padding: 3px 6px;
    font-size: 10px;
}}
QHeaderView::section:hover {{
    background-color: {t.raised};
    color: {t.text};
}}
QHeaderView::section:last {{
    border-right: none;
}}
QFrame#TopBar {{
    background-color: {t.surface};
    border-bottom: 1px solid {t.line};
}}
QFrame#ProtocolFooter {{
    background-color: {t.surface};
    border-top: 1px solid {t.line};
}}
QFrame#ReplayTransportBar {{
    background-color: {t.surface};
    border-bottom: 1px solid {t.line};
}}
QFrame#ChannelCatalogDock, QFrame#RomTreeDock {{
    background-color: {t.surface};
    border: 1px solid {t.line};
    border-radius: 2px;
}}
QLabel[role="chip"] {{
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 1px 6px;
    font-family: {MONO_CSS};
    font-size: 11px;
    font-weight: 600;
}}
QLabel[role="muted"] {{
    color: {t.muted};
    font-size: 11px;
}}
QLabel[role="error"] {{
    color: {t.red};
    font-size: 11px;
}}
QLabel[role="ok"] {{
    color: {t.green};
    font-size: 11px;
}}
QLabel[role="warn"] {{
    color: {t.amber};
    font-size: 11px;
    font-weight: 600;
}}
QLabel[role="warn-box"] {{
    color: {t.amber};
    border: 1px solid {t.amber};
    border-radius: 3px;
    padding: 6px 8px;
    font-size: 11px;
}}
QLabel[role="warn-pill"] {{
    color: {t.amber};
    border: 1px solid {t.amber};
    border-radius: 3px;
    padding: 1px 6px;
    font-family: {MONO_CSS};
    font-size: 10px;
    font-weight: 600;
}}
QLabel[role="mono"] {{
    font-family: {MONO_CSS};
    font-size: 11px;
}}
QFrame#ToastItem {{
    background-color: {t.raised};
    border: 1px solid {t.line};
    border-radius: 3px;
}}
QPushButton#ToastActionBtn {{
    min-height: 0px;
    padding: 1px 8px;
    font-size: 11px;
}}
QToolButton#ToastCloseBtn {{
    background: transparent;
    border: none;
    min-width: 0px;
    min-height: 0px;
    color: {t.muted};
    font-size: 12px;
    font-weight: 700;
    padding: 0px;
    border-radius: 3px;
}}
QToolButton#ToastCloseBtn:hover {{
    background-color: {t.line};
    color: {t.text};
}}
"""
    return _scale_stylesheet(raw_qss, scale)


def apply_theme(app_or_widget, name: str, *, ui_scale: float | None = None) -> ThemeTokens:
    """Apply ``dark`` or ``day`` theme and live ``ui_scale`` to a QApplication or QWidget."""
    global _UI_SCALE, _BASE_APP_FONT_PT
    if ui_scale is not None:
        _UI_SCALE = normalize_ui_scale(ui_scale)
    scale = _UI_SCALE
    tokens = theme_tokens(name)
    palette = build_qpalette(tokens)
    qss = build_stylesheet(tokens, ui_scale=scale)
    app = QApplication.instance()
    if app is not None:
        install_app_polish(app)
        base_font = app.font()
        if _BASE_APP_FONT_PT is None:
            pt = base_font.pointSizeF()
            _BASE_APP_FONT_PT = pt if pt > 0 else 12.0
        scaled_font = QFont(base_font)
        scaled_font.setPointSizeF(round(_BASE_APP_FONT_PT * scale, 1))
        app.setFont(scaled_font)
    if hasattr(app_or_widget, "setPalette"):
        app_or_widget.setPalette(palette)
    if hasattr(app_or_widget, "setStyleSheet"):
        app_or_widget.setStyleSheet(qss)
    return tokens
