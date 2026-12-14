"""Operator-confirmed GitHub Releases update dialog with SHA-256 verification and safety gates."""

from __future__ import annotations

import threading
from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard import PRODUCT_NAME, __version__
from tools.can_dashboard.settings import (
    DEFAULT_UPDATE_CHANNEL,
    normalize_skipped_version,
    normalize_update_channel,
)
from tools.can_dashboard.updater import (
    ChecksumError,
    InstallSafetyState,
    LaunchInstallResult,
    ReleaseInfo,
    UnsafeInstallError,
    UpdateCancelledError,
    UpdateCheckResult,
    UpdateClient,
    UpdateError,
    VerifiedDownload,
    check_install_safety,
    is_allowed_web_host,
    launch_verified_update,
    validate_https_url,
)


def _format_bytes(count: int) -> str:
    if count <= 0:
        return "0 B"
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{count / 1024.0:.1f} KB"
    return f"{count / (1024.0 * 1024.0):.1f} MB"


class _UpdateWorkerSignals(QObject):
    check_finished = Signal(int, object)
    check_failed = Signal(int, str)
    download_progress = Signal(int, int, int)
    download_finished = Signal(int, object)
    download_failed = Signal(int, str)
    download_cancelled = Signal(int)


class UpdateDialog(QDialog):
    """Interactive update check, release notes, verified download, and safe install dialog."""

    def __init__(
        self,
        *,
        auto_check_updates: bool = True,
        update_channel: str = DEFAULT_UPDATE_CHANNEL,
        skipped_version: str = "",
        initial_result: UpdateCheckResult | None = None,
        auto_start_check: bool = True,
        client: UpdateClient | None = None,
        safety_provider: Callable[[], InstallSafetyState] | None = None,
        on_save_preferences: Callable[[bool, str, str], None] | None = None,
        on_install_verified: Callable[[VerifiedDownload, InstallSafetyState], LaunchInstallResult] | None = None,
        on_request_quit: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Software Updates \u00b7 {PRODUCT_NAME}")
        self.setMinimumWidth(560)
        self.setMinimumHeight(420)

        self._client = client if client is not None else UpdateClient()
        self._safety_provider = (
            safety_provider if safety_provider is not None else (lambda: InstallSafetyState())
        )
        self._on_save_preferences = on_save_preferences
        self._on_install_verified = on_install_verified
        self._on_request_quit = on_request_quit

        self._auto_check_updates = bool(auto_check_updates)
        self._channel = normalize_update_channel(update_channel)
        self._skipped_version = normalize_skipped_version(skipped_version)
        self._result: UpdateCheckResult | None = initial_result
        self._verified_download: VerifiedDownload | None = None
        self._checking = False
        self._downloading = False
        self._op_seq = 0
        self._cancel_event = threading.Event()
        self._closed = False

        self._signals = _UpdateWorkerSignals(self)
        self._signals.check_finished.connect(self._on_check_finished)
        self._signals.check_failed.connect(self._on_check_failed)
        self._signals.download_progress.connect(self._on_download_progress)
        self._signals.download_finished.connect(self._on_download_finished)
        self._signals.download_failed.connect(self._on_download_failed)
        self._signals.download_cancelled.connect(self._on_download_cancelled)

        self._build_ui()

        # Poll safety blockers periodically while open so stopping a recording unblocks install.
        self._safety_timer = QTimer(self)
        self._safety_timer.setInterval(500)
        self._safety_timer.timeout.connect(self._sync_ui_state)
        self._safety_timer.start()

        if initial_result is not None:
            self._render_result(initial_result)
        elif auto_start_check:
            self.start_check()
        else:
            self._sync_ui_state()

    @property
    def current_result(self) -> UpdateCheckResult | None:
        return self._result

    @property
    def verified_download(self) -> VerifiedDownload | None:
        return self._verified_download

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        self.version_label = QLabel(
            f"<b>{PRODUCT_NAME}</b> &nbsp;Current: <code>v{self._client.current_version}</code>",
            self,
        )
        self.version_label.setTextFormat(Qt.TextFormat.RichText)
        header_row.addWidget(self.version_label, 1)

        ch_lbl = QLabel("Channel:", self)
        self.channel_combo = QComboBox(self)
        self.channel_combo.addItem("Stable", "stable")
        self.channel_combo.addItem("Pre-release", "prerelease")
        idx = self.channel_combo.findData(self._channel)
        self.channel_combo.setCurrentIndex(max(0, idx))
        self.channel_combo.currentIndexChanged.connect(self._on_channel_changed)
        header_row.addWidget(ch_lbl)
        header_row.addWidget(self.channel_combo)
        root.addLayout(header_row)

        self.auto_check_box = QCheckBox("Check for updates automatically on startup", self)
        self.auto_check_box.setChecked(self._auto_check_updates)
        self.auto_check_box.toggled.connect(self._on_auto_check_toggled)
        root.addWidget(self.auto_check_box)

        self.status_label = QLabel("Ready to check GitHub Releases.", self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.safety_banner = QLabel("", self)
        self.safety_banner.setWordWrap(True)
        self.safety_banner.setProperty("role", "error")
        self.safety_banner.hide()
        root.addWidget(self.safety_banner)

        self.notes_browser = QTextBrowser(self)
        self.notes_browser.setReadOnly(True)
        self.notes_browser.setOpenExternalLinks(False)
        self.notes_browser.setOpenLinks(False)
        self.notes_browser.anchorClicked.connect(self._on_anchor_clicked)
        self.notes_browser.setPlaceholderText("Release notes will appear here after checking for updates.")
        root.addWidget(self.notes_browser, 1)

        self.asset_label = QLabel("", self)
        self.asset_label.setProperty("role", "muted")
        self.asset_label.setWordWrap(True)
        self.asset_label.hide()
        root.addWidget(self.asset_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.progress_detail = QLabel("", self)
        self.progress_detail.setProperty("role", "muted")
        self.progress_detail.setWordWrap(True)
        self.progress_detail.hide()
        root.addWidget(self.progress_detail)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.check_btn = QPushButton("Check Again", self)
        self.check_btn.clicked.connect(self.start_check)
        btn_row.addWidget(self.check_btn)

        self.open_page_btn = QPushButton("Release Page", self)
        self.open_page_btn.clicked.connect(self._open_release_page)
        self.open_page_btn.hide()
        btn_row.addWidget(self.open_page_btn)

        btn_row.addStretch(1)

        self.skip_btn = QPushButton("Skip Version", self)
        self.skip_btn.clicked.connect(self._on_skip_version)
        self.skip_btn.hide()
        btn_row.addWidget(self.skip_btn)

        self.later_btn = QPushButton("Close", self)
        self.later_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.later_btn)

        self.cancel_dl_btn = QPushButton("Cancel Download", self)
        self.cancel_dl_btn.clicked.connect(self.cancel_active_operation)
        self.cancel_dl_btn.hide()
        btn_row.addWidget(self.cancel_dl_btn)

        self.action_btn = QPushButton("Download & Verify", self)
        self.action_btn.setProperty("accent", "true")
        self.action_btn.clicked.connect(self._on_primary_action)
        self.action_btn.hide()
        btn_row.addWidget(self.action_btn)

        root.addLayout(btn_row)

    def _persist_preferences(self) -> None:
        if self._on_save_preferences is not None:
            self._on_save_preferences(
                self._auto_check_updates,
                self._channel,
                self._skipped_version,
            )

    def _on_auto_check_toggled(self, checked: bool) -> None:
        self._auto_check_updates = bool(checked)
        self._persist_preferences()

    def _on_channel_changed(self) -> None:
        new_ch = normalize_update_channel(self.channel_combo.currentData())
        if new_ch == self._channel:
            return
        self._channel = new_ch
        self._verified_download = None
        self._persist_preferences()
        if not self._downloading:
            self.start_check()

    def _on_anchor_clicked(self, url: QUrl) -> None:
        raw = url.toString()
        try:
            safe = validate_https_url(raw, host_allowed=is_allowed_web_host, label="release link")
        except UpdateError:
            return
        QDesktopServices.openUrl(QUrl(safe))

    def _open_release_page(self) -> None:
        rel = self._result.latest if self._result is not None else None
        if rel is None or not rel.html_url:
            return
        try:
            safe = validate_https_url(
                rel.html_url,
                host_allowed=is_allowed_web_host,
                label="release page URL",
            )
        except UpdateError:
            return
        QDesktopServices.openUrl(QUrl(safe))

    def cancel_active_operation(self) -> None:
        self._cancel_event.set()
        if self._downloading:
            self.progress_detail.setText("Cancelling download...")

    def start_check(self) -> None:
        if self._downloading:
            return
        self._cancel_event.set()
        self._op_seq += 1
        seq = self._op_seq
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._checking = True
        self._verified_download = None
        self.status_label.setText(f"Checking GitHub Releases ({self._channel})...")
        self.progress_detail.hide()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self._sync_ui_state()

        channel = self._channel
        skipped = self._skipped_version

        def _worker() -> None:
            try:
                res = self._client.check_for_updates(
                    channel=channel,
                    skipped_version=skipped,
                    cancel_event=cancel_ev,
                )
            except UpdateCancelledError:
                return
            except Exception as exc:
                self._signals.check_failed.emit(seq, str(exc))
                return
            self._signals.check_finished.emit(seq, res)

        threading.Thread(target=_worker, name="vq-update-check", daemon=True).start()

    def _on_check_finished(self, seq: int, result: object) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._checking = False
        self.progress_bar.hide()
        self.progress_bar.setRange(0, 100)
        if isinstance(result, UpdateCheckResult):
            self._render_result(result)

    def _on_check_failed(self, seq: int, error_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._checking = False
        self.progress_bar.hide()
        self.progress_bar.setRange(0, 100)
        self.status_label.setText(f"Update check failed: {error_text}")
        self._sync_ui_state()

    def _render_result(self, result: UpdateCheckResult) -> None:
        self._result = result
        latest = result.latest
        if latest is None:
            self.status_label.setText(
                f"No published releases found on channel '{result.channel}' for {result.repo}."
            )
            self.notes_browser.setPlainText("")
            self.asset_label.hide()
            self._sync_ui_state()
            return

        if result.update_available:
            skip_note = " (previously skipped)" if result.skipped else ""
            pre_tag = " [pre-release]" if latest.prerelease else ""
            self.status_label.setText(
                f"Update available: v{latest.version}{pre_tag}{skip_note} "
                f"(installed: v{result.current_version})."
            )
        else:
            self.status_label.setText(
                f"{PRODUCT_NAME} v{result.current_version} is up to date "
                f"(latest on {result.channel}: v{latest.version})."
            )

        body = latest.body.strip() or f"Release {latest.name or latest.tag_name}"
        try:
            self.notes_browser.setMarkdown(body)
        except Exception:
            self.notes_browser.setPlainText(body)

        self._update_asset_summary(latest)
        self._sync_ui_state()

    def _update_asset_summary(self, release: ReleaseInfo) -> None:
        if release.platform_asset is None:
            self.asset_label.setText(
                f"No packaged installer found for {self._client.platform_target.label}. "
                "Use Release Page to view available artifacts."
            )
            self.asset_label.show()
            return
        if release.checksums_asset is None:
            self.asset_label.setText(
                f"Asset: {release.platform_asset.name} ({_format_bytes(release.platform_asset.size)}) "
                "- SHA256SUMS manifest missing (blocked for safety)."
            )
            self.asset_label.show()
            return
        pkg_note = "" if self._client.is_packaged else " (source checkout: will verify and reveal file)"
        self.asset_label.setText(
            f"Asset: {release.platform_asset.name} ({_format_bytes(release.platform_asset.size)}) "
            f"\u00b7 Verified via {release.checksums_asset.name}{pkg_note}"
        )
        self.asset_label.show()

    def _on_skip_version(self) -> None:
        rel = self._result.latest if self._result is not None else None
        if rel is None:
            return
        self._skipped_version = normalize_skipped_version(rel.version)
        self._persist_preferences()
        self.reject()

    def _on_primary_action(self) -> None:
        if self._verified_download is not None:
            self._launch_verified_download()
        else:
            self.start_download()

    def start_download(self) -> None:
        if self._checking or self._downloading:
            return
        if self._result is None or self._result.latest is None or not self._result.update_available:
            return
        release = self._result.latest
        if release.platform_asset is None or release.checksums_asset is None:
            return

        self._op_seq += 1
        seq = self._op_seq
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._downloading = True
        self._verified_download = None
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.progress_detail.setText(f"Downloading {release.platform_asset.name} and verifying SHA-256...")
        self.progress_detail.show()
        self._sync_ui_state()

        def _on_progress(done: int, total: int) -> None:
            self._signals.download_progress.emit(seq, int(done), int(total))

        def _worker() -> None:
            try:
                verified = self._client.download_and_verify(
                    release,
                    on_progress=_on_progress,
                    cancel_event=cancel_ev,
                )
            except UpdateCancelledError:
                self._signals.download_cancelled.emit(seq)
                return
            except Exception as exc:
                self._signals.download_failed.emit(seq, str(exc))
                return
            self._signals.download_finished.emit(seq, verified)

        threading.Thread(target=_worker, name="vq-update-download", daemon=True).start()

    def _on_download_progress(self, seq: int, done: int, total: int) -> None:
        if self._closed or seq != self._op_seq or not self._downloading:
            return
        if total > 0:
            pct = max(0, min(100, int((done * 100) // total)))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            self.progress_detail.setText(
                f"Downloading {_format_bytes(done)} / {_format_bytes(total)} ({pct}%)..."
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_detail.setText(f"Downloading {_format_bytes(done)}...")

    def _on_download_finished(self, seq: int, verified: object) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._downloading = False
        if isinstance(verified, VerifiedDownload):
            self._verified_download = verified
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
            self.progress_detail.setText(
                f"SHA-256 verified ({verified.sha256[:16]}...) \u00b7 Ready to install v{verified.release.version}."
            )
            self.progress_detail.show()
        self._sync_ui_state()

    def _on_download_failed(self, seq: int, error_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._downloading = False
        self._verified_download = None
        self.progress_bar.hide()
        self.progress_detail.setText(f"Download / verification failed: {error_text}")
        self.progress_detail.show()
        self._sync_ui_state()

    def _on_download_cancelled(self, seq: int) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._downloading = False
        self._verified_download = None
        self.progress_bar.hide()
        self.progress_detail.setText("Download cancelled.")
        self.progress_detail.show()
        self._sync_ui_state()

    def _launch_verified_download(self) -> None:
        if self._verified_download is None:
            return
        safety = self._safety_provider()
        blockers = check_install_safety(safety)
        if blockers:
            self._sync_ui_state()
            return
        try:
            if self._on_install_verified is not None:
                outcome = self._on_install_verified(self._verified_download, safety)
            else:
                outcome = launch_verified_update(self._verified_download, safety=safety)
        except (ChecksumError, UnsafeInstallError, UpdateError, OSError) as exc:
            self.progress_detail.setText(f"Install blocked: {exc}")
            self.progress_detail.show()
            if isinstance(exc, ChecksumError):
                self._verified_download = None
            self._sync_ui_state()
            return

        self.progress_detail.setText(outcome.message)
        self.progress_detail.show()
        if outcome.should_quit:
            self.accept()
            if self._on_request_quit is not None:
                self._on_request_quit()
        else:
            self._sync_ui_state()

    def _sync_ui_state(self) -> None:
        safety = self._safety_provider()
        blockers = check_install_safety(safety)
        if blockers:
            self.safety_banner.setText("Update install blocked: " + " ".join(blockers))
            self.safety_banner.show()
        else:
            self.safety_banner.hide()

        self.check_btn.setEnabled(not self._checking and not self._downloading)
        self.channel_combo.setEnabled(not self._downloading)

        rel = self._result.latest if self._result is not None else None
        has_update = bool(self._result is not None and self._result.update_available and rel is not None)
        can_download = bool(
            has_update
            and rel is not None
            and rel.platform_asset is not None
            and rel.checksums_asset is not None
        )

        self.open_page_btn.setVisible(bool(rel is not None and rel.html_url))
        self.skip_btn.setVisible(has_update and not self._downloading)
        self.later_btn.setText("Remind Later" if has_update else "Close")
        self.later_btn.setVisible(not self._downloading)
        self.cancel_dl_btn.setVisible(self._downloading)

        if self._downloading:
            self.action_btn.hide()
        elif self._verified_download is not None:
            if self._client.is_packaged:
                self.action_btn.setText("Install && Restart")
            else:
                self.action_btn.setText("Open Verified Package")
            self.action_btn.setEnabled(not blockers)
            self.action_btn.show()
        elif can_download:
            self.action_btn.setText("Download && Verify")
            self.action_btn.setEnabled(not self._checking)
            self.action_btn.show()
        else:
            self.action_btn.hide()

    def _cleanup(self) -> None:
        self._closed = True
        self._cancel_event.set()
        self._safety_timer.stop()

    def reject(self) -> None:
        self._cleanup()
        super().reject()

    def accept(self) -> None:
        self._cleanup()
        super().accept()

    def closeEvent(self, event) -> None:
        self._cleanup()
        super().closeEvent(event)
