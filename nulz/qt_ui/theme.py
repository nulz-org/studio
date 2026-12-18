"""Design tokens, QPalette, and QSS generation for Dark Instrument and Daylight themes."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
import sys

from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFormLayout,
    QLabel,
    QProxyStyle,
    QPushButton,
    QStyle,
    QStyleOptionComboBox,
    QStyleOptionFrame,
    QStyleOptionSpinBox,
    QStyleOptionToolButton,
    QToolButton,
    QToolTip,
    QWidget,
)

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


def configure_form_layout(form: QFormLayout, *, spacing: int = 8) -> QFormLayout:
    """Apply consistent left-aligned expanding-field QFormLayout policy across platforms (incl. macOS)."""
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    form.setHorizontalSpacing(12)
    form.setVerticalSpacing(spacing)
    return form


def theme_tokens(name: str) -> ThemeTokens:
    """Return ThemeTokens for ``dark`` or ``day`` (normalizing legacy ``light``)."""
    return THEMES[normalize_theme(name)]


def build_qpalette(tokens: ThemeTokens) -> QPalette:
    """Build a clean neutral monochrome Fusion QPalette aligned with ``tokens``."""
    palette = QPalette()
    if tokens.is_dark:
        win_bg = QColor("#1e1e1e")
        base_bg = QColor("#131313")
        alt_bg = QColor("#191919")
        btn_bg = QColor("#2a2a2a")
        light = QColor("#3a3a3a")
        midlight = QColor("#2f2f2f")
        mid = QColor("#222222")
        dark = QColor("#121212")
        text = QColor(tokens.text)
        muted = QColor("#787878")
        disabled = QColor("#666666")
        cyan = QColor(tokens.cyan)

        palette.setColor(QPalette.ColorRole.Window, win_bg)
        palette.setColor(QPalette.ColorRole.WindowText, text)
        palette.setColor(QPalette.ColorRole.Base, base_bg)
        palette.setColor(QPalette.ColorRole.AlternateBase, alt_bg)
        palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#242424"))
        palette.setColor(QPalette.ColorRole.ToolTipText, text)
        palette.setColor(QPalette.ColorRole.Text, text)
        palette.setColor(QPalette.ColorRole.PlaceholderText, muted)
        palette.setColor(QPalette.ColorRole.Button, btn_bg)
        palette.setColor(QPalette.ColorRole.ButtonText, text)
        palette.setColor(QPalette.ColorRole.BrightText, QColor(tokens.red))
        palette.setColor(QPalette.ColorRole.Link, cyan)
        palette.setColor(QPalette.ColorRole.Highlight, QColor("#3a3a3a"))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
        palette.setColor(QPalette.ColorRole.Light, light)
        palette.setColor(QPalette.ColorRole.Midlight, midlight)
        palette.setColor(QPalette.ColorRole.Mid, mid)
        palette.setColor(QPalette.ColorRole.Dark, dark)
        palette.setColor(QPalette.ColorRole.Shadow, QColor("#000000"))
        palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
        palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
        palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
        return palette

    win_bg = QColor("#f2f2f2")
    base_bg = QColor("#ffffff")
    alt_bg = QColor("#f7f7f7")
    btn_bg = QColor("#e9e9e9")
    text = QColor(tokens.text)
    muted = QColor("#686868")
    disabled = QColor("#969696")
    cyan = QColor(tokens.cyan)
    line = QColor("#c8c8c8")

    palette.setColor(QPalette.ColorRole.Window, win_bg)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, base_bg)
    palette.setColor(QPalette.ColorRole.AlternateBase, alt_bg)
    palette.setColor(QPalette.ColorRole.ToolTipBase, base_bg)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.PlaceholderText, muted)
    palette.setColor(QPalette.ColorRole.Button, btn_bg)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor(tokens.red))
    palette.setColor(QPalette.ColorRole.Link, cyan)
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#d0d0d0"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#111111"))
    palette.setColor(QPalette.ColorRole.Light, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Midlight, QColor("#e6e6e6"))
    palette.setColor(QPalette.ColorRole.Mid, line)
    palette.setColor(QPalette.ColorRole.Dark, QColor("#b8b8b8"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    return palette


def build_stylesheet(tokens: ThemeTokens, *, ui_scale: float | None = None) -> str:
    """Generate targeted hybrid QSS for instrument cards, badges, and custom chrome.

    Standard Qt controls (QPushButton, QToolButton, QLineEdit, QComboBox, QSpinBox,
    QCheckBox, QRadioButton, QMenu, QMenuBar, QTabBar, QScrollBar, QTreeWidget,
    QTableWidget, QListWidget, QGroupBox, QDialog) are intentionally left unstyled so
    the platform QStyle and Qt.ColorScheme render them natively.
    """
    t = tokens
    scale = _UI_SCALE if ui_scale is None else normalize_ui_scale(ui_scale)
    dark_surface_qss = (
        """
