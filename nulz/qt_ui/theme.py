"""Design tokens, QPalette, and QSS generation for Dark Instrument and Daylight themes."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor, QPalette

from tools.can_dashboard.settings import normalize_theme


@dataclass(frozen=True)
class ThemeTokens:
    """Color and typography tokens matching the finalized workbench design system."""

    name: str
    is_dark: bool
    bg: str
    surface: str
    cell: str
    raised: str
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
        if not spec:
            return QColor(self.cyan)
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
        hex_value = token_map.get(spec.strip().lower(), spec.strip())
        color = QColor(hex_value)
        return color if color.isValid() else QColor(self.cyan)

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
    surface="#000000",
    cell="#000000",
    raised="#242424",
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
    surface="#ffffff",
    cell="#ffffff",
    raised="#ebebeb",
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

MONO_FONT_FAMILIES = ("SFMono-Regular", "Consolas", "Liberation Mono", "Menlo", "monospace")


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


def build_stylesheet(tokens: ThemeTokens) -> str:
    """Generate the application-wide QSS for ``tokens``."""
    t = tokens
    return f"""
QMainWindow, QDialog {{
    background-color: {t.bg};
    color: {t.text};
    font-size: 13px;
}}
QWidget {{
    color: {t.text};
}}
QMenuBar {{
    background-color: {t.surface};
    color: {t.text};
    border-bottom: 1px solid {t.line};
    padding: 1px 4px;
}}
QMenuBar::item {{
    background: transparent;
    padding: 4px 8px;
    border-radius: 3px;
}}
QMenuBar::item:selected {{
    background-color: {t.raised};
}}
QMenu {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.line};
    padding: 4px;
}}
QMenu::item {{
    padding: 5px 22px 5px 12px;
    border-radius: 3px;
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
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 5px;
    padding: 3px 8px;
    min-height: 22px;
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
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit, QPlainTextEdit {{
    background-color: {t.bg};
    color: {t.text};
    border: 1px solid {t.line};
    border-radius: 4px;
    padding: 3px 6px;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QTextEdit:focus, QPlainTextEdit:focus {{
    border-color: {t.cyan};
}}
QComboBox::drop-down {{
    border: none;
    width: 18px;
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
QGroupBox {{
    border: 1px solid {t.line};
    border-radius: 5px;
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
    width: 9px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {t.line};
    border-radius: 4px;
    min-height: 24px;
}}
QScrollBar:horizontal {{
    background: {t.bg};
    height: 9px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {t.line};
    border-radius: 4px;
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
    border-bottom: 1px solid {t.line};
    border-right: 1px solid {t.thin};
    padding: 4px 6px;
    font-size: 11px;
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
    border-top: 1px solid {t.line};
    border-bottom: 1px solid {t.line};
}}
QFrame#WorkspaceTabBar {{
    background-color: {t.surface};
    border-bottom: 1px solid {t.line};
}}
QFrame#ChannelCatalogDock {{
    background-color: {t.surface};
    border-right: 1px solid {t.line};
}}
QFrame#WidgetCard {{
    background-color: {t.cell};
    border: 1px solid {t.line};
    border-radius: 5px;
}}
QFrame#WidgetCard[alert="true"] {{
    border: 1px solid {t.red};
}}
QFrame#WidgetCard[selected="true"] {{
    border: 1px solid {t.cyan};
}}
QLabel[role="chip"] {{
    border: 1px solid {t.line};
    border-radius: 3px;
    padding: 2px 6px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel[role="muted"] {{
    color: {t.muted};
    font-size: 11px;
}}
QFrame#ToastItem {{
    background-color: {t.raised};
    border: 1px solid {t.line};
    border-radius: 5px;
}}
"""


def apply_theme(app_or_widget, name: str) -> ThemeTokens:
    """Apply ``dark`` or ``day`` theme live to a QApplication or QWidget."""
    tokens = theme_tokens(name)
    palette = build_qpalette(tokens)
    qss = build_stylesheet(tokens)
    if hasattr(app_or_widget, "setPalette"):
        app_or_widget.setPalette(palette)
    if hasattr(app_or_widget, "setStyleSheet"):
        app_or_widget.setStyleSheet(qss)
    return tokens
