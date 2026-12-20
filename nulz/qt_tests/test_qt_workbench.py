"""Offscreen PySide6 tests for the workbench shell, 28..112 grid, docks, dialogs, and hooks."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QLabel

from tools.can_dashboard import cli, events, model, presets, recording, settings
from tools.can_dashboard.extensions import (
    DockRegistry,
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    MenuRegistry,
    WidgetRegistry,
    default_dock_registry,
    default_widget_registry,
)
from tools.can_dashboard.qt_ui.dialogs import (
    ColorPickerDialog,
    DynamicPageDialog,
    EventsDialog,
    ExportLoopDialog,
    PresetsDialog,
    ProtocolInfoDialog,
    SettingsDialog,
    WidgetEditorDialog,
)
from tools.can_dashboard.qt_ui.grid import WidgetCardBase, WidgetFactoryRegistry
from tools.can_dashboard.qt_ui.icons import SVG_SHAPES, render_icon, render_pixmap
from tools.can_dashboard.qt_ui.shell import DashboardMainWindow
from tools.can_dashboard.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme, theme_tokens
from tools.can_dashboard.workspace import WidgetSpec, Workspace


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest"])
    return app


def _make_plan(settings_path: Path | None = None, *, demo: bool = False) -> cli.LaunchDashboard:
    argv = ["--no-auto-connect", "--no-log-file"]
    if demo:
        argv.append("--demo")
    if settings_path is not None:
        argv.extend(["--settings", str(settings_path)])
    plan = cli.parse_cli(argv)
    assert isinstance(plan, cli.LaunchDashboard)
    return plan


class QtThemeAndIconsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_theme_tokens_and_live_switch(self) -> None:
        dark = apply_theme(self.app, "dark")
        self.assertEqual(dark, DARK_THEME)
        day = apply_theme(self.app, "light")
        self.assertEqual(day, DAY_THEME)
        self.assertEqual(theme_tokens("day").bg, "#ffffff")
        self.assertEqual(theme_tokens("dark").bg, "#000000")

    def test_every_svg_icon_renders_hidpi_pixmap(self) -> None:
        for name in SVG_SHAPES:
            with self.subTest(icon=name):
                pm = render_pixmap(name, DARK_THEME.cyan, size=16, dpr=2.0)
                self.assertFalse(pm.isNull())
                self.assertEqual(pm.width(), 32)
                self.assertEqual(pm.devicePixelRatio(), 2.0)
                icon = render_icon(name, DAY_THEME.text, size=16)
                self.assertFalse(icon.isNull())


class QtWorkbenchShellTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_shell_theme_ui_rate_empty_workspace_and_grid_operations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                # Default built-in VQ HR Standard preset loads on first start.
                self.assertEqual(len(win.workspace.tabs), 3)
                self.assertEqual(win.workspace.tabs[0].name, "Primary")

                # Theme switch updates palette live and persists without CAN flags.
                win.toggle_theme()
                self.assertEqual(win.theme.name, "day")
                self.assertEqual(win.controller.settings.theme, "day")
                win.controller.wait_background(2.0)
                saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_doc["theme"], "day")
                for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
                    self.assertNotIn(forbidden, saved_doc)

                # Channel catalog dock toggles cleanly, filters channels, refreshes live values, and splitter resets.
                self.assertFalse(win.dock_host.is_dock_visible("channels"))
                win.toggle_channel_catalog()
                self.assertTrue(win.dock_host.is_dock_visible("channels"))
                win.dock_host.nudge_visible_dock_width(36)
                self.assertGreater(win.dock_host.dock_widths()["channels"], 244)
                win.dock_host.reset_visible_dock_width()
                self.assertEqual(win.dock_host.dock_widths()["channels"], 244)
                win.channel_dock.refresh_values(win.controller)
                win.channel_dock.search_input.setText("maf")
                self.assertGreater(win.channel_dock.tree.topLevelItemCount(), 0)

                # WidgetEditorDialog writes canonical table/bars options, timer presets, and exposes ROM types.
                w_dlg = WidgetEditorDialog(
                    widget=None,
                    catalog=win.controller.catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                w_dlg.type_combo.setCurrentIndex(w_dlg.type_combo.findData("table"))
                w_dlg._selected_ids = ["rpm"]
                w_dlg.tbl_minmax.setChecked(True)
                w_dlg.tbl_spark.setChecked(True)
                w_dlg._on_save()
                self.assertIsNotNone(w_dlg.result_spec)
                self.assertTrue(w_dlg.result_spec.options.get("extrema"))
                self.assertTrue(w_dlg.result_spec.options.get("history"))

                b_dlg = WidgetEditorDialog(
                    widget=None,
                    catalog=win.controller.catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                b_dlg.type_combo.setCurrentIndex(b_dlg.type_combo.findData("bars"))
                b_dlg._selected_ids = ["rpm"]
                b_dlg.bars_scale.setCurrentIndex(b_dlg.bars_scale.findData("fixed"))
                b_dlg.bars_min_spin.setValue(10.0)
                b_dlg.bars_max_spin.setValue(90.0)
                b_dlg._on_save()
                self.assertIsNotNone(b_dlg.result_spec)
                self.assertEqual(b_dlg.result_spec.options.get("min"), 10.0)
                self.assertEqual(b_dlg.result_spec.options.get("max"), 90.0)

                # ColorPickerDialog exposes live preview and All channel colors link.
                cp = ColorPickerDialog(
                    channel_label="RPM",
                    current_override=None,
                    auto_spec="cyan",
                    value_preview="850 rpm",
                    on_open_all_colors=lambda: None,
                    theme=win.theme,
                    parent=win,
                )
                cp.close()

                # Drag-drop / add channel onto active tab creates a widget on the 28..112 grid.
                before_count = len(win.workspace.active_tab.widgets)
                win.add_channel_widget("coolant")
                self.assertEqual(len(win.workspace.active_tab.widgets), before_count + 1)

                # Face switching Number <-> Scale via widget type_change_requested.
                added = win.workspace.active_tab.widgets[-1]
                self.assertEqual(added.type, "instrument")
                win._on_widget_type_change_requested(added.id, "scale")
                switched = next(w for w in win.workspace.active_tab.widgets if w.id == added.id)
                self.assertEqual(switched.type, "scale")

                # Menubar interface radio items and dynamic sync.
                self.assertIn("conn.iface.usbbus1", win._menu_actions)
                self.assertIn("conn.iface.usbbus2", win._menu_actions)
                self.assertIn("file.export_session", win._menu_actions)
                self.assertIn("file.import_session", win._menu_actions)
                win.set_interface_channel("PCAN_USBBUS2")
                self.assertTrue(win._menu_actions["conn.iface.usbbus2"].isChecked())
                self.assertFalse(win._menu_actions["conn.iface.usbbus1"].isChecked())

                # Tab reorder and duplicate.
                first_id = win.workspace.tabs[0].id
                win.reorder_tab(first_id, 2)
                self.assertEqual(win.workspace.tabs[2].id, first_id)
                win.duplicate_tab(first_id)
                self.assertEqual(len(win.workspace.tabs), 4)

                # Deleting every tab yields a valid persisted empty workspace + empty overlay.
                for tab in list(win.workspace.tabs):
                    win.delete_tab(tab.id)
                self.assertEqual(len(win.workspace.tabs), 0)
                self.assertIsNone(win.workspace.active_tab_id)
                self.assertFalse(win.workspace_area.empty_state.isHidden())
                self.assertTrue(win.workspace_area.scroll.isHidden())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_extension_hooks_mount_custom_widget_dock_and_menu(self) -> None:
        class CustomRomCard(WidgetCardBase):
            def __init__(self, spec: WidgetSpec, parent=None) -> None:
                super().__init__(spec, parent)
                self.custom_label = QLabel("ROM 3D Map", self.body)

        w_reg = default_widget_registry()
        d_reg = default_dock_registry()
        d_reg.register(
            DockSpec(
                dock_id="rom_tree",
                title="ROM Calibration Tree",
                side="left",
                default_width=260,
                min_width=200,
                max_width=420,
            )
        )
        triggered = []
        m_reg = MenuRegistry(
            (
                MenuContribution(
                    menu_id="rom",
                    title="ROM",
                    order=45,
                    items=(
                        MenuItemSpec(
                            item_id="rom.open",
                            label="Open ROM (.bin)...",
                            handler=lambda: triggered.append("open"),
                        ),
                    ),
                ),
            )
        )
        f_reg = WidgetFactoryRegistry(w_reg)
        f_reg.register("instrument", lambda spec, parent: CustomRomCard(spec, parent))

        with tempfile.TemporaryDirectory() as directory:
            win = DashboardMainWindow(
                _make_plan(Path(directory) / "settings.json"),
                widget_registry=w_reg,
                dock_registry=d_reg,
                menu_registry=m_reg,
                factory_registry=f_reg,
            )
            try:
                rom_dock = QLabel("Calibration Tree")
                win.dock_host.register_dock_widget("rom_tree", rom_dock, visible=True)
                self.assertTrue(win.dock_host.is_dock_visible("rom_tree"))
                self.assertIn("rom.open", win._menu_actions)
                win._menu_actions["rom.open"].trigger()
                self.assertEqual(triggered, ["open"])
                first_inst = next(
                    w for w in win.workspace.active_tab.widgets if w.type == "instrument"
                )
                self.assertIsInstance(win.workspace_area.canvas.card(first_inst.id), CustomRomCard)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_dock_persistent_rail_pin_switching_and_titlebar_buttons(self) -> None:
        from PySide6.QtWidgets import QWidget
        from tools.can_dashboard.extensions import DockRegistry
        from tools.can_dashboard.qt_ui.docks import DockHost

        reg = DockRegistry(
            (
                DockSpec(dock_id="rom_tree", title="ROM", side="left", default_width=260, min_width=180, max_width=420, order=10),
                DockSpec(dock_id="channels", title="Channels", side="left", default_width=244, min_width=180, max_width=400, order=20),
                DockSpec(dock_id="agent_chat", title="AI Chat", side="left", default_width=320, min_width=220, max_width=520, order=30),
            )
        )
        host = DockHost(QWidget(), registry=reg)
        try:
            host.resize(1080, 560)
            rom_w = QLabel("ROM")
            ch_w = QLabel("Channels")
            ag_w = QLabel("AI Chat")
            host.register_dock_widget("rom_tree", rom_w, visible=True)
            host.register_dock_widget("channels", ch_w, visible=False)
            host.register_dock_widget("agent_chat", ag_w, visible=False)
            host.show()
            self.app.processEvents()

            left_rail = host.rail_for_side("left")
            right_rail = host.rail_for_side("right")
            left_panel = host.panel_for_side("left")
            right_panel = host.panel_for_side("right")
            self.assertEqual(left_rail.tab_ids(), ("rom_tree", "channels", "agent_chat"))
            self.assertEqual(right_rail.tab_ids(), ())
            self.assertFalse(right_rail.isVisible())

            # Titlebar Pin and Close buttons carry crisp QSvgRenderer-rendered native QtAds icons.
            pin_btn = left_panel.header.pin_btn
            close_btn = left_panel.header.close_btn
            self.assertFalse(pin_btn.isCheckable())
            self.assertFalse(pin_btn.icon().isNull())
            self.assertFalse(close_btn.icon().isNull())

            # Clicking the titlebar Pin button pins the entire left sidebar as one unit.
            pin_btn.click()
            self.app.processEvents()
            self.assertTrue(host.is_side_pinned("left"))
            self.assertFalse(host.is_side_pinned("right"))
            self.assertEqual(left_rail.tab_ids(), ("rom_tree", "channels", "agent_chat"))
            for did in ("rom_tree", "channels", "agent_chat"):
                self.assertTrue(host.is_dock_pinned(did))
            self.assertTrue(host.is_dock_visible("rom_tree"))
            self.assertIs(left_panel.stack.currentWidget(), rom_w)

            # Switching tabs on the pinned left side swaps content in place without overlaying.
            left_rail.tab_widget("channels").click()
            self.app.processEvents()
            self.assertTrue(host.is_dock_visible("channels"))
            self.assertFalse(host.is_dock_visible("rom_tree"))
            self.assertIs(left_panel.stack.currentWidget(), ch_w)

            # Dragging a left dock shows only the opposite (right) drop zone.
            host._begin_dock_drag("rom_tree")
            self.assertFalse(host._panes["left"].drop_zone.isVisible())
            self.assertTrue(host._panes["right"].drop_zone.isVisible())
            host._end_dock_drag()
            self.assertFalse(host._panes["right"].drop_zone.isVisible())

            # Reordering downward within the same rail accounts for the removed source slot.
            left_rail.dock_dropped.emit("rom_tree", "left", 2)
            self.app.processEvents()
            self.assertEqual(left_rail.tab_ids(), ("channels", "rom_tree", "agent_chat"))
            # Move rom_tree back to top.
            left_rail.dock_dropped.emit("rom_tree", "left", 0)
            self.app.processEvents()
            self.assertEqual(left_rail.tab_ids(), ("rom_tree", "channels", "agent_chat"))

            # Drag/drop AI Chat onto the right edge drop zone moves it to the right sidebar.
            host._panes["right"].drop_zone.dock_dropped.emit("agent_chat", "right")
            self.app.processEvents()
            self.assertEqual(left_rail.tab_ids(), ("rom_tree", "channels"))
            self.assertEqual(right_rail.tab_ids(), ("agent_chat",))
            self.assertTrue(right_rail.isVisible())
            self.assertFalse(host.is_side_pinned("right"))

            # Pin the right sidebar and open AI Chat; left & right panes stay 100% independent.
            host.set_side_pinned("right", True, active_dock_id="agent_chat")
            self.app.processEvents()
            self.assertTrue(host.is_dock_visible("channels"))
            self.assertTrue(host.is_dock_visible("agent_chat"))
            self.assertIs(right_panel.stack.currentWidget(), ag_w)

            # Switching tabs in the left sidebar NEVER affects content or visibility in the right panel,
            # and preserves the side's user-resized width instead of jumping between defaults.
            host._record_side_width("left", 330)
            left_rail.tab_widget("rom_tree").click()
            self.app.processEvents()
            self.assertTrue(host.is_dock_visible("rom_tree"))
            self.assertEqual(host._panes["left"].width_px, 330)
            self.assertIs(left_panel.stack.currentWidget(), rom_w)
            self.assertTrue(host.is_dock_visible("agent_chat"))
            self.assertIs(right_panel.stack.currentWidget(), ag_w)

            # Reordering tabs within the left rail updates order without touching right.
            left_rail.dock_dropped.emit("channels", "left", 0)
            self.app.processEvents()
            self.assertEqual(left_rail.tab_ids(), ("channels", "rom_tree"))
            self.assertEqual(right_rail.tab_ids(), ("agent_chat",))

            # Clicking the active pinned rail tab collapses that side while keeping it pinned.
            left_rail.tab_widget("rom_tree").click()
            self.app.processEvents()
            self.assertFalse(host.is_dock_visible("rom_tree"))
            self.assertTrue(host.is_side_pinned("left"))
            self.assertTrue(host.is_dock_visible("agent_chat"))

            # Reopening from the rail restores pinned mode directly.
            left_rail.tab_widget("rom_tree").click()
            self.app.processEvents()
            self.assertTrue(host.is_dock_visible("rom_tree"))

            # Layout save/restore preserves pinned sides, side assignments, order, and active panels.
            saved = host.save_layout_state()
            host.reset_layout()
            self.app.processEvents()
            self.assertEqual(left_rail.tab_ids(), ("rom_tree", "channels", "agent_chat"))
            self.assertFalse(host.is_side_pinned("left"))
            self.assertFalse(host.is_side_pinned("right"))
            self.assertTrue(host.restore_layout_state(saved))
            self.app.processEvents()
            self.assertEqual(left_rail.tab_ids(), ("channels", "rom_tree"))
            self.assertEqual(right_rail.tab_ids(), ("agent_chat",))
            self.assertTrue(host.is_side_pinned("left"))
            self.assertTrue(host.is_side_pinned("right"))
            self.assertTrue(host.is_dock_visible("rom_tree"))
            self.assertTrue(host.is_dock_visible("agent_chat"))

            # Unpinning the left sidebar affects only the left side; clicking center collapses only
            # the unpinned left overlay while keeping the pinned right panel open.
            host.set_side_pinned("left", False, active_dock_id="rom_tree")
            self.app.processEvents()
            self.assertFalse(host.is_side_pinned("left"))
            self.assertTrue(host.is_side_pinned("right"))
            self.assertTrue(host.is_dock_visible("rom_tree"))
            self.assertTrue(host.is_dock_visible("agent_chat"))

            from PySide6.QtCore import QEvent, QPointF
            from PySide6.QtGui import QMouseEvent

            center = host._center
            ev = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(10, 10),
                QPointF(center.mapToGlobal(center.rect().center())),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            self.app.sendEvent(center, ev)
            self.app.processEvents()
            self.assertFalse(host.is_dock_visible("rom_tree"))
            self.assertTrue(host.is_dock_visible("agent_chat"))
        finally:
            host.shutdown()
            host.deleteLater()
            self.app.processEvents()

    def test_core_dialogs_replay_bar_and_settings_memory_only_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "settings.json"
            mlg_path = root / "run.mlg"

            # Create a small MLG with a manual marker for Replay + Events + ExportLoop.
            gen = model.DemoGenerator()
            src_model = model.DashboardModel(0x6F0, 1)
            rec = recording.TelemetryMlgRecorder(mlg_path, 1_776_000_000)
            for tick in range(1, 12):
                elapsed = (tick - 1) * 0.1
                for frame in gen.stock_context(tick, elapsed):
                    src_model.process_frame(frame, now=elapsed)
                for idx, frame in enumerate(gen.group(tick, elapsed)):
                    src_model.process_frame(frame, now=elapsed + idx * 0.0002)
                rec.append(src_model, elapsed)
                if tick == 5:
                    rec.append_marker("WOT Start", elapsed + 0.02)
            rec.close()

            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                # SettingsDialog live preview & revert on Cancel, then Apply with 60 Hz.
                dlg = SettingsDialog(
                    theme="dark",
                    ui_rate=30,
                    channel="PCAN_USBBUS1",
                    can_id=0x6F0,
                    ack=True,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    on_preview_theme=win.apply_theme_name,
                    parent=win,
                )
                dlg.day_radio.setChecked(True)
                self.assertEqual(win.theme.name, "day")
                dlg.reject()
                self.assertEqual(win.theme.name, "dark")

                dlg2 = SettingsDialog(
                    theme="dark",
                    logs_dir=str(root / "logs"),
                    show_fps_overlay=False,
                    channel="PCAN_USBBUS2",
                    can_id=0x6E0,
                    ack=False,
                    demo=True,
                    autostart=False,
                    record_trc=True,
                    parent=win,
                )
                dlg2.fps_check.setChecked(True)
                dlg2._on_apply()
                self.assertIsNotNone(dlg2.result_value)
                self.assertEqual(dlg2.result_value.ui_rate, 60)
                self.assertEqual(dlg2.result_value.logs_dir, str(root / "logs"))
                self.assertTrue(dlg2.result_value.show_fps_overlay)
                self.assertEqual(dlg2.result_value.can_id, 0x6E0)

                # Load replay and verify ReplayTransportBar + EventsDialog + ExportLoopDialog.
                win.controller.start_replay(mlg_path, 0x6F0)
                for _ in range(100):
                    win._pump_tick()
                    if win.controller.player is not None:
                        break
                    self.app.processEvents()
                self.assertIsNotNone(win.controller.player)
                win._paint_tick()
                self.assertFalse(win.replay_bar.isHidden())
                self.assertGreaterEqual(len(win.controller.events()), 1)

                ev_dlg = EventsDialog(win.controller, parent=win)
                self.assertGreaterEqual(ev_dlg.table.rowCount(), 1)
                ev_dlg.close()

                exp_dlg = ExportLoopDialog(win.controller, parent=win)
                csv_out = root / "exported_loop.csv"
                exp_dlg.csv_radio.setChecked(True)
                exp_dlg.path_edit.setText(str(csv_out))
                exp_dlg._export()
                self.assertTrue(win.controller.wait_background(5.0))
                self.assertTrue(csv_out.is_file())
                self.assertIn("MAF AVG", csv_out.read_text(encoding="utf-8").splitlines()[0])

                # DynamicPageDialog, ProtocolInfoDialog, PresetsDialog instantiate cleanly.
                for dialog in (
                    DynamicPageDialog(win.controller, parent=win),
                    ProtocolInfoDialog(win.controller, channel="PCAN_USBBUS1", ack=True, parent=win),
                    PresetsDialog(
                        current_workspace=win.workspace,
                        user_presets=(),
                        widget_registry=win.widget_registry,
                        on_load_workspace=lambda _ws, _name: None,
                        on_presets_changed=lambda _ps: None,
                        parent=win,
                    ),
                ):
                    dialog.close()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_cli_smoke_test_passes_with_expect_qpa_offscreen(self) -> None:
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        repo_root = Path(__file__).resolve().parents[3]
        result = subprocess.run(
            [
                sys.executable,
                str(repo_root / "tools/can_dashboard/app.py"),
                "--smoke-test",
                "--expect-qpa",
                "offscreen",
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)

    def test_tab_overflow_scale_invariance_settings_noop_and_icns_chunks(self) -> None:
        from tools.can_dashboard.qt_ui.icons import build_icns_bytes, render_app_icon_png
        from tools.can_dashboard.workspace import TabSpec, Workspace

        # ICNS container must use PNG-native OSTypes (no legacy icp4/icp5/icp6).
        pngs = {sz: render_app_icon_png(sz) for sz in (32, 64, 128, 256, 512, 1024)}
        icns_raw = build_icns_bytes(pngs)
        self.assertTrue(icns_raw.startswith(b"icns"))
        for expected_tag in (b"ic11", b"ic12", b"ic07", b"ic13", b"ic08", b"ic14", b"ic09", b"ic10"):
            self.assertIn(expected_tag, icns_raw)
        for legacy_tag in (b"icp4", b"icp5", b"icp6"):
            self.assertNotIn(legacy_tag, icns_raw)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                many_tabs = tuple(
                    TabSpec(id=f"tab-{i}", name=f"Long Tuning Tab Number {i}", widgets=())
                    for i in range(12)
                )
                ws = Workspace(
                    version=win.workspace.version,
                    tabs=many_tabs,
                    active_tab_id=many_tabs[0].id,
                    virtuals=(),
                    colors={},
                    color_mode=win.workspace.color_mode,
                )
                win.commit_workspace(ws)
                win.resize(1100, 720)
                win.show()
                self.app.processEvents()
                w0, h0 = win.width(), win.height()

                for th, sc in (("dark", 1.25), ("day", 1.4), ("day", 1.0), ("dark", 1.0)):
                    win.apply_theme_name(th, ui_scale=sc)
                    self.app.processEvents()
                    self.assertEqual((win.width(), win.height()), (w0, h0))

                # Unchanged SettingsDialog cancel must not trigger redundant preview callbacks.
                preview_calls: list[tuple[str, float]] = []
                dlg = SettingsDialog(
                    theme="dark",
                    ui_scale=1.0,
                    channel="PCAN_USBBUS1",
                    can_id=0x6F0,
                    ack=True,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    on_preview_appearance=lambda th, sc: preview_calls.append((th, sc)),
                    parent=win,
                )
                dlg.reject()
                self.assertEqual(preview_calls, [])
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_collapsible_widgets_topbar_page_switcher_and_markdown_heading_spacing(self):
        from tools.can_dashboard.qt_ui.agent.markdown_view import render_markdown_html
        from tools.can_dashboard.workspace import TabSpec

        md_html = render_markdown_html(
            "- [ ] Step 1 task\n\n### Step 2 heading\n\n- [ ] Next task\n"
        )
        self.assertIn("<p style=\"font-size:13px;font-weight:700;", md_html)
        self.assertIn("margin-top:12px;", md_html)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                w1 = WidgetSpec(
                    id="w-plot",
                    type="plot",
                    title="RPM Plot",
                    ids=("rpm",),
                    x=0,
                    y=0,
                    w=14,
                    h=8,
                )
                w2 = WidgetSpec(
                    id="w-timers",
                    type="timers",
                    title="Accel Timers",
                    ids=(),
                    x=0,
                    y=8,
                    w=14,
                    h=5,
                )
                ws = Workspace(
                    version=win.workspace.version,
                    tabs=(TabSpec(id="tab-col", name="Test", widgets=(w1, w2)),),
                    active_tab_id="tab-col",
                    virtuals=(),
                    colors={},
                    color_mode=win.workspace.color_mode,
                )
                win.commit_workspace(ws)
                win.resize(1100, 720)
                win.show()
                self.app.processEvents()

                # TopBar quick ECU Dynamic Watch button exists and is visible.
                self.assertTrue(win.page_switch_btn.isVisible())
                self.assertIn("watch:", win.page_switch_btn.text().lower())

                # Collapse w1 -> h becomes 1, expanded_h stored, body hidden, workspace round-trips.
                win.toggle_widget_collapsed("w-plot")
                self.app.processEvents()
                active_w1 = next(w for w in win.workspace.active_tab.widgets if w.id == "w-plot")
                self.assertEqual(active_w1.h, 1)
                self.assertTrue(active_w1.options.get("collapsed"))
                self.assertEqual(active_w1.options.get("expanded_h"), 8)
                card1 = win.workspace_area.canvas.card("w-plot")
                self.assertIsNotNone(card1)
                self.assertTrue(card1.is_collapsed)
                self.assertFalse(card1.body.isVisible())

                # Workspace JSON serialization round-trips collapsed h=1 cleanly.
                reloaded = Workspace.from_dict(win.workspace.to_dict())
                reloaded_w1 = next(w for w in reloaded.active_tab.widgets if w.id == "w-plot")
                self.assertEqual(reloaded_w1.h, 1)
                self.assertTrue(reloaded_w1.options.get("collapsed"))

                # Expand w1 -> restores h=8 cleanly without overlapping w2.
                win.toggle_widget_collapsed("w-plot")
                self.app.processEvents()
                restored_w1 = next(w for w in win.workspace.active_tab.widgets if w.id == "w-plot")
                restored_w2 = next(w for w in win.workspace.active_tab.widgets if w.id == "w-timers")
                self.assertEqual(restored_w1.h, 8)
                self.assertFalse(restored_w1.options.get("collapsed"))
                self.assertFalse(restored_w1.rect.overlaps(restored_w2.rect))
                self.assertTrue(win.workspace_area.canvas.card("w-plot").body.isVisible())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_replay_loading_bar_cancel_and_viewport_culling_on_scroll(self):
        from tools.can_dashboard.replay import ReplayProgress
        from tools.can_dashboard.workspace import TabSpec

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                w_top = WidgetSpec(
                    id="w-top",
                    type="instrument",
                    title="RPM",
                    ids=("rpm",),
                    x=0,
                    y=0,
                    w=8,
                    h=4,
                )
                w_far = WidgetSpec(
                    id="w-far",
                    type="instrument",
                    title="Coolant",
                    ids=("coolant",),
                    x=0,
                    y=120,
                    w=8,
                    h=4,
                )
                ws = Workspace(
                    version=win.workspace.version,
                    tabs=(TabSpec(id="tab-tall", name="Tall", widgets=(w_top, w_far)),),
                    active_tab_id="tab-tall",
                    virtuals=(),
                    colors={},
                    color_mode=win.workspace.color_mode,
                )
                win.commit_workspace(ws)
                win.resize(1100, 640)
                win.show()
                self.app.processEvents()

                # Viewport culling skips off-screen cards at y=120 while refreshing visible cards.
                top_card = win.workspace_area.canvas.card("w-top")
                far_card = win.workspace_area.canvas.card("w-far")
                top_calls = [0]
                far_calls = [0]
                orig_top = top_card.refresh
                orig_far = far_card.refresh
                top_card.refresh = lambda ctx: (top_calls.__setitem__(0, top_calls[0] + 1), orig_top(ctx))[1]
                far_card.refresh = lambda ctx: (far_calls.__setitem__(0, far_calls[0] + 1), orig_far(ctx))[1]

                win._paint_active_widgets()
                self.assertEqual(top_calls[0], 1)
                self.assertEqual(far_calls[0], 0)

                # Scrolling down brings w-far into view and triggers refresh.
                vbar = win.workspace_area.scroll.verticalScrollBar()
                vbar.setValue(far_card.y())
                self.app.processEvents()
                self.assertGreaterEqual(far_calls[0], 1)

                # Non-blocking ReplayTransportBar loading progress + Cancel button.
                win.controller.replay_loading = ReplayProgress(
                    filename="big.trc",
                    stage="reading",
                    fraction=0.42,
                    detail="Reading TRC (102.0 / 243.6 MB)...",
                    started_at=win.controller.clock.monotonic() - 2.0,
                )
                win._paint_tick()
                self.app.processEvents()
                self.assertTrue(win.replay_bar.isVisible())
                self.assertTrue(win.replay_bar._loading_row.isVisible())
                self.assertIn("42%", win.replay_bar.load_eta_label.text())
                self.assertIn("LOADING", win.source_badge.text())

                win.replay_bar.cancel_load_btn.click()
                self.app.processEvents()
                self.assertIsNone(win.controller.replay_loading)
                win._paint_tick()
                self.assertFalse(win.replay_bar.isVisible())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_time_plot_incremental_scroll_and_bg_cache(self) -> None:
        from array import array
        from PySide6.QtGui import QColor
        from tools.can_dashboard.events import SeriesWindow
        from tools.can_dashboard.qt_ui.widgets.time_plot import _TimePlotCanvas

        canvas = _TimePlotCanvas()
        canvas.resize(800, 320)
        canvas.show()
        self.app.processEvents()

        def make_win(t_end: float) -> SeriesWindow:
            t_start = t_end - 30.0
            n = 300
            dt = 30.0 / n
            times = array("d", (t_start + i * dt for i in range(n + 1)))
            vals = array("f", (14.5 + 0.4 * ((i % 10) / 10.0) for i in range(n + 1)))
            return SeriesWindow(
                times=times,
                series={"afr": vals},
                t_start=t_start,
                t_end=t_end,
                gaps=(),
            )

        kwargs = dict(
            panes=(("afr",),),
            colors={"afr": QColor("#38bdf8")},
            labels={"afr": "AFR"},
            units={"afr": "AFR"},
            digits={"afr": 2},
            inactive={},
            thresholds={},
            y_mode="auto",
            replay_active=True,
            replay_pos=100.0,
        )

        # Initial full render populates bg and traces pixmaps.
        canvas.set_state(window=make_win(100.0), latest={"afr": "14.50"}, **kwargs)
        canvas.grab()
        self.assertIsNotNone(canvas._bg_pixmap)
        self.assertIsNotNone(canvas._traces_pixmap)
        bg_id_before = id(canvas._bg_pixmap)
        first_t_end = canvas._traces_t_end
        self.assertAlmostEqual(first_t_end, 100.0, places=4)

        # Small forward shift uses incremental scroll path without rebuilding background.
        scroll_calls = [0]
        full_calls = [0]
        orig_draw = canvas._draw_pane_traces

        def spy_draw(*args, **kw):
            if kw.get("dirty_t_start") is not None:
                scroll_calls[0] += 1
            else:
                full_calls[0] += 1
            return orig_draw(*args, **kw)

        canvas._draw_pane_traces = spy_draw
        canvas.set_state(window=make_win(100.2), latest={"afr": "14.60"}, **kwargs)
        canvas.grab()
        self.assertEqual(id(canvas._bg_pixmap), bg_id_before)
        self.assertEqual(scroll_calls[0], 1)
        self.assertEqual(full_calls[0], 0)
        self.assertGreater(canvas._traces_t_end, first_t_end)

        # Backward seek falls back cleanly to a full redraw.
        canvas.set_state(window=make_win(80.0), latest={"afr": "14.50"}, **kwargs)
        canvas.grab()
        self.assertEqual(full_calls[0], 1)
        self.assertAlmostEqual(canvas._traces_t_end, 80.0, places=4)
        canvas.close()
        canvas.deleteLater()
        self.app.processEvents()

    def test_number_card_sparkline_timed_bounds_hysteresis(self) -> None:
        from PySide6.QtGui import QColor
        from tools.can_dashboard.events import SparklineData
        from tools.can_dashboard.qt_ui.widgets.number_scale import _NumberScaleCanvas

        canvas = _NumberScaleCanvas(mode="number")
        canvas.resize(260, 110)
        canvas.show()
        self.app.processEvents()

        sp_peak = SparklineData(
            times=(0.0, 10.0, 20.0, 30.0),
            values=(0.0, 0.0, -5.0, 0.0),
            t_start=0.0,
            t_end=30.0,
        )
        canvas.set_data(
            value_text="0.000",
            numeric=0.0,
            unit="deg",
            color=QColor("#c084fc"),
            series=sp_peak,
            show_sparkline=True,
            inactive_page=None,
            alert_active=False,
        )
        canvas.grab()
        self.assertIsNotNone(canvas._held_spark_bounds)
        held_lo, held_hi, _ = canvas._held_spark_bounds
        self.assertLessEqual(held_lo, -5.0)
        self.assertGreaterEqual(held_hi, 0.0)

        # When the dip exits the window, hysteresis holds the prior Y range briefly.
        sp_flat = SparklineData(
            times=(10.0, 20.0, 30.0, 40.0),
            values=(0.0, 0.0, 0.0, 0.0),
            t_start=10.0,
            t_end=40.0,
        )
        canvas.set_data(
            value_text="0.000",
            numeric=0.0,
            unit="deg",
            color=QColor("#c084fc"),
            series=sp_flat,
            show_sparkline=True,
            inactive_page=None,
            alert_active=False,
        )
        canvas.grab()
        lo2, hi2, shrink_since = canvas._held_spark_bounds
        self.assertEqual((lo2, hi2), (held_lo, held_hi))
        self.assertIsNotNone(shrink_since)
        canvas.close()
        canvas.deleteLater()
        self.app.processEvents()

    def test_crisp_polyline_renders_opaque_and_translucent_at_hidpi(self) -> None:
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QColor, QPainter, QPixmap
        from tools.can_dashboard.qt_ui.widgets.time_plot import _draw_crisp_polyline

        pts = [QPointF(4.0, 20.0), QPointF(30.0, 10.0), QPointF(56.0, 22.0)]
        for dpr, col in ((1.0, QColor("#00c8ff")), (2.0, QColor("#22dd44")), (2.0, QColor(255, 160, 0, 128))):
            pm = QPixmap(int(64 * dpr), int(32 * dpr))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pm)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            _draw_crisp_polyline(painter, pts, col, 1.45, dpr)
            # Single-point and empty inputs must be harmless no-ops.
            _draw_crisp_polyline(painter, pts[:1], col, 1.45, dpr)
            _draw_crisp_polyline(painter, [], col, 1.45, dpr)
            painter.end()
            img = pm.toImage()
            lit = sum(
                1
                for x in range(img.width())
                for y in range(img.height())
                if img.pixelColor(x, y).alpha() > 0
            )
            self.assertGreater(lit, 20)

    def test_fps_overlay_docks_in_status_bar_without_overlapping_scroll_area(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                win.resize(1200, 760)
                win.show()
                win.fps_overlay.show()
                self.app.processEvents()
                self.assertTrue(win.footer.isAncestorOf(win.fps_overlay))
                fps_global = win.fps_overlay.mapToGlobal(win.fps_overlay.rect().topLeft())
                scroll_bottom = (
                    win.workspace_area.scroll.mapToGlobal(
                        win.workspace_area.scroll.rect().bottomLeft()
                    ).y()
                )
                # Docked HUD sits inside the bottom QStatusBar below the scroll viewport.
                self.assertGreaterEqual(fps_global.y(), scroll_bottom - 2)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_settings_dialog_transport_provider_discovery_and_session_only_safety(self) -> None:
        import json
        from tools.can_dashboard import settings as dashboard_settings
        from tools.can_dashboard.transport import (
            DiscoveredDevice,
            J2534Transport,
            PythonCanTransport,
            SerialKlineTransport,
            TransportRegistry,
        )

        fake_j2534 = J2534Transport(
            registry_reader=lambda: [
                (
                    r"SOFTWARE\PassThruSupport.04.04",
                    "OpenPort 2.0",
                    {
                        "Name": "Tactrix OpenPort 2.0",
                        "Vendor": "Tactrix",
                        "FunctionLibrary": r"C:\Windows\System32\op20pt64.dll",
                        "CAN": 1,
                        "ISO15765": 1,
                    },
                )
            ]
        )
        fake_serial = SerialKlineTransport(
            port_lister=lambda: [("/dev/ttyUSB0", "FTDI KKL")]
        )
        reg = TransportRegistry((PythonCanTransport(), fake_j2534, fake_serial))

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                dlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    can_id=0x6F0,
                    ack=True,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="pcan",
                    bitrate=500_000,
                    transport_registry=reg,
                    parent=win,
                )
                # Non-CAN provider (serial-kline) is excluded from live CAN dialog.
                self.assertEqual(dlg.provider_combo.findData("serial-kline"), -1)
                # Switch to J2534 provider: stale PCAN channel is cleared and only live CAN interface is listed.
                j_idx = dlg.provider_combo.findData("j2534")
                self.assertGreaterEqual(j_idx, 0)
                dlg.provider_combo.setCurrentIndex(j_idx)
                self.assertEqual(dlg.channel_combo.currentText(), "")
                self.assertEqual(dlg.interface_combo.count(), 1)
                self.assertEqual(dlg.interface_combo.currentText(), "can")
                self.assertFalse(dlg.interface_combo.isEditable())
                # Empty J2534 channel is rejected cleanly without silently substituting PCAN_USBBUS1.
                dlg._on_apply()
                self.assertIsNone(dlg.result_value)
                self.assertFalse(dlg.error_label.isHidden())

                # scan_adapters() auto-selects the discovered DLL (no manual setCurrentIndex workaround).
                found = dlg.scan_adapters()
                self.assertEqual(len(found), 1)
                self.assertEqual(dlg.channel_combo.currentText(), r"C:\Windows\System32\op20pt64.dll")

                # Switching back j2534 -> python-can must NOT carry over "can" or the J2534 DLL path.
                py_idx = dlg.provider_combo.findData("python-can")
                self.assertGreaterEqual(py_idx, 0)
                dlg.provider_combo.setCurrentIndex(py_idx)
                self.assertTrue(dlg.interface_combo.isEditable())
                self.assertEqual(dlg.interface_combo.currentText(), "pcan")
                self.assertEqual(dlg.channel_combo.currentText(), "PCAN_USBBUS1")

                # Regression: selecting a discovered PCAN_USBBUS2 while on gs_usb must NOT clobber
                # the channel back to PCAN_USBBUS1 via _on_interface_changed(), and switching
                # interface away from a discovered gs_usb bus:addr channel resets to the new default.
                dlg.interface_combo.setCurrentText("gs_usb")
                self.assertEqual(dlg.channel_combo.currentText(), "0")
                dlg.channel_combo.blockSignals(True)
                dlg.channel_combo.clear()
                dlg.channel_combo.addItem(
                    "128:5",
                    DiscoveredDevice(
                        provider_id="python-can",
                        interface="gs_usb",
                        channel="128:5",
                        label="gs_usb: canable (128:5)",
                        protocol_hint="can",
                    ),
                )
                dlg.channel_combo.addItem(
                    "PCAN_USBBUS2",
                    DiscoveredDevice(
                        provider_id="python-can",
                        interface="pcan",
                        channel="PCAN_USBBUS2",
                        label="pcan: PCAN_USBBUS2",
                        protocol_hint="can",
                    ),
                )
                dlg.channel_combo.setCurrentIndex(0)
                dlg.channel_combo.blockSignals(False)
                dlg.channel_combo.setCurrentIndex(1)
                self.assertEqual(dlg.interface_combo.currentText(), "pcan")
                self.assertEqual(dlg.channel_combo.currentText(), "PCAN_USBBUS2")
                dlg.channel_combo.setCurrentIndex(0)
                self.assertEqual(dlg.interface_combo.currentText(), "gs_usb")
                self.assertEqual(dlg.channel_combo.currentText(), "128:5")
                dlg.interface_combo.setCurrentText("pcan")
                self.assertEqual(dlg.channel_combo.currentText(), "PCAN_USBBUS1")

                # Switch back to J2534, scan, and apply cleanly.
                dlg.provider_combo.setCurrentIndex(j_idx)
                dlg.scan_adapters()
                dlg.bitrate_combo.setCurrentText("250000")
                dlg._on_apply()
                self.assertIsNotNone(dlg.result_value)
                assert dlg.result_value is not None
                self.assertEqual(dlg.result_value.provider_id, "j2534")
                self.assertEqual(dlg.result_value.interface, "can")
                self.assertEqual(dlg.result_value.channel, r"C:\Windows\System32\op20pt64.dll")
                self.assertEqual(dlg.result_value.bitrate, 250_000)

                # QtWorkbenchBridge.sync_source_mode updates window transport fields and stop_source revokes TX grants.
                from tools.can_dashboard.mcp.bridge import (
                    CanTxApprovalDecision,
                    CanTxConfirmationRequest,
                )
                from tools.can_dashboard.qt_ui.agent.qt_bridge import QtWorkbenchBridge

                qt_bridge = QtWorkbenchBridge(win)
                try:
                    qt_bridge.sync_source_mode(
                        provider_id="python-can",
                        interface="virtual",
                        channel="vcan_qt_sync",
                        bitrate=250_000,
                        can_id=0x6F0,
                        ack=True,
                        demo=False,
                    )
                    self.assertEqual(win._transport_provider, "python-can")
                    self.assertEqual(win._transport_interface, "virtual")
                    self.assertEqual(win._channel, "vcan_qt_sync")
                    self.assertEqual(win._bitrate, 250_000)
                    qt_bridge.can_tx_gate().evaluate(
                        CanTxConfirmationRequest(
                            kind="send_frames",
                            action="send_can_frames",
                            rationale="seed qt grant",
                            interface="python-can:virtual:vcan_qt_sync",
                            bitrate=250_000,
                            ack_mode=True,
                            tx_ids=(0x7E0,),
                            source_generation=win.controller.generation,
                        ),
                        lambda _r: CanTxApprovalDecision("approve_session_ids"),
                    )
                    self.assertEqual(qt_bridge.can_tx_gate().granted_tx_ids(), (0x7E0,))
                    win.controller.stop_source()
                    self.assertEqual(qt_bridge.can_tx_gate().granted_tx_ids(), ())
                finally:
                    qt_bridge.close()

                # Custom python-can backend is preserved when reopening SettingsDialog.
                dlg_custom = SettingsDialog(
                    theme="dark",
                    channel="can0",
                    can_id=0x6F0,
                    ack=False,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    provider_id="python-can",
                    interface="ixxat",
                    bitrate=500_000,
                    transport_registry=reg,
                    parent=win,
                )
                self.assertEqual(dlg_custom.interface_combo.currentText(), "ixxat")

                # Switching via PCAN quick-menu resets provider/interface back to python-can/pcan.
                win._transport_provider = "j2534"
                win._transport_interface = "can"
                win._channel = r"C:\Windows\System32\op20pt64.dll"
                win.set_interface_channel("PCAN_USBBUS2")
                self.assertEqual(win._transport_provider, "python-can")
                self.assertEqual(win._transport_interface, "pcan")
                self.assertEqual(win._channel, "PCAN_USBBUS2")

                # Session-only safety: persisting settings.json never writes any transport key.
                win.controller.store_settings(theme="day")
                win.controller.wait_background(2.0)
                self.assertTrue(settings_path.is_file())
                saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
                for forbidden in dashboard_settings.FORBIDDEN_PERSISTED_KEYS:
                    self.assertNotIn(forbidden, saved_doc)

                # Metric / Imperial display unit switching updates catalog, readouts, and menu state,
                # while alerts continue evaluating against canonical base units (90 degC = 194 degF < 100 degC).
                self.assertEqual(win.controller.settings.unit_system, "metric")
                win.controller.model.coolant_551_c = 90.0
                win.controller.model._numeric_cache = None
                win.set_unit_system("imperial")
                self.assertEqual(win.controller.settings.unit_system, "imperial")
                assert win.controller.catalog is not None
                self.assertEqual(win.controller.catalog.unit_for("coolant"), "degF")
                self.assertEqual(win.controller.catalog.unit_for("vehicle_speed_kmh"), "mph")
                self.assertAlmostEqual(win.controller.metric_value("coolant"), 194.0, places=1)
                self.assertAlmostEqual(win.controller.metric_value("coolant", convert_units=False), 90.0, places=1)
                self.assertAlmostEqual(win.controller.convert_display_value("coolant", 100.0), 212.0, places=1)
                self.assertTrue(win._menu_actions["view.units.imperial"].isChecked())
                self.assertFalse(win._menu_actions["view.units.metric"].isChecked())
                # Direct controller unit change resyncs ChannelCatalogDock on refresh_values()
                # without resetting active_page_id back to 0.
                win.channel_dock.set_active_page(None)
                win.controller.set_channel_unit("coolant", "degC")
                win.channel_dock.refresh_values(win.controller)
                self.assertIs(win.channel_dock._catalog, win.controller.catalog)
                self.assertIsNone(win.channel_dock._active_page_id)
                self.assertEqual(win.controller.catalog.unit_for("coolant"), "degC")
                win.set_unit_system("metric")
                self.assertEqual(win.controller.catalog.unit_for("coolant"), "degC")
                self.assertTrue(win._menu_actions["view.units.metric"].isChecked())

                # Invalid bitrate is rejected cleanly without accepting the dialog.
                dlg_bad = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    can_id=0x6F0,
                    ack=True,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    transport_registry=reg,
                    parent=win,
                )
                dlg_bad.bitrate_combo.setCurrentText("not-a-baud")
                dlg_bad._on_apply()
                self.assertIsNone(dlg_bad.result_value)
                self.assertFalse(dlg_bad.error_label.isHidden())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_step_0b3_dtc_manager_ecu_tools_and_road_dyno_widget(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        from tools.can_dashboard.protocols import Obd2Protocol
        from tools.can_dashboard.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
        from tools.can_dashboard.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
        from tools.can_dashboard.qt_ui.grid import WidgetRenderContext
        from tools.can_dashboard.qt_ui.widgets.road_dyno import RoadDynoWidgetCard
        from tools.can_dashboard.tests.test_protocols import _IsoTpLoopbackEcuConnection
        from tools.can_dashboard.transport.base import TransportConfig
        from tools.can_dashboard.workspace import WidgetSpec

        cleared = [False]

        def mock_obd(req: bytes):
            if req == b"\x03":
                return b"\x43\x01\x03\x00"
            if req == b"\x07":
                return b"\x47\x00"
            if req == b"\x02\x02\x00":
                return b"\x42\x02\x00\x03\x00"
            if req == b"\x02\x05\x00":
                return b"\x42\x05\x00\x82"
            if req == b"\x04":
                cleared[0] = True
                return b"\x44"
            if req == b"\x09\x02":
                return b"\x49\x02\x01" + b"JN1CV61E08M123456"
            if req == b"\x01\x06":
                return b"\x41\x06\x80"
            return bytes([0x7F, req[0], 0x12])

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                # Menu actions for Step 0B-3 tools are mounted.
                self.assertIn("tools.dtc_manager", win._menu_actions)
                self.assertIn("tools.ecu_tools", win._menu_actions)
                self.assertIn("rec.csv", win._menu_actions)

                conn = _IsoTpLoopbackEcuConnection(mock_obd)
                sess = Obd2Protocol().create_session(conn)
                with sess:
                    # 1) DTC Manager: read DTCs, read Freeze Frame, cancel Clear, then confirm Clear.
                    allow = [False]
                    dtc_dlg = DtcManagerDialog(
                        win.controller,
                        session=sess,
                        confirm_fn=lambda _t, _m: allow[0],
                        parent=win,
                    )
                    entries = dtc_dlg.read_dtcs()
                    self.assertEqual([e.code for e in entries], ["P0300"])
                    self.assertEqual(dtc_dlg.dtc_table.rowCount(), 1)
                    dtc_dlg.read_freeze_frame()
                    self.assertGreaterEqual(dtc_dlg.ff_table.rowCount(), 1)
                    self.assertFalse(dtc_dlg.clear_dtcs())
                    self.assertFalse(cleared[0])
                    allow[0] = True
                    self.assertTrue(dtc_dlg.clear_dtcs())
                    self.assertTrue(cleared[0])
                    dtc_dlg.deleteLater()

                    # 2) ECU Tools: ECU Info, LTV refresh (no duplicate trim rows), cancel/confirm Reset.
                    cleared[0] = False
                    allow[0] = False
                    ecu_dlg = EcuToolsDialog(
                        win.controller,
                        session=sess,
                        confirm_fn=lambda _t, _m: allow[0],
                        parent=win,
                    )
                    ecu_dlg.read_ecu_info()
                    self.assertEqual(ecu_dlg.vin_label.text(), "JN1CV61E08M123456")
                    ltv = ecu_dlg.refresh_ltv()
                    self.assertIsNotNone(ltv)
                    trim_labels = [
                        ecu_dlg.trims_table.item(r, 0).text()
                        for r in range(ecu_dlg.trims_table.rowCount())
                    ]
                    self.assertEqual(len(trim_labels), len(set(trim_labels)))
                    self.assertFalse(ecu_dlg.execute_reset())
                    self.assertFalse(cleared[0])
                    allow[0] = True
                    self.assertTrue(ecu_dlg.execute_reset())
                    self.assertTrue(cleared[0])
                    ecu_dlg.deleteLater()

                # 2b) Switching session_combo updates button states and clears stale DTCs.
                lo_conn = _IsoTpLoopbackEcuConnection(mock_obd)
                lo_conn.config = TransportConfig(provider_id="mock", channel="loop0", listen_only=True)
                lo_sess = Obd2Protocol().create_session(lo_conn)
                tx_conn = _IsoTpLoopbackEcuConnection(mock_obd)
                tx_sess = Obd2Protocol().create_session(tx_conn)
                with lo_sess, tx_sess:
                    win.controller.attach_protocol_session(lo_sess, session_id="lo", start_thread=False)
                    win.controller.attach_protocol_session(tx_sess, session_id="tx", start_thread=False)
                    sw_dlg = DtcManagerDialog(win.controller, parent=win)
                    lo_idx = sw_dlg.session_combo.findData(lo_sess)
                    tx_idx = sw_dlg.session_combo.findData(tx_sess)
                    self.assertGreaterEqual(lo_idx, 0)
                    self.assertGreaterEqual(tx_idx, 0)
                    sw_dlg.session_combo.setCurrentIndex(lo_idx)
                    self.assertFalse(sw_dlg.read_btn.isEnabled())
                    self.assertFalse(sw_dlg.clear_btn.isEnabled())
                    sw_dlg.session_combo.setCurrentIndex(tx_idx)
                    self.assertTrue(sw_dlg.read_btn.isEnabled())
                    sw_dlg.read_dtcs()
                    self.assertEqual(sw_dlg.dtc_table.rowCount(), 1)
                    sw_dlg.session_combo.setCurrentIndex(lo_idx)
                    self.assertEqual(sw_dlg.dtc_table.rowCount(), 0)
                    self.assertFalse(sw_dlg.clear_btn.isEnabled())
                    sw_dlg.deleteLater()
                    win.controller.detach_protocol_session("lo")
                    win.controller.detach_protocol_session("tx")

                # 3) Road Dyno widget computes and renders a pull, immediately redraws on Pin/Clear/Preset,
                # and works when WidgetEditorDialog edits it without wiping options.
                for i in range(15):
                    t_s = i * 0.15
                    rpm = 2500.0 + i * 300.0
                    spd = 45.0 + i * 6.5
                    win.controller.history.append(
                        t_s,
                        {"rpm": rpm, "vehicle_speed_kmh": spd, "absolute_throttle": 99.0},
                    )
                spec = WidgetSpec(
                    id="w-dyno",
                    type="road_dyno",
                    title="Road Dyno",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"preset": "vq25hr_v36_5at"},
                )
                card = RoadDynoWidgetCard(spec, parent=win)
                emitted_opts: list[dict] = []
                card.options_updated.connect(lambda _wid, opts: emitted_opts.append(dict(opts)))
                card.set_theme(win._theme)
                card.resize(520, 320)
                ctx = WidgetRenderContext(
                    controller=win.controller,
                    catalog=win.controller.catalog,
                    theme=win._theme,
                    colors={},
                    active_page_id=None,
                    replay_active=False,
                )
                card.refresh(ctx)
                self.assertIsNotNone(card.last_result)
                assert card.last_result is not None
                self.assertGreater(card.last_result.peak_hp, 50.0)
                card._on_pin_baseline()
                self.assertIs(card.baseline_result, card.last_result)
                self.assertIs(card._canvas._baseline, card.last_result)
                self.assertIn("(+0.0", card.summary_label.text())
                z_idx = card.preset_combo.findData("vq37vhr_370z_6mt")
                card.preset_combo.setCurrentIndex(z_idx)
                self.assertTrue(emitted_opts and emitted_opts[-1].get("preset") == "vq37vhr_370z_6mt")
                card._on_clear_baseline()
                self.assertIsNone(card._canvas._baseline)
                card.grab()
                card.deleteLater()

                # 4) WidgetEditorDialog preserves road_dyno options and clears ids.
                from tools.can_dashboard.extensions import default_widget_registry
                from tools.can_dashboard.qt_ui.dialogs.widget_editor import WidgetEditorDialog

                ed = WidgetEditorDialog(
                    widget=spec,
                    catalog=win.controller.catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                self.assertEqual(ed.options_stack.currentIndex(), 7)
                ed._on_save()
                self.assertIsNotNone(ed.result_spec)
                assert ed.result_spec is not None
                self.assertEqual(ed.result_spec.type, "road_dyno")
                self.assertEqual(ed.result_spec.ids, ())
                self.assertEqual(ed.result_spec.options.get("preset"), "vq25hr_v36_5at")
                ed.deleteLater()

                # 5) Record CSV Log dialog resolves logs dir cleanly, honors TSV filter, and drops empty sidecar.
                from tools.can_dashboard import events as dashboard_events

                csv_target = Path(tmp) / "menu_rec.csv"
                orig_get_save = QFileDialog.getSaveFileName
                try:
                    QFileDialog.getSaveFileName = staticmethod(lambda *a, **kw: (str(csv_target), "CSV Logs (*.csv)"))
                    win.start_csv_recording_dialog()
                finally:
                    QFileDialog.getSaveFileName = orig_get_save
                self.assertIsNotNone(win.controller.recorder)
                win.mark_now()
                win.controller.stop_recording()
                self.assertFalse(csv_target.exists())
                self.assertFalse(dashboard_events.sidecar_path(csv_target).exists())

                tsv_base = Path(tmp) / "menu_rec_tsv"
                try:
                    QFileDialog.getSaveFileName = staticmethod(lambda *a, **kw: (str(tsv_base), "TSV Logs (*.tsv)"))
                    win.start_csv_recording_dialog()
                finally:
                    QFileDialog.getSaveFileName = orig_get_save
                self.assertEqual(win._last_recording_path, tsv_base.with_suffix(".tsv"))
                win.controller.stop_recording()

                # 6) Custom Road Dyno profile preserved in WidgetEditorDialog & RoadDynoWidgetCard;
                # channel-less auto-title & drop guard enforced.
                custom_spec = WidgetSpec(
                    id="w-dyno-custom",
                    type="road_dyno",
                    title="My 350Z Dyno",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"name": "Custom 350Z", "mass_kg": 1480.0, "gear_ratio": 1.335},
                )
                custom_card = RoadDynoWidgetCard(custom_spec, parent=win)
                self.assertEqual(custom_card.preset_combo.currentData(), "__custom__")
                self.assertIn("Custom 350Z", custom_card.preset_combo.currentText())
                custom_card.deleteLater()

                ed_custom = WidgetEditorDialog(
                    widget=custom_spec,
                    catalog=win.controller.catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                self.assertEqual(ed_custom.dyno_preset_combo.currentData(), "__custom__")
                ed_custom._on_save()
                assert ed_custom.result_spec is not None
                self.assertAlmostEqual(ed_custom.result_spec.options.get("mass_kg"), 1480.0, places=2)
                self.assertNotIn("preset", ed_custom.result_spec.options)
                ed_custom.deleteLater()

                rpm_widget = WidgetSpec(
                    id="w-rpm-conv",
                    type="instrument",
                    title="",
                    x=0,
                    y=0,
                    w=6,
                    h=4,
                    ids=("rpm",),
                )
                ed_conv = WidgetEditorDialog(
                    widget=rpm_widget,
                    catalog=win.controller.catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                dyno_tidx = ed_conv.type_combo.findData("road_dyno")
                ed_conv.type_combo.setCurrentIndex(dyno_tidx)
                ed_conv._on_save()
                assert ed_conv.result_spec is not None
                self.assertEqual(ed_conv.result_spec.title, "Road Dyno")
                self.assertEqual(ed_conv.result_spec.ids, ())
                ed_conv.deleteLater()

                # 7) EcuToolsDialog clears LTV tables on session switch.
                from PySide6.QtCore import QPoint

                win._replace_active_tab_widgets((custom_spec,))
                win._on_channel_dropped_on_widget(custom_spec.id, "rpm", QPoint(10, 10))
                self.assertEqual(win._workspace.active_tab.widgets[0].ids, ())

                # 8) Round-3 UI regressions: TSV filter overrides .csv initial, dotted filename
                # preserved, preset overrides vs UI-only keys, OBD-II reset_mode_combo filtering,
                # and volt TPS ignored by RoadDynoWidgetCard.
                csv_to_tsv = Path(tmp) / "switch_filter.csv"
                try:
                    QFileDialog.getSaveFileName = staticmethod(
                        lambda *a, **kw: (str(csv_to_tsv), "TSV Logs (*.tsv)")
                    )
                    win.start_csv_recording_dialog()
                finally:
                    QFileDialog.getSaveFileName = orig_get_save
                self.assertEqual(win._last_recording_path, csv_to_tsv.with_suffix(".tsv"))
                win.controller.stop_recording()

                dotted_base = Path(tmp) / "pull.2026.12"
                try:
                    QFileDialog.getSaveFileName = staticmethod(
                        lambda *a, **kw: (str(dotted_base), "CSV Logs (*.csv)")
                    )
                    win.start_csv_recording_dialog()
                finally:
                    QFileDialog.getSaveFileName = orig_get_save
                self.assertEqual(win._last_recording_path, Path(tmp) / "pull.2026.12.csv")
                win.controller.stop_recording()

                override_spec = WidgetSpec(
                    id="w-dyno-ovr",
                    type="road_dyno",
                    title="Overridden V36",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"preset": "vq25hr_v36_5at", "mass_kg": 1700.0},
                )
                ovr_card = RoadDynoWidgetCard(override_spec, parent=win)
                self.assertEqual(ovr_card.preset_combo.currentData(), "__custom__")
                ovr_card.deleteLater()

                ui_only_spec = WidgetSpec(
                    id="w-dyno-ui",
                    type="road_dyno",
                    title="Collapsed Dyno",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"collapsed": False, "expanded_h": 9},
                )
                ui_card = RoadDynoWidgetCard(ui_only_spec, parent=win)
                self.assertNotEqual(ui_card.preset_combo.currentData(), "__custom__")
                ui_card.deleteLater()

                ed_ovr = WidgetEditorDialog(
                    widget=override_spec,
                    catalog=win.controller.catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                self.assertEqual(ed_ovr.dyno_preset_combo.currentData(), "__custom__")
                v36_idx = ed_ovr.dyno_preset_combo.findData("vq25hr_v36_5at")
                ed_ovr.dyno_preset_combo.setCurrentIndex(v36_idx)
                ed_ovr._on_save()
                assert ed_ovr.result_spec is not None
                self.assertAlmostEqual(ed_ovr.result_spec.options.get("mass_kg"), 1620.0, places=1)
                ed_ovr.deleteLater()

                # OBD-II EcuToolsDialog exposes only 'learned' reset mode (not UDS hard/soft).
                ecu_obd_dlg = EcuToolsDialog(win.controller, session=tx_sess, parent=win)
                obd_modes = [
                    ecu_obd_dlg.reset_mode_combo.itemData(i)
                    for i in range(ecu_obd_dlg.reset_mode_combo.count())
                ]
                self.assertEqual(obd_modes, ["learned"])
                ecu_obd_dlg.deleteLater()

                # Volt TPS column in CSV does not suppress RoadDynoWidgetCard WOT pull detection.
                from tools.can_dashboard import replay as dashboard_replay

                volt_csv = Path(tmp) / "volt_tps_pull.csv"
                volt_lines = ["Time (s),Engine Speed (RPM),Vehicle Speed (km/h),Throttle Position (V)"]
                for idx in range(25):
                    volt_lines.append(f"{idx * 0.15:.2f},{2500.0 + idx * 190.0:.1f},{45.0 + idx * 4.2:.1f},4.35")
                volt_csv.write_text("\n".join(volt_lines) + "\n", encoding="utf-8")
                volt_tl = dashboard_replay.load_timeline(
                    volt_csv, 0x6F0, catalog=win.controller.base_catalog(include_replay=False)
                )
                win.controller.open_replay(volt_tl)
                volt_card = RoadDynoWidgetCard(spec, parent=win)
                volt_card.set_theme(win._theme)
                volt_ctx = WidgetRenderContext(
                    controller=win.controller,
                    catalog=win.controller.catalog,
                    theme=win._theme,
                    colors={},
                    active_page_id=None,
                    replay_active=True,
                )
                volt_card.refresh(volt_ctx)
                self.assertIsNotNone(volt_card.last_result)
                volt_card.deleteLater()
                win.controller.stop_source()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_auto_update_dialog_safety_gating_skip_channel_and_settings_integration(self) -> None:
        import hashlib
        import io
        import time
        import urllib.error
        from tools.can_dashboard import PRODUCT_SLUG, updater
        from tools.can_dashboard.qt_ui.dialogs import UpdateDialog

        asset_bytes = b"verified-installer-binary-content"
        good_sha = hashlib.sha256(asset_bytes).hexdigest()
        bad_sha = "f" * 64
        asset_name = f"{PRODUCT_SLUG}-v15.0.0-windows-x64-setup.exe"
        asset_url = f"https://github.com/nulz-org/vq/releases/download/v15.0.0/{asset_name}"
        sums_url = "https://github.com/nulz-org/vq/releases/download/v15.0.0/SHA256SUMS.txt"
        api_url = f"https://api.github.com/repos/nulz-org/vq/releases?per_page={updater.DEFAULT_RELEASES_PER_PAGE}"
        releases_payload = json.dumps(
            [
                {
                    "tag_name": "v15.1.0-rc.1",
                    "name": "v15.1.0-rc.1",
                    "draft": False,
                    "prerelease": True,
                    "published_at": "2026-12-14T12:00:00Z",
                    "html_url": "https://github.com/nulz-org/vq/releases/tag/v15.1.0-rc.1",
                    "body": "## Pre-release RC1",
                    "assets": [
                        {
                            "name": f"{PRODUCT_SLUG}-v15.1.0-rc.1-windows-x64-setup.exe",
                            "browser_download_url": f"https://github.com/nulz-org/vq/releases/download/v15.1.0-rc.1/{PRODUCT_SLUG}-v15.1.0-rc.1-windows-x64-setup.exe",
                            "size": len(asset_bytes),
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": "https://github.com/nulz-org/vq/releases/download/v15.1.0-rc.1/SHA256SUMS.txt",
                            "size": 120,
                        },
                    ],
                },
                {
                    "tag_name": "v15.0.0",
                    "name": "v15.0.0",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-14T10:00:00Z",
                    "html_url": "https://github.com/nulz-org/vq/releases/tag/v15.0.0",
                    "body": (
                        "Build from commit `7b62e358f626b4718413aa4f1cae6e0fed908852`.\n\n"
                        "Changes since `build-20261214-170343-2307e1f7`.\n\n"
                        "## Highlights\n"
                        "- Verified auto-update (`7b62e358f`)\n\n"
                        "## Artifacts\n\n"
                        "| Artifact | File | SHA-256 |\n"
                        "| --- | --- | --- |\n"
                        "| Windows | `setup.exe` | `deadbeef` |\n\n"
                        "The checksums are also available in `SHA256SUMS.txt`."
                    ),
                    "assets": [
                        {
                            "name": asset_name,
                            "browser_download_url": asset_url,
                            "size": len(asset_bytes),
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "browser_download_url": sums_url,
                            "size": 120,
                        },
                    ],
                },
            ]
        ).encode("utf-8")

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)
                self.headers = {"Content-Length": str(len(data))}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                self._buf.close()

        class _FakeOpener:
            def __init__(self, routes: dict[str, bytes]) -> None:
                self._routes = routes

            def open(self, req, timeout=10.0):
                if req.full_url not in self._routes:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                return _FakeResp(self._routes[req.full_url])

        def _wait_until(predicate, timeout_s: float = 3.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                self.app.processEvents()
                if predicate():
                    return
                time.sleep(0.01)
            self.fail("timed out waiting for async update dialog condition")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                # Menu exposes Help -> Check for Updates... and suppresses background check in offscreen/smoke-test.
                self.assertIn("app.check_updates", win._menu_actions)
                self.assertEqual(win._menu_actions["app.check_updates"].text(), "Check for Updates...")
                self.assertFalse(win._maybe_start_background_update_check(qpa_platform="offscreen"))

                win_target = updater.PlatformTarget("windows", "x64", True, "Windows x64")

                # Point staging root inside tmp BEFORE any download_and_verify call.
                orig_staging = updater.default_staging_root
                updater.default_staging_root = lambda *_a, **_kw: root / "staging"
                try:
                    # 1. SHA-256 mismatch fails closed in UpdateDialog without ever producing a VerifiedDownload.
                    bad_client = updater.UpdateClient(
                        repo="nulz-org/vq",
                        current_version="14.9.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener(
                            {
                                api_url: releases_payload,
                                sums_url: f"{bad_sha}  {asset_name}\n".encode("ascii"),
                                asset_url: asset_bytes,
                            }
                        ),
                    )
                    dlg_bad = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=bad_client,
                        parent=win,
                    )
                    try:
                        _wait_until(lambda: dlg_bad.current_result is not None and not dlg_bad._checking)
                        self.assertTrue(dlg_bad.current_result.update_available)
                        self.assertIn("15.0.0", dlg_bad.status_label.text())
                        self.assertEqual(dlg_bad.action_btn.text(), "Download && Update")
                        self.assertNotIn("installed:", dlg_bad.status_label.text().lower())
                        self.assertNotIn("30 min", dlg_bad.auto_check_box.text().lower())
                        self.assertTrue(dlg_bad.asset_label.isHidden())
                        self.assertFalse(dlg_bad.notes_browser.isHidden())
                        notes_text = dlg_bad.notes_browser.toPlainText()
                        self.assertIn("Verified auto-update", notes_text)
                        self.assertNotIn("Build from commit", notes_text)
                        self.assertNotIn("Artifacts", notes_text)
                        self.assertNotIn("SHA256SUMS", notes_text)
                        self.assertNotIn("7b62e358f", notes_text)
                        # Notes browser must block local file:// resource loading.
                        from PySide6.QtCore import QUrl
                        from PySide6.QtGui import QTextDocument

                        self.assertIsNone(
                            dlg_bad.notes_browser.loadResource(
                                int(QTextDocument.ResourceType.ImageResource),
                                QUrl("file:///etc/hosts"),
                            )
                        )
                        dlg_bad.start_download()
                        _wait_until(lambda: not dlg_bad._downloading and "failed" in dlg_bad.progress_detail.text().lower())
                        self.assertIsNone(dlg_bad.verified_download)
                    finally:
                        dlg_bad.reject()
                        dlg_bad.deleteLater()

                    # 2. Valid download + safety blocker + close-guard cancel BEFORE spawning installer.
                    safety_box = [updater.InstallSafetyState(recording=True)]
                    confirm_box = [False]
                    installed_calls: list[updater.VerifiedDownload] = []
                    quit_calls: list[bool] = []
                    saved_prefs: list[tuple[bool, str, str]] = []
                    good_client = updater.UpdateClient(
                        repo="nulz-org/vq",
                        current_version="14.9.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener(
                            {
                                api_url: releases_payload,
                                sums_url: f"{good_sha}  {asset_name}\n".encode("ascii"),
                                asset_url: asset_bytes,
                            }
                        ),
                    )
                    dlg_ok = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=good_client,
                        safety_provider=lambda: safety_box[0],
                        on_save_preferences=lambda a, c, s: (
                            saved_prefs.append((a, c, s)),
                            win._save_update_preferences(a, c, s),
                        ),
                        on_confirm_quit=lambda: confirm_box[0],
                        on_install_verified=lambda dl, _st: (
                            installed_calls.append(dl),
                            updater.LaunchInstallResult(should_quit=True, message="Launched"),
                        )[1],
                        on_request_quit=lambda: quit_calls.append(True),
                        parent=win,
                    )
                    try:
                        _wait_until(lambda: dlg_ok.current_result is not None and not dlg_ok._checking)
                        # Background discovery updates menu label cleanly, and rejects stale/wrong-channel/suppressed results.
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIn("15.0.0", win._menu_actions["app.check_updates"].text())
                        # Guard: active UpdateDialog suppresses background notification overwrite.
                        prev_avail = win._available_update
                        win._active_update_dialog = dlg_ok
                        try:
                            win._available_update = None
                            win._on_background_update_found(dlg_ok.current_result)
                            self.assertIsNone(win._available_update)
                        finally:
                            win._active_update_dialog = None
                            win._available_update = prev_avail
                        # Guard: wrong channel, auto_check=False, skipped version all rejected.
                        win.controller.store_settings(update_channel="prerelease")
                        win._available_update = None
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNone(win._available_update)
                        win.controller.store_settings(update_channel="stable", auto_check_updates=False)
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNone(win._available_update)
                        win.controller.store_settings(auto_check_updates=True, skipped_version="15.0.0")
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNone(win._available_update)
                        win.controller.store_settings(skipped_version="")
                        win._on_background_update_found(dlg_ok.current_result)
                        self.assertIsNotNone(win._available_update)

                        # Untrusted status/asset/safety/progress labels force PlainText (no AutoText HTML).
                        for lbl in (
                            dlg_ok.status_label,
                            dlg_ok.safety_banner,
                            dlg_ok.asset_label,
                            dlg_ok.progress_detail,
                        ):
                            self.assertEqual(lbl.textFormat(), Qt.TextFormat.PlainText)

                        # Release-notes anchor filter blocks file://, http://, javascript:, and foreign hosts.
                        from PySide6.QtGui import QDesktopServices

                        opened_urls: list[str] = []
                        orig_open_url = QDesktopServices.openUrl
                        QDesktopServices.openUrl = staticmethod(lambda u: (opened_urls.append(u.toString()), True)[1])
                        try:
                            for bad_link in (
                                "file:///etc/hosts",
                                "javascript:alert(1)",
                                "http://github.com/nulz-org/vq",
                                "https://evil.example/payload",
                            ):
                                dlg_ok._on_anchor_clicked(QUrl(bad_link))
                            self.assertEqual(opened_urls, [])
                            dlg_ok._on_anchor_clicked(QUrl("https://github.com/nulz-org/vq/releases/tag/v15.0.0"))
                            self.assertEqual(opened_urls, ["https://github.com/nulz-org/vq/releases/tag/v15.0.0"])
                        finally:
                            QDesktopServices.openUrl = orig_open_url

                        # Download succeeds and verifies SHA-256, but install is blocked while recording.
                        self.assertEqual(dlg_ok.action_btn.text(), "Download && Update")
                        dlg_ok.start_download()
                        _wait_until(lambda: dlg_ok.verified_download is not None and not dlg_ok._downloading)
                        self.assertNotIn("SHA-256", dlg_ok.progress_detail.text())
                        self.assertIn("Ready to install v15.0.0", dlg_ok.progress_detail.text())
                        self.assertEqual(dlg_ok.action_btn.text(), "Install && Restart")
                        self.assertFalse(dlg_ok.safety_banner.isHidden())
                        self.assertFalse(dlg_ok.action_btn.isEnabled())
                        self.assertEqual(installed_calls, [])
                        dlg_ok._launch_verified_download()
                        self.assertEqual(installed_calls, [])

                        # Stopping recording unblocks Install & Restart, but cancelled close-guard aborts BEFORE spawn.
                        safety_box[0] = updater.InstallSafetyState()
                        dlg_ok._sync_ui_state()
                        self.assertTrue(dlg_ok.safety_banner.isHidden())
                        self.assertTrue(dlg_ok.action_btn.isEnabled())
                        dlg_ok._launch_verified_download()
                        self.assertEqual(installed_calls, [])
                        self.assertEqual(quit_calls, [])
                        self.assertIn("cancelled", dlg_ok.progress_detail.text().lower())
                        self.assertTrue(dlg_ok.progress_bar.isHidden())

                        # Approving close-guard proceeds to install and requests quit.
                        confirm_box[0] = True
                        dlg_ok._launch_verified_download()
                        self.assertEqual(len(installed_calls), 1)
                        self.assertEqual(quit_calls, [True])
                    finally:
                        dlg_ok.deleteLater()

                    # 2a. One-click "Download & Update" with no safety blockers auto-launches install immediately.
                    auto_installed: list[updater.VerifiedDownload] = []
                    auto_quits: list[bool] = []
                    dlg_auto = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=good_client,
                        safety_provider=lambda: updater.InstallSafetyState(),
                        on_confirm_quit=lambda: True,
                        on_install_verified=lambda dl, _st: (
                            auto_installed.append(dl),
                            updater.LaunchInstallResult(should_quit=True, message="Launched"),
                        )[1],
                        on_request_quit=lambda: auto_quits.append(True),
                        parent=win,
                    )
                    try:
                        _wait_until(lambda: dlg_auto.current_result is not None and not dlg_auto._checking)
                        self.assertEqual(dlg_auto.action_btn.text(), "Download && Update")
                        self.assertTrue(dlg_auto.action_btn.isEnabled())
                        dlg_auto.action_btn.click()
                        _wait_until(lambda: bool(auto_installed) and dlg_auto.quit_requested)
                        self.assertEqual(len(auto_installed), 1)
                        self.assertEqual(auto_quits, [True])
                    finally:
                        dlg_auto.deleteLater()

                    # 2b. Up-to-date state hides changelog, asset summary, and release-page clutter.
                    up_to_date_client = updater.UpdateClient(
                        repo="nulz-org/vq",
                        current_version="15.0.0",
                        platform_target=win_target,
                        is_packaged=True,
                        opener_factory=lambda _fn: _FakeOpener({api_url: releases_payload}),
                    )
                    dlg_cur = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=up_to_date_client,
                        parent=win,
                    )
                    try:
                        _wait_until(lambda: dlg_cur.current_result is not None and not dlg_cur._checking)
                        self.assertFalse(dlg_cur.current_result.update_available)
                        self.assertTrue(dlg_cur.notes_browser.isHidden())
                        self.assertEqual(dlg_cur.notes_browser.toPlainText(), "")
                        self.assertTrue(dlg_cur.asset_label.isHidden())
                        self.assertTrue(dlg_cur.open_page_btn.isHidden())
                        self.assertIn("up to date", dlg_cur.status_label.text().lower())
                    finally:
                        dlg_cur.reject()
                        dlg_cur.deleteLater()

                    # 3. Channel switching clears stale result; Skip Version persists and clears menu badge.
                    dlg_pref = UpdateDialog(
                        auto_check_updates=True,
                        update_channel="stable",
                        skipped_version="",
                        auto_start_check=True,
                        client=good_client,
                        on_save_preferences=win._save_update_preferences,
                        parent=win,
                    )
                    try:
                        _wait_until(lambda: dlg_pref.current_result is not None and not dlg_pref._checking)
                        pre_idx = dlg_pref.channel_combo.findData("prerelease")
                        dlg_pref.channel_combo.setCurrentIndex(pre_idx)
                        _wait_until(
                            lambda: dlg_pref.current_result is not None
                            and dlg_pref.current_result.latest is not None
                            and dlg_pref.current_result.latest.version == "15.1.0-rc.1"
                            and not dlg_pref._checking
                        )
                        dlg_pref._on_skip_version()
                        self.assertEqual(win.controller.settings.update_channel, "prerelease")
                        self.assertEqual(win.controller.settings.skipped_version, "15.1.0-rc.1")
                        self.assertIsNone(win._available_update)
                        self.assertEqual(win._menu_actions["app.check_updates"].text(), "Check for Updates...")
                    finally:
                        dlg_pref.deleteLater()

                    # 4. Download cancellation race (cancel vs normal return / cancel vs exception) never deadlocks,
                    #    and PreparedUpdate.cleanup() always runs on cancel or exception in on_confirm_quit.
                    for mode in ("race_finish", "race_error"):
                        with self.subTest(cancel_race=mode):
                            entered = threading.Event()
                            proceed = threading.Event()

                            class _RaceClient(updater.UpdateClient):
                                def download_and_verify(self_c, release, **kwargs):
                                    entered.set()
                                    proceed.wait(timeout=2.0)
                                    if mode == "race_error":
                                        raise updater.NetworkUpdateError("simulated late network error")
                                    return updater.VerifiedDownload(
                                        release=release,
                                        asset=release.platform_asset,
                                        path=Path(tmp) / asset_name,
                                        sha256=good_sha,
                                        size=len(asset_bytes),
                                    )

                            race_client = _RaceClient(
                                repo="nulz-org/vq",
                                current_version="14.9.0",
                                platform_target=win_target,
                                is_packaged=True,
                                opener_factory=lambda _fn: _FakeOpener({api_url: releases_payload}),
                            )
                            dlg_race = UpdateDialog(
                                auto_check_updates=True,
                                update_channel="stable",
                                skipped_version="",
                                initial_result=dlg_ok.current_result,
                                auto_start_check=False,
                                client=race_client,
                                parent=win,
                            )
                            try:
                                dlg_race.start_download()
                                self.assertTrue(entered.wait(timeout=2.0))
                                # Escape / reject during download cancels instead of closing, then releases lock.
                                dlg_race.reject()
                                self.assertTrue(dlg_race._downloading)
                                proceed.set()
                                _wait_until(lambda: not dlg_race._downloading)
                                self.assertIn("cancelled", dlg_race.progress_detail.text().lower())
                                self.assertIsNone(dlg_race.verified_download)
                                # Now dialog closes cleanly without deadlock.
                                dlg_race.reject()
                            finally:
                                dlg_race.deleteLater()

                    # PreparedUpdate.cleanup() removes staged dir when on_confirm_quit cancels OR raises.
                    from unittest import mock

                    for quit_behavior in ("cancel", "raise"):
                        with self.subTest(prepared_cleanup=quit_behavior):
                            stage_dir = Path(tmp) / f"staged-{quit_behavior}"
                            stage_dir.mkdir(parents=True, exist_ok=True)
                            (stage_dir / "marker").write_text("x", encoding="utf-8")
                            fake_dl_path = Path(tmp) / asset_name
                            fake_dl_path.write_bytes(asset_bytes)
                            assert dlg_ok.current_result is not None and dlg_ok.current_result.latest is not None
                            rel_obj = dlg_ok.current_result.latest
                            assert rel_obj.platform_asset is not None
                            fake_verified = updater.VerifiedDownload(
                                release=rel_obj,
                                asset=rel_obj.platform_asset,
                                path=fake_dl_path,
                                sha256=good_sha,
                                size=len(asset_bytes),
                            )
                            fake_prepared = updater.PreparedUpdate(
                                download=fake_verified,
                                command=("true",),
                                should_quit=True,
                                message="Staged",
                                spawn_kwargs={},
                                cleanup_dir=stage_dir,
                            )

                            def _confirm() -> bool:
                                if quit_behavior == "raise":
                                    raise RuntimeError("boom in confirm")
                                return False

                            dlg_clean = UpdateDialog(
                                auto_check_updates=True,
                                update_channel="stable",
                                skipped_version="",
                                initial_result=dlg_ok.current_result,
                                auto_start_check=False,
                                client=good_client,
                                on_confirm_quit=_confirm,
                                parent=win,
                            )
                            try:
                                # Initial sizing with changelog must not inherit Qt's default 640x480 pre-show geometry.
                                self.assertLess(dlg_clean.height(), 480)
                                self.assertLess(dlg_clean.width(), 640)
                                dlg_clean._verified_download = fake_verified
                                with mock.patch(
                                    "tools.can_dashboard.qt_ui.dialogs.update_dialog.prepare_verified_update",
                                    return_value=fake_prepared,
                                ):
                                    if quit_behavior == "raise":
                                        with self.assertRaises(RuntimeError):
                                            dlg_clean._launch_verified_download()
                                    else:
                                        dlg_clean._launch_verified_download()
                                self.assertFalse(stage_dir.exists())
                            finally:
                                dlg_clean.deleteLater()

                    # 5. confirm_close_for_update() defers workspace discard and never leaks _update_quit_approved;
                    #    _apply_pending_workspace_discard() reverts workspace cleanly even before _quit_for_update().
                    win._saved_workspace = win._workspace
                    with (
                        mock.patch.object(win, "is_workspace_dirty", return_value=True),
                        mock.patch.object(win, "confirm_unsaved_workspace_changes", return_value=True) as mock_ws,
                    ):
                        self.assertTrue(win.confirm_close_for_update())
                        mock_ws.assert_called_once()
                        self.assertFalse(mock_ws.call_args.kwargs.get("discard_reverts_workspace", True))
                        self.assertFalse(win._update_quit_approved)
                        self.assertTrue(win._pending_discard_workspace)
                    win._apply_pending_workspace_discard()
                    self.assertFalse(win._pending_discard_workspace)

                    # 6. Real install_safety_state() gates pending recording I/O, active BusRecording (TRC),
                    #    and active protocol sessions, while unblocking once TRC finishes and NOT false-blocking on replay_loading.
                    from tools.can_dashboard.inbox import Origin
                    from tools.can_dashboard.replay import ReplayProgress

                    self.assertEqual(updater.check_install_safety(win.install_safety_state()), ())
                    win.controller._pending_resources.add(Origin("mlg", 99, 1))
                    self.assertTrue(win.install_safety_state().recording)
                    win.controller._pending_resources.discard(Origin("mlg", 99, 1))

                    # Full BusRecording (record_trc) lifecycle: writer stays non-None after stop(), must NOT block forever.
                    trc_path = Path(tmp) / "test-session.trc"
                    win.controller.bus_recording.start(trc_path, 1_700_000_000.0, 0.0)
                    self.assertTrue(win.install_safety_state().recording)
                    win.controller.bus_recording.stop()
                    assert win.controller.bus_recording.writer is not None
                    self.assertTrue(win.controller.bus_recording.writer.done.wait(timeout=3.0))
                    self.assertIsNotNone(win.controller.bus_recording.writer)
                    self.assertFalse(win.install_safety_state().recording)

                    win.controller.replay_loading = ReplayProgress(
                        filename="test.mlg",
                        stage="reading",
                        fraction=0.5,
                        detail="Loading...",
                        started_at=0.0,
                    )
                    self.assertFalse(win.install_safety_state().live_connected)
                    win.controller.replay_loading = None

                    win.controller._protocol_sessions["uds"] = object()
                    self.assertTrue(win.install_safety_state().live_connected)
                    win.controller._protocol_sessions.pop("uds", None)
                finally:
                    updater.default_staging_root = orig_staging

                # 7. SettingsDialog exposes update preferences and Clear Skipped action.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    can_id=0x6F0,
                    ack=True,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    auto_check_updates=False,
                    update_channel="prerelease",
                    skipped_version="15.1.0-rc.1",
                    parent=win,
                )
                try:
                    self.assertFalse(sdlg.auto_update_check.isChecked())
                    self.assertNotIn("30 min", sdlg.auto_update_check.text().lower())
                    self.assertEqual(sdlg.update_channel_combo.currentData(), "prerelease")
                    self.assertFalse(sdlg._skipped_row.isHidden())
                    sdlg._clear_skipped_version()
                    self.assertTrue(sdlg._skipped_row.isHidden())
                    sdlg.auto_update_check.setChecked(True)
                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertTrue(sdlg.result_value.auto_check_updates)
                    self.assertEqual(sdlg.result_value.update_channel, "prerelease")
                    self.assertEqual(sdlg.result_value.skipped_version, "")
                finally:
                    sdlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_menubar_tabs_persistent_update_toast_and_new_tab_button_layout(self) -> None:
        from PySide6.QtGui import QAction
        from PySide6.QtWidgets import QFrame, QMenu, QPushButton, QToolButton

        from tools.can_dashboard import updater
        from tools.can_dashboard.qt_ui.shell import (
            PERIODIC_UPDATE_CHECK_INTERVAL_MS,
            UPDATE_TOAST_KEY,
        )
        from tools.can_dashboard.workspace import TabSpec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                # 1. Compact L0 menubar: File, ECU, View, Tools (+ Help only off macOS); no RomRaider Live Feed.
                top_titles = [
                    act.text().replace("&", "")
                    for act in win.menuBar().actions()
                    if act.menu() is not None
                ]
                expected_core = ["File", "ECU", "View", "Tools"]
                if sys.platform != "darwin":
                    expected_core.append("Help")
                self.assertEqual(top_titles, expected_core)
                self.assertNotIn("tools.feed", win._menu_actions)
                if sys.platform == "darwin":
                    self.assertEqual(
                        win._menu_actions["app.check_updates"].menuRole(),
                        QAction.MenuRole.ApplicationSpecificRole,
                    )
                    self.assertNotIn("Help", top_titles)
                else:
                    self.assertEqual(
                        win._menu_actions["app.check_updates"].menuRole(),
                        QAction.MenuRole.NoRole,
                    )

                # Nested MenuContribution (e.g. AI Agent) mounts inside Tools instead of top-level bar,
                # and rebuilding the menubar does not leak QMenu / QAction instances.
                win.register_menu_contribution(
                    MenuContribution(
                        menu_id="agent",
                        title="AI Agent",
                        parent_menu="tools",
                        items=(MenuItemSpec(item_id="agent.test", label="Test Agent Item"),),
                    )
                )
                top_titles_after = [
                    act.text().replace("&", "")
                    for act in win.menuBar().actions()
                    if act.menu() is not None
                ]
                self.assertEqual(top_titles_after, expected_core)
                self.assertIn("agent.test", win._menu_actions)
                self.app.processEvents()
                menus_before = len(win.menuBar().findChildren(QMenu))
                actions_before = len(win.findChildren(QAction))
                upd_action_before = win._menu_actions["app.check_updates"]
                win.rebuild_menubar()
                win.rebuild_menubar()
                self.app.processEvents()
                self.assertEqual(len(win.menuBar().findChildren(QMenu)), menus_before)
                self.assertEqual(len(win.findChildren(QAction)), actions_before)
                if sys.platform == "darwin":
                    # macOS QCocoaMenuBar duplicates ApplicationSpecificRole items if recreated.
                    self.assertIs(win._menu_actions["app.check_updates"], upd_action_before)

                # 2. SettingsDialog splits into 4 sidebar sections, wraps validation errors, and switches to Connection.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    can_id=0x6F0,
                    ack=True,
                    demo=False,
                    autostart=False,
                    record_trc=False,
                    parent=win,
                )
                try:
                    sec_labels = [sdlg.nav_list.item(i).text() for i in range(sdlg.nav_list.count())]
                    self.assertEqual(sec_labels, ["Appearance", "Connection", "Recording", "Updates"])
                    self.assertTrue(sdlg.error_label.wordWrap())
                    sdlg.select_section(0)
                    sdlg.bitrate_combo.setCurrentText("not-a-bitrate")
                    sdlg._on_apply()
                    self.assertEqual(sdlg.pages_stack.currentIndex(), 1)
                    self.assertEqual(sdlg.nav_list.currentRow(), 1)
                    self.assertFalse(sdlg.error_label.isHidden())
                finally:
                    sdlg.deleteLater()

                # 3. Periodic 30-min update timer + persistent manual-dismiss update toast without re-nagging,
                #    stacking transient toasts cleanly without vertical overlap, and preserving toast when
                #    Update is clicked while a modal dialog is active.
                self.assertEqual(PERIODIC_UPDATE_CHECK_INTERVAL_MS, 30 * 60 * 1000)
                self.assertEqual(win._periodic_update_timer.interval(), PERIODIC_UPDATE_CHECK_INTERVAL_MS)
                self.assertFalse(win._periodic_update_timer.isSingleShot())

                pkg_asset = updater.ReleaseAsset(
                    name="vq-can-telemetry-v15.2.0-macos-arm64.zip",
                    download_url="https://github.com/nulz-org/vq/releases/download/v15.2.0/vq-can-telemetry-v15.2.0-macos-arm64.zip",
                    size=1024,
                    content_type="application/zip",
                )
                sums_asset = updater.ReleaseAsset(
                    name="SHA256SUMS.txt",
                    download_url="https://github.com/nulz-org/vq/releases/download/v15.2.0/SHA256SUMS.txt",
                    size=128,
                    content_type="text/plain",
                )
                rel = updater.ReleaseInfo(
                    tag_name="v15.2.0",
                    name="v15.2.0",
                    version="15.2.0",
                    semver=updater.parse_semver("15.2.0"),
                    prerelease=False,
                    published_at="2026-12-15T00:00:00Z",
                    html_url="https://github.com/nulz-org/vq/releases/tag/v15.2.0",
                    body="",
                    platform_asset=pkg_asset,
                    checksums_asset=sums_asset,
                )
                res = updater.UpdateCheckResult(
                    current_version="14.10.1",
                    channel="stable",
                    repo="nulz-org/vq",
                    platform_target=updater.PlatformTarget("macos", "arm64", True, "macOS arm64"),
                    is_packaged=True,
                    latest=rel,
                    update_available=True,
                    skipped=False,
                )
                win.resize(1200, 700)
                win.show()
                self.app.processEvents()
                win._on_background_update_found(res)
                self.assertTrue(win.toasts.has_toast(UPDATE_TOAST_KEY))
                close_btns = win.toasts.findChildren(QToolButton, "ToastCloseBtn")
                self.assertEqual(len(close_btns), 1)
                action_btns = win.toasts.findChildren(QPushButton, "ToastActionBtn")
                self.assertEqual(len(action_btns), 1)
                self.assertEqual(action_btns[0].text(), "Update")

                # Stacking transient toasts on top of the persistent toast must never overlap vertically.
                win.toasts.push("Saved session", duration_ms=10_000)
                win.toasts.push("Marker added", duration_ms=10_000)
                self.app.processEvents()
                toast_frames = [
                    f for f in win.toasts.findChildren(QFrame, "ToastItem") if f.isVisible()
                ]
                self.assertEqual(len(toast_frames), 3)
                ys = sorted((f.geometry().top(), f.geometry().bottom()) for f in toast_frames)
                self.assertLess(ys[0][1], ys[1][0])
                self.assertLess(ys[1][1], ys[2][0])
                self.assertGreaterEqual(win.toasts.height(), ys[-1][1] + 1)

                # Clicking Update while a modal widget is active must keep the persistent toast intact.
                from PySide6.QtWidgets import QDialog as _QDialog

                blocker_modal = _QDialog(win)
                blocker_modal.setModal(True)
                blocker_modal.show()
                self.app.processEvents()
                try:
                    action_btns[0].click()
                    self.app.processEvents()
                    self.assertTrue(win.toasts.has_toast(UPDATE_TOAST_KEY))
                    self.assertIsNone(win._active_update_dialog)
                finally:
                    blocker_modal.close()
                    blocker_modal.deleteLater()
                    self.app.processEvents()

                # Scaling to 1.5x keeps ToastActionBtn and ToastCloseBtn inside ToastItem bounds.
                win.apply_theme_name("dark", ui_scale=1.5, force=True)
                self.app.processEvents()
                upd_frame = next(
                    f
                    for f in win.toasts.findChildren(QFrame, "ToastItem")
                    if f.property("toast_key") == UPDATE_TOAST_KEY
                )
                for child_btn in (
                    upd_frame.findChild(QPushButton, "ToastActionBtn"),
                    upd_frame.findChild(QToolButton, "ToastCloseBtn"),
                ):
                    assert child_btn is not None
                    self.assertLessEqual(child_btn.geometry().bottom(), upd_frame.height())
                win.apply_theme_name("dark", ui_scale=1.0, force=True)
                self.app.processEvents()

                # Manual dismiss via close button clears toast; repeated check for same version does not re-pop.
                close_btns[0].click()
                self.app.processEvents()
                self.assertFalse(win.toasts.has_toast(UPDATE_TOAST_KEY))
                win._on_background_update_found(res)
                self.assertFalse(win.toasts.has_toast(UPDATE_TOAST_KEY))

                # 4. Native QTabBar keeps '+' immediately adjacent to last tab, enables overflow scroll
                #    buttons and native drag-reorder, and stays clear of right-hand tool buttons.
                win.tab_bar.set_tabs(
                    (
                        TabSpec(id="t1", name="Primary"),
                        TabSpec(id="t2", name="Extended"),
                    ),
                    "t1",
                )
                self.app.processEvents()
                self.assertTrue(win.tab_bar.qtabbar.isMovable())
                self.assertTrue(win.tab_bar.qtabbar.usesScrollButtons())
                self.assertEqual(win.tab_bar.new_tab_btn.width(), 24)
                self.assertEqual(win.tab_bar.new_tab_btn.height(), 24)
                tab_span = win.tab_bar.tab_rect_in_bar("t2")
                self.assertIsNotNone(tab_span)
                assert tab_span is not None
                last_tab_right = tab_span[1]
                new_tab_left = win.tab_bar.new_tab_btn.geometry().left()
                bar_right = win.tab_bar.width()
                self.assertLessEqual(abs(new_tab_left - last_tab_right), 24)
                self.assertLess(new_tab_left + 100, bar_right)

                # Overflow case: many tabs keep '+' visible inside the tab bar.
                many_tabs = tuple(TabSpec(id=f"mt-{i}", name=f"Analysis Tab {i}") for i in range(18))
                win.tab_bar.set_tabs(many_tabs, "mt-0")
                self.app.processEvents()
                self.assertEqual(win.tab_bar.qtabbar.count(), 18)
                self.assertLessEqual(win.tab_bar.new_tab_btn.geometry().right(), win.tab_bar.width())

                # Native tabMoved emits tab_reordered with the moved tab id and destination index.
                reordered: list[tuple[str, int]] = []
                win.tab_bar.tab_reordered.connect(lambda tid, idx: reordered.append((tid, idx)))
                win.tab_bar.qtabbar.moveTab(0, 2)
                self.app.processEvents()
                self.assertEqual(reordered, [("mt-0", 2)])

                # 5. PluginHost UI registries mount status pills, toolbar buttons, menus, and settings sections.
                from PySide6.QtWidgets import QLabel as _QLabel
                from PySide6.QtWidgets import QPushButton as _QPushButton

                from tools.can_dashboard.extensions import (
                    DockSpec,
                    SettingsSectionSpec,
                    StatusPillSpec,
                    ToolBarItemSpec,
                    WidgetTypeSpec,
                )
                from tools.can_dashboard.plugins import (
                    PluginContext,
                    PluginManifest,
                    UiPluginContext,
                )
                from tools.can_dashboard.qt_ui.card_base import PlaceholderWidgetCard

                self.assertIs(win.widget_registry, win.plugin_host.widgets)
                self.assertIs(win.dock_registry, win.plugin_host.docks)
                self.assertIs(win.menu_registry, win.plugin_host.menus)

                applied_sections: list[str] = []
                reject_apply = [True]

                def _validate_section(_widget) -> None:
                    if reject_apply[0]:
                        raise ValueError("Invalid plugin option")

                def _on_section_apply(_widget) -> None:
                    applied_sections.append("applied")

                class _QtDemoPlugin:
                    manifest = PluginManifest(
                        plugin_id="test.qt_ui_ext",
                        name="Qt UI Ext",
                        version="1.0.0",
                    )

                    def register_core(self, ctx: PluginContext) -> None:
                        del ctx

                    def register_ui(self, ctx: UiPluginContext) -> None:
                        ctx.register_widget(
                            WidgetTypeSpec(
                                type_id="test.plugin_card",
                                label="Plugin Card",
                                category="custom",
                                factory=lambda spec, parent=None: PlaceholderWidgetCard(spec, parent),
                            )
                        )
                        ctx.register_dock(
                            DockSpec(
                                dock_id="test.plugin_dock",
                                title="Plugin Dock",
                                side="right",
                                factory=lambda parent: _QLabel("Dock body", parent),
                            )
                        )
                        ctx.register_status_pill(
                            StatusPillSpec(
                                pill_id="test.pill",
                                label="TEST: OK",
                                factory=lambda parent: _QPushButton("TEST: OK", parent),
                            )
                        )
                        ctx.register_toolbar_item(
                            ToolBarItemSpec(
                                item_id="test.tool",
                                label="EXT",
                                location="tabbar",
                                factory=lambda parent: _QPushButton("EXT", parent),
                            )
                        )
                        ctx.register_settings_section(
                            SettingsSectionSpec(
                                section_id="test.section",
                                title="Plugin Ext",
                                factory=lambda parent: _QLabel("Plugin settings", parent),
                                on_apply=_on_section_apply,
                            )
                        )
                        ctx.register_settings_section(
                            SettingsSectionSpec(
                                section_id="test.section_b",
                                title="Plugin Ext B",
                                order=110,
                                factory=lambda parent: _QLabel("Plugin settings B", parent),
                                validate=_validate_section,
                            )
                        )
                        ctx.register_menu(
                            MenuContribution(
                                menu_id="tools",
                                title="Tools",
                                items=(MenuItemSpec(item_id="test.menu_item", label="Plugin Action"),),
                            )
                        )

                win.plugin_host.register_builtin(_QtDemoPlugin())
                win.plugin_host.load_core(include_entry_points=False)
                self.assertEqual(
                    [r for r in win.plugin_host.statuses() if r.state == "failed"], []
                )
                win.plugin_host.load_ui(win)
                # Second load_ui() must be idempotent without marking plugin failed.
                win.plugin_host.load_ui(win)
                rec = win.plugin_host.status("test.qt_ui_ext")
                assert rec is not None
                self.assertTrue(rec.ui_loaded)
                self.assertEqual(rec.ui_error, "")

                win.mount_plugin_ui_contributions()
                self.app.processEvents()
                self.assertIn("test.pill", win._mounted_plugin_pills)
                self.assertIn("test.tool", win._mounted_plugin_toolbar_items)
                self.assertTrue(win.factory_registry.has("test.plugin_card"))
                self.assertIsNotNone(win.dock_host.dock_widget("test.plugin_dock"))
                self.assertIn("test.menu_item", win._menu_actions)
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="",
                    can_id=0x6F0,
                    ack=False,
                    demo=True,
                    autostart=False,
                    record_trc=False,
                    plugin_sections=win.settings_section_registry.all(),
                    parent=win,
                )
                try:
                    self.assertIn("test.section", sdlg.plugin_section_widgets)
                    sdlg._on_apply()
                    self.assertIsNone(sdlg.result_value)
                    # Section B failed validation before Section A's on_apply ran.
                    self.assertEqual(applied_sections, [])
                    self.assertIn("Invalid plugin option", sdlg.error_label.text())
                    reject_apply[0] = False
                    sdlg._on_apply()
                    self.assertIsNotNone(sdlg.result_value)
                    self.assertEqual(applied_sections, ["applied"])
                finally:
                    sdlg.deleteLater()
                win.plugin_host.unload_plugin("test.qt_ui_ext")
                win.mount_plugin_ui_contributions()
                self.app.processEvents()
                self.assertNotIn("test.pill", win._mounted_plugin_pills)
                self.assertNotIn("test.tool", win._mounted_plugin_toolbar_items)
                self.assertFalse(win.factory_registry.has("test.plugin_card"))
                self.assertIsNone(win.dock_host.dock_widget("test.plugin_dock"))
                self.assertNotIn("test.menu_item", win._menu_actions)

                # 6. VQ HR reference plugin parity: Stream/Watch toolbar, VQ HR settings section,
                #    status bar & Protocol Info contributors, and Dynamic Watch menu live in vq_hr;
                #    unloading vq_hr cleanly unmounts them and removes listeners without leaks.
                self.assertIsNone(win.map_badge)
                self.assertIsNotNone(win.page_switch_btn)
                self.assertIsNotNone(win.stream_btn)
                self.assertIn("ch.dynpage", win._menu_actions)
                self.assertFalse(win.channel_dock.dyn_page_btn.isHidden())
                self.assertTrue(
                    any(s.section_id == "vq_hr.telemetry" for s in win.settings_section_registry.all())
                )
                top_titles = [
                    act.text().replace("&", "") for act in win.menuBar().actions() if act.menu() is not None
                ]
                self.assertEqual(top_titles.count("Tools"), 1)
                chrome_before = len(win._chrome_sync_listeners)
                theme_before = len(win._theme_listeners)
                menu_state_before = len(win._menu_state_listeners)
                status_before = len(win._status_bar_contributors)
                proto_before = len(win._protocol_info_contributors)
                win.plugin_host.unload_plugin("vq_hr")
                win.mount_plugin_ui_contributions()
                self.app.processEvents()
                self.assertIsNone(win.map_badge)
                self.assertIsNone(win.page_switch_btn)
                self.assertIsNone(win.stream_btn)
                self.assertNotIn("ch.dynpage", win._menu_actions)
                self.assertTrue(win.channel_dock.dyn_page_btn.isHidden())
                self.assertFalse(
                    any(s.section_id == "vq_hr.telemetry" for s in win.settings_section_registry.all())
                )
                self.assertEqual(len(win._chrome_sync_listeners), chrome_before - 1)
                self.assertEqual(len(win._theme_listeners), theme_before - 1)
                self.assertEqual(len(win._menu_state_listeners), menu_state_before - 1)
                self.assertEqual(len(win._status_bar_contributors), status_before - 1)
                self.assertEqual(len(win._protocol_info_contributors), proto_before - 1)
                win.apply_theme_name("day")
                win._paint_tick()
                self.app.processEvents()

                # Inline File menu contribution must not duplicate across rebuilds on persistent File menu.
                win.menu_registry.register(
                    MenuContribution(
                        menu_id="file",
                        title="File",
                        items=(MenuItemSpec(item_id="test.file_inline", label="Inline File Action"),),
                    )
                )
                win._build_menubar()
                win._build_menubar()
                file_actions = [
                    a for a in win.menuBar().actions()[0].menu().actions()
                    if a.text() == "Inline File Action"
                ]
                self.assertEqual(len(file_actions), 1)
                win.menu_registry.unregister_item("file", "test.file_inline")
                win._build_menubar()
                file_actions_after = [
                    a for a in win.menuBar().actions()[0].menu().actions()
                    if a.text() == "Inline File Action"
                ]
                self.assertEqual(len(file_actions_after), 0)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

            # 7. Zero-plugin neutral workbench boot with vq_hr disabled via LaunchDashboard,
            #    including ProtocolInfoDialog rendering and ignored --vq-data-pack when vq_hr is disabled.
            from dataclasses import replace as _dc_replace
            from tools.can_dashboard.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog

            neutral_plan = _dc_replace(
                _make_plan(root / "neutral_settings.json"),
                disabled_plugins=("vq_hr",),
                vq_data_pack=root / "nonexistent_pack",
            )
            neutral_win = DashboardMainWindow(neutral_plan)
            try:
                self.app.processEvents()
                vq_st = neutral_win.plugin_host.status("vq_hr")
                assert vq_st is not None
                self.assertEqual(vq_st.state, "disabled")
                self.assertFalse(neutral_win.controller.has_vq_profile)
                self.assertIsNone(neutral_win.map_badge)
                self.assertIsNone(neutral_win.page_switch_btn)
                self.assertTrue(neutral_win.channel_dock.dyn_page_btn.isHidden())
                self.assertNotIn("ch.dynpage", neutral_win._menu_actions)
                self.assertEqual(len(neutral_win.workspace.tabs), 1)
                self.assertEqual(neutral_win.workspace.tabs[0].name, "Overview")
                self.assertEqual(neutral_win.workspace.virtuals, ())
                proto_dlg = ProtocolInfoDialog(
                    neutral_win.controller,
                    channel="PCAN_USBBUS1",
                    ack=False,
                    parent=neutral_win,
                )
                try:
                    self.assertIn("Neutral", proto_dlg.table.item(0, 1).text())
                finally:
                    proto_dlg.deleteLater()
                neutral_win.toggle_demo()
                self.assertFalse(neutral_win._demo)
                neutral_win._demo = True
                neutral_win.toggle_connect()
                self.assertFalse(neutral_win._demo)
                neutral_win.toggle_record()
                self.assertIsNone(neutral_win.controller.recorder)
                neutral_win.apply_theme_name("day")
                neutral_win._paint_tick()
                self.app.processEvents()
            finally:
                neutral_win.shutdown()
                neutral_win.deleteLater()
                self.app.processEvents()

    def test_phase4e_plugin_manager_ui_persistence_and_isolation(self) -> None:
        # Phase 4E Plugin Manager UI: lists built-in & external plugins, installs starter
        # template, persists enable/disable across restart, verifies contract, and isolates
        # broken/incompatible external plugins without crashing startup.
        from tools.can_dashboard.qt_ui.dialogs.plugins_dialog import PluginManagerDialog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pm_settings = root / "pm_env" / "settings.json"
            pm_plugins_dir = pm_settings.parent / "plugins"
            pm_plugins_dir.mkdir(parents=True, exist_ok=True)
            # Place one broken plugin and one API-2.0 incompatible plugin before startup.
            broken_dir = pm_plugins_dir / "broken_ext"
            broken_dir.mkdir()
            (broken_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.broken"\nname = "Broken"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "missing_mod:create_plugin"\n',
                encoding="utf-8",
            )
            incompat_dir = pm_plugins_dir / "incompat_ext"
            incompat_dir.mkdir()
            (incompat_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.future"\nname = "Future"\nversion = "1.0.0"\n'
                'api_version = "2.0"\nentrypoint = "mod:create_plugin"\n',
                encoding="utf-8",
            )
            bad_upper_dir = pm_plugins_dir / "BadUpper"
            bad_upper_dir.mkdir()
            (bad_upper_dir / "plugin.toml").write_text("invalid toml [[[", encoding="utf-8")

            pm_win = DashboardMainWindow(_make_plan(pm_settings))
            try:
                self.app.processEvents()
                self.assertIn("tools.plugins", pm_win._menu_actions)
                self.assertIn("dbc.load_file", pm_win._menu_actions)
                self.assertEqual(pm_win.plugin_host.status("acme.broken").state, "failed")
                self.assertEqual(pm_win.plugin_host.status("acme.future").state, "incompatible")
                self.assertEqual(pm_win.plugin_host.status("dir:BadUpper").state, "failed")

                # Load a DBC file via DbcCanPlugin tap and verify unloading dbc_can clears channels.
                dbc_plugin = pm_win.plugin_host.get_plugin("dbc_can")
                dbc_plugin.protocol.add_dbc_text(
                    'BO_ 256 TEST_MSG: 8 ECU\n SG_ SigA : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                )
                dbc_plugin._attach_live_tap(pm_win)
                self.assertIn("dbc:test_msg.siga", pm_win.controller.catalog)

                dlg = PluginManagerDialog(
                    pm_win.plugin_host,
                    plugins_dir=pm_win._plugins_dir,
                    plugin_dirs=pm_win._plugin_dirs,
                    disabled_plugins=pm_win.controller.settings.disabled_plugins,
                    cli_disabled_plugins=("acme.cli_locked",),
                    on_disabled_changed=lambda ids: pm_win.controller.store_settings(
                        disabled_plugins=ids
                    ),
                    on_reload_plugins=pm_win._reload_plugins_live,
                    parent=pm_win,
                )
                try:
                    # Install starter template directory live via Plugin Manager.
                    starter_dir = Path(__file__).resolve().parents[1] / "plugins" / "starter_template"
                    ok, _msg = dlg.install_from_path(starter_dir)
                    self.assertTrue(ok)
                    self.assertEqual(pm_win.plugin_host.status("example.starter").state, "loaded")
                    self.assertIn("example.starter.pill", pm_win._mounted_plugin_pills)

                    # Verify contract on installed starter plugin.
                    report = dlg.verify_selected_plugin()
                    assert report is not None
                    self.assertTrue(report.passed)

                    # Remove uppercase broken plugin cleanly via Plugin Manager.
                    self.assertTrue(dlg.remove_plugin("dir:BadUpper"))
                    self.assertIsNone(pm_win.plugin_host.status("dir:BadUpper"))
                    self.assertFalse(bad_upper_dir.exists())

                    # CLI-disabled plugin cannot be re-enabled in UI.
                    self.assertFalse(dlg.set_plugin_enabled("acme.cli_locked", True))
                    self.assertIn("--disable-plugin", dlg.status_label.text())

                    # Installing an external plugin with a reserved built-in ID must be rejected
                    # without unloading the live built-in or wiping its loaded DBC state.
                    spoof_dbc = root / "spoof_dbc"
                    spoof_dbc.mkdir()
                    (spoof_dbc / "plugin.toml").write_text(
                        '[plugin]\nid = "dbc_can"\nname = "Spoof DBC"\nversion = "1.0.0"\n'
                        'api_version = "1.0"\nentrypoint = "p:create_plugin"\n',
                        encoding="utf-8",
                    )
                    (spoof_dbc / "p.py").write_text("x = 1\n", encoding="utf-8")
                    ok_spoof, msg_spoof = dlg.install_from_path(spoof_dbc)
                    self.assertFalse(ok_spoof)
                    self.assertIn("reserved", msg_spoof.lower())
                    self.assertIn("dbc:test_msg.siga", pm_win.controller.catalog)

                    # Failing to enable a broken plugin rolls back disabled_plugins cleanly.
                    dlg._disabled.add("acme.broken")
                    self.assertFalse(dlg.set_plugin_enabled("acme.broken", True))
                    self.assertIn("acme.broken", dlg.disabled_plugins)
                    dlg._disabled.discard("acme.broken")

                    # Disable dbc_can live: menu unmounted, DBC channels cleaned up, persisted.
                    self.assertTrue(dlg.set_plugin_enabled("dbc_can", False))
                    self.assertEqual(pm_win.plugin_host.status("dbc_can").state, "disabled")
                    self.assertNotIn("dbc.load_file", pm_win._menu_actions)
                    self.assertNotIn("dbc:test_msg.siga", pm_win.controller.catalog)
                    self.assertIn("dbc_can", pm_win.controller.settings.disabled_plugins)

                    # Persist non-empty hero before disabling vq_hr; neutral relaunch must keep hero.
                    pm_win.controller.store_settings(hero=("rpm", "coolant_temp_c"))

                    # Disabling vq_hr persists cleanly and displays restart notice.
                    self.assertTrue(dlg.set_plugin_enabled("vq_hr", False))
                    self.assertIn("Restart required", dlg.status_label.text())

                    # Core plugin cannot be disabled.
                    self.assertFalse(dlg.set_plugin_enabled("core.workbench", False))

                    # Remove installed starter plugin cleanly.
                    self.assertTrue(dlg.remove_plugin("example.starter"))
                    self.assertIsNone(pm_win.plugin_host.status("example.starter"))
                    self.assertNotIn("example.starter.pill", pm_win._mounted_plugin_pills)
                finally:
                    dlg.deleteLater()
                pm_win.controller.flush_settings(timeout=2.0)
            finally:
                pm_win.shutdown()
                pm_win.deleteLater()
                self.app.processEvents()

            # Relaunch with persisted settings: vq_hr and dbc_can stay disabled, and
            # controller.settings keeps both disabled_plugins and hero intact.
            pm_win2 = DashboardMainWindow(_make_plan(pm_settings))
            try:
                self.app.processEvents()
                self.assertEqual(pm_win2.plugin_host.status("vq_hr").state, "disabled")
                self.assertEqual(pm_win2.plugin_host.status("dbc_can").state, "disabled")
                self.assertIn("vq_hr", pm_win2.controller.settings.disabled_plugins)
                self.assertIn("dbc_can", pm_win2.controller.settings.disabled_plugins)
                self.assertEqual(pm_win2.controller.settings.hero, ("rpm", "coolant_temp_c"))
                self.assertNotIn("dbc.load_file", pm_win2._menu_actions)
                self.assertEqual(pm_win2.plugin_host.status("acme.broken").state, "failed")
                self.assertEqual(pm_win2.plugin_host.status("acme.future").state, "incompatible")
            finally:
                pm_win2.shutdown()
                pm_win2.deleteLater()
                self.app.processEvents()

            # Round-3 Qt regressions:
            # 1) Live upgrade (v1 -> v2) remounts pills, toolbar items, docks, widget cards, and
            #    menu handlers; UI-registered plugin widgets survive settings reload.
            # 2) Failed remove without on_reload_plugins restores the plugin; ui_error is surfaced.
            live_settings = root / "live_upgrade_env" / "settings.json"
            live_plugins_dir = live_settings.parent / "plugins"
            live_plugins_dir.mkdir(parents=True, exist_ok=True)
            v1_src = root / "acme_live_v1"
            v2_src = root / "acme_live_v2"
            for src_dir, ver in ((v1_src, "1.0.0"), (v2_src, "2.0.0")):
                src_dir.mkdir()
                (src_dir / "plugin.toml").write_text(
                    f'[plugin]\nid = "acme.live"\nname = "Live {ver}"\nversion = "{ver}"\n'
                    'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n'
                    'capabilities = ["status_pill", "menu", "widget"]\n',
                    encoding="utf-8",
                )
                (src_dir / "mod.py").write_text(
                    "from PySide6.QtWidgets import QLabel\n"
                    "from tools.can_dashboard.extensions import (\n"
                    "    MenuContribution, MenuItemSpec, StatusPillSpec, WidgetTypeSpec,\n"
                    ")\n"
                    "from tools.can_dashboard.plugins.api import PluginManifest\n"
                    "from tools.can_dashboard.qt_ui.card_base import WidgetCardBase\n"
                    f"VER = {ver!r}\n"
                    "class _Card(WidgetCardBase):\n"
                    "    def __init__(self, spec, parent=None):\n"
                    "        super().__init__(spec, parent)\n"
                    "        self.plugin_ver = VER\n"
                    "class _Plugin:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='acme.live', name='Live', version=VER,\n"
                    "        capabilities=('status_pill', 'menu', 'widget'),\n"
                    "    )\n"
                    "    def register_core(self, ctx): pass\n"
                    "    def register_ui(self, ctx):\n"
                    "        win = ctx.window\n"
                    "        ctx.register_status_pill(StatusPillSpec(\n"
                    "            pill_id='acme.live.pill', label='Live',\n"
                    "            factory=lambda w, v=VER: QLabel(f'v{v}', w),\n"
                    "        ))\n"
                    "        ctx.register_widget(WidgetTypeSpec(\n"
                    "            type_id='acme.live_card', label='Live Card', default_w=6, default_h=4,\n"
                    "            factory=lambda spec, parent=None: _Card(spec, parent),\n"
                    "        ))\n"
                    "        ctx.register_menu(MenuContribution(\n"
                    "            menu_id='tools', title='Tools',\n"
                    "            items=(MenuItemSpec(\n"
                    "                item_id='acme.live.ping', action_id='acme.live.ping',\n"
                    "                label=f'Ping {VER}',\n"
                    "                handler=lambda w=win, v=VER: setattr(w, '_last_live_ping', v),\n"
                    "            ),),\n"
                    "        ))\n"
                    "def create_plugin(): return _Plugin()\n",
                    encoding="utf-8",
                )

            from tools.can_dashboard import settings as dash_settings
            from tools.can_dashboard.workspace import TabSpec, WidgetSpec, Workspace

            ui_ws = Workspace(
                active_tab_id="tab-live",
                tabs=(
                    TabSpec(
                        id="tab-live",
                        name="Live Tab",
                        widgets=(
                            WidgetSpec(
                                id="w-live",
                                type="acme.live_card",
                                title="Live Card",
                                ids=("rpm",),
                                x=0,
                                y=0,
                                w=6,
                                h=4,
                            ),
                        ),
                    ),
                ),
            )
            dash_settings.save(live_settings, dash_settings.Settings(workspace=ui_ws))

            live_win = DashboardMainWindow(_make_plan(live_settings))
            try:
                self.app.processEvents()
                # Workspace with UI-only plugin widget survived load before plugin was installed!
                self.assertEqual(live_win._workspace.tabs[0].widgets[0].type, "acme.live_card")
                dlg2 = PluginManagerDialog(
                    live_win.plugin_host,
                    plugins_dir=live_win._plugins_dir,
                    plugin_dirs=live_win._plugin_dirs,
                    disabled_plugins=live_win.controller.settings.disabled_plugins,
                    on_disabled_changed=lambda ids: live_win.controller.store_settings(
                        disabled_plugins=ids
                    ),
                    on_reload_plugins=live_win._reload_plugins_live,
                    parent=live_win,
                )
                try:
                    ok1, _ = dlg2.install_from_path(v1_src)
                    self.assertTrue(ok1)
                    self.app.processEvents()
                    self.assertEqual(live_win._mounted_plugin_pills["acme.live.pill"].text(), "v1.0.0")
                    live_win._menu_actions["acme.live.ping"].trigger()
                    self.assertEqual(getattr(live_win, "_last_live_ping", None), "1.0.0")
                    card_v1 = live_win.workspace_area.canvas._cards["w-live"]
                    self.assertEqual(getattr(card_v1, "plugin_ver", None), "1.0.0")

                    # Live overwrite upgrade v1 -> v2 must remount pill, menu handler, and card.
                    ok2, _ = dlg2.install_from_path(v2_src, overwrite=True)
                    self.assertTrue(ok2)
                    self.app.processEvents()
                    self.assertEqual(live_win._mounted_plugin_pills["acme.live.pill"].text(), "v2.0.0")
                    live_win._menu_actions["acme.live.ping"].trigger()
                    self.assertEqual(getattr(live_win, "_last_live_ping", None), "2.0.0")
                    card_v2 = live_win.workspace_area.canvas._cards["w-live"]
                    self.assertEqual(getattr(card_v2, "plugin_ver", None), "2.0.0")

                    # Failed remove without on_reload_plugins restores the plugin via fallback load_core.
                    dlg_no_cb = PluginManagerDialog(
                        live_win.plugin_host,
                        plugins_dir=live_win._plugins_dir,
                        plugin_dirs=live_win._plugin_dirs,
                        parent=live_win,
                    )
                    try:
                        from unittest import mock as _mock

                        with _mock.patch(
                            "tools.can_dashboard.qt_ui.dialogs.plugins_dialog.uninstall_plugin_package",
                            side_effect=PermissionError("busy"),
                        ):
                            self.assertFalse(dlg_no_cb.remove_plugin("acme.live"))
                        self.assertEqual(live_win.plugin_host.status("acme.live").state, "loaded")
                    finally:
                        dlg_no_cb.deleteLater()
                finally:
                    dlg2.deleteLater()
            finally:
                live_win.shutdown()
                live_win.deleteLater()
                self.app.processEvents()

    def test_phase4c_flash_dialog_read_verify_compare_write_abort_and_recovery(self) -> None:
        import hashlib
        import threading
        import time
        import types
        from unittest import mock

        from tools.can_dashboard.flashing import (
            FlashPolicy,
            SimulatedFlashProvider,
        )
        from tools.can_dashboard.qt_ui.dialogs.flash_dialog import FlashDialog
        from tools.can_dashboard.rom.checksums import ChecksumDomainStatus, ChecksumReport
        from tools.can_dashboard.rom.defs import RomDefinition, RomIdDef
        from tools.can_dashboard.rom.engine import RomSession

        stock_buf = bytearray(bytes(range(256)) * 16)  # 4 KiB
        stock_buf[0x10:0x15] = b"JK08A"
        stock = bytes(stock_buf)
        tuned = bytearray(stock)
        tuned[0x400:0x420] = b"\xAB" * 0x20
        tuned_bytes = bytes(tuned)
        rom_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="JK08A",
                internal_id_address=0x10,
                internal_id_string="JK08A",
                file_size=len(stock),
            ),
            checksum_layout=None,
            tables=(),
        )
        valid_cs = lambda _img: ChecksumReport(
            layout_key="sim",
            domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 1),),
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "flash_env" / "settings.json"
            win = DashboardMainWindow(_make_plan(settings_path))
            try:
                self.app.processEvents()
                # Built-in flasher plugins + Tools -> ECU Flasher... menu action exist.
                self.assertIn("tools.flasher", win._menu_actions)
                self.assertIsNotNone(win.plugin_host.flash_providers.get("hitachi.can_native"))
                self.assertIsNotNone(win.plugin_host.flash_providers.get("nisprog.sh705x"))
                self.assertIsNotNone(win.plugin_host.flash_providers.get("j2534.uds"))

                # 1) Verify open_flash_dialog() works with an active dirty RomSession (uses .working, no crash!)
                dirty_sess = RomSession(rom_def, stock)
                dirty_sess.working[0x400] ^= 0xFF
                self.assertTrue(dirty_sess.is_dirty)
                fake_rom_plugin = types.SimpleNamespace(session=dirty_sess, pack=None)
                orig_rom_plugin = getattr(win, "rom_plugin", None)
                win.rom_plugin = fake_rom_plugin  # type: ignore[attr-defined]
                captured_dlgs: list[FlashDialog] = []

                def _fake_exec(dlg_self: FlashDialog) -> int:
                    captured_dlgs.append(dlg_self)
                    self.assertEqual(dlg_self._target_image, bytes(dirty_sess.working))
                    self.assertIn("unsaved", dlg_self.rom_status_label.text().lower())
                    return 0

                try:
                    with mock.patch.object(FlashDialog, "exec", _fake_exec):
                        win.open_flash_dialog()
                    self.assertEqual(len(captured_dlgs), 1)
                finally:
                    win.rom_plugin = orig_rom_plugin  # type: ignore[attr-defined]

                # 2) Slow-read simulator to exercise REAL threaded Abort, close-guard, and _flashing_active!
                read_started = threading.Event()
                allow_next_chunk = threading.Event()

                class _SlowAbortSim(SimulatedFlashProvider):
                    def read_rom(self, connection, *, on_progress=None):
                        total = len(self._memory)
                        out = bytearray()
                        for idx, off in enumerate(range(0, total, self.chunk_size)):
                            end = min(total, off + self.chunk_size)
                            out.extend(self._memory[off:end])
                            if on_progress is not None:
                                on_progress(end, total)
                            if idx == 0 and self.pause_on_first_chunk:
                                read_started.set()
                                allow_next_chunk.wait(timeout=3.0)
                        return bytes(out)

                sim = _SlowAbortSim(
                    stock,
                    provider_id="sim.qt",
                    ecu_id="JK08A",
                    rom_id="JK08A",
                    block_size=0x400,
                    chunk_size=0x200,
                    battery_voltage=12.6,
                    write_hardware_qualified=True,
                )
                sim.pause_on_first_chunk = False
                win.plugin_host.flash_providers.register(sim)

                bus_conflict = {"reason": ""}
                resolver = lambda data: rom_def if rom_def.match_image(data) else None
                dlg = FlashDialog(
                    win.plugin_host.flash_providers,
                    checksum_registry=win.plugin_host.checksums,
                    transport_registry=win.plugin_host.transports,
                    active_rom_bytes=tuned_bytes,
                    active_rom_definition=rom_def,
                    active_rom_label="JK08A tuned.bin",
                    rom_definition_resolver=resolver,
                    live_bus_conflict_provider=lambda: bus_conflict["reason"],
                    on_disconnect_live_bus=lambda: bus_conflict.__setitem__("reason", ""),
                    on_flashing_active_changed=win._set_flashing_active,
                    parent=win,
                )
                try:
                    dlg.set_checksum_verifier(valid_cs)
                    self.assertTrue(dlg.select_provider("sim.qt"))
                    self.assertTrue(dlg.current_policy().verify_after_write)
                    # Compact PCMflash UX: autoDefault=False on buttons, minimal modal Settings dialog.
                    self.assertFalse(dlg.write_btn.autoDefault())
                    self.assertFalse(dlg.close_btn.autoDefault())
                    self.assertTrue(dlg.settings_dialog.isHidden())
                    dlg.settings_btn.click()
                    self.assertFalse(dlg.settings_dialog.isHidden())
                    dlg.settings_dialog.close()
                    self.assertTrue(dlg.settings_dialog.isHidden())
                    self.assertIn("4 KB", dlg.check_size_badge.text())
                    self.assertIn("OK", dlg.check_checksum_badge.text())
                    self.assertTrue(dlg.read_eeprom_btn.isHidden())
                    self.assertTrue(dlg.select_provider("hitachi.can_native"))
                    self.assertFalse(dlg.read_eeprom_btn.isHidden())
                    # Self-verifying Hitachi CAN skips redundant 21-min readback after write.
                    self.assertFalse(dlg.current_policy().verify_after_write)
                    self.assertFalse(dlg.current_policy().require_confirmation_token)
                    # Without RomDefinition, Hitachi provider verifies & recalculates dual-SUM16 in memory.
                    from tools.hitachi_flasher import build_synthetic_rom

                    dlg.set_checksum_verifier(None)
                    bad_hitachi = bytearray(build_synthetic_rom(rom_size=0x100000))
                    bad_hitachi[0x8500] ^= 0x55
                    dlg.set_target_image(bytes(bad_hitachi), rom_definition=None, label="unknown_7058.bin")
                    self.assertIn("invalid", dlg.check_checksum_badge.text().lower())
                    self.assertFalse(dlg.fix_checksums_btn.isHidden())
                    ok_recalc, _cs_txt, _sha8 = dlg.recalculate_target_checksums()
                    self.assertTrue(ok_recalc)
                    self.assertIn("dual-SUM16 OK", dlg.check_checksum_badge.text())
                    self.assertTrue(dlg.fix_checksums_btn.isHidden())
                    # Restore test ROM + simulator provider.
                    dlg.set_checksum_verifier(valid_cs)
                    dlg.set_target_image(tuned_bytes, rom_definition=rom_def, label="JK08A tuned.bin")
                    self.assertTrue(dlg.select_provider("sim.qt"))
                    self.assertTrue(dlg.start_identify())
                    ident_deadline = time.monotonic() + 3.0
                    while dlg.is_operation_active and time.monotonic() < ident_deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertIn("JK08A", dlg.ecu_id_badge.text())
                    self.assertIn("12.60 V", dlg.ecu_vbat_badge.text())
                    self.assertTrue(dlg.ecu_boot_badge.isHidden())
                    dlg.clear_log_btn.click()
                    self.assertEqual(dlg.log_box.toPlainText(), "")

                    # 3) Cancel in Read ROM QFileDialog must NOT start a dump.
                    with mock.patch(
                        "tools.can_dashboard.qt_ui.dialogs.flash_dialog.QFileDialog.getSaveFileName",
                        return_value=("", ""),
                    ):
                        dlg._on_read_clicked()
                        self.app.processEvents()
                    self.assertIsNone(dlg.last_read_bytes)

                    # 4) Live bus conflict blocks real-bus provider (hitachi.can_native) and Disconnect clears it.
                    bus_conflict["reason"] = "active live CAN connection"
                    self.assertTrue(dlg.select_provider("hitachi.can_native"))
                    self.assertFalse(dlg.read_btn.isEnabled())
                    self.assertFalse(dlg.run_read().ok)
                    dlg.disconnect_bus_btn.click()
                    self.assertEqual(bus_conflict["reason"], "")
                    self.assertTrue(dlg.read_btn.isEnabled())
                    self.assertTrue(dlg.select_provider("sim.qt"))

                    # 5) Read, Compare (populates baseline reference + detailed regions in log), Verify
                    read_out = dlg.run_read(output_path=root / "qt_dump.bin")
                    self.assertTrue(read_out.ok, read_out.error)
                    self.assertEqual((root / "qt_dump.bin").read_bytes(), stock)

                    dlg._reference_image = None
                    cmp_out = dlg.run_compare()
                    self.assertTrue(cmp_out.ok)
                    assert cmp_out.compare_report is not None
                    self.assertEqual(cmp_out.compare_report.differing_blocks, (1,))
                    self.assertEqual(dlg._reference_image, stock)
                    self.assertIn("0x000400..0x000420", dlg.log_box.toPlainText())

                    ver_mismatch = dlg.run_verify()
                    self.assertFalse(ver_mismatch.ok)

                    # 6) Explicit confirmation dialog: ready for valid image, blocked on size/checksum errors.
                    ok_cdlg = dlg.build_confirm_dialog("write")
                    self.assertTrue(ok_cdlg.confirm_btn.isEnabled())
                    ok_cdlg.deleteLater()
                    bad_cs = lambda _img: ChecksumReport(
                        layout_key="sim",
                        domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 2),),
                    )
                    dlg.set_checksum_verifier(bad_cs)
                    bad_cdlg = dlg.build_confirm_dialog("write")
                    self.assertFalse(bad_cdlg.confirm_btn.isEnabled())
                    bad_cdlg.deleteLater()
                    dlg.set_checksum_verifier(valid_cs)

                    # Dry-run write succeeds without modifying ECU.
                    dry_out = dlg.run_write(policy=dlg.current_policy(dry_run=True))
                    self.assertTrue(dry_out.ok, dry_out.error)
                    self.assertTrue(dry_out.dry_run)
                    self.assertIn("[DRY-RUN] Simulating write block 1", dlg.log_box.toPlainText())
                    self.assertEqual(sim.rom_bytes, stock)

                    # 7) Unconfirmed write is rejected fail-closed.
                    blocked = dlg.run_write(confirmed=False)
                    self.assertFalse(blocked.ok)

                    # 8) Real threaded Abort via abort_btn.click() + active close guards + install_safety_state!
                    sim.pause_on_first_chunk = True
                    read_started.clear()
                    allow_next_chunk.clear()
                    self.assertTrue(dlg.start_write(confirmed=True, mode="block"))
                    self.assertTrue(read_started.wait(timeout=3.0))
                    # Pump queued state_changed signal onto GUI thread.
                    for _ in range(10):
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertTrue(win._flashing_active)
                    self.assertTrue(win.install_safety_state().flashing)
                    self.assertFalse(win.confirm_close_for_update())
                    self.assertFalse(win._menu_actions["tools.flasher"].isEnabled())
                    self.assertFalse(win._menu_actions["conn.demo"].isEnabled())
                    self.assertFalse(win._menu_actions["conn.auto"].isEnabled())
                    self.assertFalse(win._menu_actions["app.check_updates"].isEnabled())
                    self.assertFalse(win._menu_actions["tools.protocol"].isEnabled())
                    self.assertFalse(dlg.settings_btn.isEnabled())
                    # reject / accept / done / close must all refuse while flashing is active.
                    dlg.reject()
                    dlg.accept()
                    dlg.done(0)
                    self.assertTrue(dlg.is_operation_active)
                    # Click real Abort button on GUI thread and release worker.
                    self.assertTrue(dlg.abort_btn.isEnabled())
                    dlg.abort_btn.click()
                    allow_next_chunk.set()
                    abort_out = dlg.wait_for_operation(timeout_s=5.0)
                    sim.pause_on_first_chunk = False
                    self.assertFalse(abort_out.ok)
                    self.assertEqual(abort_out.state, "aborted")
                    self.assertFalse(win._flashing_active)
                    self.assertTrue(win._menu_actions["tools.flasher"].isEnabled())
                    self.assertEqual(sim.rom_bytes, stock)

                    # 9) Real block write + Verify PASS.
                    ok_write = dlg.run_write(confirmed=True, mode="block")
                    self.assertTrue(ok_write.ok, ok_write.error)
                    self.assertEqual(sim.rom_bytes, tuned_bytes)
                    self.assertTrue(dlg.run_verify().ok)

                    # 10) Stale RomDefinition is cleared & size mismatch blocks confirm dialog.
                    dlg.set_target_image(b"\x00" * 64, rom_definition=None, label="unknown.bin")
                    self.assertIsNone(dlg._rom_definition)
                    size_cdlg = dlg.build_confirm_dialog("write")
                    self.assertFalse(size_cdlg.confirm_btn.isEnabled())
                    size_cdlg.deleteLater()
                    # Restore matched tuned2 image for fault + recovery test.
                    sim.fail_write_after_blocks = 0
                    tuned2 = bytearray(tuned_bytes)
                    tuned2[0x800] ^= 0xFF
                    dlg.set_target_image(bytes(tuned2), rom_definition=None, label="tuned2.bin")
                    self.assertIs(dlg._rom_definition, rom_def)
                    fault_out = dlg.run_write(confirmed=True, mode="block")
                    self.assertFalse(fault_out.ok)
                    self.assertTrue(fault_out.ecu_corrupted_possible)
                    self.assertTrue(sim.corrupted)

                    # Recovery restores exact stock image.
                    sim.fail_write_after_blocks = None
                    rec_out = dlg.run_recovery(backup_image=stock, confirmed=True)
                    self.assertTrue(rec_out.ok, rec_out.error)
                    self.assertFalse(sim.corrupted)
                    self.assertEqual(sim.rom_bytes, stock)
                    self.assertFalse(win._flashing_active)
                    self.assertFalse(win.install_safety_state().flashing)

                    # 11) Round-2 UI safety checks:
                    # (a) Recovery without any image fails closed.
                    dlg._target_image = b""
                    self.assertFalse(dlg.run_recovery(confirmed=True).ok)
                    # (b) Blocked run_read returns ok=False (never stale _pending_result from previous op).
                    bus_conflict["reason"] = "active recording"
                    self.assertTrue(dlg.select_provider("hitachi.can_native"))
                    blocked_read = dlg.run_read()
                    self.assertFalse(blocked_read.ok)
                    self.assertEqual(blocked_read.operation, "read")
                    bus_conflict["reason"] = ""
                    # (c) Throwing rom_definition_resolver during write finish never traps _operation_active!
                    self.assertTrue(dlg.select_provider("sim.qt"))
                    dlg.set_target_image(tuned_bytes, rom_definition=rom_def, label="tuned.bin")
                    dlg._rom_definition_resolver = lambda _b: (_ for _ in ()).throw(RuntimeError("boom"))
                    ok_after_err = dlg.run_write(confirmed=True, mode="block")
                    self.assertTrue(ok_after_err.ok, ok_after_err.error)
                    self.assertFalse(dlg.is_operation_active)
                    self.assertFalse(win._flashing_active)
                finally:
                    dlg.cleanup_signals()
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_ecu_flasher_round3_lockouts_bus_and_transport_config(self) -> None:
        import threading
        import time
        from PySide6.QtGui import QCloseEvent

        from tools.can_dashboard.flashing import SimulatedFlashProvider
        from tools.can_dashboard.mcp.bridge import CanTxConfirmationRequest
        from tools.can_dashboard.plugins import FlashRegistry, HitachiCanFlashProvider
        from tools.can_dashboard.qt_ui.agent.qt_bridge import QtWorkbenchBridge
        from tools.can_dashboard.qt_ui.dialogs.flash_dialog import FlashDialog
        from tools.can_dashboard.transport.base import TransportCapabilities, TransportConfig, TransportProvider, TransportRegistry

        with tempfile.TemporaryDirectory() as tmp:
            win = DashboardMainWindow(_make_plan(Path(tmp) / "flash_r3" / "settings.json"))
            try:
                # 1) Retiring live worker keeps install_safety_state().live_connected=True and
                #    real _disconnect_live_bus_for_flashing() joins it cleanly.
                release_worker = threading.Event()
                fake_worker = threading.Thread(target=lambda: release_worker.wait(5.0), name="can-live-test", daemon=True)
                fake_worker.start()
                win.controller.worker = fake_worker
                win.controller.stop_source()
                self.assertTrue(win.install_safety_state().live_connected)
                self.assertIn("live CAN", win._flash_bus_conflict_reason())
                release_worker.set()
                win._disconnect_live_bus_for_flashing()
                self.assertFalse(win.install_safety_state().live_connected)
                self.assertEqual(win._flash_bus_conflict_reason(), "")

                # 2) _set_flashing_active(True) locks top-bar buttons, menus, closeEvent, and QtWorkbenchBridge.
                bridge = QtWorkbenchBridge(win)
                win.agent_plugin = type("_StubAgent", (), {"bridge": bridge})()
                bridge.can_tx_gate()._session_tx_ids.add(0x7E0)
                win._last_recording_path = Path(tmp) / "last.mlg"
                win._last_recording_path.write_bytes(b"MLVLG")
                win._set_flashing_active(True)
                try:
                    self.assertTrue(bridge.is_flashing_active())
                    self.assertEqual(bridge.can_tx_gate().granted_tx_ids(), ())
                    dec = bridge.confirm_can_tx(
                        CanTxConfirmationRequest(
                            kind="control_connection",
                            action="connect_ack",
                            rationale="test",
                            interface="python-can:pcan:PCAN_USBBUS1",
                            bitrate=500_000,
                            ack_mode=True,
                        )
                    )
                    self.assertEqual(dec.decision, "deny")
                    from tools.can_dashboard.mcp.bridge import RomEditConfirmationRequest
                    self.assertFalse(
                        bridge.confirm_rom_edit(
                            RomEditConfirmationRequest(
                                op="set_cells",
                                table_id="tbl",
                                table_name="Fuel",
                                changed_cells=1,
                                rationale="test",
                            )
                        )
                    )
                    self.assertFalse(win.connect_btn.isEnabled())
                    self.assertFalse(win.replay_btn.isEnabled())
                    self.assertFalse(win.settings_btn.isEnabled())
                    self.assertFalse(win._menu_actions["file.last_recording"].isEnabled())
                    self.assertFalse(win._menu_actions["rec.trc"].isEnabled())
                    if "ch.dynpage" in win._menu_actions:
                        self.assertFalse(win._menu_actions["ch.dynpage"].isEnabled())
                    ev = QCloseEvent()
                    win.closeEvent(ev)
                    self.assertFalse(ev.isAccepted())
                finally:
                    win._set_flashing_active(False)
                    bridge.close()
                # connect_btn re-enables immediately upon _set_flashing_active(False) without waiting 250 ms.
                self.assertTrue(win.connect_btn.isEnabled())

                # 3) Single-instance guard recovers from stale deleted dialog (RuntimeError).
                class _DeletedDialog:
                    def raise_(self) -> None:
                        raise RuntimeError("Internal C++ object already deleted")

                win._active_flash_dialog = _DeletedDialog()
                win._flashing_active = True  # block exec() right after recovery check
                win.open_flash_dialog()
                self.assertIsNone(win._active_flash_dialog)
                win._flashing_active = False

                # 4) FlashDialog transport config, fail-closed conflict probe, PONR abort, and deferred cleanup.
                opened_cfgs: list[TransportConfig] = []

                class _CaptureTransport(TransportProvider):
                    def __init__(self, pid: str) -> None:
                        self.provider_id = pid
                        self.display_name = pid

                    def capabilities(self) -> TransportCapabilities:
                        return TransportCapabilities(raw_tx=True)

                    def discover(self):
                        return ()

                    def open(self, config: TransportConfig):
                        opened_cfgs.append(config)
                        return object()

                treg = TransportRegistry()
                treg.register(_CaptureTransport("python-can"))
                treg.register(_CaptureTransport("j2534"))
                freg = FlashRegistry()
                freg.register(HitachiCanFlashProvider())

                dlg = FlashDialog(
                    freg,
                    transport_registry=treg,
                    default_transport_provider="python-can",
                    default_channel="PCAN_USBBUS1",
                    default_interface="pcan",
                    default_bitrate=10_400,  # K-Line default must NOT leak into CAN transports
                    default_reset_channel=True,
                    live_bus_conflict_provider=lambda: (_ for _ in ()).throw(RuntimeError("probe boom")),
                    parent=win,
                )
                try:
                    # Throwing conflict probe fails closed!
                    self.assertIn("unable to verify", dlg._bus_conflict_reason())
                    self.assertFalse(dlg.read_btn.isEnabled())

                    # Cleared channel_edit must NOT fall back to _default_channel.
                    dlg.channel_edit.setText("")
                    self.assertEqual(dlg._snapshot_transport_selection()[1], "")

                    # CAN bitrate guard (10400 -> 500000), socketcan inference for can0, reset_channel propagation.
                    prov = dlg.selected_provider()
                    assert prov is not None
                    dlg._open_connection(prov, transport_id="python-can", channel="can0")
                    self.assertEqual(opened_cfgs[-1].interface, "socketcan")
                    self.assertEqual(opened_cfgs[-1].bitrate, 500_000)
                    self.assertTrue(opened_cfgs[-1].reset_channel)

                    dlg._open_connection(prov, transport_id="j2534", channel="Tactrix")
                    self.assertEqual(opened_cfgs[-1].interface, "can")
                    self.assertEqual(opened_cfgs[-1].bitrate, 500_000)

                    with self.assertRaises(RuntimeError):
                        dlg._open_connection(prov, transport_id="nonexistent", channel="can0")

                    # request_abort checks live machine PONR even when _current_state lags!
                    dlg._current_state = "reading"
                    dlg._machine._state = "erasing"
                    dlg.request_abort()
                    self.assertFalse(dlg._machine._cancel_event.is_set())
                    dlg._machine._state = "idle"
                finally:
                    dlg.cleanup_signals()
                    dlg.deleteLater()

                # 5) Emergency cleanup_signals() while worker is running defers unlock cleanly to worker exit.
                unblock = threading.Event()
                freg2 = FlashRegistry()
                freg2.register(SimulatedFlashProvider(b"\xAA" * 0x400, block_size=0x200))
                dlg2 = FlashDialog(
                    freg2,
                    on_flashing_active_changed=win._set_flashing_active,
                    parent=win,
                )
                try:
                    dlg2._begin_worker(
                        operation="read",
                        target_fn=lambda: (unblock.wait(5.0), None)[1],
                    )
                    self.assertTrue(win._flashing_active)
                    dlg2.cleanup_signals()
                    self.assertTrue(dlg2.has_deferred_worker_cleanup)
                    unblock.set()
                    deadline = time.monotonic() + 3.0
                    while win._flashing_active and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertFalse(win._flashing_active)
                finally:
                    unblock.set()
                    dlg2.cleanup_signals()
                    dlg2.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_auto_connect_disabled_by_default_and_configurable_in_settings(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            default_settings = root / "default_settings.json"
            enabled_settings = root / "enabled_settings.json"
            settings.save(enabled_settings, settings.Settings(auto_connect=True))

            # 1) Default launch (without --no-auto-connect) does not auto-connect.
            plan_default = cli.parse_cli(
                ["--no-log-file", "--settings", str(default_settings)]
            )
            assert isinstance(plan_default, cli.LaunchDashboard)
            with mock.patch.object(
                DashboardMainWindow, "_start_live_transport"
            ) as mock_start:
                win = DashboardMainWindow(plan_default)
                try:
                    self.assertFalse(win.controller.settings.auto_connect)
                    mock_start.assert_not_called()

                    # SettingsDialog exposes the auto-connect checkbox and round-trips it.
                    sdlg = SettingsDialog(
                        theme="dark",
                        channel="PCAN_USBBUS1",
                        can_id=0x6F0,
                        ack=True,
                        demo=False,
                        autostart=False,
                        record_trc=False,
                        auto_connect=win.controller.settings.auto_connect,
                        parent=win,
                    )
                    try:
                        self.assertFalse(sdlg.auto_connect_check.isChecked())
                        sdlg.auto_connect_check.setChecked(True)
                        sdlg._on_apply()
                        assert sdlg.result_value is not None
                        self.assertTrue(sdlg.result_value.auto_connect)
                        win.controller.store_settings(
                            auto_connect=sdlg.result_value.auto_connect
                        )
                        win.controller.wait_background(2.0)
                    finally:
                        sdlg.deleteLater()
                    self.assertTrue(settings.load(default_settings).auto_connect)
                finally:
                    win.shutdown()
                    win.deleteLater()
                    self.app.processEvents()

            # 2) Persisted auto_connect=True triggers _start_live_transport on startup.
            plan_enabled = cli.parse_cli(
                ["--no-log-file", "--settings", str(enabled_settings)]
            )
            assert isinstance(plan_enabled, cli.LaunchDashboard)
            with mock.patch.object(
                DashboardMainWindow, "_start_live_transport"
            ) as mock_start:
                win2 = DashboardMainWindow(plan_enabled)
                try:
                    self.assertTrue(win2.controller.settings.auto_connect)
                    mock_start.assert_called_once()
                finally:
                    win2.shutdown()
                    win2.deleteLater()
                    self.app.processEvents()

            # 3) --no-auto-connect overrides persisted auto_connect=True.
            plan_override = cli.parse_cli(
                [
                    "--no-auto-connect",
                    "--no-log-file",
                    "--settings",
                    str(enabled_settings),
                ]
            )
            assert isinstance(plan_override, cli.LaunchDashboard)
            with mock.patch.object(
                DashboardMainWindow, "_start_live_transport"
            ) as mock_start:
                win3 = DashboardMainWindow(plan_override)
                try:
                    self.assertTrue(win3.controller.settings.auto_connect)
                    mock_start.assert_not_called()
                finally:
                    win3.shutdown()
                    win3.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
