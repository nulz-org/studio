"""Toolkit-free tests for live CAN pump coalescing, caches, listeners, and inbox batching (#97)."""

from __future__ import annotations

import struct
import tempfile
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

from nulz_studio_sdk.api_providers import EventRule, EventRuleProvider

from nulz import controller as dashboard_controller
from nulz import settings as dashboard_settings
from nulz.channels import ChannelSpec
from nulz.controller_types import (
    PUMP_HIGH_BACKLOG_YIELD_MS,
    PUMP_STARVATION_STREAK,
    PUMP_YIELD_MS,
    PumpBudget,
    pump_continuation_delay_ms,
)
from nulz.inbox import Inbox, Origin, WorkerExited
from nulz.model import FrameRecord, SnapshotRecord, TelemetryModel
from nulz.plugins import create_plugin_host
from nulz.rom import RomLiveTracker, RomSession
from nulz.rom.defs import AxisDef, RomDefinition, RomIdDef, ScalingDef, TableDef
from nulz.runtime import AsyncMlgWriter
from nulz.sources import SourceStatus
from nulz.virtuals import VirtualParam
from nulz.workspace import Workspace, neutral_default_workspace
from tests.test_recording import read_f32_records

if TYPE_CHECKING:
    from nulz_studio_sdk.records import EventRecord

    from nulz.controller_types import PumpResult
    from nulz.inbox import InboxStats


class _FakeClock:
    def __init__(self, monotonic: float = 100.0, wall_time: float = 1_776_000_000.0) -> None:
        self._monotonic = monotonic
        self._wall_time = wall_time

    def advance(self, seconds: float) -> float:
        self._monotonic += seconds
        self._wall_time += seconds
        return self._monotonic

    def monotonic(self) -> float:
        return self._monotonic

    def wall_time(self) -> float:
        return self._wall_time

    def strftime(self, fmt: str) -> str:
        del fmt
        return "2026-12-29_12-00-00"


class _HighRateCanDecoder:
    decoder_id = "test.high_rate_can"
    display_name = "Test High Rate CAN"
    priority = 10

    def __init__(self) -> None:
        self.decoded_frames = 0

    def channel_defs(self) -> tuple[ChannelSpec, ...]:
        return (
            ChannelSpec("engine_rpm", "Engine speed", "Engine", "RPM", 0),
            ChannelSpec("engine_load_pct", "Engine load", "Engine", "%", 1),
            ChannelSpec("vehicle_speed_kmh", "Vehicle speed", "Vehicle", "km/h", 1),
            ChannelSpec("throttle_pct", "Throttle position", "Engine", "%", 1),
        )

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
            self.decoded_frames += 1
            rpm, load = struct.unpack(">HH", data[:4])
            return {"engine_rpm": float(rpm), "engine_load_pct": load * 0.1}
        if can_id == 0x201 and len(data) >= 4:
            self.decoded_frames += 1
            spd, thr = struct.unpack(">HH", data[:4])
            return {"vehicle_speed_kmh": spd * 0.01, "throttle_pct": thr * 0.1}
        return None


class _CountingRule(EventRule):
    rule_id = "test.counting"
    event_kinds = ("Threshold",)

    def __init__(self) -> None:
        self.times: list[float] = []

    def reset(self) -> None:
        self.times.clear()

    def observe(self, time_s: float, model: object) -> tuple[EventRecord, ...]:
        del model
        self.times.append(time_s)
        return ()


class _CountingRuleProvider(EventRuleProvider):
    provider_id = "test.counting_provider"
    display_name = "Test Counting"
    event_kinds = ("Threshold",)

    def __init__(self) -> None:
        self.instances: list[_CountingRule] = []

    def create_rules(self) -> tuple[EventRule, ...]:
        rule = _CountingRule()
        self.instances.append(rule)
        return (rule,)


