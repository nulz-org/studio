"""Tests for built-in demo channels/generator, DemoSourceProvider API, and CLI integration."""

from __future__ import annotations

import json
import math
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path

from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    STANDARD_SEMANTICS,
    DemoScenarioSpec,
    DemoSourceMode,
    DemoSourceProvider,
    DemoSourceRegistry,
    PluginContext,
    PluginManifest,
    verify_plugin_contract,
)

from nulz import cli, csv_log, presets, road_dyno, settings
from nulz.channels import (
    UNIVERSAL_SEMANTIC_PRIORITY,
    ChannelCatalog,
    ChannelSpec,
    evaluate_alert_rules,
)
from nulz.controller import DashboardController
from nulz.events import EventRecord
from nulz.model import (
    DEMO_CHANNEL_KEYS,
    DemoGenerator,
    FrameRecord,
    SnapshotRecord,
    TelemetryModel,
    demo_channels,
)
from nulz.plugins import (
    AxisBindingRegistry,
    AxisBindingRule,
    EventRule,
    EventRuleProvider,
    PluginHost,
)
from nulz.rom.defs import parse_definition_pack_document
from nulz.rom.engine import RomSession
from nulz.rom.models import AxisDef
from nulz.rom.scaling import ScalingDef
from nulz.rom.tracker import RomLiveTracker, _infer_axis_binding_with_expr
from nulz.sources import ControlMailbox, ControlRequest, SourceStatus, run_demo
from nulz.virtuals import VirtualParam
from nulz.workspace import TabSpec, Workspace


class _SyntheticCanDecoder:
    decoder_id = "test.synthetic_can"
    display_name = "Test Synthetic CAN"
    priority = 20

    def channel_defs(self) -> tuple[ChannelSpec, ...]:
        return (
            ChannelSpec(
                key="ecu_rpm",
                label="ECU RPM",
                group="Engine",
                unit="RPM",
                digits=0,
                semantics=("engine_speed",),
                semantic_priority=10,
            ),
            ChannelSpec(
                key="ecu_load",
                label="ECU Load",
                group="Engine",
                unit="%",
                digits=1,
                semantics=("engine_load",),
                semantic_priority=10,
            ),
            ChannelSpec(
                key="ecu_afr_b1",
                label="AFR Bank 1",
                group="Fuel",
                unit="AFR",
                digits=2,
                semantics=("afr_b1",),
                semantic_priority=10,
            ),
            ChannelSpec(
                key="ecu_afr_b2",
                label="AFR Bank 2",
                group="Fuel",
                unit="AFR",
                digits=2,
                semantics=("afr_b2",),
                semantic_priority=10,
            ),
            ChannelSpec(
                key="ecu_knock_flag",
                label="Knock Flag",
                group="Ignition",
                unit="",
                digits=0,
            ),
        )

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (not is_extended_id) and can_id == 0x510

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id != 0x510 or len(data) < 8:
            return None
        rpm_raw, load_raw, afr1_raw, afr2_raw, knock = struct.unpack(">HHBBH", data[:8])
        return {
            "ecu_rpm": float(rpm_raw),
            "ecu_load": load_raw / 10.0,
            "ecu_afr_b1": afr1_raw / 10.0,
            "ecu_afr_b2": afr2_raw / 10.0,
            "ecu_knock_flag": float(knock),
        }


class _SyntheticKnockRule(EventRule):
    rule_id = "test.knock"
    event_kinds = ("Knock",)

    def __init__(self) -> None:
        self._fired = False

    def reset(self) -> None:
        self._fired = False

    def observe(self, time_s: float, model: object) -> tuple[EventRecord, ...]:
        val_fn = getattr(model, "value", None)
        val = val_fn("ecu_knock_flag") if callable(val_fn) else None
        if isinstance(val, (int, float)) and val >= 1.0 and not self._fired:
            self._fired = True
            return (EventRecord(time=time_s, kind="Knock", label="Synthetic knock", source="auto"),)
        return ()


class _SyntheticKnockRuleProvider(EventRuleProvider):
    provider_id = "test.synthetic_events"
    display_name = "Test Synthetic Events"
    event_kinds = ("Knock",)

    def create_rules(self) -> tuple[EventRule, ...]:
        return (_SyntheticKnockRule(),)


class _FramesDemoProvider:
    source_id = "test.synthetic_frames"
    display_name = "Test Synthetic Frames"
    mode: DemoSourceMode = "frames"
    priority = 20
    interval_seconds = 0.005

    def __init__(self) -> None:
        self.reset_scenarios: list[str | None] = []
        self._tick = 0

    def scenarios(self) -> tuple[DemoScenarioSpec, ...]:
        return (
            DemoScenarioSpec(
                scenario_id="default",
                label="Full Cycle",
                duration_seconds=10.0,
            ),
        )

    def reset(self, *, scenario: str | None = None) -> None:
        self.reset_scenarios.append(scenario)
        self._tick = 0

    def step(self, elapsed_s: float, dt_s: float) -> tuple[FrameRecord, ...]:
        del elapsed_s, dt_s
        self._tick += 1
        rpm = 1500 + (self._tick * 250) % 4000
        load_x10 = 400 + (self._tick * 50) % 500
        afr1_x10 = 132
        afr2_x10 = 134
        knock = 1 if self._tick >= 2 else 0
        payload = struct.pack(">HHBBH", rpm, load_x10, afr1_x10, afr2_x10, knock)
        return (FrameRecord(arbitration_id=0x510, data=payload),)


