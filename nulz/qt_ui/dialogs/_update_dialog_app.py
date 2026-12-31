"""Application update rendering, download/install helpers, and unified UI state sync."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from nulz import PRODUCT_NAME
from nulz import analytics as dashboard_analytics
from nulz.qt_ui.dialogs._update_dialog_plugins import (
    ordered_plugin_updates,
    refresh_updates_table,
    selected_item_key,
    selected_plugin_info,
    sync_selected_details_ui,
)
from nulz.qt_ui.dialogs._update_dialog_ui import (
    _format_bytes,
    _safe_emit,
    set_button_accent,
    suspend_dialog_layout_resize,
)
from nulz.updater import (
    ChecksumError,
    InstallSafetyState,
    LaunchInstallResult,
    ReleaseInfo,
    UnsafeInstallError,
    UpdateCancelledError,
    UpdateCheckResult,
    UpdateError,
    VerifiedDownload,
    check_install_safety,
    check_plugin_install_safety,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.dialogs.update_dialog import UpdateDialog


def _summary_text_app_only(res: UpdateCheckResult | None) -> str:
    if res is None:
        return "Ready to check for updates."
    latest = res.latest
    if latest is None:
        return "No releases found for this channel."
    if res.update_available:
        skip_note = " (previously skipped)" if res.skipped else ""
        pre_tag = " [pre-release]" if latest.prerelease else ""
        span_note = (
            f" ({len(res.releases_between)} releases since v{res.current_version})"
            if len(res.releases_between) > 1
            else ""
        )
        return f"Update available: v{latest.version}{pre_tag}{span_note}{skip_note}"
    return f"You're up to date (v{res.current_version})."


def _summary_with_app_update(
    res: UpdateCheckResult,
    latest: ReleaseInfo,
    active_plugin_count: int,
) -> str:
    if not res.skipped and active_plugin_count > 0:
        total = 1 + active_plugin_count
        noun = "plugin" if active_plugin_count == 1 else "plugins"
        return (
            f"{total} updates available: {PRODUCT_NAME} v{latest.version} "
            f"and {active_plugin_count} {noun}."
        )
    if res.skipped and active_plugin_count > 0:
        noun = "plugin update" if active_plugin_count == 1 else "plugin updates"
        return (
            f"{active_plugin_count} {noun} available. "
            f"Application v{latest.version} is previously skipped."
        )
    skip_note = " (previously skipped)" if res.skipped else ""
    return f"Application update available: v{latest.version}{skip_note}."


def _summary_text_with_plugins(dlg: UpdateDialog, res: UpdateCheckResult | None) -> str:
    latest = res.latest if res is not None else None
    active_plugins = [
        u
        for u in dlg._plugin_updates.values()  # noqa: SLF001
        if u.status == "update_available" and not u.skipped
    ]
    any_plugins = [u for u in dlg._plugin_updates.values() if u.status == "update_available"]  # noqa: SLF001

    if res is not None and latest is not None and res.update_available:
        return _summary_with_app_update(res, latest, len(active_plugins))
    if active_plugins:
        noun = "plugin update" if len(active_plugins) == 1 else "plugin updates"
        if res is not None:
            return (
                f"{len(active_plugins)} {noun} available. "
                f"Application is up to date (v{res.current_version})."
            )
        return (
            f"{len(active_plugins)} {noun} available. "
            "Click Check Again to check for application updates."
        )
    if any_plugins:
        tail = " Click Check Again to check for application updates." if res is None else ""
        return f"All pending plugin updates are skipped ({len(any_plugins)} skipped).{tail}"
    if res is None:
        return (
            f"All {len(dlg._plugin_updates)} checked plugin(s) are up to date. "  # noqa: SLF001
            "Click Check Again to check for application updates."
        )
    return (
        f"Everything is up to date (v{res.current_version}, "
        f"{len(dlg._plugin_updates)} plugin(s) checked)."  # noqa: SLF001
    )


def sync_summary_status(dlg: UpdateDialog) -> None:
    """Update the top summary banner consistently for app-only and unified app + plugin views."""
    if dlg._checking:  # noqa: SLF001
        return
    if dlg._app_check_error:  # noqa: SLF001
        dlg.status_label.setText(f"Update check failed: {dlg._app_check_error}")  # noqa: SLF001
        return
    res = dlg._result  # noqa: SLF001
    text = (
        _summary_text_with_plugins(dlg, res)
        if dlg._plugin_updates  # noqa: SLF001
        else _summary_text_app_only(res)
    )
    dlg.status_label.setText(text)


def render_app_update_result(dlg: UpdateDialog, result: UpdateCheckResult) -> None:
    dlg._result = result  # noqa: SLF001
    dlg._app_check_error = ""  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        refresh_updates_table(dlg)
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001


def _app_download_worker(
    dlg: UpdateDialog,
    release: ReleaseInfo,
    seq: int,
    cancel_ev: threading.Event,
) -> None:
    signals = dlg._signals  # noqa: SLF001
    etag_cache = dlg._etag_cache  # noqa: SLF001

    def _on_progress(done: int, total: int) -> None:
        if not cancel_ev.is_set():
            _safe_emit(signals.download_progress, seq, int(done), int(total))

    try:
        if etag_cache is not None:
            verified = dlg._client.download_and_verify(  # noqa: SLF001
                release,
                on_progress=_on_progress,
                cancel_event=cancel_ev,
                etag_cache=etag_cache,
            )
        else:
            verified = dlg._client.download_and_verify(  # noqa: SLF001
                release,
                on_progress=_on_progress,
                cancel_event=cancel_ev,
            )
    except UpdateCancelledError:
        _safe_emit(signals.download_cancelled, seq)
        return
    except Exception as exc:  # noqa: BLE001
        if cancel_ev.is_set():
            _safe_emit(signals.download_cancelled, seq)
        else:
            _safe_emit(signals.download_failed, seq, str(exc))
        return
    if cancel_ev.is_set():
        _safe_emit(signals.download_cancelled, seq)
    else:
        _safe_emit(signals.download_finished, seq, verified)


def start_app_download_flow(dlg: UpdateDialog, *, auto_install: bool = True) -> None:
    if dlg._checking or dlg._is_busy_mutating():  # noqa: SLF001
        return
    result = dlg._result  # noqa: SLF001
    if result is None or result.latest is None or not result.update_available:
        return
    release = result.latest
    if not release.is_installable or release.platform_asset is None:
        return

    dlg._op_seq += 1  # noqa: SLF001
    seq = dlg._op_seq  # noqa: SLF001
    cancel_ev = threading.Event()
    dlg._cancel_event = cancel_ev  # noqa: SLF001
    dlg._downloading = True  # noqa: SLF001
    dlg._verified_download = None  # noqa: SLF001
    dlg._auto_install_on_finish = bool(auto_install)  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        dlg.cancel_dl_btn.setEnabled(True)
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(0)
        dlg.progress_bar.show()
        dlg.progress_detail.setText(f"Downloading v{release.version}...")
        dlg.progress_detail.show()
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001

    threading.Thread(
        target=_app_download_worker,
        args=(dlg, release, seq, cancel_ev),
        name="nulz-update-download",
        daemon=True,
    ).start()


def on_app_download_progress(dlg: UpdateDialog, seq: int, done: object, total: object) -> None:
    if (
        dlg._closed  # noqa: SLF001
        or seq != dlg._op_seq  # noqa: SLF001
        or not dlg._downloading  # noqa: SLF001
        or dlg._cancel_event.is_set()  # noqa: SLF001
    ):
        return
    done_i = int(done) if isinstance(done, int) else 0
    total_i = int(total) if isinstance(total, int) else 0
    if total_i > 0:
        pct = max(0, min(100, (done_i * 100) // total_i))
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(pct)
        dlg.progress_detail.setText(
            f"Downloading {_format_bytes(done_i)} / {_format_bytes(total_i)} ({pct}%)..."
        )
    else:
        dlg.progress_bar.setRange(0, 0)
        dlg.progress_detail.setText(f"Downloading {_format_bytes(done_i)}...")


def on_app_download_finished(dlg: UpdateDialog, seq: int, verified: object) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        on_app_download_cancelled(dlg, seq)
        return
    dlg._downloading = False  # noqa: SLF001
    auto_install = dlg._auto_install_on_finish  # noqa: SLF001
    dlg._auto_install_on_finish = False  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        if isinstance(verified, VerifiedDownload):
            dlg._verified_download = verified  # noqa: SLF001
            blockers = check_install_safety(dlg._safety_provider())  # noqa: SLF001
            if auto_install and not blockers:
                dlg._launch_verified_download()  # noqa: SLF001
                return
            dlg.progress_bar.setRange(0, 100)
            dlg.progress_bar.setValue(100)
            if blockers:
                btn_name = dlg._install_button_label().replace("&&", "&")  # noqa: SLF001
                dlg.progress_detail.setText(
                    f"Ready to install v{verified.release.version}. "
                    f"Finish active sessions, then click {btn_name}."
                )
            else:
                dlg.progress_detail.setText(f"Ready to install v{verified.release.version}.")
            dlg.progress_detail.show()
        refresh_updates_table(dlg)
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001


def on_app_download_failed(dlg: UpdateDialog, seq: int, error_text: str) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    if dlg._cancel_event.is_set():  # noqa: SLF001
        on_app_download_cancelled(dlg, seq)
        return
    dlg._downloading = False  # noqa: SLF001
    dlg._verified_download = None  # noqa: SLF001
    dlg._auto_install_on_finish = False  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(0)
        dlg.progress_bar.hide()
        dlg.progress_detail.setText(f"Download failed: {error_text}")
        dlg.progress_detail.show()
        refresh_updates_table(dlg)
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001


def on_app_download_cancelled(dlg: UpdateDialog, seq: int) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    dlg._downloading = False  # noqa: SLF001
    dlg._verified_download = None  # noqa: SLF001
    dlg._auto_install_on_finish = False  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        dlg.progress_bar.setRange(0, 100)
        dlg.progress_bar.setValue(0)
        dlg.progress_bar.hide()
        dlg.progress_detail.setText("Download cancelled.")
        dlg.progress_detail.show()
        refresh_updates_table(dlg)
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001


def _install_status_text(dlg: UpdateDialog, download: VerifiedDownload) -> str:
    if download.path.suffix.lower() == ".dmg":
        return f"Opening v{download.release.version} disk image..."
    if not dlg._client.is_packaged:  # noqa: SLF001
        return f"Opening downloaded v{download.release.version} package..."
    return (
        f"Installing v{download.release.version}... {PRODUCT_NAME} will close to finish updating."
    )


def _run_app_install_sequence(
    dlg: UpdateDialog,
    download: VerifiedDownload,
    safety: InstallSafetyState,
    *,
    prepare_fn: Callable[..., Any],
    execute_fn: Callable[..., LaunchInstallResult],
) -> LaunchInstallResult | None:
    btn_name = dlg._install_button_label().replace("&&", "&")  # noqa: SLF001
    if dlg._on_install_verified is not None:  # noqa: SLF001
        requires_quit = dlg._client.is_packaged and download.path.suffix.lower() != ".dmg"  # noqa: SLF001
        if (
            requires_quit
            and dlg._on_confirm_quit is not None  # noqa: SLF001
            and not dlg._on_confirm_quit()  # noqa: SLF001
        ):
            dlg.progress_detail.setText(
                f"Update installation cancelled. Click {btn_name} when ready."
            )
            return None
        return dlg._on_install_verified(download, dlg._safety_provider())  # noqa: SLF001

    prepared = prepare_fn(
        download,
        safety=safety,
        packaged=dlg._client.is_packaged,  # noqa: SLF001
    )
    executed = False
    try:
        if (
            prepared.should_quit
            and dlg._on_confirm_quit is not None  # noqa: SLF001
            and not dlg._on_confirm_quit()  # noqa: SLF001
        ):
            dlg.progress_detail.setText(
                f"Update installation cancelled. Click {btn_name} when ready."
            )
            return None
        outcome = execute_fn(
            prepared,
            safety=dlg._safety_provider(),  # noqa: SLF001
            popen_fn=dlg._install_popen_fn,  # noqa: SLF001
        )
        executed = True
    finally:
        if not executed:
            prepared.cleanup()
    return outcome


def _finish_install_ui(dlg: UpdateDialog, *, should_quit: bool) -> None:
    dlg._installing = False  # noqa: SLF001
    if not dlg._closed:  # noqa: SLF001
        with suspend_dialog_layout_resize(dlg):
            if not should_quit:
                dlg.progress_bar.setRange(0, 100)
                dlg.progress_bar.hide()
            refresh_updates_table(dlg)
            dlg._sync_ui_state()  # noqa: SLF001
            dlg._sync_dialog_size()  # noqa: SLF001


def launch_verified_app_download(
    dlg: UpdateDialog,
    *,
    prepare_fn: Callable[..., Any],
    execute_fn: Callable[..., LaunchInstallResult],
) -> None:
    download = dlg._verified_download  # noqa: SLF001
    if download is None or dlg._installing or dlg._plugin_applying:  # noqa: SLF001
        return
    target_version = download.release.version
    safety = dlg._safety_provider()  # noqa: SLF001
    if check_install_safety(safety):
        dashboard_analytics.track(
            "app_update_action",
            {"action": "install", "target_version": target_version, "outcome": "blocked"},
        )
        dlg._sync_ui_state()  # noqa: SLF001
        return

    dlg._installing = True  # noqa: SLF001
    with suspend_dialog_layout_resize(dlg):
        dlg._sync_ui_state()  # noqa: SLF001
        dlg.progress_bar.setRange(0, 0)
        dlg.progress_bar.show()
        dlg.progress_detail.setText(_install_status_text(dlg, download))
        dlg.progress_detail.show()
        dlg._sync_dialog_size()  # noqa: SLF001
    dlg.repaint()

    should_quit = False
    outcome: LaunchInstallResult | None = None
    try:
        outcome = _run_app_install_sequence(
            dlg,
            download,
            safety,
            prepare_fn=prepare_fn,
            execute_fn=execute_fn,
        )
        if outcome is not None:
            should_quit = bool(outcome.should_quit)
    except (ChecksumError, UnsafeInstallError, UpdateError, OSError) as exc:
        is_blocked = isinstance(exc, UnsafeInstallError)
        dashboard_analytics.track(
            "app_update_action",
            {
                "action": "install",
                "target_version": target_version,
                "outcome": "blocked" if is_blocked else "failed",
            },
        )
        prefix = "Install blocked" if is_blocked else "Update failed"
        dlg.progress_detail.setText(f"{prefix}: {exc}")
        dlg.progress_detail.show()
        if isinstance(exc, ChecksumError):
            dlg._verified_download = None  # noqa: SLF001
        return
    finally:
        _finish_install_ui(dlg, should_quit=should_quit)

    if outcome is None:
        return
    dashboard_analytics.track(
        "app_update_action",
        {"action": "install", "target_version": target_version, "outcome": "ok"},
    )
    dlg.progress_detail.setText(outcome.message)
    dlg.progress_detail.show()
    dlg._sync_dialog_size()  # noqa: SLF001
    if outcome.should_quit:
        dlg.quit_requested = True
        dlg.accept()
        if dlg._on_request_quit is not None:  # noqa: SLF001
            dlg._on_request_quit()  # noqa: SLF001


def _sync_safety_banner(
    dlg: UpdateDialog,
    *,
    has_update: bool,
    has_plugin_update: bool,
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    safety = dlg._safety_provider()  # noqa: SLF001
    app_blockers = check_install_safety(safety)
    plugin_blockers = check_plugin_install_safety(safety)
    prev_hidden = dlg.safety_banner.isHidden()
    reasons: list[str] = []
    if app_blockers and (has_update or dlg._verified_download is not None):  # noqa: SLF001
        reasons.extend(app_blockers)
    if plugin_blockers and (has_plugin_update or dlg._verified_plugin_packages):  # noqa: SLF001
        reasons.extend(r for r in plugin_blockers if r not in reasons)
    if reasons:
        dlg.safety_banner.setText("Cannot install update right now: " + " ".join(reasons))
        dlg.safety_banner.show()
    else:
        dlg.safety_banner.hide()
    return app_blockers, plugin_blockers, (dlg.safety_banner.isHidden() != prev_hidden)


def _sync_selected_action_button(  # noqa: PLR0913
    dlg: UpdateDialog,
    *,
    rel: ReleaseInfo | None,
    can_download_app: bool,
    app_blockers: tuple[str, ...],
    plugin_blockers: tuple[str, ...],
    busy: bool,
    show_update_all: bool,
) -> None:
    if dlg._downloading or dlg._plugin_downloading:  # noqa: SLF001
        dlg.action_btn.hide()
        return

    kind, _item_id = selected_item_key(dlg)
    set_button_accent(dlg.action_btn, accent=not show_update_all)

    if kind == "plugin":
        info = selected_plugin_info(dlg)
        if info is None or info.status != "update_available":
            dlg.action_btn.hide()
            return
        has_verified = info.plugin_id.strip().lower() in dlg._verified_plugin_packages  # noqa: SLF001
        if has_verified:
            dlg.action_btn.setText("Apply Plugin Update")
            dlg.action_btn.setToolTip(
                "Stop active sessions or close Settings to apply the verified plugin update."
                if plugin_blockers
                else f"Apply the verified {info.display_name or info.plugin_id} update now."
            )
            dlg.action_btn.setEnabled((not busy) and (not plugin_blockers))
        else:
            dlg.action_btn.setText("Update Plugin")
            dlg.action_btn.setToolTip(f"Download and update {info.display_name or info.plugin_id}.")
            dlg.action_btn.setEnabled(not busy)
        dlg.action_btn.show()
        return

    if dlg._verified_download is not None:  # noqa: SLF001
        dlg.action_btn.setText(
            "Updating..." if dlg._installing else dlg._install_button_label()  # noqa: SLF001
        )
        dlg.action_btn.setToolTip(dlg._action_button_tooltip(rel, app_blockers))  # noqa: SLF001
        dlg.action_btn.setEnabled((not app_blockers) and (not busy))
        dlg.action_btn.show()
        return
    if can_download_app:
        dlg.action_btn.setText("Download && Update")
        dlg.action_btn.setToolTip(dlg._action_button_tooltip(rel, app_blockers))  # noqa: SLF001
        dlg.action_btn.setEnabled(not busy)
        dlg.action_btn.show()
        return
    dlg.action_btn.hide()


def pending_update_all_targets(dlg: UpdateDialog) -> tuple[list[str], bool]:
    """Return ``(non_skipped_plugin_ids, include_app)`` eligible for ``Update All``."""
    res = dlg._result  # noqa: SLF001
    rel = res.latest if res is not None else None
    include_app = bool(
        res is not None
        and res.update_available
        and not res.skipped
        and rel is not None
        and rel.is_installable
    )
    plugin_ids = [
        u.plugin_id
        for u in ordered_plugin_updates(dlg)
        if u.status == "update_available" and not u.skipped
    ]
    return plugin_ids, include_app


def _sync_update_all_button(
    dlg: UpdateDialog,
    *,
    app_blockers: tuple[str, ...],
    plugin_blockers: tuple[str, ...],
    busy: bool,
) -> bool:
    if dlg._downloading or dlg._plugin_downloading or dlg._installing or dlg._plugin_applying:  # noqa: SLF001
        dlg.update_all_btn.hide()
        return False

    plugin_ids, include_app = pending_update_all_targets(dlg)
    total = len(plugin_ids) + (1 if include_app else 0)
    if total < 2:
        dlg.update_all_btn.hide()
        return False

    plugins_all_deferred_and_blocked = (
        bool(plugin_ids)
        and all(
            pid.strip().lower() in dlg._verified_plugin_packages  # noqa: SLF001
            for pid in plugin_ids
        )
        and bool(plugin_blockers)
    )
    app_deferred_and_blocked = (not include_app) or (
        dlg._verified_download is not None and bool(app_blockers)  # noqa: SLF001
    )
    nothing_actionable_now = plugins_all_deferred_and_blocked or (
        (not plugin_ids) and app_deferred_and_blocked
    )

    dlg.update_all_btn.setText(f"Update All ({total})")
    if include_app and plugin_ids:
        tip = (
            f"Update {len(plugin_ids)} plugin(s) first, then download and install the "
            f"{PRODUCT_NAME} application update."
        )
    else:
        tip = f"Download, verify, and apply all {len(plugin_ids)} pending plugin updates."
    dlg.update_all_btn.setToolTip(tip)
    dlg.update_all_btn.setEnabled((not busy) and (not nothing_actionable_now))
    dlg.update_all_btn.show()
    return True


def sync_update_dialog_ui_state(dlg: UpdateDialog) -> None:
    rel = dlg._result.latest if dlg._result is not None else None  # noqa: SLF001
    has_update = bool(dlg._result is not None and dlg._result.update_available and rel is not None)  # noqa: SLF001
    has_plugin_update = any(
        u.status == "update_available" and not u.skipped
        for u in dlg._plugin_updates.values()  # noqa: SLF001
    )
    has_any_plugin_update = any(
        u.status == "update_available"
        for u in dlg._plugin_updates.values()  # noqa: SLF001
    )
    can_download_app = bool(has_update and rel is not None and rel.is_installable)

    with suspend_dialog_layout_resize(dlg):
        sync_summary_status(dlg)
        app_blockers, plugin_blockers, safety_toggled = _sync_safety_banner(
            dlg,
            has_update=has_update,
            has_plugin_update=has_plugin_update,
        )

        downloading_any = dlg._downloading or dlg._plugin_downloading  # noqa: SLF001
        applying_any = dlg._installing or dlg._plugin_applying  # noqa: SLF001
        busy = dlg._checking or downloading_any or applying_any  # noqa: SLF001

        dlg.check_btn.setEnabled(not busy)
        dlg.channel_combo.setEnabled(not downloading_any and not applying_any)
        dlg.later_btn.setText("Remind Later" if (has_update or has_any_plugin_update) else "Close")
        dlg.later_btn.setVisible(not downloading_any and not applying_any)
        dlg.cancel_dl_btn.setVisible(downloading_any and not dlg._plugin_applying)  # noqa: SLF001

        prev_asset_hidden = dlg.asset_label.isHidden()
        sync_selected_details_ui(dlg, busy=busy)
        asset_toggled = dlg.asset_label.isHidden() != prev_asset_hidden

        show_update_all = _sync_update_all_button(
            dlg,
            app_blockers=app_blockers,
            plugin_blockers=plugin_blockers,
            busy=busy,
        )
        _sync_selected_action_button(
            dlg,
            rel=rel,
            can_download_app=can_download_app,
            app_blockers=app_blockers,
            plugin_blockers=plugin_blockers,
            busy=busy,
            show_update_all=show_update_all,
        )

        if safety_toggled or asset_toggled:
            dlg._sync_dialog_size()  # noqa: SLF001
