"""Installed plugin updates table, changelogs, skip handling, and apply for UpdateDialog."""

from __future__ import annotations

import dataclasses
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QTableWidgetItem, QVBoxLayout

from nulz.plugins.catalog import (
    PluginCatalogCancelledError,
    PluginInstallResult,
    PluginUpdateInfo,
    VerifiedPluginPackage,
    apply_verified_plugin,
    download_and_verify_plugin,
    resolve_installed_plugin_entry,
)
from nulz.qt_ui.dialogs._update_dialog_ui import _format_bytes, _safe_emit
from nulz.updater import (
    UpdateError,
    check_plugin_install_safety,
    extract_changelog_markdown,
    is_allowed_web_host,
    validate_https_url,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.qt_ui.dialogs.update_dialog import UpdateDialog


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


_STATIC_STATUS_LABELS: dict[str, str] = {
    "up_to_date": "Up to date",
    "incompatible": "Incompatible API",
}


def format_plugin_status_label(info: PluginUpdateInfo, *, has_verified: bool) -> str:
    if info.status != "update_available":
        return _STATIC_STATUS_LABELS.get(info.status, "Error")
    if has_verified:
        return "Ready to apply"
    if info.skipped:
        return "Skipped"
    if len(info.releases_between) > 1:
        return f"Update ({len(info.releases_between)} builds)"
    return "Update available"


def selected_plugin_info(dlg: UpdateDialog) -> PluginUpdateInfo | None:
    row = dlg.plugin_table.currentRow()
    if 0 <= row < len(dlg._plugin_rows):  # noqa: SLF001
        return dlg._plugin_rows[row]  # noqa: SLF001
    return None


def refresh_plugin_updates_ui(dlg: UpdateDialog, *, select_pid: str | None = None) -> None:
    prev_sel = select_pid
    if prev_sel is None:
        cur = selected_plugin_info(dlg)
        prev_sel = cur.plugin_id if cur is not None else None

    ordered = sorted(
        dlg._plugin_updates.values(),  # noqa: SLF001
        key=lambda item: (
            0 if item.status == "update_available" else (1 if item.status == "error" else 2),
            (item.display_name or item.plugin_id).lower(),
        ),
    )
    dlg._plugin_rows = ordered  # noqa: SLF001
    if not ordered:
        dlg.plugin_table.setRowCount(0)
        dlg.plugin_notes_browser.clear()
        dlg.plugin_notes_browser.hide()
        dlg.plugin_section.hide()
        return

    avail_n = sum(1 for u in ordered if u.status == "update_available")
    if avail_n > 0:
        dlg.plugin_header_label.setText(
            f"Installed Plugins ({avail_n} update{'s' if avail_n != 1 else ''} available)"
        )
    else:
        dlg.plugin_header_label.setText(
            f"Installed Plugins ({len(ordered)} checked \u00b7 all up to date)"
        )

    dlg.plugin_table.setRowCount(len(ordered))
    sel_row = -1
    for row, info in enumerate(ordered):
        name = info.display_name or info.plugin_id
        installed_lbl = f"v{info.installed_version}" if info.installed_version else "--"
        if info.installed_tag and info.installed_version == info.latest_version:
            installed_lbl = f"v{info.installed_version} ({info.installed_tag})"
        avail_lbl = format_plugin_available_label(info)
        status_lbl = format_plugin_status_label(
            info,
            has_verified=(info.plugin_id.lower() in dlg._verified_plugin_packages),  # noqa: SLF001
        )
        for col, text in enumerate((name, installed_lbl, avail_lbl, status_lbl)):
            item = QTableWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, info.plugin_id)
            dlg.plugin_table.setItem(row, col, item)
        if prev_sel is not None and info.plugin_id.lower() == prev_sel.lower():
            sel_row = row

    if sel_row >= 0:
        dlg.plugin_table.selectRow(sel_row)
    else:
        dlg.plugin_table.selectRow(0)
    dlg.plugin_section.show()
    sync_plugin_selection_ui(dlg)


def sync_plugin_selection_ui(dlg: UpdateDialog) -> None:
    info = selected_plugin_info(dlg)
    busy = (
        dlg._checking  # noqa: SLF001
        or dlg._downloading  # noqa: SLF001
        or dlg._installing  # noqa: SLF001
        or dlg._plugin_downloading  # noqa: SLF001
        or dlg._plugin_applying  # noqa: SLF001
    )
    plugin_blockers = check_plugin_install_safety(dlg._safety_provider())  # noqa: SLF001

    updatable = [u for u in dlg._plugin_rows if u.status == "update_available"]  # noqa: SLF001
    dlg.plugin_update_all_btn.setText(
        f"Update All Plugins ({len(updatable)})" if updatable else "Update All Plugins"
    )
    dlg.plugin_update_all_btn.setEnabled((not busy) and bool(updatable))

    if info is None:
        dlg.plugin_notes_browser.clear()
        dlg.plugin_notes_browser.hide()
        root_layout = dlg.layout()
        if isinstance(root_layout, QVBoxLayout):
            root_layout.setStretchFactor(dlg.plugin_section, 0)
        dlg.plugin_release_page_btn.hide()
        dlg.plugin_skip_btn.hide()
        dlg.plugin_update_btn.setEnabled(False)
        return

    pid_norm = info.plugin_id.lower()
    has_verified = pid_norm in dlg._verified_plugin_packages  # noqa: SLF001
    is_updatable = info.status == "update_available"

    changelog = ""
    if is_updatable:
        changelog = info.changelog_markdown or (
            extract_changelog_markdown(info.release.notes) if info.release is not None else ""
        )
    elif info.status in {"error", "incompatible"} and info.error:
        changelog = info.error

    if changelog:
        try:
            dlg.plugin_notes_browser.setMarkdown(changelog)
        except Exception:  # noqa: BLE001
            dlg.plugin_notes_browser.setPlainText(changelog)
        dlg.plugin_notes_browser.show()
    else:
        dlg.plugin_notes_browser.clear()
        dlg.plugin_notes_browser.hide()

    root_layout = dlg.layout()
    if isinstance(root_layout, QVBoxLayout):
        root_layout.setStretchFactor(
            dlg.plugin_section,
            2 if not dlg.plugin_notes_browser.isHidden() else 0,
        )

    has_url = bool(is_updatable and info.release is not None and info.release.html_url)
    dlg.plugin_release_page_btn.setVisible(has_url)
    dlg.plugin_release_page_btn.setEnabled(not busy)

    dlg.plugin_skip_btn.setVisible(is_updatable and not info.skipped and not busy)
    dlg.plugin_skip_btn.setEnabled(not busy)

    if has_verified and is_updatable:
        dlg.plugin_update_btn.setText("Apply Plugin Update")
        dlg.plugin_update_btn.setEnabled((not busy) and (not plugin_blockers))
    else:
        dlg.plugin_update_btn.setText("Update Plugin")
        dlg.plugin_update_btn.setEnabled((not busy) and is_updatable)


