"""Async catalog install/update workers and transactional Phase B apply for PluginManagerDialog."""

from __future__ import annotations

import contextlib
import threading
from typing import TYPE_CHECKING

from nulz import logfile as dashboard_log
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginApplyTransaction,
    PluginCatalogCancelledError,
    PluginCatalogError,
    PluginInstallResult,
    PluginUpdateInfo,
    VerifiedPluginPackage,
    apply_verified_plugin,
    validate_apply_preconditions,
)
from nulz.qt_ui.dialogs._plugins_dialog_ui import (
    _CORE_PROTECTED_PLUGIN_ID,
    _STAGE_LABELS,
    _format_bytes,
    _safe_emit,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog

LOG = dashboard_log.logger()


def start_background_catalog_refresh(dlg: PluginManagerDialog) -> None:
    refresher = dlg._on_refresh_catalog  # noqa: SLF001
    if refresher is None:
        return
    dlg._catalog_refresh_seq += 1  # noqa: SLF001
    seq = dlg._catalog_refresh_seq  # noqa: SLF001
    cancel_ev = dlg._catalog_refresh_cancel  # noqa: SLF001
    signals = dlg._signals  # noqa: SLF001

    def _worker() -> None:
        try:
            entries = tuple(refresher(cancel_ev))
        except Exception:  # noqa: BLE001
            return
        if not cancel_ev.is_set() and entries:
            _safe_emit(signals.catalog_refreshed, seq, entries)

    threading.Thread(
        target=_worker,
        name="nulz-plugin-catalog-refresh",
        daemon=True,
    ).start()


def _compute_dialog_apply_active_flag(
    dlg: PluginManagerDialog,
    pid: str,
    *,
    enable_on_fresh: bool,
) -> tuple[bool, bool]:
    prev_rec = dlg._host.status(pid)  # noqa: SLF001
    was_installed = prev_rec is not None
    was_loaded = dlg._host.get_plugin(pid) is not None  # noqa: SLF001
    if pid in dlg._cli_disabled:  # noqa: SLF001
        return was_loaded, False
    if was_installed and not enable_on_fresh:
        should_be_active = was_loaded or (
            prev_rec is not None and prev_rec.state != "disabled" and pid not in dlg._disabled  # noqa: SLF001
        )
        return was_loaded, should_be_active
    return was_loaded, True


def _safe_reload_dialog_host(dlg: PluginManagerDialog, *, context: str) -> None:
    try:
        dlg._reload_host()  # noqa: SLF001
    except Exception:
        LOG.warning("%s", context, exc_info=True)


def _rollback_dialog_swap(
    dlg: PluginManagerDialog,
    pid: str,
    tx: PluginApplyTransaction,
    prev_disabled: set[str],
    prev_enabled: set[str],
) -> None:
    dlg._disabled = prev_disabled  # noqa: SLF001
    dlg._enabled = prev_enabled  # noqa: SLF001
    with contextlib.suppress(Exception):
        dlg._host.unload_plugin(pid)  # noqa: SLF001
    with contextlib.suppress(Exception):
        dlg._host.forget_plugin(pid)  # noqa: SLF001
    tx.rollback()
    _safe_reload_dialog_host(dlg, context=f"failed to reload plugins after rollback of {pid}")


def _validate_direct_apply(
    dlg: PluginManagerDialog,
    verified: VerifiedPluginPackage,
    *,
    overwrite: bool,
    apply_fn: Callable[..., PluginApplyTransaction],
) -> str:
    if apply_fn is not apply_verified_plugin:
        return ""
    try:
        validate_apply_preconditions(verified, dlg._plugins_dir, overwrite=overwrite)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return ""


def _apply_package_directly(
    dlg: PluginManagerDialog,
    verified: VerifiedPluginPackage,
    *,
    overwrite: bool,
    enable_on_fresh: bool,
    apply_fn: Callable[..., PluginApplyTransaction],
) -> tuple[bool, PluginInstallResult | None, str]:
    pid = verified.plugin_id.strip().lower()
    was_loaded, should_be_active = _compute_dialog_apply_active_flag(
        dlg, pid, enable_on_fresh=enable_on_fresh
    )
    prev_disabled = set(dlg._disabled)  # noqa: SLF001
    prev_enabled = set(dlg._enabled)  # noqa: SLF001

    pre_err = _validate_direct_apply(dlg, verified, overwrite=overwrite, apply_fn=apply_fn)
    if pre_err:
        return False, None, pre_err

    if was_loaded:
        dlg._host.unload_plugin(pid)  # noqa: SLF001
    try:
        tx = apply_fn(verified, dlg._plugins_dir, overwrite=overwrite)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        if was_loaded:
            _safe_reload_dialog_host(
                dlg, context=f"failed to restore plugin {pid} after swap error"
            )
        return False, None, str(exc)

    if not should_be_active:
        result = tx.commit()
        _safe_reload_dialog_host(
            dlg, context=f"post-commit reload failed for inactive plugin {pid}"
        )
        return True, result, ""

    if enable_on_fresh:
        dlg._disabled.discard(pid)  # noqa: SLF001
        dlg._enabled.add(pid)  # noqa: SLF001
    try:
        dlg._reload_host()  # noqa: SLF001
    except Exception as exc:
        LOG.warning("plugin reload failed for %s; rolling back", pid, exc_info=True)
        _rollback_dialog_swap(dlg, pid, tx, prev_disabled, prev_enabled)
        return False, None, str(exc)

    rec = dlg._host.status(pid)  # noqa: SLF001
    if rec is not None and rec.state == "loaded" and not rec.ui_error:
        result = tx.commit()
        dlg._persist_toggle_state()  # noqa: SLF001
        return True, result, ""

    err_detail = (
        (rec.ui_error or rec.error or f"state={rec.state}")
        if rec is not None
        else "plugin failed to load"
    )
    _rollback_dialog_swap(dlg, pid, tx, prev_disabled, prev_enabled)
    return False, None, err_detail


def apply_verified_package_transactional(
    dlg: PluginManagerDialog,
    verified: VerifiedPluginPackage,
    *,
    overwrite: bool,
    enable_on_fresh: bool,
    apply_fn: Callable[..., PluginApplyTransaction],
) -> tuple[bool, PluginInstallResult | None, str]:
    """Execute Phase B on the GUI thread with full rollback on load_core / load_ui failure."""
    if dlg._on_apply_verified_plugin is not None:  # noqa: SLF001
        dlg._applying = True  # noqa: SLF001
        try:
            ok, result, err = dlg._on_apply_verified_plugin(  # noqa: SLF001
                verified,
                overwrite=overwrite,
                enable_on_fresh=enable_on_fresh,
                allow_existing_disabled=True,
            )
        finally:
            dlg._applying = False  # noqa: SLF001
        if ok and result is not None and enable_on_fresh:
            pid = result.plugin_id.strip().lower()
            if pid not in dlg._cli_disabled:  # noqa: SLF001
                dlg._disabled.discard(pid)  # noqa: SLF001
                dlg._enabled.add(pid)  # noqa: SLF001
        return ok, result, err

    blocker = dlg._evaluate_safety_blockers(  # noqa: SLF001
        plugin_id=verified.plugin_id,
        action="update" if overwrite else "install",
    )
    if blocker:
        return False, None, blocker
    pid = verified.plugin_id.strip().lower()
    if pid == _CORE_PROTECTED_PLUGIN_ID or dlg._host.is_builtin_plugin(pid):  # noqa: SLF001
        return False, None, f"plugin ID {pid!r} is reserved by a built-in plugin"

    dlg._applying = True  # noqa: SLF001
    try:
        return _apply_package_directly(
            dlg,
            verified,
            overwrite=overwrite,
            enable_on_fresh=enable_on_fresh,
            apply_fn=apply_fn,
        )
    finally:
        dlg._applying = False  # noqa: SLF001


def on_worker_progress(
    dlg: PluginManagerDialog, seq: int, stage: str, done: int, total: int
) -> None:
    if dlg._closed or seq != dlg._op_seq or dlg._cancel_event.is_set():  # noqa: SLF001
        return
    label = _STAGE_LABELS.get(stage, stage or "Working...")
    if total > 0:
        pct = max(0, min(100, (done * 100) // total))
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(pct)
        if stage == "download":
            dlg.status_label.setText(
                f"{label} {_format_bytes(done)} / {_format_bytes(total)} ({pct}%)"
            )
        else:
            dlg.status_label.setText(f"{label} ({pct}%)")
    else:
        dlg.progress_bar.setRange(0, 0)
        dlg.status_label.setText(label)


def start_catalog_install_flow(
    dlg: PluginManagerDialog,
    entry: CatalogEntry,
    *,
    download_fn: Callable[..., VerifiedPluginPackage],
    warn_fn: Callable[..., object],
) -> bool:
    if dlg._busy:  # noqa: SLF001
        return False
    blocker = dlg._evaluate_safety_blockers(  # noqa: SLF001
        plugin_id=entry.plugin_id,
        action="install",
    )
    if blocker:
        msg = f"Plugin install blocked while active: {blocker}."
        dlg.status_label.setText(msg)
        warn_fn(dlg, "Plugin Install Blocked", msg)
        return False

    dlg._op_seq += 1  # noqa: SLF001
    seq = dlg._op_seq  # noqa: SLF001
    cancel_ev = threading.Event()
    dlg._cancel_event = cancel_ev  # noqa: SLF001
    signals = dlg._signals  # noqa: SLF001
    host_api = dlg._host.api_version  # noqa: SLF001
    include_pre = dlg._include_prereleases  # noqa: SLF001
    urlopen_fn = dlg._urlopen_fn  # noqa: SLF001
    etag_cache = dlg._etag_cache  # noqa: SLF001
    dlg._set_busy(busy=True, message=f"Resolving latest release for {entry.name}...")  # noqa: SLF001

    def _progress(stage: str, done: int, total: int) -> None:
        if not cancel_ev.is_set():
            _safe_emit(signals.progress, seq, stage, int(done), int(total))

    def _worker() -> None:
        try:
            verified = download_fn(
                entry,
                urlopen_fn=urlopen_fn,
                progress_cb=_progress,
                include_prereleases=include_pre,
                host_api_version=host_api,
                cancel_event=cancel_ev,
                etag_cache=etag_cache,
            )
        except PluginCatalogCancelledError:
            _safe_emit(signals.install_cancelled, seq)
            return
        except (PluginCatalogError, Exception) as exc:  # noqa: BLE001
            if cancel_ev.is_set():
                _safe_emit(signals.install_cancelled, seq)
            else:
                _safe_emit(signals.install_downloaded, seq, None, str(exc))
            return
        if cancel_ev.is_set():
            _safe_emit(signals.install_cancelled, seq)
        else:
            _safe_emit(signals.install_downloaded, seq, verified, "")

    threading.Thread(
        target=_worker,
        name=f"nulz-plugin-install-{entry.plugin_id}",
        daemon=True,
    ).start()
    return True


def on_catalog_download_finished(
    dlg: PluginManagerDialog,
    seq: int,
    verified_obj: object,
    err_text: str,
    *,
    warn_fn: Callable[..., object],
) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        dlg._on_async_cancelled(seq)  # noqa: SLF001
        return
    if err_text or not isinstance(verified_obj, VerifiedPluginPackage):
        dlg._set_busy(busy=False)  # noqa: SLF001
        msg = f"Catalog install failed: {err_text or 'unknown error'}"
        dlg.status_label.setText(msg)
        warn_fn(dlg, "Plugin Install Failed", msg)
        dlg.refresh()
        return

    dlg.cancel_btn.hide()
    dlg.status_label.setText(f"Applying {verified_obj.manifest.name} v{verified_obj.version}...")
    try:
        ok, result_obj, apply_err = dlg._apply_verified_package_transactional(  # noqa: SLF001
            verified_obj,
            overwrite=True,
            enable_on_fresh=True,
        )
    except Exception as exc:  # noqa: BLE001
        ok, result_obj, apply_err = False, None, str(exc)
    dlg._set_busy(busy=False)  # noqa: SLF001
    if not ok or result_obj is None:
        msg = f"Catalog install failed: {apply_err or 'apply failed'}"
        dlg.status_label.setText(msg)
        warn_fn(dlg, "Plugin Install Failed", msg)
        dlg.refresh()
        return

    pid = result_obj.plugin_id
    dlg._update_info_by_id.pop(pid, None)  # noqa: SLF001
    dlg._notify_update_info_changed()  # noqa: SLF001
    dlg.status_label.setText(
        f"Installed and enabled {result_obj.manifest.name} v{result_obj.version}."
    )
    dlg.refresh(select_id=pid)
    dlg.tabs.setCurrentIndex(0)


def start_check_updates_flow(
    dlg: PluginManagerDialog,
    *,
    check_fn: Callable[..., list[PluginUpdateInfo]],
) -> bool:
    if dlg._busy:  # noqa: SLF001
        return False
    dlg._op_seq += 1  # noqa: SLF001
    seq = dlg._op_seq  # noqa: SLF001
    cancel_ev = threading.Event()
    dlg._cancel_event = cancel_ev  # noqa: SLF001
    signals = dlg._signals  # noqa: SLF001
    plugins_dir = dlg._plugins_dir  # noqa: SLF001
    catalog = dlg._catalog  # noqa: SLF001
    host_api = dlg._host.api_version  # noqa: SLF001
    include_pre = dlg._include_prereleases  # noqa: SLF001
    urlopen_fn = dlg._urlopen_fn  # noqa: SLF001
    etag_cache = dlg._etag_cache  # noqa: SLF001
    dlg._set_busy(busy=True, message="Checking installed plugins for updates...")  # noqa: SLF001

    def _worker() -> None:
        try:
            infos = check_fn(
                plugins_dir,
                catalog,
                urlopen_fn=urlopen_fn,
                include_prereleases=include_pre,
                host_api_version=host_api,
                cancel_event=cancel_ev,
                etag_cache=etag_cache,
            )
        except PluginCatalogCancelledError:
            _safe_emit(signals.update_check_cancelled, seq)
            return
        except Exception as exc:  # noqa: BLE001
            if cancel_ev.is_set():
                _safe_emit(signals.update_check_cancelled, seq)
            else:
                _safe_emit(signals.update_check_finished, seq, [], str(exc))
            return
        if cancel_ev.is_set():
            _safe_emit(signals.update_check_cancelled, seq)
        else:
            _safe_emit(signals.update_check_finished, seq, infos, "")

    threading.Thread(
        target=_worker,
        name="nulz-plugin-update-check",
        daemon=True,
    ).start()
    return True


def on_update_check_finished(
    dlg: PluginManagerDialog,
    seq: int,
    infos_obj: object,
    err_text: str,
) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        dlg._on_async_cancelled(seq)  # noqa: SLF001
        return
    dlg._set_busy(busy=False)  # noqa: SLF001
    if err_text:
        dlg.status_label.setText(f"Plugin update check failed: {err_text}")
        dlg.refresh()
        return
    infos = [
        x
        for x in (infos_obj if isinstance(infos_obj, list) else [])
        if isinstance(x, PluginUpdateInfo)
    ]
    dlg._update_info_by_id = {info.plugin_id.strip().lower(): info for info in infos}  # noqa: SLF001
    dlg._notify_update_info_changed()  # noqa: SLF001
    avail = [i for i in infos if i.status == "update_available"]
    errs = [i for i in infos if i.status == "error"]
    if avail:
        dlg.status_label.setText(
            f"Updates available for {len(avail)} plugin(s): "
            + ", ".join(f"{i.plugin_id} (v{i.latest_version})" for i in avail)
        )
    elif errs:
        dlg.status_label.setText(f"Update check completed with {len(errs)} error(s).")
    elif infos:
        dlg.status_label.setText(f"All {len(infos)} external plugin(s) are up to date.")
    else:
        dlg.status_label.setText("No update-tracked external plugins installed.")
    dlg.refresh()


def start_update_plugins_flow(
    dlg: PluginManagerDialog,
    plugin_ids: Sequence[str],
    *,
    warn_fn: Callable[..., object],
) -> bool:
    if dlg._busy:  # noqa: SLF001
        return False
    ids = [str(p).strip().lower() for p in plugin_ids if str(p).strip()]
    if not ids:
        return False
    blocker = ""
    for pid in ids:
        blocker = dlg._evaluate_safety_blockers(plugin_id=pid, action="update")  # noqa: SLF001
        if blocker:
            break
    if blocker:
        msg = f"Plugin update blocked while active: {blocker}."
        dlg.status_label.setText(msg)
        warn_fn(dlg, "Plugin Update Blocked", msg)
        return False

    dlg._op_seq += 1  # noqa: SLF001
    dlg._cancel_event = threading.Event()  # noqa: SLF001
    dlg._update_queue = list(ids)  # noqa: SLF001
    dlg._update_results = []  # noqa: SLF001
    dlg._update_errors = []  # noqa: SLF001
    dlg._set_busy(busy=True, message=f"Updating {len(ids)} plugin(s): {', '.join(ids)}...")  # noqa: SLF001
    dlg._advance_update_queue()  # noqa: SLF001
    return True


def _run_plugin_update_worker(
    dlg: PluginManagerDialog,
    *,
    pid: str,
    seq: int,
    resolve_fn: Callable[..., tuple[CatalogEntry, bool]],
    download_fn: Callable[..., VerifiedPluginPackage],
) -> None:
    cancel_ev = dlg._cancel_event  # noqa: SLF001
    signals = dlg._signals  # noqa: SLF001
    plugins_dir = dlg._plugins_dir  # noqa: SLF001
    catalog = dlg._catalog  # noqa: SLF001
    host_api = dlg._host.api_version  # noqa: SLF001
    include_pre = dlg._include_prereleases  # noqa: SLF001
    urlopen_fn = dlg._urlopen_fn  # noqa: SLF001
    etag_cache = dlg._etag_cache  # noqa: SLF001
    cached_info = dlg._update_info_by_id.get(pid)  # noqa: SLF001
    resolved_release = cached_info.release if cached_info is not None else None

    def _progress(stage: str, done: int, total: int) -> None:
        if not cancel_ev.is_set():
            _safe_emit(signals.progress, seq, stage, int(done), int(total))

    def _worker() -> None:
        try:
            entry, local_pre = resolve_fn(pid, plugins_dir, catalog)
            verified = download_fn(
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
            _safe_emit(signals.update_cancelled, seq)
            return
        except Exception as exc:  # noqa: BLE001
            if cancel_ev.is_set():
                _safe_emit(signals.update_cancelled, seq)
            else:
                _safe_emit(signals.update_downloaded, seq, pid, None, str(exc))
            return
        if cancel_ev.is_set():
            _safe_emit(signals.update_cancelled, seq)
        else:
            _safe_emit(signals.update_downloaded, seq, pid, verified, "")

    threading.Thread(
        target=_worker,
        name=f"nulz-plugin-update-{pid}",
        daemon=True,
    ).start()


def advance_update_queue(
    dlg: PluginManagerDialog,
    *,
    resolve_fn: Callable[..., tuple[CatalogEntry, bool]],
    download_fn: Callable[..., VerifiedPluginPackage],
) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        dlg._finish_update_queue(cancelled=True)  # noqa: SLF001
        return
    if not dlg._update_queue:  # noqa: SLF001
        dlg._finish_update_queue(cancelled=False)  # noqa: SLF001
        return
    pid = dlg._update_queue.pop(0)  # noqa: SLF001
    _run_plugin_update_worker(
        dlg,
        pid=pid,
        seq=dlg._op_seq,  # noqa: SLF001
        resolve_fn=resolve_fn,
        download_fn=download_fn,
    )


def on_plugin_update_downloaded(
    dlg: PluginManagerDialog,
    seq: int,
    pid: str,
    verified_obj: object,
    err_text: str,
) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        dlg._finish_update_queue(cancelled=True)  # noqa: SLF001
        return
    if err_text or not isinstance(verified_obj, VerifiedPluginPackage):
        dlg._update_errors.append(f"{pid}: {err_text or 'download failed'}")  # noqa: SLF001
        dlg._advance_update_queue()  # noqa: SLF001
        return

    dlg.status_label.setText(f"Applying {pid} v{verified_obj.version}...")
    try:
        ok, res, apply_err = dlg._apply_verified_package_transactional(  # noqa: SLF001
            verified_obj,
            overwrite=True,
            enable_on_fresh=False,
        )
    except Exception as exc:  # noqa: BLE001
        ok, res, apply_err = False, None, str(exc)
    if ok and res is not None:
        dlg._update_results.append(res)  # noqa: SLF001
        dlg._update_info_by_id[res.plugin_id] = PluginUpdateInfo(  # noqa: SLF001
            plugin_id=res.plugin_id,
            installed_version=res.version,
            latest_version=res.version,
            status="up_to_date",
            github_repo=res.meta.github_repo,
            installed_tag=res.meta.release_tag,
            installed_sha256=res.sha256,
            display_name=res.manifest.name or res.plugin_id,
        )
        dlg._notify_update_info_changed()  # noqa: SLF001
    else:
        dlg._update_errors.append(f"{pid}: {apply_err or 'apply failed'}")  # noqa: SLF001
    dlg._advance_update_queue()  # noqa: SLF001


def finish_update_queue(
    dlg: PluginManagerDialog,
    *,
    cancelled: bool,
    warn_fn: Callable[..., object],
) -> None:
    results = list(dlg._update_results)  # noqa: SLF001
    errors = list(dlg._update_errors)  # noqa: SLF001
    dlg._update_queue = []  # noqa: SLF001
    dlg._update_results = []  # noqa: SLF001
    dlg._update_errors = []  # noqa: SLF001
    dlg._set_busy(busy=False)  # noqa: SLF001
    err_text = "; ".join(errors)
    last_pid = results[-1].plugin_id if results else None
    if cancelled:
        prefix = (
            f"Updated {len(results)} plugin(s); remaining updates cancelled."
            if results
            else "Plugin update cancelled."
        )
        dlg.status_label.setText(prefix)
    elif err_text and not results:
        msg = f"Plugin update failed: {err_text}"
        dlg.status_label.setText(msg)
        warn_fn(dlg, "Plugin Update Failed", msg)
    elif err_text:
        msg = f"Updated {len(results)} plugin(s), with errors: {err_text}"
        dlg.status_label.setText(msg)
        warn_fn(dlg, "Partial Plugin Update", msg)
    elif results:
        summary = ", ".join(f"{r.plugin_id} v{r.version}" for r in results)
        dlg.status_label.setText(f"Updated and reloaded: {summary}.")
    dlg.refresh(select_id=last_pid)
