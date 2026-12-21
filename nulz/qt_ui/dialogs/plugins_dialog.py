"""Plugin Manager UI dialog: built-in/external lifecycle, 1-click catalog installer, and updater."""

from __future__ import annotations

import inspect
from pathlib import Path
import threading
from typing import Any, Callable, Sequence

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    is_api_compatible,
    validate_plugin_id,
)
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginCatalogError,
    PluginInstallResult,
    PluginUpdateInfo,
    check_plugin_updates,
    install_from_catalog,
    load_bundled_catalog,
    read_install_meta,
    update_installed_plugin,
)
from nulz.plugins.host import PluginHost, PluginRecord
from nulz.plugins.sdk import (
    ContractReport,
    inspect_plugin_package,
    install_plugin_package,
    uninstall_plugin_package,
    verify_plugin_contract,
)

_CORE_PROTECTED_PLUGIN_ID = "core.workbench"

_STAGE_LABELS: dict[str, str] = {
    "checksums": "Fetching SHA256SUMS...",
    "download": "Downloading plugin archive...",
    "verify_sha256": "Verifying SHA-256 checksum...",
    "verify_contract": "Verifying Plugin API contract...",
    "install": "Installing plugin...",
}


def _safe_emit(sig: Any, *args: Any) -> None:
    try:
        sig.emit(*args)
    except RuntimeError:
        pass


class _CatalogWorkerSignals(QObject):
    """Unparented signal bridge forwarding background catalog/updater results to the GUI thread."""

    progress = Signal(int, str, int, int)
    install_finished = Signal(int, object, str)
    update_check_finished = Signal(int, object, str)
    update_finished = Signal(int, object, str)


def _format_bytes(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.1f} MB"


