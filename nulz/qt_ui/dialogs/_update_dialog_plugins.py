"""Unified updates table, selection details, skip handling, and plugin queue for UpdateDialog."""

from __future__ import annotations

import dataclasses
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QTableWidgetItem

from nulz import PRODUCT_NAME
from nulz.plugins.catalog import (
    PluginCatalogCancelledError,
    PluginInstallResult,
    PluginUpdateInfo,
    VerifiedPluginPackage,
    apply_verified_plugin,
    download_and_verify_plugin,
    resolve_installed_plugin_entry,
)
from nulz.qt_ui.dialogs._update_dialog_ui import (
    _format_bytes,
    _safe_emit,
    suspend_dialog_layout_resize,
)
from nulz.updater import (
    ReleaseInfo,
    UpdateError,
    check_install_safety,
    check_plugin_install_safety,
    extract_changelog_markdown,
    is_allowed_web_host,
    validate_https_url,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.qt_ui.dialogs.update_dialog import UpdateDialog

APP_ROW_KEY: tuple[str, str] = ("app", "__app__")

_STATIC_STATUS_LABELS: dict[str, str] = {
    "up_to_date": "Up to date",
    "incompatible": "Incompatible API",
}


def format_plugin_available_label(info: PluginUpdateInfo) -> str:
    if info.status == "update_available":
        if (
            info.installed_version == info.latest_version
            and info.release is not None
            and info.release.tag_name
        ):
            return f"v{info.latest_version} ({info.release.tag_name})"
        return f"v{info.latest_version}" if info.latest_version else "--"
    if info.latest_version:
        return f"v{info.latest_version}"
    return "--"


def format_plugin_status_label(info: PluginUpdateInfo, *, has_verified: bool) -> str:
    if info.status != "update_available":
        return _STATIC_STATUS_LABELS.get(info.status, "Error")
    if info.skipped:
        return "Skipped"
    if has_verified:
        return "Ready to apply"
    if len(info.releases_between) > 1:
        return f"Update ({len(info.releases_between)} builds)"
    return "Update available"


def _format_app_row(dlg: UpdateDialog) -> tuple[str, str, str, str, str]:
    installed = f"v{dlg._client.current_version}"  # noqa: SLF001
    res = dlg._result  # noqa: SLF001
    latest = res.latest if res is not None else None
    avail = f"v{latest.version}" if latest is not None else "--"
    if dlg._verified_download is not None:  # noqa: SLF001
        status = "Ready to install"
    elif res is None:
        status = "Checking..." if dlg._checking else "Not checked"  # noqa: SLF001
    elif not res.update_available or latest is None:
        status = "Up to date"
    elif res.skipped:
        status = "Skipped"
    elif len(res.releases_between) > 1:
        status = f"Update ({len(res.releases_between)} releases)"
    else:
        status = "Update available"
    return (PRODUCT_NAME, "App", installed, avail, status)


def ordered_plugin_updates(dlg: UpdateDialog) -> list[PluginUpdateInfo]:
    return sorted(
        dlg._plugin_updates.values(),  # noqa: SLF001
        key=lambda item: (
            0 if item.status == "update_available" else (1 if item.status == "error" else 2),
            (item.display_name or item.plugin_id).lower(),
        ),
    )


def selected_item_key(dlg: UpdateDialog) -> tuple[str, str]:
    """Return ``('app', '__app__')`` or ``('plugin', plugin_id)`` for the selected row."""
    if dlg.updates_section.isHidden() or not dlg._table_rows:  # noqa: SLF001
        return APP_ROW_KEY
    row = dlg.updates_table.currentRow()
    if 0 <= row < len(dlg._table_rows):  # noqa: SLF001
        return dlg._table_rows[row]  # noqa: SLF001
    return dlg._table_rows[0]  # noqa: SLF001


def selected_plugin_info(dlg: UpdateDialog) -> PluginUpdateInfo | None:
    kind, item_id = selected_item_key(dlg)
    if kind != "plugin":
        return None
    return dlg._plugin_updates.get(item_id)  # noqa: SLF001


def select_table_item(dlg: UpdateDialog, target_key: tuple[str, str]) -> bool:
    """Select the table row matching ``target_key`` if present."""
    for idx, row_key in enumerate(dlg._table_rows):  # noqa: SLF001
        if row_key == target_key:
            dlg.updates_table.selectRow(idx)
            return True
    return False


def _default_selection_key(
    dlg: UpdateDialog,
    ordered_plugins: Sequence[PluginUpdateInfo],
) -> tuple[str, str]:
    res = dlg._result  # noqa: SLF001
    if res is not None and res.update_available and not res.skipped:
        return APP_ROW_KEY
    for info in ordered_plugins:
        if info.status == "update_available" and not info.skipped:
            return ("plugin", info.plugin_id.strip().lower())
    for info in ordered_plugins:
        if info.status == "update_available":
            return ("plugin", info.plugin_id.strip().lower())
    return APP_ROW_KEY


def refresh_updates_table(
    dlg: UpdateDialog,
    *,
    select_key: tuple[str, str] | None = None,
) -> None:
    """Rebuild the unified App + Plugins table while preserving user selection."""
    ordered = ordered_plugin_updates(dlg)
    dlg._plugin_rows = ordered  # noqa: SLF001
    if not ordered:
        dlg._table_rows = []  # noqa: SLF001
        with QSignalBlocker(dlg.updates_table):
            dlg.updates_table.setRowCount(0)
        dlg.updates_section.hide()
        return

    prev_key = select_key
    if prev_key is None and dlg._table_rows:  # noqa: SLF001
        cur = selected_item_key(dlg)
        prev_key = cur

    rows_meta: list[tuple[tuple[str, str], tuple[str, str, str, str, str]]] = [
        (APP_ROW_KEY, _format_app_row(dlg))
    ]
    for info in ordered:
        pid = info.plugin_id.strip().lower()
        name = info.display_name or info.plugin_id
        installed_lbl = f"v{info.installed_version}" if info.installed_version else "--"
        if info.installed_tag and info.installed_version == info.latest_version:
            installed_lbl = f"v{info.installed_version} ({info.installed_tag})"
        avail_lbl = format_plugin_available_label(info)
        status_lbl = format_plugin_status_label(
            info,
            has_verified=(pid in dlg._verified_plugin_packages),  # noqa: SLF001
        )
        rows_meta.append((("plugin", pid), (name, "Plugin", installed_lbl, avail_lbl, status_lbl)))

    dlg._table_rows = [k for k, _ in rows_meta]  # noqa: SLF001
    target_key = prev_key if (prev_key in dlg._table_rows) else _default_selection_key(dlg, ordered)  # noqa: SLF001
    target_row = 0
    with QSignalBlocker(dlg.updates_table):
        dlg.updates_table.setRowCount(len(rows_meta))
        for row_idx, (row_key, cols) in enumerate(rows_meta):
            for col_idx, text in enumerate(cols):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, row_key)
                dlg.updates_table.setItem(row_idx, col_idx, item)
            if row_key == target_key:
                target_row = row_idx
        dlg.updates_table.selectRow(target_row)
    dlg.updates_section.show()