class _SnapshotDemoProvider:
    source_id = "test.synthetic_snapshots"
    display_name = "Test Synthetic Snapshots"
    mode: DemoSourceMode = "snapshots"
    priority = 50
    interval_seconds = 0.005

    def __init__(self) -> None:
        self._count = 0

    def reset(self, *, scenario: str | None = None) -> None:
        del scenario
        self._count = 0

    def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
        del dt_s
        self._count += 1
        return {"engine_rpm": 2200.0 + self._count * 10.0, "custom_boost_kpa": 145.0 + elapsed_s}


class _DemoPlugin:
    manifest = PluginManifest(
        plugin_id="acme.demo_test",
        name="Acme Demo Test",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("can_decoder", "event_rule", "demo_source"),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_can_decoder(_SyntheticCanDecoder())
        ctx.register_event_rule(_SyntheticKnockRuleProvider())
        ctx.register_demo_source(_FramesDemoProvider())


class BuiltinDemoChannelsAndGeneratorTest(unittest.TestCase):
    def test_demo_channels_metadata_semantics_and_priority(self) -> None:
        specs = demo_channels()
        self.assertEqual(len(specs), 47)
        self.assertEqual(len(DEMO_CHANNEL_KEYS), 47)
        self.assertEqual(tuple(spec.key for spec in specs), DEMO_CHANNEL_KEYS)
        self.assertEqual(len({spec.key for spec in specs}), 47)

        tagged_count = 0
        untagged_count = 0
        for spec in specs:
            if spec.semantics:
                tagged_count += 1
                self.assertEqual(spec.semantic_priority, UNIVERSAL_SEMANTIC_PRIORITY)
                self.assertEqual(UNIVERSAL_SEMANTIC_PRIORITY, 200)
                for tag in spec.semantics:
                    self.assertIn(tag, STANDARD_SEMANTICS)
            else:
                untagged_count += 1
        # Demo channels carry valid standard semantics where appropriate, without requiring
        # every channel to have a semantic tag.
        self.assertGreater(tagged_count, 15)
        self.assertGreater(untagged_count, 10)

        # Higher-priority plugin channels override demo channels in find_by_semantic().
        cat = ChannelCatalog(demo_channels()).with_channels(
            (
                ChannelSpec(
                    key="ecu_rpm",
                    label="ECU RPM",
                    group="Engine",
                    unit="RPM",
                    semantics=("engine_speed",),
                    semantic_priority=10,
                ),
            )
        )
        winner = cat.find_by_semantic("engine_speed")
        self.assertIsNotNone(winner)
        assert winner is not None
        self.assertEqual(winner.key, "ecu_rpm")
        self.assertEqual(
            [s.key for s in cat.by_semantic("engine_speed")],
            ["ecu_rpm", "engine_rpm"],
        )

    def test_demo_generator_pull_road_dyno_timers_knock_and_dfco_zero_false_afr_alert(
        self,
    ) -> None:
        gen = DemoGenerator()
        model = TelemetryModel()
        ws = presets.default_workspace()
        afr_widget = next(w for w in ws.tabs[0].widgets if w.id == "ovr-afr")

        times: list[float] = []
        rpms: list[float] = []
        speeds: list[float] = []
        throttles: list[float] = []
        gears: set[int] = set()
        min_kr = 0.0
        min_kr_cyl2 = 0.0
        min_kr_cyl3 = 0.0
        max_knock_count = 0.0
        max_dfco_afr = 0.0
        afr_alert_hits = 0

        for step_idx in range(1201):
            t = step_idx * 0.02
            snap = gen.next_snapshot(timestamp=t, received_monotonic=t)
            self.assertEqual(set(snap.values.keys()), set(DEMO_CHANNEL_KEYS))
            self.assertTrue(all(math.isfinite(v) for v in snap.values.values()))
            model.ingest_snapshot(snap, now=t)

            vals = snap.values
            times.append(t)
            rpms.append(vals["engine_rpm"])
            speeds.append(vals["vehicle_speed_kmh"])
            throttles.append(vals["throttle_pct"])
            gears.add(int(vals["gear"]))
            min_kr = min(min_kr, vals["knock_retard_deg"])
            min_kr_cyl2 = min(min_kr_cyl2, vals["knock_cyl2_deg"])
            min_kr_cyl3 = min(min_kr_cyl3, vals["knock_cyl3_deg"])
            max_knock_count = max(max_knock_count, vals["knock_count"])
            if vals["afr"] > 18.0:
                max_dfco_afr = max(max_dfco_afr, vals["afr"])
            if evaluate_alert_rules(
                afr_widget.alerts,
                vals,
                widget_channels=afr_widget.ids,
                mode=afr_widget.alert_mode,
            ):
                afr_alert_hits += 1

        # Multi-gear pull matching generic_coupe spans gears 0..4 and exceeds 200 km/h.
        self.assertEqual(gears, {0, 1, 2, 3, 4})
        self.assertEqual(min(speeds), 0.0)
        self.assertGreater(max(speeds), 200.0)

        # Acceleration timers complete both 0-100 and 100-200 km/h.
        run_0_100 = model.acceleration.run("0-100").last
        run_100_200 = model.acceleration.run("100-200").last
        self.assertIsNotNone(run_0_100)
        self.assertIsNotNone(run_100_200)
        assert run_0_100 is not None and run_100_200 is not None
        self.assertGreater(run_0_100.seconds, 3.0)
        self.assertLess(run_0_100.seconds, 8.0)
        self.assertGreater(run_100_200.seconds, 6.0)
        self.assertLess(run_100_200.seconds, 14.0)

        # Road Dyno yields a coherent curve against VEHICLE_DYNO_PRESETS["generic_coupe"].
        dyno = road_dyno.compute_road_dyno_pull(
            times,
            rpms,
            speeds_kmh=speeds,
            throttle_pct=throttles,
            profile=road_dyno.VEHICLE_DYNO_PRESETS["generic_coupe"],
        )
        self.assertIsNotNone(dyno)
        assert dyno is not None
        self.assertGreaterEqual(len(dyno.points), 20)
        self.assertGreater(dyno.peak_hp, 240.0)
        self.assertLess(dyno.peak_hp, 380.0)
        self.assertGreater(dyno.peak_torque_nm, 300.0)
        self.assertLess(dyno.peak_torque_nm, 450.0)

        # Intentional knock event triggers global and per-cylinder retard and increments count.
        self.assertLessEqual(min_kr, -2.0)
        self.assertLessEqual(min_kr_cyl2, -2.0)
        self.assertLessEqual(min_kr_cyl3, -1.0)
        self.assertEqual(max_knock_count, 3.0)

        # DFCO hits lean overrun AFR (>19) without tripping the compound load-gated AFR alert.
        self.assertGreater(max_dfco_afr, 19.0)
        self.assertEqual(afr_alert_hits, 0)


class DemoSourcePluginContractTest(unittest.TestCase):
    def test_registry_ordering_validation_and_contract_verification(self) -> None:
        reg = DemoSourceRegistry()
        snap_prov = _SnapshotDemoProvider()
        frame_prov = _FramesDemoProvider()
        self.assertIsInstance(frame_prov, DemoSourceProvider)
        reg.register(snap_prov)
        reg.register(frame_prov)
        self.assertEqual(
            [p.source_id for p in reg.providers()],
            ["test.synthetic_frames", "test.synthetic_snapshots"],
        )
        self.assertIs(reg.default_provider(), frame_prov)

        class _ReservedProvider:
            source_id = "universal"
            display_name = "Invalid"
            mode: DemoSourceMode = "snapshots"

            def reset(self, *, scenario: str | None = None) -> None:
                del scenario

            def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
                del elapsed_s, dt_s
                return {}

        with self.assertRaises(ValueError):
            reg.register(_ReservedProvider())

        report = verify_plugin_contract(_DemoPlugin())
        self.assertTrue(report.passed, report.issues)
        self.assertEqual(report.errors, ())
        self.assertEqual(report.warnings, ())
        self.assertIn("demo_source", report.owned_capabilities)

    def test_plugin_unload_removes_demo_source_cleanly(self) -> None:
        host = PluginHost()
        host.register_builtin(_DemoPlugin())
        host.load_core(include_entry_points=False)
        self.assertEqual(len(host.demo_sources), 1)
        self.assertTrue(host.unload_plugin("acme.demo_test"))
        self.assertEqual(len(host.demo_sources), 0)


class RunDemoRunnerTest(unittest.TestCase):
    def test_run_demo_frames_mode_stamps_and_captures_rx_only(self) -> None:
        stop = threading.Event()
        events: list[object] = []
        captured: list[FrameRecord] = []
        provider = _FramesDemoProvider()

        def capture(frame: FrameRecord) -> FrameRecord:
            captured.append(frame)
            return frame

        def emit(event: object) -> None:
            events.append(event)
            if sum(1 for item in events if isinstance(item, FrameRecord)) >= 3:
                stop.set()

        mailbox = ControlMailbox(capacity=4)
        mailbox.try_submit_batch(
            (ControlRequest("raw_tx", 0x7E0, b"\x00" * 8, spacing=0.0, request_id=1),)
        )
        run_demo(
            stop,
            emit,
            interval_seconds=0.005,
            control_requests=mailbox,
            provider=provider,
            capture=capture,
            scenario="default",
        )
        self.assertEqual(provider.reset_scenarios, ["default"])
        self.assertEqual(getattr(events[0], "state", None), "connected")
        self.assertEqual(getattr(events[-1], "state", None), "stopped")
        frames = [e for e in events if isinstance(e, FrameRecord)]
        self.assertGreaterEqual(len(frames), 3)
        self.assertEqual(len(captured), len(frames))
        self.assertTrue(
            all(f.timestamp is not None and f.received_monotonic is not None for f in frames)
        )
        # Queued TX must be cancelled, never sent.
        cancelled = [e for e in events if getattr(e, "state", None) == "cancelled"]
        self.assertEqual(len(cancelled), 1)

    def test_run_demo_snapshots_mode_accepts_snapshot_record_and_mapping(self) -> None:
        class _SnapRecProvider:
            source_id = "test.snap_rec"
            display_name = "Test SnapshotRecord"
            mode: DemoSourceMode = "snapshots"

            def __init__(self) -> None:
                self._n = 0

            def reset(self, *, scenario: str | None = None) -> None:
                del scenario
                self._n = 0

            def step(self, elapsed_s: float, dt_s: float) -> SnapshotRecord | dict[str, float]:
                del dt_s
                self._n += 1
                if self._n == 1:
                    return SnapshotRecord(timestamp=elapsed_s, values={"engine_rpm": 1234.0})
                return {"engine_rpm": 2345.0}

        stop = threading.Event()
        events: list[object] = []

        def emit(event: object) -> None:
            events.append(event)
            if sum(1 for item in events if isinstance(item, SnapshotRecord)) >= 2:
                stop.set()

        run_demo(stop, emit, interval_seconds=0.005, provider=_SnapRecProvider())
        snaps = [e for e in events if isinstance(e, SnapshotRecord)]
        self.assertGreaterEqual(len(snaps), 2)
        self.assertEqual(snaps[0].values["engine_rpm"], 1234.0)
        self.assertIsNotNone(snaps[0].received_monotonic)
        self.assertEqual(snaps[1].values["engine_rpm"], 2345.0)

    def test_run_demo_isolates_provider_step_error(self) -> None:
        class _BrokenProvider:
            source_id = "test.broken"
            display_name = "Broken Demo"
            mode: DemoSourceMode = "snapshots"

            def reset(self, *, scenario: str | None = None) -> None:
                del scenario

            def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
                del elapsed_s, dt_s
                raise RuntimeError("boom")

        stop = threading.Event()
        events: list[object] = []
        run_demo(stop, events.append, interval_seconds=0.005, provider=_BrokenProvider())
        statuses = [e for e in events if isinstance(e, SourceStatus)]
        self.assertEqual(statuses[-1].state, "error")
        self.assertIn("boom", statuses[-1].detail)

    def test_rom_axis_binding_prefers_logparam_and_axis_rule_over_demo_fallback(
        self,
    ) -> None:
        default_cat = ChannelCatalog(demo_channels())
        empty_reg = AxisBindingRegistry()
        load_rule_reg = AxisBindingRegistry(
            (
                AxisBindingRule(
                    rule_id="test.bfs_ms",
                    channel_key="bfs_ms",
                    units_any=("ms",),
                    scale_expr="0.5",
                    priority=10,
                ),
            )
        )

        # logparam wins over universal fallback semantics.
        axis_with_lp = AxisDef(
            kind="static",
            name="Load",
            address=None,
            storage_type=None,
            endian="big",
            length=2,
            scaling=ScalingDef(units="%"),
            static_values=(10.0, 90.0),
            logparam="P12",
            semantics=("engine_load",),
        )
        self.assertEqual(
            _infer_axis_binding_with_expr(
                axis_with_lp,
                axis_with_lp.scaling,
                axis_bindings=empty_reg,
                catalog=default_cat,
            ),
            ("P12", 1.0, None),
        )

        # AxisBindingRule wins over universal fallback semantics.
        axis_with_rule = AxisDef(
            kind="static",
            name="BFS",
            address=None,
            storage_type=None,
            endian="big",
            length=2,
            scaling=ScalingDef(units="ms"),
            static_values=(1.0, 12.0),
            semantics=("engine_load",),
        )
        self.assertEqual(
            _infer_axis_binding_with_expr(
                axis_with_rule,
                axis_with_rule.scaling,
                axis_bindings=load_rule_reg,
                catalog=default_cat,
            ),
            ("bfs_ms", 0.5, None),
        )

        # Incompatible axis units reject universal fallback when no logparam/rule matches.
        self.assertEqual(
            _infer_axis_binding_with_expr(
                axis_with_rule,
                axis_with_rule.scaling,
                axis_bindings=empty_reg,
                catalog=default_cat,
            ),
            (None, 1.0, None),
        )

        # Compatible axis units still fall back to universal semantics when nothing else matches.
        rpm_axis = AxisDef(
            kind="static",
            name="RPM",
            address=None,
            storage_type=None,
            endian="big",
            length=2,
            scaling=ScalingDef(units="RPM"),
            static_values=(800.0, 7000.0),
            semantics=("engine_speed",),
        )
        self.assertEqual(
            _infer_axis_binding_with_expr(
                rpm_axis,
                rpm_axis.scaling,
                axis_bindings=empty_reg,
                catalog=default_cat,
            ),
            ("engine_rpm", 1.0, None),
        )

        # Non-fallback plugin semantic channel still outranks axis.logparam.
        plugin_cat = default_cat.with_channels(
            (
                ChannelSpec(
                    key="ecu_load",
                    label="ECU Load",
                    group="Engine",
                    unit="%",
                    semantics=("engine_load",),
                    semantic_priority=10,
                ),
            )
        )
        self.assertEqual(
            _infer_axis_binding_with_expr(
                axis_with_lp,
                axis_with_lp.scaling,
                axis_bindings=load_rule_reg,
                catalog=plugin_cat,
            ),
            ("ecu_load", 1.0, None),
        )

    def test_singleton_provider_reset_and_step_are_serialized(self) -> None:
        class _SingletonProvider:
            source_id = "test.singleton_race"
            display_name = "Singleton Race Demo"
            mode: DemoSourceMode = "snapshots"
            interval_seconds = 0.005

            def __init__(self) -> None:
                self._busy = False
                self._tick = 0
                self.overlap_detected = False
                self.first_ticks: list[int] = []
                self.entered_step = threading.Event()
                self.release_step = threading.Event()

            def reset(self, *, scenario: str | None = None) -> None:
                del scenario
                if self._busy:
                    self.overlap_detected = True
                self._busy = True
                try:
                    self._tick = 0
                finally:
                    self._busy = False

            def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
                del elapsed_s, dt_s
                if self._busy:
                    self.overlap_detected = True
                self._busy = True
                try:
                    cur = self._tick
                    if cur == 0:
                        self.entered_step.set()
                        self.release_step.wait(timeout=0.5)
                    self._tick = cur + 1
                    return {"engine_rpm": float(1000 + cur)}
                finally:
                    self._busy = False

        prov = _SingletonProvider()
        stop1 = threading.Event()
        stop2 = threading.Event()
        ev1: list[object] = []
        ev2: list[object] = []

        def emit2(item: object) -> None:
            ev2.append(item)
            if isinstance(item, SnapshotRecord):
                prov.first_ticks.append(int(item.values["engine_rpm"]) - 1000)
                stop2.set()

        t1 = threading.Thread(target=run_demo, args=(stop1, ev1.append), kwargs={"provider": prov})
        t1.start()
        self.assertTrue(prov.entered_step.wait(timeout=1.0))

        # Request stop on t1 and immediately start t2 on the same provider without joining t1.
        stop1.set()
        t2 = threading.Thread(target=run_demo, args=(stop2, emit2), kwargs={"provider": prov})
        t2.start()
        time.sleep(0.02)
        prov.release_step.set()

        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertFalse(prov.overlap_detected)
        self.assertEqual(prov.first_ticks, [0])

    def test_run_demo_handles_none_and_invalid_provider_interval_seconds(self) -> None:
        class _NoneIntervalProvider:
            source_id = "test.none_interval"
            display_name = "None Interval"
            mode: DemoSourceMode = "snapshots"
            interval_seconds = None

            def reset(self, *, scenario: str | None = None) -> None:
                del scenario

            def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
                del elapsed_s, dt_s
                return {"engine_rpm": 900.0}

        stop = threading.Event()
        ok_events: list[object] = []

        def emit_once(item: object) -> None:
            ok_events.append(item)
            if isinstance(item, SnapshotRecord):
                stop.set()

        run_demo(stop, emit_once, provider=_NoneIntervalProvider())
        self.assertTrue(any(isinstance(e, SnapshotRecord) for e in ok_events))

        for bad_val in ("bad", float("nan"), float("inf"), 0.0, -0.1, True):

            class _BadIntervalProvider:
                source_id = "test.bad_interval"
                display_name = "Bad Interval"
                mode: DemoSourceMode = "snapshots"
                interval_seconds = bad_val

                def reset(self, *, scenario: str | None = None) -> None:
                    del scenario

                def step(self, elapsed_s: float, dt_s: float) -> dict[str, float]:
                    del elapsed_s, dt_s
                    return {"engine_rpm": 900.0}

            mb = ControlMailbox(capacity=4)
            mb.try_submit_batch(
                (ControlRequest("raw_tx", 0x7E0, b"\x00" * 8, spacing=0.0, request_id=7),)
            )
            err_events: list[object] = []
            run_demo(
                threading.Event(),
                err_events.append,
                control_requests=mb,
                provider=_BadIntervalProvider(),
            )
            statuses = [e for e in err_events if isinstance(e, SourceStatus)]
            self.assertTrue(statuses, f"missing error status for interval_seconds={bad_val!r}")
            self.assertEqual(statuses[-1].state, "error")
            cancelled = [e for e in err_events if getattr(e, "state", None) == "cancelled"]
            self.assertEqual(len(cancelled), 1)


class ControllerDemoIntegrationTest(unittest.TestCase):
    def _build_rom_session(self) -> RomSession:
        doc = {
            "schema_version": 1,
            "roms": [
                {
                    "rom_id": {
                        "xmlid": "TESTDEMO1",
                        "internal_id_address": 0,
                        "internal_id_string": "TESTDEMO1",
                        "memmodel": "TEST",
                        "file_size": 256,
                    },
                    "tables": [
                        {
                            "id": "fuel_map",
                            "name": "Fuel Map",
                            "category": "Fuel",
                            "type": "3D",
                            "address": 32,
                            "size_x": 2,
                            "size_y": 2,
                            "storage_type": "uint8",
                            "endian": "big",
                            "scaling": {
                                "units": "raw",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                            "x_axis": {
                                "kind": "static",
                                "name": "RPM",
                                "elements": 2,
                                "static_values": [1000.0, 6000.0],
                                "semantics": ["engine_speed"],
                                "scaling": {
                                    "units": "RPM",
                                    "expression": "x",
                                    "to_raw": "x",
                                    "format": "0",
                                },
                            },
                            "y_axis": {
                                "kind": "static",
                                "name": "Load",
                                "elements": 2,
                                "static_values": [0.0, 100.0],
                                "semantics": ["engine_load"],
                                "scaling": {
                                    "units": "%",
                                    "expression": "x",
                                    "to_raw": "x",
                                    "format": "0.0",
                                },
                            },
                        }
                    ],
                }
            ],
        }
        pack = parse_definition_pack_document(doc)
        return RomSession(pack.roms[0], bytes(256))

    def test_frames_demo_drives_full_pipeline_and_keeps_tx_fail_closed(self) -> None:
        host = PluginHost()
        host.register_builtin(_DemoPlugin())
        host.load_core(include_entry_points=False)

        ws = Workspace(
            version=1,
            tabs=(TabSpec(id="main", name="Main", widgets=()),),
            active_tab_id="main",
            virtuals=(
                VirtualParam(
                    id="afr_delta",
                    name="AFR Delta",
                    formula="ecu_afr_b1 - ecu_afr_b2",
                    unit="AFR",
                    digits=2,
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            ctrl = DashboardController(
                plugin_host=host,
                settings=settings.Settings(
                    workspace=ws,
                    catalog_source="can_decoder:plugin:acme.demo_test",
                ),
                settings_path=settings_path,
            )
            tracker = RomLiveTracker(self._build_rom_session())
            tracker.attach_controller(ctrl)
            tracker.watch_table("fuel_map")
            try:
                self.assertEqual(ctrl.demo_source_selection, "auto")
                self.assertTrue(ctrl.start_demo())
                self.assertEqual(ctrl.active_demo_source_id, "test.synthetic_frames")
                self.assertFalse(ctrl.control_active)
                self.assertTrue(ctrl.pcan_listen_only)

                # Safety gates remain strictly fail-closed during frame-emitting demo.
                self.assertFalse(ctrl.send_can_frame(0x7E0, b"\x00" * 8))
                tx_ok, tx_msg, req_id = ctrl.submit_raw_can_frames(
                    [(0x7E0, b"\x00" * 8, False, False, 0.0)]
                )
                self.assertFalse(tx_ok)
                self.assertIsNone(req_id)
                self.assertIn("demo", tx_msg.lower())

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    ctrl.pump()
                    if (
                        ctrl.model.value("ecu_rpm") is not None
                        and ctrl.events()
                        and tracker.state_for("fuel_map").x_val is not None
                    ):
                        break
                    time.sleep(0.01)

                self.assertIsNotNone(ctrl.model.value("ecu_rpm"))
                afr_delta = ctrl.metric_value("fx:afr_delta")
                self.assertIsInstance(afr_delta, (int, float))
                assert isinstance(afr_delta, (int, float))
                self.assertAlmostEqual(float(afr_delta), -0.2, places=2)
                self.assertTrue(any(ev.kind == "Knock" for ev in ctrl.events()))
                st = tracker.state_for("fuel_map")
                self.assertIsNotNone(st.x_val)
                self.assertIsNotNone(st.y_val)

                # Explicit switch to built-in Demo switches primary source to builtin_demo
                # and emits built-in demo channels without projecting onto plugin CAN channels.
                self.assertTrue(ctrl.start_demo(source_id="universal"))
                self.assertEqual(ctrl.active_demo_source_id, "universal")
                self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    ctrl.pump()
                    if ctrl.model.value("engine_rpm") is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(ctrl.model.value("engine_rpm"))
                self.assertIsNotNone(ctrl.model.value("afr"))
                self.assertIsNone(ctrl.model.value("ecu_rpm"))
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("engine_rpm"))
                self.assertIsNone(ctrl.catalog.get("ecu_rpm"))

                # Demo source selection is session-only and never persisted to settings.json.
                ctrl.store_settings(theme="dark")
                ctrl.flush_settings()
                raw_saved = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertNotIn("demo_source", raw_saved)
                self.assertNotIn("demo", raw_saved)
            finally:
                tracker.detach_controller()
                ctrl.close()

    def test_cli_demo_source_flag_implies_demo_and_validates_conflicts(self) -> None:
        plan = cli.parse_cli(["--demo-source", "universal"])
        self.assertIsInstance(plan, cli.LaunchDashboard)
        assert isinstance(plan, cli.LaunchDashboard)
        self.assertTrue(plan.demo)
        self.assertEqual(plan.demo_source, "universal")

        with self.assertRaises(SystemExit):
            cli.parse_cli(["--mcp-stdio", "--demo-source", "universal"])

    def test_builtin_demo_stays_isolated_from_late_can_decoders(self) -> None:
        host = PluginHost()
        host.load_core(include_entry_points=False)
        ctrl = DashboardController(plugin_host=host)
        try:
            self.assertTrue(ctrl.start_demo(source_id="universal"))
            self.assertIsNone(ctrl.active_demo_provider)
            self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                ctrl.pump()
                if ctrl.model.value("engine_rpm") is not None:
                    break
                time.sleep(0.01)
            self.assertIsNotNone(ctrl.model.value("engine_rpm"))
            self.assertIsNone(ctrl.model.value("ecu_rpm"))

            # Registering a CAN decoder while built-in demo is running must not leak
            # plugin decoder channels into the built-in demo catalog or model stream.
            host.can_decoders.register(_SyntheticCanDecoder())
            ctrl.sync_workspace_runtime()
            assert ctrl.catalog is not None
            self.assertIsNotNone(ctrl.catalog.get("engine_rpm"))
            self.assertIsNone(ctrl.catalog.get("ecu_rpm"))
            for _ in range(5):
                ctrl.pump()
                time.sleep(0.01)
            self.assertIsNotNone(ctrl.model.value("engine_rpm"))
            self.assertIsNone(ctrl.model.value("ecu_rpm"))
        finally:
            ctrl.close()

    def test_new_model_resets_can_frame_decoders_between_sessions(self) -> None:
        class _StatefulDecoder(_SyntheticCanDecoder):
            def __init__(self) -> None:
                self.schema_verified = False
                self.reset_calls = 0

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, float] | None:
                out = super().decode_frame(
                    can_id, data, is_extended_id=is_extended_id, timestamp=timestamp
                )
                if out is not None:
                    self.schema_verified = True
                return out

            def reset(self) -> None:
                self.reset_calls += 1
                self.schema_verified = False

        decoder = _StatefulDecoder()
        host = PluginHost()
        host.can_decoders.register(decoder)
        host.demo_sources.register(_FramesDemoProvider())
        ctrl = DashboardController(
            plugin_host=host,
            settings=settings.Settings(catalog_source="can_decoder"),
        )
        try:
            self.assertTrue(ctrl.start_demo())
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                ctrl.pump()
                if decoder.schema_verified:
                    break
                time.sleep(0.01)
            self.assertTrue(decoder.schema_verified)
            resets_before = decoder.reset_calls

            # Switching to Universal Demo calls new_model(), resetting stateful CAN decoders.
            self.assertTrue(ctrl.start_demo(source_id="universal"))
            self.assertGreater(decoder.reset_calls, resets_before)
            self.assertFalse(decoder.schema_verified)
        finally:
            ctrl.close()

    def test_live_detection_does_not_append_over_completed_recording_events(self) -> None:
        host = PluginHost()
        host.event_rules.register(_SyntheticKnockRuleProvider())
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = DashboardController(plugin_host=host)
            try:
                csv_path = Path(tmp) / "capture.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_path, force=True))
                rec_clock = ctrl.recording_clock
                start_mono = rec_clock.started if rec_clock is not None else 0.0
                ctrl.model.set_value("ecu_knock_flag", 1.0)
                ctrl.record_snapshot(None, start_mono + 0.5)
                ctrl.mark_now("Lap 1", now=start_mono + 1.0)
                ctrl.stop_recording()

                recorded_events = ctrl.events()
                self.assertEqual(len(recorded_events), 2)
                self.assertAlmostEqual(recorded_events[0].time, 0.5, places=3)
                self.assertEqual(recorded_events[1].label, "Lap 1")

                # Continuing live samples after stop_recording() must not pollute recorded events.
                ctrl._live_event_detector.reset()
                ctrl._record_live_sample(start_mono + 50.0)
                self.assertEqual(ctrl.events(), recorded_events)

                # Starting a new model restores live session-relative event detection.
                ctrl.new_model()
                ctrl.model.set_value("ecu_knock_flag", 1.0)
                ctrl._record_live_sample(start_mono + 60.0)
                self.assertEqual(len(ctrl.events()), 1)
                self.assertEqual(ctrl.events()[0].kind, "Knock")
            finally:
                ctrl.close()

    def test_auto_demo_source_respects_builtin_demo_and_active_presets(self) -> None:
        from nulz.plugins.api import PresetProvider
        from nulz.workspace import SessionPreset

        class _PluginWithPresetAndDemo:
            manifest = PluginManifest(
                plugin_id="acme.platform_demo",
                name="Acme Platform Demo",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=("can_decoder", "demo_source", "preset"),
            )

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_can_decoder(_SyntheticCanDecoder())
                ctx.register_demo_source(_FramesDemoProvider())

                class _Prov(PresetProvider):
                    provider_id = "acme.platform_demo.presets"
                    display_name = "Acme Platform Presets"
                    default_preset_id = "acme-default"

                    def presets(self) -> tuple[SessionPreset, ...]:
                        ws = Workspace(
                            version=1,
                            active_tab_id="acme-tab",
                            tabs=(TabSpec(id="acme-tab", name="Acme", widgets=()),),
                        )
                        return (
                            SessionPreset(
                                id="acme-default",
                                name="Acme Default",
                                workspace=ws,
                                builtin=True,
                            ),
                        )

                ctx.register_preset(_Prov())

        class _NoDemoPresetPlugin:
            manifest = PluginManifest(
                plugin_id="acme.nodemo",
                name="Acme NoDemo",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=("can_decoder", "preset"),
            )

            def register_core(self, ctx: PluginContext) -> None:
                class _OtherDecoder(_SyntheticCanDecoder):
                    decoder_id = "acme.nodemo.can"
                    display_name = "Acme NoDemo CAN"

                class _NoDemoProv(PresetProvider):
                    provider_id = "acme.nodemo.presets"
                    display_name = "Acme NoDemo Presets"

                    def presets(self) -> tuple[SessionPreset, ...]:
                        ws = Workspace(
                            version=1,
                            active_tab_id="nd-tab",
                            tabs=(TabSpec(id="nd-tab", name="NoDemo", widgets=()),),
                        )
                        return (
                            SessionPreset(
                                id="acme-nodemo",
                                name="Acme NoDemo Preset",
                                workspace=ws,
                                builtin=True,
                            ),
                        )

                ctx.register_can_decoder(_OtherDecoder())
                ctx.register_preset(_NoDemoProv())

        preset_calls = 0

        class _CountingPlatformPlugin(_PluginWithPresetAndDemo):
            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_can_decoder(_SyntheticCanDecoder())
                ctx.register_demo_source(_FramesDemoProvider())

                class _CountingProv(PresetProvider):
                    provider_id = "acme.platform_demo.presets"
                    display_name = "Acme Platform Presets"
                    default_preset_id = "acme-default"

                    def presets(self) -> tuple[SessionPreset, ...]:
                        nonlocal preset_calls
                        preset_calls += 1
                        ws = Workspace(
                            version=1,
                            active_tab_id="acme-tab",
                            tabs=(TabSpec(id="acme-tab", name="Acme", widgets=()),),
                        )
                        return (
                            SessionPreset(
                                id="acme-default",
                                name="Acme Default",
                                workspace=ws,
                                builtin=True,
                            ),
                        )

                ctx.register_preset(_CountingProv())

        host = PluginHost()
        host.register_builtin(_CountingPlatformPlugin())
        host.register_builtin(_NoDemoPresetPlugin())
        host.load_core(include_entry_points=False)

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            # 1) Clean boot normalizes active_preset_id="demo-preset" in core and resolves "auto"
            # to "universal" even when a plugin default demo provider is registered.
            ctrl = DashboardController(plugin_host=host, settings_path=settings_path)
            try:
                self.assertEqual(ctrl.settings.active_preset_id, presets.BUILTIN_PRESET_ID)
                self.assertEqual(ctrl.settings.active_preset_name, presets.BUILTIN_PRESET_NAME)
                self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
                prov, sid, name = ctrl.resolve_demo_source("auto")
                self.assertIsNone(prov)
                self.assertEqual(sid, "universal")
                self.assertEqual(name, "Universal Semantic Demo")
                self.assertEqual(
                    ctrl.available_demo_sources()[0],
                    ("auto", "Auto (Universal Semantic Demo)", "snapshots"),
                )
                self.assertTrue(ctrl.start_demo())
                self.assertEqual(ctrl.active_demo_source_id, "universal")
                self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
                assert ctrl.virtual_engine is not None
                for vp in presets.default_virtuals():
                    err = ctrl.virtual_engine.error_for(vp.key)
                    self.assertIsNone(err, f"virtual {vp.key} failed on auto demo: {err}")

                # 2) Explicitly previewing a plugin demo on Demo Preset does NOT persist a foreign
                # catalog_source to settings.json, and switching back to "auto" returns universal.
                self.assertTrue(ctrl.start_demo(source_id="test.synthetic_frames"))
                self.assertEqual(ctrl.primary_source().kind, "can_decoder")
                ctrl.flush_settings(timeout=2.0)
                saved = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["active_preset_id"], presets.BUILTIN_PRESET_ID)
                self.assertNotIn("can_decoder", saved.get("catalog_source", ""))
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "universal")
                self.assertTrue(ctrl.start_demo(source_id="auto"))
                self.assertEqual(ctrl.active_demo_source_id, "universal")

                # 3) Active plugin preset resolves to its paired demo provider; repeated calls to
                # available_demo_sources() reuse the cached preset owner map (1 presets() call).
                ctrl.store_settings(
                    active_preset_id="acme-default",
                    active_preset_name="Acme Default",
                )
                self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
                calls_before = preset_calls
                for _ in range(30):
                    self.assertEqual(
                        ctrl.available_demo_sources()[0],
                        ("auto", "Auto (Test Synthetic Frames)", "frames"),
                    )
                self.assertLessEqual(preset_calls - calls_before, 1)
                self.assertTrue(ctrl.start_demo(source_id="auto"))
                self.assertEqual(ctrl.active_demo_source_id, "test.synthetic_frames")

                # 4) Unrelated plugins without demo_source, primary="none", and scoped identities
                # without a matching demo source fall back to universal instead of another plugin.
                ctrl.store_settings(
                    active_preset_id="acme-nodemo",
                    active_preset_name="Acme NoDemo Preset",
                )
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "universal")

                ctrl.store_settings(
                    active_preset_id="user-custom",
                    active_preset_name="Custom",
                    catalog_source="can_decoder:plugin:acme.platform_demo",
                )
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "test.synthetic_frames")
                ctrl.store_settings(catalog_source="can_decoder:plugin:acme.nodemo")
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "universal")
                ctrl.store_settings(catalog_source="can_decoder:decoder:acme.nodemo.can")
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "universal")
                ctrl.store_settings(catalog_source="none")
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "universal")
                ctrl.store_settings(catalog_source="builtin_demo")
                self.assertEqual(ctrl.resolve_demo_source("auto")[1], "universal")
            finally:
                ctrl.close()

            # 5) Restarting headless controller after persisting workspace on clean boot preserves
            # Demo Preset identity and builtin_demo primary source without --demo.
            cfg_headless = Path(tmp) / "headless.json"
            ctrl_h1 = DashboardController(plugin_host=host, settings_path=cfg_headless)
            try:
                ctrl_h1.store_settings(workspace=presets.default_workspace())
                ctrl_h1.flush_settings(timeout=2.0)
            finally:
                ctrl_h1.close()
            ctrl_h2 = DashboardController(plugin_host=host, settings_path=cfg_headless)
            try:
                self.assertEqual(ctrl_h2.settings.active_preset_id, presets.BUILTIN_PRESET_ID)
                self.assertEqual(ctrl_h2.primary_source().kind, "builtin_demo")
            finally:
                ctrl_h2.close()

    def test_empty_or_failed_recording_restores_live_event_detection(self) -> None:
        host = PluginHost()
        host.event_rules.register(_SyntheticKnockRuleProvider())
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = DashboardController(plugin_host=host)
            try:
                # 1. Empty CSV recording (0 rows) releases recording ownership.
                csv_path = Path(tmp) / "empty.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_path, force=True))
                ctrl.stop_recording()
                self.assertFalse(csv_path.exists())
                ctrl.model.set_value("ecu_knock_flag", 1.0)
                ctrl._record_live_sample(10.0)
                self.assertEqual(len(ctrl.events()), 1)
                self.assertEqual(ctrl.events()[0].kind, "Knock")

                # 2. Failed recording with retained=None releases recording ownership.
                fail_csv = Path(tmp) / "failed.csv"
                failing_rec = csv_log.CsvLogRecorder(
                    fail_csv,
                    catalog=ctrl.base_catalog(),
                    force=True,
                )
                ctrl._reset_recording_markers(fail_csv, None)
                ctrl.recording_failed(failing_rec, OSError("disk full"))
                ctrl.model.set_value("ecu_knock_flag", 1.0)
                ctrl._record_live_sample(20.0)
                self.assertEqual(len(ctrl.events()), 1)
                self.assertEqual(ctrl.events()[0].kind, "Knock")

                # 3. Empty async MLG recording (0 snapshots) releases recording ownership on pump.
                mlg_path = Path(tmp) / "empty.mlg"
                self.assertTrue(ctrl.start_recording(mlg_path, force=True))
                ctrl.stop_recording()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and ctrl._pending_resources:
                    ctrl.pump()
                    time.sleep(0.01)
                ctrl.model.set_value("ecu_knock_flag", 1.0)
                ctrl._record_live_sample(30.0)
                self.assertEqual(len(ctrl.events()), 1)
                self.assertEqual(ctrl.events()[0].kind, "Knock")
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
