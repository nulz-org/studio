"""Offscreen Qt tests for on-demand ROM snapshot listeners and _pump_tick starvation guard (#97)."""

from __future__ import annotations

import struct
import time
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from PySide6.QtCore import Qt, QTimer

from nulz import cli
from nulz.controller_types import (
    PUMP_HIGH_BACKLOG_YIELD_MS,
    PUMP_STARVATION_STREAK,
    PUMP_YIELD_MS,
    PumpResult,
)
from nulz.model import FrameRecord
from nulz.plugins.api import LiveTuningProvider
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.sources import SourceStatus
from qt_tests._rom_live_tuning_helpers import (
    MockLiveTuningProvider,
    create_synthetic_live_roms_and_pack,
    ensure_qapp,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def qt_app():
    return ensure_qapp()


class _SimpleCanDecoder:
    decoder_id = "test.qt_pump_can"
    display_name = "Test Qt Pump CAN"

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id == 0x200 and len(data) >= 4:
            rpm, load = struct.unpack(">HH", data[:4])
            return {"engine_rpm": float(rpm), "engine_load_pct": load * 0.1}
        return None


def _make_clean_window(tmp_path: Path) -> tuple[DashboardMainWindow, RomWorkbenchPlugin]:
    plan = cli.parse_cli(
        [
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    raw_plugin = getattr(window, "rom_plugin", None)
    plugin = (
        raw_plugin if isinstance(raw_plugin, RomWorkbenchPlugin) else install_rom_plugin(window)
    )
    return window, plugin


def test_rom_plugin_snapshot_listeners_are_on_demand_and_skip_numeric_values_when_idle(
    qt_app,
    tmp_path: Path,
) -> None:
    window, plugin = _make_clean_window(tmp_path)
    try:
        ctrl = window.controller
        # 1) On startup with no ROM loaded, zero snapshot listeners are registered.
        assert ctrl._snapshot_listeners == []

        # Live CAN streaming without ROM skips numeric_values() between 30 ms history samples.
        ctrl.plugin_host.can_decoders.register(_SimpleCanDecoder())
        port = ctrl.allocate_source_port()
        t0 = ctrl.clock.monotonic()
        port.post(SourceStatus("connected", "pcan", at=t0))
        ctrl.pump(now=t0)

        numeric_calls = 0
        orig_numeric = ctrl.model.numeric_values

        def _counting_numeric() -> dict[str, float]:
            nonlocal numeric_calls
            numeric_calls += 1
            return orig_numeric()

        with mock.patch.object(ctrl.model, "numeric_values", side_effect=_counting_numeric):
            for step in range(30):
                t = t0 + step * 0.010
                port.post(FrameRecord(0x200, struct.pack(">HH4x", 2000 + step, 300), t, t))
                ctrl.pump(now=t)
            ctrl.pump(now=t0 + 0.35)
        assert ctrl.model.stats(t0 + 0.35).completed_groups == 30
        # 0.30 s at 30 ms history spacing -> ~10 history samples, far below 30 coalesced snapshots.
        assert 8 <= numeric_calls <= 12

        # 2) Opening a non-live ROM with no watched tables keeps snapshot listeners empty.
        pack_path, rom_live_path, rom_non_live_path = create_synthetic_live_roms_and_pack(tmp_path)
        provider = MockLiveTuningProvider()
        assert isinstance(provider, LiveTuningProvider)
        window.plugin_host.live_tuning_providers.register(provider)
        plugin.load_definition_pack(pack_path, persist=False)

        plugin.open_rom(rom_non_live_path, persist=False, reveal_dock=False, interactive=False)
        for tid in plugin.tracker.tracked_table_ids():
            plugin.tracker.unwatch_table(tid)
        assert plugin.live_tuning is None
        assert ctrl._snapshot_listeners == []

        # 3) Opening a live-tunable ROM subscribes live tuning (+ tracker for watched tables).
        plugin.open_rom(rom_live_path, persist=False, reveal_dock=False, interactive=False)
        assert plugin.live_tuning is not None
        assert plugin._on_telemetry_snapshot in ctrl._snapshot_listeners
        assert len(ctrl._snapshot_listeners) >= 1

        # 4) Closing all ROM sessions unsubscribes both listeners completely.
        while plugin.session is not None:
            plugin.close_rom(interactive=False)
        assert plugin.live_tuning is None
        assert ctrl._snapshot_listeners == []
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_pump_tick_starvation_guard_yields_under_sustained_load_and_keeps_seek_instant(
    qt_app,
    tmp_path: Path,
) -> None:
    window, _plugin = _make_clean_window(tmp_path)
    try:
        window._pump_timer.stop()
        window._paint_timer.stop()
        ctrl = window.controller

        # 0) _pump_continue_timer starts as PreciseTimer and tracks _adjust_timer_cadence().
        assert window._pump_continue_timer.timerType() == Qt.TimerType.PreciseTimer
        window._adjust_timer_cadence(want_fast=False, loading_replay=False)
        assert window._pump_timer.timerType() == Qt.TimerType.CoarseTimer
        assert window._pump_continue_timer.timerType() == Qt.TimerType.CoarseTimer
        window._adjust_timer_cadence(want_fast=True, loading_replay=False)
        assert window._pump_timer.timerType() == Qt.TimerType.PreciseTimer
        assert window._pump_continue_timer.timerType() == Qt.TimerType.PreciseTimer

        # 1) Short burst -> 0 ms; sustained streak -> PUMP_YIELD_MS; reset on more_work=False.
        busy_result = PumpResult(
            new_snapshot=False,
            notices=(),
            more_work=True,
            close_ready=False,
            consumed_events=64,
            consumed_replay_items=0,
        )
        idle_result = PumpResult(
            new_snapshot=False,
            notices=(),
            more_work=False,
            close_ready=False,
            consumed_events=8,
            consumed_replay_items=0,
        )
        scheduled_delays: list[int] = []
        orig_start = window._pump_continue_timer.start

        def _capture_start(ms: int) -> None:
            scheduled_delays.append(ms)
            orig_start(ms)

        with (
            mock.patch.object(window._pump_continue_timer, "start", side_effect=_capture_start),
            mock.patch.object(ctrl, "pump_step", return_value=busy_result),
        ):
            for _ in range(PUMP_STARVATION_STREAK + 1):
                window._pump_tick()
        assert scheduled_delays[: PUMP_STARVATION_STREAK - 1] == [0] * (PUMP_STARVATION_STREAK - 1)
        assert scheduled_delays[PUMP_STARVATION_STREAK - 1 :] == [PUMP_YIELD_MS, PUMP_YIELD_MS]

        # High inbox backlog lowers yield to PUMP_HIGH_BACKLOG_YIELD_MS.
        high_stats = mock.MagicMock(pending_frames=ctrl.inbox.frame_limit // 2)
        with (
            mock.patch.object(window._pump_continue_timer, "start", side_effect=_capture_start),
            mock.patch.object(ctrl.inbox, "try_stats", return_value=high_stats),
            mock.patch.object(ctrl, "pump_step", return_value=busy_result),
        ):
            window._pump_tick()
        assert scheduled_delays[-1] == PUMP_HIGH_BACKLOG_YIELD_MS

        # While replay_seeking is active, continuation stays strictly 0 ms.
        with (
            mock.patch.object(window._pump_continue_timer, "start", side_effect=_capture_start),
            mock.patch.object(type(ctrl), "replay_seeking", new_callable=mock.PropertyMock) as seek,
            mock.patch.object(ctrl, "pump_step", return_value=busy_result),
        ):
            seek.return_value = True
            window._pump_tick()
        assert scheduled_delays[-1] == 0

        # Idle tick resets streak so the next short burst starts at 0 ms again.
        with (
            mock.patch.object(window._pump_continue_timer, "start", side_effect=_capture_start),
            mock.patch.object(ctrl, "pump_step", return_value=idle_result),
        ):
            window._pump_tick()
        assert window._consecutive_pump_more_work == 0

        # 2) Live Qt event loop check: sustained more_work ticks do not starve a parallel timer.
        window._pump_continue_timer.stop()
        pump_ticks = 0
        paint_ticks = 0

        def _sustained_pump(_budget) -> PumpResult:
            nonlocal pump_ticks
            pump_ticks += 1
            return busy_result if pump_ticks < 20 else idle_result

        probe_timer = QTimer(window)
        probe_timer.setInterval(5)

        def _on_probe() -> None:
            nonlocal paint_ticks
            paint_ticks += 1

        probe_timer.timeout.connect(_on_probe)
        probe_timer.start()
        try:
            with mock.patch.object(ctrl, "pump_step", side_effect=_sustained_pump):
                window._pump_tick()
                deadline = time.monotonic() + 2.0
                while pump_ticks < 20 and time.monotonic() < deadline:
                    qt_app.processEvents()
                    time.sleep(0.001)
        finally:
            probe_timer.stop()
        assert pump_ticks == 20
        assert paint_ticks >= 2
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()