def _set_notes_content(
    dlg: UpdateDialog,
    text: str,
    *,
    markdown: bool = True,
    context_key: tuple[str, str] = APP_ROW_KEY,
) -> None:
    dlg.notes_browser.set_notes_content(text, markdown=markdown, context_key=context_key)


def _render_app_asset_label(dlg: UpdateDialog, release: ReleaseInfo | None) -> None:
    if release is None:
        dlg.asset_label.setText("")
        dlg.asset_label.hide()
        return
    if release.platform_asset is None:
        dlg.asset_label.setText(
            f"No packaged installer available for {dlg._client.platform_target.label}. "  # noqa: SLF001
            "Use Release Page to view available downloads."
        )
        dlg.asset_label.show()
        return
    if release.checksums_asset is None:
        dlg.asset_label.setText(
            "Release checksum manifest is missing; automatic install is unavailable."
        )
        dlg.asset_label.show()
        return
    dlg.asset_label.setText("")
    dlg.asset_label.hide()


def _render_app_details(dlg: UpdateDialog, *, table_visible: bool, busy: bool) -> None:
    res = dlg._result  # noqa: SLF001
    rel = res.latest if res is not None else None
    has_update = bool(res is not None and res.update_available and rel is not None)
    already_skipped = bool(res is not None and res.skipped)
    applying_any = dlg._installing or dlg._plugin_applying  # noqa: SLF001

    if res is not None and rel is not None and res.update_available:
        pre = " [pre-release]" if rel.prerelease else ""
        dlg.details_header_label.setText(f"Release Notes \u00b7 {PRODUCT_NAME} v{rel.version}{pre}")
        changelog = res.changelog_markdown or extract_changelog_markdown(rel.body)
        _set_notes_content(dlg, changelog)
        _render_app_asset_label(dlg, rel)
    else:
        _render_app_asset_label(dlg, None)
        if table_visible:
            if res is None:
                dlg.details_header_label.setText(f"{PRODUCT_NAME} v{dlg._client.current_version}")  # noqa: SLF001
                _set_notes_content(
                    dlg,
                    "Click Check Again to check for application updates.",
                    markdown=False,
                )
            else:
                dlg.details_header_label.setText(f"{PRODUCT_NAME} v{res.current_version}")
                _set_notes_content(
                    dlg,
                    f"{PRODUCT_NAME} v{res.current_version} is up to date.",
                    markdown=False,
                )
        else:
            dlg.details_header_label.setText("")
            _set_notes_content(dlg, "")

    show_page = bool(not dlg._checking and has_update and rel is not None and rel.html_url)  # noqa: SLF001
    show_skip = bool(has_update and not already_skipped and not busy)
    dlg.open_page_btn.setVisible(show_page)
    dlg.open_page_btn.setEnabled(not applying_any)
    dlg.skip_btn.setText("Skip Version")
    dlg.skip_btn.setVisible(show_skip)
    dlg.skip_btn.setEnabled(not busy)
    dlg.details_bar.setVisible(
        table_visible or show_page or show_skip or not dlg.notes_browser.isHidden()
    )