/* Pure dark telemetry cockpit; all standard Qt controls render natively via Fusion + QPalette */
QMainWindow {
    background-color: #000000;
}
QToolBar {
    background-color: #161616;
    border: none;
    border-bottom: 1px solid #282828;
    padding: 2px 4px 2px 2px;
    spacing: 4px;
}
QToolBar#ReplayTransportBar {
    border-bottom: none;
    border-top: 1px solid #282828;
}
QToolBar::separator {
    width: 1px;
    background-color: #2e2e2e;
    margin: 4px 4px;
}
QStatusBar {
    background-color: #161616;
    border-top: 1px solid #282828;
}
QFrame#ChannelCatalogDock, QFrame#RomTreeDock, QFrame#AgentChatDock {
    background-color: #161616;
}
"""
        if t.is_dark
        else """
QToolBar {
    background-color: #f0f0f0;
    border: none;
    border-bottom: 1px solid #d0d0d0;
    padding: 2px 4px 2px 2px;
    spacing: 4px;
}
QToolBar#ReplayTransportBar {
    border-bottom: none;
    border-top: 1px solid #d0d0d0;
}
QToolBar::separator {
    width: 1px;
    background-color: #d0d0d0;
    margin: 4px 4px;
}
QStatusBar {
    background-color: #f0f0f0;
    border-top: 1px solid #d0d0d0;
}
QFrame#ChannelCatalogDock, QFrame#RomTreeDock, QFrame#AgentChatDock {
    background-color: #f2f2f2;
}
"""
    )
    tab_bg = "#161616" if t.is_dark else "#f0f0f0"
    tab_border = "#282828" if t.is_dark else "#d0d0d0"
    tab_hover = "#242424" if t.is_dark else "rgba(0, 0, 0, 0.06)"
    raw_qss = f"""
{dark_surface_qss}
/* Instrument canvas surface */
QScrollArea#WorkspaceScroll {{
    background-color: {t.bg};
    border: none;
}}

/* Native Fusion workspace tab strip */
QWidget#WorkspaceTabBar {{
    background-color: {tab_bg};
    border-bottom: 1px solid {tab_border};
}}
QToolButton#NewTabBtn {{
    background: transparent;
    border: none;
    border-radius: 3px;
    padding: 0px;
    margin: 0px 0px 0px 2px;
}}
QToolButton#NewTabBtn:hover {{
    background-color: {tab_hover};
}}

/* Semantic accents on buttons when explicitly flagged */
QPushButton[accent="true"], QToolButton[accent="true"] {{
    font-weight: 600;
}}
QPushButton[danger="true"], QToolButton[danger="true"] {{
    color: {t.red};
    font-weight: 600;
}}
QPushButton[accent="true"]:disabled, QToolButton[accent="true"]:disabled,
QPushButton[danger="true"]:disabled, QToolButton[danger="true"]:disabled {{
    color: {"#666666" if t.is_dark else "#969696"};
    font-weight: 400;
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

/* Embedded AI chat dock compact controls (keep native Fusion button rendering) */
QComboBox#AgentSessionCombo {{
    font-size: 11px;
}}
QPushButton#AgentSubBtn, QToolButton#AgentSubBtn {{
    font-size: 11px;
}}
QPushButton#AgentMiniBtn, QToolButton#AgentMiniBtn {{
    font-size: 10px;
}}
QPushButton#AgentMiniBtn[warn="true"] {{
    color: {t.amber};
}}
QPushButton#AgentMiniBtn[busy="true"] {{
    color: {t.cyan};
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
QPushButton#AgentQueueBtn {{
    padding: 0px;
    min-width: 38px;
    max-width: 38px;
    min-height: 28px;
    max-height: 28px;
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
    color: {t.text};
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

