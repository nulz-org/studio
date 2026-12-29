"""Offscreen Qt regression tests for immediate widget paint on tab switch and workspace sync."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from nulz import channels, model, recording
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.dialogs._settings_dialog_apply import GeneralSettingsValues
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.widgets.bars import CombinedBarsWidgetCard
from nulz.qt_ui.widgets.channel_table import ChannelTableWidgetCard
from nulz.qt_ui.widgets.number_scale import NumberWidgetCard, ScaleWidgetCard
from nulz.qt_ui.widgets.time_plot import TimePlotWidgetCard
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class _FakeClock:
    def __init__(self, now: float = 50.0, wall: float = 1_776_000_000.0) -> None:
        self._now = float(now)
        self._wall = float(wall)

    def monotonic(self) -> float:
        return self._now

    def wall_time(self) -> float:
        return self._wall

    def strftime(self, fmt: str) -> str:
        del fmt
        return "2026-12-01_00-00-00"

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        self._wall += float(seconds)
        return self._now


def _write_sample_mlg(mlg_path: Path) -> None:
    base_channels = channels.universal_channels()
    src_model = model.TelemetryModel()
    rec = recording.TelemetryMlgRecorder(
        mlg_path,
        1_776_000_000,
        channels=base_channels,
    )
    for idx in range(30):
        elapsed = idx * 0.1
        snap = model.SnapshotRecord(
            timestamp=elapsed,
            received_monotonic=elapsed,
            decoded=True,
            values={
                "engine_rpm": 1200.0 + idx * 150.0,
                "afr": 14.7 - idx * 0.08,
                "coolant_temp_c": 82.0 + idx * 0.2,
                "throttle_pct": 15.0 + idx * 2.0,
            },
        )
        src_model.ingest_snapshot(snap, now=elapsed)
        rec.append(src_model, elapsed)
    rec.close()


def _build_two_tab_workspace(win: DashboardMainWindow) -> tuple[Workspace, TabSpec, TabSpec]:
    tab_overview = TabSpec(
        id="tab-overview",
        name="Overview",
        widgets=(
            WidgetSpec(
                id="w-ov-rpm",
                type="instrument",
                title="Overview RPM",
                ids=("engine_rpm",),
                x=0,
                y=0,
                w=10,
                h=6,
                options={"sparkline": True},
            ),
        ),
    )
    tab_detail = TabSpec(
        id="tab-detail",
        name="Detail",
        widgets=(
            WidgetSpec(
                id="w-det-num",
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
                id="w-det-scale",
                type="scale",
                title="Throttle",
                ids=("throttle_pct",),
                x=7,
                y=0,
                w=7,
                h=5,
                options={"min": 0.0, "max": 100.0},
            ),
            WidgetSpec(
                id="w-det-bars",
                type="bars",
                title="Temp & AFR",
                ids=("coolant_temp_c", "afr"),
                x=14,
                y=0,
                w=14,
                h=5,
            ),
            WidgetSpec(
                id="w-det-plot",
                type="plot",
                title="Trace",
                ids=("engine_rpm", "afr"),
                x=0,
                y=5,
                w=16,
                h=9,
                options={"windowSeconds": 30.0},
            ),
            WidgetSpec(
                id="w-det-table",
                type="table",
                title="Signals",
                ids=("engine_rpm", "afr", "coolant_temp_c"),
                x=16,
                y=5,
                w=12,
                h=9,
                options={"extrema": True, "history": True},
            ),
            WidgetSpec(
                id="w-det-below-fold",
                type="instrument",
                title="Coolant Deep",
                ids=("coolant_temp_c",),
                x=0,
                y=40,
                w=10,
                h=6,
                options={"sparkline": True},
            ),
        ),
    )
    ws = Workspace(
        version=win.workspace.version,
        tabs=(tab_overview, tab_detail),
        active_tab_id="tab-overview",
        virtuals=(),
        colors={},
        color_mode=win.workspace.color_mode,
    )
    return ws, tab_overview, tab_detail


def _general_values(
    win: DashboardMainWindow,
    *,
    theme: str,
    unit_system: str,
) -> GeneralSettingsValues:
    cur = win.controller.settings
    return GeneralSettingsValues(
        theme=theme,
        ui_scale=cur.ui_scale,
        toolbar_button_style=cur.toolbar_button_style,
        unit_system=unit_system,
        sound_effects=cur.sound_effects,
        sound_scheme=cur.sound_scheme,
        sound_overrides=dict(cur.sound_overrides),
        show_fps_overlay=cur.show_fps_overlay,
        dock_hover_open=cur.dock_hover_open,
        logs_dir=cur.logs_dir,
        record_trc=cur.record_trc,
        auto_check_updates=cur.auto_check_updates,
        update_channel=cur.update_channel,
        skipped_version=cur.skipped_version,
        log_level=cur.log_level,
        telemetry_enabled=cur.telemetry_enabled,
    )


class QtTabSwitchImmediatePaintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_tab_switch_focus_and_capture_during_paused_replay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "settings.json"
            mlg_path = root / "paused_tabs.mlg"
            _write_sample_mlg(mlg_path)

            win = DashboardMainWindow(make_plan(settings_path))
            try:
                clock = _FakeClock(now=50.0)
                win.controller.clock = clock
                win.controller.model.clock = model.FrameClock(50.0)
                win._paint_timer.stop()
                win._pump_timer.stop()

                ws, tab_overview, tab_detail = _build_two_tab_workspace(win)

                # Hidden window skips immediate paint so _last_widget_paint_sig never latches
                # on pre-show 100x30 geometry.
                canvas = win.workspace_area.canvas
                all_calls = [0]
                orig_all = canvas.refresh_all

                def spy_all(ctx: Any, *, visible_only: bool = True) -> None:
                    all_calls[0] += 1
                    orig_all(ctx, visible_only=visible_only)

                canvas.refresh_all = spy_all  # type: ignore[method-assign]

                self.assertFalse(win.isVisible())
                win.commit_workspace(ws)
                self.assertEqual(all_calls[0], 0)
                self.assertIsNone(win._last_widget_paint_sig)

                win.resize(1280, 760)
                win.show()
                self.app.processEvents()

                # Load the MLG replay, pause on slow idle cadence, and seek to t=1.5s.
                win.controller.start_replay(mlg_path)
                for _ in range(100):
                    win._pump_tick()
                    if win.controller.player is not None:
                        break
                    self.app.processEvents()
                player = win.controller.player
                assert player is not None
                player.pause()
                win.controller.replay_seek(1.5)
                self.assertFalse(win.controller.replay_seeking)
                win._paint_tick()
                self.assertEqual(win._paint_timer.interval(), 250)
                win._paint_timer.stop()
                all_calls[0] = 0

                ov_card = canvas.card("w-ov-rpm")
                assert isinstance(ov_card, NumberWidgetCard)
                ov_val_at_1_5 = ov_card._canvas._value_text
                self.assertNotEqual(ov_val_at_1_5, "--")

                # Switch to Detail while paused, with NO _paint_tick() and NO seek.
                win.select_tab("tab-detail")
                self.assertEqual(all_calls[0], 1)
                self.assertIsNotNone(win._last_widget_paint_sig)

                num_card = canvas.card("w-det-num")
                scale_card = canvas.card("w-det-scale")
                bars_card = canvas.card("w-det-bars")
                plot_card = canvas.card("w-det-plot")
                table_card = canvas.card("w-det-table")
                assert isinstance(num_card, NumberWidgetCard)
                assert isinstance(scale_card, ScaleWidgetCard)
                assert isinstance(bars_card, CombinedBarsWidgetCard)
                assert isinstance(plot_card, TimePlotWidgetCard)
                assert isinstance(table_card, ChannelTableWidgetCard)

                self.assertEqual(num_card._canvas._value_text, ov_val_at_1_5)
                self.assertNotEqual(scale_card._canvas._value_text, "--")
                self.assertEqual(len(bars_card._canvas._items), 2)
                self.assertTrue(all(it.value is not None for it in bars_card._canvas._items))
                self.assertGreaterEqual(len(plot_card._canvas._panes), 1)
                assert plot_card._canvas._window is not None
                self.assertGreater(len(plot_card._canvas._window.times), 1)
                self.assertEqual(table_card.table.rowCount(), 3)
                table_values = [
                    item.text()
                    for row in range(table_card.table.rowCount())
                    if (item := table_card.table.item(row, 1)) is not None
                ]
                self.assertEqual(len(table_values), 3)
                self.assertTrue(all(val and val != "--" for val in table_values))

                # Immediate workbench capture after tab switch reflects populated widget content.
                bridge = QtWorkbenchBridge(win)
                png_immediate, cap_w, cap_h = bridge.capture_image("canvas")
                self.assertGreater(cap_w, 100)
                self.assertGreater(cap_h, 100)
                self.assertFalse(QImage.fromData(png_immediate).isNull())

                plot_png, _, _ = bridge.capture_image("widget", widget_id="w-det-plot")
                plot_img = QImage.fromData(plot_png)
                self.assertFalse(plot_img.isNull())
                blank_plot = TimePlotWidgetCard(plot_card.spec)
                try:
                    blank_plot.set_theme(win.theme)
                    blank_plot.resize(plot_card.size())
                    self.assertNotEqual(plot_img, blank_plot.grab().toImage())
                finally:
                    blank_plot.deleteLater()

                # Subsequent idle paint tick must NOT trigger a redundant full repaint.
                clock.advance(0.25)
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)
                png_after_tick, _, _ = bridge.capture_image("canvas")
                self.assertEqual(png_immediate, png_after_tick)

                # Focusing a widget below the fold flushes scroll refresh immediately for capture.
                below_card = canvas.card("w-det-below-fold")
                assert isinstance(below_card, NumberWidgetCard)
                self.assertEqual(below_card._canvas._value_text, "--")
                self.assertTrue(win.focus_widget("w-det-below-fold"))
                self.assertFalse(win._scroll_refresh_timer.isActive())
                self.assertNotEqual(below_card._canvas._value_text, "--")
                below_png, _, _ = bridge.capture_image("widget", widget_id="w-det-below-fold")
                self.assertFalse(QImage.fromData(below_png).isNull())
                before_idle = all_calls[0]
                clock.advance(0.25)
                win._paint_tick()
                self.assertEqual(all_calls[0], before_idle)

                # Seeking while on Tab 2 and switching back to cached Tab 1 repaints immediately.
                win.controller.replay_seek(2.5)
                self.assertFalse(win.controller.replay_seeking)
                calls_before_back = all_calls[0]
                win.select_tab("tab-overview")
                self.assertEqual(all_calls[0], calls_before_back + 1)
                ov_card_back = canvas.card("w-ov-rpm")
                assert isinstance(ov_card_back, NumberWidgetCard)
                self.assertNotEqual(ov_card_back._canvas._value_text, ov_val_at_1_5)
                self.assertNotEqual(ov_card_back._canvas._value_text, "--")
                clock.advance(0.25)
                win._paint_tick()
                self.assertEqual(all_calls[0], calls_before_back + 1)

                # Committing a new widget on the active tab while paused paints it immediately.
                extra_spec = WidgetSpec(
                    id="w-ov-afr",
                    type="instrument",
                    title="Overview AFR",
                    ids=("afr",),
                    x=10,
                    y=0,
                    w=10,
                    h=6,
                    options={"sparkline": True},
                )
                updated_ov = TabSpec(
                    id=tab_overview.id,
                    name=tab_overview.name,
                    widgets=(*tab_overview.widgets, extra_spec),
                )
                calls_before_add = all_calls[0]
                win.commit_workspace(
                    Workspace(
                        version=win.workspace.version,
                        tabs=(updated_ov, tab_detail),
                        active_tab_id=tab_overview.id,
                        virtuals=(),
                        colors={},
                        color_mode=win.workspace.color_mode,
                    )
                )
                self.assertEqual(all_calls[0], calls_before_add + 1)
                afr_card = canvas.card("w-ov-afr")
                assert isinstance(afr_card, NumberWidgetCard)
                self.assertNotEqual(afr_card._canvas._value_text, "--")
                clock.advance(0.25)
                win._paint_tick()
                self.assertEqual(all_calls[0], calls_before_add + 1)

                # Unified single-paint paths for set_unit_system, apply_theme_name,
                # and _apply_general_settings (both same-theme and new-theme).
                all_calls[0] = 0
                win.set_unit_system("imperial")
                self.assertEqual(all_calls[0], 1)
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)

                all_calls[0] = 0
                win.apply_theme_name("day")
                self.assertEqual(all_calls[0], 1)
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)

                all_calls[0] = 0
                win._apply_general_settings(
                    _general_values(win, theme="day", unit_system="metric"),
                )
                self.assertEqual(all_calls[0], 1)
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)

                all_calls[0] = 0
                win._apply_general_settings(
                    _general_values(win, theme="dark", unit_system="imperial"),
                )
                self.assertEqual(all_calls[0], 1)
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)

                # Guards: hidden, minimized, and closed windows skip immediate painting.
                all_calls[0] = 0
                win.hide()
                self.assertFalse(win.isVisible())
                win.select_tab("tab-detail")
                self.assertEqual(all_calls[0], 0)
                self.assertIsNone(win._last_widget_paint_sig)
                win.show()
                self.app.processEvents()
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)
                self.assertIsNotNone(win._last_widget_paint_sig)

                all_calls[0] = 0
                win.setWindowState(win.windowState() | Qt.WindowState.WindowMinimized)
                self.assertTrue(win.isMinimized())
                win.select_tab("tab-overview")
                win.set_unit_system("metric")
                win._apply_general_settings(
                    _general_values(win, theme="day", unit_system="metric"),
                )
                self.assertEqual(all_calls[0], 0)
                self.assertIsNone(win._last_widget_paint_sig)
                win.setWindowState(Qt.WindowState.WindowNoState)
                win._paint_tick()
                self.assertEqual(all_calls[0], 1)
                self.assertIsNotNone(win._last_widget_paint_sig)

                all_calls[0] = 0
                win.shutdown()
                self.assertTrue(win.closed)
                win._sync_workspace_ui()
                self.assertEqual(all_calls[0], 0)
                self.assertIsNone(win._last_widget_paint_sig)
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