def _render_plugin_details(
    dlg: UpdateDialog,
    info: PluginUpdateInfo,
    *,
    busy: bool,
) -> None:
    name = info.display_name or info.plugin_id
    plugin_key = ("plugin", info.plugin_id.strip().lower())
    is_updatable = info.status == "update_available"
    applying_any = dlg._installing or dlg._plugin_applying  # noqa: SLF001
    _render_app_asset_label(dlg, None)

    if is_updatable:
        avail_lbl = format_plugin_available_label(info)
        dlg.details_header_label.setText(f"Release Notes \u00b7 {name} {avail_lbl}")
        changelog = info.changelog_markdown or (
            extract_changelog_markdown(info.release.notes) if info.release is not None else ""
        )
        if changelog:
            _set_notes_content(dlg, changelog, context_key=plugin_key)
        else:
            _set_notes_content(
                dlg,
                f"{name} {avail_lbl} is ready to update.",
                markdown=False,
                context_key=plugin_key,
            )
    elif info.status in {"error", "incompatible"}:
        dlg.details_header_label.setText(f"Details \u00b7 {name}")
        _set_notes_content(
            dlg,
            info.error or f"{name}: {info.status}",
            markdown=False,
            context_key=plugin_key,
        )
    else:
        dlg.details_header_label.setText(f"{name} v{info.installed_version}")
        _set_notes_content(
            dlg,
            f"{name} v{info.installed_version} is up to date.",
            markdown=False,
            context_key=plugin_key,
        )

    show_page = bool(is_updatable and info.release is not None and info.release.html_url)
    show_skip = bool(is_updatable and not info.skipped and not busy)
    dlg.open_page_btn.setVisible(show_page)
    dlg.open_page_btn.setEnabled(not applying_any)
    dlg.skip_btn.setText("Skip")
    dlg.skip_btn.setVisible(show_skip)
    dlg.skip_btn.setEnabled(not busy)
    dlg.details_bar.show()


