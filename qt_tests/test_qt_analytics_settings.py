"""Offscreen PySide6 test for telemetry opt-out checkbox on Settings -> Advanced."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nulz import analytics, settings
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.shell import DashboardMainWindow
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtAnalyticsSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_telemetry_checkbox_lives_on_advanced_tab_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                dlg = SettingsDialog(
                    theme=win.controller.settings.theme,
                    logs_dir=win.controller.settings.logs_dir,
                    log_level=win.controller.settings.log_level,
                    telemetry_enabled=win.controller.settings.telemetry_enabled,
                    channel=win._channel,
                    ack=win._ack,
                    demo=True,
                    record_trc=False,
                    initial_section="advanced",
                    parent=win,
                )
                try:
                    self.assertEqual(dlg.nav_list.currentRow(), dlg._adv_tab_index)
                    self.assertEqual(
                        dlg.telemetry_check.property("ui_id"),
                        "dialog.settings.telemetry_check",
                    )
                    self.assertTrue(dlg.telemetry_check.isChecked())
                    adv_page = dlg.pages_stack.widget(dlg._adv_tab_index)
                    assert adv_page is not None
                    self.assertTrue(adv_page.isAncestorOf(dlg.telemetry_check))

                    dlg.telemetry_check.setChecked(False)
                    dlg._on_apply()
                    self.assertIsNotNone(dlg.result_value)
                    assert dlg.result_value is not None
                    self.assertFalse(dlg.result_value.telemetry_enabled)

                    call_order: list[str] = []
                    with (
                        mock.patch.object(
                            analytics,
                            "set_enabled",
                            side_effect=lambda v: call_order.append(f"set_enabled:{v}"),
                        ),
                        mock.patch.object(
                            analytics,
                            "track",
                            side_effect=lambda ev, *_a, **_kw: call_order.append(f"track:{ev}"),
                        ),
                    ):
                        win._apply_settings_result(
                            dlg.result_value,
                            prev_demo=True,
                            prev_conn=win._current_connection_snapshot(),
                        )
                        self.assertIn("set_enabled:False", call_order)
                        self.assertLess(
                            call_order.index("set_enabled:False"),
                            call_order.index("track:settings_changed"),
                        )

                    reloaded = settings.load(settings_path)
                    self.assertFalse(reloaded.telemetry_enabled)
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
