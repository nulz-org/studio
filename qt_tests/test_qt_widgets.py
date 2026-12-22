"""Offscreen PySide6 tests covering all 6 QPainter telemetry widgets and editors."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from nulz import cli, model, presets
from nulz.channels import AlertRule
from nulz.qt_ui.dialogs import (
    ColorPickerDialog,
    ColorsDialog,
    VirtualsDialog,
    WidgetEditorDialog,
)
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


if __name__ == "__main__":
    unittest.main()