def sync_selected_details_ui(dlg: UpdateDialog, *, busy: bool) -> None:
    """Populate the single Release Notes pane and contextual Release Page / Skip controls."""
    table_visible = not dlg.updates_section.isHidden()
    kind, item_id = selected_item_key(dlg)
    if kind == "plugin":
        info = dlg._plugin_updates.get(item_id)  # noqa: SLF001
        if info is not None:
            _render_plugin_details(dlg, info, busy=busy)
            return
    _render_app_details(dlg, table_visible=table_visible, busy=busy)


def open_selected_release_page(dlg: UpdateDialog) -> None:
    kind, _item_id = selected_item_key(dlg)
    if kind == "plugin":
        info = selected_plugin_info(dlg)
        raw_url = info.release.html_url if (info is not None and info.release is not None) else ""
        label = "plugin release page URL"
    else:
        rel = dlg._result.latest if dlg._result is not None else None  # noqa: SLF001
        raw_url = rel.html_url if rel is not None else ""
        label = "release page URL"
    if not raw_url:
        return
    try:
        safe = validate_https_url(raw_url, host_allowed=is_allowed_web_host, label=label)
    except UpdateError:
        return
    parsed = QUrl(safe, QUrl.ParsingMode.StrictMode)
    if parsed.isValid():
        QDesktopServices.openUrl(parsed)


def skip_selected_plugin_update(dlg: UpdateDialog) -> None:
    if dlg._checking or dlg._is_busy_mutating():  # noqa: SLF001
        return
    info = selected_plugin_info(dlg)
    if info is None or info.status != "update_available" or info.release is None:
        return
    pid = info.plugin_id.strip().lower()
    dlg._verified_plugin_packages.pop(pid, None)  # noqa: SLF001
    dlg._skipped_plugin_releases[pid] = info.skip_key  # noqa: SLF001
    dlg._plugin_updates[pid] = dataclasses.replace(info, skipped=True)  # noqa: SLF001
    if dlg._on_save_skipped_plugin_releases is not None:  # noqa: SLF001
        dlg._on_save_skipped_plugin_releases(dict(dlg._skipped_plugin_releases))  # noqa: SLF001
    dlg._notify_plugin_updates_changed()  # noqa: SLF001
    refresh_updates_table(dlg, select_key=("plugin", pid))
    dlg._sync_ui_state()  # noqa: SLF001


def _apply_one_verified_plugin(
    dlg: UpdateDialog,
    verified: VerifiedPluginPackage,
) -> tuple[bool, PluginInstallResult | None, str]:
    if dlg._on_apply_verified_plugin is not None:  # noqa: SLF001
        return dlg._on_apply_verified_plugin(verified)  # noqa: SLF001
    if dlg._plugins_dir is None:  # noqa: SLF001
        return False, None, "Plugin directory is not configured."
    blockers = check_plugin_install_safety(dlg._safety_provider())  # noqa: SLF001
    if blockers:
        return False, None, "; ".join(blockers)
    try:
        tx = apply_verified_plugin(verified, dlg._plugins_dir, overwrite=True)  # noqa: SLF001
        return True, tx.commit(), ""
    except Exception as exc:  # noqa: BLE001
        return False, None, str(exc)


