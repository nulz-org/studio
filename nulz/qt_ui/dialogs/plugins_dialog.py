"""Plugin Manager UI dialog: built-in/external lifecycle, catalog installs, and updates."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.plugins.api import validate_plugin_id
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginInstallResult,
    PluginUpdateInfo,
    ReleaseETagCache,
    VerifiedPluginPackage,
    apply_verified_plugin,
    check_plugin_updates,
    download_and_verify_plugin,
    load_bundled_catalog,
    resolve_installed_plugin_entry,
)
from nulz.plugins.sdk import uninstall_plugin_package
from nulz.qt_ui.dialogs._plugins_dialog_async import (
    advance_update_queue,
    apply_verified_package_transactional,
    finish_update_queue,
    on_catalog_download_finished,
    on_plugin_update_downloaded,
    on_update_check_finished,
    on_worker_progress,
    start_background_catalog_refresh,
    start_catalog_install_flow,
    start_check_updates_flow,
    start_update_plugins_flow,
)
from nulz.qt_ui.dialogs._plugins_dialog_local import (
    browse_install_dir,
    browse_install_zip,
    install_from_path_flow,
    refresh_dialog_tables,
    sync_catalog_details,
    sync_selection_details,
)
from nulz.qt_ui.dialogs._plugins_dialog_ui import (
    _CORE_PROTECTED_PLUGIN_ID,
    _CatalogWorkerSignals,
    build_catalog_tab,
    build_installed_tab,
)
from nulz.qt_ui.ui_ids import set_ui_id, set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QPlainTextEdit, QTableWidget

    from nulz.plugins.host import PluginHost, PluginRecord
    from nulz.qt_ui.services import DialogService

__all__ = ["PluginManagerDialog"]


class PluginManagerDialog(QDialog):
    """Manage built-in and external workbench plugins, catalog installs, and plugin updates."""

    table: QTableWidget
    details_box: QPlainTextEdit
    toggle_btn: QPushButton
    check_updates_btn: QPushButton
    update_selected_btn: QPushButton
    update_all_btn: QPushButton
    open_updates_btn: QPushButton
    install_zip_btn: QPushButton
    install_dir_btn: QPushButton
    remove_btn: QPushButton
    catalog_hint_label: QLabel
    catalog_table: QTableWidget
    catalog_details_box: QPlainTextEdit
    install_catalog_btn: QPushButton
    cancel_btn: QPushButton

    def __init__(  # noqa: PLR0913
        self,
        plugin_host: PluginHost,
        *,
        plugins_dir: Path,
        plugin_dirs: Sequence[Path] = (),
        disabled_plugins: Sequence[str] = (),
        enabled_plugins: Sequence[str] = (),
        cli_disabled_plugins: Sequence[str] = (),
        on_disabled_changed: Callable[[tuple[str, ...]], None] | None = None,
        on_toggle_state_changed: Callable[[tuple[str, ...], tuple[str, ...]], None] | None = None,
        on_reload_plugins: Callable[..., None] | None = None,
        on_apply_verified_plugin: (
            Callable[..., tuple[bool, PluginInstallResult | None, str]] | None
        ) = None,
        on_open_software_updates: Callable[[], object] | None = None,
        on_update_info_changed: Callable[[dict[str, PluginUpdateInfo]], None] | None = None,
        on_refresh_catalog: Callable[[threading.Event], Sequence[CatalogEntry]] | None = None,
        initial_update_info: Mapping[str, PluginUpdateInfo] | None = None,
        etag_cache: ReleaseETagCache | None = None,
        safety_check: Callable[..., Sequence[str] | str | bool | None] | None = None,
        catalog_entries: Sequence[CatalogEntry] | None = None,
        urlopen_fn: Callable[..., Any] | None = None,
        include_prereleases: bool = False,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        dialogs: DialogService | None = None,
        initial_tab: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self._host = plugin_host
        self._plugins_dir = Path(plugins_dir).resolve()
        self._plugin_dirs = tuple(Path(p).resolve() for p in plugin_dirs)
        self._include_prereleases = bool(include_prereleases)
        self._disabled: set[str] = {
            str(pid).strip().lower()
            for pid in disabled_plugins
            if str(pid).strip() and str(pid).strip().lower() != _CORE_PROTECTED_PLUGIN_ID
        }
        self._enabled: set[str] = {
            str(pid).strip().lower()
            for pid in enabled_plugins
            if str(pid).strip() and str(pid).strip().lower() not in self._disabled
        }
        self._cli_disabled: frozenset[str] = frozenset(
            str(pid).strip().lower()
            for pid in cli_disabled_plugins
            if str(pid).strip() and str(pid).strip().lower() != _CORE_PROTECTED_PLUGIN_ID
        )
        self._on_disabled_changed = on_disabled_changed
        self._on_toggle_state_changed = on_toggle_state_changed
        self._on_reload_plugins = on_reload_plugins
        self._on_apply_verified_plugin = on_apply_verified_plugin
        self._on_open_software_updates_cb = on_open_software_updates
        self._on_update_info_changed = on_update_info_changed
        self._on_refresh_catalog = on_refresh_catalog
        self._etag_cache = etag_cache
        self._safety_check = safety_check
        self._urlopen_fn = urlopen_fn
        self._get_dir = get_dir
        self._remember_dir = remember_dir
        self._init_runtime_state(catalog_entries, initial_update_info)
        self._connect_worker_signals()

        self.setWindowTitle("Plugin Manager")
        self.setMinimumSize(860, 580)
        set_ui_id(self, "dialog.plugins")
        self._build_ui()
        self.refresh()
        self._select_initial_tab(initial_tab)
        if self._on_refresh_catalog is not None:
            start_background_catalog_refresh(self)

    def _select_initial_tab(self, initial_tab: str | None) -> None:
        tab = (initial_tab or "").strip().lower()
        if tab == "catalog":
            self.tabs.setCurrentIndex(1)
            return
        if tab == "installed":
            self.tabs.setCurrentIndex(0)
            return
        has_external = any(
            not ((rec.manifest is not None and rec.manifest.builtin) or rec.source == "builtin")
            for rec in self._records
        )
        if not has_external and self._available_entries:
            self.tabs.setCurrentIndex(1)

    def _init_runtime_state(
        self,
        catalog_entries: Sequence[CatalogEntry] | None,
        initial_update_info: Mapping[str, PluginUpdateInfo] | None,
    ) -> None:
        self._records: list[PluginRecord] = []
        self._catalog: tuple[CatalogEntry, ...] = (
            tuple(catalog_entries) if catalog_entries is not None else self._load_catalog_safe()
        )
        self._available_entries: list[CatalogEntry] = []
        self._update_info_by_id: dict[str, PluginUpdateInfo] = {
            str(pid).strip().lower(): info
            for pid, info in (initial_update_info or {}).items()
            if isinstance(info, PluginUpdateInfo)
        }
        self._busy = False
        self._applying = False
        self._closed = False
        self._op_seq = 0
        self._cancel_event = threading.Event()
        self._catalog_refresh_cancel = threading.Event()
        self._catalog_refresh_seq = 0
        self._update_queue: list[str] = []
        self._update_results: list[PluginInstallResult] = []
        self._update_errors: list[str] = []

    def _connect_worker_signals(self) -> None:
        queued = Qt.ConnectionType.QueuedConnection
        self._signals = _CatalogWorkerSignals()
        self._signals.progress.connect(self._on_worker_progress, queued)
        self._signals.install_downloaded.connect(self._on_catalog_download_finished, queued)
        self._signals.install_cancelled.connect(self._on_async_cancelled, queued)
        self._signals.update_check_finished.connect(self._on_update_check_finished, queued)
        self._signals.update_check_cancelled.connect(self._on_async_cancelled, queued)
        self._signals.update_downloaded.connect(self._on_plugin_update_downloaded, queued)
        self._signals.update_cancelled.connect(self._on_plugin_update_cancelled, queued)
        self._signals.catalog_refreshed.connect(self._on_catalog_refreshed, queued)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, 1)
        self.tabs.addTab(build_installed_tab(self), "Installed")
        self.tabs.addTab(build_catalog_tab(self), "Catalog")

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        footer = QHBoxLayout()
        self.cancel_btn = QPushButton("Cancel", self)
        self.cancel_btn.clicked.connect(self.cancel_active_operation)
        self.cancel_btn.hide()
        footer.addWidget(self.cancel_btn)
        footer.addStretch(1)

        self.close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.close_box.rejected.connect(self.accept)
        footer.addWidget(self.close_box)
        root.addLayout(footer)
        set_ui_ids(
            (
                (self.tabs, "dialog.plugins.tabs"),
                (self.progress_bar, "dialog.plugins.progress"),
                (self.status_label, "dialog.plugins.status"),
                (self.cancel_btn, "dialog.plugins.cancel_btn"),
                (self.close_box, "dialog.plugins.close_box"),
            )
        )

    def _on_catalog_refreshed(self, seq: int, entries_obj: object) -> None:
        if self._closed or seq != self._catalog_refresh_seq:
            return
        if isinstance(entries_obj, tuple) and entries_obj:
            self._catalog = tuple(e for e in entries_obj if isinstance(e, CatalogEntry))
            self.refresh()

    def cancel_active_operation(self) -> None:
        self._cancel_event.set()
        self._update_queue = []
        if self._busy and not self._applying:
            self.status_label.setText("Cancelling operation...")
            self.cancel_btn.setEnabled(False)

    def _cancel_all_on_close(self) -> None:
        self._closed = True
        self._op_seq += 1
        self._cancel_event.set()
        self._catalog_refresh_cancel.set()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._applying:
            event.ignore()
            return
        self._cancel_all_on_close()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        if self._applying:
            return
        self._cancel_all_on_close()
        super().done(result)

    @staticmethod
    def _load_catalog_safe() -> tuple[CatalogEntry, ...]:
        try:
            return load_bundled_catalog()
        except Exception:  # noqa: BLE001
            return ()

    @property
    def disabled_plugins(self) -> tuple[str, ...]:
        return tuple(sorted(self._disabled))

    @property
    def enabled_plugins(self) -> tuple[str, ...]:
        return tuple(sorted(self._enabled))

    def _effective_disabled(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.disabled_plugins, *sorted(self._cli_disabled))))

    def _persist_toggle_state(self) -> None:
        disabled_tuple = self.disabled_plugins
        enabled_tuple = self.enabled_plugins
        if self._on_toggle_state_changed is not None:
            self._on_toggle_state_changed(disabled_tuple, enabled_tuple)
        elif self._on_disabled_changed is not None:
            self._on_disabled_changed(disabled_tuple)

    def _notify_update_info_changed(self) -> None:
        if self._on_update_info_changed is not None:
            self._on_update_info_changed(dict(self._update_info_by_id))

    def _invoke_reload_callback(self) -> None:
        disabled_tuple = self.disabled_plugins
        enabled_tuple = self.enabled_plugins
        cb = self._on_reload_plugins
        if cb is None:
            all_dirs = tuple(dict.fromkeys((self._plugins_dir, *self._plugin_dirs)))
            self._host.load_core(
                include_entry_points=True,
                plugin_dirs=all_dirs,
                disabled_ids=self._effective_disabled(),
                enabled_ids=enabled_tuple,
            )
            return
        accepts_enabled = False
        try:
            sig = inspect.signature(cb)
            params = list(sig.parameters.values())
            positional = [
                p
                for p in params
                if p.kind
                in {
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                }
            ]
            has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            accepts_enabled = has_varargs or len(positional) >= 2 or "enabled_ids" in sig.parameters
        except (TypeError, ValueError):
            accepts_enabled = False
        if accepts_enabled:
            cb(disabled_tuple, enabled_tuple)
        else:
            cb(disabled_tuple)

    def _is_managed_external(self, rec: PluginRecord | None) -> bool:
        if rec is None or not rec.source_path:
            return False
        if rec.manifest is not None and rec.manifest.builtin:
            return False
        raw = Path(rec.source_path)
        if not raw.name or raw.name in {".", ".."}:
            return False
        return raw.parent.resolve() == self._plugins_dir

    def selected_record(self) -> PluginRecord | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._records):
            return self._records[row]
        return None

    def selected_catalog_entry(self) -> CatalogEntry | None:
        row = self.catalog_table.currentRow()
        if 0 <= row < len(self._available_entries):
            return self._available_entries[row]
        return None

    def _set_busy(self, *, busy: bool, message: str = "", cancellable: bool = True) -> None:
        self._busy = bool(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.show()
            self.cancel_btn.setVisible(cancellable and not self._applying)
            self.cancel_btn.setEnabled(cancellable and not self._applying)
            if message:
                self.status_label.setText(message)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.hide()
            self.cancel_btn.hide()
        self._sync_selection_details()
        self._sync_catalog_details()

    def _sync_global_action_buttons(self) -> None:
        has_external = any(self._is_managed_external(r) for r in self._records)
        updatable_count = sum(
            1 for info in self._update_info_by_id.values() if info.status == "update_available"
        )
        self.check_updates_btn.setEnabled((not self._busy) and has_external)
        self.update_all_btn.setEnabled((not self._busy) and updatable_count > 0)
        self.update_all_btn.setText(
            f"Update All ({updatable_count})" if updatable_count > 0 else "Update All"
        )
        self.open_updates_btn.setEnabled(not self._busy)
        self.install_zip_btn.setEnabled(not self._busy)
        self.install_dir_btn.setEnabled(not self._busy)

    def refresh(self, *, select_id: str | None = None) -> None:
        refresh_dialog_tables(self, select_id=select_id)

    def _sync_selection_details(self) -> None:
        sync_selection_details(self)

    def _sync_catalog_details(self) -> None:
        sync_catalog_details(self)

    def _reload_host(self) -> None:
        self._invoke_reload_callback()

    def _on_open_software_updates(self) -> None:
        if self._busy or self._on_open_software_updates_cb is None:
            return
        cb = self._on_open_software_updates_cb
        self.accept()
        cb()

    def _apply_verified_package_transactional(
        self,
        verified: VerifiedPluginPackage,
        *,
        overwrite: bool,
        enable_on_fresh: bool,
    ) -> tuple[bool, PluginInstallResult | None, str]:
        return apply_verified_package_transactional(
            self,
            verified,
            overwrite=overwrite,
            enable_on_fresh=enable_on_fresh,
            apply_fn=apply_verified_plugin,
        )

    def _finalize_enable_plugin(
        self,
        pid: str,
        rec: PluginRecord | None,
        *,
        was_disabled: bool,
        was_enabled: bool,
        restart_note: str,
    ) -> bool:
        if rec is not None and rec.state == "loaded":
            self._persist_toggle_state()
            if rec.ui_error:
                self.status_label.setText(
                    f"Enabled plugin {pid!r}, but UI failed: {rec.ui_error}{restart_note}"
                )
            else:
                self.status_label.setText(f"Enabled plugin {pid!r}.{restart_note}")
            self.refresh(select_id=pid)
            return True
        if was_disabled:
            self._disabled.add(pid)
        if not was_enabled:
            self._enabled.discard(pid)
        self._persist_toggle_state()
        detail = (rec.error or rec.ui_error or rec.state) if rec is not None else "not found"
        self.status_label.setText(f"Failed to enable plugin {pid!r}: {detail}")
        self.refresh(select_id=pid)
        return False

    def _reload_after_toggle(
        self,
        pid: str,
        *,
        enabled: bool,
        was_disabled: bool,
        was_enabled: bool,
    ) -> bool:
        try:
            if self._on_reload_plugins is not None:
                self._invoke_reload_callback()
            elif enabled:
                self._reload_host()
        except Exception as exc:  # noqa: BLE001
            if enabled:
                if was_disabled:
                    self._disabled.add(pid)
                if not was_enabled:
                    self._enabled.discard(pid)
                self._persist_toggle_state()
                self.status_label.setText(f"Failed to enable plugin {pid!r}: {exc}")
            else:
                self.status_label.setText(f"Disabled plugin {pid!r}, but live reload failed: {exc}")
            self.refresh(select_id=pid)
            return False
        return True

    @staticmethod
    def _validate_toggle_plugin_id(plugin_id: str) -> str | None:
        pid = plugin_id.strip().lower()
        if not pid or pid == _CORE_PROTECTED_PLUGIN_ID:
            return None
        try:
            return validate_plugin_id(pid)
        except ValueError:
            return None

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> bool:  # noqa: FBT001
        """Enable or disable ``plugin_id``, persist preference, and apply live to ``PluginHost``."""
        pid = self._validate_toggle_plugin_id(plugin_id)
        if pid is None:
            return False
        if enabled and pid in self._cli_disabled:
            self.status_label.setText(
                f"Plugin {pid!r} is disabled via CLI (--disable-plugin) for this session."
            )
            self.refresh(select_id=pid)
            return False
        action = "enable" if enabled else "disable"
        blocker = self._evaluate_safety_blockers(plugin_id=pid, action=action)
        if blocker:
            self.status_label.setText(f"Cannot {action} plugin {pid!r}: {blocker}.")
            self.refresh(select_id=pid)
            return False
        prev_rec = self._host.status(pid)
        was_disabled = pid in self._disabled
        was_enabled = pid in self._enabled
        if enabled:
            self._disabled.discard(pid)
            self._enabled.add(pid)
        else:
            self._enabled.discard(pid)
            self._disabled.add(pid)
            self._host.unload_plugin(pid)
            self._persist_toggle_state()
        if not self._reload_after_toggle(
            pid,
            enabled=enabled,
            was_disabled=was_disabled,
            was_enabled=was_enabled,
        ):
            return False
        rec = self._host.status(pid)
        eff_manifest = (
            rec.manifest
            if (rec is not None and rec.manifest is not None)
            else (prev_rec.manifest if prev_rec is not None else None)
        )
        restart_note = (
            " Restart recommended to apply full profile change."
            if bool(getattr(eff_manifest, "requires_restart_on_toggle", False))
            else ""
        )
        if enabled:
            return self._finalize_enable_plugin(
                pid,
                rec,
                was_disabled=was_disabled,
                was_enabled=was_enabled,
                restart_note=restart_note,
            )
        self.status_label.setText(f"Disabled plugin {pid!r}.{restart_note}")
        self.refresh(select_id=pid)
        return True

    def _on_toggle_selected(self) -> None:
        if self._busy:
            return
        rec = self.selected_record()
        if rec is None:
            return
        target_enabled = rec.state == "disabled"
        action = "enable" if target_enabled else "disable"
        blocker = self._evaluate_safety_blockers(plugin_id=rec.plugin_id, action=action)
        if blocker:
            msg = f"Cannot {action} plugin {rec.plugin_id!r}: {blocker}."
            self.status_label.setText(msg)
            self.refresh(select_id=rec.plugin_id)
            QMessageBox.warning(self, "Plugin Toggle Blocked", msg)
            return
        self.set_plugin_enabled(rec.plugin_id, enabled=target_enabled)

    # ------------------------------------------------------------------
    # Catalog 1-click install & background updater (two-phase + cancel)
    # ------------------------------------------------------------------

    def _on_worker_progress(self, seq: int, stage: str, done: int, total: int) -> None:
        on_worker_progress(self, seq, stage, done, total)

    def _on_async_cancelled(self, seq: int) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(busy=False)
        self.status_label.setText("Operation cancelled.")
        self.refresh()

    def _on_install_from_catalog(self) -> None:
        if self._busy:
            return
        entry = self.selected_catalog_entry()
        if entry is None:
            return
        self.start_catalog_install(entry)

    def start_catalog_install(self, entry: CatalogEntry) -> bool:
        """Phase A download + Phase B transactional install and reload of a catalog plugin."""
        return start_catalog_install_flow(
            self,
            entry,
            download_fn=download_and_verify_plugin,
            warn_fn=QMessageBox.warning,
        )

    def _on_catalog_download_finished(self, seq: int, verified_obj: object, err_text: str) -> None:
        on_catalog_download_finished(self, seq, verified_obj, err_text, warn_fn=QMessageBox.warning)

    def _on_check_updates(self) -> None:
        if self._busy:
            return
        self.start_check_updates()

    def start_check_updates(self) -> bool:
        """Query GitHub Releases in a background thread for installed external plugin updates."""
        return start_check_updates_flow(self, check_fn=check_plugin_updates)

    def _on_update_check_finished(self, seq: int, infos_obj: object, err_text: str) -> None:
        on_update_check_finished(self, seq, infos_obj, err_text)

    def _evaluate_safety_blockers(
        self,
        *,
        plugin_id: str | None = None,
        action: str = "",
    ) -> str:
        cb = self._safety_check
        if cb is None:
            return ""
        kwargs: dict[str, object] = {}
        try:
            sig = inspect.signature(cb)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_varkw or "plugin_id" in params:
                kwargs["plugin_id"] = plugin_id
            if has_varkw or "action" in params:
                kwargs["action"] = action
        except (TypeError, ValueError):
            kwargs = {}
        outcome = cb(**kwargs) if kwargs else cb()
        if outcome is False:
            return "blocked by active session safety check"
        if isinstance(outcome, str) and outcome.strip():
            return outcome.strip()
        if isinstance(outcome, Sequence) and not isinstance(outcome, (str, bytes)):
            reasons = [str(r).strip() for r in outcome if str(r).strip()]
            return "; ".join(reasons)
        return ""

    def _on_update_selected(self) -> None:
        if self._busy:
            return
        rec = self.selected_record()
        if rec is None:
            return
        self.start_update_plugins([rec.plugin_id])

    def _on_update_all(self) -> None:
        if self._busy:
            return
        pids = [
            info.plugin_id
            for info in self._update_info_by_id.values()
            if info.status == "update_available"
        ]
        if pids:
            self.start_update_plugins(pids)

    def start_update_plugins(self, plugin_ids: Sequence[str]) -> bool:
        """Upgrade installed plugins sequentially via Phase A download + Phase B GUI apply."""
        return start_update_plugins_flow(self, plugin_ids, warn_fn=QMessageBox.warning)

    def _advance_update_queue(self) -> None:
        advance_update_queue(
            self,
            resolve_fn=resolve_installed_plugin_entry,
            download_fn=download_and_verify_plugin,
        )

    def _on_plugin_update_downloaded(
        self, seq: int, pid: str, verified_obj: object, err_text: str
    ) -> None:
        on_plugin_update_downloaded(self, seq, pid, verified_obj, err_text)

    def _on_plugin_update_cancelled(self, seq: int) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._finish_update_queue(cancelled=True)

    def _finish_update_queue(self, *, cancelled: bool) -> None:
        finish_update_queue(self, cancelled=cancelled, warn_fn=QMessageBox.warning)

    # ------------------------------------------------------------------
    # Local file / folder install and uninstall
    # ------------------------------------------------------------------

    def install_from_path(self, source: Path | str, *, overwrite: bool = False) -> tuple[bool, str]:
        """Validate, install, and load a ``.zip`` or directory plugin into ``self._plugins_dir``."""
        return install_from_path_flow(self, source, overwrite=overwrite)

    def _on_install_zip(self) -> None:
        browse_install_zip(self)

    def _on_install_dir(self) -> None:
        browse_install_dir(self)

    def remove_plugin(self, plugin_id: str) -> bool:
        """Unload and delete an external plugin installed inside ``self._plugins_dir``."""
        rec = self._host.status(plugin_id)
        if rec is None or not self._is_managed_external(rec):
            return False
        blocker = self._evaluate_safety_blockers(plugin_id=rec.plugin_id, action="remove")
        if blocker:
            self.status_label.setText(f"Cannot uninstall plugin {rec.plugin_id!r}: {blocker}.")
            self.refresh(select_id=rec.plugin_id)
            return False
        self._host.unload_plugin(rec.plugin_id)
        try:
            removed = uninstall_plugin_package(rec.source_path, self._plugins_dir)
        except Exception as exc:  # noqa: BLE001
            if self._on_reload_plugins is not None:
                self._invoke_reload_callback()
            else:
                self._reload_host()
            self.status_label.setText(f"Failed to remove plugin {rec.plugin_id!r}: {exc}")
            self.refresh(select_id=rec.plugin_id)
            return False
        pid_norm = rec.plugin_id.strip().lower()
        self._host.forget_plugin(rec.plugin_id)
        self._disabled.discard(pid_norm)
        self._enabled.discard(pid_norm)
        self._update_info_by_id.pop(pid_norm, None)
        self._notify_update_info_changed()
        self._persist_toggle_state()
        if self._on_reload_plugins is not None:
            self._invoke_reload_callback()
        self.status_label.setText(
            f"Uninstalled plugin {rec.plugin_id!r}."
            if removed
            else f"Plugin {rec.plugin_id!r} not found on disk."
        )
        self.refresh()
        return removed

    def _on_remove_selected(self) -> None:
        if self._busy:
            return
        rec = self.selected_record()
        if rec is None or not self._is_managed_external(rec):
            return
        blocker = self._evaluate_safety_blockers(plugin_id=rec.plugin_id, action="remove")
        if blocker:
            msg = f"Cannot uninstall plugin {rec.plugin_id!r}: {blocker}."
            self.status_label.setText(msg)
            self.refresh(select_id=rec.plugin_id)
            QMessageBox.warning(self, "Plugin Uninstall Blocked", msg)
            return
        ans = QMessageBox.question(
            self,
            "Uninstall Plugin",
            f"Uninstall external plugin {rec.plugin_id!r} from {self._plugins_dir}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.remove_plugin(rec.plugin_id)
