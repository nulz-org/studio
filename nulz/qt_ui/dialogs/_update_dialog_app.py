"""Application update rendering, download/install helpers, and UI state sync for UpdateDialog."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from nulz import PRODUCT_NAME
from nulz.qt_ui.dialogs._update_dialog_plugins import sync_plugin_selection_ui
from nulz.qt_ui.dialogs._update_dialog_ui import _format_bytes, _safe_emit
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
    extract_changelog_markdown,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.dialogs.update_dialog import UpdateDialog


def update_asset_summary(dlg: UpdateDialog, release: ReleaseInfo) -> None:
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


def render_app_update_result(dlg: UpdateDialog, result: UpdateCheckResult) -> None:
    dlg._result = result  # noqa: SLF001
    latest = result.latest
    if latest is None:
        dlg.status_label.setText("No releases found for this channel.")
        dlg.notes_browser.clear()
        dlg.notes_browser.hide()
        dlg.asset_label.hide()
        dlg._sync_ui_state()  # noqa: SLF001
        dlg._sync_dialog_size()  # noqa: SLF001
        return

    if result.update_available:
        skip_note = " (previously skipped)" if result.skipped else ""
        pre_tag = " [pre-release]" if latest.prerelease else ""
        span_note = (
            f" ({len(result.releases_between)} releases since v{result.current_version})"
            if len(result.releases_between) > 1
            else ""
        )
        dlg.status_label.setText(
            f"Update available: v{latest.version}{pre_tag}{span_note}{skip_note}"
        )
        changelog = result.changelog_markdown or extract_changelog_markdown(latest.body)
        if changelog:
            try:
                dlg.notes_browser.setMarkdown(changelog)
            except Exception:  # noqa: BLE001
                dlg.notes_browser.setPlainText(changelog)
            dlg.notes_browser.show()
        else:
            dlg.notes_browser.clear()
            dlg.notes_browser.hide()
        update_asset_summary(dlg, latest)
    else:
        dlg.status_label.setText(f"You're up to date (v{result.current_version}).")
        dlg.notes_browser.clear()
        dlg.notes_browser.hide()
        dlg.asset_label.hide()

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
    dlg._downloading = False  # noqa: SLF001
    auto_install = dlg._auto_install_on_finish  # noqa: SLF001
    dlg._auto_install_on_finish = False  # noqa: SLF001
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
    dlg._sync_ui_state()  # noqa: SLF001
    dlg._sync_dialog_size()  # noqa: SLF001


def on_app_download_failed(dlg: UpdateDialog, seq: int, error_text: str) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    dlg._downloading = False  # noqa: SLF001
    dlg._verified_download = None  # noqa: SLF001
    dlg._auto_install_on_finish = False  # noqa: SLF001
    dlg.progress_bar.setRange(0, 100)
    dlg.progress_bar.setValue(0)
    dlg.progress_bar.hide()
    dlg.progress_detail.setText(f"Download failed: {error_text}")
    dlg.progress_detail.show()
    dlg._sync_ui_state()  # noqa: SLF001
    dlg._sync_dialog_size()  # noqa: SLF001


def on_app_download_cancelled(dlg: UpdateDialog, seq: int) -> None:
    if dlg._closed or seq != dlg._op_seq:  # noqa: SLF001
        return
    dlg._downloading = False  # noqa: SLF001
    dlg._verified_download = None  # noqa: SLF001
    dlg._auto_install_on_finish = False  # noqa: SLF001
    dlg.progress_bar.setRange(0, 100)
    dlg.progress_bar.setValue(0)
    dlg.progress_bar.hide()
    dlg.progress_detail.setText("Download cancelled.")
    dlg.progress_detail.show()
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
        if not should_quit:
            dlg.progress_bar.setRange(0, 100)
            dlg.progress_bar.hide()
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
    safety = dlg._safety_provider()  # noqa: SLF001
    if check_install_safety(safety):
        dlg._sync_ui_state()  # noqa: SLF001
        return

    dlg._installing = True  # noqa: SLF001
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
        prefix = "Install blocked" if isinstance(exc, UnsafeInstallError) else "Update failed"
        dlg.progress_detail.setText(f"{prefix}: {exc}")
        dlg.progress_detail.show()
        if isinstance(exc, ChecksumError):
            dlg._verified_download = None  # noqa: SLF001
        return
    finally:
        _finish_install_ui(dlg, should_quit=should_quit)

    if outcome is None:
        return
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
) -> tuple[tuple[str, ...], bool]:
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
    return app_blockers, (dlg.safety_banner.isHidden() != prev_hidden)


def _sync_primary_action_button(
    dlg: UpdateDialog,
    *,
    rel: ReleaseInfo | None,
    can_download: bool,
    app_blockers: tuple[str, ...],
    busy: bool,
) -> None:
    if dlg._downloading:  # noqa: SLF001
        dlg.action_btn.hide()
        return
    if dlg._verified_download is not None:  # noqa: SLF001
        dlg.action_btn.setText(
            "Updating..." if dlg._installing else dlg._install_button_label()  # noqa: SLF001
        )
        dlg.action_btn.setToolTip(dlg._action_button_tooltip(rel, app_blockers))  # noqa: SLF001
        dlg.action_btn.setEnabled((not app_blockers) and (not busy))
        dlg.action_btn.show()
        return
    if can_download:
        dlg.action_btn.setText("Download && Update")
        dlg.action_btn.setToolTip(dlg._action_button_tooltip(rel, app_blockers))  # noqa: SLF001
        dlg.action_btn.setEnabled(not busy)
        dlg.action_btn.show()
        return
    dlg.action_btn.hide()


def sync_update_dialog_ui_state(dlg: UpdateDialog) -> None:
    rel = dlg._result.latest if dlg._result is not None else None  # noqa: SLF001
    has_update = bool(dlg._result is not None and dlg._result.update_available and rel is not None)  # noqa: SLF001
    has_plugin_update = any(
        u.status == "update_available"
        for u in dlg._plugin_updates.values()  # noqa: SLF001
    )
    already_skipped = bool(dlg._result is not None and dlg._result.skipped)  # noqa: SLF001
    can_download = bool(has_update and rel is not None and rel.is_installable)

    app_blockers, safety_toggled = _sync_safety_banner(
        dlg,
        has_update=has_update,
        has_plugin_update=has_plugin_update,
    )

    downloading_any = dlg._downloading or dlg._plugin_downloading  # noqa: SLF001
    applying_any = dlg._installing or dlg._plugin_applying  # noqa: SLF001
    busy = dlg._checking or downloading_any or applying_any  # noqa: SLF001
    dlg.check_btn.setEnabled(not busy)
    dlg.channel_combo.setEnabled(not downloading_any and not applying_any)

    dlg.open_page_btn.setVisible(
        bool(not dlg._checking and has_update and rel is not None and rel.html_url)  # noqa: SLF001
    )
    dlg.open_page_btn.setEnabled(not applying_any)
    dlg.skip_btn.setVisible(has_update and not already_skipped and not busy)
    dlg.later_btn.setText("Remind Later" if (has_update or has_plugin_update) else "Close")
    dlg.later_btn.setVisible(not downloading_any and not applying_any)
    dlg.cancel_dl_btn.setVisible(downloading_any and not dlg._plugin_applying)  # noqa: SLF001

    _sync_primary_action_button(
        dlg,
        rel=rel,
        can_download=can_download,
        app_blockers=app_blockers,
        busy=busy,
    )

    if not dlg.plugin_section.isHidden():
        sync_plugin_selection_ui(dlg)
    if safety_toggled:
        dlg._sync_dialog_size()  # noqa: SLF001
