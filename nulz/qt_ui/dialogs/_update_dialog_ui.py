"""UI helpers, signals, and safe browser widgets for UpdateDialog."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Protocol

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from nulz import PRODUCT_NAME

if TYPE_CHECKING:
    from nulz.updater import ReleaseInfo, VerifiedDownload


class _SignalEmitter(Protocol):
    def emit(self, *args: object) -> object: ...


def _format_bytes(count: int) -> str:
    if count <= 0:
        return "0 B"
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{count / 1024.0:.1f} KB"
    return f"{count / (1024.0 * 1024.0):.1f} MB"


def _safe_emit(signal: _SignalEmitter, *args: object) -> None:
    """Emit a Qt signal from a worker thread, ignoring deletion during dialog shutdown."""
    with contextlib.suppress(RuntimeError):
        signal.emit(*args)


class _SafeNotesBrowser(QTextBrowser):
    """Read-only release notes viewer that refuses to load external or local file resources."""

    def loadResource(self, _resource_type: int, _name: QUrl | str, /) -> None:
        return None


class _UpdateWorkerSignals(QObject):
    check_finished = Signal(int, object)
    check_failed = Signal(int, str)
    plugin_check_finished = Signal(int, object, str)
    download_progress = Signal(int, object, object)
    download_finished = Signal(int, object)
    download_failed = Signal(int, str)
    download_cancelled = Signal(int)
    plugin_download_progress = Signal(int, str, str, object, object)
    plugin_download_finished = Signal(int, str, object)
    plugin_download_failed = Signal(int, str, str)
    plugin_download_cancelled = Signal(int)


def install_button_label(
    verified_download: VerifiedDownload | None,
    *,
    is_packaged: bool,
) -> str:
    if verified_download is None:
        return "Download && Update"
    if verified_download.path.suffix.lower() == ".dmg":
        return "Open Disk Image"
    if not is_packaged:
        return "Show Downloaded Package"
    return "Install && Restart"


def _verified_download_tooltip(
    verified_download: VerifiedDownload,
    blockers: tuple[str, ...],
    *,
    is_packaged: bool,
) -> str:
    if blockers:
        return "Stop active sessions to finish installing the update."
    if verified_download.path.suffix.lower() == ".dmg":
        return "Open the verified disk image."
    if not is_packaged:
        return "Reveal the verified update package."
    return "Install the downloaded update and restart the application."


def _release_download_tooltip(
    release: ReleaseInfo,
    blockers: tuple[str, ...],
    *,
    is_packaged: bool,
) -> str:
    if blockers:
        return (
            f"Download v{release.version} now; installation will wait until active sessions stop."
        )
    if release.platform_asset is not None and release.platform_asset.name.lower().endswith(".dmg"):
        return f"Download, verify, and open the v{release.version} disk image."
    if not is_packaged:
        return f"Download, verify, and reveal the v{release.version} package."
    return f"Download, verify, and install v{release.version}."


def action_button_tooltip(
    *,
    installing: bool,
    verified_download: VerifiedDownload | None,
    release: ReleaseInfo | None,
    blockers: tuple[str, ...],
    is_packaged: bool,
) -> str:
    if installing:
        return "Preparing the verified update..."
    if verified_download is not None:
        return _verified_download_tooltip(
            verified_download,
            blockers,
            is_packaged=is_packaged,
        )
    if release is None or release.platform_asset is None:
        return ""
    return _release_download_tooltip(release, blockers, is_packaged=is_packaged)


class UpdateDialogWidgets:
    """Container creating and holding the child widgets for UpdateDialog."""

    def __init__(
        self,
        parent: QWidget,
        *,
        current_version: str,
        channel: str,
        auto_check_updates: bool,
    ) -> None:
        root = QVBoxLayout(parent)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)
        root.addLayout(self._build_header(parent, current_version, channel))

        self.auto_check_box = QCheckBox("Check for updates automatically", parent)
        self.auto_check_box.setChecked(auto_check_updates)
        root.addWidget(self.auto_check_box)

        self.status_label = QLabel("Ready to check for updates.", parent)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.safety_banner = QLabel("", parent)
        self.safety_banner.setTextFormat(Qt.TextFormat.PlainText)
        self.safety_banner.setWordWrap(True)
        self.safety_banner.setProperty("role", "error")
        self.safety_banner.hide()
        root.addWidget(self.safety_banner)

        self.notes_browser = _SafeNotesBrowser(parent)
        self.notes_browser.setReadOnly(True)
        self.notes_browser.setOpenExternalLinks(False)
        self.notes_browser.setOpenLinks(False)
        self.notes_browser.setMinimumHeight(120)
        self.notes_browser.hide()
        root.addWidget(self.notes_browser, 1)

        self.asset_label = QLabel("", parent)
        self.asset_label.setTextFormat(Qt.TextFormat.PlainText)
        self.asset_label.setProperty("role", "muted")
        self.asset_label.setWordWrap(True)
        self.asset_label.hide()
        root.addWidget(self.asset_label)

        self.plugin_section = self._build_plugins_section(parent)
        self.plugin_section.hide()
        root.addWidget(self.plugin_section, 0)

        self.progress_bar = QProgressBar(parent)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.progress_detail = QLabel("", parent)
        self.progress_detail.setTextFormat(Qt.TextFormat.PlainText)
        self.progress_detail.setProperty("role", "muted")
        self.progress_detail.setWordWrap(True)
        self.progress_detail.hide()
        root.addWidget(self.progress_detail)

        root.addLayout(self._build_buttons(parent))

    def _build_header(
        self,
        parent: QWidget,
        current_version: str,
        channel: str,
    ) -> QHBoxLayout:
        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        self.version_label = QLabel(
            f"<b>{PRODUCT_NAME}</b> &nbsp;Current: <code>v{current_version}</code>",
            parent,
        )
        self.version_label.setTextFormat(Qt.TextFormat.RichText)
        header_row.addWidget(self.version_label, 1)

        ch_lbl = QLabel("Channel:", parent)
        self.channel_combo = QComboBox(parent)
        self.channel_combo.addItem("Stable", "stable")
        self.channel_combo.addItem("Pre-release", "prerelease")
        idx = self.channel_combo.findData(channel)
        self.channel_combo.setCurrentIndex(max(0, idx))
        header_row.addWidget(ch_lbl)
        header_row.addWidget(self.channel_combo)
        return header_row

    def _build_plugins_section(self, parent: QWidget) -> QWidget:
        section = QWidget(parent)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(6)

        sep = QFrame(section)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(sep)

        self.plugin_header_label = QLabel("Installed Plugin Updates", section)
        self.plugin_header_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.plugin_header_label)

        self.plugin_table = QTableWidget(0, 4, section)
        self.plugin_table.setHorizontalHeaderLabels(["Plugin", "Installed", "Available", "Status"])
        self.plugin_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.plugin_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.plugin_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.plugin_table.verticalHeader().setVisible(False)
        self.plugin_table.setMinimumHeight(88)
        self.plugin_table.setMaximumHeight(140)
        hdr = self.plugin_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.plugin_table)

        self.plugin_notes_browser = _SafeNotesBrowser(section)
        self.plugin_notes_browser.setReadOnly(True)
        self.plugin_notes_browser.setOpenExternalLinks(False)
        self.plugin_notes_browser.setOpenLinks(False)
        self.plugin_notes_browser.setMinimumHeight(140)
        self.plugin_notes_browser.hide()
        layout.addWidget(self.plugin_notes_browser, 1)

        p_btns = QHBoxLayout()
        p_btns.setSpacing(8)
        self.plugin_release_page_btn = QPushButton("Plugin Release Page", section)
        self.plugin_release_page_btn.hide()
        p_btns.addWidget(self.plugin_release_page_btn)

        self.plugin_skip_btn = QPushButton("Skip Plugin Update", section)
        self.plugin_skip_btn.hide()
        p_btns.addWidget(self.plugin_skip_btn)

        p_btns.addStretch(1)

        self.plugin_update_btn = QPushButton("Update Plugin", section)
        self.plugin_update_btn.setProperty("accent", "true")
        self.plugin_update_btn.setEnabled(False)
        p_btns.addWidget(self.plugin_update_btn)

        self.plugin_update_all_btn = QPushButton("Update All Plugins", section)
        self.plugin_update_all_btn.setEnabled(False)
        p_btns.addWidget(self.plugin_update_all_btn)
        layout.addLayout(p_btns)
        return section

    def _build_buttons(self, parent: QWidget) -> QHBoxLayout:
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.check_btn = QPushButton("Check Again", parent)
        btn_row.addWidget(self.check_btn)

        self.open_page_btn = QPushButton("Release Page", parent)
        self.open_page_btn.hide()
        btn_row.addWidget(self.open_page_btn)

        btn_row.addStretch(1)

        self.skip_btn = QPushButton("Skip Version", parent)
        self.skip_btn.hide()
        btn_row.addWidget(self.skip_btn)

        self.later_btn = QPushButton("Close", parent)
        btn_row.addWidget(self.later_btn)

        self.cancel_dl_btn = QPushButton("Cancel Download", parent)
        self.cancel_dl_btn.hide()
        btn_row.addWidget(self.cancel_dl_btn)

        self.action_btn = QPushButton("Download && Update", parent)
        self.action_btn.setProperty("accent", "true")
        self.action_btn.hide()
        btn_row.addWidget(self.action_btn)
        return btn_row
