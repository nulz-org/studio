"""Plugin Manager UI dialog: built-in/external lifecycle, 1-click catalog installer, and updater."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QProgressBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.plugins.api import validate_plugin_id
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginCatalogError,
    PluginInstallResult,
    PluginUpdateInfo,
    check_plugin_updates,
    install_from_catalog,
    load_bundled_catalog,
    update_installed_plugin,
)
from nulz.plugins.sdk import ContractReport, uninstall_plugin_package
from nulz.qt_ui.dialogs._plugins_dialog_local import (
    browse_install_dir,
    browse_install_zip,
    install_from_path_flow,
    refresh_dialog_tables,
    sync_catalog_details,
    sync_selection_details,
    verify_selected_plugin_flow,
)
from nulz.qt_ui.dialogs._plugins_dialog_ui import (
    _CORE_PROTECTED_PLUGIN_ID,
    _STAGE_LABELS,
    _CatalogWorkerSignals,
    _format_bytes,
    _safe_emit,
    build_catalog_tab,
    build_installed_tab,
)
from nulz.qt_ui.ui_ids import set_ui_id, set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QPlainTextEdit, QPushButton, QTableWidget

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
    install_zip_btn: QPushButton
    install_dir_btn: QPushButton
    verify_btn: QPushButton
    remove_btn: QPushButton
    catalog_hint_label: QLabel
    catalog_table: QTableWidget
    catalog_details_box: QPlainTextEdit
    install_catalog_btn: QPushButton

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
        safety_check: Callable[[], Sequence[str] | str | bool | None] | None = None,
        catalog_entries: Sequence[CatalogEntry] | None = None,
        urlopen_fn: Callable[..., Any] | None = None,
        include_prereleases: bool = False,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        dialogs: DialogService | None = None,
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
        self._safety_check = safety_check
        self._urlopen_fn = urlopen_fn
        self._get_dir = get_dir
        self._remember_dir = remember_dir
        self._records: list[PluginRecord] = []
        self._catalog: tuple[CatalogEntry, ...] = (
            tuple(catalog_entries) if catalog_entries is not None else self._load_catalog_safe()
        )
        self._available_entries: list[CatalogEntry] = []
        self._update_info_by_id: dict[str, PluginUpdateInfo] = {}
        self._busy = False
        self._closed = False
        self._op_seq = 0

        self._signals = _CatalogWorkerSignals()
        self._signals.progress.connect(self._on_worker_progress, Qt.ConnectionType.QueuedConnection)
        self._signals.install_finished.connect(
            self._on_catalog_install_finished, Qt.ConnectionType.QueuedConnection
        )
        self._signals.update_check_finished.connect(
            self._on_update_check_finished, Qt.ConnectionType.QueuedConnection
        )
        self._signals.update_finished.connect(
            self._on_plugin_update_finished, Qt.ConnectionType.QueuedConnection
        )

        self.setWindowTitle("Plugin Manager")
        self.setMinimumSize(860, 580)
        set_ui_id(self, "dialog.plugins")
        self._build_ui()
        self.refresh()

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

        self.close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.close_box.rejected.connect(self.accept)
        root.addWidget(self.close_box)
        set_ui_ids(
            (
                (self.tabs, "dialog.plugins.tabs"),
                (self.progress_bar, "dialog.plugins.progress"),
                (self.status_label, "dialog.plugins.status"),
                (self.close_box, "dialog.plugins.close_box"),
            )
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closed = True
        self._op_seq += 1
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._closed = True
        self._op_seq += 1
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

    def _set_busy(self, *, busy: bool, message: str = "") -> None:
        self._busy = bool(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.show()
            if message:
                self.status_label.setText(message)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.hide()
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

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> bool:  # noqa: FBT001
        """Enable or disable ``plugin_id``, persist preference, and apply live to ``PluginHost``."""
        pid = plugin_id.strip().lower()
        if not pid or pid == _CORE_PROTECTED_PLUGIN_ID:
            return False
        try:
            pid = validate_plugin_id(pid)
        except ValueError:
            return False
        if enabled and pid in self._cli_disabled:
            self.status_label.setText(
                f"Plugin {pid!r} is disabled via CLI (--disable-plugin) for this session."
            )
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
        if self._on_reload_plugins is not None:
            self._invoke_reload_callback()
        elif enabled:
            self._reload_host()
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
        self.set_plugin_enabled(rec.plugin_id, enabled=(rec.state == "disabled"))

    # ------------------------------------------------------------------
    # Catalog 1-click install & background updater
    # ------------------------------------------------------------------

    def _on_worker_progress(self, seq: int, stage: str, done: int, total: int) -> None:
        if self._closed or seq != self._op_seq:
            return
        label = _STAGE_LABELS.get(stage, stage or "Working...")
        if total > 0:
            pct = max(0, min(100, (done * 100) // total))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            if stage == "download":
                self.status_label.setText(
                    f"{label} {_format_bytes(done)} / {_format_bytes(total)} ({pct}%)"
                )
            else:
                self.status_label.setText(f"{label} ({pct}%)")
        else:
            self.progress_bar.setRange(0, 0)
            self.status_label.setText(label)

    def _on_install_from_catalog(self) -> None:
        if self._busy:
            return
        entry = self.selected_catalog_entry()
        if entry is None:
            return
        self.start_catalog_install(entry)

    def start_catalog_install(self, entry: CatalogEntry) -> bool:
        """Download, verify SHA-256 + contract, install, enable, and reload a catalog plugin."""
        if self._busy:
            return False
        self._op_seq += 1
        seq = self._op_seq
        signals = self._signals
        plugins_dir = self._plugins_dir
        host_api = self._host.api_version
        include_pre = self._include_prereleases
        urlopen_fn = self._urlopen_fn
        self._set_busy(busy=True, message=f"Resolving latest release for {entry.name}...")

        def _progress(stage: str, done: int, total: int) -> None:
            _safe_emit(signals.progress, seq, stage, int(done), int(total))

        def _worker() -> None:
            try:
                res = install_from_catalog(
                    entry,
                    plugins_dir,
                    verify_contract=True,
                    urlopen_fn=urlopen_fn,
                    progress_cb=_progress,
                    include_prereleases=include_pre,
                    host_api_version=host_api,
                )
            except (PluginCatalogError, Exception) as exc:  # noqa: BLE001
                _safe_emit(signals.install_finished, seq, None, str(exc))
                return
            _safe_emit(signals.install_finished, seq, res, "")

        threading.Thread(
            target=_worker,
            name=f"nulz-plugin-install-{entry.plugin_id}",
            daemon=True,
        ).start()
        return True

    def _on_catalog_install_finished(self, seq: int, result_obj: object, err_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(busy=False)
        if err_text or not isinstance(result_obj, PluginInstallResult):
            msg = f"Catalog install failed: {err_text or 'unknown error'}"
            self.status_label.setText(msg)
            QMessageBox.warning(self, "Plugin Install Failed", msg)
            self.refresh()
            return

        pid = result_obj.plugin_id
        self._disabled.discard(pid)
        self._enabled.add(pid)
        self._update_info_by_id.pop(pid, None)
        self._host.unload_plugin(pid)
        self._persist_toggle_state()
        self._reload_host()
        rec = self._host.status(pid)
        if rec is not None and rec.state == "loaded":
            if rec.ui_error:
                msg = (
                    f"Installed {result_obj.manifest.name} v{result_obj.version}, "
                    f"but UI failed: {rec.ui_error}"
                )
            else:
                msg = f"Installed and enabled {result_obj.manifest.name} v{result_obj.version}."
        elif rec is not None:
            msg = (
                f"Installed {pid!r} v{result_obj.version} "
                f"(state={rec.state}: {rec.error or rec.ui_error})."
            )
        else:
            msg = result_obj.detail or f"Installed {pid!r} v{result_obj.version}."
        self.status_label.setText(msg)
        self.refresh(select_id=pid)
        self.tabs.setCurrentIndex(0)

    def _on_check_updates(self) -> None:
        if self._busy:
            return
        self.start_check_updates()

    def start_check_updates(self) -> bool:
        """Query GitHub Releases in a background thread for installed external plugin updates."""
        if self._busy:
            return False
        self._op_seq += 1
        seq = self._op_seq
        signals = self._signals
        plugins_dir = self._plugins_dir
        catalog = self._catalog
        host_api = self._host.api_version
        include_pre = self._include_prereleases
        urlopen_fn = self._urlopen_fn
        self._set_busy(busy=True, message="Checking installed plugins for updates...")

        def _worker() -> None:
            try:
                infos = check_plugin_updates(
                    plugins_dir,
                    catalog,
                    urlopen_fn=urlopen_fn,
                    include_prereleases=include_pre,
                    host_api_version=host_api,
                )
            except Exception as exc:  # noqa: BLE001
                _safe_emit(signals.update_check_finished, seq, [], str(exc))
                return
            _safe_emit(signals.update_check_finished, seq, infos, "")

        threading.Thread(
            target=_worker,
            name="nulz-plugin-update-check",
            daemon=True,
        ).start()
        return True

    def _on_update_check_finished(self, seq: int, infos_obj: object, err_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(busy=False)
        if err_text:
            msg = f"Plugin update check failed: {err_text}"
            self.status_label.setText(msg)
            self.refresh()
            return
        infos = [
            x
            for x in (infos_obj if isinstance(infos_obj, list) else [])
            if isinstance(x, PluginUpdateInfo)
        ]
        self._update_info_by_id = {info.plugin_id.strip().lower(): info for info in infos}
        avail = [i for i in infos if i.status == "update_available"]
        errs = [i for i in infos if i.status == "error"]
        if avail:
            self.status_label.setText(
                f"Updates available for {len(avail)} plugin(s): "
                + ", ".join(f"{i.plugin_id} (v{i.latest_version})" for i in avail)
            )
        elif errs:
            self.status_label.setText(f"Update check completed with {len(errs)} error(s).")
        elif infos:
            self.status_label.setText(f"All {len(infos)} external plugin(s) are up to date.")
        else:
            self.status_label.setText("No update-tracked external plugins installed.")
        self.refresh()

    def _evaluate_safety_blockers(self) -> str:
        if self._safety_check is None:
            return ""
        outcome = self._safety_check()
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
        if not pids:
            return
        self.start_update_plugins(pids)

    def start_update_plugins(self, plugin_ids: Sequence[str]) -> bool:
        """Safely upgrade one or more installed plugins in a background thread and reload live."""
        if self._busy:
            return False
        ids = [str(p).strip().lower() for p in plugin_ids if str(p).strip()]
        if not ids:
            return False
        blocker = self._evaluate_safety_blockers()
        if blocker:
            msg = f"Plugin update blocked while active: {blocker}."
            self.status_label.setText(msg)
            QMessageBox.warning(self, "Plugin Update Blocked", msg)
            return False

        self._op_seq += 1
        seq = self._op_seq
        signals = self._signals
        plugins_dir = self._plugins_dir
        catalog = self._catalog
        host_api = self._host.api_version
        include_pre = self._include_prereleases
        safety_fn = self._safety_check
        urlopen_fn = self._urlopen_fn
        self._set_busy(busy=True, message=f"Updating {len(ids)} plugin(s): {', '.join(ids)}...")

        def _progress(stage: str, done: int, total: int) -> None:
            _safe_emit(signals.progress, seq, stage, int(done), int(total))

        def _worker() -> None:
            updated: list[PluginInstallResult] = []
            errors: list[str] = []
            for pid in ids:
                try:
                    res = update_installed_plugin(
                        pid,
                        plugins_dir,
                        catalog,
                        safety_check=safety_fn,
                        verify_contract=True,
                        urlopen_fn=urlopen_fn,
                        progress_cb=_progress,
                        include_prereleases=include_pre,
                        host_api_version=host_api,
                    )
                    updated.append(res)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{pid}: {exc}")
            _safe_emit(signals.update_finished, seq, updated, "; ".join(errors))

        threading.Thread(
            target=_worker,
            name="nulz-plugin-update",
            daemon=True,
        ).start()
        return True

    def _on_plugin_update_finished(self, seq: int, results_obj: object, err_text: str) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(busy=False)
        results = [
            r
            for r in (results_obj if isinstance(results_obj, list) else [])
            if isinstance(r, PluginInstallResult)
        ]
        last_pid: str | None = None
        for res in results:
            last_pid = res.plugin_id
            self._host.unload_plugin(res.plugin_id)
            self._update_info_by_id[res.plugin_id] = PluginUpdateInfo(
                plugin_id=res.plugin_id,
                installed_version=res.version,
                latest_version=res.version,
                status="up_to_date",
                github_repo=res.meta.github_repo,
            )
        if results:
            self._reload_host()
        if err_text and not results:
            msg = f"Plugin update failed: {err_text}"
            self.status_label.setText(msg)
            QMessageBox.warning(self, "Plugin Update Failed", msg)
        elif err_text:
            msg = f"Updated {len(results)} plugin(s), with errors: {err_text}"
            self.status_label.setText(msg)
            QMessageBox.warning(self, "Partial Plugin Update", msg)
        elif results:
            summary = ", ".join(f"{r.plugin_id} v{r.version}" for r in results)
            self.status_label.setText(f"Updated and reloaded: {summary}.")
        self.refresh(select_id=last_pid)

    # ------------------------------------------------------------------
    # Local file / folder install, verify, uninstall
    # ------------------------------------------------------------------

    def install_from_path(self, source: Path | str, *, overwrite: bool = False) -> tuple[bool, str]:
        """Validate, install, and load a ``.zip`` or directory plugin into ``self._plugins_dir``."""
        return install_from_path_flow(self, source, overwrite=overwrite)

    def _on_install_zip(self) -> None:
        browse_install_zip(self)

    def _on_install_dir(self) -> None:
        browse_install_dir(self)

    def verify_selected_plugin(self) -> ContractReport | None:
        return verify_selected_plugin_flow(self)

    def _on_verify_selected(self) -> None:
        if self._busy:
            return
        self.verify_selected_plugin()

    def remove_plugin(self, plugin_id: str) -> bool:
        """Unload and delete an external plugin installed inside ``self._plugins_dir``."""
        rec = self._host.status(plugin_id)
        if rec is None or not self._is_managed_external(rec):
            return False
        self._host.unload_plugin(rec.plugin_id)
        try:
            removed = uninstall_plugin_package(rec.source_path, self._plugins_dir)
        except Exception as exc:  # noqa: BLE001
            self._reload_host()
            self.status_label.setText(f"Failed to remove plugin {rec.plugin_id!r}: {exc}")
            self.refresh(select_id=rec.plugin_id)
            return False
        pid_norm = rec.plugin_id.strip().lower()
        self._host.forget_plugin(rec.plugin_id)
        self._disabled.discard(pid_norm)
        self._enabled.discard(pid_norm)
        self._update_info_by_id.pop(pid_norm, None)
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
        ans = QMessageBox.question(
            self,
            "Uninstall Plugin",
            f"Uninstall external plugin {rec.plugin_id!r} from {self._plugins_dir}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.remove_plugin(rec.plugin_id)
