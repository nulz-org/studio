"""Offscreen Qt UI tests for universal RomRaider logger.xml Settings and Tools menu flows."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from nulz import settings as dashboard_settings
from nulz.controller import DashboardController
from nulz.plugins import create_plugin_host
from nulz.qt_ui._shell_protocol_menu import logger_xml_settings_kwargs
from nulz.qt_ui.dialogs._settings_dialog_apply import collect_general_settings
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.services import QtDialogService
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.transport import J2534Transport, PythonCanTransport, TransportRegistry
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan
from tests._protocols_helpers import SAMPLE_LOGGER_XML
from tests.test_logger_xml_lifecycle import NO_DTC_LOGGER_XML


class _StubFileDialogService(QtDialogService):
    _chosen: list[str]
    calls: list[tuple[str, str, str]]

    def __init__(self, chosen_paths: list[str]) -> None:
        super().__init__(native=False)
        object.__setattr__(self, "_chosen", list(chosen_paths))
        object.__setattr__(self, "calls", [])

    def open_file(
        self,
        parent,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        del parent
        self.calls.append((caption, start_dir, name_filter))
        if not self._chosen:
            return "", ""
        return self._chosen.pop(0), name_filter


def _neutral_host():
    """Plugin host with zero vehicle plugins (proves logger.xml UI is universal in core)."""
    return create_plugin_host(
        include_entry_points=False,
        plugin_dirs=(),
        disabled_ids=("subaru",),
    )


class QtLoggerXmlUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_settings_telemetry_logger_xml_picker_validation_apply_and_clear(self) -> None:
        host = _neutral_host()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            xml_path = td_path / "defs" / "logger_STD_EN.xml"
            xml_path.parent.mkdir(parents=True, exist_ok=True)
            xml_path.write_bytes(SAMPLE_LOGGER_XML)
            bad_xml = td_path / "defs" / "broken.xml"
            bad_xml.write_text("<logger><broken>", encoding="utf-8")

            plan = make_plan(td_path / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                # 1. Universal picker is present on Settings -> Telemetry even without SubaruPlugin.
                dlg_service = _StubFileDialogService([str(xml_path)])
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    transport_registry=host.transports,
                    initial_section="telemetry",
                    dialogs=dlg_service,
                )
                try:
                    self.assertEqual(
                        sdlg.logger_xml_path_edit.property("ui_id"),
                        "dialog.settings.logger_xml_path",
                    )
                    self.assertEqual(
                        sdlg.browse_logger_xml_btn.property("ui_id"),
                        "dialog.settings.browse_logger_xml_btn",
                    )
                    self.assertEqual(
                        sdlg.clear_logger_xml_btn.property("ui_id"),
                        "dialog.settings.clear_logger_xml_btn",
                    )
                    self.assertEqual(
                        sdlg.logger_xml_status_label.property("ui_id"),
                        "dialog.settings.logger_xml_status",
                    )
                    self.assertEqual(sdlg.logger_xml_path_edit.text(), "")
                    self.assertFalse(sdlg.clear_logger_xml_btn.isEnabled())
                    self.assertIn("not configured", sdlg.logger_xml_status_label.text().lower())

                    # Missing file fails inline validation on Apply without closing dialog.
                    sdlg.logger_xml_path_edit.setText(str(td_path / "no_such.xml"))
                    sdlg._on_apply()
                    self.assertIsNone(sdlg.result_value)
                    self.assertFalse(sdlg.error_label.isHidden())
                    self.assertIn("not found", sdlg.error_label.text().lower())

                    # Corrupt XML fails inline validation on Apply without closing dialog.
                    sdlg.logger_xml_path_edit.setText(str(bad_xml))
                    sdlg._on_apply()
                    self.assertIsNone(sdlg.result_value)
                    self.assertFalse(sdlg.error_label.isHidden())
                    self.assertIn("invalid", sdlg.error_label.text().lower())

                    # Browse... stages valid file and Apply accepts with parsed definition.
                    sdlg.logger_xml_path_edit.setText("")
                    sdlg.browse_logger_xml_btn.click()
                    self.assertEqual(sdlg.logger_xml_path_edit.text(), str(xml_path))
                    self.assertTrue(sdlg.clear_logger_xml_btn.isEnabled())
                    self.assertIn("apply to load", sdlg.logger_xml_status_label.text().lower())

                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertEqual(sdlg.result_value.logger_xml_path, str(xml_path))
                    self.assertIsNotNone(sdlg.result_value.logger_xml_def)
                finally:
                    sdlg.close()

                # Apply result to main window -> loads definitions, persists path & defs dir.
                assert sdlg.result_value is not None
                win._apply_settings_result(
                    sdlg.result_value,
                    prev_demo=win._demo,
                    prev_conn=win._current_connection_snapshot(),
                )
                self.assertIsNotNone(ctrl.logger_xml_definition)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                reloaded = dashboard_settings.load(plan.settings)
                self.assertEqual(reloaded.logger_xml_path, str(xml_path))
                self.assertEqual(reloaded.last_dirs.get("defs"), str(xml_path.parent))

                # 2. Re-opening Settings -> Telemetry shows loaded summary + Clear unloads cleanly.
                sdlg2 = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    transport_registry=host.transports,
                    initial_section="telemetry",
                    **logger_xml_settings_kwargs(win),
                )
                try:
                    self.assertEqual(sdlg2.logger_xml_path_edit.text(), str(xml_path))
                    self.assertTrue(sdlg2.clear_logger_xml_btn.isEnabled())
                    self.assertEqual(sdlg2.logger_xml_status_label.property("role"), "ok")
                    self.assertIn("4 params", sdlg2.logger_xml_status_label.text())

                    sdlg2.clear_logger_xml_btn.click()
                    self.assertEqual(sdlg2.logger_xml_path_edit.text(), "")
                    self.assertFalse(sdlg2.clear_logger_xml_btn.isEnabled())
                    self.assertIn("cleared on apply", sdlg2.logger_xml_status_label.text().lower())
                    sdlg2._on_apply()
                    assert sdlg2.result_value is not None
                    self.assertEqual(sdlg2.result_value.logger_xml_path, "")
                finally:
                    sdlg2.close()

                assert sdlg2.result_value is not None
                win._apply_settings_result(
                    sdlg2.result_value,
                    prev_demo=win._demo,
                    prev_conn=win._current_connection_snapshot(),
                )
                self.assertIsNone(ctrl.logger_xml_definition)
                assert ctrl.catalog is not None
                self.assertIsNone(ctrl.catalog.get("ssm:P8"))
                self.assertEqual(dashboard_settings.load(plan.settings).logger_xml_path, "")
            finally:
                win.close()
                ctrl.close(timeout=2.0)

    def test_tools_menu_load_logger_xml_persists_defs_dir_and_shows_toasts(self) -> None:
        host = _neutral_host()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            defs_dir = td_path / "romraider_defs"
            defs_dir.mkdir(parents=True, exist_ok=True)
            xml_path = defs_dir / "logger_METRIC_EN.xml"
            xml_path.write_bytes(SAMPLE_LOGGER_XML)
            bad_xml = defs_dir / "invalid.xml"
            bad_xml.write_text("<not-logger/>", encoding="utf-8")

            plan = make_plan(td_path / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                act = win.menu_actions.get("tools.load_logger_xml")
                self.assertIsNotNone(act)
                assert act is not None
                self.assertEqual(act.text(), "Load RomRaider logger.xml...")
                self.assertEqual(act.property("ui_id"), "menu.tools.load_logger_xml")
                self.assertTrue(act.isEnabled())

                # Disabled while bus_exclusive_active (e.g. flashing).
                win._flashing_active = True
                win._sync_menu_states(force=True)
                self.assertFalse(act.isEnabled())
                win._flashing_active = False
                win._sync_menu_states(force=True)
                self.assertTrue(act.isEnabled())

                # Pre-seed defs dialog dir memory and trigger Tools -> Load RomRaider logger.xml...
                win.remember_dialog_dir("defs", defs_dir)
                stub = _StubFileDialogService([str(xml_path), str(bad_xml)])
                undo = win.override_services(dialogs=stub)
                try:
                    self.assertTrue(win.open_load_logger_xml_dialog())
                    self.assertEqual(stub.calls[0][1], str(defs_dir))
                    self.assertIsNotNone(ctrl.logger_xml_definition)
                    assert ctrl.catalog is not None
                    self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                    saved = dashboard_settings.load(plan.settings)
                    self.assertEqual(saved.logger_xml_path, str(xml_path))
                    self.assertEqual(saved.last_dirs.get("defs"), str(defs_dir))
                    self.assertTrue(
                        any(
                            "logger_METRIC_EN.xml" in entry[1].text()
                            for entry in win.toasts._entries
                        )
                    )

                    # Selecting an invalid XML surfaces error toast without overwriting valid path.
                    self.assertFalse(win.open_load_logger_xml_dialog())
                    self.assertIsNotNone(ctrl.logger_xml_definition)
                    self.assertEqual(
                        dashboard_settings.load(plan.settings).logger_xml_path,
                        str(xml_path),
                    )
                    self.assertTrue(
                        any(
                            "failed to load" in entry[1].text().lower()
                            for entry in win.toasts._entries
                        )
                    )
                finally:
                    undo()
            finally:
                win.close()
                ctrl.close(timeout=2.0)

    def test_startup_missing_logger_xml_surfaces_toast_and_does_not_block_unrelated_settings(
        self,
    ) -> None:
        host = _neutral_host()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            settings_path = td_path / "settings.json"
            missing_xml = td_path / "gone_logger.xml"
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(logger_xml_path=str(missing_xml)),
            )
            plan = make_plan(settings_path)
            ctrl = DashboardController(settings_path=settings_path, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                win._pump_tick()
                self.app.processEvents()
                self.assertTrue(
                    any("gone_logger.xml" in entry[1].text() for entry in win.toasts._entries)
                )

                # Unchanged broken logger_xml_path shows error status on Telemetry,
                # yet does NOT block changing Theme on Appearance!
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    transport_registry=host.transports,
                    initial_section="appearance",
                    **logger_xml_settings_kwargs(win),
                )
                try:
                    self.assertEqual(sdlg.logger_xml_status_label.property("role"), "error")
                    sdlg.day_radio.setChecked(True)
                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertEqual(sdlg.result_value.theme, "day")
                    self.assertEqual(sdlg.result_value.logger_xml_path, str(missing_xml))
                finally:
                    sdlg.close()
            finally:
                win.close()
                ctrl.close(timeout=2.0)

    def test_telemetry_unmodified_invalid_connection_partial_apply_and_simultaneous_unit_change(
        self,
    ) -> None:
        host = _neutral_host()
        reg = TransportRegistry(
            (PythonCanTransport(), J2534Transport(registry_reader=list, allow_bridged_32bit=True))
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            xml_path = td_path / "logger_units.xml"
            xml_path.write_bytes(NO_DTC_LOGGER_XML)
            missing_path = td_path / "missing.xml"
            settings_path = td_path / "settings.json"
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(logger_xml_path=str(missing_path)),
            )
            plan = make_plan(settings_path)
            ctrl = DashboardController(settings_path=settings_path, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                # 1. Unmodified invalid Connection (j2534 with empty channel) on Telemetry tab
                #    must NOT block saving a valid logger.xml + unit_system change.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="j2534",
                    interface="can",
                    unit_system="metric",
                    transport_registry=reg,
                    on_persist_general_settings=win._apply_general_settings,
                    initial_section="telemetry",
                    **logger_xml_settings_kwargs(win),
                )
                try:
                    self.assertEqual(sdlg.logger_xml_status_label.property("role"), "error")
                    imp_idx = sdlg.unit_system_combo.findData("imperial")
                    self.assertGreaterEqual(imp_idx, 0)
                    sdlg.unit_system_combo.setCurrentIndex(imp_idx)
                    sdlg.logger_xml_path_edit.setText(str(xml_path))
                    sdlg._logger_xml_touched = True
                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertFalse(sdlg.result_value.connection_updated)
                    self.assertEqual(sdlg.result_value.logger_xml_path, str(xml_path))
                    self.assertEqual(sdlg.result_value.unit_system, "imperial")
                finally:
                    sdlg.close()

                assert sdlg.result_value is not None
                win._apply_settings_result(
                    sdlg.result_value,
                    prev_demo=win._demo,
                    prev_conn=win._current_connection_snapshot(),
                )
                self.assertEqual(ctrl._logger_xml_channel_defs["ssm:P29"].unit, "mpg")
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.unit_for("ssm:P29"), "mpg")

                # 2. Partial Apply (valid logger.xml edit + modified invalid Connection) persists
                #    logger.xml, updates inline status to green "ok", and resets dirty baseline.
                sdlg2 = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="pcan",
                    transport_registry=reg,
                    on_persist_general_settings=win._apply_general_settings,
                    initial_section="telemetry",
                    logger_xml_path=str(missing_path),
                    logger_xml_error=f"File not found: {missing_path}",
                )
                try:
                    self.assertEqual(sdlg2.logger_xml_status_label.property("role"), "error")
                    sdlg2.logger_xml_path_edit.setText(str(xml_path))
                    sdlg2._logger_xml_touched = True
                    sdlg2.bitrate_combo.setCurrentText("bad-baud")
                    sdlg2._on_apply()
                    self.assertIsNone(sdlg2.result_value)
                    self.assertEqual(sdlg2.nav_list.currentRow(), sdlg2._conn_tab_index)
                    self.assertEqual(sdlg2.logger_xml_status_label.property("role"), "ok")
                    self.assertNotIn("load error", sdlg2.logger_xml_status_label.text().lower())
                    self.assertEqual(
                        collect_general_settings(sdlg2),
                        sdlg2._initial_general_values,
                    )
                finally:
                    sdlg2.close()
            finally:
                win.close()
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
