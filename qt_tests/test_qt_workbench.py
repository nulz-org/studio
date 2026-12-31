"""Offscreen PySide6 tests for the workbench shell, theme, docks, tabs, and menubar."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QAction, QKeySequence, QMouseEvent, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QLabel,
    QMenu,
    QPushButton,
    QToolButton,
    QWidget,
)

from nulz import (
    GITHUB_REPO,
    PRODUCT_NAME,
    PRODUCT_SLUG,
    __version__,
    presets,
    settings,
    updater,
)
from nulz.extensions import (
    DockRegistry,
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    MenuRegistry,
    SettingsSectionSpec,
    StatusPillSpec,
    ToolBarItemSpec,
    WidgetTypeSpec,
    default_dock_registry,
    default_widget_registry,
)
from nulz.plugins import PluginContext, PluginManifest, UiPluginContext
from nulz.qt_ui.agent.markdown_view import render_markdown_html
from nulz.qt_ui.card_base import PlaceholderWidgetCard
from nulz.qt_ui.dialogs import (
    ColorPickerDialog,
    ProtocolInfoDialog,
    SettingsDialog,
    WidgetEditorDialog,
)
from nulz.qt_ui.docks import DockHost
from nulz.qt_ui.grid import WidgetCardBase, WidgetFactoryRegistry
from nulz.qt_ui.icons import (
    SVG_SHAPES,
    build_icns_bytes,
    build_ico_bytes,
    render_app_icon,
    render_app_icon_png,
    render_icon,
    render_pixmap,
)
from nulz.qt_ui.shell import (
    PERIODIC_UPDATE_CHECK_INTERVAL_MS,
    UPDATE_TOAST_KEY,
    DashboardMainWindow,
)
from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme, theme_tokens
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

_DEMO_PRESET_TAB_NAMES = [
    "Overview",
    "Fuel",
    "Ignition & Knock",
    "Boost & VVT",
    "Transient & Idle",
    "Safety & Pressures",
    "Pull & Dyno",
    "Dynamics",
]


class QtThemeAndIconsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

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
        cls.app = ensure_qt_app()

    def test_shell_theme_ui_rate_empty_workspace_and_grid_operations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                # Neutral branding + built-in 8-tab Demo Preset workspace load on first start.
                self.assertEqual(PRODUCT_NAME, "nulz studio")
                self.assertRegex(
                    __version__,
                    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
                    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$",
                )
                self.assertIn(PRODUCT_NAME, win.windowTitle())
                self.assertEqual([t.name for t in win.workspace.tabs], _DEMO_PRESET_TAB_NAMES)

                # Theme switch updates palette live and persists without CAN flags.
                win.toggle_theme()
                self.assertEqual(win.theme.name, "day")
                self.assertEqual(win.controller.settings.theme, "day")
                win.controller.wait_background(2.0)
                saved_doc = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_doc["theme"], "day")
                for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
                    self.assertNotIn(forbidden, saved_doc)

                # Channel catalog dock toggles, filters channels, refreshes values, resets width.
                self.assertFalse(win.dock_host.is_dock_visible("channels"))
                win.toggle_channel_catalog()
                self.assertTrue(win.dock_host.is_dock_visible("channels"))
                win.dock_host.nudge_visible_dock_width(36)
                self.assertGreater(win.dock_host.dock_widths()["channels"], 244)
                win.dock_host.reset_visible_dock_width()
                self.assertEqual(win.dock_host.dock_widths()["channels"], 244)
                win.channel_dock.refresh_values(win.controller)
                win.channel_dock.search_input.setText("rpm")
                self.assertTrue(win.channel_dock._search_timer.isActive())
                win.channel_dock._rebuild_tree()
                self.assertFalse(win.channel_dock._search_timer.isActive())
                self.assertGreater(win.channel_dock.tree.topLevelItemCount(), 0)
                self.assertIn("engine_rpm", win.channel_dock._channel_items)

                catalog = win.controller.catalog
                assert catalog is not None

                # WidgetEditorDialog writes canonical table/bars options and timer presets.
                w_dlg = WidgetEditorDialog(
                    widget=None,
                    catalog=catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                w_dlg.type_combo.setCurrentIndex(w_dlg.type_combo.findData("table"))
                w_dlg._selected_ids = ["engine_rpm"]
                w_dlg.tbl_minmax.setChecked(True)
                w_dlg.tbl_spark.setChecked(True)
                w_dlg._on_save()
                self.assertIsNotNone(w_dlg.result_spec)
                assert w_dlg.result_spec is not None
                self.assertTrue(w_dlg.result_spec.options.get("extrema"))
                self.assertTrue(w_dlg.result_spec.options.get("history"))

                b_dlg = WidgetEditorDialog(
                    widget=None,
                    catalog=catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                b_dlg.type_combo.setCurrentIndex(b_dlg.type_combo.findData("bars"))
                b_dlg._selected_ids = ["engine_rpm"]
                b_dlg.bars_scale.setCurrentIndex(b_dlg.bars_scale.findData("fixed"))
                b_dlg.bars_min_spin.setValue(10.0)
                b_dlg.bars_max_spin.setValue(90.0)
                b_dlg._on_save()
                self.assertIsNotNone(b_dlg.result_spec)
                assert b_dlg.result_spec is not None
                self.assertEqual(b_dlg.result_spec.options.get("min"), 10.0)
                self.assertEqual(b_dlg.result_spec.options.get("max"), 90.0)

                # ColorPickerDialog exposes live preview and All channel colors link.
                cp = ColorPickerDialog(
                    channel_label="Engine RPM",
                    current_override=None,
                    auto_spec="cyan",
                    value_preview="850 rpm",
                    on_open_all_colors=lambda: None,
                    theme=win.theme,
                    parent=win,
                )
                cp.close()

                # Drag-drop / add channel onto active tab creates a widget on the 28..112 grid.
                active_tab = win.workspace.active_tab
                assert active_tab is not None
                before_count = len(active_tab.widgets)
                win.add_channel_widget("coolant_temp_c")
                active_tab = win.workspace.active_tab
                assert active_tab is not None
                self.assertEqual(len(active_tab.widgets), before_count + 1)

                # Face switching Number <-> Scale via widget type_change_requested.
                added = active_tab.widgets[-1]
                self.assertEqual(added.type, "instrument")
                win._on_widget_type_change_requested(added.id, "scale")
                active_tab = win.workspace.active_tab
                assert active_tab is not None
                switched = next(w for w in active_tab.widgets if w.id == added.id)
                self.assertEqual(switched.type, "scale")

                # Menubar connection settings action and session export/import actions.
                self.assertIn("conn.settings", win._menu_actions)
                self.assertNotIn("conn.iface.usbbus1", win._menu_actions)
                self.assertNotIn("conn.iface.usbbus2", win._menu_actions)
                self.assertIn("file.export_session", win._menu_actions)
                self.assertIn("file.import_session", win._menu_actions)

                # Tab reorder and duplicate.
                first_id = win.workspace.tabs[0].id
                win.reorder_tab(first_id, 1)
                self.assertEqual(win.workspace.tabs[1].id, first_id)
                win.duplicate_tab(first_id)
                self.assertEqual(len(win.workspace.tabs), len(_DEMO_PRESET_TAB_NAMES) + 1)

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
        f_reg.register("instrument", CustomRomCard)

        with tempfile.TemporaryDirectory() as directory:
            win = DashboardMainWindow(
                make_plan(Path(directory) / "settings.json"),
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
                active_tab = win.workspace.active_tab
                assert active_tab is not None
                first_inst = next(w for w in active_tab.widgets if w.type == "instrument")
                self.assertIsInstance(win.workspace_area.canvas.card(first_inst.id), CustomRomCard)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_dock_persistent_rail_pin_switching_and_titlebar_buttons(self) -> None:
        reg = DockRegistry(
            (
                DockSpec(
                    dock_id="rom_tree",
                    title="ROM",
                    side="left",
                    default_width=260,
                    min_width=180,
                    max_width=420,
                    order=10,
                ),
                DockSpec(
                    dock_id="channels",
                    title="Channels",
                    side="left",
                    default_width=244,
                    min_width=180,
                    max_width=400,
                    order=20,
                ),
                DockSpec(
                    dock_id="agent_chat",
                    title="AI Chat",
                    side="left",
                    default_width=320,
                    min_width=220,
                    max_width=520,
                    order=30,
                ),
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
            ch_tab = left_rail.tab_widget("channels")
            assert ch_tab is not None
            ch_tab.click()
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

            # Switching tabs in the left sidebar NEVER affects the right panel,
            # and preserves the side's user-resized width instead of jumping between defaults.
            host._record_side_width("left", 330)
            rom_tab = left_rail.tab_widget("rom_tree")
            assert rom_tab is not None
            rom_tab.click()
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
            rom_tab = left_rail.tab_widget("rom_tree")
            assert rom_tab is not None
            rom_tab.click()
            self.app.processEvents()
            self.assertFalse(host.is_dock_visible("rom_tree"))
            self.assertTrue(host.is_side_pinned("left"))
            self.assertTrue(host.is_dock_visible("agent_chat"))

            # Reopening from the rail restores pinned mode directly.
            rom_tab = left_rail.tab_widget("rom_tree")
            assert rom_tab is not None
            rom_tab.click()
            self.app.processEvents()
            self.assertTrue(host.is_dock_visible("rom_tree"))

            # Layout save/restore preserves pinned sides, side assignments, order, active panels.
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

            # Unpinning the left sidebar affects only the left side; clicking center collapses
            # only the unpinned left overlay while keeping the pinned right panel open.
            host.set_side_pinned("left", False, active_dock_id="rom_tree")
            self.app.processEvents()
            self.assertFalse(host.is_side_pinned("left"))
            self.assertTrue(host.is_side_pinned("right"))
            self.assertTrue(host.is_dock_visible("rom_tree"))
            self.assertTrue(host.is_dock_visible("agent_chat"))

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

    def test_cli_smoke_test_passes_with_expect_qpa_offscreen(self) -> None:
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        repo_root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "nulz",
                "--smoke-test",
                "--expect-qpa",
                "offscreen",
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)

    def test_tab_overflow_scale_invariance_settings_noop_and_icns_chunks(self) -> None:
        # Neutral app icon renders and exports valid PNG, ICNS (PNG-native OSTypes), and ICO.
        self.assertFalse(render_app_icon().isNull())
        pngs = {sz: render_app_icon_png(sz) for sz in (16, 32, 64, 128, 256, 512, 1024)}
        self.assertTrue(pngs[16].startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(build_ico_bytes({16: pngs[16], 32: pngs[32]})[:4], b"\x00\x00\x01\x00")
        icns_raw = build_icns_bytes(pngs)
        self.assertTrue(icns_raw.startswith(b"icns"))
        for expected_tag in (
            b"ic11",
            b"ic12",
            b"ic07",
            b"ic13",
            b"ic08",
            b"ic14",
            b"ic09",
            b"ic10",
        ):
            self.assertIn(expected_tag, icns_raw)
        for legacy_tag in (b"icp4", b"icp5", b"icp6"):
            self.assertNotIn(legacy_tag, icns_raw)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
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
                    ack=True,
                    demo=False,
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

    def test_collapsible_widgets_and_markdown_heading_spacing(self) -> None:
        md_html = render_markdown_html(
            "- [ ] Step 1 task\n\n### Step 2 heading\n\n- [ ] Next task\n"
        )
        self.assertIn('<p style="font-size:13px;font-weight:700;', md_html)
        self.assertIn("margin-top:12px;", md_html)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                w1 = WidgetSpec(
                    id="w-plot",
                    type="plot",
                    title="RPM Plot",
                    ids=("engine_rpm",),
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

                # Collapse w1 -> h becomes 1, expanded_h stored, body hidden, workspace round-trips.
                win.toggle_widget_collapsed("w-plot")
                self.app.processEvents()
                active_tab = win.workspace.active_tab
                assert active_tab is not None
                active_w1 = next(w for w in active_tab.widgets if w.id == "w-plot")
                self.assertEqual(active_w1.h, 1)
                self.assertTrue(active_w1.options.get("collapsed"))
                self.assertEqual(active_w1.options.get("expanded_h"), 8)
                card1 = win.workspace_area.canvas.card("w-plot")
                self.assertIsNotNone(card1)
                assert card1 is not None
                self.assertTrue(card1.is_collapsed)
                self.assertFalse(card1.body.isVisible())

                # Workspace JSON serialization round-trips collapsed h=1 cleanly.
                reloaded = Workspace.from_dict(win.workspace.to_dict())
                reloaded_tab = reloaded.active_tab
                assert reloaded_tab is not None
                reloaded_w1 = next(w for w in reloaded_tab.widgets if w.id == "w-plot")
                self.assertEqual(reloaded_w1.h, 1)
                self.assertTrue(reloaded_w1.options.get("collapsed"))

                # Expand w1 -> restores h=8 cleanly without overlapping w2.
                win.toggle_widget_collapsed("w-plot")
                self.app.processEvents()
                active_tab = win.workspace.active_tab
                assert active_tab is not None
                restored_w1 = next(w for w in active_tab.widgets if w.id == "w-plot")
                restored_w2 = next(w for w in active_tab.widgets if w.id == "w-timers")
                self.assertEqual(restored_w1.h, 8)
                self.assertFalse(restored_w1.options.get("collapsed"))
                self.assertFalse(restored_w1.rect.overlaps(restored_w2.rect))
                restored_card = win.workspace_area.canvas.card("w-plot")
                assert restored_card is not None
                self.assertTrue(restored_card.body.isVisible())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_menubar_tabs_persistent_update_toast_and_new_tab_button_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                # 1. Compact L0 menubar: File, ECU, View, Tools (+ Help only off macOS).
                top_titles = [
                    act.text().replace("&", "")
                    for act in win.menuBar().actions()
                    if isinstance(act.menu(), QMenu)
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

                # Nested MenuContribution mounts inside Tools instead of top-level bar,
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
                    if isinstance(act.menu(), QMenu)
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

                # 2. SettingsDialog splits into 6 sidebar sections and wraps validation errors.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    parent=win,
                )
                try:
                    sec_labels = []
                    for i in range(sdlg.nav_list.count()):
                        item = sdlg.nav_list.item(i)
                        assert item is not None
                        sec_labels.append(item.text())
                    self.assertEqual(
                        sec_labels,
                        [
                            "Appearance",
                            "Connection",
                            "Telemetry",
                            "Recording",
                            "Updates",
                            "Advanced",
                        ],
                    )
                    self.assertTrue(sdlg.error_label.wordWrap())
                    sdlg.select_section(0)
                    sdlg.bitrate_combo.setCurrentText("not-a-bitrate")
                    sdlg._on_apply()
                    self.assertEqual(sdlg.pages_stack.currentIndex(), 1)
                    self.assertEqual(sdlg.nav_list.currentRow(), 1)
                    self.assertFalse(sdlg.error_label.isHidden())
                finally:
                    sdlg.deleteLater()

                # 3. Periodic 30-min update timer + persistent manual-dismiss update toast.
                self.assertEqual(PERIODIC_UPDATE_CHECK_INTERVAL_MS, 30 * 60 * 1000)
                self.assertEqual(
                    win._periodic_update_timer.interval(), PERIODIC_UPDATE_CHECK_INTERVAL_MS
                )
                self.assertFalse(win._periodic_update_timer.isSingleShot())

                pkg_name = f"{PRODUCT_SLUG}-v15.2.0-macos-arm64.zip"
                pkg_asset = updater.ReleaseAsset(
                    name=pkg_name,
                    download_url=(
                        f"https://github.com/{GITHUB_REPO}/releases/download/v15.2.0/{pkg_name}"
                    ),
                    size=1024,
                    content_type="application/zip",
                )
                sums_asset = updater.ReleaseAsset(
                    name="SHA256SUMS.txt",
                    download_url=(
                        f"https://github.com/{GITHUB_REPO}/releases/download/v15.2.0/SHA256SUMS.txt"
                    ),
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
                    html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/v15.2.0",
                    body="",
                    platform_asset=pkg_asset,
                    checksums_asset=sums_asset,
                )
                res = updater.UpdateCheckResult(
                    current_version="1.0.0",
                    channel=win.controller.settings.update_channel,
                    repo=GITHUB_REPO,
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

                # Stacking transient toasts on top of the persistent toast must never overlap,
                # and every toast (including transient ones) exposes a working close button.
                win.toasts.push("Saved session", duration_ms=10_000)
                win.toasts.push("Marker added", duration_ms=10_000)
                self.app.processEvents()
                toast_frames = [
                    f for f in win.toasts.findChildren(QFrame, "ToastItem") if f.isVisible()
                ]
                self.assertEqual(len(toast_frames), 3)
                for frame in toast_frames:
                    self.assertIsNotNone(frame.findChild(QToolButton, "ToastCloseBtn"))
                ys = sorted((f.geometry().top(), f.geometry().bottom()) for f in toast_frames)
                self.assertLess(ys[0][1], ys[1][0])
                self.assertLess(ys[1][1], ys[2][0])
                self.assertGreaterEqual(win.toasts.height(), ys[-1][1] + 1)

                transient_frame = next(
                    f for f in toast_frames if f.property("toast_key") != UPDATE_TOAST_KEY
                )
                transient_close = transient_frame.findChild(QToolButton, "ToastCloseBtn")
                assert transient_close is not None
                transient_close.click()
                self.app.processEvents()
                visible_after = [
                    f for f in win.toasts.findChildren(QFrame, "ToastItem") if f.isVisible()
                ]
                self.assertEqual(len(visible_after), 2)

                # Clicking Update while a modal widget is active keeps the persistent toast intact.
                blocker_modal = QDialog(win)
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

                # Manual dismiss via close button clears toast; same version does not re-pop.
                close_btns[0].click()
                self.app.processEvents()
                self.assertFalse(win.toasts.has_toast(UPDATE_TOAST_KEY))
                win._on_background_update_found(res)
                self.assertFalse(win.toasts.has_toast(UPDATE_TOAST_KEY))

                # 4. Native QTabBar keeps '+' adjacent to last tab and enables overflow scroll.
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

                # Active tab seamlessly merges into the canvas background while inactive tabs sit
                # above the tab bar bottom hairline in both Dark and Day themes.
                for theme_name, expected_active, expected_hairline in (
                    ("dark", "#000000", "#282828"),
                    ("day", "#ffffff", "#d0d0d0"),
                ):
                    win.apply_theme_name(theme_name, ui_scale=1.0, force=True)
                    self.app.processEvents()
                    t1_span = win.tab_bar.tab_rect_in_bar("t1")
                    t2_span = win.tab_bar.tab_rect_in_bar("t2")
                    assert t1_span is not None
                    assert t2_span is not None
                    tab_img = win.tab_bar.grab().toImage()
                    dpr = tab_img.devicePixelRatio()
                    y_bottom = tab_img.height() - 1
                    y_mid = tab_img.height() // 2
                    x_active = round(((t1_span[0] + t1_span[1]) / 2.0) * dpr)
                    x_inactive = round(((t2_span[0] + t2_span[1]) / 2.0) * dpr)
                    x_strip = round((win.tab_bar.new_tab_btn.geometry().right() + 12) * dpr)
                    self.assertEqual(tab_img.pixelColor(x_strip, y_mid).name(), expected_active)
                    self.assertEqual(tab_img.pixelColor(x_active, y_bottom).name(), expected_active)
                    self.assertEqual(
                        tab_img.pixelColor(x_inactive, y_bottom).name(), expected_hairline
                    )
                win.apply_theme_name("dark", ui_scale=1.0, force=True)
                self.app.processEvents()

                # Overflow case: many tabs keep '+' visible inside the tab bar.
                many_tabs = tuple(
                    TabSpec(id=f"mt-{i}", name=f"Analysis Tab {i}") for i in range(18)
                )
                win.tab_bar.set_tabs(many_tabs, "mt-0")
                self.app.processEvents()
                self.assertEqual(win.tab_bar.qtabbar.count(), 18)
                self.assertLessEqual(
                    win.tab_bar.new_tab_btn.geometry().right(), win.tab_bar.width()
                )

                # Native tabMoved emits tab_reordered with moved tab id and destination index.
                reordered: list[tuple[str, int]] = []
                win.tab_bar.tab_reordered.connect(lambda tid, idx: reordered.append((tid, idx)))
                win.tab_bar.qtabbar.moveTab(0, 2)
                self.app.processEvents()
                self.assertEqual(reordered, [("mt-0", 2)])

                # 5. PluginHost UI registries mount pills, toolbar items, menus, settings sections.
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
                                factory=lambda spec, parent=None: PlaceholderWidgetCard(
                                    spec, parent
                                ),
                            )
                        )
                        ctx.register_dock(
                            DockSpec(
                                dock_id="test.plugin_dock",
                                title="Plugin Dock",
                                side="right",
                                factory=lambda parent: QLabel("Dock body", parent),
                            )
                        )
                        ctx.register_status_pill(
                            StatusPillSpec(
                                pill_id="test.pill",
                                label="TEST: OK",
                                factory=lambda parent: QPushButton("TEST: OK", parent),
                            )
                        )
                        ctx.register_toolbar_item(
                            ToolBarItemSpec(
                                item_id="test.tool",
                                label="EXT",
                                location="tabbar",
                                factory=lambda parent: QPushButton("EXT", parent),
                            )
                        )
                        ctx.register_settings_section(
                            SettingsSectionSpec(
                                section_id="test.section",
                                title="Plugin Ext",
                                factory=lambda parent: QLabel("Plugin settings", parent),
                                on_apply=_on_section_apply,
                            )
                        )
                        ctx.register_settings_section(
                            SettingsSectionSpec(
                                section_id="test.section_b",
                                title="Plugin Ext B",
                                order=110,
                                factory=lambda parent: QLabel("Plugin settings B", parent),
                                validate=_validate_section,
                            )
                        )
                        ctx.register_menu(
                            MenuContribution(
                                menu_id="tools",
                                title="Tools",
                                items=(
                                    MenuItemSpec(item_id="test.menu_item", label="Plugin Action"),
                                ),
                            )
                        )

                win.plugin_host.register_builtin(_QtDemoPlugin())
                win.plugin_host.load_core(include_entry_points=False)
                self.assertEqual([r for r in win.plugin_host.statuses() if r.state == "failed"], [])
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
                    ack=False,
                    demo=True,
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

                # 6. Inline File menu contribution must not duplicate across rebuilds.
                top_titles = [
                    act.text().replace("&", "")
                    for act in win.menuBar().actions()
                    if isinstance(act.menu(), QMenu)
                ]
                self.assertEqual(top_titles.count("Tools"), 1)
                win.menu_registry.register(
                    MenuContribution(
                        menu_id="file",
                        title="File",
                        items=(
                            MenuItemSpec(item_id="test.file_inline", label="Inline File Action"),
                        ),
                    )
                )
                win._build_menubar()
                win._build_menubar()
                file_menu = win.menuBar().actions()[0].menu()
                assert isinstance(file_menu, QMenu)
                file_actions = [a for a in file_menu.actions() if a.text() == "Inline File Action"]
                self.assertEqual(len(file_actions), 1)
                win.menu_registry.unregister_item("file", "test.file_inline")
                win._build_menubar()
                file_menu_after = win.menuBar().actions()[0].menu()
                assert isinstance(file_menu_after, QMenu)
                file_actions_after = [
                    a for a in file_menu_after.actions() if a.text() == "Inline File Action"
                ]
                self.assertEqual(len(file_actions_after), 0)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

            # 7. Default neutral workbench boot: 8-tab Demo Preset workspace, ProtocolInfoDialog,
            #    built-in universal demo source, and clean theme/paint cycles with opt-in off.
            neutral_win = DashboardMainWindow(make_plan(root / "neutral_settings.json"))
            try:
                self.app.processEvents()
                subaru_st = neutral_win.plugin_host.status("subaru")
                assert subaru_st is not None
                self.assertEqual(subaru_st.state, "disabled")
                self.assertEqual(
                    [t.name for t in neutral_win.workspace.tabs], _DEMO_PRESET_TAB_NAMES
                )
                self.assertEqual(
                    len(neutral_win.workspace.virtuals), len(presets.default_virtuals())
                )
                proto_dlg = ProtocolInfoDialog(
                    neutral_win.controller,
                    channel="PCAN_USBBUS1",
                    ack=False,
                    parent=neutral_win,
                )
                try:
                    proto_item = proto_dlg.table.item(0, 1)
                    assert proto_item is not None
                    self.assertIn("Neutral", proto_item.text())
                finally:
                    proto_dlg.deleteLater()
                neutral_win.toggle_demo()
                self.assertTrue(neutral_win._demo)
                neutral_win.toggle_demo()
                self.assertFalse(neutral_win._demo)
                neutral_win.apply_theme_name("day")
                neutral_win._paint_tick()
                self.app.processEvents()
            finally:
                neutral_win.shutdown()
                neutral_win.deleteLater()
                self.app.processEvents()

    def test_menubar_mnemonics_do_not_collide_with_window_shortcuts(self) -> None:
        def _extract_mnemonic(title: str) -> str:
            idx = 0
            while idx < len(title):
                if title[idx] == "&":
                    if idx + 1 < len(title) and title[idx + 1] == "&":
                        idx += 2
                        continue
                    if idx + 1 < len(title):
                        return f"Alt+{title[idx + 1].upper()}"
                idx += 1
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = DashboardMainWindow(make_plan(root / "settings.json"))
            try:
                from nulz.qt_ui.agent.plugin import install_agent_plugin
                from nulz.qt_ui.rom.plugin import install_rom_plugin

                install_rom_plugin(win)
                install_agent_plugin(
                    win,
                    config_dir=root / "agent",
                    auto_start=False,
                    write_runtime_file=False,
                )
                mnemonics: dict[str, str] = {}
                for act in win.menuBar().actions():
                    if isinstance(act.menu(), QMenu):
                        seq = _extract_mnemonic(act.text())
                        if seq:
                            mnemonics[seq] = act.text()
                # Also guard non-macOS "&Help" mnemonic when running tests on macOS.
                mnemonics.setdefault("Alt+H", "&Help")
                self.assertIn("Alt+T", mnemonics)
                self.assertIn("Alt+V", mnemonics)
                self.assertIn("Alt+R", mnemonics)

                collisions: list[tuple[str, str, str]] = []
                for act in win.findChildren(QAction):
                    for seq in act.shortcuts():
                        key = seq.toString(QKeySequence.SequenceFormat.PortableText)
                        if key in mnemonics:
                            collisions.append((key, act.text(), mnemonics[key]))
                for sc in win.findChildren(QShortcut):
                    key = sc.key().toString(QKeySequence.SequenceFormat.PortableText)
                    if key in mnemonics:
                        collisions.append((key, "QShortcut", mnemonics[key]))
                self.assertEqual(collisions, [])

                self.assertEqual(
                    win.menu_actions["view.new_tab"]
                    .shortcut()
                    .toString(QKeySequence.SequenceFormat.PortableText),
                    "Ctrl+T",
                )
                self.assertEqual(
                    win.menu_actions["ch.virtuals"]
                    .shortcut()
                    .toString(QKeySequence.SequenceFormat.PortableText),
                    "Alt+Shift+V",
                )
                self.assertEqual(
                    win.menu_actions["rec.replay"]
                    .shortcut()
                    .toString(QKeySequence.SequenceFormat.PortableText),
                    "Alt+Shift+R",
                )
                self.assertIn("Ctrl+T", win.tab_bar.new_tab_btn.toolTip())
                self.assertIn("Alt+Shift+V", win.channel_dock.virtuals_btn.toolTip())
                self.assertIn("Alt+Shift+R", win.act_replay.toolTip())
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
