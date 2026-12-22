"""Offscreen PySide6 tests covering all 6 QPainter telemetry widgets and editors."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from nulz import cli, model, presets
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


if __name__ == "__main__":
    unittest.main()
