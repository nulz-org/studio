"""Unified Software Updates dialog for application and external plugin updates."""

from __future__ import annotations

import contextlib
import dataclasses
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSignalBlocker, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QWidget

from nulz import PRODUCT_NAME
from nulz import analytics as dashboard_analytics
from nulz.plugins.api import PLUGIN_API_VERSION
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginCatalogCancelledError,
    PluginInstallResult,
    PluginUpdateInfo,
    ReleaseETagCache,
    VerifiedPluginPackage,
    check_plugin_updates,
    has_installed_external_plugins,
)
from nulz.qt_ui.dialogs._dialog_ids import attach_update_ui_ids
from nulz.qt_ui.dialogs._update_dialog_app import (
    launch_verified_app_download,
    on_app_download_cancelled,
    on_app_download_failed,
    on_app_download_finished,
    on_app_download_progress,
    pending_update_all_targets,
    render_app_update_result,
    start_app_download_flow,
    sync_update_dialog_ui_state,
)
from nulz.qt_ui.dialogs._update_dialog_plugins import (
    APP_ROW_KEY,
    on_plugin_download_cancelled,
    on_plugin_download_failed,
    on_plugin_download_finished,
    on_plugin_download_progress,
    open_selected_release_page,
    refresh_updates_table,
    selected_item_key,
    selected_plugin_info,
    skip_selected_plugin_update,
    start_plugin_updates_flow,
)
from nulz.qt_ui.dialogs._update_dialog_ui import (
    UPDATE_DIALOG_MIN_WIDTH,
    UpdateDialogGeometryState,
    UpdateDialogWidgets,
    _format_bytes,
    _safe_emit,
    _SafeNotesBrowser,
    _UpdateWorkerSignals,
    action_button_tooltip,
    callable_accepts_second_arg,
    handle_update_dialog_show,
    install_button_label,
    record_update_dialog_move,
    record_update_dialog_resize,
    suspend_dialog_layout_resize,
    sync_update_dialog_geometry,
)
from nulz.settings import (
    default_update_channel,
    normalize_skipped_plugin_releases,
    normalize_skipped_version,
    normalize_update_channel,
)
from nulz.updater import (
    InstallSafetyState,
    LaunchInstallResult,
    ReleaseInfo,
    UpdateCancelledError,
    UpdateCheckResult,
    UpdateClient,
    UpdateError,
    VerifiedDownload,
    execute_prepared_update,
    is_allowed_web_host,
    prepare_verified_update,
    validate_https_url,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QCloseEvent, QMoveEvent, QResizeEvent, QShowEvent

__all__ = [
    "UpdateDialog",
    "_SafeNotesBrowser",
    "_UpdateWorkerSignals",
    "_format_bytes",
    "_safe_emit",
]


def _normalize_initial_plugin_updates(
    raw: Sequence[PluginUpdateInfo] | Mapping[str, PluginUpdateInfo] | None,
) -> dict[str, PluginUpdateInfo]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return {str(pid).strip().lower(): info for pid, info in raw.items()}
    return {info.plugin_id.strip().lower(): info for info in raw}


class UpdateDialog(QDialog):
    """Unified master-detail update dialog for application and external plugin updates."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        auto_check_updates: bool = True,
        update_channel: str | None = None,
        skipped_version: str = "",
        initial_result: UpdateCheckResult | None = None,
        auto_start_check: bool = True,
        client: UpdateClient | None = None,
        safety_provider: Callable[[], InstallSafetyState] | None = None,
        on_save_preferences: Callable[[bool, str, str], None] | None = None,
        on_confirm_quit: Callable[[], bool] | None = None,
        on_install_verified: (
            Callable[[VerifiedDownload, InstallSafetyState], LaunchInstallResult] | None
        ) = None,
        install_popen_fn: Callable[..., Any] | None = None,
        on_request_quit: Callable[[], None] | None = None,
        etag_cache: ReleaseETagCache | None = None,
        plugins_dir: Path | None = None,
        catalog_entries: Sequence[CatalogEntry] | None = None,
        catalog_refresher: Callable[..., Sequence[CatalogEntry]] | None = None,
        plugin_urlopen_fn: Callable[..., Any] | None = None,
        host_api_version: str = PLUGIN_API_VERSION,
        initial_plugin_updates: (
            Sequence[PluginUpdateInfo] | Mapping[str, PluginUpdateInfo] | None
        ) = None,
        skipped_plugin_releases: Mapping[str, str] | None = None,
        on_save_skipped_plugin_releases: Callable[[dict[str, str]], None] | None = None,
        on_apply_verified_plugin: (
            Callable[[VerifiedPluginPackage], tuple[bool, PluginInstallResult | None, str]] | None
        ) = None,
        on_plugin_updates_changed: Callable[..., None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Software Updates \u00b7 {PRODUCT_NAME}")
        self.setMinimumWidth(UPDATE_DIALOG_MIN_WIDTH)
        self._geom = UpdateDialogGeometryState()

        self._client = client if client is not None else UpdateClient()
        self._safety_provider = (
            safety_provider if safety_provider is not None else InstallSafetyState
        )
        self._on_save_preferences = on_save_preferences
        self._on_confirm_quit = on_confirm_quit
        self._on_install_verified = on_install_verified
        self._install_popen_fn = install_popen_fn
        self._on_request_quit = on_request_quit
        self._etag_cache = etag_cache

        self._init_app_state(
            auto_check_updates=auto_check_updates,
            update_channel=update_channel,
            skipped_version=skipped_version,
            initial_result=initial_result,
        )
        self._init_plugin_state(
            plugins_dir=plugins_dir,
            catalog_entries=catalog_entries,
            catalog_refresher=catalog_refresher,
            plugin_urlopen_fn=plugin_urlopen_fn,
            host_api_version=host_api_version,
            initial_plugin_updates=initial_plugin_updates,
            skipped_plugin_releases=skipped_plugin_releases,
            on_save_skipped_plugin_releases=on_save_skipped_plugin_releases,
            on_apply_verified_plugin=on_apply_verified_plugin,
            on_plugin_updates_changed=on_plugin_updates_changed,
        )
        self._connect_worker_signals()
        self._build_ui()

        # Poll safety blockers periodically while open so stopping a session unblocks install.
        self._safety_timer = QTimer(self)
        self._safety_timer.setInterval(500)
        self._safety_timer.timeout.connect(self._sync_ui_state)
        self._safety_timer.start()

        if self._plugin_updates:
            refresh_updates_table(self)
        if initial_result is not None:
            self._render_result(initial_result)
        elif auto_start_check:
            self.start_check()
        else:
            self._sync_ui_state()
            self._sync_dialog_size()

    def _init_plugin_state(  # noqa: PLR0913
        self,
        *,
        plugins_dir: Path | None,
        catalog_entries: Sequence[CatalogEntry] | None,
        catalog_refresher: Callable[..., Sequence[CatalogEntry]] | None,
        plugin_urlopen_fn: Callable[..., Any] | None,
        host_api_version: str,
        initial_plugin_updates: (
            Sequence[PluginUpdateInfo] | Mapping[str, PluginUpdateInfo] | None
        ),
        skipped_plugin_releases: Mapping[str, str] | None,
        on_save_skipped_plugin_releases: Callable[[dict[str, str]], None] | None,
        on_apply_verified_plugin: (
            Callable[[VerifiedPluginPackage], tuple[bool, PluginInstallResult | None, str]] | None
        ),
        on_plugin_updates_changed: Callable[..., None] | None,
    ) -> None:
        self._plugins_dir: Path | None = Path(plugins_dir).resolve() if plugins_dir else None
        self._catalog_entries: tuple[CatalogEntry, ...] = tuple(catalog_entries or ())
        self._catalog_refresher = catalog_refresher
        self._plugin_urlopen_fn = plugin_urlopen_fn
        self._host_api_version = host_api_version
        self._skipped_plugin_releases: dict[str, str] = normalize_skipped_plugin_releases(
            skipped_plugin_releases
        )
        self._on_save_skipped_plugin_releases = on_save_skipped_plugin_releases
        self._on_apply_verified_plugin = on_apply_verified_plugin
        self._on_plugin_updates_changed = on_plugin_updates_changed
        self._plugin_updates: dict[str, PluginUpdateInfo] = _normalize_initial_plugin_updates(
            initial_plugin_updates
        )
        self._plugin_updates_channel: str = self._channel if self._plugin_updates else ""
        self._plugin_rows: list[PluginUpdateInfo] = []
        self._table_rows: list[tuple[str, str]] = []
        self._verified_plugin_packages: dict[str, VerifiedPluginPackage] = {}
        self._plugin_downloading = False
        self._plugin_applying = False
        self._update_all_include_app = False
        self._plugin_update_queue: list[str] = []
        self._plugin_batch_total = 0
        self._plugin_batch_done = 0
        self._plugin_batch_applied: list[str] = []
        self._plugin_batch_deferred: list[str] = []
        self._plugin_batch_errors: list[str] = []

    def _init_app_state(
        self,
        *,
        auto_check_updates: bool,
        update_channel: str | None,
        skipped_version: str,
        initial_result: UpdateCheckResult | None,
    ) -> None:
        self._auto_check_updates = bool(auto_check_updates)
        fallback_channel = default_update_channel(self._client.current_version)
        self._channel = (
            fallback_channel
            if update_channel is None
            else normalize_update_channel(update_channel, default=fallback_channel)
        )
        self._skipped_version = normalize_skipped_version(skipped_version)
        self._result: UpdateCheckResult | None = initial_result
        self._app_check_error = ""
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

    def _connect_worker_signals(self) -> None:
        # Unparented QObject so Python refcounting keeps it alive until daemon workers exit.
        self._signals = _UpdateWorkerSignals()
        self._signals.check_finished.connect(self._on_check_finished)
        self._signals.check_failed.connect(self._on_check_failed)
        self._signals.plugin_check_finished.connect(self._on_plugin_check_finished)
        self._signals.download_progress.connect(self._on_download_progress)
        self._signals.download_finished.connect(self._on_download_finished)
        self._signals.download_failed.connect(self._on_download_failed)
        self._signals.download_cancelled.connect(self._on_download_cancelled)
        self._signals.plugin_download_progress.connect(self._on_plugin_download_progress)
        self._signals.plugin_download_finished.connect(self._on_plugin_download_finished)
        self._signals.plugin_download_failed.connect(self._on_plugin_download_failed)
        self._signals.plugin_download_cancelled.connect(self._on_plugin_download_cancelled)

    @property
    def current_result(self) -> UpdateCheckResult | None:
        return self._result

    @property
    def verified_download(self) -> VerifiedDownload | None:
        return self._verified_download

    @property
    def plugin_updates(self) -> dict[str, PluginUpdateInfo]:
        return dict(self._plugin_updates)

    @property
    def plugin_updates_channel(self) -> str:
        return self._plugin_updates_channel

    def _notify_plugin_updates_changed(self) -> None:
        cb = self._on_plugin_updates_changed
        if cb is None:
            return
        updates = dict(self._plugin_updates)
        if callable_accepts_second_arg(cb, kw_name="channel"):
            cb(updates, self._plugin_updates_channel)
        else:
            cb(updates)

    def _build_ui(self) -> None:
        ui = UpdateDialogWidgets(
            self,
            current_version=self._client.current_version,
            channel=self._channel,
            auto_check_updates=self._auto_check_updates,
        )
        self.version_label = ui.version_label
        self.channel_combo = ui.channel_combo
        self.auto_check_box = ui.auto_check_box
        self.status_label = ui.status_label
        self.safety_banner = ui.safety_banner
        self.updates_section = ui.updates_section
        self.updates_table = ui.updates_table
        self.details_bar = ui.details_bar
        self.details_header_label = ui.details_header_label
        self.notes_browser = ui.notes_browser
        self.asset_label = ui.asset_label
        self.progress_bar = ui.progress_bar
        self.progress_detail = ui.progress_detail
        self.check_btn = ui.check_btn
        self.open_page_btn = ui.open_page_btn
        self.skip_btn = ui.skip_btn
        self.later_btn = ui.later_btn
        self.cancel_dl_btn = ui.cancel_dl_btn
        self.action_btn = ui.action_btn
        self.update_all_btn = ui.update_all_btn

        self.channel_combo.currentIndexChanged.connect(self._on_channel_changed)
        self.auto_check_box.toggled.connect(self._on_auto_check_toggled)
        self.updates_table.itemSelectionChanged.connect(self._sync_ui_state)
        self.notes_browser.anchorClicked.connect(self._on_anchor_clicked)
        self.check_btn.clicked.connect(self.start_check)
        self.open_page_btn.clicked.connect(self._open_release_page)
        self.skip_btn.clicked.connect(self._on_skip_selected)
        self.later_btn.clicked.connect(self.reject)
        self.cancel_dl_btn.clicked.connect(self.cancel_active_operation)
        self.action_btn.clicked.connect(self._on_primary_action)
        self.update_all_btn.clicked.connect(self._on_update_all)
        attach_update_ui_ids(self)

    def _is_busy_mutating(self) -> bool:
        return (
            self._downloading
            or self._installing
            or self._plugin_downloading
            or self._plugin_applying
        )

    def _persist_preferences(self) -> None:
        self.preferences_modified = True
        if self._on_save_preferences is not None:
            self._on_save_preferences(
                self._auto_check_updates,
                self._channel,
                self._skipped_version,
            )

    def _on_auto_check_toggled(self, checked: bool) -> None:  # noqa: FBT001
        self._auto_check_updates = bool(checked)
        self._persist_preferences()

    def _on_channel_changed(self) -> None:
        if self._is_busy_mutating():
            prev_idx = self.channel_combo.findData(self._channel)
            with QSignalBlocker(self.channel_combo):
                self.channel_combo.setCurrentIndex(max(0, prev_idx))
            return
        new_ch = normalize_update_channel(self.channel_combo.currentData())
        if new_ch == self._channel:
            return
        self._channel = new_ch
        self._result = None
        self._app_check_error = ""
        self._verified_download = None
        self._plugin_updates = {}
        self._plugin_updates_channel = ""
        self._verified_plugin_packages.clear()
        self._update_all_include_app = False
        self._auto_install_on_finish = False
        with suspend_dialog_layout_resize(self):
            refresh_updates_table(self)
            self.notes_browser.clear()
            self.notes_browser.hide()
            self.details_bar.hide()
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
        open_selected_release_page(self)

    def cancel_active_operation(self) -> None:
        self._cancel_event.set()
        self._auto_install_on_finish = False
        self._update_all_include_app = False
        self._plugin_update_queue = []
        if self._downloading or self._plugin_downloading:
            self.progress_detail.setText("Cancelling download...")
            self.cancel_dl_btn.setEnabled(False)

    def _run_plugin_check_in_worker(
        self,
        *,
        seq: int,
        channel: str,
        cancel_ev: threading.Event,
    ) -> None:
        plugins_dir = self._plugins_dir
        if plugins_dir is None or cancel_ev.is_set():
            return
        if not has_installed_external_plugins(plugins_dir):
            _safe_emit(self._signals.plugin_check_finished, seq, channel, [], "")
            return
        entries = self._catalog_entries
        if self._catalog_refresher is not None:
            with contextlib.suppress(Exception):
                include_pre = channel == "prerelease"
                refreshed = (
                    tuple(self._catalog_refresher(cancel_ev, include_pre))
                    if callable_accepts_second_arg(self._catalog_refresher)
                    else tuple(self._catalog_refresher(cancel_ev))
                )
                if refreshed:
                    entries = refreshed
                    self._catalog_entries = refreshed
        try:
            infos = check_plugin_updates(
                plugins_dir,
                entries,
                urlopen_fn=self._plugin_urlopen_fn,
                include_prereleases=(channel == "prerelease"),
                host_api_version=self._host_api_version,
                cancel_event=cancel_ev,
                etag_cache=self._etag_cache,
                skipped_releases=dict(self._skipped_plugin_releases),
            )
        except PluginCatalogCancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            if not cancel_ev.is_set():
                _safe_emit(self._signals.plugin_check_finished, seq, channel, [], str(exc))
            return
        if not cancel_ev.is_set():
            _safe_emit(self._signals.plugin_check_finished, seq, channel, infos, "")

    def start_check(self) -> None:
        if self._is_busy_mutating():
            return
        self._cancel_event.set()
        self._op_seq += 1
        seq = self._op_seq
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        self._checking = True
        self._result = None
        self._app_check_error = ""
        self._verified_download = None
        self._verified_plugin_packages.clear()
        self._update_all_include_app = False
        self._auto_install_on_finish = False
        with suspend_dialog_layout_resize(self):
            self.notes_browser.clear()
            self.notes_browser.hide()
            self.details_bar.hide()
            self.asset_label.hide()
            self.status_label.setText("Checking for updates...")
            self.progress_detail.hide()
            self.progress_bar.setRange(0, 0)
            self.progress_bar.show()
            self._sync_ui_state()
            self._sync_dialog_size()

        channel = self._channel
        skipped = self._skipped_version
        etag_cache = self._etag_cache
        signals = self._signals

        def _worker() -> None:
            app_res: UpdateCheckResult | None = None
            app_err = ""
            try:
                if etag_cache is not None:
                    app_res = self._client.check_for_updates(
                        channel=channel,
                        skipped_version=skipped,
                        cancel_event=cancel_ev,
                        etag_cache=etag_cache,
                    )
                else:
                    app_res = self._client.check_for_updates(
                        channel=channel,
                        skipped_version=skipped,
                        cancel_event=cancel_ev,
                    )
            except UpdateCancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                app_err = str(exc)

            self._run_plugin_check_in_worker(seq=seq, channel=channel, cancel_ev=cancel_ev)
            if cancel_ev.is_set():
                return
            if app_err:
                _safe_emit(signals.check_failed, seq, app_err)
            else:
                _safe_emit(signals.check_finished, seq, app_res)

        threading.Thread(target=_worker, name="nulz-update-check", daemon=True).start()

    def _refresh_table_and_sync(self) -> None:
        with suspend_dialog_layout_resize(self):
            refresh_updates_table(self)
            self._sync_ui_state()
            self._sync_dialog_size()

    def _on_plugin_check_finished(
        self,
        seq: int,
        checked_channel: str,
        infos_obj: object,
        err_text: str,
    ) -> None:
        if self._closed or seq != self._op_seq:
            return
        norm_channel = normalize_update_channel(checked_channel)
        if err_text:
            with suspend_dialog_layout_resize(self):
                if self._plugin_updates_channel and self._plugin_updates_channel != norm_channel:
                    self._plugin_updates = {}
                    self._plugin_updates_channel = ""
                    refresh_updates_table(self)
                    self._sync_ui_state()
                self.progress_detail.setText(f"Plugin update check error: {err_text}")
                self.progress_detail.show()
                self._sync_dialog_size()
            return
        infos = [
            x
            for x in (infos_obj if isinstance(infos_obj, list) else [])
            if isinstance(x, PluginUpdateInfo)
        ]
        self._plugin_updates = {info.plugin_id.strip().lower(): info for info in infos}
        self._plugin_updates_channel = norm_channel
        self._notify_plugin_updates_changed()
        self._refresh_table_and_sync()

    def _on_check_finished(self, seq: int, result: object) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._checking = False
        with suspend_dialog_layout_resize(self):
            self.progress_bar.hide()
            self.progress_bar.setRange(0, 100)
            if isinstance(result, UpdateCheckResult):
                dashboard_analytics.track(
                    "update_check_completed",
                    {
                        "trigger": "manual",
                        "channel": result.channel,
                        "app_update_available": bool(result.should_notify),
                        "plugin_updates_count": sum(
                            1 for info in self._plugin_updates.values() if info.should_notify
                        ),
                    },
                )
                self._render_result(result)
            else:
                self._refresh_table_and_sync()

    def _on_check_failed(self, seq: int, error_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._checking = False
        self._app_check_error = error_text
        with suspend_dialog_layout_resize(self):
            self.progress_bar.hide()
            self.progress_bar.setRange(0, 100)
            self._refresh_table_and_sync()

    def _sync_dialog_size(self, *, recenter: bool = False) -> None:
        sync_update_dialog_geometry(self, recenter=recenter)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        handle_update_dialog_show(self)

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        record_update_dialog_move(self, event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        record_update_dialog_resize(self, event)

    def _render_result(self, result: UpdateCheckResult) -> None:
        render_app_update_result(self, result)

    def _on_skip_version(self) -> None:
        if self._checking or self._is_busy_mutating():
            return
        rel = self._result.latest if self._result is not None else None
        if rel is None:
            return
        self._skipped_version = normalize_skipped_version(rel.version)
        dashboard_analytics.track(
            "app_update_action",
            {"action": "skip", "target_version": self._skipped_version, "outcome": "ok"},
        )
        if self._result is not None:
            self._result = dataclasses.replace(self._result, skipped=True)
        self._persist_preferences()
        has_other_updates = any(
            u.status == "update_available" and not u.skipped for u in self._plugin_updates.values()
        )
        if has_other_updates:
            refresh_updates_table(self, select_key=APP_ROW_KEY)
            self._sync_ui_state()
            return
        self.reject()

    def _on_skip_selected(self) -> None:
        kind, _item_id = selected_item_key(self)
        if kind == "plugin":
            skip_selected_plugin_update(self)
        else:
            self._on_skip_version()

    def _on_primary_action(self) -> None:
        kind, _item_id = selected_item_key(self)
        if kind == "plugin":
            info = selected_plugin_info(self)
            if info is not None and info.status == "update_available":
                self.start_plugin_updates([info.plugin_id])
            return
        if self._verified_download is not None:
            self._launch_verified_download()
        else:
            self.start_download(auto_install=True)

    def _on_update_all(self) -> None:
        if self._checking or self._is_busy_mutating():
            return
        plugin_ids, include_app = pending_update_all_targets(self)
        if plugin_ids:
            self.start_plugin_updates(plugin_ids, continue_with_app=include_app)
            return
        if include_app:
            if self._verified_download is not None:
                self._launch_verified_download()
            else:
                self.start_download(auto_install=True)

    def start_plugin_updates(
        self,
        plugin_ids: Sequence[str],
        *,
        continue_with_app: bool = False,
    ) -> bool:
        """Download, verify, and apply one or more installed plugin updates sequentially."""
        return start_plugin_updates_flow(
            self,
            plugin_ids,
            continue_with_app=continue_with_app,
        )

    def _on_plugin_download_progress(
        self, seq: int, pid: str, stage: str, done: object, total: object
    ) -> None:
        on_plugin_download_progress(self, seq, pid, stage, (done, total))

    def _on_plugin_download_finished(self, seq: int, pid: str, verified_obj: object) -> None:
        on_plugin_download_finished(self, seq, pid, verified_obj)

    def _on_plugin_download_failed(self, seq: int, pid: str, error_text: str) -> None:
        on_plugin_download_failed(self, seq, pid, error_text)

    def _on_plugin_download_cancelled(self, seq: int) -> None:
        on_plugin_download_cancelled(self, seq)

    def start_download(self, *, auto_install: bool = True) -> None:
        start_app_download_flow(self, auto_install=auto_install)

    def _on_download_progress(self, seq: int, done: object, total: object) -> None:
        on_app_download_progress(self, seq, done, total)

    def _on_download_finished(self, seq: int, verified: object) -> None:
        on_app_download_finished(self, seq, verified)

    def _on_download_failed(self, seq: int, error_text: str) -> None:
        on_app_download_failed(self, seq, error_text)

    def _on_download_cancelled(self, seq: int) -> None:
        on_app_download_cancelled(self, seq)

    def _launch_verified_download(self) -> None:
        launch_verified_app_download(
            self,
            prepare_fn=prepare_verified_update,
            execute_fn=execute_prepared_update,
        )

    def _install_button_label(self) -> str:
        return install_button_label(
            self._verified_download,
            is_packaged=self._client.is_packaged,
        )

    def _action_button_tooltip(
        self,
        release: ReleaseInfo | None,
        blockers: tuple[str, ...],
    ) -> str:
        return action_button_tooltip(
            installing=self._installing,
            verified_download=self._verified_download,
            release=release,
            blockers=blockers,
            is_packaged=self._client.is_packaged,
        )

    def _sync_ui_state(self) -> None:
        sync_update_dialog_ui_state(self)

    def _cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_event.set()
        self._safety_timer.stop()
        for sig in (
            self._signals.check_finished,
            self._signals.check_failed,
            self._signals.plugin_check_finished,
            self._signals.download_progress,
            self._signals.download_finished,
            self._signals.download_failed,
            self._signals.download_cancelled,
            self._signals.plugin_download_progress,
            self._signals.plugin_download_finished,
            self._signals.plugin_download_failed,
            self._signals.plugin_download_cancelled,
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect()

    def reject(self) -> None:
        if self._downloading or self._plugin_downloading:
            self.cancel_active_operation()
            return
        if self._installing or self._plugin_applying:
            return
        self._cleanup()
        super().reject()

    def accept(self) -> None:
        self._cleanup()
        super().accept()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._downloading or self._plugin_downloading:
            self.cancel_active_operation()
            event.ignore()
            return
        if self._installing or self._plugin_applying:
            event.ignore()
            return
        self._cleanup()
        super().closeEvent(event)