def _make_minimal_rom_session() -> RomSession:
    ax_x = AxisDef(
        kind="static",
        name="Load",
        address=None,
        storage_type="uint8",
        endian="big",
        length=4,
        scaling=ScalingDef(units="%", expression="x", to_raw="x"),
        static_values=(10.0, 20.0, 30.0, 40.0),
        channel_key="engine_load_pct",
    )
    ax_y = AxisDef(
        kind="static",
        name="RPM",
        address=None,
        storage_type="uint8",
        endian="big",
        length=4,
        scaling=ScalingDef(units="RPM", expression="x", to_raw="x"),
        static_values=(1000.0, 2000.0, 3000.0, 4000.0),
        channel_key="engine_rpm",
    )
    tbl = TableDef(
        id="tbl_ign",
        type="3D",
        name="Main Ignition",
        category="Ignition",
        description="",
        address=0x00,
        storage_type="uint8",
        endian="big",
        size_x=4,
        size_y=4,
        scaling=ScalingDef(units="deg", expression="x", to_raw="x"),
        x_axis=ax_x,
        y_axis=ax_y,
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef("PERF97", 0, "", file_size=0x40),
        checksum_layout=None,
        tables=(tbl,),
    )
    return RomSession(rom_def, bytes(0x40))


def _make_controller(
    *,
    clock: _FakeClock | None = None,
    virtuals: tuple[VirtualParam, ...] = (),
    event_provider: _CountingRuleProvider | None = None,
) -> tuple[dashboard_controller.DashboardController, _FakeClock, _HighRateCanDecoder]:
    used_clock = _FakeClock() if clock is None else clock
    host = create_plugin_host(include_entry_points=False, plugin_dirs=())
    decoder = _HighRateCanDecoder()
    host.can_decoders.register(decoder)
    if event_provider is not None:
        host.event_rules.register(event_provider)
    ws: Workspace | None = None
    if virtuals:
        base_ws = neutral_default_workspace()
        ws = Workspace(
            version=base_ws.version,
            tabs=base_ws.tabs,
            active_tab_id=base_ws.active_tab_id,
            virtuals=virtuals,
            colors=dict(base_ws.colors),
            color_mode=base_ws.color_mode,
        )
    ctrl = dashboard_controller.DashboardController(
        model=TelemetryModel(can_decoders=host.can_decoders),
        settings=dashboard_settings.Settings(record_trc=False, workspace=ws),
        inbox=Inbox(used_clock),
        clock=used_clock,
        plugin_host=host,
    )
    return ctrl, used_clock, decoder


