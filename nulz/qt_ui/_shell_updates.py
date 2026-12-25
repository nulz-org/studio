"""Coordinated background app + plugin update checking, notifications, and Software Updates."""

from __future__ import annotations

import contextlib
import dataclasses
import html
import sys
import threading
from typing import TYPE_CHECKING

import PySide6
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QWidget

from nulz import PRODUCT_NAME, __version__
from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginInstallResult,
    PluginUpdateInfo,
    VerifiedPluginPackage,
    check_plugin_updates,
    has_installed_external_plugins,
    is_plugin_release_skipped,
)
from nulz.qt_ui.dialogs import SettingsDialog, UpdateDialog
from nulz.updater import (
    InstallSafetyState,
    UpdateCheckResult,
    UpdateClient,
    check_install_safety,
    should_run_background_check,
    versions_equal,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from nulz.plugins.catalog import ReleaseETagCache
    from nulz.qt_ui.shell import DashboardMainWindow

LOG = dashboard_log.logger()

PERIODIC_UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000
UPDATE_TOAST_KEY = "app.update"


class _BackgroundUpdateBridge(QObject):
    update_found = Signal(object)
    check_finished = Signal(object)


def _run_background_plugin_check(  # noqa: PLR0913
    *,
    plugins_dir: Path,
    catalog_svc: object,
    host_api: str,
    include_pre: bool,
    cancel_ev: threading.Event,
    etag_cache: ReleaseETagCache | None,
    skipped_plugins: dict[str, str],
) -> list[PluginUpdateInfo] | None:
    if cancel_ev.is_set():
        return None
    try:
        if not has_installed_external_plugins(plugins_dir):
            return []
        refresher = getattr(catalog_svc, "refresh_remote_entries", None)
        if callable(refresher):
            raw_entries: object = refresher(cancel_event=cancel_ev, etag_cache=etag_cache)
            entries: tuple[CatalogEntry, ...] = (
                tuple(e for e in raw_entries if isinstance(e, CatalogEntry))
                if isinstance(raw_entries, (list, tuple))
                else ()
            )
        else:
            loader = getattr(catalog_svc, "load_entries", None)
            raw_local: object = loader() if callable(loader) else ()
            entries = (
                tuple(e for e in raw_local if isinstance(e, CatalogEntry))
                if isinstance(raw_local, (list, tuple))
                else ()
            )
        return check_plugin_updates(
            plugins_dir,
            entries,
            urlopen_fn=getattr(catalog_svc, "urlopen_fn", None),
            include_prereleases=include_pre,
            host_api_version=host_api,
            cancel_event=cancel_ev,
            etag_cache=etag_cache,
            skipped_releases=skipped_plugins,
        )
    except Exception:
        LOG.debug("background plugin update check failed", exc_info=True)
        return None


def _has_open_plugin_settings_dialog(win: DashboardMainWindow) -> bool:
    settings_dlg = getattr(win, "_active_settings_dialog", None)
    if settings_dlg is not None:
        with contextlib.suppress(RuntimeError):
            if settings_dlg.isVisible() and bool(
                getattr(settings_dlg, "plugin_section_widgets", None)
            ):
                return True
    app = QApplication.instance()
    if isinstance(app, QApplication):
        for widget in app.topLevelWidgets():
            if not isinstance(widget, SettingsDialog):
                continue
            with contextlib.suppress(RuntimeError):
                if widget.isVisible() and bool(getattr(widget, "plugin_section_widgets", None)):
                    return True
    return False


def _format_unified_update_notice(
    app_ver: str,
    plugin_updates: Sequence[PluginUpdateInfo],
) -> tuple[str, str, str]:
    """Return ``(toast_text, desktop_title, desktop_body)`` for available updates."""
    plugin_count = len(plugin_updates)
    if app_ver and plugin_count > 0:
        noun = "plugin update" if plugin_count == 1 else "plugin updates"
        toast = f"Update v{app_ver} and {plugin_count} {noun} available"
        title = f"{PRODUCT_NAME} v{app_ver} + {plugin_count} {noun} available"
        body = "Click to view changelogs and install updates."
        return toast, title, body
    if app_ver:
        return (
            f"Update v{app_ver} available",
            f"{PRODUCT_NAME} v{app_ver} available",
            "Click to view and install the update.",
        )
    if plugin_count == 1:
        upd = plugin_updates[0]
        label = upd.display_name or upd.plugin_id
        tag_suffix = (
            f" ({upd.release.tag_name})"
            if (
                upd.installed_version == upd.latest_version
                and upd.release is not None
                and upd.release.tag_name
            )
            else ""
        )
        toast = f"Plugin update available: {label} v{upd.latest_version}{tag_suffix}"
        return (
            toast,
            f"Plugin update available: {label}",
            f"v{upd.latest_version}{tag_suffix} is ready in Software Updates.",
        )
    toast = f"{plugin_count} plugin updates available"
    return (
        toast,
        f"{plugin_count} plugin updates available",
        "Click to view changelogs and update installed plugins.",
    )


def _reconcile_plugin_info_skipped(
    info: PluginUpdateInfo,
    skipped_map: Mapping[str, str],
) -> PluginUpdateInfo:
    if info.status != "update_available" or info.release is None:
        return info
    now_skipped = is_plugin_release_skipped(
        info.plugin_id,
        info.release.version,
        info.release.tag_name,
        skipped_map,
        sha256=info.effective_remote_sha256,
    )
    if now_skipped == info.skipped:
        return info
    return dataclasses.replace(info, skipped=now_skipped)


class _ShellUpdatesMixin:
    """About dialog, install-safety checks, background app + plugin polling, and update dialog."""

    def open_about_dialog(self: DashboardMainWindow) -> None:
        """Show the native About dialog with version and runtime details."""
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        qt_ver = getattr(PySide6, "__version__", "")
        loaded_plugins = [
            html.escape(f"{rec.manifest.name} v{rec.manifest.version}")
            for rec in self.plugin_host.statuses()
            if rec.state == "loaded" and rec.manifest is not None
        ]
        plugins_html = (
            f"<p style='color:{self._theme.muted};'>Plugins: {', '.join(loaded_plugins)}</p>"
            if loaded_plugins
            else ""
        )
        QMessageBox.about(
            self,
            f"About {PRODUCT_NAME}",
            f"<h3>{PRODUCT_NAME}</h3>"
            f"<p>Version <b>v{__version__}</b></p>"
            "<p>Real-time CAN bus telemetry, replay analysis, and offline ECU ROM "
            "calibration workbench.</p>"
            f"{plugins_html}"
            f"<p style='color:{self._theme.muted};'>Python {py_ver} \u00b7 PySide6 {qt_ver}</p>",
        )

    def install_safety_state(self: DashboardMainWindow) -> InstallSafetyState:
        """Return active recording/flashing/live/live-tuning/settings flags for safety gating."""
        pending = tuple(getattr(self.controller, "_pending_resources", ()))
        pending_recording_io = any(
            getattr(origin, "resource", "") in {"mlg", "trc", "excerpt"} for origin in pending
        )
        pending_live_io = any(
            getattr(origin, "resource", "") in {"protocol", "external"} for origin in pending
        )
        bus_rec = getattr(self.controller, "bus_recording", None)
        bus_writer_active = bool(bus_rec.is_active()) if bus_rec is not None else False
        recording = (
            (self.controller.recorder is not None) or bus_writer_active or pending_recording_io
        )
        flashing = bool(self._flashing_active)
        worker_name = getattr(getattr(self.controller, "worker", None), "name", "")
        live_can = bool(
            self.controller.source_is_active()
            and self.controller.player is None
            and self.controller.replay_loading is None
            and worker_name != "replay-loader"
            and not self.controller.demo_source
        )
        retiring_live = bool(getattr(self.controller, "active_retiring_live_workers", tuple)())
        live_protocols = bool(self.controller.active_protocol_sessions())
        live_sensors = bool(self.controller.active_external_sensors())

        rom_plugin = getattr(self, "rom_plugin", None)
        lt_mgr = getattr(rom_plugin, "live_tuning", None) if rom_plugin is not None else None
        live_tuning_armed = bool(getattr(lt_mgr, "armed", False))

        plugin_settings_open = _has_open_plugin_settings_dialog(self)

        return InstallSafetyState(
            recording=recording,
            flashing=flashing,
            live_connected=(
                live_can or retiring_live or live_protocols or live_sensors or pending_live_io
            ),
            live_tuning_armed=live_tuning_armed,
            plugin_settings_dialog_open=plugin_settings_open,
        )

    def _effective_qpa_platform(
        self: DashboardMainWindow, override: str | None = None
    ) -> str | None:
        if override is not None:
            return override
        app = QApplication.instance()
        if isinstance(app, QApplication):
            name = str(app.platformName()).strip()
            if name:
                return name
        return None

    def _load_catalog_entries_local_safe(self: DashboardMainWindow) -> tuple[CatalogEntry, ...]:
        try:
            return tuple(self.services.plugin_catalog.load_entries())
        except Exception:  # noqa: BLE001
            return ()

    def _refresh_catalog_entries_worker(
        self: DashboardMainWindow,
        cancel_ev: threading.Event,
    ) -> tuple[CatalogEntry, ...]:
        svc = self.services.plugin_catalog
        refresher = getattr(svc, "refresh_remote_entries", None)
        if callable(refresher):
            try:
                raw: object = refresher(
                    cancel_event=cancel_ev,
                    etag_cache=self._release_etag_cache,
                )
                if isinstance(raw, (list, tuple)):
                    return tuple(e for e in raw if isinstance(e, CatalogEntry))
            except Exception:
                LOG.debug("background remote catalog refresh failed", exc_info=True)
        return self._load_catalog_entries_local_safe()

    def _maybe_start_background_update_check(
        self: DashboardMainWindow,
        *,
        qpa_platform: str | None = None,
    ) -> bool:
        """Run a non-blocking startup or periodic app + plugin update check when allowed."""
        if (
            self.closed
            or self._active_update_dialog is not None
            or self._active_plugins_dialog is not None
            or self._plugin_apply_in_flight
            or self._bg_update_in_flight
        ):
            return False
        s = self.controller.settings
        if not should_run_background_check(
            auto_check_updates=bool(s.auto_check_updates),
            smoke_test=bool(self.plan.smoke_test),
            safety=self.install_safety_state(),
            qpa_platform=self._effective_qpa_platform(qpa_platform),
        ):
            return False
        self._bg_update_in_flight = True
        channel = s.update_channel
        skipped = s.skipped_version
        skipped_plugins = dict(s.skipped_plugin_releases)
        plugins_dir = self._plugins_dir
        host_api = self.plugin_host.api_version
        include_pre = channel == "prerelease"
        cancel_ev = self._update_cancel_event
        etag_cache = self._release_etag_cache
        client_factory = self.services.updates.create_client
        catalog_svc = self.services.plugin_catalog
        bridge = self._update_bridge

        def _worker() -> None:
            app_result: UpdateCheckResult | None = None
            plugin_results: list[PluginUpdateInfo] | None = None
            try:
                try:
                    client = client_factory()
                    app_result = client.check_for_updates(
                        channel=channel,
                        skipped_version=skipped,
                        cancel_event=cancel_ev,
                        etag_cache=etag_cache,
                    )
                except Exception:
                    LOG.debug("background app update check failed", exc_info=True)
                    app_result = None

                plugin_results = _run_background_plugin_check(
                    plugins_dir=plugins_dir,
                    catalog_svc=catalog_svc,
                    host_api=host_api,
                    include_pre=include_pre,
                    cancel_ev=cancel_ev,
                    etag_cache=etag_cache,
                    skipped_plugins=skipped_plugins,
                )
            finally:
                if not cancel_ev.is_set():
                    with contextlib.suppress(RuntimeError):
                        bridge.check_finished.emit((app_result, plugin_results, channel))

        try:
            threading.Thread(
                target=_worker,
                name="nulz-bg-update-check",
                daemon=True,
            ).start()
        except RuntimeError:
            self._bg_update_in_flight = False
            return False
        return True

    def _notifiable_plugin_updates(self: DashboardMainWindow) -> list[PluginUpdateInfo]:
        if (
            self._plugin_updates_channel
            and self._plugin_updates_channel != self.controller.settings.update_channel
        ):
            return []
        skipped_map = self.controller.settings.skipped_plugin_releases
        notifiable: list[PluginUpdateInfo] = []
        for pid, info in sorted(self._available_plugin_updates.items()):
            reconciled = _reconcile_plugin_info_skipped(info, skipped_map)
            self._available_plugin_updates[pid] = reconciled
            if reconciled.should_notify:
                notifiable.append(reconciled)
        return notifiable

    def _current_notify_key(
        self: DashboardMainWindow,
    ) -> tuple[str, list[PluginUpdateInfo], tuple[object, ...] | None]:
        s = self.controller.settings
        app_ver = ""
        if (
            self._available_update is not None
            and self._available_update.should_notify
            and self._available_update.latest is not None
            and self._available_update.channel == s.update_channel
            and not (
                s.skipped_version
                and versions_equal(self._available_update.latest.version, s.skipped_version)
            )
        ):
            app_ver = self._available_update.latest.version
        plugin_updates = self._notifiable_plugin_updates()
        if not app_ver and not plugin_updates:
            return "", [], None
        plugin_key = tuple(
            (
                u.plugin_id,
                u.latest_version,
                u.release.tag_name if u.release is not None else "",
                u.effective_remote_sha256,
            )
            for u in plugin_updates
        )
        return app_ver, plugin_updates, (s.update_channel, app_ver, plugin_key)

    def _push_update_toast(self: DashboardMainWindow, toast_text: str) -> None:
        self.toasts.push(
            toast_text,
            persistent=True,
            toast_key=UPDATE_TOAST_KEY,
            action_label="Update",
            on_action=self._on_update_notification_clicked,
            dismiss_on_action=False,
        )

    def _maybe_push_unified_update_notification(self: DashboardMainWindow) -> None:
        s = self.controller.settings
        app_ver, plugin_updates, notify_key = self._current_notify_key()
        self._sync_menu_states(force=True)
        if notify_key is None:
            self._notified_update_key = None
            self.toasts.dismiss(UPDATE_TOAST_KEY)
            return
        if not s.auto_check_updates or check_install_safety(self.install_safety_state()):
            return
        if self._notified_update_key == notify_key:
            return
        self._notified_update_key = notify_key
        toast_text, desktop_title, desktop_body = _format_unified_update_notice(
            app_ver, plugin_updates
        )
        self._push_update_toast(toast_text)
        self.notifier.notify(
            desktop_title,
            desktop_body,
            enabled=bool(self.controller.settings.agent.desktop_notifications),
            only_when_inactive=True,
            is_surface_visible=True,
            on_click=self._on_update_notification_clicked,
        )

    def _apply_app_update_check_result(
        self: DashboardMainWindow,
        app_res: object,
    ) -> None:
        if not isinstance(app_res, UpdateCheckResult):
            return
        if not app_res.update_available or app_res.latest is None:
            self._available_update = None
        elif app_res.should_notify:
            self._available_update = app_res

    def _on_background_check_finished(self: DashboardMainWindow, result: object) -> None:
        self._bg_update_in_flight = False
        if (
            self.closed
            or self._active_update_dialog is not None
            or self._active_plugins_dialog is not None
            or self._plugin_apply_in_flight
        ):
            return
        s = self.controller.settings
        if isinstance(result, UpdateCheckResult):
            if result.channel != s.update_channel:
                return
            self._apply_app_update_check_result(result)
        elif isinstance(result, tuple) and len(result) == 3:
            app_res, plugin_res, checked_channel = result
            if checked_channel != s.update_channel:
                return
            self._apply_app_update_check_result(app_res)
            if isinstance(plugin_res, list):
                self._available_plugin_updates = {
                    info.plugin_id.strip().lower(): _reconcile_plugin_info_skipped(
                        info, s.skipped_plugin_releases
                    )
                    for info in plugin_res
                    if isinstance(info, PluginUpdateInfo)
                }
                self._plugin_updates_channel = checked_channel
        else:
            return
        self._reconcile_available_update()
        self._maybe_push_unified_update_notification()

    def _reconcile_available_update(self: DashboardMainWindow) -> None:
        s = self.controller.settings
        if self._available_update is not None:
            latest = self._available_update.latest
            if (
                latest is None
                or not self._available_update.should_notify
                or self._available_update.channel != s.update_channel
                or (s.skipped_version and versions_equal(latest.version, s.skipped_version))
            ):
                self._available_update = None
        if self._plugin_updates_channel and self._plugin_updates_channel != s.update_channel:
            self._available_plugin_updates.clear()
            self._plugin_updates_channel = ""
        for pid, info in list(self._available_plugin_updates.items()):
            self._available_plugin_updates[pid] = _reconcile_plugin_info_skipped(
                info, s.skipped_plugin_releases
            )
        app_ver, plugin_updates, notify_key = self._current_notify_key()
        if notify_key is None:
            self.toasts.dismiss(UPDATE_TOAST_KEY)
            self._notified_update_key = None
        elif self._notified_update_key != notify_key and self.toasts.has_toast(UPDATE_TOAST_KEY):
            if not s.auto_check_updates or check_install_safety(self.install_safety_state()):
                self.toasts.dismiss(UPDATE_TOAST_KEY)
                self._notified_update_key = None
            else:
                self._notified_update_key = notify_key
                toast_text, _title, _body = _format_unified_update_notice(app_ver, plugin_updates)
                self._push_update_toast(toast_text)

    def _on_update_notification_clicked(self: DashboardMainWindow) -> None:
        if self.closed:
            return
        if self._active_update_dialog is not None:
            self.open_update_dialog(auto_check=None)
            return
        app = QApplication.instance()
        if isinstance(app, QApplication) and app.activeModalWidget() is not None:
            return
        self.open_update_dialog(auto_check=None)

    def _on_background_update_found(self: DashboardMainWindow, result: object) -> None:
        if (
            self.closed
            or self._active_update_dialog is not None
            or self._active_plugins_dialog is not None
            or self._plugin_apply_in_flight
            or not isinstance(result, UpdateCheckResult)
        ):
            return
        s = self.controller.settings
        if not s.auto_check_updates or not result.should_notify or result.latest is None:
            return
        if result.channel != s.update_channel:
            return
        if s.skipped_version and versions_equal(result.latest.version, s.skipped_version):
            return
        if check_install_safety(self.install_safety_state()):
            return
        self._available_update = result
        self._maybe_push_unified_update_notification()

    def _save_update_preferences(
        self: DashboardMainWindow,
        auto_check_updates: bool,  # noqa: FBT001
        update_channel: str,
        skipped_version: str,
    ) -> None:
        self.controller.store_settings(
            auto_check_updates=bool(auto_check_updates),
            update_channel=dashboard_settings.normalize_update_channel(update_channel),
            skipped_version=dashboard_settings.normalize_skipped_version(skipped_version),
        )
        self._reconcile_available_update()
        self._sync_menu_states(force=True)

    def _save_skipped_plugin_releases(
        self: DashboardMainWindow,
        skipped_releases: Mapping[str, str],
    ) -> None:
        norm = dashboard_settings.normalize_skipped_plugin_releases(skipped_releases)
        self.controller.store_settings(skipped_plugin_releases=norm)
        self._reconcile_available_update()
        self._sync_menu_states(force=True)

    def _sync_plugin_updates_from_dialog(
        self: DashboardMainWindow,
        updates: Mapping[str, PluginUpdateInfo],
    ) -> None:
        skipped_map = self.controller.settings.skipped_plugin_releases
        self._available_plugin_updates = {
            pid.strip().lower(): _reconcile_plugin_info_skipped(info, skipped_map)
            for pid, info in updates.items()
        }
        self._plugin_updates_channel = self.controller.settings.update_channel
        self._reconcile_available_update()
        self._sync_menu_states(force=True)

    def _mark_plugin_updated_in_cache(
        self: DashboardMainWindow,
        result: PluginInstallResult,
    ) -> None:
        pid = result.plugin_id.strip().lower()
        existing = self._available_plugin_updates.get(pid)
        display_name = result.manifest.name or (existing.display_name if existing else pid)
        self._available_plugin_updates[pid] = PluginUpdateInfo(
            plugin_id=pid,
            installed_version=result.version,
            latest_version=result.version,
            status="up_to_date",
            github_repo=result.meta.github_repo,
            installed_tag=result.meta.release_tag,
            installed_sha256=result.sha256,
            display_name=display_name,
        )
        if not self._plugin_updates_channel:
            self._plugin_updates_channel = self.controller.settings.update_channel
        self._reconcile_available_update()
        self._sync_menu_states(force=True)

    def _apply_plugin_update_from_dialog(
        self: DashboardMainWindow,
        verified: VerifiedPluginPackage,
    ) -> tuple[bool, PluginInstallResult | None, str]:
        return self.apply_verified_plugin_live(
            verified,
            overwrite=True,
            enable_on_fresh=False,
            allow_existing_disabled=True,
        )

    def confirm_close_for_update(self: DashboardMainWindow) -> bool:
        """Run window close-guards and unsaved-work prompts before spawning an update installer."""
        self._pending_discard_workspace = False
        if self.closed or self._flashing_active or self._plugin_apply_in_flight:
            return False
        for guard in tuple(self._close_guards):
            if not guard():
                return False
        if self.is_workspace_dirty():
            if not self.confirm_unsaved_workspace_changes(
                "install the update and close the application",
                discard_reverts_workspace=False,
            ):
                return False
            if self.is_workspace_dirty():
                self._pending_discard_workspace = True
        return True

    def _apply_pending_workspace_discard(self: DashboardMainWindow) -> None:
        if not self._pending_discard_workspace:
            return
        self._pending_discard_workspace = False
        if self.closed:
            return
        self._workspace = self._saved_workspace
        self.controller.store_settings(workspace=self._saved_workspace)
        self.controller.flush_settings(timeout=1.5)
        self._refresh_window_title()

    def _quit_for_update(self: DashboardMainWindow) -> None:
        app = QApplication.instance()
        if self.closed:
            if app is not None:
                app.quit()
            return
        if isinstance(app, QApplication):
            for widget in list(app.topLevelWidgets()):
                if widget is self or not isinstance(widget, QDialog) or not widget.isVisible():
                    continue
                if isinstance(widget, SettingsDialog):
                    widget._committed = True  # noqa: SLF001
                with contextlib.suppress(RuntimeError):
                    widget.reject()
        self._apply_pending_workspace_discard()
        self._update_quit_approved = True
        self.close()
        if bool(getattr(self, "closed", False)):
            if app is not None:
                app.quit()
        else:
            self._update_quit_approved = False

    def _sync_available_update_after_dialog(
        self: DashboardMainWindow,
        res: UpdateCheckResult | None,
        plugin_updates: Mapping[str, PluginUpdateInfo] | None = None,
    ) -> None:
        if res is not None and res.channel == self.controller.settings.update_channel:
            if (
                res.should_notify
                and res.latest is not None
                and not versions_equal(res.latest.version, self.controller.settings.skipped_version)
            ):
                self._available_update = res
            elif not res.update_available or res.latest is None:
                self._available_update = None
        if plugin_updates is not None:
            self._sync_plugin_updates_from_dialog(plugin_updates)
        else:
            self._reconcile_available_update()
            self._sync_menu_states(force=True)
        _app_ver, _plugins, notify_key = self._current_notify_key()
        self._notified_update_key = notify_key

    def open_update_dialog(
        self: DashboardMainWindow,
        *,
        auto_check: bool | None = None,
        client: UpdateClient | None = None,
        initial_preferences: tuple[bool, str, str] | None = None,
        parent: QWidget | None = None,
    ) -> tuple[bool, bool]:
        """Open the unified operator-confirmed Software Updates dialog (app + plugins)."""
        if self._active_update_dialog is not None:
            try:
                self._active_update_dialog.raise_()
                self._active_update_dialog.activateWindow()
            except RuntimeError:
                self._active_update_dialog = None
            else:
                return (False, False)

        s = self.controller.settings
        if initial_preferences is not None:
            auto_upd, channel, skipped = initial_preferences
        else:
            auto_upd = bool(s.auto_check_updates)
            channel = s.update_channel
            skipped = s.skipped_version

        initial: UpdateCheckResult | None = None
        if (
            self._available_update is not None
            and self._available_update.latest is not None
            and self._available_update.channel == channel
            and not (skipped and versions_equal(self._available_update.latest.version, skipped))
            and auto_check is not True
        ):
            initial = self._available_update
        plugin_channel_matches = (
            not self._plugin_updates_channel or self._plugin_updates_channel == channel
        )
        cached_plugin_updates = self._available_plugin_updates if plugin_channel_matches else {}
        has_cached_plugins = (
            any(u.should_notify for u in cached_plugin_updates.values()) and auto_check is not True
        )
        should_start_check = (
            (initial is None and not has_cached_plugins) if auto_check is None else bool(auto_check)
        )

        can_refresh_remote = callable(
            getattr(self.services.plugin_catalog, "refresh_remote_entries", None)
        )
        dlg = UpdateDialog(
            auto_check_updates=bool(auto_upd),
            update_channel=channel,
            skipped_version=skipped,
            initial_result=initial,
            auto_start_check=should_start_check,
            client=client if client is not None else self.services.updates.create_client(),
            safety_provider=self.install_safety_state,
            on_save_preferences=self._save_update_preferences,
            on_confirm_quit=self.confirm_close_for_update,
            on_request_quit=None,
            install_popen_fn=self.services.updates.popen_fn,
            etag_cache=self._release_etag_cache,
            plugins_dir=self._plugins_dir,
            catalog_entries=self._load_catalog_entries_local_safe(),
            catalog_refresher=(
                self._refresh_catalog_entries_worker if can_refresh_remote else None
            ),
            plugin_urlopen_fn=self.services.plugin_catalog.urlopen_fn,
            host_api_version=self.plugin_host.api_version,
            initial_plugin_updates=cached_plugin_updates,
            skipped_plugin_releases=s.skipped_plugin_releases,
            on_save_skipped_plugin_releases=self._save_skipped_plugin_releases,
            on_apply_verified_plugin=self._apply_plugin_update_from_dialog,
            on_plugin_updates_changed=self._sync_plugin_updates_from_dialog,
            parent=self if parent is None else parent,
        )
        self.toasts.dismiss(UPDATE_TOAST_KEY)
        self._active_update_dialog = dlg
        prefs_modified = False
        quit_requested = False
        try:
            dlg.exec()
            prefs_modified = bool(dlg.preferences_modified)
            quit_requested = bool(dlg.quit_requested)
            if not self.closed and not quit_requested:
                dlg_plugin_updates = getattr(dlg, "plugin_updates", None)
                self._sync_available_update_after_dialog(
                    dlg.current_result,
                    dlg_plugin_updates if isinstance(dlg_plugin_updates, dict) else None,
                )
        finally:
            self._active_update_dialog = None
            dlg.deleteLater()
            if not quit_requested:
                self._pending_discard_workspace = False
                self._update_quit_approved = False

        if quit_requested and not self.closed:
            self._apply_pending_workspace_discard()
            self._update_quit_approved = True
            QTimer.singleShot(0, self._quit_for_update)
        return (prefs_modified, quit_requested)
