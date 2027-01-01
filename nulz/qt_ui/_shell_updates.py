"""Coordinated background app + plugin update checking, notifications, and Software Updates."""

from __future__ import annotations

import contextlib
import threading
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from nulz import SUPPORT_URL, __version__
from nulz import analytics as dashboard_analytics
from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.plugins.catalog import (
    CatalogEntry,
    PluginInstallResult,
    PluginUpdateInfo,
    VerifiedPluginPackage,
)
from nulz.qt_ui._shell_modeless import (
    handle_open_update_singleton_guards,
    is_modal_parent,
    present_singleton_dialog,
    sync_open_settings_update_preferences,
    update_dialog_safety_state,
)
from nulz.qt_ui._shell_updates_helpers import (
    _call_catalog_loader,
    _call_catalog_refresher,
    _format_unified_update_notice,
    _has_active_live_bus,
    _has_open_plugin_settings_dialog,
    _reconcile_plugin_info_skipped,
    _run_background_plugin_check,
)
from nulz.qt_ui.dialogs import AboutDialog, SettingsDialog, UpdateDialog
from nulz.qt_ui.dialogs.about_dialog import open_external_url
from nulz.updater import (
    InstallSafetyState,
    UpdateCheckResult,
    UpdateClient,
    check_install_safety,
    should_run_background_check,
    versions_equal,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.qt_ui.shell import DashboardMainWindow

LOG = dashboard_log.logger()

PERIODIC_UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000
UPDATE_TOAST_KEY = "app.update"


class _BackgroundUpdateBridge(QObject):
    update_found = Signal(object)
    check_finished = Signal(object)


class _ShellUpdatesMixin:
    """About dialog, install-safety checks, background app + plugin polling, and update dialog."""

    def open_external_url(self: DashboardMainWindow, url: str) -> bool:
        """Open an external HTTPS URL in the system browser."""
        return open_external_url(url)

    def open_support_url(self: DashboardMainWindow) -> None:
        """Open the nulz project support page in the default browser."""
        if self.open_external_url(SUPPORT_URL):
            dashboard_analytics.track("support_link_opened", {"source": "help_menu"})

    def open_about_dialog(self: DashboardMainWindow) -> None:
        """Show the themed About dialog with runtime metadata, links, and Donate CTA."""
        loaded_plugins = [
            f"{rec.manifest.name} v{rec.manifest.version}"
            for rec in self.plugin_host.statuses()
            if rec.state == "loaded" and rec.manifest is not None
        ]
        dlg = AboutDialog(
            theme=self._theme,
            version=__version__,
            plugin_api_version=self.plugin_host.api_version,
            loaded_plugins=loaded_plugins,
            url_opener=self.open_external_url,
            check_updates_enabled=not self.bus_exclusive_active,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.check_updates_requested:
            self.open_update_dialog()

    def _has_active_live_bus(self: DashboardMainWindow) -> bool:
        return _has_active_live_bus(self)

    def install_safety_state(self: DashboardMainWindow) -> InstallSafetyState:
        """Return active recording/flashing/live/live-tuning/settings flags for safety gating."""
        pending = tuple(getattr(self.controller, "_pending_resources", ()))
        pending_recording_io = any(
            getattr(origin, "resource", "") in {"mlg", "trc", "excerpt"} for origin in pending
        )
        bus_rec = getattr(self.controller, "bus_recording", None)
        bus_writer_active = bool(bus_rec.is_active()) if bus_rec is not None else False
        recording = (
            (self.controller.recorder is not None) or bus_writer_active or pending_recording_io
        )
        flashing = bool(self._flashing_active)
        service_action_active = bool(getattr(self, "_service_action_active", False))
        other_bus_exclusive = bool(
            getattr(self.controller, "bus_exclusive_active", False)
            and not flashing
            and not service_action_active
        )
        rom_plugin = getattr(self, "rom_plugin", None)
        lt_mgr = getattr(rom_plugin, "live_tuning", None) if rom_plugin is not None else None
        return InstallSafetyState(
            recording=recording,
            flashing=flashing,
            live_connected=self._has_active_live_bus() or other_bus_exclusive,
            live_tuning_armed=bool(getattr(lt_mgr, "armed", False)),
            service_action_active=service_action_active,
            plugin_settings_dialog_open=_has_open_plugin_settings_dialog(self),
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

    def _load_catalog_entries_local_safe(
        self: DashboardMainWindow,
        *,
        include_prereleases: bool | None = None,
    ) -> tuple[CatalogEntry, ...]:
        eff_pre = (
            self.controller.settings.update_channel == "prerelease"
            if include_prereleases is None
            else bool(include_prereleases)
        )
        try:
            return _call_catalog_loader(
                self.services.plugin_catalog.load_entries,
                include_prereleases=eff_pre,
            )
        except Exception:  # noqa: BLE001
            return ()

    def _invalidate_background_update_check(self: DashboardMainWindow) -> None:
        """Cancel and invalidate any in-flight background update check generation."""
        self._bg_update_seq += 1
        self._bg_update_in_flight = False
        self._bg_update_channel = ""
        prev_cancel = self._bg_update_cancel
        self._bg_update_cancel = None
        if prev_cancel is not None:
            prev_cancel.set()

    def _refresh_catalog_entries_worker(
        self: DashboardMainWindow,
        cancel_ev: threading.Event,
        *,
        include_prereleases: bool | None = None,
    ) -> tuple[CatalogEntry, ...]:
        svc = self.services.plugin_catalog
        refresher = getattr(svc, "refresh_remote_entries", None)
        if callable(refresher):
            eff_pre = (
                self.controller.settings.update_channel == "prerelease"
                if include_prereleases is None
                else bool(include_prereleases)
            )
            try:
                refreshed = _call_catalog_refresher(
                    refresher,
                    include_prereleases=eff_pre,
                    cancel_event=cancel_ev,
                    etag_cache=self._release_etag_cache,
                )
                if refreshed:
                    return refreshed
            except Exception:
                LOG.debug("background remote catalog refresh failed", exc_info=True)
        return self._load_catalog_entries_local_safe(include_prereleases=include_prereleases)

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
        channel = s.update_channel
        self._bg_update_seq += 1
        seq = self._bg_update_seq
        cancel_ev = threading.Event()
        self._bg_update_cancel = cancel_ev
        self._bg_update_channel = channel
        self._bg_update_in_flight = True
        skipped = s.skipped_version
        skipped_plugins = dict(s.skipped_plugin_releases)
        plugins_dir = self._plugins_dir
        host_api = self.plugin_host.api_version
        include_pre = channel == "prerelease"
        shutdown_ev = self._update_cancel_event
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
                if not cancel_ev.is_set() and not shutdown_ev.is_set():
                    with contextlib.suppress(RuntimeError):
                        bridge.check_finished.emit((seq, app_result, plugin_results, channel))

        try:
            threading.Thread(
                target=_worker,
                name="nulz-bg-update-check",
                daemon=True,
            ).start()
        except RuntimeError:
            self._invalidate_background_update_check()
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
        if isinstance(result, tuple) and len(result) == 4:
            seq, app_res, plugin_res, checked_channel = result
            if not isinstance(seq, int) or seq != self._bg_update_seq:
                return
            self._bg_update_in_flight = False
            self._bg_update_cancel = None
            self._bg_update_channel = ""
            if (
                self.closed
                or self._active_update_dialog is not None
                or self._active_plugins_dialog is not None
                or self._plugin_apply_in_flight
            ):
                return
            s = self.controller.settings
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
        elif isinstance(result, UpdateCheckResult):
            if (
                self._bg_update_in_flight
                or self.closed
                or self._active_update_dialog is not None
                or self._active_plugins_dialog is not None
                or self._plugin_apply_in_flight
            ):
                return
            s = self.controller.settings
            if result.channel != s.update_channel:
                return
            self._apply_app_update_check_result(result)
        else:
            return
        self._reconcile_available_update()
        dashboard_analytics.track(
            "update_check_completed",
            {
                "trigger": "auto",
                "channel": self.controller.settings.update_channel,
                "app_update_available": self._available_update is not None,
                "plugin_updates_count": sum(
                    1 for info in self._available_plugin_updates.values() if info.should_notify
                ),
            },
        )
        self._maybe_push_unified_update_notification()

    def _reconcile_available_update(self: DashboardMainWindow) -> None:
        s = self.controller.settings
        if (
            self._bg_update_in_flight
            and self._bg_update_channel
            and self._bg_update_channel != s.update_channel
        ):
            self._invalidate_background_update_check()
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
        prev_channel = self.controller.settings.update_channel
        prev_explicit = self.controller.settings.update_channel_explicit
        norm_channel = dashboard_settings.normalize_update_channel(update_channel)
        norm_skipped = dashboard_settings.normalize_skipped_version(skipped_version)
        self.controller.store_settings(
            auto_check_updates=bool(auto_check_updates),
            update_channel=norm_channel,
            update_channel_explicit=bool(prev_explicit or norm_channel != prev_channel),
            skipped_version=norm_skipped,
        )
        if norm_channel != prev_channel:
            self._invalidate_background_update_check()
        self._reconcile_available_update()
        sync_open_settings_update_preferences(
            self,
            auto_check_updates=bool(auto_check_updates),
            update_channel=norm_channel,
            skipped_version=norm_skipped,
        )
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
        channel: str | None = None,
    ) -> None:
        cur_channel = self.controller.settings.update_channel
        if channel is not None and channel != cur_channel:
            return
        skipped_map = self.controller.settings.skipped_plugin_releases
        self._available_plugin_updates = {
            pid.strip().lower(): _reconcile_plugin_info_skipped(info, skipped_map)
            for pid, info in updates.items()
        }
        self._plugin_updates_channel = cur_channel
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
        if self._active_flash_dialog is not None or self._active_plugins_dialog is not None:
            return (
                False,
                None,
                "Close ECU Flasher and Plugin Manager before applying plugin updates.",
            )
        return self.apply_verified_plugin_live(
            verified,
            overwrite=True,
            enable_on_fresh=False,
            allow_existing_disabled=True,
        )

    def confirm_close_for_update(self: DashboardMainWindow) -> bool:
        """Run window close-guards and unsaved-work prompts before spawning an update installer."""
        self._pending_discard_workspace = False
        if (
            self.closed
            or self.bus_exclusive_active
            or self._plugin_apply_in_flight
            or self._active_flash_dialog is not None
            or self._active_plugins_dialog is not None
        ):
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
        *,
        plugin_updates_channel: str = "",
    ) -> None:
        cur_channel = self.controller.settings.update_channel
        if res is not None and res.channel == cur_channel:
            if (
                res.should_notify
                and res.latest is not None
                and not versions_equal(res.latest.version, self.controller.settings.skipped_version)
            ):
                self._available_update = res
            elif not res.update_available or res.latest is None:
                self._available_update = None
        if plugin_updates is not None and plugin_updates_channel == cur_channel:
            self._sync_plugin_updates_from_dialog(plugin_updates, plugin_updates_channel)
        else:
            self._reconcile_available_update()
            self._sync_menu_states(force=True)
        _app_ver, _plugins, notify_key = self._current_notify_key()
        self._notified_update_key = notify_key

    def _finalize_update_dialog(
        self: DashboardMainWindow,
        dlg: UpdateDialog,
    ) -> tuple[bool, bool]:
        prefs_modified = bool(getattr(dlg, "preferences_modified", False))
        quit_requested = bool(getattr(dlg, "quit_requested", False))
        try:
            if not self.closed and not quit_requested:
                dlg_plugin_updates = getattr(dlg, "plugin_updates", None)
                dlg_plugin_channel = str(getattr(dlg, "plugin_updates_channel", "") or "")
                self._sync_available_update_after_dialog(
                    getattr(dlg, "current_result", None),
                    dlg_plugin_updates if isinstance(dlg_plugin_updates, dict) else None,
                    plugin_updates_channel=dlg_plugin_channel,
                )
        finally:
            if self._active_update_dialog is dlg:
                self._active_update_dialog = None
            if not quit_requested:
                self._pending_discard_workspace = False
                self._update_quit_approved = False

        if quit_requested and not self.closed:
            self._apply_pending_workspace_discard()
            self._update_quit_approved = True
            QTimer.singleShot(0, self._quit_for_update)
        return (prefs_modified, quit_requested)

    def open_update_dialog(
        self: DashboardMainWindow,
        *,
        auto_check: bool | None = None,
        client: UpdateClient | None = None,
        initial_preferences: tuple[bool, str, str] | None = None,
        parent: QWidget | None = None,
    ) -> tuple[bool, bool]:
        """Open the unified operator-confirmed Software Updates dialog (app + plugins)."""
        if self.closed:
            return (False, False)

        modal_mode = is_modal_parent(self, parent)
        if handle_open_update_singleton_guards(
            self,
            modal_mode=modal_mode,
            auto_check=auto_check,
            initial_preferences=initial_preferences,
        ):
            return (False, False)
        if self.bus_exclusive_active:
            return (False, False)

        self._invalidate_background_update_check()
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
        eff_parent = parent if (modal_mode and parent is not None) else self
        dlg = UpdateDialog(
            auto_check_updates=bool(auto_upd),
            update_channel=channel,
            skipped_version=skipped,
            initial_result=initial,
            auto_start_check=should_start_check,
            client=client if client is not None else self.services.updates.create_client(),
            safety_provider=lambda: update_dialog_safety_state(self),
            on_save_preferences=self._save_update_preferences,
            on_confirm_quit=self.confirm_close_for_update,
            on_request_quit=None,
            install_popen_fn=self.services.updates.popen_fn,
            etag_cache=self._release_etag_cache,
            plugins_dir=self._plugins_dir,
            catalog_entries=self._load_catalog_entries_local_safe(
                include_prereleases=(channel == "prerelease")
            ),
            catalog_refresher=(
                (
                    lambda ev, pre=False: self._refresh_catalog_entries_worker(
                        ev,
                        include_prereleases=pre,
                    )
                )
                if can_refresh_remote
                else None
            ),
            plugin_urlopen_fn=self.services.plugin_catalog.urlopen_fn,
            host_api_version=self.plugin_host.api_version,
            initial_plugin_updates=cached_plugin_updates,
            skipped_plugin_releases=s.skipped_plugin_releases,
            on_save_skipped_plugin_releases=self._save_skipped_plugin_releases,
            on_apply_verified_plugin=self._apply_plugin_update_from_dialog,
            on_plugin_updates_changed=self._sync_plugin_updates_from_dialog,
            parent=eff_parent,
        )
        self.toasts.dismiss(UPDATE_TOAST_KEY)
        outcome = present_singleton_dialog(
            self,
            "_active_update_dialog",
            dlg,
            modal=modal_mode,
            on_finished=lambda finished_dlg, _code: self._finalize_update_dialog(finished_dlg),
        )
        if modal_mode and outcome is not None:
            return outcome
        return (False, False)
