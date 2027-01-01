"""QPalette and hybrid QSS generation for Dark Instrument and Daylight themes."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from PySide6.QtGui import QColor, QPalette

from nulz.settings import normalize_ui_scale

if TYPE_CHECKING:
    from nulz.qt_ui.theme import ThemeTokens

_SCALABLE_QSS_PROPS = frozenset(
    {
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
    }
)
_QSS_DECL_RE = re.compile(r"([a-z-]+)\s*:\s*([^;{}\n]+);")
_QSS_PX_RE = re.compile(r"(?<![A-Za-z0-9_.-])(-?\d+(?:\.\d+)?)px\b")


def scale_stylesheet(qss: str, scale: float) -> str:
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
            scaled = round(raw * s) + (extra if raw > 0 else 0)
            if raw > 0 and scaled < 1:
                scaled = 1
            return f"{scaled}px"

        return f"{match.group(1)}: {_QSS_PX_RE.sub(_replace_px, val)};"

    return _QSS_DECL_RE.sub(_replace_decl, qss)


def _apply_palette_roles(
    palette: QPalette,
    roles: tuple[tuple[QPalette.ColorRole, QColor], ...],
    disabled: QColor,
) -> QPalette:
    for role, color in roles:
        palette.setColor(role, color)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    return palette


def build_qpalette(tokens: ThemeTokens) -> QPalette:
    """Build a clean neutral monochrome Fusion QPalette aligned with ``tokens``."""
    palette = QPalette()
    text = QColor(tokens.text)
    cyan = QColor(tokens.cyan)
    if tokens.is_dark:
        roles = (
            (QPalette.ColorRole.Window, QColor("#1e1e1e")),
            (QPalette.ColorRole.WindowText, text),
            (QPalette.ColorRole.Base, QColor("#131313")),
            (QPalette.ColorRole.AlternateBase, QColor("#191919")),
            (QPalette.ColorRole.ToolTipBase, QColor("#242424")),
            (QPalette.ColorRole.ToolTipText, text),
            (QPalette.ColorRole.Text, text),
            (QPalette.ColorRole.PlaceholderText, QColor("#787878")),
            (QPalette.ColorRole.Button, QColor("#2a2a2a")),
            (QPalette.ColorRole.ButtonText, text),
            (QPalette.ColorRole.BrightText, QColor(tokens.red)),
            (QPalette.ColorRole.Link, cyan),
            (QPalette.ColorRole.Highlight, QColor("#3a3a3a")),
            (QPalette.ColorRole.HighlightedText, QColor("#ffffff")),
            (QPalette.ColorRole.Light, QColor("#3a3a3a")),
            (QPalette.ColorRole.Midlight, QColor("#2f2f2f")),
            (QPalette.ColorRole.Mid, QColor("#222222")),
            (QPalette.ColorRole.Dark, QColor("#121212")),
            (QPalette.ColorRole.Shadow, QColor("#000000")),
        )
        return _apply_palette_roles(palette, roles, QColor("#666666"))

    base_bg = QColor("#ffffff")
    roles = (
        (QPalette.ColorRole.Window, QColor("#f2f2f2")),
        (QPalette.ColorRole.WindowText, text),
        (QPalette.ColorRole.Base, base_bg),
        (QPalette.ColorRole.AlternateBase, QColor("#f7f7f7")),
        (QPalette.ColorRole.ToolTipBase, base_bg),
        (QPalette.ColorRole.ToolTipText, text),
        (QPalette.ColorRole.Text, text),
        (QPalette.ColorRole.PlaceholderText, QColor("#686868")),
        (QPalette.ColorRole.Button, QColor("#e9e9e9")),
        (QPalette.ColorRole.ButtonText, text),
        (QPalette.ColorRole.BrightText, QColor(tokens.red)),
        (QPalette.ColorRole.Link, cyan),
        (QPalette.ColorRole.Highlight, QColor("#d0d0d0")),
        (QPalette.ColorRole.HighlightedText, QColor("#111111")),
        (QPalette.ColorRole.Light, QColor("#ffffff")),
        (QPalette.ColorRole.Midlight, QColor("#e6e6e6")),
        (QPalette.ColorRole.Mid, QColor("#c8c8c8")),
        (QPalette.ColorRole.Dark, QColor("#b8b8b8")),
    )
    return _apply_palette_roles(palette, roles, QColor("#969696"))


def build_stylesheet_for_tokens(
    tokens: ThemeTokens,
    *,
    mono_css: str,
    scale: float,
) -> str:
    """Generate targeted hybrid QSS for instrument cards, badges, and custom chrome."""
    t = tokens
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
QTabWidget::pane {
    background-color: #191919;
    border: 1px solid #2e2e2e;
    border-radius: 3px;
    top: -1px;
}
QTabWidget > QTabBar::tab {
    background-color: #151515;
    color: #969696;
    border: 1px solid #2a2a2a;
    border-bottom: none;
    border-top-left-radius: 3px;
    border-top-right-radius: 3px;
    padding: 5px 12px;
    margin-right: 2px;
}
QTabWidget > QTabBar::tab:hover:!selected {
    background-color: #212121;
    color: #d8d8d8;
}
QTabWidget > QTabBar::tab:selected {
    background-color: #191919;
    color: #f0f0f0;
    border-color: #2e2e2e;
    border-bottom: 1px solid #191919;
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
QTabWidget::pane {
    background-color: #f6f6f6;
    border: 1px solid #d0d0d0;
    border-radius: 3px;
    top: -1px;
}
QTabWidget > QTabBar::tab {
    background-color: #e9e9e9;
    color: #5e5e5e;
    border: 1px solid #d0d0d0;
    border-bottom: none;
    border-top-left-radius: 3px;
    border-top-right-radius: 3px;
    padding: 5px 12px;
    margin-right: 2px;
}
QTabWidget > QTabBar::tab:hover:!selected {
    background-color: #efefef;
    color: #141414;
}
QTabWidget > QTabBar::tab:selected {
    background-color: #f6f6f6;
    color: #141414;
    border-color: #d0d0d0;
    border-bottom: 1px solid #f6f6f6;
}
"""
    )
    tab_bg = t.bg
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
    font-family: {mono_css};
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
    font-family: {mono_css};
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
    padding: 3px 7px 1px 7px;
    font-family: {mono_css};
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
    padding: 3px 7px 1px 7px;
    font-family: {mono_css};
    font-size: 10px;
    font-weight: 600;
}}
QLabel[role="mono"] {{
    font-family: {mono_css};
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
    return scale_stylesheet(raw_qss, scale)