def start_plugin_updates_flow(
    dlg: UpdateDialog,
    plugin_ids: Sequence[str],
    *,
    continue_with_app: bool = False,
) -> bool:
    if dlg._checking or dlg._is_busy_mutating() or dlg._plugins_dir is None:  # noqa: SLF001
        return False
    ids = [
        pid
        for raw in plugin_ids
        if (pid := str(raw).strip().lower())
        and pid in dlg._plugin_updates  # noqa: SLF001
        and dlg._plugin_updates[pid].status == "update_available"  # noqa: SLF001
    ]
    if not ids:
        return False

    dlg._op_seq += 1  # noqa: SLF001
    dlg._cancel_event = threading.Event()  # noqa: SLF001
    dlg._plugin_update_queue = list(ids)  # noqa: SLF001
    dlg._update_all_include_app = bool(continue_with_app)  # noqa: SLF001
    dlg._plugin_batch_total = len(ids)  # noqa: SLF001
    dlg._plugin_batch_done = 0  # noqa: SLF001
    dlg._plugin_batch_applied = []  # noqa: SLF001
    dlg._plugin_batch_deferred = []  # noqa: SLF001
    dlg._plugin_batch_errors = []  # noqa: SLF001
    dlg._plugin_downloading = True  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        dlg.cancel_dl_btn.setEnabled(True)
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(0)
        dlg.progress_bar.show()
        dlg.progress_detail.show()
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001
    advance_plugin_update_queue(dlg)
    return True


def _finish_plugin_update_batch(dlg: UpdateDialog, *, cancelled: bool = False) -> None:
    continue_app = bool(dlg._update_all_include_app)  # noqa: SLF001
    dlg._update_all_include_app = False  # noqa: SLF001
    dlg._plugin_downloading = False  # noqa: SLF001
    dlg._plugin_applying = False  # noqa: SLF001
    dlg._plugin_update_queue = []  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.hide()

        applied = dlg._plugin_batch_applied  # noqa: SLF001
        deferred = dlg._plugin_batch_deferred  # noqa: SLF001
        errors = dlg._plugin_batch_errors  # noqa: SLF001
        parts: list[str] = []
        if applied:
            parts.append("Updated: " + ", ".join(applied))
        if deferred:
            parts.append("Ready to apply once sessions stop: " + ", ".join(deferred))
        if errors:
            parts.append("Failed: " + "; ".join(errors))
        if cancelled:
            parts.append("Remaining downloads cancelled.")
        dlg.progress_detail.setText(" ".join(parts) if parts else "Plugin update finished.")
        dlg.progress_detail.show()
        dlg._notify_plugin_updates_changed()  # noqa: SLF001
        refresh_updates_table(dlg)
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001

    if continue_app and not cancelled and not errors and not deferred and not dlg._closed:  # noqa: SLF001
        select_table_item(dlg, APP_ROW_KEY)
        if dlg._verified_download is not None:  # noqa: SLF001
            if not check_install_safety(dlg._safety_provider()):  # noqa: SLF001
                dlg._launch_verified_download()  # noqa: SLF001
        else:
            dlg.start_download(auto_install=True)


