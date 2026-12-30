"""Unit and sustained-load tests for CAN MLG coalescing and watch:* binding filtering (#88)."""

from __future__ import annotations

import itertools
import math
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

from nulz_studio_sdk.api_providers import EventRule, EventRuleProvider
from nulz_telemetry.codecs import LinearCodec
from nulz_telemetry.dynamic import (
    DynamicBinding,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchStatus,
)

from nulz import controller as dashboard_controller
from nulz import replay as dashboard_replay
from nulz import settings as dashboard_settings
from nulz.channels import ChannelSpec
from nulz.formats import mlvlg
from nulz.inbox import Inbox, Origin, WriterFailed
from nulz.model import (
    CanSnapshotCoalescer,
    FrameRecord,
    TelemetryModel,
)
from nulz.plugins import create_plugin_host
from nulz.protocols import ProtocolParameter, ProtocolSample
from nulz.recording import build_bindings
from nulz.runtime import AsyncMlgWriter, MlgRow
from nulz.sources import ControlMailbox, SourceStatus
from nulz.telemetry import ChannelDef
from nulz.transport import (
    AemXSeriesCanParser,
    ExternalSensorConnection,
    ExternalSensorSample,
    TransportConfig,
)
from tests.test_recording import read_f32_records

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nulz_studio_sdk.records import EventRecord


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
        return "2026-12-28_12-00-00"