def open_selected_plugin_release_page(dlg: UpdateDialog) -> None:
    info = selected_plugin_info(dlg)
    if info is None or info.release is None or not info.release.html_url:
        return
    try:
        safe = validate_https_url(
            info.release.html_url,
            host_allowed=is_allowed_web_host,
            label="plugin release page URL",
        )
    except UpdateError:
        return
    parsed = QUrl(safe, QUrl.ParsingMode.StrictMode)
    if parsed.isValid():
        QDesktopServices.openUrl(parsed)


def skip_selected_plugin_update(dlg: UpdateDialog) -> None:
    if (
        dlg._checking  # noqa: SLF001
        or dlg._downloading  # noqa: SLF001
        or dlg._installing  # noqa: SLF001
        or dlg._plugin_downloading  # noqa: SLF001
        or dlg._plugin_applying  # noqa: SLF001
    ):
        return
    info = selected_plugin_info(dlg)
    if info is None or info.status != "update_available" or info.release is None:
        return
    pid = info.plugin_id.strip().lower()
    dlg._skipped_plugin_releases[pid] = info.skip_key  # noqa: SLF001
    dlg._plugin_updates[pid] = dataclasses.replace(info, skipped=True)  # noqa: SLF001
    if dlg._on_save_skipped_plugin_releases is not None:  # noqa: SLF001
        dlg._on_save_skipped_plugin_releases(dict(dlg._skipped_plugin_releases))  # noqa: SLF001
    if dlg._on_plugin_updates_changed is not None:  # noqa: SLF001
        dlg._on_plugin_updates_changed(dict(dlg._plugin_updates))  # noqa: SLF001
    refresh_plugin_updates_ui(dlg, select_pid=pid)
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


def start_plugin_updates_flow(dlg: UpdateDialog, plugin_ids: Sequence[str]) -> bool:
    if (
        dlg._checking  # noqa: SLF001
        or dlg._downloading  # noqa: SLF001
        or dlg._installing  # noqa: SLF001
        or dlg._plugin_downloading  # noqa: SLF001
        or dlg._plugin_applying  # noqa: SLF001
        or dlg._plugins_dir is None  # noqa: SLF001
    ):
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
    dlg._plugin_batch_total = len(ids)  # noqa: SLF001
    dlg._plugin_batch_done = 0  # noqa: SLF001
    dlg._plugin_batch_applied = []  # noqa: SLF001
    dlg._plugin_batch_deferred = []  # noqa: SLF001
    dlg._plugin_batch_errors = []  # noqa: SLF001
    dlg._plugin_downloading = True  # noqa: SLF001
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
    dlg._plugin_downloading = False  # noqa: SLF001
    dlg._plugin_applying = False  # noqa: SLF001
    dlg._plugin_update_queue = []  # noqa: SLF001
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
    if dlg._on_plugin_updates_changed is not None:  # noqa: SLF001
        dlg._on_plugin_updates_changed(dict(dlg._plugin_updates))  # noqa: SLF001
    refresh_plugin_updates_ui(dlg)
    dlg._sync_ui_state()  # noqa: SLF001
    dlg._sync_dialog_size()  # noqa: SLF001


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
            refresh_plugin_updates_ui(dlg, select_pid=pid)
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
    if isinstance(verified_obj, VerifiedPluginPackage):
        try:
            _handle_verified_plugin_on_gui(dlg, pid, verified_obj)
        except Exception as exc:  # noqa: BLE001
            dlg._plugin_applying = False  # noqa: SLF001
            dlg._plugin_batch_errors.append(f"{pid}: {exc}")  # noqa: SLF001
    else:
        dlg._plugin_batch_errors.append(f"{pid}: unexpected verification result")  # noqa: SLF001
    refresh_plugin_updates_ui(dlg, select_pid=pid)
    advance_plugin_update_queue(dlg)


def on_plugin_download_failed(
    dlg: UpdateDialog,
    seq: int,
    pid: str,
    error_text: str,
) -> None:
    if dlg._closed or seq != dlg._op_seq or not dlg._plugin_downloading:  # noqa: SLF001
        return
    dlg._plugin_batch_errors.append(f"{pid}: {error_text}")  # noqa: SLF001
    advance_plugin_update_queue(dlg)


def on_plugin_download_cancelled(dlg: UpdateDialog, seq: int) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    _finish_plugin_update_batch(dlg, cancelled=True)