def _handle_verified_plugin_on_gui(
    dlg: UpdateDialog,
    pid: str,
    verified: VerifiedPluginPackage,
) -> None:
    blockers = check_plugin_install_safety(dlg._safety_provider())  # noqa: SLF001
    if blockers:
        dlg._verified_plugin_packages[pid] = verified  # noqa: SLF001
        dlg._plugin_batch_deferred.append(f"{pid} v{verified.version}")  # noqa: SLF001
        return

    dlg._plugin_applying = True  # noqa: SLF001
    dlg.progress_bar.setRange(0, 0)
    dlg.progress_detail.setText(f"Applying {pid} v{verified.version}...")
    dlg._sync_ui_state()  # noqa: SLF001
    ok = False
    result: PluginInstallResult | None = None
    err = ""
    try:
        ok, result, err = _apply_one_verified_plugin(dlg, verified)
    except Exception as exc:  # noqa: BLE001
        ok, result, err = False, None, str(exc)
    finally:
        dlg._plugin_applying = False  # noqa: SLF001

    if ok and result is not None:
        dlg._verified_plugin_packages.pop(pid, None)  # noqa: SLF001
        prev = dlg._plugin_updates.get(pid)  # noqa: SLF001
        dlg._plugin_updates[pid] = PluginUpdateInfo(  # noqa: SLF001
            plugin_id=pid,
            installed_version=result.version,
            latest_version=result.version,
            status="up_to_date",
            github_repo=result.meta.github_repo,
            installed_tag=result.meta.release_tag,
            installed_sha256=result.sha256,
            display_name=result.manifest.name or (prev.display_name if prev else pid),
        )
        dlg._plugin_batch_applied.append(f"{pid} v{result.version}")  # noqa: SLF001
    else:
        if not check_plugin_install_safety(dlg._safety_provider()):  # noqa: SLF001
            dlg._verified_plugin_packages.pop(pid, None)  # noqa: SLF001
        dlg._plugin_batch_errors.append(f"{pid}: {err or 'apply failed'}")  # noqa: SLF001


def advance_plugin_update_queue(dlg: UpdateDialog) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        _finish_plugin_update_batch(dlg, cancelled=True)
        return
    while dlg._plugin_update_queue:  # noqa: SLF001
        pid = dlg._plugin_update_queue.pop(0)  # noqa: SLF001
        dlg._plugin_batch_done += 1  # noqa: SLF001
        cached = dlg._verified_plugin_packages.get(pid)  # noqa: SLF001
        if cached is not None:
            try:
                _handle_verified_plugin_on_gui(dlg, pid, cached)
            except Exception as exc:  # noqa: BLE001
                dlg._plugin_applying = False  # noqa: SLF001
                dlg._plugin_batch_errors.append(f"{pid}: {exc}")  # noqa: SLF001
            refresh_updates_table(dlg, select_key=("plugin", pid))
            if dlg._cancel_event.is_set():  # noqa: SLF001
                _finish_plugin_update_batch(dlg, cancelled=True)
                return
            continue
        _spawn_plugin_download_worker(dlg, pid)
        return
    _finish_plugin_update_batch(dlg, cancelled=False)


def _spawn_plugin_download_worker(dlg: UpdateDialog, pid: str) -> None:
    info = dlg._plugin_updates.get(pid)  # noqa: SLF001
    plugins_dir = dlg._plugins_dir  # noqa: SLF001
    if info is None or plugins_dir is None:
        dlg._plugin_batch_errors.append(f"{pid}: missing plugin metadata")  # noqa: SLF001
        advance_plugin_update_queue(dlg)
        return

    seq = dlg._op_seq  # noqa: SLF001
    cancel_ev = dlg._cancel_event  # noqa: SLF001
    signals = dlg._signals  # noqa: SLF001
    catalog = tuple(dlg._catalog_entries)  # noqa: SLF001
    urlopen_fn = dlg._plugin_urlopen_fn  # noqa: SLF001
    etag_cache = dlg._etag_cache  # noqa: SLF001
    host_api = dlg._host_api_version  # noqa: SLF001
    include_pre = dlg._channel == "prerelease"  # noqa: SLF001
    resolved_release = info.release
    step_label = (
        f"({dlg._plugin_batch_done}/{dlg._plugin_batch_total}) "  # noqa: SLF001
        if dlg._plugin_batch_total > 1  # noqa: SLF001
        else ""
    )
    dlg.progress_bar.setRange(0, 100)
    dlg.progress_bar.setValue(0)
    dlg.progress_detail.setText(f"Downloading {step_label}{pid} v{info.latest_version}...")
    dlg._sync_ui_state()  # noqa: SLF001

    def _progress(stage: str, done: int, total: int) -> None:
        if not cancel_ev.is_set():
            _safe_emit(signals.plugin_download_progress, seq, pid, stage, int(done), int(total))

    def _worker() -> None:
        try:
            entry, local_pre = resolve_installed_plugin_entry(pid, plugins_dir, catalog)
            verified = download_and_verify_plugin(
                entry,
                release=resolved_release,
                urlopen_fn=urlopen_fn,
                progress_cb=_progress,
                include_prereleases=include_pre or local_pre,
                host_api_version=host_api,
                cancel_event=cancel_ev,
                etag_cache=etag_cache,
            )
        except PluginCatalogCancelledError:
            _safe_emit(signals.plugin_download_cancelled, seq)
            return
        except Exception as exc:  # noqa: BLE001
            if cancel_ev.is_set():
                _safe_emit(signals.plugin_download_cancelled, seq)
            else:
                _safe_emit(signals.plugin_download_failed, seq, pid, str(exc))
            return
        if cancel_ev.is_set():
            _safe_emit(signals.plugin_download_cancelled, seq)
        else:
            _safe_emit(signals.plugin_download_finished, seq, pid, verified)

    threading.Thread(
        target=_worker,
        name=f"nulz-plugin-dl-{pid}",
        daemon=True,
    ).start()


