"""UI builders, signals, and text formatters for PluginManagerDialog."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.plugins.api import is_api_compatible
from nulz.plugins.catalog import CatalogEntry, PluginUpdateInfo, read_install_meta
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.plugins.host import PluginRecord
    from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog

_CORE_PROTECTED_PLUGIN_ID = "core.workbench"

_STAGE_LABELS: dict[str, str] = {
    "checksums": "Fetching SHA256SUMS...",
    "download": "Downloading plugin archive...",
    "verify_sha256": "Verifying SHA-256 checksum...",
    "install": "Applying plugin...",
}


class _SignalEmitter(Protocol):
    def emit(self, *args: object) -> object: ...


def _safe_emit(sig: _SignalEmitter, *args: object) -> None:
    with contextlib.suppress(RuntimeError):
        sig.emit(*args)


class _CatalogWorkerSignals(QObject):
    """Unparented signal bridge forwarding background catalog/updater results to the GUI thread."""

    progress = Signal(int, str, int, int)
    install_downloaded = Signal(int, object, str)
    install_cancelled = Signal(int)
    update_check_finished = Signal(int, object, str)
    update_check_cancelled = Signal(int)
    update_downloaded = Signal(int, str, object, str)
    update_cancelled = Signal(int)
    catalog_refreshed = Signal(int, object)


def _format_bytes(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.1f} MB"


def _build_installed_actions(dlg: PluginManagerDialog, installed_tab: QWidget) -> QVBoxLayout:
    box = QVBoxLayout()
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(6)

    lifecycle_row = QHBoxLayout()
    lifecycle_row.setSpacing(8)
    dlg.toggle_btn = QPushButton("Disable", installed_tab)
    dlg.toggle_btn.clicked.connect(dlg._on_toggle_selected)  # noqa: SLF001
    lifecycle_row.addWidget(dlg.toggle_btn)

    dlg.remove_btn = QPushButton("Uninstall", installed_tab)
    dlg.remove_btn.clicked.connect(dlg._on_remove_selected)  # noqa: SLF001
    lifecycle_row.addWidget(dlg.remove_btn)

    lifecycle_row.addStretch(1)

    dlg.install_zip_btn = QPushButton("Install .zip...", installed_tab)
    dlg.install_zip_btn.clicked.connect(dlg._on_install_zip)  # noqa: SLF001
    lifecycle_row.addWidget(dlg.install_zip_btn)

    dlg.install_dir_btn = QPushButton("Install Folder...", installed_tab)
    dlg.install_dir_btn.clicked.connect(dlg._on_install_dir)  # noqa: SLF001
    lifecycle_row.addWidget(dlg.install_dir_btn)
    box.addLayout(lifecycle_row)

    updates_row = QHBoxLayout()
    updates_row.setSpacing(8)
    dlg.check_updates_btn = QPushButton("Check Plugin Updates", installed_tab)
    dlg.check_updates_btn.clicked.connect(dlg._on_check_updates)  # noqa: SLF001
    updates_row.addWidget(dlg.check_updates_btn)

    dlg.update_selected_btn = QPushButton("Update", installed_tab)
    dlg.update_selected_btn.setEnabled(False)
    dlg.update_selected_btn.clicked.connect(dlg._on_update_selected)  # noqa: SLF001
    updates_row.addWidget(dlg.update_selected_btn)

    dlg.update_all_btn = QPushButton("Update All", installed_tab)
    dlg.update_all_btn.setEnabled(False)
    dlg.update_all_btn.clicked.connect(dlg._on_update_all)  # noqa: SLF001
    updates_row.addWidget(dlg.update_all_btn)

    updates_row.addStretch(1)

    dlg.open_updates_btn = QPushButton("Software Updates...", installed_tab)
    dlg.open_updates_btn.clicked.connect(dlg._on_open_software_updates)  # noqa: SLF001
    dlg.open_updates_btn.setVisible(dlg._on_open_software_updates_cb is not None)  # noqa: SLF001
    updates_row.addWidget(dlg.open_updates_btn)
    box.addLayout(updates_row)
    return box


def build_installed_tab(dlg: PluginManagerDialog) -> QWidget:
    installed_tab = QWidget(dlg.tabs)
    inst_layout = QVBoxLayout(installed_tab)
    inst_layout.setContentsMargins(6, 8, 6, 6)
    inst_layout.setSpacing(8)

    dlg.table = QTableWidget(0, 8, installed_tab)
    dlg.table.setHorizontalHeaderLabels(
        ["Name", "Plugin ID", "Version", "Update", "API", "Origin", "State", "Capabilities"]
    )
    dlg.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    dlg.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    dlg.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    dlg.table.verticalHeader().setVisible(False)
    hdr = dlg.table.horizontalHeader()
    hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for col in range(1, 7):
        hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
    dlg.table.itemSelectionChanged.connect(dlg._sync_selection_details)  # noqa: SLF001
    inst_layout.addWidget(dlg.table, 3)

    dlg.details_box = QPlainTextEdit(installed_tab)
    dlg.details_box.setReadOnly(True)
    dlg.details_box.setMinimumHeight(110)
    dlg.details_box.setPlaceholderText(
        "Select a plugin to inspect metadata, capabilities, install provenance, and diagnostics."
    )
    inst_layout.addWidget(dlg.details_box, 1)

    inst_layout.addLayout(_build_installed_actions(dlg, installed_tab))
    set_ui_ids(
        (
            (dlg.table, "dialog.plugins.table"),
            (dlg.details_box, "dialog.plugins.details"),
            (dlg.toggle_btn, "dialog.plugins.toggle_btn"),
            (dlg.check_updates_btn, "dialog.plugins.check_updates_btn"),
            (dlg.update_selected_btn, "dialog.plugins.update_selected_btn"),
            (dlg.update_all_btn, "dialog.plugins.update_all_btn"),
            (dlg.open_updates_btn, "dialog.plugins.open_updates_btn"),
            (dlg.install_zip_btn, "dialog.plugins.install_zip_btn"),
            (dlg.install_dir_btn, "dialog.plugins.install_dir_btn"),
            (dlg.remove_btn, "dialog.plugins.remove_btn"),
        )
    )
    return installed_tab


def build_catalog_tab(dlg: PluginManagerDialog) -> QWidget:
    catalog_tab = QWidget(dlg.tabs)
    cat_layout = QVBoxLayout(catalog_tab)
    cat_layout.setContentsMargins(6, 8, 6, 6)
    cat_layout.setSpacing(8)

    dlg.catalog_hint_label = QLabel(
        "Install verified external plugins from the catalog with automatic SHA-256 "
        "verification and transactional hot-reload.",
        catalog_tab,
    )
    dlg.catalog_hint_label.setWordWrap(True)
    dlg.catalog_hint_label.setProperty("role", "muted")
    cat_layout.addWidget(dlg.catalog_hint_label)

    dlg.catalog_table = QTableWidget(0, 6, catalog_tab)
    dlg.catalog_table.setHorizontalHeaderLabels(
        ["Name", "Plugin ID", "API", "Capabilities", "Tags", "Description"]
    )
    dlg.catalog_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    dlg.catalog_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    dlg.catalog_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    dlg.catalog_table.verticalHeader().setVisible(False)
    chdr = dlg.catalog_table.horizontalHeader()
    for col in range(5):
        chdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
    chdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
    dlg.catalog_table.itemSelectionChanged.connect(dlg._sync_catalog_details)  # noqa: SLF001
    cat_layout.addWidget(dlg.catalog_table, 3)

    dlg.catalog_details_box = QPlainTextEdit(catalog_tab)
    dlg.catalog_details_box.setReadOnly(True)
    dlg.catalog_details_box.setMinimumHeight(110)
    dlg.catalog_details_box.setPlaceholderText(
        "Select a catalog plugin to inspect its repository, capabilities, tags, and homepage."
    )
    cat_layout.addWidget(dlg.catalog_details_box, 1)

    cat_actions = QHBoxLayout()
    dlg.install_catalog_btn = QPushButton("Install && Enable", catalog_tab)
    dlg.install_catalog_btn.setProperty("accent", "true")
    dlg.install_catalog_btn.setEnabled(False)
    dlg.install_catalog_btn.clicked.connect(dlg._on_install_from_catalog)  # noqa: SLF001
    cat_actions.addWidget(dlg.install_catalog_btn)
    cat_actions.addStretch(1)
    cat_layout.addLayout(cat_actions)
    set_ui_ids(
        (
            (dlg.catalog_table, "dialog.plugins.catalog_table"),
            (dlg.catalog_details_box, "dialog.plugins.catalog_details"),
            (dlg.install_catalog_btn, "dialog.plugins.install_catalog_btn"),
        )
    )
    return catalog_tab


def format_update_cell(upd: PluginUpdateInfo | None) -> str:
    if upd is None:
        return "--"
    if upd.status == "update_available":
        if (
            upd.installed_version == upd.latest_version
            and upd.release is not None
            and upd.release.tag_name
        ):
            return f"Update ({upd.release.tag_name})"
        return f"v{upd.latest_version} available"
    if upd.status == "up_to_date":
        return "Up to date"
    if upd.status == "incompatible":
        return "Incompatible API"
    return "Check error"


def format_installed_row(
    rec: PluginRecord,
    upd: PluginUpdateInfo | None,
) -> tuple[str, str, str, str, str, str, str, str]:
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
    state_txt = (
        "Loaded (UI error)" if (rec.state == "loaded" and rec.ui_error) else rec.state.capitalize()
    )
    upd_txt = format_update_cell(upd)
    caps = (
        ", ".join(
            sorted(
                set(m.capabilities if m is not None else ()) | set(rec.owned_capabilities.keys())
            )
        )
        or "--"
    )
    return (name, rec.plugin_id, ver, upd_txt, api, origin, state_txt, caps)


def _append_manifest_lines(lines: list[str], rec: PluginRecord) -> None:
    m = rec.manifest
    if m is None:
        return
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


def _append_provenance_lines(lines: list[str], rec: PluginRecord) -> None:
    if not (rec.source_path and Path(rec.source_path).is_dir()):
        return
    meta = read_install_meta(rec.source_path)
    if meta is None:
        return
    prov_parts = [f"source={meta.source}"]
    if meta.github_repo:
        prov_parts.append(f"repo={meta.github_repo}")
    if meta.release_tag:
        prov_parts.append(f"release={meta.release_tag}")
    if meta.sha256:
        prov_parts.append(f"sha256={meta.sha256[:12]}...")
    lines.append("Install metadata: " + ", ".join(prov_parts))


def _append_update_lines(lines: list[str], upd: PluginUpdateInfo | None) -> None:
    if upd is None:
        return
    if upd.status == "update_available":
        if (
            upd.installed_version == upd.latest_version
            and upd.release is not None
            and upd.release.tag_name
        ):
            lines.append(f"Update available: v{upd.latest_version} ({upd.release.tag_name})")
        else:
            lines.append(f"Update available: v{upd.installed_version} -> v{upd.latest_version}")
    elif upd.status == "up_to_date":
        lines.append(f"Update status: Up to date (v{upd.installed_version})")
    elif upd.status == "incompatible":
        lines.append(f"Update status: {upd.error or 'Requires newer application API'}")
    elif upd.error:
        lines.append(f"Update check error: {upd.error}")


def format_plugin_details(
    rec: PluginRecord,
    upd: PluginUpdateInfo | None,
    *,
    is_cli_disabled: bool,
) -> str:
    lines: list[str] = [
        f"Plugin ID: {rec.plugin_id}",
        f"State: {rec.state}",
        f"Source: {rec.source}",
    ]
    if rec.source_path:
        lines.append(f"Path: {rec.source_path}")
    _append_manifest_lines(lines, rec)
    _append_provenance_lines(lines, rec)
    _append_update_lines(lines, upd)
    if rec.owned_capabilities:
        owned_parts = [
            f"{kind}: {', '.join(keys)}" for kind, keys in sorted(rec.owned_capabilities.items())
        ]
        lines.append("Registered: " + " | ".join(owned_parts))
    if is_cli_disabled:
        lines.append("CLI override: disabled via --disable-plugin for this session")
    if rec.error:
        lines.append(f"Core error: {rec.error}")
    if rec.ui_error:
        lines.append(f"UI error: {rec.ui_error}")
    return "\n".join(lines)


def format_catalog_details(entry: CatalogEntry, host_api_version: str) -> tuple[str, bool]:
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
    compatible = entry.has_compatible_api_version(host_api_version)
    if not compatible:
        lines.append(
            f"Incompatible: requires Plugin API {entry.min_api_version()}, "
            f"host is {host_api_version}"
        )
    elif not is_api_compatible(entry.api_version, host_api_version):
        lines.append(
            f"Note: latest releases target Plugin API {entry.api_version}; "
            f"will select the newest release compatible with host API {host_api_version}"
        )
    return "\n".join(lines), compatible
