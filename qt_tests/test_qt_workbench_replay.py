"""Offscreen PySide6 tests for replay, canvas scrolling, sparklines, polylines, and FPS HUD."""

from __future__ import annotations

import math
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
from nulz.qt_ui.widgets.bars import CombinedBarsWidgetCard
from nulz.qt_ui.widgets.channel_table import ChannelTableWidgetCard
from nulz.qt_ui.widgets.number_scale import (
    NumberWidgetCard,
    ScaleWidgetCard,
    _NumberScaleCanvas,
)
from nulz.qt_ui.widgets.time_plot import TimePlotWidgetCard, _draw_crisp_polyline, _TimePlotCanvas
from nulz.qt_ui.widgets.timers import AccelTimersWidgetCard
from nulz.replay import ReplayProgress
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class _FakeClock:
    def __init__(self, now: float = 100.0, wall: float = 1_776_000_000.0) -> None:
        self._now = float(now)
        self._wall = float(wall)

    def monotonic(self) -> float:
        return self._now

    def wall_time(self) -> float:
        return self._wall

    def strftime(self, fmt: str) -> str:
        del fmt
        return "2026-12-01_00-00-00"

    def set(self, now: float) -> float:
        delta = float(now) - self._now
        self._now = float(now)
        self._wall += delta
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        self._wall += float(seconds)
        return self._now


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

    def test_time_plot_tail_decimation_cache_isolation_and_boundary_parity(self) -> None:
        # Dense 30s stream (1,500 samples > max_pts ~500) with sharp peaks & missing NaN values.
        base_t = [50.0 + i * 0.02 for i in range(4000)]
        base_v = [
            math.nan
            if (2520 <= i <= 2524)
            else (
                14.0
                + math.sin(i * 0.21) * 0.6
                + (0.55 if i % 23 == 0 else 0.0)
                - (0.45 if i % 31 == 0 else 0.0)
            )
            for i in range(4000)
        ]

        def make_win(t_end: float) -> SeriesWindow:
            t_start = t_end - 30.0
            i0 = max(0, int((t_start - 50.0) / 0.02))
            i1 = min(len(base_t), int((t_end - 50.0) / 0.02) + 1)
            return SeriesWindow(
                times=array("d", base_t[i0:i1]),
                series={"afr": array("d", base_v[i0:i1])},
                t_start=t_start,
                t_end=t_end,
                gaps=(),
            )

        def set_state(canvas: _TimePlotCanvas, win: SeriesWindow) -> None:
            canvas.set_state(
                window=win,
                latest={"afr": "14.20"},
                panes=(("afr",),),
                colors={"afr": QColor("#38bdf8")},
                labels={"afr": "AFR"},
                units={"afr": "AFR"},
                digits={"afr": 2},
                inactive={},
                thresholds={},
                y_mode="auto",
                replay_active=False,
                replay_pos=None,
                now_mono=100.0,
            )

        scroll_canvas = _TimePlotCanvas()
        full_canvas = _TimePlotCanvas()
        try:
            scroll_canvas.resize(800, 320)
            full_canvas.resize(800, 320)
            scroll_canvas.show()
            full_canvas.show()
            self.app.processEvents()

            # Initial full render populates _dec_cache for t_end=100.0.
            set_state(scroll_canvas, make_win(100.0))
            scroll_canvas.grab()
            self.assertEqual(len(scroll_canvas._dec_cache), 1)

            # Incremental scroll steps must use tail decimation and NEVER populate _dec_cache.
            last_win = make_win(100.0)
            for step in range(1, 9):
                last_win = make_win(100.0 + step * 0.08)
                set_state(scroll_canvas, last_win)
                scroll_canvas.grab()
                self.assertEqual(
                    scroll_canvas._dec_cache,
                    {},
                    f"incremental scroll step {step} must not store partial tail in _dec_cache",
                )

            # A subsequent full-window decimation on the same window returns all points.
            assert scroll_canvas._window is not None
            max_pts = max(32, min(640, int(scroll_canvas._pane_rects[0].width() * 0.7)))
            full_t, full_v = scroll_canvas._decimate_series(
                scroll_canvas._window,
                "afr",
                scroll_canvas._window.series["afr"],
                max_pts,
            )
            self.assertGreater(len(full_t), 200)
            self.assertEqual(len(full_t), len(full_v))
            self.assertIn(("afr", max_pts), scroll_canvas._dec_cache)

            # Compare pixel output of scrolled traces pixmap against fresh full redraw
            # rendered at the exact snapped _traces_t_end across the newly painted tail strip.
            assert scroll_canvas._traces_t_end is not None
            assert scroll_canvas._traces_pixmap is not None
            snapped_end = scroll_canvas._traces_t_end
            set_state(full_canvas, make_win(snapped_end))
            full_canvas.grab()
            assert full_canvas._traces_pixmap is not None

            img_scroll = scroll_canvas._traces_pixmap.toImage()
            img_full = full_canvas._traces_pixmap.toImage()
            self.assertEqual(img_scroll.size(), img_full.size())
            plot_rect = scroll_canvas._pane_rects[0]
            dpr = max(1.0, float(scroll_canvas.devicePixelRatioF()))
            x_right = min(img_scroll.width() - 1, int(plot_rect.right() * dpr))
            x_left = max(int(plot_rect.left() * dpr), x_right - int(80 * dpr))
            y_top = max(0, int(plot_rect.top() * dpr))
            y_bot = min(img_scroll.height(), int(plot_rect.bottom() * dpr))
            total_px = 0
            diff_px = 0
            for x in range(x_left, x_right):
                for y in range(y_top, y_bot):
                    total_px += 1
                    c1 = img_scroll.pixelColor(x, y)
                    c2 = img_full.pixelColor(x, y)
                    if (
                        abs(c1.alpha() - c2.alpha()) > 24
                        or abs(c1.red() - c2.red()) > 24
                        or abs(c1.green() - c2.green()) > 24
                        or abs(c1.blue() - c2.blue()) > 24
                    ):
                        diff_px += 1
            self.assertGreater(total_px, 100)
            # Subpixel AA at scrolled-vs-fresh clip join should match within < 1% of tail pixels.
            self.assertLess(diff_px / total_px, 0.01)
        finally:
            scroll_canvas.close()
            full_canvas.close()
            scroll_canvas.deleteLater()
            full_canvas.deleteLater()
            self.app.processEvents()

    def test_paint_tick_gating_deferred_cards_and_wall_clock_timers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                clock = _FakeClock(now=9.5)
                win.controller.clock = clock
                win.controller.model.clock = model.FrameClock(9.5)
                port = win.controller.allocate_source_port()
                win.controller._manual_source_active = True
                win.controller.set_source_status("connected", "test")
                self.assertTrue(win.controller.source_is_active())

                widgets = (
                    WidgetSpec(
                        id="w-num",
                        type="instrument",
                        title="RPM",
                        ids=("engine_rpm",),
                        x=0,
                        y=0,
                        w=7,
                        h=5,
                        options={"sparkline": True},
                    ),
                    WidgetSpec(
                        id="w-scale",
                        type="scale",
                        title="Scale RPM",
                        ids=("engine_rpm",),
                        x=7,
                        y=0,
                        w=7,
                        h=5,
                        options={"min": 0.0, "max": 8000.0},
                    ),
                    WidgetSpec(
                        id="w-bars",
                        type="bars",
                        title="Bars",
                        ids=("engine_rpm", "afr"),
                        x=14,
                        y=0,
                        w=7,
                        h=5,
                    ),
                    WidgetSpec(
                        id="w-table",
                        type="table",
                        title="Table",
                        ids=("engine_rpm", "afr"),
                        x=21,
                        y=0,
                        w=7,
                        h=5,
                        options={"extrema": True, "history": True},
                    ),
                    WidgetSpec(
                        id="w-plot",
                        type="plot",
                        title="Plot",
                        ids=("engine_rpm",),
                        x=0,
                        y=5,
                        w=18,
                        h=10,
                        options={"windowSeconds": 30.0},
                    ),
                    WidgetSpec(
                        id="w-timers",
                        type="timers",
                        title="Timers",
                        ids=(),
                        x=18,
                        y=5,
                        w=10,
                        h=10,
                        options={"ranges": [[0, 100]]},
                    ),
                )
                ws = Workspace(
                    version=win.workspace.version,
                    tabs=(TabSpec(id="tab-perf", name="Perf", widgets=widgets),),
                    active_tab_id="tab-perf",
                    virtuals=(),
                    colors={},
                    color_mode=win.workspace.color_mode,
                )
                win.commit_workspace(ws)
                win.resize(1280, 760)
                win.show()
                self.app.processEvents()

                canvas = win.workspace_area.canvas
                num_card = canvas.card("w-num")
                scale_card = canvas.card("w-scale")
                bars_card = canvas.card("w-bars")
                table_card = canvas.card("w-table")
                plot_card = canvas.card("w-plot")
                timers_card = canvas.card("w-timers")
                assert isinstance(num_card, NumberWidgetCard)
                assert isinstance(scale_card, ScaleWidgetCard)
                assert isinstance(bars_card, CombinedBarsWidgetCard)
                assert isinstance(table_card, ChannelTableWidgetCard)
                assert isinstance(plot_card, TimePlotWidgetCard)
                assert isinstance(timers_card, AccelTimersWidgetCard)

                def push(now_s: float, **vals: float) -> None:
                    clock.set(now_s)
                    port.post(
                        model.SnapshotRecord(
                            timestamp=now_s,
                            values=vals,
                            received_monotonic=now_s,
                            decoded=True,
                        )
                    )
                    win.controller.pump(now=now_s)
                    win._paint_tick()

                # Seed initial live sample at t=10.00 so all cards populate.
                push(10.00, engine_rpm=2000.0, afr=14.7, vehicle_speed_kmh=0.0)
                self.assertEqual(scale_card._canvas._value_text, "2000")
                self.assertEqual(num_card._canvas._value_text, "2000")

                # Spy on refresh_all and refresh_due.
                all_calls = [0]
                due_calls = [0]
                orig_all = canvas.refresh_all
                orig_due = canvas.refresh_due

                def spy_all(ctx: Any, *, visible_only: bool = True) -> None:
                    all_calls[0] += 1
                    orig_all(ctx, visible_only=visible_only)

                def spy_due(ctx: Any, now_mono: float, *, visible_only: bool = True) -> int:
                    due_calls[0] += 1
                    return orig_due(ctx, now_mono, visible_only=visible_only)

                canvas.refresh_all = spy_all  # type: ignore[method-assign]
                canvas.refresh_due = spy_due  # type: ignore[method-assign]

                # 1) When live/connected (want_fast=True) and unchanged with no pending deadlines,
                # _paint_tick skips both refresh_all and refresh_due.
                for dt in (0.016, 0.032, 0.048):
                    clock.set(10.00 + dt)
                    win._paint_tick()
                self.assertEqual(all_calls[0], 0)
                self.assertEqual(due_calls[0], 0)

                # 2) Push a burst sample inside the same 7.5 Hz / 5 Hz / 12 Hz throttle buckets:
                # cards that throttle must register a deadline and catch up once the bucket opens,
                # even if telemetry stops right after.
                push(10.04, engine_rpm=6500.0, afr=11.5, vehicle_speed_kmh=0.0)
                self.assertEqual(all_calls[0], 1)
                self.assertIsNotNone(scale_card.pending_refresh_deadline())
                self.assertIsNotNone(bars_card.pending_refresh_deadline())
                self.assertIsNotNone(num_card.pending_refresh_deadline())
                self.assertEqual(scale_card._canvas._value_text, "2000")  # throttled in bucket

                # Before any deadline expires (t=10.06), _paint_tick skips cleanly.
                clock.set(10.06)
                win._paint_tick()
                self.assertEqual(due_calls[0], 0)

                # At t=10.10 (> 10.00 + 1/12s), NumberWidgetCard's deferred sparkline catches up.
                prev_spark_at = num_card._last_spark_at
                clock.set(10.10)
                win._paint_tick()
                self.assertEqual(due_calls[0], 1)
                self.assertGreater(num_card._last_spark_at, prev_spark_at)

                # At t=10.15 (> 1/7.5s bucket), Scale and Bars catch up to 6500 RPM / 11.5 AFR.
                clock.set(10.15)
                win._paint_tick()
                self.assertEqual(scale_card._canvas._value_text, "6500")
                self.assertIsNone(scale_card.pending_refresh_deadline())
                self.assertIsNone(bars_card.pending_refresh_deadline())

                # At t=10.30 (> 0.25s stats / 0.20s table sparkline), Table catches up too.
                clock.set(10.30)
                win._paint_tick()
                self.assertIsNone(table_card.pending_refresh_deadline())

                # Once all deferred cards caught up, further idle ticks skip cleanly.
                all_before = all_calls[0]
                due_before = due_calls[0]
                clock.set(10.35)
                win._paint_tick()
                clock.set(10.40)
                win._paint_tick()
                self.assertEqual(all_calls[0], all_before)
                self.assertEqual(due_calls[0], due_before)

                # 3) Active RUNNING AccelTimersWidgetCard updates via view.runs/run_states without
                # new completed_groups, while static ticks avoid redundant refresh_due calls.
                push(10.45, engine_rpm=3000.0, afr=13.0, vehicle_speed_kmh=12.0)
                run_0_100 = win.controller.model.drive.acceleration.run("0-100")
                self.assertEqual(run_0_100.state, "running")
                self.assertIsNone(timers_card.pending_refresh_deadline())
                # Simulate elapsed advance without new completed_groups.
                assert run_0_100.now is not None
                run_0_100.now += 0.75
                clock.set(10.50)
                all_before = all_calls[0]
                win._paint_tick()
                self.assertGreater(all_calls[0], all_before)
                state_lbl = timers_card._rows["0-100"][1]
                self.assertEqual(state_lbl.text(), "0.75s")
                # Stopping the run transitions cleanly back to non-running.
                push(10.55, engine_rpm=900.0, afr=14.7, vehicle_speed_kmh=0.0)
                self.assertNotEqual(run_0_100.state, "running")

                # 4) _TimePlotCanvas 2.0s shrink_since hysteresis must trigger even when idle.
                push(11.00, engine_rpm=7500.0, afr=14.7, vehicle_speed_kmh=0.0)
                plot_card._canvas.grab()
                # Advance past 30s window so only quiet 1000 RPM remains in the plot window.
                push(45.00, engine_rpm=1000.0, afr=14.7, vehicle_speed_kmh=0.0)
                push(45.10, engine_rpm=1000.0, afr=14.7, vehicle_speed_kmh=0.0)
                plot_card._canvas.grab()
                held_before = plot_card._canvas._held_bounds.get(("engine_rpm",))
                assert held_before is not None
                self.assertGreater(held_before[1], 5000.0)
                shrink_since = held_before[2]
                assert shrink_since is not None
                deadline = plot_card.pending_refresh_deadline()
                assert deadline is not None
                self.assertAlmostEqual(deadline, shrink_since + 2.0, places=4)

                # Before 2.0s elapses, plot does NOT shrink.
                clock.set(46.00)
                win._paint_tick()
                plot_card._canvas.grab()
                held_mid = plot_card._canvas._held_bounds.get(("engine_rpm",))
                assert held_mid is not None
                self.assertEqual(held_mid[1], held_before[1])

                # Once 2.0s elapses with NO new telemetry, _paint_tick refreshes plot and shrinks Y.
                clock.set(47.20)
                win._paint_tick()
                plot_card._canvas.grab()
                held_after = plot_card._canvas._held_bounds.get(("engine_rpm",))
                assert held_after is not None
                self.assertLess(held_after[1], 2000.0)
                self.assertIsNone(held_after[2])
                self.assertIsNone(plot_card.pending_refresh_deadline())

                # 5) _sync_workspace_ui paints immediately and keeps _last_widget_paint_sig
                # synchronized (no redundant paint on the next idle tick), while non-last live
                # marker renames invalidate paint_sig and TimePlotWidgetCard._manual_markers_cache.
                from nulz.events import EventRecord

                m1 = EventRecord(
                    time=10.0, kind="Manual", label="M1", source="mlg", original_label="M1"
                )
                m2 = EventRecord(
                    time=20.0, kind="Manual", label="M2", source="mlg", original_label="M2"
                )
                win.controller._live_manual_markers = [m1, m2]
                win.controller.live_events = [m1, m2]
                win._paint_tick()
                self.assertEqual([m.label for m in plot_card._manual_markers_cache], ["M1", "M2"])
                renamed = win.controller.rename_marker(m1, "Pull Start")
                self.assertIsNotNone(renamed)
                all_before = all_calls[0]
                win._paint_tick()
                self.assertGreater(all_calls[0], all_before)
                self.assertEqual(
                    [m.label for m in plot_card._manual_markers_cache], ["Pull Start", "M2"]
                )
                all_before = all_calls[0]
                win._sync_workspace_ui()
                self.assertEqual(all_calls[0], all_before + 1)
                self.assertIsNotNone(win._last_widget_paint_sig)
                win._paint_tick()
                self.assertEqual(all_calls[0], all_before + 1)

                # When minimized, _sync_workspace_ui defers painting and leaves paint sig unset.
                win.setWindowState(win.windowState() | Qt.WindowState.WindowMinimized)
                self.assertTrue(win.isMinimized())
                win._sync_workspace_ui()
                self.assertEqual(all_calls[0], all_before + 1)
                self.assertIsNone(win._last_widget_paint_sig)
                win.setWindowState(Qt.WindowState.WindowNoState)
                win._paint_tick()
                self.assertEqual(all_calls[0], all_before + 2)
                self.assertIsNotNone(win._last_widget_paint_sig)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_hysteresis_clears_on_degenerate_windows_and_nan_sparkline_cache_hits(self) -> None:
        # 1) _TimePlotCanvas clears pending hysteresis when window becomes all-NaN.
        p_canvas = _TimePlotCanvas()
        n_canvas = _NumberScaleCanvas(mode="number")
        try:
            p_canvas.resize(400, 200)
            p_canvas.show()
            n_canvas.resize(240, 100)
            n_canvas.show()
            self.app.processEvents()

            def _set_plot(vals: array[float], now_s: float) -> None:
                p_canvas.set_state(
                    window=SeriesWindow(
                        times=array("d", (0.0, 10.0, 20.0, 30.0)),
                        series={"a": vals},
                        gaps=(),
                        t_start=0.0,
                        t_end=30.0,
                    ),
                    panes=(("a",),),
                    colors={"a": QColor("#38bdf8")},
                    labels={"a": "A"},
                    units={"a": "rpm"},
                    digits={"a": 0},
                    inactive={},
                    thresholds={},
                    y_mode="auto",
                    replay_active=False,
                    replay_pos=None,
                    now_mono=now_s,
                )

            _set_plot(array("d", (1000.0, 6000.0, 1000.0, 1000.0)), 10.0)
            p_canvas.grab()
            _set_plot(array("d", (1000.0, 1050.0, 1000.0, 1020.0)), 10.5)
            p_canvas.grab()
            self.assertIsNotNone(p_canvas.pending_hysteresis_deadline())
            _set_plot(array("d", (math.nan, math.nan, math.nan, math.nan)), 11.0)
            p_canvas.grab()
            self.assertIsNone(p_canvas.pending_hysteresis_deadline())

            # 1b) Tiny size (<= 24px) clears hysteresis so expired deadline cannot get stuck;
            # dual and normalized modes must not populate unused shared pane_keys in _held_bounds.
            _set_plot(array("d", (1000.0, 6000.0, 1000.0, 1000.0)), 12.0)
            p_canvas.grab()
            _set_plot(array("d", (1000.0, 1050.0, 1000.0, 1020.0)), 12.5)
            p_canvas.grab()
            self.assertIsNotNone(p_canvas.pending_hysteresis_deadline())
            p_canvas.resize(400, 20)
            self.app.processEvents()
            p_canvas.grab()
            self.assertIsNone(p_canvas.pending_hysteresis_deadline())
            self.assertFalse(p_canvas.has_expired_hysteresis(15.0))

            p_canvas.resize(400, 200)
            self.app.processEvents()
            for y_mode in ("dual", "normalized"):
                p_canvas.set_state(
                    window=SeriesWindow(
                        times=array("d", (0.0, 10.0, 20.0, 30.0)),
                        series={
                            "a": array("d", (1000.0, 6000.0, 1000.0, 1000.0)),
                            "b": array("d", (10.0, 20.0, 15.0, 12.0)),
                        },
                        gaps=(),
                        t_start=0.0,
                        t_end=30.0,
                    ),
                    panes=(("a", "b"),),
                    colors={"a": QColor("#38bdf8"), "b": QColor("#fbbf24")},
                    labels={"a": "A", "b": "B"},
                    units={"a": "rpm", "b": "psi"},
                    digits={"a": 0, "b": 1},
                    inactive={},
                    thresholds={},
                    y_mode=y_mode,
                    replay_active=False,
                    replay_pos=None,
                    now_mono=20.0,
                )
                p_canvas.grab()
                self.assertNotIn(("a", "b"), p_canvas._held_bounds)
                self.assertIn(("a",), p_canvas._held_bounds)
                self.assertIn(("b",), p_canvas._held_bounds)

            # 2) _NumberScaleCanvas clears pending hysteresis on hidden/tiny/degenerate sparklines,
            # and array('d') with leading/trailing NaN hits render & pixmap caches cleanly.
            sp_wide = SparklineData(
                times=array("d", (0.0, 10.0, 20.0, 30.0)),
                values=array("d", (math.nan, 0.0, 2000.0, math.nan)),
                t_start=0.0,
                t_end=30.0,
            )
            sp_narrow = SparklineData(
                times=array("d", (10.0, 20.0, 30.0, 40.0)),
                values=array("d", (math.nan, 100.0, 105.0, math.nan)),
                t_start=10.0,
                t_end=40.0,
            )
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=sp_wide,
                show_sparkline=True,
                inactive_page=None,
                alert_active=False,
                now_mono=10.0,
            )
            n_canvas.grab()
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=sp_narrow,
                show_sparkline=True,
                inactive_page=None,
                alert_active=False,
                now_mono=10.5,
            )
            n_canvas.grab()
            self.assertIsNotNone(n_canvas.pending_hysteresis_deadline())

            # Identical NaN-bounded array('d') must match _last_render_sig and _spark_key.
            prev_pm = n_canvas._spark_pixmap
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=SparklineData(
                    times=array("d", (10.0, 20.0, 30.0, 40.0)),
                    values=array("d", (math.nan, 100.0, 105.0, math.nan)),
                    t_start=10.0,
                    t_end=40.0,
                ),
                show_sparkline=True,
                inactive_page=None,
                alert_active=False,
                now_mono=10.6,
            )
            n_canvas.grab()
            self.assertIs(n_canvas._spark_pixmap, prev_pm)

            # Hiding sparkline clears stale hysteresis deadline immediately.
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=sp_narrow,
                show_sparkline=False,
                inactive_page=None,
                alert_active=False,
                now_mono=10.7,
            )
            self.assertIsNone(n_canvas.pending_hysteresis_deadline())

            # Degenerate (<2 finite samples) sparkline also clears hysteresis on paint.
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=sp_wide,
                show_sparkline=True,
                inactive_page=None,
                alert_active=False,
                now_mono=11.0,
            )
            n_canvas.grab()
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=sp_narrow,
                show_sparkline=True,
                inactive_page=None,
                alert_active=False,
                now_mono=11.5,
            )
            n_canvas.grab()
            self.assertIsNotNone(n_canvas.pending_hysteresis_deadline())
            n_canvas.set_data(
                value_text="100",
                numeric=100.0,
                unit="rpm",
                color=QColor("#38bdf8"),
                series=SparklineData(
                    times=array("d", (0.0, 10.0)),
                    values=array("d", (math.nan, 100.0)),
                    t_start=0.0,
                    t_end=30.0,
                ),
                show_sparkline=True,
                inactive_page=None,
                alert_active=False,
                now_mono=11.6,
            )
            n_canvas.grab()
            self.assertIsNone(n_canvas.pending_hysteresis_deadline())
        finally:
            p_canvas.close()
            n_canvas.close()
            p_canvas.deleteLater()
            n_canvas.deleteLater()
            self.app.processEvents()

    def test_deferred_sparkline_deadlines_exact_ieee754_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                clock = _FakeClock(now=1023.0)
                win.controller.clock = clock
                win.controller.model.clock = model.FrameClock(1023.0)
                port = win.controller.allocate_source_port()
                win.controller._manual_source_active = True
                win.controller.set_source_status("connected", "test")

                ws = Workspace(
                    version=win.workspace.version,
                    tabs=(
                        TabSpec(
                            id="main",
                            name="Main",
                            widgets=(
                                WidgetSpec(
                                    id="w-num",
                                    type="instrument",
                                    title="RPM",
                                    ids=("engine_rpm",),
                                    x=0,
                                    y=0,
                                    w=8,
                                    h=5,
                                    options={"sparkline": True},
                                ),
                                WidgetSpec(
                                    id="w-table",
                                    type="table",
                                    title="Table",
                                    ids=("engine_rpm", "afr"),
                                    x=8,
                                    y=0,
                                    w=12,
                                    h=6,
                                    options={"extrema": True, "history": True},
                                ),
                            ),
                        ),
                    ),
                    active_tab_id="main",
                    virtuals=(),
                    colors={},
                    color_mode=win.workspace.color_mode,
                )
                win.commit_workspace(ws)
                win.resize(1100, 700)
                win.show()
                win._paint_timer.stop()
                win._pump_timer.stop()
                self.app.processEvents()

                num_card = win.workspace_area.canvas.card("w-num")
                table_card = win.workspace_area.canvas.card("w-table")
                assert isinstance(num_card, NumberWidgetCard)
                assert isinstance(table_card, ChannelTableWidgetCard)
                gen = model.DemoGenerator()

                def _push(now_s: float) -> None:
                    clock.set(now_s)
                    snap = gen.next_snapshot(timestamp=now_s - 1023.0, received_monotonic=now_s)
                    port.post(snap)
                    win.controller.pump(now=now_s)

                # NumberWidgetCard at 1024.0: (1024.0 + 1/12) - 1024.0 < 1/12 in IEEE-754.
                _push(1024.0)
                win._paint_tick()
                self.assertEqual(num_card._last_spark_at, 1024.0)
                self.assertIsNone(num_card._spark_deferred_at)
                _push(1024.04)
                win._paint_tick()
                num_due = num_card._spark_deferred_at
                assert num_due is not None
                clock.set(num_due)
                win._paint_tick()
                self.assertIsNone(num_card._spark_deferred_at)

                # ChannelTableWidgetCard at 2048.0: (2048.0 + 0.20) - 2048.0 < 0.20 in IEEE-754.
                table_card._phase_offset = 0.10
                _push(2048.0)
                win._paint_tick()
                self.assertEqual(table_card._last_spark_at, 2048.0)
                self.assertIsNone(table_card._spark_deferred_at)
                _push(2048.12)
                win._paint_tick()
                table_due = table_card._spark_deferred_at
                assert table_due is not None
                clock.set(table_due)
                win._paint_tick()
                self.assertIsNone(table_card._spark_deferred_at)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