class ControllerPumpPerfTest(unittest.TestCase):
    def _drain_pump(
        self,
        ctrl: dashboard_controller.DashboardController,
        *,
        now: float,
        budget: PumpBudget | None = None,
        timeout: float = 5.0,
    ) -> PumpResult:
        """Drain bounded pump_step() slices until idle, yielding on zero-progress contention."""
        effective = PumpBudget(max_ns=0) if budget is None else budget
        deadline = time.monotonic() + timeout
        while True:
            result = ctrl.pump_step(effective, now=now)
            if not result.more_work:
                return result
            self.assertLess(
                time.monotonic(),
                deadline,
                f"controller pump did not drain within {timeout:.1f}s (last={result!r})",
            )
            if result.consumed_events == 0 and result.consumed_replay_items == 0:
                time.sleep(0.001)

    def _pump_until_progress(
        self,
        ctrl: dashboard_controller.DashboardController,
        budget: PumpBudget,
        *,
        now: float,
        timeout: float = 5.0,
    ) -> PumpResult:
        """Run pump_step(), retrying across transient nonblocking inbox lock contention."""
        deadline = time.monotonic() + timeout
        while True:
            result = ctrl.pump_step(budget, now=now)
            if (
                not result.more_work
                or result.consumed_events > 0
                or result.consumed_replay_items > 0
            ):
                return result
            self.assertLess(
                time.monotonic(),
                deadline,
                f"controller pump made no progress within {timeout:.1f}s (last={result!r})",
            )
            time.sleep(0.001)

    def _read_inbox_stats(self, inbox: Inbox, *, timeout: float = 5.0) -> InboxStats:
        """Read nonblocking inbox stats, retrying across transient producer lock contention."""
        deadline = time.monotonic() + timeout
        while True:
            stats = inbox.try_stats()
            if stats is not None:
                return stats
            self.assertLess(
                time.monotonic(),
                deadline,
                f"inbox.try_stats() stayed contended for {timeout:.1f}s",
            )
            time.sleep(0.001)

    def test_sustained_2500fps_can_emits_unified_cadence_without_duplicate_detector_calls(
        self,
    ) -> None:
        for record_mlg in (False, True):
            with self.subTest(record_mlg=record_mlg):
                ev_prov = _CountingRuleProvider()
                ctrl, clock, decoder = _make_controller(event_provider=ev_prov)
                listener_times: list[float] = []
                ctrl.add_snapshot_listener(
                    lambda _v, ts, _s, times=listener_times: times.append(ts)
                )
                try:
                    port = ctrl.allocate_source_port()
                    t0 = clock.monotonic()
                    w0 = clock.wall_time()
                    port.post(SourceStatus("connected", "pcan", at=t0))
                    self._drain_pump(ctrl, now=t0)
                    with tempfile.TemporaryDirectory() as td:
                        mlg_path = Path(td) / "stream_2500fps.mlg"
                        if record_mlg:
                            self.assertTrue(ctrl.start_recording(mlg_path))

                        # 1.00 s at 2,500 frames/s (0.4 ms per frame), fed in 25-frame bursts.
                        frames = [
                            FrameRecord(
                                0x200 if idx % 2 == 0 else 0x201,
                                struct.pack(">HH4x", 1500 + (idx % 4000), 300 + (idx % 500)),
                                timestamp=w0 + idx * 0.0004,
                                received_monotonic=t0 + idx * 0.0004,
                            )
                            for idx in range(2500)
                        ]
                        for start in range(0, len(frames), 25):
                            chunk = frames[start : start + 25]
                            end_t = chunk[-1].received_monotonic or t0
                            clock._monotonic = end_t
                            clock._wall_time = w0 + (end_t - t0)
                            port.post_frames(chunk)
                            self._drain_pump(ctrl, now=end_t)
                        end_mono = t0 + 1.02
                        clock._monotonic = end_mono
                        self._drain_pump(ctrl, now=end_mono)

                        self.assertEqual(decoder.decoded_frames, 2500)
                        # Coalesced snapshots & EventDetector stay bounded <= 100 Hz (~100 calls).
                        self.assertLessEqual(len(listener_times), 101)
                        self.assertGreaterEqual(len(listener_times), 95)

                        rule_calls = len(ev_prov.instances[-1].times)
                        self.assertEqual(rule_calls, len(listener_times))

                        if record_mlg:
                            ctrl.stop_recording()
                            self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
                            _hdr, _flds, rows, _m = read_f32_records(mlg_path)
                            # Exactly one detector observation per coalesced MLG row (zero dupes).
                            self.assertEqual(len(ev_prov.instances[-1].times), len(rows))
                            self.assertLessEqual(len(rows), 101)
                finally:
                    ctrl.close(timeout=5.0)

    def test_record_live_sample_skips_numeric_values_between_history_without_active_consumers(
        self,
    ) -> None:
        ctrl, clock, _decoder = _make_controller()
        tracker = RomLiveTracker()
        tracker.attach_controller(ctrl)
        try:
            # No ROM session and no watched tables -> tracker must NOT subscribe.
            self.assertEqual(ctrl._snapshot_listeners, [])

            port = ctrl.allocate_source_port()
            t0 = clock.monotonic()
            port.post(SourceStatus("connected", "pcan", at=t0))
            ctrl.pump(now=t0)

            numeric_calls = 0
            orig_numeric_values = ctrl.model.numeric_values

            def _counting_numeric_values() -> dict[str, float]:
                nonlocal numeric_calls
                numeric_calls += 1
                return orig_numeric_values()

            with mock.patch.object(
                ctrl.model, "numeric_values", side_effect=_counting_numeric_values
            ):
                # 100 coalesced CAN snapshots over 1.0 s (10 ms spacing = 100 Hz).
                for step in range(100):
                    t = t0 + step * 0.010
                    clock._monotonic = t
                    port.post(FrameRecord(0x200, struct.pack(">HH4x", 2000 + step, 350), t, t))
                    ctrl.pump(now=t)
                clock._monotonic = t0 + 1.02
                ctrl.pump(now=t0 + 1.02)

            # History cadence is 30 ms (~33 Hz), skipping numeric_values() on ~67% of snapshots.
            self.assertEqual(ctrl.model.stats(t0 + 1.02).completed_groups, 100)
            self.assertLessEqual(numeric_calls, 36)
            self.assertGreaterEqual(numeric_calls, 30)
        finally:
            tracker.detach_controller()
            ctrl.close(timeout=5.0)

    def test_rom_live_tracker_subscribes_only_when_session_and_tracked_tables_exist(self) -> None:
        ctrl, _clock, _decoder = _make_controller()
        sess = _make_minimal_rom_session()
        tracker = RomLiveTracker()
        try:
            tracker.attach_controller(ctrl)
            self.assertEqual(ctrl._snapshot_listeners, [])

            # Session loaded without watched tables -> still unsubscribed.
            tracker.set_session(sess)
            self.assertEqual(ctrl._snapshot_listeners, [])

            # Watching a table subscribes once.
            tracker.watch_table("tbl_ign")
            self.assertEqual(len(ctrl._snapshot_listeners), 1)
            tracker.watch_table("tbl_ign")
            self.assertEqual(len(ctrl._snapshot_listeners), 1)

            # Unwatching the last table unsubscribes immediately.
            tracker.unwatch_table("tbl_ign")
            self.assertEqual(ctrl._snapshot_listeners, [])

            # Re-watching subscribes, and closing session (None) unsubscribes.
            tracker.watch_table("tbl_ign")
            self.assertEqual(len(ctrl._snapshot_listeners), 1)
            tracker.set_session(None)
            self.assertEqual(ctrl._snapshot_listeners, [])

            # Pre-populated tracker subscribes immediately upon attach_controller().
            tracker.detach_controller()
            tracker.set_session(sess)
            tracker.watch_table("tbl_ign")
            tracker.attach_controller(ctrl)
            self.assertEqual(len(ctrl._snapshot_listeners), 1)
            tracker.detach_controller()
            self.assertEqual(ctrl._snapshot_listeners, [])
        finally:
            ctrl.close(timeout=5.0)

    def test_eval_numeric_cache_hits_across_record_live_sample_and_fx_metrics_and_invalidates(
        self,
    ) -> None:
        virtuals = (
            VirtualParam("vp-half", "Half RPM", "engine_rpm / 2", alias="half_rpm"),
            VirtualParam(
                "vp-sum", "RPM Plus Load", "engine_rpm + engine_load_pct", alias="rpm_load"
            ),
        )
        ctrl, clock, _decoder = _make_controller(virtuals=virtuals)
        try:
            assert ctrl.virtual_engine is not None
            ctrl.model.ingest_snapshot(
                SnapshotRecord(
                    1.0,
                    {"engine_rpm": 3000.0, "engine_load_pct": 50.0, "vehicle_speed_kmh": 0.0},
                    received_monotonic=clock.monotonic(),
                )
            )
            num_calls = 0
            eval_calls = 0
            orig_num = ctrl.model.numeric_values
            orig_eval_all = ctrl.virtual_engine.evaluate_all

            def _count_num() -> dict[str, float]:
                nonlocal num_calls
                num_calls += 1
                return orig_num()

            def _count_eval_all(read_fn):
                nonlocal eval_calls
                eval_calls += 1
                return orig_eval_all(read_fn)

            def _assert_metric(key: str, expected: float) -> None:
                val = ctrl.metric_value(key)
                self.assertIsInstance(val, (int, float))
                assert isinstance(val, (int, float))
                self.assertAlmostEqual(float(val), expected)

            with (
                mock.patch.object(ctrl.model, "numeric_values", side_effect=_count_num),
                mock.patch.object(ctrl.virtual_engine, "evaluate_all", side_effect=_count_eval_all),
            ):
                # 1st call populates _eval_numeric_cache.
                ctrl._record_live_sample(clock.monotonic())
                self.assertEqual((num_calls, eval_calls), (1, 1))

                # Repeated metric_value('fx:*') and _record_live_sample() hit cache cleanly.
                _assert_metric("fx:half_rpm", 1500.0)
                _assert_metric("fx:rpm_load", 3050.0)
                self.assertIsNone(ctrl.metric_value("fx:does_not_exist"))
                ctrl._record_live_sample(clock.advance(0.05))
                self.assertEqual((num_calls, eval_calls), (1, 1))

                # Every model mutator bumps mutation_rev and invalidates the cache.
                rev0 = ctrl.model.mutation_rev
                ctrl.model.set_value("engine_rpm", 4000.0)
                self.assertGreater(ctrl.model.mutation_rev, rev0)
                _assert_metric("fx:half_rpm", 2000.0)
                self.assertEqual((num_calls, eval_calls), (2, 2))
                # Immediate second lookup is a cache hit again.
                _assert_metric("fx:rpm_load", 4050.0)
                self.assertEqual((num_calls, eval_calls), (2, 2))

                # pop_value invalidates cache.
                ctrl.model.pop_value("engine_load_pct")
                self.assertIsNone(ctrl.metric_value("fx:rpm_load"))
                self.assertEqual((num_calls, eval_calls), (3, 3))

                # ingest_frame invalidates cache.
                t_f = clock.advance(0.02)
                self.assertTrue(
                    ctrl.model.ingest_frame(
                        FrameRecord(0x200, struct.pack(">HH4x", 5000, 800), t_f, t_f),
                        now=t_f,
                    )
                )
                _assert_metric("fx:half_rpm", 2500.0)
                _assert_metric("fx:rpm_load", 5080.0)
                self.assertEqual((num_calls, eval_calls), (4, 4))

                # mark_mutated explicitly invalidates cache.
                ctrl.model.values["engine_rpm"] = 6000.0
                ctrl.model.mark_mutated()
                _assert_metric("fx:half_rpm", 3000.0)
                self.assertEqual((num_calls, eval_calls), (5, 5))

                # Protocol, external, watch, acceleration, and reset mutators advance mutation_rev.
                r = ctrl.model.mutation_rev
                ctrl.model.set_protocol_value("obd:rpm", 2200.0)
                self.assertGreater(ctrl.model.mutation_rev, r)
                r = ctrl.model.mutation_rev
                ctrl.model.clear_protocol_values(["obd:rpm"])
                self.assertGreater(ctrl.model.mutation_rev, r)
                r = ctrl.model.mutation_rev
                ctrl.model.ingest_external_sample({"ext:wb_afr": 12.5}, received_monotonic=t_f)
                self.assertGreater(ctrl.model.mutation_rev, r)
                r = ctrl.model.mutation_rev
                ctrl.model.clear_external_values(["ext:wb_afr"])
                self.assertGreater(ctrl.model.mutation_rev, r)
                r = ctrl.model.mutation_rev
                ctrl.model.set_value("watch:test_sig", 1.0)
                ctrl.model.clear_watch_values()
                self.assertGreater(ctrl.model.mutation_rev, r + 1)
                r = ctrl.model.mutation_rev
                ctrl.reset_acceleration()
                self.assertGreater(ctrl.model.mutation_rev, r)
                r = ctrl.model.mutation_rev
                ctrl.model.reset()
                self.assertGreater(ctrl.model.mutation_rev, r)
        finally:
            ctrl.close(timeout=5.0)

    def test_batched_drain_requeues_on_budget_and_deferred_mlg_preserving_order_and_close_ready(
        self,
    ) -> None:
        ctrl, clock, _decoder = _make_controller()
        try:
            port = ctrl.allocate_source_port()
            t0 = clock.monotonic()
            port.post(SourceStatus("connected", "pcan", at=t0))
            ctrl.pump(now=t0)

            # 1) Early budget exit mid-batch requeues unconsumed tail in exact order.
            frames = [
                FrameRecord(
                    0x200,
                    struct.pack(">HH4x", 1000 + i, 200),
                    timestamp=t0 + i * 0.001,
                    received_monotonic=t0 + i * 0.001,
                )
                for i in range(40)
            ]
            self.assertEqual(port.post_frames(frames), 40)
            seen_rpms: list[float] = []
            orig_ingest = ctrl.model.ingest_frame

            def _record_ingest(frame, *, now=None, record_snapshot=True):
                res = orig_ingest(frame, now=now, record_snapshot=record_snapshot)
                rpm = ctrl.model.value("engine_rpm")
                if isinstance(rpm, (int, float)):
                    seen_rpms.append(float(rpm))
                return res

            budget_checks = 0

            def _exhaust_after_five(_start_ns: int, _max_ns: int) -> bool:
                nonlocal budget_checks
                budget_checks += 1
                # Exhaust budget on 6th check inside the first 40-frame batch.
                return budget_checks >= 5

            with (
                mock.patch.object(ctrl.model, "ingest_frame", side_effect=_record_ingest),
                mock.patch.object(ctrl, "_budget_exhausted", side_effect=_exhaust_after_five),
            ):
                r1 = ctrl.pump_step(PumpBudget(max_events=200, max_ns=1), now=t0 + 0.05)
                self.assertTrue(r1.more_work)
                self.assertEqual(r1.consumed_events, 5)
                st1 = ctrl.inbox.try_stats()
                assert st1 is not None
                self.assertEqual(st1.pending_frames, 35)

            # Drain remaining 35 frames without budget exhaustion -> exact FIFO order 1000..1039.
            with mock.patch.object(ctrl.model, "ingest_frame", side_effect=_record_ingest):
                r2 = ctrl.pump_step(PumpBudget(max_events=200, max_ns=0), now=t0 + 0.05)
                self.assertFalse(r2.more_work)
                self.assertEqual(r2.consumed_events, 35)
            self.assertEqual(seen_rpms, [float(1000 + i) for i in range(40)])

            # 2) Deferred MLG row mid-batch requeues tail and preserves exact order.
            with tempfile.TemporaryDirectory() as td:
                mlg_path = Path(td) / "deferred_batch.mlg"
                self.assertTrue(ctrl.start_recording(mlg_path))
                recorder = ctrl.recorder
                assert isinstance(recorder, AsyncMlgWriter)
                t_base = clock.advance(0.1)
                batch2 = [
                    FrameRecord(
                        0x200,
                        struct.pack(">HH4x", 3000 + i * 100, 300),
                        timestamp=t_base + i * 0.015,
                        received_monotonic=t_base + i * 0.015,
                    )
                    for i in range(5)
                ]
                self.assertEqual(port.post_frames(batch2), 5)
                with mock.patch.object(recorder, "try_put", return_value="busy"):
                    r_def = self._pump_until_progress(
                        ctrl,
                        PumpBudget(max_events=64, max_ns=0),
                        now=t_base + 0.1,
                    )
                self.assertTrue(r_def.more_work)
                self.assertIsNotNone(ctrl._deferred_mlg_row)
                # Frame 0 opened window, frame 1 flushed frame 0 -> busy -> frames 2..4 requeued!
                st_def = self._read_inbox_stats(ctrl.inbox)
                self.assertEqual(st_def.pending_frames, 3)

                # Once writer is free, pump drains deferred row and remaining 3 frames in order.
                self._drain_pump(
                    ctrl,
                    now=t_base + 0.1,
                    budget=PumpBudget(max_events=64, max_ns=0),
                )
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
                _hdr, _flds, rows, _m = read_f32_records(mlg_path)
                self.assertEqual(
                    [round(float(r["engine_rpm"]), 1) for r in rows],
                    [3000.0, 3100.0, 3200.0, 3300.0, 3400.0],
                )

            # 3) close_ready invariant across FrameRecord burst followed by WorkerExited.
            pending_origin = Origin("source", 999, ctrl.generation)
            ctrl._pending_resources.add(pending_origin)
            ctrl.closing = True
            self.assertFalse(ctrl.close_ready)
            p_close = ctrl.inbox.producer(pending_origin)
            p_close.post_frames(
                [FrameRecord(0x200, struct.pack(">HH4x", 1500, 100), t0 + 1.0, t0 + 1.0)] * 5
            )
            p_close.post(WorkerExited(at=t0 + 1.1))
            r_close = ctrl.pump_step(PumpBudget(max_events=64, max_ns=0), now=t0 + 1.2)
            self.assertEqual(r_close.consumed_events, 6)
            self.assertTrue(r_close.close_ready)
            self.assertTrue(ctrl.close_ready)
        finally:
            ctrl.close(timeout=5.0)

    def test_pump_continuation_delay_policy_guards_starvation_without_hurting_seek_or_backlog(
        self,
    ) -> None:
        # Short bursts stay at 0 ms.
        for streak in range(1, PUMP_STARVATION_STREAK):
            self.assertEqual(
                pump_continuation_delay_ms(
                    consecutive_more_work=streak,
                    consumed_items=32,
                    replay_seeking=False,
                    pending_frames=100,
                    frame_limit=20_000,
                ),
                0,
            )

        # Sustained streak yields PUMP_YIELD_MS under moderate inbox depth.
        self.assertEqual(
            pump_continuation_delay_ms(
                consecutive_more_work=PUMP_STARVATION_STREAK,
                consumed_items=32,
                replay_seeking=False,
                pending_frames=200,
                frame_limit=20_000,
            ),
            PUMP_YIELD_MS,
        )

        # High inbox backlog (>= 50% of frame_limit) shortens yield to keep drain responsive.
        self.assertEqual(
            pump_continuation_delay_ms(
                consecutive_more_work=PUMP_STARVATION_STREAK + 5,
                consumed_items=64,
                replay_seeking=False,
                pending_frames=10_000,
                frame_limit=20_000,
            ),
            PUMP_HIGH_BACKLOG_YIELD_MS,
        )

        # Pending seek always stays at 0 ms even after many consecutive slices.
        self.assertEqual(
            pump_continuation_delay_ms(
                consecutive_more_work=25,
                consumed_items=64,
                replay_seeking=True,
                pending_frames=0,
                frame_limit=20_000,
            ),
            0,
        )

        # Repeated zero-progress ticks (lock/writer busy) back off after 1 immediate retry.
        self.assertEqual(
            pump_continuation_delay_ms(
                consecutive_more_work=1,
                consumed_items=0,
                replay_seeking=False,
            ),
            0,
        )
        self.assertEqual(
            pump_continuation_delay_ms(
                consecutive_more_work=2,
                consumed_items=0,
                replay_seeking=False,
            ),
            PUMP_YIELD_MS,
        )

    def test_clear_protocol_values_clears_none_entries_raw_and_advances_mutation_rev(self) -> None:
        model = TelemetryModel()
        # First sample writes numeric value into protocol_values, values, and raw.
        self.assertTrue(model.ingest_protocol_sample({"obd:rpm": 1200.0}, received_monotonic=1.0))
        self.assertEqual(model.raw.get("obd:rpm"), 1200.0)

        # Second sample overwrites key with None (leaving stale raw) and adds a None logparam.
        self.assertTrue(
            model.ingest_protocol_sample(
                {"obd:rpm": None},
                logparam_values={"lp:none": None},
                received_monotonic=2.0,
            )
        )
        self.assertIsNone(model.protocol_values["obd:rpm"])
        self.assertEqual(model.raw.get("obd:rpm"), 1200.0)

        # Clearing a None-valued protocol key removes protocol_values/values/raw and advances rev.
        model.protocol_updated_at.pop("obd:rpm", None)
        rev0 = model.mutation_rev
        self.assertTrue(model.clear_protocol_values(["obd:rpm"]))
        self.assertNotIn("obd:rpm", model.protocol_values)
        self.assertNotIn("obd:rpm", model.values)
        self.assertNotIn("obd:rpm", model.raw)
        self.assertNotIn("obd:rpm", model.numeric_values())
        self.assertGreater(model.mutation_rev, rev0)

        # Clearing a None-valued logparam also removes it and advances mutation_rev.
        rev1 = model.mutation_rev
        self.assertTrue(model.clear_protocol_values([], logparams=["lp:none"]))
        self.assertNotIn("lp:none", model.logparam_values)
        self.assertGreater(model.mutation_rev, rev1)

        # Clearing absent keys returns False without bumping mutation_rev.
        rev2 = model.mutation_rev
        self.assertFalse(model.clear_protocol_values(["obd:rpm"], logparams=["lp:none"]))
        self.assertEqual(model.mutation_rev, rev2)


if __name__ == "__main__":
    unittest.main()
