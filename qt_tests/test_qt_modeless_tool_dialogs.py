"""Offscreen PySide6 tests for modeless operational tool dialogs, singletons, and bus guards."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest import mock

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QLabel

from nulz import logfile
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.extensions import SettingsSectionSpec
from nulz.plugins.api import DiagnosticsExtensionProvider
from nulz.protocols import Obd2Protocol
from nulz.protocols.base import DtcEntry
from nulz.qt_ui.dialogs import (
    DtcManagerDialog,
    EcuToolsDialog,
    ServiceFunctionsDialog,
    SettingsDialog,
    UpdateDialog,
)
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.transport.base import TransportConfig, TransportConnection
from nulz.updater import check_install_safety, check_plugin_install_safety
from nulz.workspace import TabSpec
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from nulz.model import FrameRecord


class _DummyConn(TransportConnection):
    def __init__(self) -> None:
        super().__init__(TransportConfig(provider_id="mock", channel="loop0", listen_only=False))
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del can_id, data, is_extended_id, is_remote_frame, timeout_s

    def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
        del timeout_s
        return None


class _MockDiagProvider(DiagnosticsExtensionProvider):
    provider_id = "test.modeless.diag"
    display_name = "Test Modeless Diagnostics"

    def diagnostic_targets(self) -> tuple[DiagnosticTargetSpec, ...]:
        return (
            DiagnosticTargetSpec(
                target_id="test.ecm",
                name="Test ECM",
                protocol_id="obd2",
                transport_hint="can",
                protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                supports_clear=True,
                supports_freeze_frame=True,
                order=10,
            ),
        )


class QtModelessToolDialogsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_all_five_operational_dialogs_open_modelessly_as_singletons_and_allow_main_ui(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json", demo=True))
            try:
                win.show()
                self.app.processEvents()

                # Add a second workspace tab so we can verify concurrent tab switching.
                ws = win.workspace
                tab1 = ws.tabs[0]
                tab2 = TabSpec(id="tab-concurrent", name="Telemetry 2", widgets=())
                win.commit_workspace(
                    type(ws)(
                        version=ws.version,
                        tabs=(tab1, tab2),
                        active_tab_id=tab1.id,
                        virtuals=ws.virtuals,
                        colors=dict(ws.colors),
                        color_mode=ws.color_mode,
                    )
                )
                self.app.processEvents()

                # Open all five operational tool dialogs simultaneously without blocking.
                win.open_dtc_manager_dialog()
                win.open_ecu_tools_dialog()
                win.open_service_functions_dialog()
                self.assertTrue(win.open_settings_dialog(section="appearance"))
                win.open_update_dialog(auto_check=False)
                self.app.processEvents()

                dtc_dlg = win._active_dtc_dialog
                ecu_dlg = win._active_ecu_tools_dialog
                svc_dlg = win._active_service_functions_dialog
                set_dlg = win._active_settings_dialog
                upd_dlg = win._active_update_dialog
                self.assertIsInstance(dtc_dlg, DtcManagerDialog)
                self.assertIsInstance(ecu_dlg, EcuToolsDialog)
                self.assertIsInstance(svc_dlg, ServiceFunctionsDialog)
                self.assertIsInstance(set_dlg, SettingsDialog)
                self.assertIsInstance(upd_dlg, UpdateDialog)
                assert dtc_dlg is not None
                assert ecu_dlg is not None
                assert svc_dlg is not None
                assert set_dlg is not None
                assert upd_dlg is not None

                for dlg in (dtc_dlg, ecu_dlg, svc_dlg, set_dlg, upd_dlg):
                    self.assertFalse(dlg.isModal())
                    self.assertEqual(dlg.windowModality(), Qt.WindowModality.NonModal)
                    self.assertTrue(dlg.isVisible())

                # No modal widget blocks interaction with the main window.
                self.assertIsNone(QApplication.activeModalWidget())

                # Main window dashboard tab switching and live paint continue concurrently.
                win.select_tab(tab2.id)
                self.app.processEvents()
                self.assertEqual(win.workspace.active_tab_id, tab2.id)
                win._paint_tick()

                # Re-triggering raises/activates existing singletons instead of spawning duplicates.
                with (
                    mock.patch.object(dtc_dlg, "raise_") as dtc_raise,
                    mock.patch.object(dtc_dlg, "activateWindow") as dtc_act,
                    mock.patch.object(ecu_dlg, "raise_") as ecu_raise,
                    mock.patch.object(ecu_dlg, "activateWindow") as ecu_act,
                    mock.patch.object(svc_dlg, "raise_") as svc_raise,
                    mock.patch.object(svc_dlg, "activateWindow") as svc_act,
                    mock.patch.object(set_dlg, "raise_") as set_raise,
                    mock.patch.object(set_dlg, "activateWindow") as set_act,
                    mock.patch.object(upd_dlg, "raise_") as upd_raise,
                    mock.patch.object(upd_dlg, "activateWindow") as upd_act,
                    mock.patch.object(upd_dlg, "start_check") as upd_check,
                ):
                    win.open_dtc_manager_dialog()
                    win.open_ecu_tools_dialog()
                    win.open_service_functions_dialog()
                    self.assertFalse(win.open_settings_dialog(section="connection"))
                    win.open_update_dialog(auto_check=True)

                    self.assertIs(win._active_dtc_dialog, dtc_dlg)
                    self.assertIs(win._active_ecu_tools_dialog, ecu_dlg)
                    self.assertIs(win._active_service_functions_dialog, svc_dlg)
                    self.assertIs(win._active_settings_dialog, set_dlg)
                    self.assertIs(win._active_update_dialog, upd_dlg)
                    self.assertEqual(set_dlg.nav_list.currentRow(), set_dlg._conn_tab_index)
                    dtc_raise.assert_called_once()
                    dtc_act.assert_called_once()
                    ecu_raise.assert_called_once()
                    ecu_act.assert_called_once()
                    svc_raise.assert_called_once()
                    svc_act.assert_called_once()
                    set_raise.assert_called_once()
                    set_act.assert_called_once()
                    upd_raise.assert_called_once()
                    upd_act.assert_called_once()
                    upd_check.assert_called_once()

                # Closing one dialog clears its singleton slot so re-opening creates a new dialog.
                dtc_dlg.reject()
                self.app.processEvents()
                self.assertIsNone(win._active_dtc_dialog)
                win.open_dtc_manager_dialog()
                self.assertIsNotNone(win._active_dtc_dialog)
                self.assertIsNot(win._active_dtc_dialog, dtc_dlg)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_cross_dialog_parenting_live_sync_and_concurrent_demo_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json", demo=False))
            try:
                win.show()
                self.app.processEvents()

                # Open DTC Manager, ECU Tools, Service Functions, and open Settings via DTC Manager.
                win.open_dtc_manager_dialog()
                win.open_ecu_tools_dialog()
                win.open_service_functions_dialog()
                dtc_dlg = win._active_dtc_dialog
                ecu_dlg = win._active_ecu_tools_dialog
                svc_dlg = win._active_service_functions_dialog
                assert dtc_dlg is not None
                assert ecu_dlg is not None
                assert svc_dlg is not None

                dtc_dlg._open_connection_settings()
                self.app.processEvents()
                set_dlg = win._active_settings_dialog
                self.assertIsNotNone(set_dlg)
                assert set_dlg is not None
                # Modeless Settings is parented to main window so closing DTC does not destroy it.
                self.assertIs(set_dlg.parent(), win)

                dtc_dlg.reject()
                self.app.processEvents()
                self.assertIsNone(win._active_dtc_dialog)
                self.assertIs(win._active_settings_dialog, set_dlg)
                self.assertTrue(set_dlg.isVisible())

                # Re-open DTC Manager so all three diagnostic dialogs receive live connection sync.
                win.open_dtc_manager_dialog()
                dtc_dlg2 = win._active_dtc_dialog
                assert dtc_dlg2 is not None

                set_dlg.bitrate_combo.setCurrentText("250000")
                set_dlg._on_apply()
                self.app.processEvents()
                self.assertIsNone(win._active_settings_dialog)
                self.assertEqual(win._bitrate, 250_000)
                self.assertEqual(dtc_dlg2._bitrate, 250_000)
                self.assertEqual(ecu_dlg._bitrate, 250_000)
                self.assertEqual(svc_dlg._bitrate, 250_000)

                # Concurrent Demo toggle in main window is NOT clobbered when Settings only
                # changes Appearance (connection_modified == False).
                self.assertFalse(win._demo)
                self.assertTrue(win.open_settings_dialog(section="appearance"))
                set_dlg2 = win._active_settings_dialog
                assert set_dlg2 is not None
                win.toggle_demo()
                self.assertTrue(win._demo)
                set_dlg2.day_radio.setChecked(True)
                set_dlg2._on_apply()
                self.app.processEvents()
                self.assertEqual(win.controller.settings.theme, "day")
                self.assertTrue(win._demo)

                # Opening Software Updates from modeless Settings parents Updates to main window
                # and syncs preference changes live back into open Settings.
                self.assertTrue(win.open_settings_dialog(section="updates"))
                set_dlg3 = win._active_settings_dialog
                assert set_dlg3 is not None
                win.open_update_dialog(auto_check=False, parent=set_dlg3)
                upd_dlg = win._active_update_dialog
                assert upd_dlg is not None
                self.assertIs(upd_dlg.parent(), win)

                win._save_update_preferences(False, "prerelease", "9.9.9")
                self.assertFalse(set_dlg3.auto_update_check.isChecked())
                self.assertEqual(set_dlg3.update_channel_combo.currentData(), "prerelease")
                self.assertEqual(set_dlg3._skipped_version, "9.9.9")

                set_dlg3.reject()
                self.app.processEvents()
                self.assertIsNone(win._active_settings_dialog)
                self.assertIs(win._active_update_dialog, upd_dlg)
                self.assertTrue(upd_dlg.isVisible())

                # Live protocol session attach/detach refreshes open idle DTC & ECU Tools combos.
                conn = _DummyConn()
                sess = Obd2Protocol().create_session(conn)
                with sess:
                    win.controller.attach_protocol_session(
                        sess, session_id="live-obd", start_thread=False
                    )
                    win._paint_tick()
                    self.assertGreaterEqual(dtc_dlg2.session_combo.findData(sess), 0)
                    self.assertGreaterEqual(ecu_dlg.session_combo.findData(sess), 0)

                    win.controller.detach_protocol_session("live-obd")
                    win._paint_tick()
                    self.assertEqual(dtc_dlg2.session_combo.findData(sess), -1)
                    self.assertEqual(ecu_dlg.session_combo.findData(sess), -1)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_bus_exclusivity_update_safety_and_settings_apply_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json", demo=False))
            try:
                win.plugin_host.diagnostics.register(_MockDiagProvider())
                win.settings_section_registry.register(
                    SettingsSectionSpec(
                        section_id="test.modeless.sec",
                        title="Plugin Section",
                        factory=lambda parent: QLabel("Plugin Sec", parent),
                    )
                )
                win.open_dtc_manager_dialog()
                win.open_ecu_tools_dialog()
                win.open_service_functions_dialog()
                self.assertTrue(win.open_settings_dialog(section="appearance"))
                win.open_update_dialog(auto_check=False)
                self.app.processEvents()

                dtc_dlg = win._active_dtc_dialog
                ecu_dlg = win._active_ecu_tools_dialog
                svc_dlg = win._active_service_functions_dialog
                set_dlg = win._active_settings_dialog
                assert dtc_dlg is not None
                assert ecu_dlg is not None
                assert svc_dlg is not None
                assert set_dlg is not None

                # Open modeless Settings with plugin sections blocks plugin updates safely.
                self.assertTrue(check_plugin_install_safety(win.install_safety_state()))
                self.assertEqual(check_install_safety(win.install_safety_state()), ())

                # Simulate an active exclusive DTC bus operation on the controller.
                started = threading.Event()
                release = threading.Event()
                lease_inside: list[bool] = []

                def _slow_conn(_tgt: DiagnosticTargetSpec) -> TransportConnection:
                    lease_inside.append(win.bus_exclusive_active)
                    started.set()
                    release.wait(timeout=3.0)
                    return _DummyConn()

                dtc_dlg._connection_factory = _slow_conn
                ecm_idx = next(
                    i
                    for i in range(dtc_dlg.session_combo.count())
                    if isinstance(dtc_dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                    and dtc_dlg.session_combo.itemData(i).target_id == "test.ecm"
                )
                dtc_dlg.session_combo.setCurrentIndex(ecm_idx)
                dtc_dlg.read_btn.click()
                self.assertTrue(started.wait(timeout=2.0))
                self.assertEqual(lease_inside, [True])
                self.assertTrue(win.bus_exclusive_active)

                # Concurrent bus ops in ECU Tools and Service Functions block without prompting.
                prompt_called: list[str] = []
                ecu_dlg._confirm_fn = lambda t, _m: (prompt_called.append(t), True)[1]
                svc_dlg._confirm_fn = lambda t, _m: (prompt_called.append(t), True)[1]
                self.assertFalse(ecu_dlg._ensure_bus_available())
                self.assertFalse(svc_dlg._ensure_bus_available())
                self.assertEqual(prompt_called, [])
                self.assertIn("exclusive bus operation", ecu_dlg.status_label.text().lower())
                self.assertIn("exclusive bus operation", svc_dlg.status_label.text().lower())
                self.assertIn("diagnostic bus operation", win._flash_bus_conflict_reason())

                # Open modeless Settings blocks Apply while exclusive bus operation is active.
                set_dlg.day_radio.setChecked(True)
                set_dlg._on_apply()
                self.assertIsNone(set_dlg.result_value)
                self.assertFalse(set_dlg.error_label.isHidden())
                self.assertIn("exclusive bus operation", set_dlg.error_label.text().lower())
                self.assertIs(win._active_settings_dialog, set_dlg)

                # App & plugin update safety gates and main window closeEvent block cleanly.
                self.assertTrue(check_install_safety(win.install_safety_state()))
                self.assertFalse(win.confirm_close_for_update())
                close_ev = QCloseEvent()
                win.closeEvent(close_ev)
                self.assertFalse(close_ev.isAccepted())

                # Releasing the DTC worker clears bus_exclusive_active cleanly.
                release.set()
                deadline = time.monotonic() + 3.0
                while (dtc_dlg._worker_busy or win.bus_exclusive_active) and (
                    time.monotonic() < deadline
                ):
                    self.app.processEvents()
                    time.sleep(0.01)
                self.app.processEvents()
                self.assertFalse(dtc_dlg._worker_busy)
                self.assertFalse(win.bus_exclusive_active)
                self.assertEqual(check_install_safety(win.install_safety_state()), ())

                # Service Functions active state clears cleanly when its modeless dialog closes.
                win._set_service_action_active(True)
                self.assertTrue(win.bus_exclusive_active)
                svc_dlg.reject()
                self.app.processEvents()
                self.assertIsNone(win._active_service_functions_dialog)
                self.assertFalse(win._service_action_active)
                self.assertFalse(win.bus_exclusive_active)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_main_window_close_tears_down_all_open_modeless_dialogs_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json", demo=True))
            try:
                win.show()
                win.open_dtc_manager_dialog()
                win.open_ecu_tools_dialog()
                win.open_service_functions_dialog()
                win.open_settings_dialog(section="appearance")
                win.open_update_dialog(auto_check=False)
                self.app.processEvents()

                dtc_dlg = win._active_dtc_dialog
                ecu_dlg = win._active_ecu_tools_dialog
                svc_dlg = win._active_service_functions_dialog
                set_dlg = win._active_settings_dialog
                upd_dlg = win._active_update_dialog
                assert dtc_dlg is not None
                assert ecu_dlg is not None
                assert svc_dlg is not None
                assert set_dlg is not None
                assert upd_dlg is not None

                # Preview a theme change in Settings without applying; closing main window must
                # NOT call apply_theme_name during shutdown rollback.
                set_dlg.day_radio.setChecked(True)
                self.app.processEvents()
                self.assertTrue(upd_dlg._safety_timer.isActive())

                with mock.patch.object(win, "apply_theme_name") as mock_theme:
                    win.close()
                    self.assertFalse(upd_dlg._safety_timer.isActive())
                    self.assertFalse(svc_dlg._poll_timer.isActive())
                    self.app.processEvents()
                    mock_theme.assert_not_called()

                self.assertTrue(win.closed)
                self.assertIsNone(win._active_dtc_dialog)
                self.assertIsNone(win._active_ecu_tools_dialog)
                self.assertIsNone(win._active_service_functions_dialog)
                self.assertIsNone(win._active_settings_dialog)
                self.assertIsNone(win._active_update_dialog)
                self.assertTrue(dtc_dlg._closed)
                self.assertTrue(ecu_dlg._closed)
                self.assertTrue(svc_dlg._closed)
                self.assertTrue(upd_dlg._closed)
                for dlg in (dtc_dlg, ecu_dlg, svc_dlg, set_dlg, upd_dlg):
                    self.assertFalse(shiboken6.isValid(dlg))
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_ecu_flasher_remains_modal_and_its_connection_settings_runs_modally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json", demo=False))
            try:
                # Open a background modeless Settings dialog first.
                self.assertTrue(win.open_settings_dialog(section="appearance"))
                bg_settings = win._active_settings_dialog
                assert bg_settings is not None

                settings_exec_parents: list[Any] = []
                flash_exec_count = 0

                def _fake_settings_exec(sdlg: SettingsDialog) -> int:
                    settings_exec_parents.append(sdlg.parent())
                    sdlg.bitrate_combo.setCurrentText("250000")
                    sdlg._on_apply()
                    return int(SettingsDialog.DialogCode.Accepted)

                def _fake_flash_exec(fdlg: FlashDialog) -> int:
                    nonlocal flash_exec_count
                    flash_exec_count += 1
                    fdlg.open_settings_dialog()
                    self.assertEqual(fdlg._bitrate, 250_000)
                    return int(FlashDialog.DialogCode.Rejected)

                with (
                    mock.patch.object(SettingsDialog, "exec", _fake_settings_exec),
                    mock.patch.object(FlashDialog, "exec", _fake_flash_exec),
                ):
                    win.open_flash_dialog()

                self.app.processEvents()
                self.assertEqual(flash_exec_count, 1)
                self.assertEqual(len(settings_exec_parents), 1)
                self.assertIsInstance(settings_exec_parents[0], FlashDialog)
                self.assertEqual(win._bitrate, 250_000)
                self.assertIsNone(win._active_settings_dialog)
                self.assertIsNone(win._active_flash_dialog)
                self.assertFalse(bg_settings.isVisible())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_review_regressions_concurrent_general_update_sync_and_modal_guards(self) -> None:
        prev_log_level = logfile.current_level()
        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json", demo=False))
            try:
                win.show()
                win.open_dtc_manager_dialog()
                win.open_ecu_tools_dialog()
                self.assertTrue(win.open_settings_dialog(section="appearance"))
                win.open_update_dialog(auto_check=False)
                self.app.processEvents()

                dtc_dlg = win._active_dtc_dialog
                ecu_dlg = win._active_ecu_tools_dialog
                set_dlg = win._active_settings_dialog
                upd_dlg = win._active_update_dialog
                assert dtc_dlg is not None
                assert ecu_dlg is not None
                assert set_dlg is not None
                assert upd_dlg is not None

                # 1) Unrelated Settings Apply (e.g. log_level only) does NOT wipe DTC rows,
                #    does NOT clobber ECU status, and preserves concurrent main-window settings.
                dtc_dlg._apply_read_result(
                    [
                        (
                            "ECM",
                            "obd2",
                            DtcEntry("P0300", 0x0300, "confirmed", description="Misfire"),
                        )
                    ],
                    "Read 1 DTC(s) from ECM.",
                )
                ecu_dlg._set_status("ECU identification loaded (ECM).")
                win.controller.store_settings(unit_system="imperial", show_fps_overlay=True)
                win.fps_overlay.setVisible(True)

                dbg_idx = set_dlg.log_level_combo.findData("debug")
                self.assertGreaterEqual(dbg_idx, 0)
                set_dlg.log_level_combo.setCurrentIndex(dbg_idx)
                set_dlg._on_apply()
                self.app.processEvents()

                self.assertEqual(win.controller.settings.log_level, "debug")
                self.assertEqual(win.controller.settings.unit_system, "imperial")
                self.assertTrue(win.controller.settings.show_fps_overlay)
                self.assertFalse(win.controller.settings.update_channel_explicit)
                self.assertEqual(dtc_dlg.dtc_table.rowCount(), 1)
                self.assertEqual(dtc_dlg.status_label.text(), "Read 1 DTC(s) from ECM.")
                self.assertEqual(ecu_dlg.status_label.text(), "ECU identification loaded (ECM).")

                # 2) Two-way update-preference sync: unsaved Settings edit preserved; busy
                #    UpdateDialog blocks channel edits; idle UpdateDialog reopens on channel apply.
                self.assertTrue(win.open_settings_dialog(section="updates"))
                set_dlg2 = win._active_settings_dialog
                assert set_dlg2 is not None
                set_dlg2.auto_update_check.setChecked(False)
                win._save_update_preferences(True, "prerelease", "2.0.0")
                # User's unsaved auto_update edit is preserved, untouched fields sync cleanly.
                self.assertFalse(set_dlg2.auto_update_check.isChecked())
                self.assertEqual(set_dlg2.update_channel_combo.currentData(), "prerelease")
                self.assertEqual(set_dlg2._skipped_version, "2.0.0")

                # Busy UpdateDialog blocks changing update channel in Settings.
                upd_dlg._downloading = True
                stable_idx = set_dlg2.update_channel_combo.findData("stable")
                set_dlg2.update_channel_combo.setCurrentIndex(stable_idx)
                set_dlg2._on_apply()
                self.assertIsNone(set_dlg2.result_value)
                self.assertFalse(set_dlg2.error_label.isHidden())
                self.assertIn("downloading", set_dlg2.error_label.text().lower())

                # Idle UpdateDialog reopens with the updated channel on Settings Apply.
                upd_dlg._downloading = False
                set_dlg2._on_apply()
                self.app.processEvents()
                upd_dlg2 = win._active_update_dialog
                self.assertIsNotNone(upd_dlg2)
                self.assertIsNot(upd_dlg2, upd_dlg)
                assert upd_dlg2 is not None
                self.assertEqual(upd_dlg2._channel, "stable")
                self.assertTrue(win.controller.settings.update_channel_explicit)

                # 3) Modal FlashDialog / PluginManager guards block update quit and plugin apply,
                #    and active UpdateDialog mutation blocks opening FlashDialog / PluginManager.
                win._active_flash_dialog = mock.MagicMock()
                try:
                    self.assertFalse(win.confirm_close_for_update())
                    ok_apply, _res, msg = win._apply_plugin_update_from_dialog(mock.MagicMock())
                    self.assertFalse(ok_apply)
                    self.assertIn("Flasher", msg)
                    self.assertTrue(upd_dlg2._safety_provider().flashing)
                finally:
                    win._active_flash_dialog = None

                upd_dlg2._installing = True
                try:
                    with mock.patch.object(FlashDialog, "exec") as mock_flash_exec:
                        win.open_flash_dialog()
                        mock_flash_exec.assert_not_called()
                finally:
                    upd_dlg2._installing = False

                # 4) Opening UpdateDialog from a modal parent replaces idle non-modal UpdateDialog.
                modal_parent = SettingsDialog(
                    theme="dark",
                    channel=win._channel,
                    ack=win._ack,
                    demo=win._demo,
                    record_trc=False,
                    parent=win,
                )
                modal_parent.setModal(True)
                modal_upd_parents: list[Any] = []

                def _fake_upd_exec(udlg: UpdateDialog) -> int:
                    modal_upd_parents.append(udlg.parent())
                    return int(UpdateDialog.DialogCode.Rejected)

                try:
                    with mock.patch.object(UpdateDialog, "exec", _fake_upd_exec):
                        win.open_update_dialog(auto_check=False, parent=modal_parent)
                    self.assertEqual(modal_upd_parents, [modal_parent])
                    self.assertIsNone(win._active_update_dialog)
                finally:
                    modal_parent.deleteLater()

                # 5) Borrowed-session ops respect bus_exclusive_active, release lease BEFORE
                #    emitting finished signal, refresh_sessions clears vanished session data, and
                #    DtcManagerDialog resolves rom_session dynamically.
                conn = _DummyConn()
                sess = Obd2Protocol().create_session(conn)
                with sess:
                    win.controller.attach_protocol_session(
                        sess, session_id="obd-live", start_thread=False
                    )
                    win._paint_tick()
                    idx_dtc = dtc_dlg.session_combo.findData(sess)
                    idx_ecu = ecu_dlg.session_combo.findData(sess)
                    self.assertGreaterEqual(idx_dtc, 0)
                    self.assertGreaterEqual(idx_ecu, 0)
                    dtc_dlg.session_combo.setCurrentIndex(idx_dtc)
                    ecu_dlg.session_combo.setCurrentIndex(idx_ecu)

                    # Exclusive lease blocks borrowed-session worker without disconnecting live bus.
                    win.controller.acquire_bus_exclusive("external_op")
                    try:
                        dtc_dlg.read_btn.click()
                        self.assertFalse(dtc_dlg._worker_busy)
                        self.assertIn("exclusive bus", dtc_dlg.status_label.text().lower())
                        ecu_dlg.info_btn.click()
                        self.assertFalse(ecu_dlg._worker_busy)
                        self.assertIn("exclusive bus", ecu_dlg.status_label.text().lower())
                    finally:
                        win.controller.release_bus_exclusive("external_op")

                    # Bus exclusive lease is ALREADY released by the time read_finished fires!
                    bus_excl_on_emit: list[bool] = []
                    dtc_dlg._signals.read_finished.connect(
                        lambda *_args: bus_excl_on_emit.append(win.bus_exclusive_active)
                    )
                    dtc_dlg.read_btn.click()
                    deadline = time.monotonic() + 3.0
                    while not bus_excl_on_emit and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertEqual(bus_excl_on_emit, [False])
                    self.assertFalse(win.bus_exclusive_active)

                    # ECU Tools populated data clears when its selected session vanishes.
                    ecu_dlg.vin_label.setText("TESTVIN1234567890")
                    win.controller.detach_protocol_session("obd-live")
                    win._paint_tick()
                    self.assertEqual(ecu_dlg.vin_label.text(), "--")

                # Dynamic rom_session lookup picks up newly opened ROM session.
                fake_rom_sess = SimpleNamespace(
                    definition=SimpleNamespace(
                        tables=[SimpleNamespace(name="P9999 Custom ROM DTC")]
                    )
                )
                with mock.patch.object(win, "rom_plugin", SimpleNamespace(session=fake_rom_sess)):
                    cat = dtc_dlg._build_catalog()
                    self.assertEqual(cat.descriptions().get("P9999"), "Custom ROM DTC")
            finally:
                logfile.set_level(prev_log_level)
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
