"""Operator-confirmed GitHub Releases update dialog with SHA-256 verification and safety gates."""

from __future__ import annotations

import threading
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard import PRODUCT_NAME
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
    execute_prepared_update,
    extract_changelog_markdown,
    is_allowed_web_host,
    prepare_verified_update,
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


def _safe_emit(signal: Any, *args: object) -> None:
    """Emit a Qt signal from a worker thread, ignoring deletion during dialog shutdown."""
    try:
        signal.emit(*args)
    except RuntimeError:
        pass


class _SafeNotesBrowser(QTextBrowser):
    """Read-only release notes viewer that refuses to load external or local file resources."""

    def loadResource(self, resource_type: int, name: QUrl):  # noqa: N802
        return None


class _UpdateWorkerSignals(QObject):
    check_finished = Signal(int, object)
    check_failed = Signal(int, str)
    download_progress = Signal(int, object, object)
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
        on_confirm_quit: Callable[[], bool] | None = None,
        on_install_verified: Callable[[VerifiedDownload, InstallSafetyState], LaunchInstallResult] | None = None,
        on_request_quit: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Software Updates \u00b7 {PRODUCT_NAME}")
        self.setMinimumWidth(520)

        self._client = client if client is not None else UpdateClient()
        self._safety_provider = (
            safety_provider if safety_provider is not None else (lambda: InstallSafetyState())
        )
        self._on_save_preferences = on_save_preferences
        self._on_confirm_quit = on_confirm_quit
        self._on_install_verified = on_install_verified
        self._on_request_quit = on_request_quit

        self._auto_check_updates = bool(auto_check_updates)
        self._channel = normalize_update_channel(update_channel)
        self._skipped_version = normalize_skipped_version(skipped_version)
        self._result: UpdateCheckResult | None = initial_result
        self._verified_download: VerifiedDownload | None = None
        self._checking = False
        self._downloading = False
        self._installing = False
        self._auto_install_on_finish = False
        self._op_seq = 0
        self._cancel_event = threading.Event()
        self._closed = False
        self.preferences_modified = False
        self.quit_requested = False

        # Unparented QObject so Python refcounting keeps it alive until daemon workers exit.
        self._signals = _UpdateWorkerSignals()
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

        self.auto_check_box = QCheckBox(
            "Check for updates automatically",
            self,
        )
        self.auto_check_box.setChecked(self._auto_check_updates)
        self.auto_check_box.toggled.connect(self._on_auto_check_toggled)
        root.addWidget(self.auto_check_box)

        self.status_label = QLabel("Ready to check for updates.", self)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.safety_banner = QLabel("", self)
        self.safety_banner.setTextFormat(Qt.TextFormat.PlainText)
        self.safety_banner.setWordWrap(True)
        self.safety_banner.setProperty("role", "error")
        self.safety_banner.hide()
        root.addWidget(self.safety_banner)

        self.notes_browser = _SafeNotesBrowser(self)
        self.notes_browser.setReadOnly(True)
        self.notes_browser.setOpenExternalLinks(False)
        self.notes_browser.setOpenLinks(False)
        self.notes_browser.setMinimumHeight(180)
        self.notes_browser.anchorClicked.connect(self._on_anchor_clicked)
        self.notes_browser.hide()
        root.addWidget(self.notes_browser, 1)

        self.asset_label = QLabel("", self)
        self.asset_label.setTextFormat(Qt.TextFormat.PlainText)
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
        self.progress_detail.setTextFormat(Qt.TextFormat.PlainText)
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

        self.action_btn = QPushButton("Download && Update", self)
        self.action_btn.setProperty("accent", "true")
        self.action_btn.clicked.connect(self._on_primary_action)
        self.action_btn.hide()
        btn_row.addWidget(self.action_btn)

        root.addLayout(btn_row)

    def _persist_preferences(self) -> None:
        self.preferences_modified = True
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
        if self._downloading or self._installing:
            prev_idx = self.channel_combo.findData(self._channel)
            self.channel_combo.blockSignals(True)
            try:
                self.channel_combo.setCurrentIndex(max(0, prev_idx))
            finally:
                self.channel_combo.blockSignals(False)
            return
        new_ch = normalize_update_channel(self.channel_combo.currentData())
        if new_ch == self._channel:
            return
        self._channel = new_ch
        self._result = None
        self._verified_download = None
        self._auto_install_on_finish = False
        self.notes_browser.clear()
        self.notes_browser.hide()
        self.asset_label.hide()
        self._persist_preferences()
        self.start_check()

    def _on_anchor_clicked(self, url: QUrl) -> None:
        raw = url.toString()
        try:
            safe = validate_https_url(raw, host_allowed=is_allowed_web_host, label="release link")
        except UpdateError:
            return
        parsed = QUrl(safe, QUrl.ParsingMode.StrictMode)
        if parsed.isValid():
            QDesktopServices.openUrl(parsed)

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
        parsed = QUrl(safe, QUrl.ParsingMode.StrictMode)
        if parsed.isValid():
            QDesktopServices.openUrl(parsed)

    def cancel_active_operation(self) -> None:
        self._cancel_event.set()
        self._auto_install_on_finish = False
        if self._downloading:
            self.progress_detail.setText("Cancelling download...")
            self.cancel_dl_btn.setEnabled(False)

    def start_check(self) -> None:
        if self._downloading or self._installing:
            return
        self._cancel_event.set()
        self._op_seq += 1
        seq = self._op_seq
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._checking = True
        self._result = None
        self._verified_download = None
        self._auto_install_on_finish = False
        self.notes_browser.clear()
        self.notes_browser.hide()
        self.asset_label.hide()
        self.status_label.setText("Checking for updates...")
        self.progress_detail.hide()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self._sync_ui_state()
        self._sync_dialog_size()

        channel = self._channel
        skipped = self._skipped_version
        signals = self._signals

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
                if not cancel_ev.is_set():
                    _safe_emit(signals.check_failed, seq, str(exc))
                return
            if not cancel_ev.is_set():
                _safe_emit(signals.check_finished, seq, res)

        threading.Thread(target=_worker, name="vq-update-check", daemon=True).start()

    def _on_check_finished(self, seq: int, result: object) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._checking = False
        self.progress_bar.hide()
        self.progress_bar.setRange(0, 100)
        if isinstance(result, UpdateCheckResult):
            self._render_result(result)
        else:
            self._sync_ui_state()
            self._sync_dialog_size()

    def _on_check_failed(self, seq: int, error_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._checking = False
        self.progress_bar.hide()
        self.progress_bar.setRange(0, 100)
        self.notes_browser.clear()
        self.notes_browser.hide()
        self.asset_label.hide()
        self.status_label.setText(f"Update check failed: {error_text}")
        self._sync_ui_state()
        self._sync_dialog_size()

    def _sync_dialog_size(self) -> None:
        layout = self.layout()
        if layout is not None:
            layout.activate()
        if self.notes_browser.isHidden():
            self.adjustSize()
        else:
            hint = self.sizeHint()
            if self.isVisible():
                target_w = max(self.width(), hint.width())
                target_h = max(self.height(), hint.height(), 360)
            else:
                target_w = max(self.minimumWidth(), hint.width())
                target_h = max(hint.height(), 360)
            self.resize(target_w, target_h)

    def _render_result(self, result: UpdateCheckResult) -> None:
        self._result = result
        latest = result.latest
        if latest is None:
            self.status_label.setText("No releases found for this channel.")
            self.notes_browser.clear()
            self.notes_browser.hide()
            self.asset_label.hide()
            self._sync_ui_state()
            self._sync_dialog_size()
            return

        if result.update_available:
            skip_note = " (previously skipped)" if result.skipped else ""
            pre_tag = " [pre-release]" if latest.prerelease else ""
            span_note = (
                f" ({len(result.releases_between)} releases since v{result.current_version})"
                if len(result.releases_between) > 1
                else ""
            )
            self.status_label.setText(
                f"Update available: v{latest.version}{pre_tag}{span_note}{skip_note}"
            )
            changelog = result.changelog_markdown or extract_changelog_markdown(latest.body)
            if changelog:
                try:
                    self.notes_browser.setMarkdown(changelog)
                except Exception:
                    self.notes_browser.setPlainText(changelog)
                self.notes_browser.show()
            else:
                self.notes_browser.clear()
                self.notes_browser.hide()
            self._update_asset_summary(latest)
        else:
            self.status_label.setText(f"You're up to date (v{result.current_version}).")
            self.notes_browser.clear()
            self.notes_browser.hide()
            self.asset_label.hide()

        self._sync_ui_state()
        self._sync_dialog_size()

    def _update_asset_summary(self, release: ReleaseInfo) -> None:
        if release.platform_asset is None:
            self.asset_label.setText(
                f"No packaged installer available for {self._client.platform_target.label}. "
                "Use Release Page to view available downloads."
            )
            self.asset_label.show()
            return
        if release.checksums_asset is None:
            self.asset_label.setText(
                "Release checksum manifest is missing; automatic install is unavailable."
            )
            self.asset_label.show()
            return
        self.asset_label.setText("")
        self.asset_label.hide()

    def _on_skip_version(self) -> None:
        if self._checking or self._downloading or self._installing:
            return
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
            self.start_download(auto_install=True)

    def start_download(self, *, auto_install: bool = True) -> None:
        if self._checking or self._downloading or self._installing:
            return
        if self._result is None or self._result.latest is None or not self._result.update_available:
            return
        release = self._result.latest
        if not release.is_installable or release.platform_asset is None:
            return

        self._op_seq += 1
        seq = self._op_seq
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._downloading = True
        self._verified_download = None
        self._auto_install_on_finish = bool(auto_install)
        self.cancel_dl_btn.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.progress_detail.setText(f"Downloading v{release.version}...")
        self.progress_detail.show()
        self._sync_ui_state()
        self._sync_dialog_size()

        signals = self._signals

        def _on_progress(done: int, total: int) -> None:
            if not cancel_ev.is_set():
                _safe_emit(signals.download_progress, seq, int(done), int(total))

        def _worker() -> None:
            try:
                verified = self._client.download_and_verify(
                    release,
                    on_progress=_on_progress,
                    cancel_event=cancel_ev,
                )
            except UpdateCancelledError:
                _safe_emit(signals.download_cancelled, seq)
                return
            except Exception as exc:
                if cancel_ev.is_set():
                    _safe_emit(signals.download_cancelled, seq)
                else:
                    _safe_emit(signals.download_failed, seq, str(exc))
                return
            if cancel_ev.is_set():
                _safe_emit(signals.download_cancelled, seq)
            else:
                _safe_emit(signals.download_finished, seq, verified)

        threading.Thread(target=_worker, name="vq-update-download", daemon=True).start()

    def _on_download_progress(self, seq: int, done: object, total: object) -> None:
        if self._closed or seq != self._op_seq or not self._downloading or self._cancel_event.is_set():
            return
        done_i = int(done) if isinstance(done, int) else 0
        total_i = int(total) if isinstance(total, int) else 0
        if total_i > 0:
            pct = max(0, min(100, int((done_i * 100) // total_i)))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            self.progress_detail.setText(
                f"Downloading {_format_bytes(done_i)} / {_format_bytes(total_i)} ({pct}%)..."
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_detail.setText(f"Downloading {_format_bytes(done_i)}...")

    def _on_download_finished(self, seq: int, verified: object) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._downloading = False
        auto_install = self._auto_install_on_finish
        self._auto_install_on_finish = False
        if isinstance(verified, VerifiedDownload):
            self._verified_download = verified
            blockers = check_install_safety(self._safety_provider())
            if auto_install and not blockers:
                self._launch_verified_download()
                return
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
            if blockers:
                btn_name = self._install_button_label().replace("&&", "&")
                self.progress_detail.setText(
                    f"Ready to install v{verified.release.version}. "
                    f"Finish active sessions, then click {btn_name}."
                )
            else:
                self.progress_detail.setText(f"Ready to install v{verified.release.version}.")
            self.progress_detail.show()
        self._sync_ui_state()
        self._sync_dialog_size()

    def _on_download_failed(self, seq: int, error_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._downloading = False
        self._verified_download = None
        self._auto_install_on_finish = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        self.progress_detail.setText(f"Download failed: {error_text}")
        self.progress_detail.show()
        self._sync_ui_state()
        self._sync_dialog_size()

    def _on_download_cancelled(self, seq: int) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._downloading = False
        self._verified_download = None
        self._auto_install_on_finish = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        self.progress_detail.setText("Download cancelled.")
        self.progress_detail.show()
        self._sync_ui_state()
        self._sync_dialog_size()

    def _launch_verified_download(self) -> None:
        download = self._verified_download
        if download is None or self._installing:
            return
        safety = self._safety_provider()
        blockers = check_install_safety(safety)
        if blockers:
            self._sync_ui_state()
            return

        self._installing = True
        self._sync_ui_state()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        if download.path.suffix.lower() == ".dmg":
            self.progress_detail.setText(f"Opening v{download.release.version} disk image...")
        elif not self._client.is_packaged:
            self.progress_detail.setText(f"Opening downloaded v{download.release.version} package...")
        else:
            self.progress_detail.setText(
                f"Installing v{download.release.version}... {PRODUCT_NAME} will close to finish updating."
            )
        self.progress_detail.show()
        self._sync_dialog_size()
        self.repaint()

        btn_name = self._install_button_label().replace("&&", "&")
        outcome: LaunchInstallResult | None = None
        try:
            if self._on_install_verified is not None:
                requires_quit = self._client.is_packaged and download.path.suffix.lower() != ".dmg"
                if requires_quit and self._on_confirm_quit is not None:
                    if not self._on_confirm_quit():
                        self.progress_detail.setText(
                            f"Update installation cancelled. Click {btn_name} when ready."
                        )
                        return
                outcome = self._on_install_verified(download, self._safety_provider())
            else:
                prepared = prepare_verified_update(
                    download,
                    safety=safety,
                    packaged=self._client.is_packaged,
                )
                executed = False
                try:
                    if prepared.should_quit and self._on_confirm_quit is not None:
                        if not self._on_confirm_quit():
                            self.progress_detail.setText(
                                f"Update installation cancelled. Click {btn_name} when ready."
                            )
                            return
                    # Re-check safety immediately before spawning after any confirmation dialog.
                    outcome = execute_prepared_update(prepared, safety=self._safety_provider())
                    executed = True
                finally:
                    if not executed:
                        prepared.cleanup()
        except (ChecksumError, UnsafeInstallError, UpdateError, OSError) as exc:
            prefix = "Install blocked" if isinstance(exc, UnsafeInstallError) else "Update failed"
            self.progress_detail.setText(f"{prefix}: {exc}")
            self.progress_detail.show()
            if isinstance(exc, ChecksumError):
                self._verified_download = None
            return
        finally:
            self._installing = False
            if not self._closed:
                if outcome is None or not outcome.should_quit:
                    self.progress_bar.setRange(0, 100)
                    self.progress_bar.hide()
                self._sync_ui_state()
                self._sync_dialog_size()

        self.progress_detail.setText(outcome.message)
        self.progress_detail.show()
        self._sync_dialog_size()
        if outcome.should_quit:
            self.quit_requested = True
            self.accept()
            if self._on_request_quit is not None:
                self._on_request_quit()

    def _install_button_label(self) -> str:
        if self._verified_download is None:
            return "Download && Update"
        if self._verified_download.path.suffix.lower() == ".dmg":
            return "Open Disk Image"
        if not self._client.is_packaged:
            return "Show Downloaded Package"
        return "Install && Restart"

    def _action_button_tooltip(self, release: ReleaseInfo | None, blockers: tuple[str, ...]) -> str:
        if self._installing:
            return "Preparing the verified update..."
        if self._verified_download is not None:
            if blockers:
                return "Stop active sessions to finish installing the update."
            if self._verified_download.path.suffix.lower() == ".dmg":
                return "Open the verified disk image."
            if not self._client.is_packaged:
                return "Reveal the verified update package."
            return "Install the downloaded update and restart the application."
        if release is None or release.platform_asset is None:
            return ""
        if blockers:
            return f"Download v{release.version} now; installation will wait until active sessions stop."
        if release.platform_asset.name.lower().endswith(".dmg"):
            return f"Download, verify, and open the v{release.version} disk image."
        if not self._client.is_packaged:
            return f"Download, verify, and reveal the v{release.version} package."
        return f"Download, verify, and install v{release.version}."

    def _sync_ui_state(self) -> None:
        rel = self._result.latest if self._result is not None else None
        has_update = bool(self._result is not None and self._result.update_available and rel is not None)
        already_skipped = bool(self._result is not None and self._result.skipped)
        can_download = bool(has_update and rel is not None and rel.is_installable)

        safety = self._safety_provider()
        blockers = check_install_safety(safety)
        prev_safety_hidden = self.safety_banner.isHidden()
        if blockers and (has_update or self._verified_download is not None):
            self.safety_banner.setText("Cannot install update right now: " + " ".join(blockers))
            self.safety_banner.show()
        else:
            self.safety_banner.hide()
        safety_toggled = self.safety_banner.isHidden() != prev_safety_hidden

        busy = self._checking or self._downloading or self._installing
        self.check_btn.setEnabled(not busy)
        self.channel_combo.setEnabled(not self._downloading and not self._installing)

        self.open_page_btn.setVisible(bool(not self._checking and has_update and rel is not None and rel.html_url))
        self.open_page_btn.setEnabled(not self._installing)
        self.skip_btn.setVisible(has_update and not already_skipped and not busy)
        self.later_btn.setText("Remind Later" if has_update else "Close")
        self.later_btn.setVisible(not self._downloading and not self._installing)
        self.cancel_dl_btn.setVisible(self._downloading)

        if self._downloading:
            self.action_btn.hide()
        elif self._verified_download is not None:
            self.action_btn.setText("Updating..." if self._installing else self._install_button_label())
            self.action_btn.setToolTip(self._action_button_tooltip(rel, blockers))
            self.action_btn.setEnabled((not blockers) and (not self._installing))
            self.action_btn.show()
        elif can_download:
            self.action_btn.setText("Download && Update")
            self.action_btn.setToolTip(self._action_button_tooltip(rel, blockers))
            self.action_btn.setEnabled(not busy)
            self.action_btn.show()
        else:
            self.action_btn.hide()

        if safety_toggled:
            self._sync_dialog_size()

    def _cleanup(self) -> None:
        self._closed = True
        self._cancel_event.set()
        self._safety_timer.stop()
        for sig in (
            self._signals.check_finished,
            self._signals.check_failed,
            self._signals.download_progress,
            self._signals.download_finished,
            self._signals.download_failed,
            self._signals.download_cancelled,
        ):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass

    def reject(self) -> None:
        if self._downloading:
            self.cancel_active_operation()
            return
        if self._installing:
            return
        self._cleanup()
        super().reject()

    def accept(self) -> None:
        self._cleanup()
        super().accept()

    def closeEvent(self, event) -> None:
        if self._downloading:
            self.cancel_active_operation()
            event.ignore()
            return
        if self._installing:
            event.ignore()
            return
        self._cleanup()
        super().closeEvent(event)