/* Semantic label roles */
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

/* Transient toast stack */
QFrame#ToastItem {{
    background-color: {t.raised};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 4px;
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


class WorkbenchFusionStyle(QProxyStyle):
    """Cross-platform Fusion proxy style with symmetric QToolButton layout and crisp dark input frames."""

    _LEFT_ALIGN_TOOLBUTTONS = frozenset({"AgentWorkToggleBtn", "AgentStepToggleBtn"})

    def __init__(self) -> None:
        super().__init__("Fusion")
        self.setObjectName("WorkbenchFusion")

    @staticmethod
    def _is_dark_palette(opt) -> bool:
        try:
            return opt.palette.window().color().lightness() < 96
        except Exception:
            return False

    @staticmethod
    def _is_raised_toolbar_button(widget: QWidget | None) -> bool:
        return (
            isinstance(widget, QToolButton)
            and not widget.autoRaise()
            and widget.maximumHeight() > 100
        )

    def pixelMetric(self, metric, opt=None, widget=None):  # type: ignore[override]
        if metric == QStyle.PixelMetric.PM_ToolBarHandleExtent:
            return scaled_px(12)
        return super().pixelMetric(metric, opt, widget)

    def sizeFromContents(self, ct, opt, size, widget=None):  # type: ignore[override]
        if (
            ct == QStyle.ContentsType.CT_ToolButton
            and isinstance(opt, QStyleOptionToolButton)
            and self._is_raised_toolbar_button(widget)
        ):
            style = opt.toolButtonStyle
            has_icon = not opt.icon.isNull()
            has_text = bool(opt.text)
            h_pad = scaled_px(8)
            gap = scaled_px(5)
            has_menu = bool(
                opt.features & QStyleOptionToolButton.ToolButtonFeature.HasMenu
            ) or bool(widget is not None and widget.property("dropdown_indicator"))
            menu_w = scaled_px(14) if has_menu else 0
            icon_w = opt.iconSize.width() if has_icon else 0
            icon_h = opt.iconSize.height() if has_icon else 0
            text_w = (
                opt.fontMetrics.horizontalAdvance(opt.text.replace("&", ""))
                if has_text
                else 0
            )
            text_h = opt.fontMetrics.height() if has_text else 0
            h = max(scaled_px(26), max(icon_h, text_h) + scaled_px(8))
            if style == Qt.ToolButtonStyle.ToolButtonIconOnly and has_icon:
                w = max(h, icon_w + h_pad * 2 + menu_w)
                return QSize(w, h)
            if style == Qt.ToolButtonStyle.ToolButtonTextOnly or not has_icon:
                return QSize(text_w + h_pad * 2 + menu_w, h)
            if style == Qt.ToolButtonStyle.ToolButtonTextBesideIcon and has_icon and has_text:
                return QSize(h_pad + icon_w + gap + text_w + h_pad + menu_w, h)
        return super().sizeFromContents(ct, opt, size, widget)

    def drawControl(self, element, opt, painter, widget=None):  # type: ignore[override]
        if (
            element == QStyle.ControlElement.CE_ToolButtonLabel
            and isinstance(opt, QStyleOptionToolButton)
            and (widget is None or widget.objectName() not in self._LEFT_ALIGN_TOOLBUTTONS)
        ):
            style = opt.toolButtonStyle
            has_icon = not opt.icon.isNull()
            has_text = bool(opt.text)
            if style == Qt.ToolButtonStyle.ToolButtonTextBesideIcon and has_icon and has_text:
                rect = QRect(opt.rect)
                has_menu = bool(
                    opt.features & QStyleOptionToolButton.ToolButtonFeature.HasMenu
                )
                split_menu = bool(
                    opt.features & QStyleOptionToolButton.ToolButtonFeature.MenuButtonPopup
                )
                if has_menu and not split_menu:
                    rect.adjust(0, 0, -scaled_px(10), 0)
                if opt.state & QStyle.StateFlag.State_Sunken:
                    rect.translate(1, 1)
                gap = scaled_px(5)
                icon_sz = opt.iconSize
                text = opt.text
                text_w = opt.fontMetrics.horizontalAdvance(text.replace("&", ""))
                total_w = icon_sz.width() + gap + text_w
                start_x = rect.x() + max(0, (rect.width() - total_w) // 2)
                icon_y = rect.y() + (rect.height() - icon_sz.height()) // 2
                mode = QIcon.Mode.Normal
                if not (opt.state & QStyle.StateFlag.State_Enabled):
                    mode = QIcon.Mode.Disabled
                elif opt.state & QStyle.StateFlag.State_MouseOver:
                    mode = QIcon.Mode.Active
                state = (
                    QIcon.State.On
                    if (opt.state & QStyle.StateFlag.State_On)
                    else QIcon.State.Off
                )
                pm = opt.icon.pixmap(icon_sz, mode, state)
                painter.drawPixmap(start_x, icon_y, pm)
                text_rect = QRect(
                    start_x + icon_sz.width() + gap,
                    rect.y(),
                    text_w + 2,
                    rect.height(),
                )
                self.drawItemText(
                    painter,
                    text_rect,
                    int(
                        Qt.AlignmentFlag.AlignLeft
                        | Qt.AlignmentFlag.AlignVCenter
                        | Qt.TextFlag.TextShowMnemonic
                    ),
                    opt.palette,
                    bool(opt.state & QStyle.StateFlag.State_Enabled),
                    text,
                    QPalette.ColorRole.ButtonText,
                )
                return
            if (
                (style == Qt.ToolButtonStyle.ToolButtonTextOnly or not has_icon)
                and has_text
                and self._is_raised_toolbar_button(widget)
            ):
                rect = QRect(opt.rect)
                has_menu = bool(
                    opt.features & QStyleOptionToolButton.ToolButtonFeature.HasMenu
                ) or bool(widget is not None and widget.property("dropdown_indicator"))
                split_menu = bool(
                    opt.features & QStyleOptionToolButton.ToolButtonFeature.MenuButtonPopup
                )
                if has_menu and not split_menu:
                    rect.adjust(0, 0, -scaled_px(10), 0)
                if opt.state & QStyle.StateFlag.State_Sunken:
                    rect.translate(1, 1)
                self.drawItemText(
                    painter,
                    rect,
                    int(
                        Qt.AlignmentFlag.AlignCenter
                        | Qt.TextFlag.TextShowMnemonic
                    ),
                    opt.palette,
                    bool(opt.state & QStyle.StateFlag.State_Enabled),
                    opt.text,
                    QPalette.ColorRole.ButtonText,
                )
                return
        super().drawControl(element, opt, painter, widget)

    def drawPrimitive(self, element, opt, painter, widget=None):  # type: ignore[override]
        if element == QStyle.PrimitiveElement.PE_IndicatorToolBarHandle:
            is_dark = self._is_dark_palette(opt)
            dot_col = QColor("#555555" if is_dark else "#a0a0a0")
            r = opt.rect
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(dot_col)
            if opt.state & QStyle.StateFlag.State_Horizontal:
                # 2 columns x 5 rows of 2px dots positioned for symmetric gap between adjacent toolbars.
                cx = r.x() + 1
                total_h = 5 * 2 + 4 * 2
                cy = r.y() + (r.height() - total_h) // 2
                for row in range(5):
                    for col in range(2):
                        painter.drawRect(cx + col * 3, cy + row * 4, 2, 2)
            else:
                total_w = 5 * 2 + 4 * 2
                cx = r.x() + (r.width() - total_w) // 2
                cy = r.y() + 1
                for col in range(5):
                    for row in range(2):
                        painter.drawRect(cx + col * 4, cy + row * 3, 2, 2)
            painter.restore()
            return
        super().drawPrimitive(element, opt, painter, widget)
        if not self._is_dark_palette(opt):
            return
        if element == QStyle.PrimitiveElement.PE_FrameLineEdit:
            line_w = getattr(opt, "lineWidth", 1)
            if line_w <= 0:
                return
            focused = bool(opt.state & QStyle.StateFlag.State_HasFocus)
            border = QColor("#686868" if focused else "#383838")
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(opt.rect).adjusted(0.5, 0.5, -0.5, -0.5), 2.5, 2.5)
            painter.restore()
        elif element == QStyle.PrimitiveElement.PE_Frame and isinstance(opt, QStyleOptionFrame):
            if opt.lineWidth <= 0:
                return
            focused = bool(opt.state & QStyle.StateFlag.State_HasFocus)
            border = QColor("#585858" if focused else "#2e2e2e")
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(opt.rect).adjusted(0.5, 0.5, -0.5, -0.5))
            painter.restore()

    def drawComplexControl(self, control, opt, painter, widget=None):  # type: ignore[override]
        super().drawComplexControl(control, opt, painter, widget)
        if (
            control == QStyle.ComplexControl.CC_ToolButton
            and isinstance(opt, QStyleOptionToolButton)
            and widget is not None
            and widget.property("dropdown_indicator")
        ):
            arrow_opt = QStyleOptionToolButton(opt)
            aw = scaled_px(10)
            ah = scaled_px(8)
            arrow_opt.rect = QRect(
                opt.rect.right() - aw - scaled_px(5),
                opt.rect.center().y() - ah // 2 + 1,
                aw,
                ah,
            )
            self.drawPrimitive(
                QStyle.PrimitiveElement.PE_IndicatorArrowDown,
                arrow_opt,
                painter,
                widget,
            )
        if not self._is_dark_palette(opt):
            return
        if control == QStyle.ComplexControl.CC_SpinBox and isinstance(opt, QStyleOptionSpinBox):
            focused = bool(opt.state & QStyle.StateFlag.State_HasFocus)
            border = QColor("#686868" if focused else "#383838")
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(opt.rect).adjusted(0.5, 0.5, -0.5, -0.5), 2.5, 2.5)
            painter.restore()
        elif (
            control == QStyle.ComplexControl.CC_ComboBox
            and isinstance(opt, QStyleOptionComboBox)
            and opt.editable
        ):
            focused = bool(opt.state & QStyle.StateFlag.State_HasFocus)
            border = QColor("#686868" if focused else "#383838")
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(opt.rect).adjusted(0.5, 0.5, -0.5, -0.5), 2.5, 2.5)
            painter.restore()


