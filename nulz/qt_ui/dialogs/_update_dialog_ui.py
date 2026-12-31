"""UI helpers, signals, and unified master-detail widgets for UpdateDialog."""

from __future__ import annotations

import contextlib
import inspect
from typing import TYPE_CHECKING, Protocol

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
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
from nulz.qt_ui.dialogs._update_dialog_geometry import (
    UPDATE_DIALOG_DEFAULT_WIDTH,
    UPDATE_DIALOG_EXPANDED_HEIGHT,
    UPDATE_DIALOG_MIN_WIDTH,
    UpdateDialogGeometryState,
    _rect_center,
    compute_clamped_dialog_geometry,
    handle_update_dialog_show,
    record_update_dialog_move,
    record_update_dialog_resize,
    suspend_dialog_layout_resize,
    sync_update_dialog_geometry,
)

if TYPE_CHECKING:
    from nulz.updater import ReleaseInfo, VerifiedDownload

__all__ = [
    "UPDATE_DIALOG_DEFAULT_WIDTH",
    "UPDATE_DIALOG_EXPANDED_HEIGHT",
    "UPDATE_DIALOG_MIN_WIDTH",
    "UpdateDialogGeometryState",
    "UpdateDialogWidgets",
    "_SafeNotesBrowser",
    "_UpdateWorkerSignals",
    "_format_bytes",
    "_rect_center",
    "_safe_emit",
    "action_button_tooltip",
    "callable_accepts_second_arg",
    "compute_clamped_dialog_geometry",
    "handle_update_dialog_show",
    "install_button_label",
    "record_update_dialog_move",
    "record_update_dialog_resize",
    "set_button_accent",
    "suspend_dialog_layout_resize",
    "sync_update_dialog_geometry",
]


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


def callable_accepts_second_arg(cb: object, *, kw_name: str = "") -> bool:
    """Return True when ``cb`` accepts at least two positional args or ``kw_name``."""
    if not callable(cb):
        return False
    try:
        sig = inspect.signature(cb)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        return False
    positional = [
        p
        for p in params
        if p.kind in {inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD}
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    return has_varargs or len(positional) >= 2 or (bool(kw_name) and kw_name in sig.parameters)


def set_button_accent(btn: QPushButton, *, accent: bool) -> None:
    """Toggle the theme accent property on ``btn`` and refresh its QSS polish when changed."""
    desired = "true" if accent else "false"
    if btn.property("accent") == desired:
        return
    btn.setProperty("accent", desired)
    style = btn.style()
    style.unpolish(btn)
    style.polish(btn)


class _SafeNotesBrowser(QTextBrowser):
    """Read-only release notes viewer that refuses to load external or local file resources."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rendered_content_key: tuple[object, str, bool] | None = None

    def loadResource(self, _resource_type: int, _name: QUrl | str, /) -> None:
        return None

    def clear(self, /) -> None:
        self._rendered_content_key = None
        super().clear()

    def setMarkdown(self, markdown: str, /) -> None:
        self._rendered_content_key = None
        super().setMarkdown(markdown)

    def setPlainText(self, text: str, /) -> None:
        self._rendered_content_key = None
        super().setPlainText(text)

    def set_notes_content(
        self,
        text: str,
        *,
        markdown: bool = True,
        context_key: object = None,
    ) -> None:
        """Render ``text`` only when content or selection context changed, preserving scroll."""
        if not text:
            if (
                self._rendered_content_key is not None
                or not self.isHidden()
                or not self.document().isEmpty()
            ):
                self.clear()
                self.hide()
            return
        next_key = (context_key, text, bool(markdown))
        if self._rendered_content_key == next_key:
            if self.isHidden():
                self.show()
            return
        if markdown:
            try:
                self.setMarkdown(text)
            except Exception:  # noqa: BLE001
                self.setPlainText(text)
        else:
            self.setPlainText(text)
        self._rendered_content_key = next_key
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)
        if self.isHidden():
            self.show()


class _UpdateWorkerSignals(QObject):
    check_finished = Signal(int, object)
    check_failed = Signal(int, str)
    plugin_check_finished = Signal(int, str, object, str)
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
    """Container creating and holding the unified master-detail widgets for UpdateDialog."""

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

        self.updates_section = self._build_updates_table_section(parent)
        self.updates_section.hide()
        root.addWidget(self.updates_section)

        self.details_bar = self._build_details_bar(parent)
        self.details_bar.hide()
        root.addWidget(self.details_bar)

        self.notes_browser = _SafeNotesBrowser(parent)
        self.notes_browser.setReadOnly(True)
        self.notes_browser.setOpenExternalLinks(False)
        self.notes_browser.setOpenLinks(False)
        self.notes_browser.setMinimumHeight(140)
        self.notes_browser.hide()
        root.addWidget(self.notes_browser, 1)

        self.asset_label = QLabel("", parent)
        self.asset_label.setTextFormat(Qt.TextFormat.PlainText)
        self.asset_label.setProperty("role", "muted")
        self.asset_label.setWordWrap(True)
        self.asset_label.hide()
        root.addWidget(self.asset_label)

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

    def _build_updates_table_section(self, parent: QWidget) -> QWidget:
        section = QWidget(parent)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.updates_table = QTableWidget(0, 5, section)
        self.updates_table.setHorizontalHeaderLabels(
            ["Component", "Type", "Installed", "Available", "Status"]
        )
        self.updates_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.updates_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.updates_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.updates_table.verticalHeader().setVisible(False)
        self.updates_table.setMinimumHeight(105)
        self.updates_table.setMaximumHeight(175)
        hdr = self.updates_table.horizontalHeader()
        hdr.setMinimumSectionSize(56)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.updates_table)
        return section

    def _build_details_bar(self, parent: QWidget) -> QWidget:
        bar = QWidget(parent)
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 2, 0, 0)
        row.setSpacing(8)

        self.details_header_label = QLabel("Release Notes", bar)
        self.details_header_label.setTextFormat(Qt.TextFormat.PlainText)
        self.details_header_label.setProperty("role", "muted")
        row.addWidget(self.details_header_label, 1)

        self.open_page_btn = QPushButton("Release Page", bar)
        self.open_page_btn.hide()
        row.addWidget(self.open_page_btn)

        self.skip_btn = QPushButton("Skip", bar)
        self.skip_btn.hide()
        row.addWidget(self.skip_btn)
        return bar

    def _build_buttons(self, parent: QWidget) -> QHBoxLayout:
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.check_btn = QPushButton("Check Again", parent)
        btn_row.addWidget(self.check_btn)

        btn_row.addStretch(1)

        self.later_btn = QPushButton("Close", parent)
        btn_row.addWidget(self.later_btn)

        self.cancel_dl_btn = QPushButton("Cancel Download", parent)
        self.cancel_dl_btn.hide()
        btn_row.addWidget(self.cancel_dl_btn)

        self.action_btn = QPushButton("Download && Update", parent)
        self.action_btn.setProperty("accent", "true")
        self.action_btn.hide()
        btn_row.addWidget(self.action_btn)

        self.update_all_btn = QPushButton("Update All", parent)
        self.update_all_btn.setProperty("accent", "true")
        self.update_all_btn.hide()
        btn_row.addWidget(self.update_all_btn)
        return btn_row