class PluginManagerDialog(QDialog):
    """Manage built-in and external workbench plugins, catalog installs, and plugin updates."""

    def __init__(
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
        include_prereleases: bool = False,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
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
        self._signals.progress.connect(
            self._on_worker_progress, Qt.ConnectionType.QueuedConnection
        )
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

        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self.tabs = QTabWidget(self)
        root.addWidget(self.tabs, 1)

        # ---- Tab 1: Installed Plugins ----
        installed_tab = QWidget(self.tabs)
        inst_layout = QVBoxLayout(installed_tab)
        inst_layout.setContentsMargins(6, 8, 6, 6)
        inst_layout.setSpacing(8)

        self.table = QTableWidget(0, 8, installed_tab)
        self.table.setHorizontalHeaderLabels(
            ["Name", "Plugin ID", "Version", "Update", "API", "Origin", "State", "Capabilities"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._sync_selection_details)
        inst_layout.addWidget(self.table, 3)

        self.details_box = QPlainTextEdit(installed_tab)
        self.details_box.setReadOnly(True)
        self.details_box.setMinimumHeight(110)
        self.details_box.setPlaceholderText(
            "Select a plugin to inspect metadata, capabilities, install provenance, and diagnostics."
        )
        inst_layout.addWidget(self.details_box, 1)

        actions = QHBoxLayout()
        self.toggle_btn = QPushButton("Disable", installed_tab)
        self.toggle_btn.clicked.connect(self._on_toggle_selected)
        actions.addWidget(self.toggle_btn)

        self.check_updates_btn = QPushButton("Check Plugin Updates", installed_tab)
        self.check_updates_btn.clicked.connect(self._on_check_updates)
        actions.addWidget(self.check_updates_btn)

        self.update_selected_btn = QPushButton("Update", installed_tab)
        self.update_selected_btn.setEnabled(False)
        self.update_selected_btn.clicked.connect(self._on_update_selected)
        actions.addWidget(self.update_selected_btn)

        self.update_all_btn = QPushButton("Update All", installed_tab)
        self.update_all_btn.setEnabled(False)
        self.update_all_btn.clicked.connect(self._on_update_all)
        actions.addWidget(self.update_all_btn)

        actions.addStretch(1)

        self.install_zip_btn = QPushButton("Install .zip...", installed_tab)
        self.install_zip_btn.clicked.connect(self._on_install_zip)
        actions.addWidget(self.install_zip_btn)

        self.install_dir_btn = QPushButton("Install Folder...", installed_tab)
        self.install_dir_btn.clicked.connect(self._on_install_dir)
        actions.addWidget(self.install_dir_btn)

        self.verify_btn = QPushButton("Verify Contract", installed_tab)
        self.verify_btn.clicked.connect(self._on_verify_selected)
        actions.addWidget(self.verify_btn)

        self.remove_btn = QPushButton("Uninstall", installed_tab)
        self.remove_btn.clicked.connect(self._on_remove_selected)
        actions.addWidget(self.remove_btn)
        inst_layout.addLayout(actions)

        self.tabs.addTab(installed_tab, "Installed")

        # ---- Tab 2: Available Plugins (Catalog) ----
        catalog_tab = QWidget(self.tabs)
        cat_layout = QVBoxLayout(catalog_tab)
        cat_layout.setContentsMargins(6, 8, 6, 6)
        cat_layout.setSpacing(8)

        self.catalog_hint_label = QLabel(
            "Install verified external plugins from the catalog with automatic SHA-256 "
            "and Plugin API contract verification.",
            catalog_tab,
        )
        self.catalog_hint_label.setWordWrap(True)
        self.catalog_hint_label.setProperty("role", "muted")
        cat_layout.addWidget(self.catalog_hint_label)

        self.catalog_table = QTableWidget(0, 6, catalog_tab)
        self.catalog_table.setHorizontalHeaderLabels(
            ["Name", "Plugin ID", "API", "Capabilities", "Tags", "Description"]
        )
        self.catalog_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.catalog_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.catalog_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.catalog_table.verticalHeader().setVisible(False)
        chdr = self.catalog_table.horizontalHeader()
        chdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        chdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        chdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        chdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        chdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        chdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.catalog_table.itemSelectionChanged.connect(self._sync_catalog_details)
        cat_layout.addWidget(self.catalog_table, 3)

        self.catalog_details_box = QPlainTextEdit(catalog_tab)
        self.catalog_details_box.setReadOnly(True)
        self.catalog_details_box.setMinimumHeight(110)
        self.catalog_details_box.setPlaceholderText(
            "Select a catalog plugin to inspect its repository, capabilities, tags, and homepage."
        )
        cat_layout.addWidget(self.catalog_details_box, 1)

        cat_actions = QHBoxLayout()
        self.install_catalog_btn = QPushButton("Install && Enable", catalog_tab)
        self.install_catalog_btn.setProperty("accent", "true")
        self.install_catalog_btn.setEnabled(False)
        self.install_catalog_btn.clicked.connect(self._on_install_from_catalog)
        cat_actions.addWidget(self.install_catalog_btn)
        cat_actions.addStretch(1)
        cat_layout.addLayout(cat_actions)

        self.tabs.addTab(catalog_tab, "Catalog")

        # ---- Progress & Status footer ----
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

        self.refresh()

    def closeEvent(self, event) -> None:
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
        except Exception:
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
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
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
        if not raw.name or raw.name in (".", ".."):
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

    def _set_busy(self, busy: bool, *, message: str = "") -> None:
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
            1
            for info in self._update_info_by_id.values()
            if info.status == "update_available"
        )
        self.check_updates_btn.setEnabled((not self._busy) and has_external)
        self.update_all_btn.setEnabled((not self._busy) and updatable_count > 0)
        self.update_all_btn.setText(
            f"Update All ({updatable_count})" if updatable_count > 0 else "Update All"
        )
        self.install_zip_btn.setEnabled(not self._busy)
        self.install_dir_btn.setEnabled(not self._busy)

    def refresh(self, *, select_id: str | None = None) -> None:
        prev_sel = select_id
        if prev_sel is None:
            cur = self.selected_record()
            prev_sel = cur.plugin_id if cur is not None else None

        self._records = list(self._host.statuses())
        loaded_n = sum(1 for r in self._records if r.state == "loaded")
        disabled_n = sum(1 for r in self._records if r.state == "disabled")
        broken_n = sum(1 for r in self._records if r.state in ("failed", "incompatible"))
        self.summary_label.setText(
            f"Plugin API v{self._host.api_version} (frozen v{PLUGIN_API_VERSION}) · "
            f"{loaded_n} loaded, {disabled_n} disabled, {broken_n} failed/incompatible · "
            f"Plugins folder: {self._plugins_dir}"
        )

        self.table.setRowCount(len(self._records))
        selected_row = -1
        installed_ids: set[str] = set()
        for row, rec in enumerate(self._records):
            pid_norm = rec.plugin_id.strip().lower()
            installed_ids.add(pid_norm)
            m = rec.manifest
            name = m.name if m is not None else rec.plugin_id
            ver = m.version if m is not None else "--"
            api = m.api_version if m is not None else "--"
            meta = (
                read_install_meta(rec.source_path)
                if rec.source_path and Path(rec.source_path).is_dir()
                else None
            )
            if m is not None and m.builtin:
                origin = "Built-in" if m.default_enabled else "Built-in (opt-in)"
            elif meta is not None and meta.source == "catalog":
                origin = "Catalog"
            else:
                origin = rec.source
            state_txt = rec.state.capitalize()
            if rec.state == "loaded" and rec.ui_error:
                state_txt = "Loaded (UI error)"
            upd = self._update_info_by_id.get(pid_norm)
            if upd is None:
                upd_txt = "--"
            elif upd.status == "update_available":
                if (
                    upd.installed_version == upd.latest_version
                    and upd.release is not None
                    and upd.release.tag_name
                ):
                    upd_txt = f"Update ({upd.release.tag_name})"
                else:
                    upd_txt = f"v{upd.latest_version} available"
            elif upd.status == "up_to_date":
                upd_txt = "Up to date"
            else:
                upd_txt = "Check error"
            caps = ", ".join(
                sorted(
                    set(m.capabilities if m is not None else ())
                    | set(rec.owned_capabilities.keys())
                )
            ) or "--"
            cols = (name, rec.plugin_id, ver, upd_txt, api, origin, state_txt, caps)
            for col, text in enumerate(cols):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, rec.plugin_id)
                self.table.setItem(row, col, item)
            if prev_sel is not None and pid_norm == prev_sel.strip().lower():
                selected_row = row

        if selected_row >= 0:
            self.table.selectRow(selected_row)
        elif self._records:
            self.table.selectRow(0)

        self.tabs.setTabText(0, f"Installed ({len(self._records)})")
        self._refresh_catalog_table(installed_ids)
        self._sync_selection_details()
        self._sync_catalog_details()

    def _refresh_catalog_table(self, installed_ids: set[str]) -> None:
        prev_entry = self.selected_catalog_entry()
        prev_cat_id = prev_entry.plugin_id if prev_entry is not None else None
        self._available_entries = [
            entry
            for entry in self._catalog
            if entry.plugin_id.strip().lower() not in installed_ids
        ]
        self.catalog_table.setRowCount(len(self._available_entries))
        sel_row = -1
        for row, entry in enumerate(self._available_entries):
            caps_str = ", ".join(entry.capabilities) or "--"
            tags_str = ", ".join(entry.tags) or "--"
            cols = (
                entry.name,
                entry.plugin_id,
                entry.api_version,
                caps_str,
                tags_str,
                entry.description,
            )
            for col, text in enumerate(cols):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, entry.plugin_id)
                self.catalog_table.setItem(row, col, item)
            if prev_cat_id is not None and entry.plugin_id == prev_cat_id:
                sel_row = row
        if sel_row >= 0:
            self.catalog_table.selectRow(sel_row)
        elif self._available_entries:
            self.catalog_table.selectRow(0)
        self.tabs.setTabText(1, f"Catalog ({len(self._available_entries)} available)")

    def _sync_selection_details(self) -> None:
        self._sync_global_action_buttons()
        rec = self.selected_record()
        if rec is None:
            self.details_box.clear()
            self.toggle_btn.setEnabled(False)
            self.verify_btn.setEnabled(False)
            self.remove_btn.setEnabled(False)
            self.update_selected_btn.setEnabled(False)
            return

        m = rec.manifest
        pid_norm = rec.plugin_id.strip().lower()
        lines: list[str] = [
            f"Plugin ID: {rec.plugin_id}",
            f"State: {rec.state}",
            f"Source: {rec.source}",
        ]
        if rec.source_path:
            lines.append(f"Path: {rec.source_path}")
        if m is not None:
            lines.append(f"Name: {m.name} v{m.version} (Plugin API {m.api_version})")
            if m.author:
                lines.append(f"Author: {m.author}")
            if m.homepage:
                lines.append(f"Homepage: {m.homepage}")
            if m.tags:
                lines.append(f"Tags: {', '.join(m.tags)}")
            if not m.default_enabled:
                lines.append("Activation: Opt-in (disabled by default)")
            if m.requires_restart_on_toggle:
                lines.append("Toggle note: Restart recommended after enabling or disabling")
            if m.description:
                lines.append(f"Description: {m.description}")
        if rec.source_path and Path(rec.source_path).is_dir():
            meta = read_install_meta(rec.source_path)
            if meta is not None:
                prov_parts = [f"source={meta.source}"]
                if meta.github_repo:
                    prov_parts.append(f"repo={meta.github_repo}")
                if meta.release_tag:
                    prov_parts.append(f"release={meta.release_tag}")
                if meta.sha256:
                    prov_parts.append(f"sha256={meta.sha256[:12]}...")
                lines.append("Install metadata: " + ", ".join(prov_parts))
        upd = self._update_info_by_id.get(pid_norm)
        if upd is not None:
            if upd.status == "update_available":
                if (
                    upd.installed_version == upd.latest_version
                    and upd.release is not None
                    and upd.release.tag_name
                ):
                    lines.append(
                        f"Update available: v{upd.latest_version} ({upd.release.tag_name})"
                    )
                else:
                    lines.append(
                        f"Update available: v{upd.installed_version} -> v{upd.latest_version}"
                    )
            elif upd.status == "up_to_date":
                lines.append(f"Update status: Up to date (v{upd.installed_version})")
            elif upd.error:
                lines.append(f"Update check error: {upd.error}")
        if rec.owned_capabilities:
            owned_parts = [
                f"{kind}: {', '.join(keys)}"
                for kind, keys in sorted(rec.owned_capabilities.items())
            ]
            lines.append("Registered: " + " | ".join(owned_parts))
        is_cli_disabled = pid_norm in self._cli_disabled
        if is_cli_disabled:
            lines.append("CLI override: disabled via --disable-plugin for this session")
        if rec.error:
            lines.append(f"Core error: {rec.error}")
        if rec.ui_error:
            lines.append(f"UI error: {rec.ui_error}")
        self.details_box.setPlainText("\n".join(lines))

        is_protected = rec.plugin_id == _CORE_PROTECTED_PLUGIN_ID
        can_toggle = (
            (not self._busy)
            and (not is_protected)
            and (not is_cli_disabled)
            and rec.state in ("loaded", "disabled")
        )
        self.toggle_btn.setEnabled(can_toggle)
        self.toggle_btn.setText("Enable" if rec.state == "disabled" else "Disable")
        self.verify_btn.setEnabled(
            (not self._busy)
            and (bool(rec.source_path) or self._host.get_plugin(rec.plugin_id) is not None)
        )
        self.remove_btn.setEnabled((not self._busy) and self._is_managed_external(rec))
        can_update = (
            (not self._busy)
            and self._is_managed_external(rec)
            and upd is not None
            and upd.status == "update_available"
        )
        self.update_selected_btn.setEnabled(can_update)

    def _sync_catalog_details(self) -> None:
        entry = self.selected_catalog_entry()
        if entry is None:
            if not self._available_entries:
                self.catalog_details_box.setPlainText(
                    "All plugins in the catalog are already installed."
                )
            else:
                self.catalog_details_box.clear()
            self.install_catalog_btn.setEnabled(False)
            return

        lines = [
            f"Name: {entry.name}",
            f"Plugin ID: {entry.plugin_id}",
            f"Required API: v{entry.api_version}",
        ]
        if entry.author:
            lines.append(f"Author: {entry.author}")
        if entry.github_repo:
            lines.append(f"GitHub Repository: {entry.github_repo}")
        if entry.homepage:
            lines.append(f"Homepage: {entry.homepage}")
        if entry.capabilities:
            lines.append(f"Capabilities: {', '.join(entry.capabilities)}")
        if entry.tags:
            lines.append(f"Tags: {', '.join(entry.tags)}")
        if entry.description:
            lines.append(f"Description: {entry.description}")
        compatible = is_api_compatible(entry.api_version, self._host.api_version)
        if not compatible:
            lines.append(
                f"Incompatible: requires Plugin API {entry.api_version}, host is {self._host.api_version}"
            )
        self.catalog_details_box.setPlainText("\n".join(lines))
        self.install_catalog_btn.setEnabled(
            (not self._busy) and compatible and bool(entry.github_repo)
        )

    def _reload_host(self) -> None:
        self._invoke_reload_callback()

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> bool:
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
        if not enabled:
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
        restart_required = bool(
            getattr(eff_manifest, "requires_restart_on_toggle", False)
        )
        restart_note = (
            " Restart recommended to apply full profile change."
            if restart_required
            else ""
        )
        if enabled:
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
            pct = max(0, min(100, int((done * 100) // total)))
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
        """Download, verify SHA-256 + contract, install, enable, and live-reload a catalog plugin."""
        if self._busy:
            return False
        self._op_seq += 1
        seq = self._op_seq
        signals = self._signals
        plugins_dir = self._plugins_dir
        host_api = self._host.api_version
        include_pre = self._include_prereleases
        self._set_busy(True, message=f"Resolving latest release for {entry.name}...")

        def _progress(stage: str, done: int, total: int) -> None:
            _safe_emit(signals.progress, seq, stage, int(done), int(total))

        def _worker() -> None:
            try:
                res = install_from_catalog(
                    entry,
                    plugins_dir,
                    verify_contract=True,
                    progress_cb=_progress,
                    include_prereleases=include_pre,
                    host_api_version=host_api,
                )
            except PluginCatalogError as exc:
                _safe_emit(signals.install_finished, seq, None, str(exc))
                return
            except Exception as exc:
                _safe_emit(signals.install_finished, seq, None, str(exc))
                return
            _safe_emit(signals.install_finished, seq, res, "")

        threading.Thread(
            target=_worker,
            name=f"nulz-plugin-install-{entry.plugin_id}",
            daemon=True,
        ).start()
        return True

    def _on_catalog_install_finished(
        self, seq: int, result_obj: object, err_text: str
    ) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(False)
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
            msg = f"Installed {pid!r} v{result_obj.version} (state={rec.state}: {rec.error or rec.ui_error})."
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
        self._set_busy(True, message="Checking installed plugins for updates...")

        def _worker() -> None:
            try:
                infos = check_plugin_updates(
                    plugins_dir,
                    catalog,
                    include_prereleases=include_pre,
                    host_api_version=host_api,
                )
            except Exception as exc:
                _safe_emit(signals.update_check_finished, seq, [], str(exc))
                return
            _safe_emit(signals.update_check_finished, seq, infos, "")

        threading.Thread(
            target=_worker,
            name="nulz-plugin-update-check",
            daemon=True,
        ).start()
        return True

    def _on_update_check_finished(
        self, seq: int, infos_obj: object, err_text: str
    ) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(False)
        if err_text:
            msg = f"Plugin update check failed: {err_text}"
            self.status_label.setText(msg)
            self.refresh()
            return
        infos = [x for x in (infos_obj if isinstance(infos_obj, list) else []) if isinstance(x, PluginUpdateInfo)]
        self._update_info_by_id = {info.plugin_id.strip().lower(): info for info in infos}
        avail = [i for i in infos if i.status == "update_available"]
        errs = [i for i in infos if i.status == "error"]
        if avail:
            self.status_label.setText(
                f"Updates available for {len(avail)} plugin(s): "
                + ", ".join(f"{i.plugin_id} (v{i.latest_version})" for i in avail)
            )
        elif errs:
            self.status_label.setText(
                f"Update check completed with {len(errs)} error(s)."
            )
        elif infos:
            self.status_label.setText(
                f"All {len(infos)} external plugin(s) are up to date."
            )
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
        self._set_busy(
            True,
            message=f"Updating {len(ids)} plugin(s): {', '.join(ids)}...",
        )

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
                        progress_cb=_progress,
                        include_prereleases=include_pre,
                        host_api_version=host_api,
                    )
                    updated.append(res)
                except Exception as exc:
                    errors.append(f"{pid}: {exc}")
            _safe_emit(signals.update_finished, seq, updated, "; ".join(errors))

        threading.Thread(
            target=_worker,
            name="nulz-plugin-update",
            daemon=True,
        ).start()
        return True

    def _on_plugin_update_finished(
        self, seq: int, results_obj: object, err_text: str
    ) -> None:
        if self._closed or seq != self._op_seq:
            return
        self._set_busy(False)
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
            msg = (
                f"Updated {len(results)} plugin(s), with errors: {err_text}"
            )
            self.status_label.setText(msg)
            QMessageBox.warning(self, "Partial Plugin Update", msg)
        elif results:
            summary = ", ".join(f"{r.plugin_id} v{r.version}" for r in results)
            self.status_label.setText(f"Updated and reloaded: {summary}.")
        self.refresh(select_id=last_pid)

    # ------------------------------------------------------------------
    # Local file / folder install, verify, uninstall
    # ------------------------------------------------------------------

    def install_from_path(
        self, source: Path | str, *, overwrite: bool = False
    ) -> tuple[bool, str]:
        """Validate, install, and load a ``.zip`` or directory plugin into ``self._plugins_dir``."""
        src = Path(source)
        unloaded_before_install = False
        try:
            inspected_manifest, _ = inspect_plugin_package(src)
            if (
                inspected_manifest.plugin_id == _CORE_PROTECTED_PLUGIN_ID
                or self._host.is_builtin_plugin(inspected_manifest.plugin_id)
            ):
                raise ValueError(
                    f"plugin ID {inspected_manifest.plugin_id!r} is reserved by a built-in plugin"
                )
            if not is_api_compatible(inspected_manifest.api_version, self._host.api_version):
                raise ValueError(
                    f"plugin {inspected_manifest.plugin_id!r} requires Plugin API "
                    f"{inspected_manifest.api_version}, incompatible with host API "
                    f"{self._host.api_version}"
                )
            if overwrite and self._host.get_plugin(inspected_manifest.plugin_id) is not None:
                self._host.unload_plugin(inspected_manifest.plugin_id)
                unloaded_before_install = True
            installed_path, manifest = install_plugin_package(
                src,
                self._plugins_dir,
                overwrite=overwrite,
                api_version=self._host.api_version,
            )
        except Exception as exc:
            if unloaded_before_install:
                self._reload_host()
            msg = f"Plugin install rejected: {exc}"
            self.status_label.setText(msg)
            self.refresh()
            return False, msg

        pid = manifest.plugin_id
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
                    f"Installed {manifest.name} v{manifest.version} ({installed_path.name}), "
                    f"but UI failed: {rec.ui_error}"
                )
            else:
                msg = f"Installed and loaded {manifest.name} v{manifest.version} ({installed_path.name})."
        elif rec is not None and rec.state == "disabled" and pid in self._cli_disabled:
            msg = f"Installed {pid!r}, currently disabled via CLI (--disable-plugin) for this session."
        elif rec is not None:
            detail = rec.error or rec.ui_error or rec.state
            msg = f"Installed {pid!r}, state={rec.state}: {detail}"
        else:
            msg = f"Installed {manifest.name} v{manifest.version}."
        self.status_label.setText(msg)
        self.refresh(select_id=pid)
        return True, msg

    def _on_install_zip(self) -> None:
        if self._busy:
            return
        start_dir = self._get_dir("plugins") if self._get_dir is not None else ""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Install Plugin Archive",
            start_dir,
            "Plugin Archives (*.zip);;All files (*)",
        )
        if not chosen:
            return
        if self._remember_dir is not None:
            self._remember_dir("plugins", chosen)
        self._interactive_install(Path(chosen))

    def _on_install_dir(self) -> None:
        if self._busy:
            return
        start_dir = self._get_dir("plugins") if self._get_dir is not None else ""
        chosen = QFileDialog.getExistingDirectory(
            self,
            "Install Plugin Directory",
            start_dir,
        )
        if not chosen:
            return
        if self._remember_dir is not None:
            self._remember_dir("plugins", chosen)
        self._interactive_install(Path(chosen))

    def _interactive_install(self, path: Path) -> None:
        ok, msg = self.install_from_path(path, overwrite=False)
        if not ok and "already installed" in msg:
            ans = QMessageBox.question(
                self,
                "Overwrite Plugin",
                f"{msg}\n\nReplace the existing installed plugin?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            ok, msg = self.install_from_path(path, overwrite=True)
        if not ok:
            QMessageBox.warning(self, "Plugin Install Failed", msg)

    def verify_selected_plugin(self) -> ContractReport | None:
        rec = self.selected_record()
        if rec is None:
            return None
        target: Any = rec.source_path if rec.source_path else self._host.get_plugin(rec.plugin_id)
        if target is None:
            return None
        report = verify_plugin_contract(target, api_version=self._host.api_version)
        status = "PASS" if report.passed else "FAIL"
        summary = (
            f"Contract verification for {report.plugin_id}: {status} "
            f"({len(report.errors)} error(s), {len(report.warnings)} warning(s))"
        )
        if report.issues:
            detail_lines = [
                summary,
                *(f"- [{i.severity}] {i.code}: {i.message}" for i in report.issues),
            ]
            self.details_box.setPlainText("\n".join(detail_lines))
        self.status_label.setText(summary)
        return report

    def _on_verify_selected(self) -> None:
        if self._busy:
            return
        self.verify_selected_plugin()

    def remove_plugin(self, plugin_id: str) -> bool:
        """Unload and delete an external plugin installed inside ``self._plugins_dir``."""
        rec = self._host.status(plugin_id)
        if not self._is_managed_external(rec):
            return False
        assert rec is not None
        self._host.unload_plugin(rec.plugin_id)
        try:
            removed = uninstall_plugin_package(rec.source_path, self._plugins_dir)
        except Exception as exc:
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
        if not self._is_managed_external(rec):
            return
        assert rec is not None
        ans = QMessageBox.question(
            self,
            "Uninstall Plugin",
            f"Uninstall external plugin {rec.plugin_id!r} from {self._plugins_dir}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.remove_plugin(rec.plugin_id)


__all__ = ["PluginManagerDialog"]
