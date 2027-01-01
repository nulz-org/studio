"""Custom themed About dialog for nulz studio."""

from __future__ import annotations

import platform
import sys
from typing import TYPE_CHECKING

import PySide6
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz import (
    DOCS_URL,
    GITHUB_URL,
    LICENSE_URL,
    PRODUCT_NAME,
    SUPPORT_URL,
    WEBSITE_URL,
    __version__,
)
from nulz import analytics as dashboard_analytics
from nulz.qt_ui.icons import render_app_icon_pixmap
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    ThemeTokens,
    current_ui_scale,
    scale_stylesheet,
    scaled_px,
)
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_APP_TAGLINE = (
    "Extensible desktop ECU workbench for ROM calibration, live tuning, "
    "telemetry, diagnostics, and flashing."
)
_LICENSE_LABEL = "FSL-1.1-ALv2"
_COPY_FEEDBACK_MS = 1800
_INLINE_PLUGIN_MAX_CHARS = 46
_INLINE_PLUGIN_MAX_CHARS_WITH_BADGE = 38


def open_external_url(url: str) -> bool:
    """Open an external HTTPS URL in the user's default browser."""
    parsed = QUrl(url.strip())
    if not parsed.isValid() or parsed.scheme().lower() != "https" or not parsed.host():
        return False
    return bool(QDesktopServices.openUrl(parsed))


def _runtime_summary() -> str:
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    qt_ver = str(getattr(PySide6, "__version__", "") or "unknown")
    os_name = {"darwin": "macOS", "win32": "Windows"}.get(sys.platform, platform.system() or "OS")
    arch = platform.machine().strip().lower()
    arch_norm = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(arch, arch)
    host = f"{os_name} {arch_norm}".strip()
    return f"Python {py_ver} \u00b7 PySide6 {qt_ver} \u00b7 {host}"


def format_about_system_info(
    *,
    version: str,
    runtime: str,
    plugin_api_version: str = "",
    loaded_plugins: Sequence[str] = (),
) -> str:
    """Build a plain-text environment summary suitable for clipboard / bug reports."""
    lines = [
        f"{PRODUCT_NAME} v{version}",
        f"Runtime: {runtime}",
    ]
    if plugin_api_version:
        lines.append(f"Plugin API: v{plugin_api_version}")
    plugins_val = ", ".join(loaded_plugins) if loaded_plugins else "None loaded"
    lines.append(f"Plugins: {plugins_val}")
    lines.append(f"License: {_LICENSE_LABEL}")
    return "\n".join(lines)


def format_plugins_inline(
    loaded_plugins: Sequence[str],
    *,
    max_chars: int = _INLINE_PLUGIN_MAX_CHARS,
    max_chars_with_badge: int = _INLINE_PLUGIN_MAX_CHARS_WITH_BADGE,
) -> tuple[str, int]:
    """Format loaded plugins as a single compact line plus hidden overflow count."""
    items = tuple(loaded_plugins)
    if not items:
        return "", 0
    full = ", ".join(items)
    if len(full) <= max_chars:
        return full, 0
    shown: list[str] = [items[0]]
    used = len(items[0])
    for item in items[1:]:
        candidate = used + 2 + len(item)
        if candidate > max_chars_with_badge:
            break
        shown.append(item)
        used = candidate
    return ", ".join(shown), len(items) - len(shown)


