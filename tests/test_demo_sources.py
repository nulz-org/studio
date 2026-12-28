"""Tests for semantic demo projection, DemoSourceProvider API, and controller/CLI integration."""

from __future__ import annotations

import json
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

from nulz import cli, csv_log, settings
from nulz.channels import (
    UNIVERSAL_SEMANTIC_PRIORITY,
    ChannelCatalog,
    ChannelSpec,
    universal_channels,
)
from nulz.controller import DashboardController
from nulz.events import EventRecord
from nulz.model import (
    DEMO_CHANNEL_KEYS,
    DemoGenerator,
    FrameRecord,
    SnapshotRecord,
    project_demo_sample,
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


class UniversalSemanticDemoTest(unittest.TestCase):
    def test_universal_channels_carry_standard_semantics_with_fallback_priority(self) -> None:
        specs = {spec.key: spec for spec in universal_channels()}
        for key in DEMO_CHANNEL_KEYS:
            spec = specs[key]
            self.assertTrue(spec.semantics, f"universal channel {key!r} missing semantics")
            self.assertEqual(spec.semantic_priority, UNIVERSAL_SEMANTIC_PRIORITY)
            for tag in spec.semantics:
                self.assertIn(tag, STANDARD_SEMANTICS)

        # Higher-priority plugin channels override universal channels in find_by_semantic().
        cat = ChannelCatalog.default().with_channels(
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

    def test_project_demo_sample_fans_out_banks_converts_units_and_skips_incompatible(
        self,
    ) -> None:
        cat = (
            ChannelCatalog.default()
            .with_channels(
                (
                    ChannelSpec(
                        key="rpm",
                        label="RPM",
                        group="Engine",
                        unit="rpm",
                        digits=0,
                        semantics=("engine_speed",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="norm_load",
                        label="Normalized Load",
                        group="Engine",
                        unit="%",
                        digits=1,
                        semantics=("engine_load",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="bfs_ms",
                        label="Base Fuel Schedule",
                        group="Fuel",
                        unit="ms",
                        digits=2,
                        semantics=("engine_load",),
                        semantic_priority=50,
                    ),
                    ChannelSpec(
                        key="afr_b1",
                        label="AFR B1",
                        group="Fuel",
                        unit="AFR",
                        digits=2,
                        semantics=("afr_b1",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="afr_b2",
                        label="AFR B2",
                        group="Fuel",
                        unit="AFR",
                        digits=2,
                        semantics=("afr_b2",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="lambda_b1",
                        label="Lambda B1",
                        group="Fuel",
                        unit="lambda",
                        digits=3,
                        semantics=("lambda_b1",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="stft_b1",
                        label="STFT B1",
                        group="Fuel",
                        unit="%",
                        digits=2,
                        semantics=("stft_b1",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="stft_b2",
                        label="STFT B2",
                        group="Fuel",
                        unit="%",
                        digits=2,
                        semantics=("stft_b2",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="total_trim_b1",
                        label="Total Trim B1",
                        group="Fuel",
                        unit="%",
                        digits=2,
                        semantics=("total_fuel_trim_b1",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="ign_btdc",
                        label="Ignition",
                        group="Ignition",
                        unit="deg BTDC",
                        digits=1,
                        semantics=("ignition_timing",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="ect_f",
                        label="Coolant F",
                        group="Temperatures",
                        unit="degF",
                        digits=1,
                        semantics=("coolant_temp",),
                        semantic_priority=10,
                    ),
                    ChannelSpec(
                        key="enum_speed",
                        label="Enum Speed",
                        group="Vehicle",
                        unit="km/h",
                        numeric=False,
                        semantics=("vehicle_speed",),
                        semantic_priority=10,
                    ),
                )
            )
            .with_virtuals(
                (
                    ChannelSpec(
                        key="fx:fake_rpm",
                        label="Fake RPM",
                        group="Virtual (fx)",
                        unit="RPM",
                        semantics=("engine_speed",),
                        is_virtual=True,
                    ),
                )
            )
        )

        gen = DemoGenerator()
        base = gen.sample(5.0)
        self.assertEqual(set(base.keys()), set(DEMO_CHANNEL_KEYS))

        projected = project_demo_sample(base, cat)
        self.assertEqual(projected["rpm"], round(base["engine_rpm"], 0))
        self.assertEqual(projected["norm_load"], round(base["engine_load_pct"], 1))
        self.assertNotIn("bfs_ms", projected)
        self.assertEqual(projected["afr_b1"], round(base["afr"], 2))
        self.assertEqual(projected["afr_b2"], round(base["afr"], 2))
        self.assertAlmostEqual(projected["lambda_b1"], base["afr"] / 14.7, places=2)
        self.assertEqual(projected["stft_b1"], round(base["stft_pct"], 2))
        self.assertEqual(projected["stft_b2"], round(base["stft_pct"], 2))
        self.assertAlmostEqual(
            projected["total_trim_b1"],
            base["stft_pct"] + base["ltft_pct"],
            places=2,
        )
        self.assertEqual(projected["ign_btdc"], round(base["ignition_timing_deg"], 1))
        self.assertAlmostEqual(
            projected["ect_f"], base["coolant_temp_c"] * 9.0 / 5.0 + 32.0, places=1
        )
        self.assertNotIn("enum_speed", projected)
        self.assertNotIn("fx:fake_rpm", projected)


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

    def test_semantic_projection_accepts_degbtdc_and_rejects_degatdc(self) -> None:
        cat = ChannelCatalog.default().with_channels(
            (
                ChannelSpec(
                    key="final_timing",
                    label="Timing command",
                    group="Ignition",
                    unit="degBTDC",
                    digits=0,
                    semantics=("ignition_timing",),
                    semantic_priority=10,
                ),
                ChannelSpec(
                    key="timing_crk",
                    label="Crank timing",
                    group="Ignition",
                    unit="degCRK",
                    digits=1,
                    semantics=("ignition_timing",),
                    semantic_priority=10,
                ),
                ChannelSpec(
                    key="timing_ca",
                    label="CA timing",
                    group="Ignition",
                    unit="degCA",
                    digits=1,
                    semantics=("ignition_timing",),
                    semantic_priority=10,
                ),
                ChannelSpec(
                    key="timing_ca_sp",
                    label="CA spaced",
                    group="Ignition",
                    unit="deg CA",
                    digits=1,
                    semantics=("ignition_timing",),
                    semantic_priority=10,
                ),
                ChannelSpec(
                    key="timing_atdc",
                    label="ATDC timing",
                    group="Ignition",
                    unit="degATDC",
                    digits=1,
                    semantics=("ignition_timing",),
                    semantic_priority=10,
                ),
                ChannelSpec(
                    key="timing_atdc_sp",
                    label="ATDC spaced",
                    group="Ignition",
                    unit="deg ATDC",
                    digits=1,
                    semantics=("ignition_timing",),
                    semantic_priority=10,
                ),
            )
        )
        projected = project_demo_sample({"ignition_timing_deg": 18.4}, cat)
        self.assertEqual(projected["final_timing"], 18.0)
        self.assertAlmostEqual(projected["timing_crk"], 18.4, places=2)
        self.assertAlmostEqual(projected["timing_ca"], 18.4, places=2)
        self.assertAlmostEqual(projected["timing_ca_sp"], 18.4, places=2)
        self.assertNotIn("timing_atdc", projected)
        self.assertNotIn("timing_atdc_sp", projected)

    def test_rom_axis_binding_prefers_logparam_and_axis_rule_over_universal_fallback(
        self,
    ) -> None:
        default_cat = ChannelCatalog.default()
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
                settings=settings.Settings(workspace=ws),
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

                # Explicit switch to Universal Semantic Demo projects onto plugin semantic channels.
                self.assertTrue(ctrl.start_demo(source_id="universal"))
                self.assertEqual(ctrl.active_demo_source_id, "universal")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    ctrl.pump()
                    if ctrl.model.value("ecu_rpm") is not None:
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(ctrl.model.value("ecu_rpm"))
                self.assertIsNotNone(ctrl.model.value("ecu_afr_b1"))
                self.assertIsNotNone(ctrl.model.value("ecu_afr_b2"))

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

    def test_universal_demo_tracks_live_catalog_updates(self) -> None:
        host = PluginHost()
        host.load_core(include_entry_points=False)
        ctrl = DashboardController(plugin_host=host)
        try:
            self.assertTrue(ctrl.start_demo(source_id="universal"))
            self.assertIsNone(ctrl.active_demo_provider)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                ctrl.pump()
                if ctrl.model.value("engine_rpm") is not None:
                    break
                time.sleep(0.01)
            self.assertIsNotNone(ctrl.model.value("engine_rpm"))
            self.assertIsNone(ctrl.model.value("ecu_rpm"))

            # Register a decoder while Universal Demo is running and refresh workspace catalog.
            host.can_decoders.register(_SyntheticCanDecoder())
            ctrl.sync_workspace_runtime()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                ctrl.pump()
                if ctrl.model.value("ecu_rpm") is not None:
                    break
                time.sleep(0.01)
            self.assertIsNotNone(ctrl.model.value("ecu_rpm"))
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
        ctrl = DashboardController(plugin_host=host)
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
