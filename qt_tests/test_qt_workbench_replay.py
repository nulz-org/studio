"""Offscreen PySide6 tests for replay, canvas scrolling, sparklines, polylines, and FPS HUD."""

from __future__ import annotations

import tempfile
import unittest
from array import array
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap

from nulz import channels, model, recording
from nulz.events import SeriesWindow, SparklineData
from nulz.qt_ui.dialogs import (
    EventsDialog,
    ExportLoopDialog,
    PresetsDialog,
    ProtocolInfoDialog,
    SettingsDialog,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.widgets.number_scale import _NumberScaleCanvas
from nulz.qt_ui.widgets.time_plot import _draw_crisp_polyline, _TimePlotCanvas
from nulz.replay import ReplayProgress
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtWorkbenchReplayAndWidgetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_core_dialogs_replay_bar_and_settings_memory_only_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "settings.json"
            mlg_path = root / "run.mlg"

            # Create a small MLG with a manual marker for Replay + Events + ExportLoop.
            gen = model.DemoGenerator()
            src_model = model.TelemetryModel()
            base_channels = channels.universal_channels()
            rec = recording.TelemetryMlgRecorder(
                mlg_path,
                1_776_000_000,
                channels=base_channels,
            )
            for tick in range(1, 12):
                elapsed = (tick - 1) * 0.1
                snap = gen.next_snapshot(timestamp=elapsed, received_monotonic=elapsed)
                src_model.ingest_snapshot(snap, now=elapsed)
                rec.append(src_model, elapsed)
                if tick == 5:
                    rec.append_marker("WOT Start", elapsed + 0.02)
            rec.close()

            win = DashboardMainWindow(make_plan(settings_path))
            try:
                # SettingsDialog live preview & revert on Cancel, then Apply with 60 Hz.
                dlg = SettingsDialog(
                    theme="dark",
                    ui_rate=30,
                    channel="PCAN_USBBUS1",
                    ack=True,
                    demo=False,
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
                    ack=False,
                    demo=True,
                    record_trc=True,
                    parent=win,
                )
                dlg2.fps_check.setChecked(True)
                dlg2._on_apply()
                self.assertIsNotNone(dlg2.result_value)
                assert dlg2.result_value is not None
                self.assertEqual(dlg2.result_value.ui_rate, 60)
                self.assertEqual(dlg2.result_value.logs_dir, str(root / "logs"))
                self.assertTrue(dlg2.result_value.show_fps_overlay)
                self.assertEqual(dlg2.result_value.channel, "PCAN_USBBUS2")

                # Load replay and verify ReplayTransportBar + EventsDialog + ExportLoopDialog.
                win.controller.start_replay(mlg_path)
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
                self.assertIn("Engine speed", csv_out.read_text(encoding="utf-8").splitlines()[0])

                # ProtocolInfoDialog and PresetsDialog instantiate cleanly.
                for dialog in (
                    ProtocolInfoDialog(
                        win.controller, channel="PCAN_USBBUS1", ack=True, parent=win
                    ),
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

    def test_replay_loading_bar_cancel_and_viewport_culling_on_scroll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                w_top = WidgetSpec(
                    id="w-top",
                    type="instrument",
                    title="RPM",
                    ids=("engine_rpm",),
                    x=0,
                    y=0,
                    w=8,
                    h=4,
                )
                w_far = WidgetSpec(
                    id="w-far",
                    type="instrument",
                    title="Coolant",
                    ids=("coolant_temp_c",),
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
                assert top_card is not None
                assert far_card is not None
                top_calls = [0]
                far_calls = [0]
                orig_top = top_card.refresh
                orig_far = far_card.refresh

                def _spy_top(ctx: Any) -> None:
                    top_calls[0] += 1
                    orig_top(ctx)

                def _spy_far(ctx: Any) -> None:
                    far_calls[0] += 1
                    orig_far(ctx)

                top_card.refresh = _spy_top  # type: ignore[method-assign]
                far_card.refresh = _spy_far  # type: ignore[method-assign]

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

        def _set_plot_state(t_end: float, latest_val: str) -> None:
            canvas.set_state(
                window=make_win(t_end),
                latest={"afr": latest_val},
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
        _set_plot_state(100.0, "14.50")
        canvas.grab()
        self.assertIsNotNone(canvas._bg_pixmap)
        self.assertIsNotNone(canvas._traces_pixmap)
        bg_id_before = id(canvas._bg_pixmap)
        first_t_end = canvas._traces_t_end
        assert first_t_end is not None
        self.assertAlmostEqual(first_t_end, 100.0, places=4)

        # Small forward shift uses incremental scroll path without rebuilding background.
        scroll_calls = [0]
        full_calls = [0]
        orig_draw = canvas._draw_pane_traces

        def spy_draw(*args: Any, **kw: Any) -> Any:
            if kw.get("dirty_t_start") is not None:
                scroll_calls[0] += 1
            else:
                full_calls[0] += 1
            return orig_draw(*args, **kw)

        canvas._draw_pane_traces = spy_draw  # type: ignore[method-assign]
        _set_plot_state(100.2, "14.60")
        canvas.grab()
        self.assertEqual(id(canvas._bg_pixmap), bg_id_before)
        self.assertEqual(scroll_calls[0], 1)
        self.assertEqual(full_calls[0], 0)
        assert canvas._traces_t_end is not None
        self.assertGreater(canvas._traces_t_end, first_t_end)

        # Backward seek falls back cleanly to a full redraw.
        _set_plot_state(80.0, "14.50")
        canvas.grab()
        self.assertEqual(full_calls[0], 1)
        assert canvas._traces_t_end is not None
        self.assertAlmostEqual(canvas._traces_t_end, 80.0, places=4)
        canvas.close()
        canvas.deleteLater()
        self.app.processEvents()

    def test_number_card_sparkline_timed_bounds_hysteresis(self) -> None:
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
        assert canvas._held_spark_bounds is not None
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
        assert canvas._held_spark_bounds is not None
        lo2, hi2, shrink_since = canvas._held_spark_bounds
        self.assertEqual((lo2, hi2), (held_lo, held_hi))
        self.assertIsNotNone(shrink_since)
        canvas.close()
        canvas.deleteLater()
        self.app.processEvents()

    def test_crisp_polyline_renders_opaque_and_translucent_at_hidpi(self) -> None:
        pts = [QPointF(4.0, 20.0), QPointF(30.0, 10.0), QPointF(56.0, 22.0)]
        for dpr, col in (
            (1.0, QColor("#00c8ff")),
            (2.0, QColor("#22dd44")),
            (2.0, QColor(255, 160, 0, 128)),
        ):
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
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                win.resize(1200, 760)
                win.show()
                win.fps_overlay.show()
                self.app.processEvents()
                self.assertTrue(win.footer.isAncestorOf(win.fps_overlay))
                fps_global = win.fps_overlay.mapToGlobal(win.fps_overlay.rect().topLeft())
                scroll_bottom = win.workspace_area.scroll.mapToGlobal(
                    win.workspace_area.scroll.rect().bottomLeft()
                ).y()
                # Docked HUD sits inside the bottom QStatusBar below the scroll viewport.
                self.assertGreaterEqual(fps_global.y(), scroll_bottom - 2)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