def _build_about_qss(tokens: ThemeTokens) -> str:
    card_bg = "#14161a" if tokens.is_dark else "#ffffff"
    card_border = "#282c34" if tokens.is_dark else "#d6d9df"
    pill_bg = "#172544" if tokens.is_dark else "#e3ecff"
    pill_border = "#28437a" if tokens.is_dark else "#b3ccff"
    pill_fg = "#8cb7ff" if tokens.is_dark else "#1342b8"
    more_bg = "#20242c" if tokens.is_dark else "#eceff4"
    more_border = "#353b47" if tokens.is_dark else "#c6ccd6"
    sep_color = "#2a2d33" if tokens.is_dark else "#d8dce2"
    link_hover_bg = "#252930" if tokens.is_dark else "#e4e7ec"
    donate_bg = "#1647db"
    donate_hover = "#2357ee"
    donate_pressed = "#1139b5"
    donate_border = "#3569ff"
    return f"""
QLabel#AboutTitle {{
    font-size: 18px;
    font-weight: 700;
    color: {tokens.text};
}}
QLabel#AboutVersionPill {{
    font-family: {MONO_CSS};
    font-size: 11px;
    font-weight: 600;
    color: {pill_fg};
    background-color: {pill_bg};
    border: 1px solid {pill_border};
    border-radius: 9px;
    padding: 2px 8px;
}}
QLabel#AboutTagline {{
    font-size: 12px;
    color: {tokens.soft};
}}
QFrame#AboutInfoCard {{
    background-color: {card_bg};
    border: 1px solid {card_border};
    border-radius: 6px;
}}
QLabel#AboutPluginsMorePill {{
    font-family: {MONO_CSS};
    font-size: 10px;
    font-weight: 600;
    color: {tokens.soft};
    background-color: {more_bg};
    border: 1px solid {more_border};
    border-radius: 8px;
    padding: 1px 6px;
}}
QLabel#AboutFieldKey {{
    background: transparent;
    font-size: 11px;
    color: {tokens.muted};
}}
QLabel#AboutFieldVal {{
    background: transparent;
    font-family: {MONO_CSS};
    font-size: 11px;
    color: {tokens.text};
}}
QLabel#AboutFieldMuted {{
    background: transparent;
    font-size: 11px;
    color: {tokens.muted};
}}
QPushButton#AboutLinkBtn {{
    background: transparent;
    border: 1px solid {card_border};
    border-radius: 4px;
    padding: 4px 10px;
    font-size: 11px;
    color: {tokens.soft};
}}
QPushButton#AboutLinkBtn:hover {{
    background-color: {link_hover_bg};
    color: {tokens.text};
}}
QPushButton#AboutDonateBtn {{
    background-color: {donate_bg};
    border: 1px solid {donate_border};
    border-radius: 4px;
    padding: 0px 16px;
    font-size: 12px;
    font-weight: 600;
    color: #ffffff;
}}
QPushButton#AboutDonateBtn:hover {{
    background-color: {donate_hover};
}}
QPushButton#AboutDonateBtn:pressed {{
    background-color: {donate_pressed};
}}
QFrame#AboutRule {{
    background-color: {sep_color};
    border: none;
}}
"""


