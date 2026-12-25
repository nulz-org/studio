"""Local plugin installation, contract verification, and table refresh helpers."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox, QTableWidgetItem

from nulz.plugins.api import PLUGIN_API_VERSION, is_api_compatible
from nulz.plugins.sdk import (
    ContractReport,
    inspect_plugin_package,
    install_plugin_package,
    verify_plugin_contract,
)
from nulz.qt_ui.dialogs._plugins_dialog_ui import (
    _CORE_PROTECTED_PLUGIN_ID,
    format_catalog_details,
    format_installed_row,
    format_plugin_details,
)
from nulz.qt_ui.services import resolve_dialog_service

if TYPE_CHECKING:
    from nulz.plugins.host import PluginRecord
    from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog


def refresh_dialog_tables(dlg: PluginManagerDialog, *, select_id: str | None = None) -> None:
    prev_sel = select_id
    if prev_sel is None:
        cur = dlg.selected_record()
        prev_sel = cur.plugin_id if cur is not None else None

    dlg._records = list(dlg._host.statuses())  # noqa: SLF001
    loaded_n = sum(1 for r in dlg._records if r.state == "loaded")  # noqa: SLF001
    disabled_n = sum(1 for r in dlg._records if r.state == "disabled")  # noqa: SLF001
    broken_n = sum(1 for r in dlg._records if r.state in {"failed", "incompatible"})  # noqa: SLF001
    dlg.summary_label.setText(
        f"Plugin API v{dlg._host.api_version} (frozen v{PLUGIN_API_VERSION}) · "  # noqa: SLF001
        f"{loaded_n} loaded, {disabled_n} disabled, {broken_n} failed/incompatible · "
        f"Plugins folder: {dlg._plugins_dir}"  # noqa: SLF001
    )

    dlg.table.setRowCount(len(dlg._records))  # noqa: SLF001
    selected_row = -1
    installed_ids: set[str] = set()
    for row, rec in enumerate(dlg._records):  # noqa: SLF001
        pid_norm = rec.plugin_id.strip().lower()
        installed_ids.add(pid_norm)
        cols = format_installed_row(rec, dlg._update_info_by_id.get(pid_norm))  # noqa: SLF001
        for col, text in enumerate(cols):
            item = QTableWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, rec.plugin_id)
            dlg.table.setItem(row, col, item)
        if prev_sel is not None and pid_norm == prev_sel.strip().lower():
            selected_row = row

    if selected_row >= 0:
        dlg.table.selectRow(selected_row)
    elif dlg._records:  # noqa: SLF001
        dlg.table.selectRow(0)

    dlg.tabs.setTabText(0, f"Installed ({len(dlg._records)})")  # noqa: SLF001
    refresh_catalog_table(dlg, installed_ids)
    sync_selection_details(dlg)
    sync_catalog_details(dlg)


def refresh_catalog_table(dlg: PluginManagerDialog, installed_ids: set[str]) -> None:
    prev_entry = dlg.selected_catalog_entry()
    prev_cat_id = prev_entry.plugin_id if prev_entry is not None else None
    dlg._available_entries = [  # noqa: SLF001
        entry
        for entry in dlg._catalog  # noqa: SLF001
        if entry.plugin_id.strip().lower() not in installed_ids
    ]
    dlg.catalog_table.setRowCount(len(dlg._available_entries))  # noqa: SLF001
    sel_row = -1
    for row, entry in enumerate(dlg._available_entries):  # noqa: SLF001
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
            dlg.catalog_table.setItem(row, col, item)
        if prev_cat_id is not None and entry.plugin_id == prev_cat_id:
            sel_row = row
    if sel_row >= 0:
        dlg.catalog_table.selectRow(sel_row)
    elif dlg._available_entries:  # noqa: SLF001
        dlg.catalog_table.selectRow(0)
    dlg.tabs.setTabText(1, f"Catalog ({len(dlg._available_entries)} available)")  # noqa: SLF001


def sync_selection_details(dlg: PluginManagerDialog) -> None:
    dlg._sync_global_action_buttons()  # noqa: SLF001
    rec = dlg.selected_record()
    if rec is None:
        dlg.details_box.clear()
        dlg.toggle_btn.setEnabled(False)
        dlg.verify_btn.setEnabled(False)
        dlg.remove_btn.setEnabled(False)
        dlg.update_selected_btn.setEnabled(False)
        return

    pid_norm = rec.plugin_id.strip().lower()
    upd = dlg._update_info_by_id.get(pid_norm)  # noqa: SLF001
    is_cli_disabled = pid_norm in dlg._cli_disabled  # noqa: SLF001
    dlg.details_box.setPlainText(format_plugin_details(rec, upd, is_cli_disabled=is_cli_disabled))

    is_protected = rec.plugin_id == _CORE_PROTECTED_PLUGIN_ID
    can_toggle = (
        (not dlg._busy)  # noqa: SLF001
        and (not is_protected)
        and (not is_cli_disabled)
        and rec.state in {"loaded", "disabled"}
    )
    dlg.toggle_btn.setEnabled(can_toggle)
    dlg.toggle_btn.setText("Enable" if rec.state == "disabled" else "Disable")
    dlg.verify_btn.setEnabled(
        (not dlg._busy)  # noqa: SLF001
        and (bool(rec.source_path) or dlg._host.get_plugin(rec.plugin_id) is not None)  # noqa: SLF001
    )
    dlg.remove_btn.setEnabled((not dlg._busy) and dlg._is_managed_external(rec))  # noqa: SLF001
    can_update = (
        (not dlg._busy)  # noqa: SLF001
        and dlg._is_managed_external(rec)  # noqa: SLF001
        and upd is not None
        and upd.status == "update_available"
    )
    dlg.update_selected_btn.setEnabled(can_update)


def sync_catalog_details(dlg: PluginManagerDialog) -> None:
    entry = dlg.selected_catalog_entry()
    if entry is None:
        if not dlg._available_entries:  # noqa: SLF001
            dlg.catalog_details_box.setPlainText(
                "All plugins in the catalog are already installed."
            )
        else:
            dlg.catalog_details_box.clear()
        dlg.install_catalog_btn.setEnabled(False)
        return

    text, compatible = format_catalog_details(entry, dlg._host.api_version)  # noqa: SLF001
    dlg.catalog_details_box.setPlainText(text)
    dlg.install_catalog_btn.setEnabled(
        (not dlg._busy) and compatible and bool(entry.github_repo)  # noqa: SLF001
    )


def _format_local_install_status(
    dlg: PluginManagerDialog,
    manifest: object,
    folder_name: str,
    rec: PluginRecord | None,
) -> str:
    pid = str(getattr(manifest, "plugin_id", ""))
    name = str(getattr(manifest, "name", pid))
    version = str(getattr(manifest, "version", ""))
    if rec is not None and rec.state == "loaded":
        if rec.ui_error:
            return f"Installed {name} v{version} ({folder_name}), but UI failed: {rec.ui_error}"
        return f"Installed and loaded {name} v{version} ({folder_name})."
    if rec is not None and rec.state == "disabled" and pid in dlg._cli_disabled:  # noqa: SLF001
        return f"Installed {pid!r}, currently disabled via CLI (--disable-plugin) for this session."
    if rec is not None:
        detail = rec.error or rec.ui_error or rec.state
        return f"Installed {pid!r}, state={rec.state}: {detail}"
    return f"Installed {name} v{version}."


def _validate_local_manifest(dlg: PluginManagerDialog, src: Path) -> str:
    inspected_manifest, _ = inspect_plugin_package(src)
    if (
        inspected_manifest.plugin_id == _CORE_PROTECTED_PLUGIN_ID
        or dlg._host.is_builtin_plugin(inspected_manifest.plugin_id)  # noqa: SLF001
    ):
        raise ValueError(
            f"plugin ID {inspected_manifest.plugin_id!r} is reserved by a built-in plugin"
        )
    if not is_api_compatible(inspected_manifest.api_version, dlg._host.api_version):  # noqa: SLF001
        raise ValueError(
            f"plugin {inspected_manifest.plugin_id!r} requires Plugin API "
            f"{inspected_manifest.api_version}, incompatible with host API "
            f"{dlg._host.api_version}"  # noqa: SLF001
        )
    return inspected_manifest.plugin_id


def install_from_path_flow(
    dlg: PluginManagerDialog,
    source: Path | str,
    *,
    overwrite: bool = False,
) -> tuple[bool, str]:
    src = Path(source)
    unloaded_before_install = False
    try:
        inspected_id = _validate_local_manifest(dlg, src)
        if overwrite and dlg._host.get_plugin(inspected_id) is not None:  # noqa: SLF001
            dlg._host.unload_plugin(inspected_id)  # noqa: SLF001
            unloaded_before_install = True
        installed_path, manifest = install_plugin_package(
            src,
            dlg._plugins_dir,  # noqa: SLF001
            overwrite=overwrite,
            api_version=dlg._host.api_version,  # noqa: SLF001
        )
    except Exception as exc:  # noqa: BLE001
        if unloaded_before_install:
            dlg._reload_host()  # noqa: SLF001
        msg = f"Plugin install rejected: {exc}"
        dlg.status_label.setText(msg)
        dlg.refresh()
        return False, msg

    pid = str(getattr(manifest, "plugin_id", ""))
    dlg._disabled.discard(pid)  # noqa: SLF001
    dlg._enabled.add(pid)  # noqa: SLF001
    dlg._update_info_by_id.pop(pid, None)  # noqa: SLF001
    dlg._host.unload_plugin(pid)  # noqa: SLF001
    dlg._persist_toggle_state()  # noqa: SLF001
    dlg._reload_host()  # noqa: SLF001
    rec = dlg._host.status(pid)  # noqa: SLF001
    msg = _format_local_install_status(dlg, manifest, installed_path.name, rec)
    dlg.status_label.setText(msg)
    dlg.refresh(select_id=pid)
    return True, msg


def interactive_install_path(dlg: PluginManagerDialog, path: Path) -> None:
    ok, msg = dlg.install_from_path(path, overwrite=False)
    if not ok and "already installed" in msg:
        ans = QMessageBox.question(
            dlg,
            "Overwrite Plugin",
            f"{msg}\n\nReplace the existing installed plugin?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        ok, msg = dlg.install_from_path(path, overwrite=True)
    if not ok:
        QMessageBox.warning(dlg, "Plugin Install Failed", msg)


def browse_install_zip(dlg: PluginManagerDialog) -> None:
    if dlg._busy:  # noqa: SLF001
        return
    start_dir = dlg._get_dir("plugins") if dlg._get_dir is not None else ""  # noqa: SLF001
    chosen, _ = resolve_dialog_service(dlg, getattr(dlg, "_dialogs", None)).open_file(
        dlg,
        "Install Plugin Archive",
        start_dir,
        "Plugin Archives (*.zip);;All files (*)",
    )
    if not chosen:
        return
    if dlg._remember_dir is not None:  # noqa: SLF001
        dlg._remember_dir("plugins", chosen)  # noqa: SLF001
    interactive_install_path(dlg, Path(chosen))


def browse_install_dir(dlg: PluginManagerDialog) -> None:
    if dlg._busy:  # noqa: SLF001
        return
    start_dir = dlg._get_dir("plugins") if dlg._get_dir is not None else ""  # noqa: SLF001
    chosen = resolve_dialog_service(dlg, getattr(dlg, "_dialogs", None)).select_directory(
        dlg, "Install Plugin Directory", start_dir
    )
    if not chosen:
        return
    if dlg._remember_dir is not None:  # noqa: SLF001
        dlg._remember_dir("plugins", chosen)  # noqa: SLF001
    interactive_install_path(dlg, Path(chosen))


def verify_selected_plugin_flow(dlg: PluginManagerDialog) -> ContractReport | None:
    rec = dlg.selected_record()
    if rec is None:
        return None
    target = rec.source_path or dlg._host.get_plugin(rec.plugin_id)  # noqa: SLF001
    if target is None:
        return None
    report = verify_plugin_contract(target, api_version=dlg._host.api_version)  # noqa: SLF001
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
        dlg.details_box.setPlainText("\n".join(detail_lines))
    dlg.status_label.setText(summary)
    return report
