"""Offscreen PySide6 tests covering all 6 QPainter telemetry widgets and editors."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QMimeData, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QImage, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QStyle,
    QStyleOption,
    QStyleOptionHeader,
    QTableWidget,
    QVBoxLayout,
)

from nulz import cli, model, presets
from nulz.channels import AlertRule
from nulz.qt_ui.dialogs import (
    ColorPickerDialog,
    ColorsDialog,
    VirtualsDialog,
    WidgetEditorDialog,
)
from nulz.qt_ui.docks import CHANNEL_MIME_TYPE
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.widgets import (
    AccelTimersWidgetCard,
    ChannelTableWidgetCard,
    CombinedBarsWidgetCard,
    NumberWidgetCard,
    ScaleWidgetCard,
    TimePlotWidgetCard,
)
from nulz.workspace import TabSpec, WidgetSpec, Workspace


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(["pytest"])
    return app


def _make_plan(settings_path: Path, *, demo: bool = False) -> cli.LaunchDashboard:
    argv = ["--no-auto-connect", "--no-log-file", "--settings", str(settings_path)]
    if demo:
        argv.append("--demo")
    plan = cli.parse_cli(argv)
    assert isinstance(plan, cli.LaunchDashboard)
    return plan


def _render_to_image(widget) -> QImage:
    widget.resize(max(240, widget.width()), max(140, widget.height()))
    img = QImage(widget.size(), QImage.Format.Format_ARGB32)
    img.fill(0)
    painter = QPainter(img)
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


class TelemetryWidgetsOffscreenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_all_six_widgets_render_in_dark_and_daylight_with_alerts_and_inactive_channels(
        self,
    ) -> None:
        ws = Workspace(
            version=1,
            active_tab_id="tab-all",
            tabs=(
                TabSpec(
                    id="tab-all",
                    name="All 6 Widgets",
                    widgets=(
                        WidgetSpec(
                            id="w-num",
                            type="instrument",
                            title="RPM",
                            ids=("engine_rpm",),
                            x=0,
                            y=0,
                            w=6,
                            h=5,
                            options={
                                "sparkline": True,
                                "alerts": [{"channel": "engine_rpm", "op": ">", "value": "500"}],
                            },
                        ),
                        WidgetSpec(
                            id="w-scale",
                            type="scale",
                            title="Throttle",
                            ids=("throttle_pct",),
                            x=6,
                            y=0,
                            w=6,
                            h=5,
                            options={"min": 0, "max": 100},
                        ),
                        WidgetSpec(
                            id="w-plot",
                            type="plot",
                            title="Multi-pane Plot",
                            ids=("engine_rpm", "engine_load_pct", "afr", "inactive_aux"),
                            x=0,
                            y=5,
                            w=14,
                            h=9,
                            options={
                                "yMode": "dual",
                                "panes": [
                                    ["engine_rpm", "engine_load_pct"],
                                    ["afr", "inactive_aux"],
                                ],
                                "alerts": [{"channel": "engine_rpm", "op": ">", "value": "2000"}],
                            },
                        ),
                        WidgetSpec(
                            id="w-table",
                            type="table",
                            title="Fuel & Air Table",
                            ids=("afr", "stft_pct", "ltft_pct", "manifold_kpa", "inactive_aux"),
                            x=14,
                            y=0,
                            w=12,
                            h=8,
                            options={
                                "paired": True,
                                "minMax": True,
                                "mean": True,
                                "sparkline": True,
                            },
                        ),
                        WidgetSpec(
                            id="w-bars",
                            type="bars",
                            title="Trims",
                            ids=("stft_pct", "ltft_pct", "fx:total_trim_pct"),
                            x=14,
                            y=8,
                            w=12,
                            h=6,
                            options={"orientation": "horizontal", "scaleMode": "auto"},
                        ),
                        WidgetSpec(
                            id="w-timers",
                            type="timers",
                            title="Accel",
                            ids=(),
                            x=0,
                            y=14,
                            w=12,
                            h=5,
                            options={"ranges": [{"from": 0, "to": 100}, {"from": 60, "to": 130}]},
                        ),
                    ),
                ),
            ),
            virtuals=presets.default_virtuals(),
        )

        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(_make_plan(Path(td) / "settings.json", demo=False))
            try:
                win.commit_workspace(ws)
                canvas = win.workspace_area.canvas

                num_card = canvas.card("w-num")
                table_card = canvas.card("w-table")
                self.assertIsInstance(num_card, NumberWidgetCard)
                self.assertIsInstance(canvas.card("w-scale"), ScaleWidgetCard)
                self.assertIsInstance(canvas.card("w-plot"), TimePlotWidgetCard)
                self.assertIsInstance(table_card, ChannelTableWidgetCard)
                self.assertIsInstance(canvas.card("w-bars"), CombinedBarsWidgetCard)
                self.assertIsInstance(canvas.card("w-timers"), AccelTimersWidgetCard)
                assert isinstance(num_card, NumberWidgetCard)
                assert isinstance(table_card, ChannelTableWidgetCard)

                # Pump synthetic demo snapshots so live history, alerts, and virtuals populate.
                gen = model.DemoGenerator()
                port = win.controller.allocate_source_port()
                win.controller.set_source_status("connected", "test")
                win.controller.model.clock = model.FrameClock(0.0)
                for tick in range(1, 16):
                    t = (tick - 1) * 0.1
                    snap = gen.next_snapshot(timestamp=t, received_monotonic=t)
                    port.post(snap)
                    win.controller.pump(now=t)

                for theme_name in ("dark", "day"):
                    with self.subTest(theme=theme_name):
                        win.apply_theme_name(theme_name)
                        win._paint_tick()
                        # Alert on engine_rpm > 500 must trigger on w-num.
                        self.assertTrue(num_card._alert_active)
                        # Table renders live values and placeholder for inactive channel.
                        tbl = table_card.table
                        cells = []
                        for r in range(tbl.rowCount()):
                            for c in range(tbl.columnCount()):
                                item = tbl.item(r, c)
                                if item is not None:
                                    cells.append(item.text())
                        self.assertTrue(any("--" in txt for txt in cells))
                        # Render every widget onto an offscreen QImage to exercise QPainter paths.
                        for wid in ("w-num", "w-scale", "w-plot", "w-table", "w-bars", "w-timers"):
                            img = _render_to_image(canvas.card(wid))
                            self.assertFalse(img.isNull())

                # Test Time plot channel drop into specific pane.
                plot_card = canvas.card("w-plot")
                assert isinstance(plot_card, TimePlotWidgetCard)
                updated_opts = plot_card.handle_channel_drop_options(
                    plot_card.spec.options, "coolant_temp_c", QPoint(100, 30)
                )
                panes = updated_opts["panes"]
                assert isinstance(panes, list)
                self.assertIn("coolant_temp_c", panes[0])

                # Test AccelTimers custom 60-130 range is registered on acceleration timer.
                run_60_130 = win.controller.model.drive.acceleration.run("60-130")
                self.assertEqual(run_60_130.start_kmh, 60.0)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_virtuals_widget_editor_and_colors_dialogs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(_make_plan(Path(td) / "settings.json", demo=False))
            try:
                base_catalog = win.controller.base_catalog(include_replay=False)
                catalog = win.controller.catalog
                assert catalog is not None

                # VirtualsDialog: add, validate formula, preview, save.
                vdlg = VirtualsDialog(
                    controller=win.controller,
                    base_catalog=base_catalog,
                    virtuals=win.workspace.virtuals,
                    parent=win,
                )
                vdlg._add_param()
                vdlg.name_edit.setText("RPM Half")
                vdlg.alias_edit.setText("rpm_half")
                vdlg.formula_edit.setPlainText("engine_rpm / 2")
                self.assertTrue(vdlg._validate_and_preview())
                vdlg._on_save()
                self.assertIsNotNone(vdlg.result_virtuals)
                assert vdlg.result_virtuals is not None
                self.assertTrue(any(v.key == "fx:rpm_half" for v in vdlg.result_virtuals))
                vdlg.close()

                # WidgetEditorDialog: edit plot, group by unit, add alert, save.
                plot_spec = next(
                    w for t in win.workspace.tabs for w in t.widgets if w.type == "plot"
                )
                wed = WidgetEditorDialog(
                    widget=plot_spec,
                    catalog=catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                wed._panes_by_unit()
                wed.alert_val_edit.setText("6500")
                wed._add_alert()
                wed._on_save()
                self.assertIsNotNone(wed.result_spec)
                assert wed.result_spec is not None
                self.assertGreaterEqual(len(wed.result_spec.alerts), 1)
                wed.close()

                # ColorsDialog & ColorPickerDialog: pick override and reset to Auto.
                cdlg = ColorsDialog(
                    workspace=win.workspace,
                    catalog=catalog,
                    theme=win.theme,
                    parent=win,
                )
                self.assertGreater(cdlg.table.rowCount(), 0)
                cdlg.close()

                cp = ColorPickerDialog(
                    channel_label="Engine RPM",
                    current_override=None,
                    auto_spec="blue",
                    theme=win.theme,
                    parent=win,
                )
                cp.hex_edit.setText("#ff8800")
                cp._apply_hex()
                self.assertEqual(cp.chosen_override, "#ff8800")
                cp._reset_auto()
                self.assertTrue(cp.reset_to_auto)
                cp.close()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_alert_range_operators_and_match_modes_in_widgets_and_editor(self) -> None:
        ws = Workspace(
            version=1,
            active_tab_id="tab-alerts",
            tabs=(
                TabSpec(
                    id="tab-alerts",
                    name="Alert Rules",
                    widgets=(
                        WidgetSpec(
                            id="w-afr-between",
                            type="instrument",
                            title="AFR Between",
                            ids=("afr",),
                            x=0,
                            y=0,
                            w=6,
                            h=4,
                            options={
                                "alerts": [
                                    {
                                        "channel": "afr",
                                        "op": "between",
                                        "value": "15.5",
                                        "value_max": "30",
                                    }
                                ],
                            },
                        ),
                        WidgetSpec(
                            id="w-afr-all",
                            type="instrument",
                            title="AFR Bounded ALL",
                            ids=("afr",),
                            x=6,
                            y=0,
                            w=6,
                            h=4,
                            options={
                                "alerts": [
                                    {"channel": "afr", "op": ">", "value": "15.5"},
                                    {"channel": "afr", "op": "<", "value": "30"},
                                ],
                                "alert_mode": "all",
                            },
                        ),
                        WidgetSpec(
                            id="w-bars-all",
                            type="bars",
                            title="Multi ALL Bars",
                            ids=("engine_rpm", "afr", "coolant_temp_c"),
                            x=12,
                            y=0,
                            w=10,
                            h=6,
                            options={
                                "orientation": "vertical",
                                "scaleMode": "auto",
                                "alerts": [
                                    {
                                        "channel": "afr",
                                        "op": "between",
                                        "value": "15.5",
                                        "value_max": "30",
                                    },
                                    {"channel": "engine_rpm", "op": ">", "value": "3000"},
                                ],
                                "alert_mode": "all",
                            },
                        ),
                        WidgetSpec(
                            id="w-table-all",
                            type="table",
                            title="Multi ALL Table",
                            ids=("engine_rpm", "afr", "coolant_temp_c"),
                            x=0,
                            y=4,
                            w=12,
                            h=6,
                            options={
                                "alerts": [
                                    {"channel": "engine_rpm", "op": ">", "value": "3000"},
                                    {"channel": "afr", "op": ">", "value": "15.5"},
                                ],
                                "alert_mode": "all",
                            },
                        ),
                        WidgetSpec(
                            id="w-scale-outside",
                            type="scale",
                            title="Battery Outside",
                            ids=("battery_v",),
                            x=12,
                            y=6,
                            w=6,
                            h=4,
                            options={
                                "min": 10.0,
                                "max": 16.0,
                                "alerts": [
                                    {
                                        "channel": "battery_v",
                                        "op": "outside",
                                        "value": "12.0",
                                        "value_max": "14.8",
                                    }
                                ],
                            },
                        ),
                        WidgetSpec(
                            id="w-plot-range",
                            type="plot",
                            title="AFR Plot",
                            ids=("afr",),
                            x=0,
                            y=10,
                            w=14,
                            h=7,
                            options={
                                "alerts": [
                                    {
                                        "channel": "afr",
                                        "op": "between",
                                        "value": "15.5",
                                        "value_max": "30",
                                    }
                                ],
                            },
                        ),
                    ),
                ),
            ),
        )

        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(_make_plan(Path(td) / "settings.json", demo=False))
            try:
                win.commit_workspace(ws)
                canvas = win.workspace_area.canvas
                port = win.controller.allocate_source_port()
                win.controller.set_source_status("connected", "test")
                win.controller.model.clock = model.FrameClock(0.0)

                def _push(t: float, **vals: float) -> None:
                    port.post(
                        model.SnapshotRecord(
                            timestamp=t,
                            values=vals,
                            received_monotonic=t,
                            decoded=True,
                        )
                    )
                    win.controller.pump(now=t)
                    win._paint_tick()

                w_between = canvas.card("w-afr-between")
                w_all = canvas.card("w-afr-all")
                w_bars = canvas.card("w-bars-all")
                w_table = canvas.card("w-table-all")
                w_scale = canvas.card("w-scale-outside")
                w_plot = canvas.card("w-plot-range")
                assert isinstance(w_between, NumberWidgetCard)
                assert isinstance(w_all, NumberWidgetCard)
                assert isinstance(w_bars, CombinedBarsWidgetCard)
                assert isinstance(w_table, ChannelTableWidgetCard)
                assert isinstance(w_scale, ScaleWidgetCard)
                assert isinstance(w_plot, TimePlotWidgetCard)

                # 1) Normal AFR (14.7), low RPM (2000), normal battery (13.8): no alerts.
                _push(0.1, afr=14.7, engine_rpm=2000.0, coolant_temp_c=88.0, battery_v=13.8)
                self.assertFalse(w_between._alert_active)
                self.assertFalse(w_all._alert_active)
                self.assertFalse(w_bars._alert_active)
                self.assertFalse(w_table._alert_active)
                self.assertFalse(w_scale._alert_active)
                self.assertFalse(w_plot._alert_active)

                # 2) Lean AFR (16.5), still low RPM (2000), low battery (11.5):
                #    single-channel AFR alerts & battery outside trigger, multi-channel ALL do not.
                _push(0.2, afr=16.5, engine_rpm=2000.0, coolant_temp_c=88.0, battery_v=11.5)
                self.assertTrue(w_between._alert_active)
                self.assertTrue(w_all._alert_active)
                self.assertFalse(w_bars._alert_active)
                self.assertFalse(w_table._alert_active)
                self.assertTrue(w_scale._alert_active)
                self.assertTrue(w_plot._alert_active)
                self.assertFalse(w_table._row_alert("afr", 16.5))
                self.assertTrue(all(not item.alerted for item in w_bars._canvas._items))

                # 3) Lean AFR (16.5) AND high RPM (4200): multi-channel ALL cards trigger.
                _push(0.3, afr=16.5, engine_rpm=4200.0, coolant_temp_c=88.0, battery_v=13.9)
                self.assertTrue(w_between._alert_active)
                self.assertTrue(w_all._alert_active)
                self.assertTrue(w_bars._alert_active)
                self.assertTrue(w_table._alert_active)
                self.assertFalse(w_scale._alert_active)
                self.assertTrue(w_table._row_alert("afr", 16.5))
                self.assertTrue(w_table._row_alert("engine_rpm", 4200.0))
                self.assertFalse(w_table._row_alert("coolant_temp_c", 88.0))
                bars_by_key = {item.key: item for item in w_bars._canvas._items}
                self.assertTrue(bars_by_key["afr"].alerted)
                self.assertTrue(bars_by_key["engine_rpm"].alerted)
                self.assertFalse(bars_by_key["coolant_temp_c"].alerted)
                self.assertEqual(bars_by_key["afr"].alert_thresholds, (15.5, 30.0))
                self.assertIn("15.5..30", w_bars._canvas._threshold_badge)

                # 4) Out-of-scope DFCO AFR (35.0) with high RPM (4200): bounded alerts stay off.
                _push(0.4, afr=35.0, engine_rpm=4200.0, coolant_temp_c=88.0, battery_v=13.9)
                self.assertFalse(w_between._alert_active)
                self.assertFalse(w_all._alert_active)
                self.assertFalse(w_bars._alert_active)
                self.assertFalse(w_plot._alert_active)
                # w-table-all has `afr > 15.5` (unbounded) + `rpm > 3000`, so it triggers.
                self.assertTrue(w_table._alert_active)

                # Threshold lines on plot and scale include both range bounds and paint cleanly.
                self.assertEqual(w_plot._canvas._thresholds.get("afr"), (15.5, 30.0))
                self.assertEqual(w_scale._canvas._alert_thresholds, (12.0, 14.8))
                for wid in (
                    "w-afr-between",
                    "w-afr-all",
                    "w-bars-all",
                    "w-table-all",
                    "w-scale-outside",
                    "w-plot-range",
                ):
                    img = _render_to_image(canvas.card(wid))
                    self.assertFalse(img.isNull())

                # WidgetEditorDialog: range inputs toggle, validation, ALL mode roundtrip.
                catalog = win.controller.catalog
                assert catalog is not None
                wed = WidgetEditorDialog(
                    widget=w_bars.spec,
                    catalog=catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                self.assertEqual(wed.alert_mode_combo.currentData(), "all")
                self.assertFalse(wed.alert_val_max_edit.isVisibleTo(wed))

                between_idx = wed.alert_op_combo.findData("between")
                self.assertGreaterEqual(between_idx, 0)
                wed.alert_op_combo.setCurrentIndex(between_idx)
                self.assertTrue(wed.alert_val_max_edit.isVisibleTo(wed))

                # Reject inverted range (min > max).
                before_count = len(wed._alerts)
                wed.alert_val_edit.setText("30")
                wed.alert_val_max_edit.setText("15.5")
                wed._add_alert()
                self.assertEqual(len(wed._alerts), before_count)
                self.assertTrue(bool(wed.error_label.text()))

                # Add valid outside range rule and save.
                outside_idx = wed.alert_op_combo.findData("outside")
                wed.alert_op_combo.setCurrentIndex(outside_idx)
                wed.alert_val_edit.setText("12.0")
                wed.alert_val_max_edit.setText("14.8")
                wed._add_alert()
                self.assertEqual(len(wed._alerts), before_count + 1)
                self.assertEqual(wed.error_label.text(), "")
                self.assertIn("outside 12.0..14.8", wed.alerts_list.item(before_count).text())

                wed._on_save()
                self.assertIsNotNone(wed.result_spec)
                assert wed.result_spec is not None
                self.assertEqual(wed.result_spec.alert_mode, "all")
                self.assertIn(
                    AlertRule(
                        wed.result_spec.ids[0],
                        "outside",
                        "12.0",
                        "14.8",
                    ),
                    wed.result_spec.alerts,
                )
                wed.close()

                # Removing all rules drops alert_mode; switching to a non-alert type drops both.
                wed_clear = WidgetEditorDialog(
                    widget=w_bars.spec,
                    catalog=catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                while wed_clear._alerts:
                    wed_clear.alerts_list.setCurrentRow(0)
                    wed_clear._remove_alert()
                wed_clear._on_save()
                assert wed_clear.result_spec is not None
                self.assertNotIn("alerts", wed_clear.result_spec.options)
                self.assertNotIn("alert_mode", wed_clear.result_spec.options)
                wed_clear.close()

                wed_timers = WidgetEditorDialog(
                    widget=w_bars.spec,
                    catalog=catalog,
                    widget_registry=win.widget_registry,
                    colors={},
                    theme=win.theme,
                    parent=win,
                )
                timers_idx = wed_timers.type_combo.findData("timers")
                self.assertGreaterEqual(timers_idx, 0)
                wed_timers.type_combo.setCurrentIndex(timers_idx)
                wed_timers._on_save()
                assert wed_timers.result_spec is not None
                self.assertNotIn("alerts", wed_timers.result_spec.options)
                self.assertNotIn("alert_mode", wed_timers.result_spec.options)
                wed_timers.close()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_widget_table_headers_use_darker_card_surface_without_affecting_dialogs(self) -> None:
        ws = Workspace(
            version=1,
            active_tab_id="tab-hdr",
            tabs=(
                TabSpec(
                    id="tab-hdr",
                    name="Header Check",
                    widgets=(
                        WidgetSpec(
                            id="w-table",
                            type="table",
                            title="Fuel Live Check",
                            ids=("stft_pct", "ltft_pct", "afr"),
                            x=0,
                            y=0,
                            w=14,
                            h=8,
                            options={"paired": True},
                        ),
                    ),
                ),
            ),
            virtuals=presets.default_virtuals(),
        )
        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(_make_plan(Path(td) / "settings.json", demo=False))
            try:
                win.resize(960, 540)
                win.show()
                win.commit_workspace(ws)
                table_card = win.workspace_area.canvas.card("w-table")
                assert isinstance(table_card, ChannelTableWidgetCard)
                catalog = win.controller.catalog
                assert catalog is not None

                # Top-level dialog table (parent=window) and card-parented dialog table
                # (matching ROM dialogs parented to a WidgetCardBase) must keep native Fusion
                # headers untouched.
                colors_dlg = ColorsDialog(
                    workspace=win.workspace,
                    catalog=catalog,
                    theme=win.theme,
                    parent=win,
                )
                colors_dlg.resize(520, 240)
                colors_dlg.show()

                child_dlg = QDialog(table_card)
                child_tbl = QTableWidget(1, 2, child_dlg)
                child_tbl.setHorizontalHeaderLabels(["Param", "Value"])
                child_tbl.setColumnWidth(0, 140)
                child_tbl.setColumnWidth(1, 120)
                QVBoxLayout(child_dlg).addWidget(child_tbl)
                child_dlg.resize(320, 140)
                child_dlg.show()

                try:
                    for theme_name, expected_bg, expected_edge in (
                        ("dark", "#000000", "#2e2e2e"),
                        ("day", "#ffffff", "#d0d0d0"),
                    ):
                        with self.subTest(theme=theme_name):
                            win.apply_theme_name(theme_name, ui_scale=1.0, force=True)
                            win._paint_tick()
                            self.app.processEvents()

                            hdr = table_card.table.horizontalHeader()
                            self.assertTrue(hdr.isVisible())
                            # Shrink columns slightly so both section and empty area are rendered.
                            table_card.table.setColumnWidth(0, 120)
                            table_card.table.setColumnWidth(1, 48)
                            table_card.table.setColumnWidth(2, 48)
                            table_card.table.setColumnWidth(3, 44)
                            self.app.processEvents()

                            hdr_img = hdr.grab().toImage()
                            dpr = hdr_img.devicePixelRatio()
                            mid_y = round((hdr.height() // 2) * dpr)
                            bot_y = hdr_img.height() - 1
                            # Sample background inside the first section (well right of "Signal").
                            sec_x = round(90 * dpr)
                            self.assertEqual(hdr_img.pixelColor(sec_x, mid_y).name(), expected_bg)
                            self.assertEqual(hdr_img.pixelColor(sec_x, bot_y).name(), expected_edge)

                            # Sample empty header area to the right of the last column if present.
                            used_w = sum(
                                table_card.table.columnWidth(c)
                                for c in range(table_card.table.columnCount())
                            )
                            if hdr.width() > used_w + 16:
                                empty_x = round((used_w + 8) * dpr)
                                self.assertEqual(
                                    hdr_img.pixelColor(empty_x, mid_y).name(), expected_bg
                                )
                                self.assertEqual(
                                    hdr_img.pixelColor(empty_x, bot_y).name(), expected_edge
                                )

                            # Dialog tables must NOT receive the widget-card flat header fill.
                            for dlg_name, dlg_hdr in (
                                ("ColorsDialog", colors_dlg.table.horizontalHeader()),
                                ("CardParentedDialog", child_tbl.horizontalHeader()),
                            ):
                                dlg_img = dlg_hdr.grab().toImage()
                                dlg_dpr = dlg_img.devicePixelRatio()
                                sample_x = round(max(60, dlg_hdr.sectionSize(0) - 16) * dlg_dpr)
                                sample_y = round((dlg_hdr.height() // 2) * dlg_dpr)
                                dlg_px = dlg_img.pixelColor(sample_x, sample_y)
                                if theme_name == "dark":
                                    self.assertGreater(
                                        dlg_px.lightness(),
                                        32,
                                        f"{dlg_name} header unexpectedly darkened: {dlg_px.name()}",
                                    )
                                else:
                                    self.assertNotEqual(
                                        dlg_px.name(),
                                        expected_bg,
                                        f"{dlg_name} header unexpectedly flattened in day theme",
                                    )
                    win.apply_theme_name("dark", ui_scale=1.0, force=True)
                    self.app.processEvents()
                finally:
                    child_dlg.close()
                    child_dlg.deleteLater()
                    colors_dlg.close()
                    colors_dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_widget_table_header_borders_align_on_hidpi_and_tiny_rects(self) -> None:
        from nulz.qt_ui.card_base import WidgetCardBase
        from nulz.qt_ui.theme import apply_theme

        apply_theme(self.app, "dark")
        card = WidgetCardBase(
            WidgetSpec(id="w-hi", type="custom", title="HiDPI", ids=(), x=0, y=0, w=8, h=6)
        )
        tbl = QTableWidget(2, 2, card.body)
        QVBoxLayout(card.body).addWidget(tbl)
        card.resize(240, 120)
        card.show()
        self.app.processEvents()
        try:
            style = self.app.style()
            h_hdr = tbl.horizontalHeader()
            v_hdr = tbl.verticalHeader()

            # HiDPI (1.5x / 2.0x): edge must sit flush on the outermost physical pixel.
            for dpr in (1.0, 1.5, 2.0):
                lw, lh = 40, 20
                pw, ph = round(lw * dpr), round(lh * dpr)
                img = QImage(pw, ph, QImage.Format.Format_ARGB32)
                img.setDevicePixelRatio(dpr)
                img.fill(0)
                p = QPainter(img)
                opt = QStyleOptionHeader()
                opt.initFrom(h_hdr)
                opt.rect = QRect(0, 0, lw, lh)
                opt.orientation = Qt.Orientation.Horizontal
                opt.position = QStyleOptionHeader.SectionPosition.Beginning
                style.drawControl(QStyle.ControlElement.CE_HeaderSection, opt, p, h_hdr)
                p.end()
                self.assertEqual(img.pixelColor(pw // 2, ph - 1).name(), "#2e2e2e")
                self.assertEqual(img.pixelColor(pw - 1, ph // 2).name(), "#252525")

                empty_img = QImage(pw, ph, QImage.Format.Format_ARGB32)
                empty_img.setDevicePixelRatio(dpr)
                empty_img.fill(0)
                ep = QPainter(empty_img)
                eopt = QStyleOption()
                eopt.initFrom(h_hdr)
                eopt.rect = QRect(0, 0, lw, lh)
                style.drawControl(QStyle.ControlElement.CE_HeaderEmptyArea, eopt, ep, h_hdr)
                ep.end()
                self.assertEqual(empty_img.pixelColor(pw // 2, ph - 1).name(), "#2e2e2e")

            # Tiny rects (<= 2px): internal separator must not overwrite the outer edge pixel.
            h_tiny = QImage(4, 2, QImage.Format.Format_ARGB32)
            h_tiny.fill(0)
            hp = QPainter(h_tiny)
            hopt = QStyleOptionHeader()
            hopt.initFrom(h_hdr)
            hopt.rect = QRect(0, 0, 4, 2)
            hopt.orientation = Qt.Orientation.Horizontal
            hopt.position = QStyleOptionHeader.SectionPosition.Beginning
            style.drawControl(QStyle.ControlElement.CE_HeaderSection, hopt, hp, h_hdr)
            hp.end()
            self.assertEqual(h_tiny.pixelColor(3, 1).name(), "#2e2e2e")

            v_tiny = QImage(2, 4, QImage.Format.Format_ARGB32)
            v_tiny.fill(0)
            vp = QPainter(v_tiny)
            vopt = QStyleOptionHeader()
            vopt.initFrom(v_hdr)
            vopt.rect = QRect(0, 0, 2, 4)
            vopt.orientation = Qt.Orientation.Vertical
            vopt.position = QStyleOptionHeader.SectionPosition.Beginning
            style.drawControl(QStyle.ControlElement.CE_HeaderSection, vopt, vp, v_hdr)
            vp.end()
            self.assertEqual(v_tiny.pixelColor(1, 3).name(), "#2e2e2e")
        finally:
            card.close()
            card.deleteLater()
            self.app.processEvents()

    def test_widget_card_drag_move_and_channel_drop_sequence(self) -> None:
        ws = Workspace(
            version=1,
            active_tab_id="tab-dnd",
            tabs=(
                TabSpec(
                    id="tab-dnd",
                    name="Plot DnD",
                    widgets=(
                        WidgetSpec(
                            id="w-plot",
                            type="plot",
                            title="Plot",
                            ids=("engine_rpm", "coolant_temp_c"),
                            x=0,
                            y=0,
                            w=16,
                            h=12,
                            options={"panes": [["engine_rpm"], ["coolant_temp_c"]]},
                        ),
                    ),
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(_make_plan(Path(td) / "settings.json", demo=False))
            try:
                win.resize(960, 600)
                win.show()
                win.commit_workspace(ws)
                win._paint_tick()
                self.app.processEvents()

                plot_card = win.workspace_area.canvas.card("w-plot")
                assert isinstance(plot_card, TimePlotWidgetCard)

                dropped: list[tuple[str, str, QPoint]] = []
                plot_card.channel_dropped.connect(
                    lambda wid, ch, pos: dropped.append((wid, ch, QPoint(pos)))
                )
                target_pt = QPoint(plot_card.width() // 2, (plot_card.height() * 3) // 4)
                btns = Qt.MouseButton.LeftButton
                mods = Qt.KeyboardModifier.NoModifier

                # Unrelated MIME data must remain ignored on enter and move.
                plain_mime = QMimeData()
                plain_mime.setText("not-a-channel")
                plain_enter = QDragEnterEvent(
                    target_pt, Qt.DropAction.CopyAction, plain_mime, btns, mods
                )
                self.app.sendEvent(plot_card, plain_enter)
                self.assertFalse(plain_enter.isAccepted())
                plain_move = QDragMoveEvent(
                    target_pt, Qt.DropAction.CopyAction, plain_mime, btns, mods
                )
                self.app.sendEvent(plot_card, plain_move)
                self.assertFalse(plain_move.isAccepted())

                # Full enter -> move -> drop sequence with CHANNEL_MIME_TYPE succeeds and routes
                # into the targeted sub-pane.
                chan_mime = QMimeData()
                chan_mime.setData(CHANNEL_MIME_TYPE, b"afr")
                enter_ev = QDragEnterEvent(
                    target_pt, Qt.DropAction.CopyAction, chan_mime, btns, mods
                )
                self.app.sendEvent(plot_card, enter_ev)
                self.assertTrue(enter_ev.isAccepted())

                move_ev = QDragMoveEvent(target_pt, Qt.DropAction.CopyAction, chan_mime, btns, mods)
                self.app.sendEvent(plot_card, move_ev)
                self.assertTrue(move_ev.isAccepted())

                drop_ev = QDropEvent(
                    QPointF(target_pt), Qt.DropAction.CopyAction, chan_mime, btns, mods
                )
                self.app.sendEvent(plot_card, drop_ev)
                self.assertTrue(drop_ev.isAccepted())

                self.assertEqual(len(dropped), 1)
                self.assertEqual(dropped[0][0], "w-plot")
                self.assertEqual(dropped[0][1], "afr")
                self.assertEqual(dropped[0][2], target_pt)

                updated = next(w for w in win.workspace.tabs[0].widgets if w.id == "w-plot")
                self.assertIn("afr", updated.ids)
                self.assertEqual(
                    updated.options["panes"], [["engine_rpm"], ["coolant_temp_c", "afr"]]
                )
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_channel_table_expands_long_status_values_and_cleans_paired_zero_suffix(self) -> None:
        from PySide6.QtGui import QFontMetricsF

        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.qt_ui.grid import WidgetRenderContext
        from nulz.qt_ui.widgets.channel_table_delegate import _clean_paired_label

        # Paired label helper strips bank suffixes and trailing 0/1 channel indices.
        self.assertEqual(_clean_paired_label("Injection calc 0", "injection"), "Injection calc")
        self.assertEqual(
            _clean_paired_label("Throttle target channel 0", "throttle_target_channel"),
            "Throttle target channel",
        )
        self.assertEqual(_clean_paired_label("AFR Bank 1", "afr"), "AFR")
        self.assertEqual(_clean_paired_label("STFT B1", "stft"), "STFT")
        self.assertEqual(_clean_paired_label("APP 1", "app"), "APP")
        self.assertEqual(_clean_paired_label("Bank 1", "fallback"), "fallback")

        cat = ChannelCatalog(
            (
                ChannelSpec(
                    key="knock_surface_state",
                    label="Knock surface state",
                    group="Ignition",
                    unit="",
                    numeric=False,
                ),
                ChannelSpec(
                    key="launch_reason",
                    label="Launch Control reason",
                    group="Launch",
                    unit="",
                    numeric=False,
                ),
                ChannelSpec(
                    key="ascd_button",
                    label="ASCD button",
                    group="Switches",
                    unit="",
                    numeric=False,
                ),
                ChannelSpec(
                    key="injection_0",
                    label="Injection calc 0",
                    group="Fuel",
                    unit="ms",
                    digits=2,
                ),
                ChannelSpec(
                    key="injection_1",
                    label="Injection calc 1",
                    group="Fuel",
                    unit="ms",
                    digits=2,
                ),
            )
        )

        with tempfile.TemporaryDirectory() as td:
            win = DashboardMainWindow(_make_plan(Path(td) / "settings.json", demo=False))
            try:
                win.controller.model.set_value("knock_surface_state", "HIGH_DETONATION")
                win.controller.model.set_value("launch_reason", "PEDAL_NOT_DEPRESSED")
                win.controller.model.set_value("ascd_button", "RELEASED")
                win.controller.model.set_value("injection_0", 2.45)
                win.controller.model.set_value("injection_1", 2.48)

                ctx = WidgetRenderContext(
                    controller=win.controller,
                    catalog=cat,
                    theme=win.theme,
                    colors={},
                    replay_active=False,
                )

                # 1) Headerless status table refreshed while narrow, then expanded to wide card:
                # Value column must recover and fit every long status string without clipping.
                status_card = ChannelTableWidgetCard(
                    WidgetSpec(
                        id="w-status-table",
                        type="table",
                        title="Knock & Launch/Map",
                        ids=("knock_surface_state", "launch_reason", "ascd_button"),
                        x=0,
                        y=0,
                        w=10,
                        h=6,
                        options={},
                    )
                )
                status_card.resize(130, 180)
                status_card.show()
                self.app.processEvents()
                status_card.refresh(ctx)

                status_card.resize(520, 220)
                self.app.processEvents()
                val_fm = QFontMetricsF(status_card._val_font)
                val_col_w = status_card.table.columnWidth(1)
                for text in ("HIGH_DETONATION", "PEDAL_NOT_DEPRESSED", "RELEASED"):
                    self.assertGreaterEqual(
                        val_col_w,
                        val_fm.horizontalAdvance(text) + 12.0,
                        f"Value column ({val_col_w}px) too narrow for {text!r}",
                    )
                self.assertGreater(status_card.table.columnWidth(0), 120)
                status_card.close()
                status_card.deleteLater()

                # 2) Paired table strips trailing " 0" from injection_0 / injection_1.
                paired_card = ChannelTableWidgetCard(
                    WidgetSpec(
                        id="w-paired-inj",
                        type="table",
                        title="Bank 1 / Bank 2 Fueling",
                        ids=("injection_0", "injection_1"),
                        x=0,
                        y=0,
                        w=10,
                        h=5,
                        options={"paired": True},
                    )
                )
                paired_card.resize(420, 160)
                paired_card.refresh(ctx)
                self.assertEqual(paired_card.table.rowCount(), 1)
                item0 = paired_card.table.item(0, 0)
                self.assertIsNotNone(item0)
                assert item0 is not None
                self.assertEqual(item0.text(), "Injection calc")
                paired_card.deleteLater()

                # 3) Header-visible table shown BEFORE first refresh() must not falsely flag
                # columns as user-resized, and narrow multi-column layout must not overflow vp_w.
                trend_card = ChannelTableWidgetCard(
                    WidgetSpec(
                        id="w-trend-table",
                        type="table",
                        title="Status With Trend",
                        ids=("knock_surface_state", "launch_reason", "ascd_button"),
                        x=0,
                        y=0,
                        w=10,
                        h=6,
                        options={"history": True},
                    )
                )
                trend_card.resize(520, 220)
                trend_card.show()
                self.app.processEvents()
                trend_card.refresh(ctx)
                self.app.processEvents()
                self.assertEqual(trend_card._user_resized_cols, set())
                self.assertGreaterEqual(
                    trend_card.table.columnWidth(1),
                    val_fm.horizontalAdvance("PEDAL_NOT_DEPRESSED") + 12.0,
                )

                # Switching catalog instance (e.g. unit switch) keeps _desired_signal_w intact.
                cat_imp = ChannelCatalog(
                    (
                        ChannelSpec(
                            key="knock_surface_state",
                            label="Knock surface state",
                            group="Ignition",
                            unit="",
                            numeric=False,
                        ),
                        ChannelSpec(
                            key="launch_reason",
                            label="Launch Control reason",
                            group="Launch",
                            unit="",
                            numeric=False,
                        ),
                        ChannelSpec(
                            key="ascd_button",
                            label="ASCD button",
                            group="Switches",
                            unit="",
                            numeric=False,
                        ),
                    )
                )
                sig_w_before = trend_card._desired_signal_w
                self.assertGreater(sig_w_before, 80)
                trend_card.refresh(
                    WidgetRenderContext(
                        controller=win.controller,
                        catalog=cat_imp,
                        theme=win.theme,
                        colors={},
                        replay_active=False,
                    )
                )
                self.assertEqual(trend_card._desired_signal_w, sig_w_before)
                trend_card.close()
                trend_card.deleteLater()

                # 4) Narrow 8-column table respects minimumSectionSize without exceeding viewport.
                wide_cols_card = ChannelTableWidgetCard(
                    WidgetSpec(
                        id="w-all-cols",
                        type="table",
                        title="All Columns Narrow",
                        ids=("injection_0", "injection_1"),
                        x=0,
                        y=0,
                        w=8,
                        h=5,
                        options={"paired": True, "minMax": True, "mean": True, "history": True},
                    )
                )
                wide_cols_card.resize(292, 160)
                wide_cols_card.show()
                self.app.processEvents()
                wide_cols_card.refresh(ctx)
                self.app.processEvents()
                total_w = sum(
                    wide_cols_card.table.columnWidth(c)
                    for c in range(wide_cols_card.table.columnCount())
                )
                self.assertLessEqual(total_w, wide_cols_card.table.viewport().width())
                wide_cols_card.close()
                wide_cols_card.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_combined_bars_per_channel_bounds_mixed_unit_header_and_adaptive_labels(self) -> None:
        from PySide6.QtGui import QColor, QFontMetricsF

        from nulz.qt_ui.widgets.bars import _BarItem, _BarsCanvas, _BarsState, _mono_font

        canvas = _BarsCanvas()
        try:
            # 1) Tiny negative deltas & negative-only vacuum must not saturate 100% bar width.
            mixed_items = (
                _BarItem(
                    key="delta_v",
                    label="O2 Bank Delta",
                    unit="V",
                    digits=2,
                    value=-0.02,
                    color=QColor("#4cc9f0"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
                _BarItem(
                    key="delta_trim",
                    label="Trim Bank Delta",
                    unit="%",
                    digits=2,
                    value=-0.63,
                    color=QColor("#f72585"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
                _BarItem(
                    key="delta_afr",
                    label="AFR Bank Delta",
                    unit="AFR",
                    digits=2,
                    value=-0.12,
                    color=QColor("#72efdd"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
                _BarItem(
                    key="manifold_gauge",
                    label="Manifold Gauge",
                    unit="kPa",
                    digits=1,
                    value=-77.3,
                    color=QColor("#ffd166"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
            )
            canvas.set_state(
                _BarsState(
                    items=mixed_items,
                    orientation="horizontal",
                    scale_mode="per-channel",
                    fixed_min=0.0,
                    fixed_max=100.0,
                )
            )
            for item, max_frac in (
                (mixed_items[0], 0.05),
                (mixed_items[1], 0.08),
                (mixed_items[2], 0.08),
                (mixed_items[3], 0.45),
            ):
                lo, hi = canvas._bounds_for(item, (0.0, 1.0))
                self.assertLess(lo, 0.0)
                self.assertGreater(hi, 0.0)
                assert item.value is not None
                fill_frac = abs(item.value) / (hi - lo)
                self.assertLess(
                    fill_frac,
                    max_frac,
                    f"{item.key} filled {fill_frac:.2%} of track (bounds {lo}..{hi})",
                )

            # 2) Canonical display units like kPa(g) and psig normalize via nulz.units.
            gauge_items = (
                _BarItem(
                    key="boost_kpag",
                    label="Boost Gauge",
                    unit="kPa(g)",
                    digits=1,
                    value=-0.50,
                    color=QColor("#4cc9f0"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
                _BarItem(
                    key="boost_psig",
                    label="Boost PSI",
                    unit="psig",
                    digits=2,
                    value=-0.20,
                    color=QColor("#72efdd"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
            )
            canvas.set_state(
                _BarsState(
                    items=gauge_items,
                    orientation="horizontal",
                    scale_mode="per-channel",
                    fixed_min=0.0,
                    fixed_max=100.0,
                )
            )
            self.assertEqual(canvas._bounds_for(gauge_items[0], (0.0, 1.0)), (-100.0, 100.0))
            self.assertEqual(canvas._bounds_for(gauge_items[1], (0.0, 1.0)), (-15.0, 15.0))
            self.assertEqual(canvas._format_scale_label((0.0, 1.0)), "Per-ch")

            # 3) Mixed-unit Per-ch header omits the single-unit suffix; uniform units keep it.
            canvas.set_state(
                _BarsState(
                    items=mixed_items,
                    orientation="horizontal",
                    scale_mode="per-channel",
                    fixed_min=0.0,
                    fixed_max=100.0,
                )
            )
            self.assertEqual(canvas._format_scale_label((0.0, 1.0)), "Per-ch")

            uniform_items = (
                _BarItem(
                    key="oil_p",
                    label="Oil Pressure",
                    unit="kPa",
                    digits=1,
                    value=320.0,
                    color=QColor("#4cc9f0"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
                _BarItem(
                    key="fuel_p",
                    label="Fuel Pressure",
                    unit="kPa",
                    digits=1,
                    value=410.0,
                    color=QColor("#72efdd"),
                    inactive_page=None,
                    alert_thresholds=(),
                    alerted=False,
                ),
            )
            canvas.set_state(
                _BarsState(
                    items=uniform_items,
                    orientation="horizontal",
                    scale_mode="per-channel",
                    fixed_min=0.0,
                    fixed_max=100.0,
                )
            )
            self.assertEqual(canvas._format_scale_label((0.0, 1.0)), "Per-ch kPa")

            # 3) Wide horizontal cards expand label width past 130px so long names do not clip.
            fm = QFontMetricsF(_mono_font(10, bold=False))
            long_labels = ("Accelerator pedal 0x05", "Throttle target channel 0")
            needed = max(fm.horizontalAdvance(lbl) for lbl in long_labels) + 4.0
            wide_lbl_w = canvas._horizontal_label_width(540.0, 54.0, needed)
            self.assertGreaterEqual(wide_lbl_w, needed)
            self.assertGreater(wide_lbl_w, 130.0)
            # Narrow cards still keep generous bar track width instead of letting label consume it.
            narrow_lbl_w = canvas._horizontal_label_width(220.0, 54.0, needed)
            self.assertLessEqual(narrow_lbl_w, 220.0 * 0.40)

            # Render both wide and narrow horizontal cards onto QImage to exercise QPainter paths.
            canvas.resize(540, 160)
            img = _render_to_image(canvas)
            self.assertFalse(img.isNull())
        finally:
            canvas.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