class AboutDialog(QDialog):
    """Themed About dialog with runtime metadata, project links, and support CTA."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        theme: ThemeTokens = DARK_THEME,
        version: str = __version__,
        plugin_api_version: str = "",
        loaded_plugins: Sequence[str] = (),
        url_opener: Callable[[str], bool] | None = None,
        check_updates_enabled: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._version = str(version)
        self._plugin_api_version = str(plugin_api_version).strip()
        self._loaded_plugins = tuple(str(item) for item in loaded_plugins)
        self._runtime = _runtime_summary()
        self._url_opener = open_external_url if url_opener is None else url_opener
        self._check_updates_enabled = bool(check_updates_enabled)
        self.check_updates_requested = False
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.timeout.connect(self._reset_copy_button)

        self.setWindowTitle(f"About {PRODUCT_NAME}")
        self.setModal(True)
        self.setMinimumWidth(scaled_px(476))
        self.setStyleSheet(scale_stylesheet(_build_about_qss(theme), current_ui_scale()))

        root = QVBoxLayout(self)
        margin = scaled_px(20)
        root.setContentsMargins(margin, margin, margin, margin)
        root.setSpacing(scaled_px(14))

        root.addLayout(self._build_header())
        self.info_card = self._build_info_card()
        root.addWidget(self.info_card)
        root.addLayout(self._build_links_row())

        rule = QFrame(self)
        rule.setObjectName("AboutRule")
        rule.setFrameShape(QFrame.Shape.HLine)
        rule.setFixedHeight(1)
        root.addWidget(rule)

        root.addLayout(self._build_footer())

        set_ui_ids(
            [
                (self, "dialog.about"),
                (self.version_label, "dialog.about.version"),
                (self.info_card, "dialog.about.info_card"),
                (self.website_btn, "dialog.about.website_btn"),
                (self.docs_btn, "dialog.about.docs_btn"),
                (self.github_btn, "dialog.about.github_btn"),
                (self.license_btn, "dialog.about.license_btn"),
                (self.copy_info_btn, "dialog.about.copy_info_btn"),
                (self.donate_btn, "dialog.about.donate_btn"),
                (self.check_updates_btn, "dialog.about.check_updates_btn"),
                (self.close_btn, "dialog.about.close_btn"),
            ]
        )
        self.adjustSize()
        self.setFixedHeight(self.sizeHint().height())

    def _build_header(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(scaled_px(16))

        icon_pt = scaled_px(64)
        pixmap = render_app_icon_pixmap(icon_pt * 2)
        pixmap.setDevicePixelRatio(2.0)
        icon_lbl = QLabel(self)
        icon_lbl.setPixmap(pixmap)
        icon_lbl.setFixedSize(icon_pt, icon_pt)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(scaled_px(6))

        title_row = QHBoxLayout()
        title_row.setSpacing(scaled_px(8))
        title_lbl = QLabel(PRODUCT_NAME, self)
        title_lbl.setObjectName("AboutTitle")
        self.version_label = QLabel(f"v{self._version}", self)
        self.version_label.setObjectName("AboutVersionPill")
        self.version_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        title_row.addWidget(title_lbl)
        title_row.addWidget(self.version_label, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        col.addLayout(title_row)

        tagline = QLabel(_APP_TAGLINE, self)
        tagline.setObjectName("AboutTagline")
        tagline.setWordWrap(True)
        col.addWidget(tagline)

        row.addLayout(col, 1)
        return row

    def _build_plugins_widget(self, parent: QWidget) -> tuple[str, QWidget]:
        shown_text, hidden_count = format_plugins_inline(self._loaded_plugins)
        if not shown_text:
            empty = QLabel("None loaded", parent)
            empty.setObjectName("AboutFieldMuted")
            empty.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            return "Plugins", empty

        full_tooltip = "\n".join(self._loaded_plugins)
        if hidden_count <= 0:
            lbl = QLabel(shown_text, parent)
            lbl.setObjectName("AboutFieldVal")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lbl.setToolTip(full_tooltip)
            return "Plugins", lbl

        container = QWidget(parent)
        container.setAutoFillBackground(False)
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(scaled_px(6))

        lbl = QLabel(shown_text, container)
        lbl.setObjectName("AboutFieldVal")
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl.setToolTip(full_tooltip)

        badge = QLabel(f"+{hidden_count}", container)
        badge.setObjectName("AboutPluginsMorePill")
        badge.setToolTip(full_tooltip)
        badge.setCursor(Qt.CursorShape.WhatsThisCursor)

        row.addWidget(lbl)
        row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        return "Plugins", container

    def _build_info_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("AboutInfoCard")
        grid = QGridLayout(card)
        pad_x = scaled_px(14)
        pad_y = scaled_px(12)
        grid.setContentsMargins(pad_x, pad_y, pad_x, pad_y)
        grid.setHorizontalSpacing(scaled_px(14))
        grid.setVerticalSpacing(scaled_px(6))
        grid.setColumnStretch(1, 1)

        row_idx = 0

        def _add_text_row(label_text: str, value_text: str) -> None:
            nonlocal row_idx
            key_lbl = QLabel(label_text, card)
            key_lbl.setObjectName("AboutFieldKey")
            val_lbl = QLabel(value_text, card)
            val_lbl.setObjectName("AboutFieldVal")
            val_lbl.setWordWrap(True)
            val_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(key_lbl, row_idx, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(val_lbl, row_idx, 1, Qt.AlignmentFlag.AlignTop)
            row_idx += 1

        _add_text_row("Runtime", self._runtime)
        if self._plugin_api_version:
            _add_text_row("Plugin API", f"v{self._plugin_api_version}")

        plugins_key, plugins_widget = self._build_plugins_widget(card)
        plugins_key_lbl = QLabel(plugins_key, card)
        plugins_key_lbl.setObjectName("AboutFieldKey")
        grid.addWidget(plugins_key_lbl, row_idx, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(plugins_widget, row_idx, 1, Qt.AlignmentFlag.AlignTop)
        row_idx += 1

        _add_text_row("License", _LICENSE_LABEL)
        return card

    def _make_link_button(self, text: str, url: str) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setObjectName("AboutLinkBtn")
        btn.setAutoDefault(False)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(url)
        btn.clicked.connect(lambda _checked=False, target=url: self._url_opener(target))
        return btn

    def _build_links_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(scaled_px(6))

        self.website_btn = self._make_link_button("Website", WEBSITE_URL)
        self.docs_btn = self._make_link_button("Docs", DOCS_URL)
        self.github_btn = self._make_link_button("GitHub", GITHUB_URL)
        self.license_btn = self._make_link_button("License", LICENSE_URL)

        self.copy_info_btn = QPushButton("Copy Info", self)
        self.copy_info_btn.setObjectName("AboutLinkBtn")
        self.copy_info_btn.setAutoDefault(False)
        self.copy_info_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_info_btn.setToolTip("Copy version and runtime details to clipboard")
        self.copy_info_btn.clicked.connect(self.copy_system_info)

        row.addWidget(self.website_btn)
        row.addWidget(self.docs_btn)
        row.addWidget(self.github_btn)
        row.addWidget(self.license_btn)
        row.addStretch(1)
        row.addWidget(self.copy_info_btn)
        return row

    def _build_footer(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(scaled_px(8))

        self.donate_btn = QPushButton("Donate", self)
        self.donate_btn.setObjectName("AboutDonateBtn")
        self.donate_btn.setAutoDefault(False)
        self.donate_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.donate_btn.setToolTip(SUPPORT_URL)
        self.donate_btn.clicked.connect(self._on_donate_clicked)

        self.check_updates_btn = QPushButton("Check for Updates...", self)
        self.check_updates_btn.setAutoDefault(False)
        self.check_updates_btn.setEnabled(self._check_updates_enabled)
        if self._check_updates_enabled:
            self.check_updates_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.check_updates_btn.setToolTip("Check for application and plugin updates")
        else:
            self.check_updates_btn.setToolTip(
                "Unavailable while an exclusive bus operation is active"
            )
        self.check_updates_btn.clicked.connect(self._on_check_updates_clicked)

        self.close_btn = QPushButton("Close", self)
        self.close_btn.setDefault(True)
        self.close_btn.clicked.connect(self.accept)

        row.addWidget(self.donate_btn)
        row.addStretch(1)
        row.addWidget(self.check_updates_btn)
        row.addWidget(self.close_btn)
        footer_h = max(
            self.check_updates_btn.sizeHint().height(),
            self.close_btn.sizeHint().height(),
        )
        self.donate_btn.setFixedHeight(footer_h)
        return row

    def _on_donate_clicked(self) -> None:
        if self._url_opener(SUPPORT_URL):
            dashboard_analytics.track("support_link_opened", {"source": "about"})

    def _on_check_updates_clicked(self) -> None:
        if not self._check_updates_enabled:
            return
        self.check_updates_requested = True
        self.accept()

    def system_info_text(self) -> str:
        """Return plain-text version, runtime, and loaded plugins summary."""
        return format_about_system_info(
            version=self._version,
            runtime=self._runtime,
            plugin_api_version=self._plugin_api_version,
            loaded_plugins=self._loaded_plugins,
        )

    def copy_system_info(self) -> str:
        """Copy system info text to the application clipboard and show brief feedback."""
        text = self.system_info_text()
        QApplication.clipboard().setText(text)
        self.copy_info_btn.setText("Copied")
        self._copy_reset_timer.start(_COPY_FEEDBACK_MS)
        return text

    def _reset_copy_button(self) -> None:
        self.copy_info_btn.setText("Copy Info")