class _MultiFrameCanDecoder:
    """Universal multi-ID CAN decoder simulating 8-frame ECU bursts plus stock CAN."""

    decoder_id = "test.multi_frame_can"
    display_name = "Test Multi-Frame CAN"

    def channel_defs(self) -> tuple[ChannelSpec, ...]:
        return (
            ChannelSpec("engine_rpm", "Engine speed", "Engine", "RPM", 0),
            ChannelSpec("engine_load_pct", "Engine load", "Engine", "%", 1),
            ChannelSpec("afr", "Air-fuel ratio", "Fuel", "AFR", 2),
            ChannelSpec("manifold_kpa", "Manifold pressure", "Fuel", "kPa", 1),
            ChannelSpec("ignition_timing_deg", "Ignition timing", "Ignition", "deg", 1),
            ChannelSpec("vehicle_speed_kmh", "Vehicle speed", "Vehicle", "km/h", 1),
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
        if can_id == 0x6F0 and len(data) >= 4:
            rpm, load = struct.unpack(">HH", data[:4])
            return {"engine_rpm": float(rpm), "engine_load_pct": load * 0.1}
        if can_id == 0x6F1 and len(data) >= 4:
            afr, boost = struct.unpack(">HH", data[:4])
            return {"afr": afr * 0.01, "manifold_kpa": boost * 0.1}
        if 0x6F2 <= can_id <= 0x6F7 and len(data) >= 2:
            raw = struct.unpack(">H", data[:2])[0]
            return {"ignition_timing_deg": (raw - 1000) * 0.1}
        if can_id == 0x280 and len(data) >= 2:
            spd = struct.unpack(">H", data[:2])[0]
            return {"vehicle_speed_kmh": spd * 0.01}
        if can_id == 0x6F9 and len(data) >= 2:
            raw = struct.unpack(">H", data[:2])[0]
            return {"watch:passive_ram_sig": raw * 0.01}
        return None


class _CountingEventRule(EventRule):
    rule_id = "test.counting_rule"
    event_kinds = ("Threshold",)

    def __init__(self) -> None:
        self.calls: list[tuple[float, float | None]] = []

    def reset(self) -> None:
        self.calls.clear()

    def observe(self, time_s: float, model: object) -> tuple[EventRecord, ...]:
        rpm = getattr(model, "value", lambda _k: None)("engine_rpm")
        self.calls.append((time_s, float(rpm) if isinstance(rpm, (int, float)) else None))
        return ()


class _CountingEventRuleProvider(EventRuleProvider):
    provider_id = "test.counting_provider"
    display_name = "Test Counting Provider"
    event_kinds = ("Threshold",)

    def __init__(self) -> None:
        self.instances: list[_CountingEventRule] = []

    def create_rules(self) -> tuple[EventRule, ...]:
        rule = _CountingEventRule()
        self.instances.append(rule)
        return (rule,)


class _StubWatchProvider:
    provider_id = "test.stub_watch"
    display_name = "Stub Watch"
    transport_mode = "can"

    def __init__(self, catalog: DynamicSignalCatalog) -> None:
        self._catalog = catalog
        self._active_plan: DynamicWatchPlan | None = None
        self.revision = 0

    def capabilities(self) -> DynamicWatchCapabilities:
        return DynamicWatchCapabilities(
            max_groups=4,
            max_bytes_per_group=6,
            allowed_widths=(1, 2, 4),
            base_rate_hz=97.66,
        )

    def catalog_for(self, ecu_identity: Mapping[str, object] | None = None) -> DynamicSignalCatalog:
        del ecu_identity
        return self._catalog

    def plan(
        self,
        signals: Sequence[DynamicSignalDef],
        *,
        divider: int = 1,
    ) -> DynamicWatchPlan:
        return DynamicWatchPlan(
            groups=(tuple(signals),),
            divider=divider,
            generation=1,
        )

    def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
        del connection
        self._active_plan = plan
        self.revision += 1
        return DynamicWatchStatus(
            active=True,
            confirmed=True,
            generation=plan.generation,
            group_count=len(plan.groups),
            signal_keys=plan.signal_keys,
        )

    def clear(self, connection: object) -> DynamicWatchStatus:
        del connection
        self._active_plan = None
        self.revision += 1
        return DynamicWatchStatus(active=False)

    def status(self) -> DynamicWatchStatus:
        if self._active_plan is None:
            return DynamicWatchStatus(active=False)
        return DynamicWatchStatus(
            active=True,
            confirmed=True,
            generation=self._active_plan.generation,
            group_count=len(self._active_plan.groups),
            signal_keys=self._active_plan.signal_keys,
        )


def _make_ecu_burst_frames(
    *,
    burst_idx: int,
    base_ts: float,
    base_mono: float,
    per_frame_dt: float = 0.0,
) -> list[FrameRecord]:
    """Build 8 ECU frames (0x6F0..0x6F7) plus 8 stock CAN frames (0x280)."""
    rpm = 1000 + burst_idx * 25
    load = 250 + (burst_idx % 50)
    afr = 1470 - (burst_idx % 20)
    boost = 1010 + (burst_idx % 40)
    frames: list[FrameRecord] = []
    payloads: list[tuple[int, bytes]] = [
        (0x6F0, struct.pack(">HH4x", rpm, load)),
        (0x6F1, struct.pack(">HH4x", afr, boost)),
        *((0x6F2 + i, struct.pack(">H6x", 1150 + i)) for i in range(6)),
        *((0x280, struct.pack(">H6x", 6000 + burst_idx * 10 + i)) for i in range(8)),
    ]
    for offset_idx, (arb_id, data) in enumerate(payloads):
        dt = offset_idx * per_frame_dt
        frames.append(
            FrameRecord(
                arbitration_id=arb_id,
                data=data,
                timestamp=base_ts + dt,
                received_monotonic=base_mono + dt,
            )
        )
    return frames


class CanSnapshotCoalescerUnitTest(unittest.TestCase):
    def test_constant_zero_timestamp_falls_back_to_monotonic_clock(self) -> None:
        coalescer = CanSnapshotCoalescer(min_interval_s=0.010)
        emitted: list[float] = []
        for idx in range(30):
            mono = 50.0 + idx * 0.001
            frame = FrameRecord(0x280, b"\x00" * 8, timestamp=0.0, received_monotonic=mono)
            due = coalescer.before_frame(frame, mono)
            if due is not None:
                emitted.append(due.frame_now)
            coalescer.record_frame(frame, mono, decoded=True)
        tail = coalescer.flush_if_due()
        if tail is not None:
            emitted.append(tail.frame_now)
        self.assertEqual(len(emitted), 3)
        for prev, nxt in itertools.pairwise(emitted):
            self.assertGreaterEqual(nxt - prev, 0.0099)

    def test_unix_epoch_timestamps_do_not_alias_to_half_rate(self) -> None:
        coalescer = CanSnapshotCoalescer(min_interval_s=0.010)
        emitted: list[float] = []
        base_epoch = 1_776_000_000.0
        for step in range(20):
            ts = base_epoch + step * 0.010
            mono = 100.0 + step * 0.010
            frame = FrameRecord(0x6F0, b"\x00" * 8, timestamp=ts, received_monotonic=mono)
            due = coalescer.before_frame(frame, mono)
            if due is not None:
                emitted.append(due.domain_time)
            coalescer.record_frame(frame, mono, decoded=True)
        tail = coalescer.flush_if_due()
        if tail is not None:
            emitted.append(tail.domain_time)
        self.assertEqual(len(emitted), 20)

    def test_flush_for_stop_emits_newer_tail_and_skips_zero_dt_duplicate(self) -> None:
        coalescer = CanSnapshotCoalescer(min_interval_s=0.010)
        f1 = FrameRecord(0x6F0, b"\x01" * 8, timestamp=1.000, received_monotonic=10.000)
        coalescer.record_frame(f1, 10.000, decoded=True)
        first = coalescer.flush_if_due()
        self.assertIsNotNone(first)

        # Same timestamp pending -> flush_for_stop must suppress dt=0 duplicate.
        f_dup = FrameRecord(0x6F1, b"\x02" * 8, timestamp=1.000, received_monotonic=10.000)
        coalescer.record_frame(f_dup, 10.000, decoded=True)
        self.assertIsNone(coalescer.flush_for_stop())

        # Strictly newer timestamp within interval -> flush_for_stop emits tail once.
        f_tail = FrameRecord(0x6F1, b"\x03" * 8, timestamp=1.004, received_monotonic=10.004)
        coalescer.record_frame(f_tail, 10.004, decoded=True)
        flushed = coalescer.flush_for_stop()
        self.assertIsNotNone(flushed)
        assert flushed is not None
        self.assertAlmostEqual(flushed.domain_time, 1.004, places=6)
        self.assertIsNone(coalescer.flush_for_stop())

    def test_flush_if_due_with_now_flushes_idle_tail_and_ignores_earlier_now(self) -> None:
        coalescer = CanSnapshotCoalescer(min_interval_s=0.010)
        f0 = FrameRecord(0x6F0, b"\x01" * 8, timestamp=100.000, received_monotonic=100.000)
        coalescer.record_frame(f0, 100.000, decoded=True)
        self.assertIsNone(coalescer.flush_if_due(now=99.000))
        self.assertIsNone(coalescer.flush_if_due(now=100.009))
        emitted0 = coalescer.flush_if_due(now=100.010)
        self.assertIsNotNone(emitted0)
        assert emitted0 is not None
        self.assertAlmostEqual(emitted0.domain_time, 100.000, places=6)

        # Frame arriving < 10 ms after f0 opens a new window and flushes once idle for 10 ms.
        f1 = FrameRecord(0x6F0, b"\x02" * 8, timestamp=100.004, received_monotonic=100.004)
        coalescer.record_frame(f1, 100.004, decoded=True)
        self.assertIsNone(coalescer.flush_if_due(now=100.000))
        self.assertIsNone(coalescer.flush_if_due(now=100.013))
        emitted1 = coalescer.flush_if_due(now=100.014)
        self.assertIsNotNone(emitted1)
        assert emitted1 is not None
        self.assertAlmostEqual(emitted1.domain_time, 100.004, places=6)
        self.assertIsNone(coalescer.flush_if_due(now=100.500))

    def test_time_domain_switch_from_hw_ts_to_recording_elapsed_preserves_first_frame(
        self,
    ) -> None:
        coalescer = CanSnapshotCoalescer(min_interval_s=0.010)
        pre_start = FrameRecord(
            0x6F0,
            b"\x01" * 8,
            timestamp=1_776_000_000.0,
            received_monotonic=100.000,
        )
        coalescer.record_frame(pre_start, 100.000, decoded=True)
        first_emit = coalescer.flush_if_due(now=100.020)
        self.assertIsNotNone(first_emit)
        assert first_emit is not None
        self.assertEqual(first_emit.time_domain, "hw_ts")

        first_trc = FrameRecord(
            0x6F0,
            b"\x02" * 8,
            timestamp=1_776_000_000.003,
            received_monotonic=100.003,
            recording_elapsed=0.003,
            recording_started=100.000,
        )
        coalescer.record_frame(first_trc, 100.003, decoded=True)
        flushed = coalescer.flush_for_stop()
        self.assertIsNotNone(flushed)
        assert flushed is not None
        self.assertEqual(flushed.time_domain, "recording_elapsed")
        self.assertAlmostEqual(flushed.domain_time, 0.003, places=6)


class CanCoalescingAndWatchFilteringControllerTest(unittest.TestCase):
    def _make_controller(
        self,
        *,
        clock: _FakeClock | None = None,
        can_snapshot_interval_s: float = 0.010,
        event_provider: _CountingEventRuleProvider | None = None,
    ) -> tuple[dashboard_controller.DashboardController, _FakeClock]:
        used_clock = _FakeClock() if clock is None else clock
        host = create_plugin_host(include_entry_points=False, plugin_dirs=())
        host.can_decoders.register(_MultiFrameCanDecoder())
        if event_provider is not None:
            host.event_rules.register(event_provider)
        ctrl = dashboard_controller.DashboardController(
            model=TelemetryModel(can_decoders=host.can_decoders),
            settings=dashboard_settings.Settings(record_trc=False),
            inbox=Inbox(used_clock),
            clock=used_clock,
            plugin_host=host,
            can_snapshot_interval_s=can_snapshot_interval_s,
        )
        return ctrl, used_clock

    def test_sm2_usb_batches_coalesce_without_zero_dt_or_torn_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mlg_path = Path(directory) / "sm2_coalesced.mlg"
            ctrl, clock = self._make_controller()
            try:
                port = ctrl.allocate_source_port()
                port.post(SourceStatus("connected", "sm2:can", at=clock.monotonic()))
                ctrl.pump(now=clock.monotonic())
                self.assertTrue(ctrl.start_recording(mlg_path))

                # 25 bursts at 10.24 ms cadence (~97.66 Hz), plus intermediate stock batches
                # every 3.4 ms so total bus load is ~1,560 frames/s with identical timestamps
                # inside each USB RX batch.
                base_wall = clock.wall_time()
                base_mono = clock.monotonic()
                total_frames = 0
                for burst_idx in range(25):
                    dt = burst_idx * 0.01024
                    clock._monotonic = base_mono + dt
                    clock._wall_time = base_wall + dt
                    for frame in _make_ecu_burst_frames(
                        burst_idx=burst_idx,
                        base_ts=base_wall + dt,
                        base_mono=base_mono + dt,
                        per_frame_dt=0.0,
                    ):
                        port.post(frame)
                        total_frames += 1
                    ctrl.pump(now=clock.monotonic())

                    # Intermediate stock-CAN-only USB batch 3.5 ms later (within 10 ms window).
                    sub_dt = dt + 0.0035
                    clock._monotonic = base_mono + sub_dt
                    clock._wall_time = base_wall + sub_dt
                    for s_idx in range(4):
                        port.post(
                            FrameRecord(
                                0x280,
                                struct.pack(">H6x", 6000 + burst_idx * 10 + s_idx),
                                timestamp=base_wall + sub_dt,
                                received_monotonic=base_mono + sub_dt,
                            )
                        )
                        total_frames += 1
                    ctrl.pump(now=clock.monotonic())

                stats = ctrl.model.stats(now=clock.monotonic())
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
            finally:
                ctrl.close(timeout=5.0)

            self.assertEqual(total_frames, 500)
            # Frame rate and snapshot rate are clearly separated.
            self.assertGreater(stats.telemetry_frame_hz, 1_000.0)
            self.assertLessEqual(stats.snapshot_hz, 115.0)
            self.assertGreaterEqual(stats.snapshot_hz, 70.0)

            self.assertTrue(mlg_path.is_file())
            _header, _fields, records, _markers = read_f32_records(mlg_path)
            # 25 bursts + at most 1 final stop flush from the trailing +3.5 ms stock batch.
            self.assertGreaterEqual(len(records), 25)
            self.assertLessEqual(len(records), 26)
            # Zero dt = 0.000 ms duplicates across the entire capture.
            dts = [
                records[i + 1]["Elapsed"] - records[i]["Elapsed"] for i in range(len(records) - 1)
            ]
            self.assertTrue(all(dt > 0.0005 for dt in dts), f"found zero-dt duplicate: {dts}")
            # Every regular coalesced step respects the 10 ms cadence.
            for dt in dts[:-1]:
                self.assertGreaterEqual(dt, 0.0099)
            # First row has all signals from the first trailing-edge window (no torn burst).
            self.assertAlmostEqual(records[0]["engine_rpm"], 1000.0, places=1)
            self.assertAlmostEqual(records[0]["afr"], 14.70, places=2)
            self.assertAlmostEqual(records[0]["vehicle_speed_kmh"], 60.03, places=2)
            self.assertFalse(math.isnan(records[0]["manifold_kpa"]))

    def test_per_frame_500kbps_can_bus_respects_configured_interval_and_slice_invariance(
        self,
    ) -> None:
        # Build 0.50 s of per-frame 500 kbps CAN traffic (~1,750 frames/s):
        # 8-frame ECU bursts every 10.24 ms (0.25 ms inter-frame) + stock CAN every 1.0 ms.
        base_wall = 1_776_000_000.0
        base_mono = 200.0
        stream: list[FrameRecord] = []
        for burst_idx in range(49):
            t_burst = burst_idx * 0.01024
            stream.extend(
                _make_ecu_burst_frames(
                    burst_idx=burst_idx,
                    base_ts=base_wall + t_burst,
                    base_mono=base_mono + t_burst,
                    per_frame_dt=0.00025,
                )
            )
        stream.sort(key=lambda fr: fr.timestamp or 0.0)

        def _run_with_budget(
            max_events: int,
            interval_s: float,
            *,
            record: bool,
        ) -> tuple[list[float], int, int, list[dict[str, float]]]:
            ev_prov = _CountingEventRuleProvider()
            clock = _FakeClock(monotonic=base_mono, wall_time=base_wall)
            ctrl, _ = self._make_controller(
                clock=clock,
                can_snapshot_interval_s=interval_s,
                event_provider=ev_prov,
            )
            try:
                port = ctrl.allocate_source_port()
                port.post(SourceStatus("connected", "pcan", at=base_mono))
                ctrl.pump(now=base_mono)
                with tempfile.TemporaryDirectory() as td:
                    mlg_path = Path(td) / "slice.mlg"
                    if record:
                        self.assertTrue(ctrl.start_recording(mlg_path))
                    for fr in stream:
                        port.post(fr)
                    end_mono = base_mono + 0.52
                    clock._monotonic = end_mono
                    while True:
                        res = ctrl.pump_step(
                            dashboard_controller.PumpBudget(
                                max_events=max_events,
                                max_replay_items=64,
                                max_ns=0,
                            ),
                            now=end_mono,
                        )
                        if not res.more_work:
                            break
                    groups = ctrl.model.stats(end_mono).completed_groups
                    rule_calls = len(ev_prov.instances[-1].calls)
                    rows: list[dict[str, float]] = []
                    if record:
                        ctrl.stop_recording()
                        self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
                        _hdr, _flds, raw_rows, _m = read_f32_records(mlg_path)
                        rows = [{k: float(v) for k, v in r.items()} for r in raw_rows]
                        times = [round(r["Elapsed"], 5) for r in rows]
                        rule_calls = len(ev_prov.instances[-1].calls)
                    else:
                        times = [round(float(t), 5) for t, _ in ev_prov.instances[-1].calls]
                    return times, groups, rule_calls, rows
            finally:
                ctrl.close(timeout=5.0)

        # Slice invariance: tiny 3-event budget produces identical MLG timestamps and EventDetector
        # calls as an unlimited 10,000-event budget.
        times_small, groups_small, ev_small, rows_small = _run_with_budget(3, 0.010, record=True)
        times_large, groups_large, ev_large, rows_large = _run_with_budget(
            10_000, 0.010, record=True
        )
        self.assertEqual(times_small, times_large)
        self.assertEqual(groups_small, groups_large)
        self.assertEqual(ev_small, ev_large)
        # EventDetector runs once per coalesced snapshot (never duplicated across live + record).
        self.assertEqual(ev_small, len(times_small))
        # 49 bursts in 0.50 s at 10 ms trailing-edge cadence -> exactly 49 coherent rows.
        self.assertEqual(len(rows_small), 49)
        self.assertEqual(len(rows_large), 49)
        dts = [times_small[i + 1] - times_small[i] for i in range(len(times_small) - 1)]
        self.assertTrue(all(dt > 0.0001 for dt in dts), dts)
        for dt in dts:
            self.assertGreaterEqual(dt, 0.0099)
        # Every row has coherent signals from the same ECU burst (zero 1-burst tear).
        for burst_idx, row in enumerate(rows_small):
            self.assertAlmostEqual(row["engine_rpm"], 1000.0 + burst_idx * 25.0, places=1)
            self.assertAlmostEqual(row["engine_load_pct"], (250 + burst_idx % 50) * 0.1, places=1)
            self.assertAlmostEqual(row["afr"], (1470 - burst_idx % 20) * 0.01, places=2)
            self.assertAlmostEqual(row["manifold_kpa"], (1010 + burst_idx % 40) * 0.1, places=1)
            self.assertAlmostEqual(
                row["vehicle_speed_kmh"], (6000 + burst_idx * 10 + 7) * 0.01, places=2
            )

        # Without recording, EventDetector runs on the same coalesced cadence (no per-frame storm).
        _live_times, live_groups, live_ev, _live_rows = _run_with_budget(
            10_000, 0.010, record=False
        )
        self.assertEqual(live_ev, live_groups)
        self.assertEqual(live_groups, groups_large)

        # Configurable cadence: 20 ms (50 Hz) roughly halves emitted rows.
        times_50hz, _groups_50hz, _ev_50hz, _rows_50hz = _run_with_budget(
            10_000, 0.020, record=True
        )
        self.assertGreaterEqual(len(times_50hz), 24)
        self.assertLessEqual(len(times_50hz), 27)

    def test_inactive_watch_tap_channels_excluded_and_active_watch_included(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ctrl, clock = self._make_controller()
            # Register 60 watch:* channels via legacy bulk CAN protocol tap (like nulz.vq v1.9.0).
            bulk_watch_params = tuple(
                ProtocolParameter(
                    param_id=f"w{i}",
                    key=f"watch:bulk_signal_{i:03d}",
                    label=f"Bulk {i}",
                    unit="V",
                    group="Dynamic Watch",
                    digits=2,
                )
                for i in range(60)
            )
            passive_param = ProtocolParameter(
                param_id="passive",
                key="watch:passive_ram_sig",
                label="Passive RAM",
                unit="V",
                group="Dynamic Watch",
                digits=2,
            )
            ctrl.register_can_protocol_tap(
                "legacy_watch_catalog",
                lambda _frame, _now: None,
                (*bulk_watch_params, passive_param),
            )

            # Register a stub DynamicWatchProvider with 2 selectable signals from that catalog.
            watch_cat = DynamicSignalCatalog(
                catalog_id="test.watch",
                ecu_families=("test_ecu",),
                signals=(
                    DynamicSignalDef(
                        channel=ChannelDef(
                            key="watch:bulk_signal_001",
                            label="Active Watch 1",
                            group="Engine",
                            unit="V",
                            digits=2,
                        ),
                        binding=DynamicBinding(kind="ram", address=0xFFFF1000, width=2),
                        codec=LinearCodec(factor=0.01, offset=0.0),
                    ),
                    DynamicSignalDef(
                        channel=ChannelDef(
                            key="watch:bulk_signal_002",
                            label="Active Watch 2",
                            group="Engine",
                            unit="V",
                            digits=2,
                        ),
                        binding=DynamicBinding(kind="ram", address=0xFFFF1004, width=2),
                        codec=LinearCodec(factor=0.01, offset=0.0),
                    ),
                ),
            )
            watch_prov = _StubWatchProvider(watch_cat)
            ctrl.plugin_host.dynamic_watch.register(watch_prov)

            stop_ev = threading.Event()
            dummy_worker = threading.Thread(target=lambda: stop_ev.wait(5.0), daemon=True)
            dummy_worker.start()
            try:
                ctrl.worker = dummy_worker
                ctrl.control_requests = ControlMailbox(capacity=32)
                ctrl.source_state = "connected"
                ctrl.control_active = True
                ctrl.pcan_listen_only = False

                # 1) Watch OFF: cached bindings, MLG header, and CSV header contain 0 watch:* cols.
                self.assertFalse(any(b.key.startswith("watch:") for b in ctrl._mlg_bindings))
                mlg_off = root / "watch_off.mlg"
                self.assertTrue(ctrl.start_recording(mlg_off))
                port = ctrl.allocate_source_port()
                t0 = clock.advance(0.02)
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 2200, 310), t0, t0))
                ctrl.pump(now=t0)
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))

                fields_off = [f.name for f in mlvlg.read_fields(mlg_off)]
                self.assertFalse(any(name.startswith("watch:") for name in fields_off))
                self.assertIn("engine_rpm", fields_off)

                csv_off = root / "watch_off.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_off, force=True))
                t1 = clock.advance(0.02)
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 2300, 320), t1, t1))
                ctrl.pump(now=t1)
                ctrl.stop_recording()
                header_line = csv_off.read_text(encoding="utf-8").splitlines()[0]
                self.assertNotIn("Bulk 0", header_line)
                self.assertNotIn("watch:", header_line)

                # 2) Passively decoded 0x6F9 watch signal (without watch_manager.apply):
                # only watch:passive_ram_sig is included, all 60 inactive bulk signals excluded.
                t2 = clock.advance(0.02)
                port.post(FrameRecord(0x6F9, struct.pack(">H6x", 1234), t2, t2))
                ctrl.pump(now=t2)
                mlg_passive = root / "watch_passive.mlg"
                self.assertTrue(ctrl.start_recording(mlg_passive))
                t3 = clock.advance(0.02)
                port.post(FrameRecord(0x6F9, struct.pack(">H6x", 1250), t3, t3))
                ctrl.pump(now=t3)
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))

                passive_cols = set(dashboard_replay.load_mlg(mlg_passive).columns)
                self.assertIn("watch:passive_ram_sig", passive_cols)
                self.assertEqual(
                    {c for c in passive_cols if c.startswith("watch:")},
                    {"watch:passive_ram_sig"},
                )

                # 3) Active Dynamic Watch plan via watch_manager.apply:
                # only the 2 active plan signals are included; all other 59 watch:* excluded.
                ctrl.watch_manager.apply(watch_prov.provider_id, watch_cat.signals)
                mlg_active = root / "watch_active.mlg"
                self.assertTrue(ctrl.start_recording(mlg_active))
                ctrl.model.set_value("watch:bulk_signal_001", 1.11)
                ctrl.model.set_value("watch:bulk_signal_002", 2.22)
                t4 = clock.advance(0.02)
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 3000, 400), t4, t4))
                ctrl.pump(now=t4)
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))

                active_cols = set(dashboard_replay.load_mlg(mlg_active).columns)
                self.assertEqual(
                    {c for c in active_cols if c.startswith("watch:")},
                    {"watch:bulk_signal_001", "watch:bulk_signal_002"},
                )
            finally:
                stop_ev.set()
                dummy_worker.join(timeout=1.0)
                ctrl.close(timeout=5.0)

    def test_sustained_1500_fps_can_capture_with_630_inactive_watch_channels_never_aborts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mlg_path = Path(directory) / "sustained_1600fps.mlg"
            ctrl, clock = self._make_controller()
            # Simulate 630 inactive watch:* channels registered on mount.
            inactive_watch = tuple(
                ProtocolParameter(
                    param_id=f"w{i}",
                    key=f"watch:inactive_sig_{i:04d}",
                    label=f"Inactive {i}",
                    unit="V",
                    group="Dynamic Watch",
                    digits=2,
                )
                for i in range(630)
            )
            ctrl.register_can_protocol_tap("bulk_watch", lambda _f, _n: None, inactive_watch)

            try:
                port = ctrl.allocate_source_port()
                port.post(SourceStatus("connected", "sm2:can", at=clock.monotonic()))
                ctrl.pump(now=clock.monotonic())
                self.assertTrue(ctrl.start_recording(mlg_path))

                # 2.0 s at 1,600 frames/s (200 bursts * 16 frames = 3,200 decoded CAN frames).
                base_wall = clock.wall_time()
                base_mono = clock.monotonic()
                for burst_idx in range(200):
                    dt = burst_idx * 0.010
                    clock._monotonic = base_mono + dt
                    clock._wall_time = base_wall + dt
                    for frame in _make_ecu_burst_frames(
                        burst_idx=burst_idx,
                        base_ts=base_wall + dt,
                        base_mono=base_mono + dt,
                        per_frame_dt=0.0,
                    ):
                        port.post(frame)
                    ctrl.pump(now=clock.monotonic())

                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
                notices = ctrl.drain_notices()
                self.assertFalse(
                    any(n.severity == "error" for n in notices),
                    f"unexpected error notices: {notices}",
                )
                self.assertIn("MLG: saved sustained_1600fps.mlg", ctrl.record_status)
            finally:
                ctrl.close(timeout=5.0)

            validation = mlvlg.validate_mlg(mlg_path)
            self.assertEqual(validation.data_records, 200)
            fields = mlvlg.read_fields(mlg_path)
            self.assertFalse(any(f.name.startswith("watch:") for f in fields))
            self.assertLess(len(fields), 100)

    def test_passive_can_protocol_tap_frames_also_coalesce(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mlg_path = Path(directory) / "dbc_tap.mlg"
            ctrl, clock = self._make_controller()
            tap_param = ProtocolParameter(
                param_id="eng.rpm",
                key="dbc:eng.rpm",
                label="DBC RPM",
                unit="RPM",
                logparam="dbc:eng.rpm",
            )
            ctrl.register_can_protocol_tap(
                "dbc_can",
                lambda frame, now: (
                    ProtocolSample(
                        protocol_id="dbc_can",
                        timestamp=now,
                        values={"dbc:eng.rpm": float(struct.unpack(">H", frame.data[:2])[0])},
                    )
                    if frame.arbitration_id == 0x333
                    else None
                ),
                (tap_param,),
            )
            try:
                port = ctrl.allocate_source_port()
                port.post(SourceStatus("connected", "pcan", at=clock.monotonic()))
                ctrl.pump(now=clock.monotonic())
                self.assertTrue(ctrl.start_recording(mlg_path))

                # 50 matching DBC frames over 5 ms (10,000 Hz burst) + 1 frame 15 ms later.
                t0 = clock.advance(0.01)
                for idx in range(50):
                    ts = t0 + idx * 0.0001
                    port.post(FrameRecord(0x333, struct.pack(">H6x", 2000 + idx), ts, ts))
                t1 = t0 + 0.015
                port.post(FrameRecord(0x333, struct.pack(">H6x", 3500), t1, t1))
                clock._monotonic = t1
                ctrl.pump(now=t1)
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
            finally:
                ctrl.close(timeout=5.0)

            _hdr, _flds, rows, _m = read_f32_records(mlg_path)
            self.assertEqual(len(rows), 2)
            self.assertAlmostEqual(rows[-1]["dbc:eng.rpm"], 3500.0, places=1)

    def test_delayed_can_flush_with_external_sensor_preserves_history_and_monotonic_times(
        self,
    ) -> None:
        clock = _FakeClock(monotonic=100.0, wall_time=1_776_000_000.0)
        ctrl, _ = self._make_controller(clock=clock)
        listener_times: list[float] = []
        ctrl.add_snapshot_listener(lambda _vals, ts, _seek: listener_times.append(ts))
        try:
            port = ctrl.allocate_source_port()
            port.post(SourceStatus("connected", "pcan", at=100.0))
            ctrl.pump(now=100.0)

            # Build 100 historical live points across 0.00 .. 4.95 s (50 ms spacing).
            for step in range(100):
                t = 100.0 + step * 0.05
                clock._monotonic = t
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 2000 + step, 300), t, t))
                ctrl.pump(now=t + 0.015)
            self.assertEqual(len(ctrl.history._times), 100)
            self.assertAlmostEqual(ctrl.history.latest_time or 0.0, 4.95, places=3)

            # Attach an external sensor and deliver an inbox sample 2 ms after a pending CAN frame.
            ext_origin = Origin("external", 1, ctrl.generation)
            ext_port = ctrl.inbox.producer(ext_origin)
            ctrl._external_sensor_by_origin[ext_origin] = "ext-wb"
            clock._monotonic = 105.000
            port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 3500, 400), 105.000, 105.000))
            clock._monotonic = 105.002
            ext_port.post(
                ExternalSensorSample(
                    source_id="ext-wb",
                    timestamp=105.002,
                    values={"wb_afr": 13.5},
                )
            )
            clock._monotonic = 105.003
            ctrl.pump(now=105.003)
            # Flush the delayed CAN snapshot 12 ms later; history must NOT be wiped.
            clock._monotonic = 105.015
            ctrl.pump(now=105.015)
            self.assertGreaterEqual(len(ctrl.history._times), 101)
            self.assertAlmostEqual(ctrl.history.latest_time or 0.0, 5.002, places=6)

            # An external sample >= 10 ms after a pending CAN frame flushes the CAN window first.
            seen_order: list[tuple[float, float | None]] = []
            ctrl.add_snapshot_listener(
                lambda vals, ts, _seek: seen_order.append((ts, vals.get("ext:wb_afr")))
            )
            clock._monotonic = 105.020
            port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 3550, 405), 105.020, 105.020))
            clock._monotonic = 105.035
            ext_port.post(
                ExternalSensorSample(
                    source_id="ext-wb",
                    timestamp=105.035,
                    values={"wb_afr": 12.1},
                )
            )
            ctrl.pump(now=105.036)
            self.assertEqual(len(seen_order), 2)
            # First snapshot is the flushed CAN window (prior wb_afr=13.5), second is new wb_afr.
            self.assertAlmostEqual(seen_order[0][1] or 0.0, 13.5, places=2)
            self.assertAlmostEqual(seen_order[1][1] or 0.0, 12.1, places=2)

            # Also test CAN-tapped external sensor (aem_xseries_can) firing mid-window.
            aem_cfg = TransportConfig(
                provider_id="external-sensor",
                interface="aem_xseries_can",
                channel="0x180",
            )
            aem_conn = ExternalSensorConnection(aem_cfg, parser=AemXSeriesCanParser(can_id=0x180))
            ctrl.attach_external_sensor(
                aem_cfg,
                sensor_id="aem_can",
                connection=aem_conn,
                start_thread=False,
            )
            clock._monotonic = 105.050
            port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 3600, 410), 105.050, 105.050))
            # Valid AEM X-Series CAN frame (lambda=0.85, vbat=13.8 V, valid bit 0x80 at byte 6).
            aem_payload = struct.pack(">HhBBBB", 8500, 0, 138, 0, 0x80, 0x00)
            clock._monotonic = 105.054
            port.post(
                FrameRecord(
                    0x180,
                    aem_payload,
                    105.054,
                    105.054,
                    is_extended_id=True,
                )
            )
            ctrl.pump(now=105.055)
            self.assertAlmostEqual(float(ctrl.model.value("ext:wb_lambda")), 0.85, places=3)
            clock._monotonic = 105.065
            ctrl.pump(now=105.065)

            self.assertGreaterEqual(len(ctrl.history._times), 102)
            snap_times = list(ctrl.model._snapshot_times)
            self.assertTrue(
                all(b >= a for a, b in itertools.pairwise(snap_times)),
                f"non-monotonic _snapshot_times: {snap_times}",
            )
            self.assertTrue(
                all(b >= a for a, b in itertools.pairwise(listener_times)),
                f"non-monotonic listener timestamps: {listener_times}",
            )
        finally:
            ctrl.close(timeout=5.0)

    def test_idle_tail_and_pre_pause_snapshot_preserved_before_mlg_gap_bridging(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mlg_path = Path(directory) / "pause_bridge.mlg"
            clock = _FakeClock(monotonic=100.0, wall_time=1_776_000_000.0)
            ctrl, _ = self._make_controller(clock=clock)
            try:
                port = ctrl.allocate_source_port()
                port.post(SourceStatus("connected", "pcan", at=100.0))
                ctrl.pump(now=100.0)
                self.assertTrue(ctrl.start_recording(mlg_path))

                # Emit f0 at 100.000 (RPM=5000), then f1 at 100.004 (RPM=6500) within 10 ms.
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 5000, 400), 100.000, 100.000))
                ctrl.pump(now=100.015)
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 6500, 450), 100.004, 100.004))
                ctrl.pump(now=100.008)
                # Bus pauses for 2 s with NO idle pump; f2 arrives at 102.000 (RPM=1000).
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 1000, 200), 102.000, 102.000))
                ctrl.pump(now=102.015)
                # Idle tail f3 arrives at 102.004 (RPM=1800) and flushes on idle pump at +15 ms.
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 1800, 220), 102.004, 102.004))
                ctrl.pump(now=102.020)

                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
            finally:
                ctrl.close(timeout=5.0)

            _hdr, _flds, rows, _m = read_f32_records(mlg_path)
            rpms = [round(float(r["engine_rpm"]), 1) for r in rows]
            self.assertIn(5000.0, rpms)
            self.assertIn(6500.0, rpms)
            self.assertIn(1000.0, rpms)
            self.assertIn(1800.0, rpms)
            # Bridge row(s) inside the 2-second gap (0.5 s .. 1.9 s) must carry pre-pause 6500.0.
            gap_rows = [r for r in rows if 0.5 < float(r["Elapsed"]) < 1.9]
            self.assertTrue(gap_rows, f"expected bridged gap rows in {rows}")
            for gap_row in gap_rows:
                self.assertAlmostEqual(float(gap_row["engine_rpm"]), 6500.0, places=1)

    def test_stop_recording_preserves_deferred_row_and_can_tail_when_async_writer_busy(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mlg_path = Path(directory) / "busy_stop.mlg"
            clock = _FakeClock(monotonic=100.0, wall_time=1_776_000_000.0)
            ctrl, _ = self._make_controller(clock=clock)
            try:
                port = ctrl.allocate_source_port()
                port.post(SourceStatus("connected", "pcan", at=100.0))
                ctrl.pump(now=100.0)
                self.assertTrue(ctrl.start_recording(mlg_path))
                recorder = ctrl.recorder
                assert isinstance(recorder, AsyncMlgWriter)

                # Row 0 (RPM=2000) accepted normally.
                port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 2000, 300), 100.000, 100.000))
                ctrl.pump(now=100.015)

                # Simulate lock contention: try_put() returns "busy" for both row 1 and stop tail.
                with mock.patch.object(recorder, "try_put", return_value="busy"):
                    # Row 1 (RPM=3000) flushes on window exit and gets stored in _deferred_mlg_row.
                    port.post(FrameRecord(0x6F0, struct.pack(">HH4x", 3000, 350), 100.020, 100.020))
                    ctrl.pump(now=100.035)
                    self.assertIsNotNone(ctrl._deferred_mlg_row)

                    # Trailing CAN frame (RPM=4000) sits pending in coalescer when stop runs.
                    ctrl.model.ingest_frame(
                        FrameRecord(0x6F0, struct.pack(">HH4x", 4000, 400), 100.040, 100.040),
                        now=100.040,
                        record_snapshot=False,
                    )
                    ctrl._can_coalescer.record_frame(
                        FrameRecord(0x6F0, struct.pack(">HH4x", 4000, 400), 100.040, 100.040),
                        100.040,
                        decoded=True,
                    )
                    ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))
            finally:
                ctrl.close(timeout=5.0)

            _hdr, _flds, rows, _m = read_f32_records(mlg_path)
            rpms = [round(float(r["engine_rpm"]), 1) for r in rows]
            self.assertEqual(rpms, [2000.0, 3000.0, 4000.0])

    def test_async_mlg_writer_finish_with_items_aborts_on_backlog_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mlg_path = Path(directory) / "overflow_finish.mlg"
            inbox = Inbox()
            origin = Origin("mlg", 1, 0)
            port = inbox.producer(origin)
            bindings = build_bindings()
            writer = AsyncMlgWriter(
                recording_id=1,
                output=mlg_path,
                start_epoch=1_776_000_000.0,
                force=True,
                bindings=bindings,
                port=port,
                backlog=1,
            )
            zeros = tuple(0.0 for _ in bindings)
            row1 = MlgRow(recording_id=1, elapsed=0.01, values=zeros)
            row2 = MlgRow(recording_id=1, elapsed=0.02, values=zeros)
            # Hold _lock briefly so backlog overflows cleanly during finish_with_items().
            writer.finish_with_items((row1, row2))
            self.assertTrue(writer.done.wait(timeout=5.0))
            events: list[object] = []
            while True:
                pulled = inbox.try_pop()
                if pulled.envelope is None:
                    break
                events.append(pulled.envelope.event)
            failed = [ev for ev in events if isinstance(ev, WriterFailed)]
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0].stage, "backlog")


if __name__ == "__main__":
    unittest.main()
