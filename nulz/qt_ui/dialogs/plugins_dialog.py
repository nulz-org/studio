"""Plugin Manager UI dialog for inspecting, toggling, verifying, and installing plugins."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from PySide6.QtCore import Qt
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
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    is_api_compatible,
    validate_plugin_id,
)
from tools.can_dashboard.plugins.host import PluginHost, PluginRecord
from tools.can_dashboard.plugins.sdk import (
    ContractReport,
    inspect_plugin_package,
    install_plugin_package,
    uninstall_plugin_package,
    verify_plugin_contract,
)

_CORE_PROTECTED_PLUGIN_ID = "core.workbench"
_RESTART_RECOMMENDED_PLUGIN_IDS = frozenset({"vq_hr"})


class PluginManagerDialog(QDialog):
    """Manage built-in and external workbench plugins, persisted enable/disable state, and packages."""

    def __init__(
        self,
        plugin_host: PluginHost,
        *,
        plugins_dir: Path,
        plugin_dirs: Sequence[Path] = (),
        disabled_plugins: Sequence[str] = (),
        cli_disabled_plugins: Sequence[str] = (),
        on_disabled_changed: Callable[[tuple[str, ...]], None] | None = None,
        on_reload_plugins: Callable[[tuple[str, ...]], None] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._host = plugin_host
        self._plugins_dir = Path(plugins_dir).resolve()
        self._plugin_dirs = tuple(Path(p).resolve() for p in plugin_dirs)
        self._disabled: set[str] = {
            str(pid).strip().lower()
            for pid in disabled_plugins
            if str(pid).strip() and str(pid).strip().lower() != _CORE_PROTECTED_PLUGIN_ID
        }
        self._cli_disabled: frozenset[str] = frozenset(
            str(pid).strip().lower()
            for pid in cli_disabled_plugins
            if str(pid).strip() and str(pid).strip().lower() != _CORE_PROTECTED_PLUGIN_ID
        )
        self._on_disabled_changed = on_disabled_changed
        self._on_reload_plugins = on_reload_plugins
        self._get_dir = get_dir
        self._remember_dir = remember_dir
        self._records: list[PluginRecord] = []

        self.setWindowTitle("Plugin Manager")
        self.setMinimumSize(780, 520)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        self.table = QTableWidget(0, 7, self)
        self.table.setHorizontalHeaderLabels(
            ["Name", "Plugin ID", "Version", "API", "Origin", "State", "Capabilities"]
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
        hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._sync_selection_details)
        root.addWidget(self.table, 3)

        self.details_box = QPlainTextEdit(self)
        self.details_box.setReadOnly(True)
        self.details_box.setMinimumHeight(110)
        self.details_box.setPlaceholderText("Select a plugin to inspect metadata, capabilities, and diagnostics.")
        root.addWidget(self.details_box, 1)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("role", "muted")
        root.addWidget(self.status_label)

        actions = QHBoxLayout()
        self.toggle_btn = QPushButton("Disable")
        self.toggle_btn.clicked.connect(self._on_toggle_selected)
        actions.addWidget(self.toggle_btn)

        self.install_zip_btn = QPushButton("Install .zip...")
        self.install_zip_btn.clicked.connect(self._on_install_zip)
        actions.addWidget(self.install_zip_btn)

        self.install_dir_btn = QPushButton("Install Folder...")
        self.install_dir_btn.clicked.connect(self._on_install_dir)
        actions.addWidget(self.install_dir_btn)

        self.verify_btn = QPushButton("Verify Contract")
        self.verify_btn.clicked.connect(self._on_verify_selected)
        actions.addWidget(self.verify_btn)

        self.remove_btn = QPushButton("Remove")
        self.remove_btn.clicked.connect(self._on_remove_selected)
        actions.addWidget(self.remove_btn)
        actions.addStretch(1)
        root.addLayout(actions)

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.accept)
        root.addWidget(close_box)

        self.refresh()

    @property
    def disabled_plugins(self) -> tuple[str, ...]:
        return tuple(sorted(self._disabled))

    def _effective_disabled(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.disabled_plugins, *sorted(self._cli_disabled))))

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
        for row, rec in enumerate(self._records):
            m = rec.manifest
            name = m.name if m is not None else rec.plugin_id
            ver = m.version if m is not None else "--"
            api = m.api_version if m is not None else "--"
            origin = "Built-in" if (m is not None and m.builtin) else rec.source
            state_txt = rec.state.capitalize()
            if rec.state == "loaded" and rec.ui_error:
                state_txt = "Loaded (UI error)"
            caps = ", ".join(
                sorted(
                    set(m.capabilities if m is not None else ())
                    | set(rec.owned_capabilities.keys())
                )
            ) or "--"
            cols = (name, rec.plugin_id, ver, api, origin, state_txt, caps)
            for col, text in enumerate(cols):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, rec.plugin_id)
                self.table.setItem(row, col, item)
            if prev_sel is not None and rec.plugin_id.strip().lower() == prev_sel.strip().lower():
                selected_row = row

        if selected_row >= 0:
            self.table.selectRow(selected_row)
        elif self._records:
            self.table.selectRow(0)
        self._sync_selection_details()

    def _sync_selection_details(self) -> None:
        rec = self.selected_record()
        if rec is None:
            self.details_box.clear()
            self.toggle_btn.setEnabled(False)
            self.verify_btn.setEnabled(False)
            self.remove_btn.setEnabled(False)
            return

        m = rec.manifest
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
            if m.description:
                lines.append(f"Description: {m.description}")
        if rec.owned_capabilities:
            owned_parts = [
                f"{kind}: {', '.join(keys)}"
                for kind, keys in sorted(rec.owned_capabilities.items())
            ]
            lines.append("Registered: " + " | ".join(owned_parts))
        is_cli_disabled = rec.plugin_id.strip().lower() in self._cli_disabled
        if is_cli_disabled:
            lines.append("CLI override: disabled via --disable-plugin for this session")
        if rec.error:
            lines.append(f"Core error: {rec.error}")
        if rec.ui_error:
            lines.append(f"UI error: {rec.ui_error}")
        self.details_box.setPlainText("\n".join(lines))

        is_protected = rec.plugin_id == _CORE_PROTECTED_PLUGIN_ID
        can_toggle = not is_protected and not is_cli_disabled and rec.state in ("loaded", "disabled")
        self.toggle_btn.setEnabled(can_toggle)
        self.toggle_btn.setText("Enable" if rec.state == "disabled" else "Disable")
        self.verify_btn.setEnabled(
            bool(rec.source_path) or self._host.get_plugin(rec.plugin_id) is not None
        )
        self.remove_btn.setEnabled(self._is_managed_external(rec))

    def _reload_host(self) -> None:
        disabled_tuple = self.disabled_plugins
        if self._on_reload_plugins is not None:
            self._on_reload_plugins(disabled_tuple)
        else:
            all_dirs = tuple(dict.fromkeys((self._plugins_dir, *self._plugin_dirs)))
            self._host.load_core(
                include_entry_points=False,
                plugin_dirs=all_dirs,
                disabled_ids=self._effective_disabled(),
            )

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
        was_disabled = pid in self._disabled
        if enabled:
            self._disabled.discard(pid)
        else:
            self._disabled.add(pid)
            self._host.unload_plugin(pid)
        disabled_tuple = self.disabled_plugins
        if not enabled and self._on_disabled_changed is not None:
            self._on_disabled_changed(disabled_tuple)
        if self._on_reload_plugins is not None:
            self._on_reload_plugins(disabled_tuple)
        elif enabled:
            self._reload_host()
        rec = self._host.status(pid)
        restart_note = (
            " Restart required to apply full profile change."
            if pid in _RESTART_RECOMMENDED_PLUGIN_IDS
            else ""
        )
        if enabled:
            if rec is not None and rec.state == "loaded":
                if self._on_disabled_changed is not None:
                    self._on_disabled_changed(disabled_tuple)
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
                if self._on_disabled_changed is not None:
                    self._on_disabled_changed(self.disabled_plugins)
            detail = (rec.error or rec.ui_error or rec.state) if rec is not None else "not found"
            self.status_label.setText(f"Failed to enable plugin {pid!r}: {detail}")
            self.refresh(select_id=pid)
            return False
        self.status_label.setText(f"Disabled plugin {pid!r}.{restart_note}")
        self.refresh(select_id=pid)
        return True

    def _on_toggle_selected(self) -> None:
        rec = self.selected_record()
        if rec is None:
            return
        self.set_plugin_enabled(rec.plugin_id, enabled=(rec.state == "disabled"))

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
        self._host.unload_plugin(pid)
        disabled_tuple = self.disabled_plugins
        if self._on_disabled_changed is not None:
            self._on_disabled_changed(disabled_tuple)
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
            detail_lines = [summary, *(f"- [{i.severity}] {i.code}: {i.message}" for i in report.issues)]
            self.details_box.setPlainText("\n".join(detail_lines))
        self.status_label.setText(summary)
        return report

    def _on_verify_selected(self) -> None:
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
        self._host.forget_plugin(rec.plugin_id)
        self._disabled.discard(rec.plugin_id.strip().lower())
        disabled_tuple = self.disabled_plugins
        if self._on_disabled_changed is not None:
            self._on_disabled_changed(disabled_tuple)
        if self._on_reload_plugins is not None:
            self._on_reload_plugins(disabled_tuple)
        self.status_label.setText(
            f"Removed plugin {rec.plugin_id!r}." if removed else f"Plugin {rec.plugin_id!r} not found on disk."
        )
        self.refresh()
        return removed

    def _on_remove_selected(self) -> None:
        rec = self.selected_record()
        if not self._is_managed_external(rec):
            return
        assert rec is not None
        ans = QMessageBox.question(
            self,
            "Remove Plugin",
            f"Uninstall external plugin {rec.plugin_id!r} from {self._plugins_dir}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.remove_plugin(rec.plugin_id)


__all__ = ["PluginManagerDialog"]