def on_plugin_download_progress(
    dlg: UpdateDialog,
    seq: int,
    pid: str,
    stage: str,
    progress: tuple[object, object],
) -> None:
    if (
        dlg._closed  # noqa: SLF001
        or seq != dlg._op_seq  # noqa: SLF001
        or not dlg._plugin_downloading  # noqa: SLF001
        or dlg._cancel_event.is_set()  # noqa: SLF001
    ):
        return
    done, total = progress
    done_i = int(done) if isinstance(done, int) else 0
    total_i = int(total) if isinstance(total, int) else 0
    if stage == "download" and total_i > 0:
        pct = max(0, min(100, (done_i * 100) // total_i))
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(pct)
        dlg.progress_detail.setText(
            f"Downloading {pid}: {_format_bytes(done_i)} / {_format_bytes(total_i)} ({pct}%)..."
        )
    elif stage == "download":
        dlg.progress_bar.setRange(0, 0)
        dlg.progress_detail.setText(f"Downloading {pid}: {_format_bytes(done_i)}...")
    else:
        dlg.progress_bar.setRange(0, 0)
        dlg.progress_detail.setText(f"Verifying {pid} ({stage})...")


def on_plugin_download_finished(
    dlg: UpdateDialog,
    seq: int,
    pid: str,
    verified_obj: object,
) -> None:
    if dlg._closed or seq != dlg._op_seq or not dlg._plugin_downloading:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        _finish_plugin_update_batch(dlg, cancelled=True)
        return
    if isinstance(verified_obj, VerifiedPluginPackage):
        try:
            _handle_verified_plugin_on_gui(dlg, pid, verified_obj)
        except Exception as exc:  # noqa: BLE001
            dlg._plugin_applying = False  # noqa: SLF001
            dlg._plugin_batch_errors.append(f"{pid}: {exc}")  # noqa: SLF001
    else:
        dlg._plugin_batch_errors.append(f"{pid}: unexpected verification result")  # noqa: SLF001
    refresh_updates_table(dlg, select_key=("plugin", pid))
    advance_plugin_update_queue(dlg)


def on_plugin_download_failed(
    dlg: UpdateDialog,
    seq: int,
    pid: str,
    error_text: str,
) -> None:
    if dlg._closed or seq != dlg._op_seq or not dlg._plugin_downloading:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        _finish_plugin_update_batch(dlg, cancelled=True)
        return
    dlg._plugin_batch_errors.append(f"{pid}: {error_text}")  # noqa: SLF001
    advance_plugin_update_queue(dlg)


def on_plugin_download_cancelled(dlg: UpdateDialog, seq: int) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    _finish_plugin_update_batch(dlg, cancelled=True)
