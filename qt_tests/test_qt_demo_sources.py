"""Offscreen PySide6 tests for Demo Source menu, SettingsDialog, and ProtocolInfoDialog."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from nulz_studio_sdk import PLUGIN_API_VERSION, DemoSourceMode, PluginContext, PluginManifest

from nulz import cli, presets
from nulz.controller import PrimarySource
from nulz.model import FrameRecord
from nulz.plugins import PluginHost
from nulz.qt_ui.dialogs import ProtocolInfoDialog, SettingsDialog
from nulz.qt_ui.shell import DashboardMainWindow
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class _QtDemoPlugin:
    manifest = PluginManifest(
        plugin_id="acme.qt_demo",
        name="Acme Qt Demo",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("demo_source",),
    )

    def __init__(self) -> None:
        self.instances: list[object] = []

    def register_core(self, ctx: PluginContext) -> None:
        class _Prov:
            source_id = "acme.qt_frames"
            display_name = "Acme Qt Frames"
            mode: DemoSourceMode = "frames"
            priority = 15
            interval_seconds = 0.02

            def reset(self, *, scenario: str | None = None) -> None:
                del scenario

            def step(self, elapsed_s: float, dt_s: float) -> tuple[FrameRecord, ...]:
                del elapsed_s, dt_s
                return (FrameRecord(arbitration_id=0x510, data=b"\x00" * 8),)

        prov = _Prov()
        self.instances.append(prov)
        ctx.register_demo_source(prov)


class QtDemoSourceUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_demo_source_menu_settings_and_protocol_info(self) -> None:
        host = PluginHost()
        host.register_builtin(_QtDemoPlugin())
        host.load_core(include_entry_points=False)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            plan = make_plan(settings_path, demo=True)
            win = DashboardMainWindow(plan, plugin_host=host)
            try:
                self.assertIn("conn.demo_source.auto", win.menu_actions)
                self.assertIn("conn.demo_source.universal", win.menu_actions)
                self.assertIn("conn.demo_source.acme.qt_frames", win.menu_actions)
                self.assertTrue(win.menu_actions["conn.demo_source.auto"].isChecked())
                self.assertEqual(
                    win.menu_actions["conn.demo_source.auto"].text(),
                    "Auto (Universal Semantic Demo)",
                )
                # Clean boot activates built-in Demo Preset (builtin_demo), so "auto" resolves
                # to "universal" instead of hijacking Demo Preset with the plugin demo provider.
                self.assertEqual(win.controller.active_demo_source_id, "universal")
                self.assertEqual(
                    win.controller.primary_source(),
                    PrimarySource("builtin_demo", "builtin_demo"),
                )
                assert win.controller.virtual_engine is not None
                for vp in presets.default_virtuals():
                    self.assertIsNone(win.controller.virtual_engine.error_for(vp.key))

                # Explicit selection still switches to the plugin demo source and back.
                win.select_demo_source("acme.qt_frames")
                self.assertEqual(win.demo_source_selection, "acme.qt_frames")
                self.assertTrue(win.menu_actions["conn.demo_source.acme.qt_frames"].isChecked())
                self.assertEqual(win.controller.active_demo_source_id, "acme.qt_frames")

                win.select_demo_source("universal")
                self.assertEqual(win.demo_source_selection, "universal")
                self.assertTrue(win.menu_actions["conn.demo_source.universal"].isChecked())
                self.assertEqual(win.controller.active_demo_source_id, "universal")

                # ProtocolInfoDialog reports active demo source label.
                proto_dlg = ProtocolInfoDialog(
                    win.controller,
                    channel=win.channel_name,
                    ack=win.ack_enabled,
                    parent=win,
                )
                try:
                    labels = [
                        item.text()
                        for r in range(proto_dlg.table.rowCount())
                        if (item := proto_dlg.table.item(r, 0)) is not None
                    ]
                    self.assertIn("Demo source", labels)
                finally:
                    proto_dlg.close()
                    proto_dlg.deleteLater()

                # SettingsDialog exposes Demo source combo and returns selection without persisting.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=False,
                    demo=True,
                    demo_source="universal",
                    demo_source_options=[
                        (sid, label)
                        for sid, label, _mode in win.controller.available_demo_sources()
                    ],
                    record_trc=False,
                    parent=win,
                )
                try:
                    idx = sdlg.demo_source_combo.findData("acme.qt_frames")
                    self.assertGreaterEqual(idx, 0)
                    sdlg.demo_source_combo.setCurrentIndex(idx)
                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertEqual(sdlg.result_value.demo_source, "acme.qt_frames")
                finally:
                    sdlg.close()
                    sdlg.deleteLater()

                # Unregistered demo_source stays preserved instead of resetting to 'auto'.
                sdlg_missing = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=False,
                    demo=True,
                    demo_source="missing.plugin.demo",
                    demo_source_options=[
                        (sid, label)
                        for sid, label, _mode in win.controller.available_demo_sources()
                    ],
                    record_trc=False,
                    parent=win,
                )
                try:
                    self.assertEqual(
                        sdlg_missing.demo_source_combo.currentData(),
                        "missing.plugin.demo",
                    )
                    self.assertIn("unavailable", sdlg_missing.demo_source_combo.currentText())
                    sdlg_missing._on_apply()
                    assert sdlg_missing.result_value is not None
                    self.assertEqual(sdlg_missing.result_value.demo_source, "missing.plugin.demo")
                finally:
                    sdlg_missing.close()
                    sdlg_missing.deleteLater()

                # On a non-builtin_demo workspace/primary source, "auto" selects the plugin
                # provider, updates the Auto menu label, and live plugin reload restarts it.
                win._set_active_session_baseline("", "Custom CAN", win.workspace)
                win.controller.set_primary_source("can_decoder", "", persist=False)
                win.select_demo_source("auto")
                self.assertEqual(
                    win.menu_actions["conn.demo_source.auto"].text(),
                    "Auto (Acme Qt Frames)",
                )
                first_prov = win.controller.active_demo_provider
                self.assertIsNotNone(first_prov)
                self.assertEqual(win.controller.active_demo_source_id, "acme.qt_frames")
                self.assertTrue(win.plugin_host.unload_plugin("acme.qt_demo"))
                win._reload_plugins_live(disabled_ids=(), enabled_ids=())
                second_prov = win.controller.active_demo_provider
                self.assertIsNotNone(second_prov)
                self.assertIsNot(second_prov, first_prov)
                self.assertEqual(win.controller.active_demo_source_id, "acme.qt_frames")

                # CLI --demo-source sets initial selection on window.
                cli_plan = cli.parse_cli(
                    [
                        "--no-auto-connect",
                        "--no-log-file",
                        "--demo-source",
                        "universal",
                        "--settings",
                        str(settings_path),
                    ]
                )
                assert isinstance(cli_plan, cli.LaunchDashboard)
                win2 = DashboardMainWindow(cli_plan, plugin_host=host)
                try:
                    self.assertEqual(win2.demo_source_selection, "universal")
                    self.assertEqual(win2.controller.active_demo_source_id, "universal")
                finally:
                    win2.shutdown()
            finally:
                win.shutdown()


if __name__ == "__main__":
    unittest.main()