def ensure_fusion_style(app: QApplication | None = None) -> None:
    """Switch the QApplication to the cross-platform WorkbenchFusion style once."""
    target = app if app is not None else QApplication.instance()
    if target is None:
        return
    if bool(target.property("_vq_fusion_style_installed")):
        return
    try:
        cur_style = target.style()
        if cur_style is not None and cur_style.objectName() == "WorkbenchFusion":
            target.setProperty("_vq_fusion_style_installed", True)
            return
        style = WorkbenchFusionStyle()
        target.setStyle(style)
        target.setProperty("_vq_fusion_style_installed", True)
        # Keep the Python wrapper alive for the lifetime of QApplication so
        # Shiboken6 never drops or double-decrefs the active QProxyStyle.
        setattr(target, "_vq_fusion_style", style)
    except Exception:
        pass


def apply_theme(app_or_widget, name: str, *, ui_scale: float | None = None) -> ThemeTokens:
    """Apply ``dark`` or ``day`` hybrid native theme and live ``ui_scale``."""
    global _UI_SCALE, _BASE_APP_FONT_PT
    if ui_scale is not None:
        _UI_SCALE = normalize_ui_scale(ui_scale)
    scale = _UI_SCALE
    tokens = theme_tokens(name)
    qss = build_stylesheet(tokens, ui_scale=scale)
    app = QApplication.instance()
    if app is not None:
        install_app_polish(app)
        ensure_fusion_style(app)
        try:
            scheme = Qt.ColorScheme.Dark if tokens.is_dark else Qt.ColorScheme.Light
            app.styleHints().setColorScheme(scheme)
        except Exception:
            pass
        base_font = app.font()
        if _BASE_APP_FONT_PT is None:
            pt = base_font.pointSizeF()
            _BASE_APP_FONT_PT = pt if pt > 0 else 12.0
        scaled_font = QFont(base_font)
        scaled_font.setPointSizeF(round(_BASE_APP_FONT_PT * scale, 1))
        app.setFont(scaled_font)
    if hasattr(app_or_widget, "setPalette"):
        app_or_widget.setPalette(build_qpalette(tokens))
    if hasattr(app_or_widget, "setStyleSheet"):
        app_or_widget.setStyleSheet(qss)
    return tokens
