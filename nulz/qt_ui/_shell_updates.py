"""Background update checking, update dialog coordination, and About dialog."""

from __future__ import annotations

import contextlib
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
    from nulz.qt_ui.shell import DashboardMainWindow

LOG = dashboard_log.logger()

PERIODIC_UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000
UPDATE_TOAST_KEY = "app.update"


class _BackgroundUpdateBridge(QObject):
    update_found = Signal(object)
    check_finished = Signal(object)


class _ShellUpdatesMixin:
    """About dialog, install-safety checks, background update polling, and update dialog."""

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
        """Return active recording/flashing/live-session flags for update safety gating."""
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
        return InstallSafetyState(
            recording=recording,
            flashing=flashing,
            live_connected=(
                live_can or retiring_live or live_protocols or live_sensors or pending_live_io
            ),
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

    def _maybe_start_background_update_check(
        self: DashboardMainWindow,
        *,
        qpa_platform: str | None = None,
    ) -> bool:
        """Run a non-blocking startup or periodic update check when allowed."""
        if self.closed or self._active_update_dialog is not None or self._bg_update_in_flight:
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
        cancel_ev = self._update_cancel_event
        client_factory = self.services.updates.create_client
        bridge = self._update_bridge

        def _worker() -> None:
            result: UpdateCheckResult | None = None
            try:
                client = client_factory()
                result = client.check_for_updates(
                    channel=channel,
                    skipped_version=skipped,
                    cancel_event=cancel_ev,
                )
            except Exception:
                LOG.debug("background update check failed", exc_info=True)
                result = None
            finally:
                if not cancel_ev.is_set():
                    with contextlib.suppress(RuntimeError):
                        bridge.check_finished.emit(result)
            if result is not None and not cancel_ev.is_set() and result.should_notify:
                with contextlib.suppress(RuntimeError):
                    bridge.update_found.emit(result)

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

    def _on_background_check_finished(self: DashboardMainWindow, result: object) -> None:
        self._bg_update_in_flight = False
        if (
            self.closed
            or self._active_update_dialog is not None
            or not isinstance(result, UpdateCheckResult)
        ):
            return
        s = self.controller.settings
        if result.channel != s.update_channel:
            return
        if (not result.update_available or result.latest is None) and (
            self._available_update is not None or self.toasts.has_toast(UPDATE_TOAST_KEY)
        ):
            self._available_update = None
            self._notified_update_key = None
            self.toasts.dismiss(UPDATE_TOAST_KEY)
            self._sync_menu_states(force=True)

    def _reconcile_available_update(self: DashboardMainWindow) -> None:
        if self._available_update is None:
            self.toasts.dismiss(UPDATE_TOAST_KEY)
            self._notified_update_key = None
            return
        latest = self._available_update.latest
        s = self.controller.settings
        if (
            latest is None
            or not self._available_update.should_notify
            or self._available_update.channel != s.update_channel
            or (s.skipped_version and versions_equal(latest.version, s.skipped_version))
        ):
            self._available_update = None
            self._notified_update_key = None
            self.toasts.dismiss(UPDATE_TOAST_KEY)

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
        self._sync_menu_states(force=True)
        ver = result.latest.version
        notify_key = (result.channel, ver)
        if self._notified_update_key == notify_key:
            return
        self._notified_update_key = notify_key
        self.toasts.push(
            f"Update v{ver} available",
            persistent=True,
            toast_key=UPDATE_TOAST_KEY,
            action_label="Update",
            on_action=self._on_update_notification_clicked,
            dismiss_on_action=False,
        )
        self.notifier.notify(
            f"{PRODUCT_NAME} v{ver} available",
            "Click to view and install the update.",
            enabled=bool(self.controller.settings.agent.desktop_notifications),
            only_when_inactive=True,
            is_surface_visible=True,
            on_click=self._on_update_notification_clicked,
        )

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

    def confirm_close_for_update(self: DashboardMainWindow) -> bool:
        """Run window close-guards and unsaved-work prompts before spawning an update installer."""
        self._pending_discard_workspace = False
        if self.closed or self._flashing_active:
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
        self: DashboardMainWindow, res: UpdateCheckResult | None
    ) -> None:
        if res is None or res.channel != self.controller.settings.update_channel:
            self._sync_menu_states(force=True)
            return
        if (
            res.should_notify
            and res.latest is not None
            and not versions_equal(res.latest.version, self.controller.settings.skipped_version)
        ):
            self._available_update = res
            self._notified_update_key = (res.channel, res.latest.version)
        elif not res.update_available or res.latest is None:
            self._available_update = None
            self._notified_update_key = None
        self._sync_menu_states(force=True)

    def open_update_dialog(
        self: DashboardMainWindow,
        *,
        auto_check: bool | None = None,
        client: UpdateClient | None = None,
        initial_preferences: tuple[bool, str, str] | None = None,
        parent: QWidget | None = None,
    ) -> tuple[bool, bool]:
        """Open the operator-confirmed GitHub Releases update dialog."""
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
        should_start_check = (initial is None) if auto_check is None else bool(auto_check)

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
            on_install_verified=self.services.updates.install_verified,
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
                self._sync_available_update_after_dialog(dlg.current_result)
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
