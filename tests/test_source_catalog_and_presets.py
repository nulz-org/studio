"""Unit tests for source-owned PrimarySource composition and self-contained replay/excerpt."""

from __future__ import annotations

import csv
import json
import struct
import tempfile
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    DemoSourceMode,
    PluginContext,
    PluginManifest,
)
from nulz_telemetry import (
    ChannelDef,
    DynamicBinding,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchStatus,
    LinearCodec,
    pack_dynamic_groups,
)

from nulz import benchmark, excerpt, recording, replay, settings
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.controller import DashboardController, PrimarySource
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.formats import mlvlg
from nulz.model import FrameRecord, SnapshotRecord, TelemetryModel, demo_channels
from nulz.plugins import PluginHost, create_plugin_host
from nulz.plugins.api import (
    CanFrameDecoderProvider,
    DiagnosticsExtensionProvider,
    PresetProvider,
    ProtocolProvider,
)
from nulz.protocols.base import (
    EcuInfo,
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from nulz.transport.external_sensors import (
    ExternalChannelDef,
    ExternalSensorConnection,
    ExternalSensorSample,
)
from nulz.virtuals import VirtualParam
from nulz.workspace import SessionPreset, TabSpec, WidgetSpec, Workspace

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


def _isolated_host() -> PluginHost:
    return create_plugin_host(include_entry_points=False, plugin_dirs=())


def _wait_until(
    ctrl: DashboardController,
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 2.0,
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ctrl.pump()
        if predicate():
            return True
        time.sleep(0.01)
    ctrl.pump()
    return bool(predicate())


class _AlphaDecoder(CanFrameDecoderProvider):
    decoder_id = "alpha.can"
    display_name = "Alpha CAN Decoder"
    priority = 10

    def channel_defs(self) -> tuple[ChannelSpec, ...]:
        return (
            ChannelSpec(
                key="alpha_rpm",
                label="Alpha RPM",
                group="Alpha",
                unit="RPM",
                digits=0,
                semantics=("engine_speed",),
                semantic_priority=10,
            ),
            ChannelSpec(
                key="alpha_boost_kpa",
                label="Alpha Boost",
                group="Alpha",
                unit="kPa",
                digits=1,
            ),
        )

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (not is_extended_id) and can_id == 0x310

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id != 0x310 or len(data) < 4:
            return None
        rpm_raw, boost_raw = struct.unpack(">HH", data[:4])
        return {"alpha_rpm": float(rpm_raw), "alpha_boost_kpa": boost_raw * 0.1}


class _BetaDecoder(CanFrameDecoderProvider):
    decoder_id = "beta.can"
    display_name = "Beta CAN Decoder"
    priority = 20

    def channel_defs(self) -> tuple[ChannelSpec, ...]:
        return (
            ChannelSpec(
                key="beta_rpm",
                label="Beta RPM",
                group="Beta",
                unit="RPM",
                digits=0,
                semantics=("engine_speed",),
                semantic_priority=20,
            ),
            ChannelSpec(
                key="beta_oil_c",
                label="Beta Oil Temp",
                group="Beta",
                unit="degC",
                digits=1,
            ),
        )

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (not is_extended_id) and can_id == 0x320

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id != 0x320 or len(data) < 4:
            return None
        rpm_raw, oil_raw = struct.unpack(">HH", data[:4])
        return {"beta_rpm": float(rpm_raw), "beta_oil_c": oil_raw * 0.1}


class _MphSpeedDecoder(CanFrameDecoderProvider):
    decoder_id = "mph.vss"
    display_name = "MPH Speed Decoder"
    priority = 15

    def channel_defs(self) -> tuple[ChannelSpec, ...]:
        return (
            ChannelSpec(
                key="ecu_vss_mph",
                label="ECU Vehicle Speed",
                group="Vehicle",
                unit="mph",
                digits=1,
                semantics=("vehicle_speed",),
                semantic_priority=10,
            ),
        )

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (not is_extended_id) and can_id == 0x311

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id != 0x311 or len(data) < 2:
            return None
        raw = struct.unpack(">H", data[:2])[0]
        return {"ecu_vss_mph": raw * 0.1}


class _AlphaDemoSource:
    source_id = "alpha.demo"
    display_name = "Alpha Frame Demo"
    mode: DemoSourceMode = "frames"
    priority = 20
    interval_seconds = 0.005

    def __init__(self) -> None:
        self._tick = 0

    def reset(self, *, scenario: str | None = None) -> None:
        del scenario
        self._tick = 0

    def step(self, elapsed_s: float, dt_s: float) -> tuple[FrameRecord, ...]:
        del elapsed_s, dt_s
        self._tick += 1
        payload = struct.pack(">HH4x", 2200 + self._tick * 50, 1450)
        return (FrameRecord(arbitration_id=0x310, data=payload),)


class _AlphaPresetProvider(PresetProvider):
    provider_id = "alpha.presets"
    display_name = "Alpha Presets"

    def presets(self) -> tuple[SessionPreset, ...]:
        ws = Workspace(
            active_tab_id="alpha-main",
            tabs=(
                TabSpec(
                    id="alpha-main",
                    name="Alpha",
                    widgets=(
                        WidgetSpec(
                            id="w-alpha-rpm",
                            type="instrument",
                            title="Alpha RPM",
                            ids=("alpha_rpm",),
                            x=0,
                            y=0,
                            w=4,
                            h=3,
                        ),
                    ),
                ),
            ),
        )
        return (
            SessionPreset(
                id="alpha-preset",
                name="Alpha Preset",
                workspace=ws,
                description="Alpha CAN layout",
                builtin=True,
            ),
        )


class _AlphaPlugin:
    manifest = PluginManifest(
        plugin_id="acme.alpha",
        name="Acme Alpha",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("can_decoder", "demo_source", "preset"),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_can_decoder(_AlphaDecoder())
        ctx.register_demo_source(_AlphaDemoSource())
        ctx.register_preset(_AlphaPresetProvider())


class _BetaPlugin:
    manifest = PluginManifest(
        plugin_id="acme.beta",
        name="Acme Beta",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("can_decoder",),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_can_decoder(_BetaDecoder())


class _MockTransportConn(TransportConnection):
    def __init__(self, cfg: TransportConfig) -> None:
        super().__init__(cfg)
        self._open = False

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del can_id, data, is_extended_id, is_remote_frame, timeout_s

    def recv_frame(self, timeout_s: float = 0.05) -> None:
        del timeout_s


class _MockTransportProvider(TransportProvider):
    provider_id = "mock-can"
    name = "Mock CAN"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=True, kline_bytes=True)

    def probe_devices(self) -> tuple[Any, ...]:
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        conn = _MockTransportConn(config)
        conn.open()
        return conn


class _MockProtocolSession(ProtocolSession):
    protocol_id = "mock_proto"

    def __init__(self, connection: TransportConnection) -> None:
        super().__init__(connection)
        self._open = False
        self._params = (
            ProtocolParameter(
                key="mock:rpm",
                param_id="mock_rpm",
                label="Mock Protocol RPM",
                group="Protocol",
                unit="RPM",
                digits=0,
            ),
            ProtocolParameter(
                key="mock:ect",
                param_id="mock_ect",
                label="Mock Protocol ECT",
                group="Protocol",
                unit="degC",
                digits=1,
            ),
        )
        self._selected = tuple(p.key for p in self._params)

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    def ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        del timeout_s
        return EcuInfo(protocol_id=self.protocol_id, ecu_id="MOCK01", part_number="PART-1")

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return self._params

    def selected_parameters(self) -> tuple[str, ...]:
        return self._selected

    def select_parameters(self, keys: Sequence[str]) -> tuple[str, ...]:
        self._selected = tuple(keys)
        return self._selected

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(
            timestamp=time.monotonic(),
            protocol_id=self.protocol_id,
            values={"mock:rpm": 3100.0, "mock:ect": 89.5},
        )


class _MockProtocolProvider(ProtocolProvider):
    protocol_id = "mock_proto"
    display_name = "Mock Protocol"
    capabilities = ProtocolCapabilities(live_polling=True)

    def create_session(
        self,
        connection: TransportConnection,
        **options: object,
    ) -> ProtocolSession:
        del options
        return _MockProtocolSession(connection)


class _MockDiagProvider(DiagnosticsExtensionProvider):
    provider_id = "mock.diag"
    display_name = "Mock Diagnostics"

    def __init__(self, targets: Sequence[DiagnosticTargetSpec]) -> None:
        self._targets = tuple(targets)

    def targets(self) -> tuple[DiagnosticTargetSpec, ...]:
        return self._targets


class _MockProtocolWatchProvider:
    provider_id = "mock.proto_watch"
    display_name = "Mock Protocol Watch"
    transport_mode = "protocol"
    protocol_ids = ("mock_proto",)

    def __init__(self) -> None:
        self._active_plan: DynamicWatchPlan | None = None
        self._catalog = DynamicSignalCatalog(
            catalog_id="mock.proto_watch.cat",
            ecu_families=("mock",),
            rom_ids=("MOCK01",),
            signals=(
                DynamicSignalDef(
                    channel=ChannelDef(
                        key="watch:ram_a",
                        label="RAM Signal A",
                        group="Watch",
                        unit="V",
                        digits=2,
                    ),
                    binding=DynamicBinding(kind="ram", address=0xFFFF8000, width=2),
                    codec=LinearCodec(factor=0.01, offset=0.0),
                    read_safety="safe",
                ),
            ),
        )

    def capabilities(self) -> DynamicWatchCapabilities:
        return DynamicWatchCapabilities(
            max_groups=1,
            max_bytes_per_group=16,
            allowed_widths=(1, 2, 4),
            allowed_dividers=(1,),
            address_alignment_required=False,
            address_range=(0xFFFF0000, 0xFFFFBFFF),
        )

    def catalog_for(
        self, ecu_identity: Mapping[str, Any] | None = None
    ) -> DynamicSignalCatalog | None:
        del ecu_identity
        return self._catalog

    def plan(self, signals: Sequence[DynamicSignalDef], *, divider: int = 1) -> DynamicWatchPlan:
        return pack_dynamic_groups(signals, self.capabilities(), divider=divider, generation=1)

    def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
        del connection
        self._active_plan = plan
        return self.status()

    def clear(self, connection: object) -> DynamicWatchStatus:
        del connection
        self._active_plan = None
        return self.status()

    def read_sample(self, connection: object) -> Mapping[str, Any]:
        del connection
        return {"watch:ram_a": 4.25} if self._active_plan is not None else {}

    def on_bus_disconnected(self) -> None:
        self._active_plan = None

    def status(self) -> DynamicWatchStatus:
        if self._active_plan is None:
            return DynamicWatchStatus(active=False)
        return DynamicWatchStatus(
            active=True,
            confirmed=True,
            generation=1,
            group_count=1,
            signal_keys=self._active_plan.signal_keys,
        )


class _StubExternalConn(ExternalSensorConnection):
    def __init__(self) -> None:
        super().__init__(
            TransportConfig(
                provider_id="external-sensor",
                interface="udp_json",
                channel="127.0.0.1:0",
            )
        )
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return (ExternalChannelDef("ext:wb_afr", "Wideband AFR", "AFR", 2),)

    def poll_samples(self, timeout_s: float = 0.05) -> list[ExternalSensorSample]:
        del timeout_s
        return []


def _host_with_alpha_beta() -> PluginHost:
    host = _isolated_host()
    host.register_builtin(_AlphaPlugin())
    host.register_builtin(_BetaPlugin())
    host.load_core(include_entry_points=False)
    return host


class PrimarySourceIsolationAndPersistenceTests(unittest.TestCase):
    def test_builtin_demo_and_scoped_can_decoder_isolation(self) -> None:
        host = _host_with_alpha_beta()
        ctrl = DashboardController(plugin_host=host)
        try:
            # 1. Default primary source is builtin_demo: includes demo_channels(), excludes CAN.
            self.assertEqual(ctrl.primary_source(), PrimarySource("builtin_demo", "builtin_demo"))
            assert ctrl.catalog is not None
            self.assertIn("engine_rpm", ctrl.catalog)
            self.assertIn("oil_pressure_kpa", ctrl.catalog)
            self.assertNotIn("alpha_rpm", ctrl.catalog)
            self.assertNotIn("beta_rpm", ctrl.catalog)

            # 2. Unscoped can_decoder includes all registered CAN decoders, excludes demo_channels.
            ctrl.set_primary_source("can_decoder")
            self.assertEqual(ctrl.primary_source(), PrimarySource("can_decoder", ""))
            assert ctrl.catalog is not None
            self.assertIn("alpha_rpm", ctrl.catalog)
            self.assertIn("beta_rpm", ctrl.catalog)
            self.assertNotIn("engine_rpm", ctrl.catalog)
            self.assertNotIn("oil_pressure_kpa", ctrl.catalog)

            # 3. Plugin-scoped can_decoder exposes only that plugin's decoder channels.
            ctrl.set_primary_source("can_decoder", "plugin:acme.alpha")
            assert ctrl.catalog is not None
            self.assertIn("alpha_rpm", ctrl.catalog)
            self.assertNotIn("beta_rpm", ctrl.catalog)
            self.assertNotIn("engine_rpm", ctrl.catalog)

            # 4. Decoder-scoped can_decoder exposes only that specific decoder's channels.
            ctrl.set_primary_source("can_decoder", "decoder:beta.can")
            assert ctrl.catalog is not None
            self.assertIn("beta_rpm", ctrl.catalog)
            self.assertNotIn("alpha_rpm", ctrl.catalog)
            self.assertNotIn("engine_rpm", ctrl.catalog)

            # 5. Starting plugin demo scopes primary source to that plugin's CAN decoder;
            # switching to universal built-in demo restores builtin_demo isolation.
            self.assertTrue(ctrl.start_demo(source_id="alpha.demo"))
            self.assertEqual(
                ctrl.primary_source(),
                PrimarySource("can_decoder", "plugin:acme.alpha"),
            )
            assert ctrl.catalog is not None
            self.assertIn("alpha_rpm", ctrl.catalog)
            self.assertNotIn("beta_rpm", ctrl.catalog)
            self.assertNotIn("engine_rpm", ctrl.catalog)

            self.assertTrue(ctrl.start_demo(source_id="universal"))
            self.assertEqual(ctrl.primary_source(), PrimarySource("builtin_demo", "builtin_demo"))
            assert ctrl.catalog is not None
            self.assertIn("engine_rpm", ctrl.catalog)
            self.assertNotIn("alpha_rpm", ctrl.catalog)
            self.assertNotIn("beta_rpm", ctrl.catalog)
        finally:
            ctrl.close(timeout=2.0)

    def test_none_primary_source_protocol_target_external_watch_and_virtuals_only(self) -> None:
        host = _host_with_alpha_beta()
        host.transports.register(_MockTransportProvider())
        host.protocols.register(_MockProtocolProvider())
        watch_prov = _MockProtocolWatchProvider()
        host.dynamic_watch.register(watch_prov)
        target = DiagnosticTargetSpec(
            target_id="mock.ecm",
            name="Mock ECM",
            protocol_id="mock_proto",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_MockDiagProvider((target,)))

        ws = Workspace(
            active_tab_id="t1",
            tabs=(TabSpec(id="t1", name="Protocol", widgets=()),),
            virtuals=(
                VirtualParam(
                    id="vp-wb2",
                    name="Wideband x2",
                    alias="wb_x2",
                    formula="[ext:wb_afr] * 2",
                    unit="AFR",
                    digits=2,
                ),
            ),
        )
        ctrl = DashboardController(
            plugin_host=host,
            settings=settings.Settings(workspace=ws),
        )
        try:
            ext_conn = _StubExternalConn()
            ctrl.attach_external_sensor(
                ext_conn.config,
                sensor_id="ext-wb",
                connection=ext_conn,
                start_thread=False,
            )

            # External-only under PrimarySource("none") has zero demo and zero CAN channels.
            ctrl.set_primary_source("none")
            self.assertEqual(ctrl.primary_source(), PrimarySource("none", ""))
            assert ctrl.catalog is not None
            self.assertEqual(
                set(ctrl.catalog.keys()),
                {"ext:wb_afr", "fx:wb_x2"},
            )

            # start_protocol_target() switches primary source to "none" and adds protocol + watch.
            ctrl.set_primary_source("builtin_demo")
            self.assertTrue(
                ctrl.start_protocol_target(
                    target,
                    channel="mock0",
                    provider_id="mock-can",
                    interface="can",
                    poll_interval_s=0.02,
                )
            )
            self.assertTrue(
                _wait_until(
                    ctrl,
                    lambda: (
                        ctrl.primary_protocol_session() is not None
                        and ctrl.model.value("mock:rpm") is not None
                    ),
                )
            )
            self.assertEqual(ctrl.primary_source(), PrimarySource("none", ""))
            w_cat = ctrl.watch_manager.catalog_for(watch_prov.provider_id)
            assert w_cat is not None
            ctrl.watch_manager.apply(watch_prov.provider_id, w_cat.signals)
            ctrl.sync_workspace_runtime()

            assert ctrl.catalog is not None
            keys = set(ctrl.catalog.keys())
            self.assertIn("mock:rpm", keys)
            self.assertIn("mock:ect", keys)
            self.assertIn("ext:wb_afr", keys)
            self.assertIn("watch:ram_a", keys)
            self.assertIn("fx:wb_x2", keys)
            self.assertNotIn("engine_rpm", keys)
            self.assertNotIn("oil_pressure_kpa", keys)
            self.assertNotIn("alpha_rpm", keys)
            self.assertNotIn("beta_rpm", keys)
        finally:
            ctrl.close(timeout=2.0)

    def test_stop_source_pause_and_replay_preserve_primary_source_and_virtuals(self) -> None:
        host = _host_with_alpha_beta()
        ws = Workspace(
            active_tab_id="t1",
            tabs=(TabSpec(id="t1", name="Main", widgets=()),),
            virtuals=(
                VirtualParam(
                    id="vp-sum",
                    name="Custom Sum",
                    alias="custom_sum",
                    formula="stft_pct + ltft_pct",
                    unit="%",
                    digits=2,
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mlg_path = root / "sample.mlg"
            rec_model = TelemetryModel()
            rec_model.set_value("stft_pct", 2.0)
            rec_model.set_value("ltft_pct", -0.5)
            rec_specs = (
                ChannelSpec("stft_pct", "STFT", "Fuel", "%", 2),
                ChannelSpec("ltft_pct", "LTFT", "Fuel", "%", 2),
            )
            rec = recording.TelemetryMlgRecorder(
                mlg_path, 1_776_000_000.0, channels=rec_specs, force=True
            )
            rec.append(rec_model, 0.0)
            rec.append(rec_model, 0.5)
            rec.close()
            mlg_tl = replay.load_timeline(mlg_path, catalog=ChannelCatalog(rec_specs))

            csv_path = root / "sample.csv"
            csv_path.write_text("time_s,Custom Probe (V)\n0.0,2.5\n0.5,3.0\n", encoding="utf-8")
            csv_tl = replay.load_timeline(csv_path)

            ctrl = DashboardController(
                plugin_host=host,
                settings=settings.Settings(workspace=ws),
            )
            try:
                # 1. stop_source() after builtin_demo preserves primary_source & fx:* virtuals.
                self.assertTrue(ctrl.start_demo(source_id="universal"))
                self.assertEqual(
                    ctrl.primary_source(), PrimarySource("builtin_demo", "builtin_demo")
                )
                ctrl.stop_source()
                self.assertEqual(
                    ctrl.primary_source(), PrimarySource("builtin_demo", "builtin_demo")
                )
                assert ctrl.catalog is not None
                self.assertIn("engine_rpm", ctrl.catalog)
                self.assertIn("fx:custom_sum", ctrl.catalog)

                # 2. Opening MLG replay from scoped can_decoder overlays replay catalog,
                # pausing keeps replay active, and stop_source() restores can_decoder + virtuals.
                ctrl.set_primary_source("can_decoder", "plugin:acme.alpha")
                ctrl.open_replay(mlg_tl)
                self.assertEqual(ctrl.primary_source().kind, "replay")
                self.assertEqual(
                    ctrl.primary_source(include_replay=False),
                    PrimarySource("can_decoder", "plugin:acme.alpha"),
                )
                assert ctrl.catalog is not None
                self.assertEqual(
                    set(ctrl.catalog.keys()),
                    {"stft_pct", "ltft_pct", "fx:custom_sum"},
                )

                # Pause keeps replay primary source and virtuals intact.
                ctrl.toggle_play()
                self.assertEqual(ctrl.replay_phase, "paused")
                self.assertEqual(ctrl.primary_source().kind, "replay")
                assert ctrl.catalog is not None
                self.assertIn("fx:custom_sum", ctrl.catalog)
                self.assertNotIn("alpha_rpm", ctrl.catalog)

                # Closing replay restores scoped can_decoder and virtuals.
                ctrl.stop_source()
                self.assertEqual(
                    ctrl.primary_source(),
                    PrimarySource("can_decoder", "plugin:acme.alpha"),
                )
                assert ctrl.catalog is not None
                self.assertIn("alpha_rpm", ctrl.catalog)
                self.assertIn("fx:custom_sum", ctrl.catalog)
                self.assertNotIn("stft_pct", ctrl.catalog)

                # 3. Opening and closing CSV replay from builtin_demo restores builtin_demo.
                ctrl.set_primary_source("builtin_demo")
                ctrl.open_replay(csv_tl)
                self.assertEqual(ctrl.primary_source().kind, "replay")
                assert ctrl.catalog is not None
                self.assertIn("csv:custom_probe", ctrl.catalog)
                self.assertIn("fx:custom_sum", ctrl.catalog)
                self.assertNotIn("engine_rpm", ctrl.catalog)

                ctrl.stop_source()
                self.assertEqual(
                    ctrl.primary_source(), PrimarySource("builtin_demo", "builtin_demo")
                )
                assert ctrl.catalog is not None
                self.assertIn("engine_rpm", ctrl.catalog)
                self.assertIn("fx:custom_sum", ctrl.catalog)
                self.assertNotIn("csv:custom_probe", ctrl.catalog)
            finally:
                ctrl.close(timeout=2.0)

    def test_catalog_source_persistence_and_idle_restart_never_autostarts(self) -> None:
        self.assertNotIn("catalog_source", settings.FORBIDDEN_PERSISTED_KEYS)
        for valid, expected in (
            ("", ""),
            ("builtin_demo", "builtin_demo"),
            ("  BUILTIN_DEMO ", "builtin_demo"),
            ("none", "none"),
            ("can_decoder", "can_decoder"),
            ("can_decoder:plugin:acme.alpha", "can_decoder:plugin:acme.alpha"),
            ("can_decoder:decoder:alpha.can", "can_decoder:decoder:alpha.can"),
        ):
            self.assertEqual(settings.normalize_catalog_source(valid), expected)

        for invalid in (
            None,
            123,
            "replay",
            "can_decoder:",
            "can_decoder:   ",
            "can_decoder:bad scope",
            "can_decoder:\x00bad",
            "can_decoder:non_ascii_\u00e9",
            "can_decoder:" + ("a" * 130),
            "unknown_source",
        ):
            self.assertEqual(settings.normalize_catalog_source(invalid), "")

        host = _host_with_alpha_beta()
        with tempfile.TemporaryDirectory() as td:
            spath = Path(td) / "settings.json"
            custom_ws = Workspace(
                active_tab_id="cust-tab",
                tabs=(
                    TabSpec(
                        id="cust-tab",
                        name="Custom Demo",
                        widgets=(
                            WidgetSpec(
                                id="w1",
                                type="instrument",
                                title="RPM",
                                ids=("engine_rpm",),
                                x=0,
                                y=0,
                                w=4,
                                h=3,
                            ),
                        ),
                    ),
                ),
            )
            custom_preset = SessionPreset(
                id="user-demo-based",
                name="My Demo Preset",
                workspace=custom_ws,
            )

            # Session 1: start real built-in Demo (persists catalog_source via start_demo),
            # verify drain_until_idle() does not block on AsyncSettingsWriter, then stop and save.
            ctrl1 = DashboardController(plugin_host=host, settings_path=spath)
            try:
                self.assertTrue(ctrl1.start_demo(source_id="universal"))
                ctrl1.stop_source()
                self.assertTrue(ctrl1.drain_until_idle(timeout=2.0))
                ctrl1.store_settings(
                    workspace=custom_ws,
                    presets=(custom_preset,),
                    active_preset_id=custom_preset.id,
                    active_preset_name=custom_preset.name,
                )
                ctrl1.flush_settings()
            finally:
                ctrl1.close(timeout=2.0)

            raw_doc = json.loads(spath.read_text(encoding="utf-8"))
            self.assertEqual(raw_doc["catalog_source"], "builtin_demo")
            for forbidden in settings.FORBIDDEN_PERSISTED_KEYS:
                self.assertNotIn(forbidden, raw_doc)

            # Session 2: idle restart restores builtin_demo catalog without auto-starting demo.
            ctrl2 = DashboardController(plugin_host=host, settings_path=spath)
            try:
                self.assertEqual(
                    ctrl2.primary_source(), PrimarySource("builtin_demo", "builtin_demo")
                )
                self.assertFalse(ctrl2.demo_source)
                self.assertFalse(ctrl2.source_is_active())
                self.assertEqual(ctrl2.source_state, "stopped")
                assert ctrl2.catalog is not None
                self.assertIn("engine_rpm", ctrl2.catalog)
                self.assertNotIn("alpha_rpm", ctrl2.catalog)

                # Applying plugin preset switches to scoped can_decoder; restart keeps it.
                alpha_preset = host.presets.get_preset("alpha-preset")
                assert alpha_preset is not None
                ctrl2.apply_catalog_source_for_preset(alpha_preset)
                ctrl2.store_settings(
                    workspace=alpha_preset.workspace,
                    active_preset_id=alpha_preset.id,
                    active_preset_name=alpha_preset.name,
                )
                ctrl2.flush_settings()
            finally:
                ctrl2.close(timeout=2.0)

            # Session 3: startup with active plugin preset infers scoped can_decoder when
            # catalog_source is cleared (e.g. upgraded settings.json).
            upgraded_doc = json.loads(spath.read_text(encoding="utf-8"))
            upgraded_doc["catalog_source"] = ""
            spath.write_text(json.dumps(upgraded_doc), encoding="utf-8")
            ctrl3 = DashboardController(plugin_host=host, settings_path=spath)
            try:
                self.assertEqual(
                    ctrl3.primary_source(),
                    PrimarySource("can_decoder", "plugin:acme.alpha"),
                )
                self.assertFalse(ctrl3.demo_source)
                self.assertFalse(ctrl3.source_is_active())
                assert ctrl3.catalog is not None
                self.assertIn("alpha_rpm", ctrl3.catalog)
                self.assertNotIn("engine_rpm", ctrl3.catalog)
            finally:
                ctrl3.close(timeout=2.0)

    def test_catalog_sig_detects_every_primary_source_transition(self) -> None:
        host = _host_with_alpha_beta()
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "sig.csv"
            csv_path.write_text("time_s,Probe (V)\n0.0,1.0\n0.5,2.0\n", encoding="utf-8")
            csv_tl = replay.load_timeline(csv_path)

            ctrl = DashboardController(plugin_host=host)
            try:
                seen_sigs: list[object] = [ctrl._workspace_catalog_sig]

                def _assert_sig_changed(expected_kind: str, expected_key: str | None) -> None:
                    sig = ctrl._workspace_catalog_sig
                    self.assertNotEqual(sig, seen_sigs[-1])
                    seen_sigs.append(sig)
                    self.assertEqual(ctrl.primary_source().kind, expected_kind)
                    assert ctrl.catalog is not None
                    if expected_key is not None:
                        self.assertIn(expected_key, ctrl.catalog)

                ctrl.set_primary_source("can_decoder", "")
                _assert_sig_changed("can_decoder", "alpha_rpm")
                assert ctrl.catalog is not None
                self.assertIn("beta_rpm", ctrl.catalog)

                ctrl.set_primary_source("can_decoder", "plugin:acme.alpha")
                _assert_sig_changed("can_decoder", "alpha_rpm")
                assert ctrl.catalog is not None
                self.assertNotIn("beta_rpm", ctrl.catalog)

                ctrl.set_primary_source("can_decoder", "decoder:beta.can")
                _assert_sig_changed("can_decoder", "beta_rpm")
                assert ctrl.catalog is not None
                self.assertNotIn("alpha_rpm", ctrl.catalog)

                ctrl.set_primary_source("none")
                _assert_sig_changed("none", None)
                assert ctrl.catalog is not None
                self.assertEqual(
                    [s.key for s in ctrl.catalog if not s.is_virtual],
                    [],
                )

                ctrl.open_replay(csv_tl)
                _assert_sig_changed("replay", "csv:probe")

                ctrl.stop_source()
                _assert_sig_changed("none", None)

                ctrl.set_primary_source("builtin_demo")
                _assert_sig_changed("builtin_demo", "engine_rpm")
            finally:
                ctrl.close(timeout=2.0)


class SelfContainedReplayBenchmarkAndExcerptTests(unittest.TestCase):
    def test_mlg_and_csv_populate_channel_specs_for_all_columns_and_isolate_open_replay(
        self,
    ) -> None:
        self.assertEqual(len(ChannelCatalog.default()), 0)
        host = _host_with_alpha_beta()
        ref_catalog = ChannelCatalog(demo_channels())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. MLG with 2 matched demo channels + 1 unmatched custom channel.
            mlg_path = root / "mixed.mlg"
            field_specs = (
                mlvlg.FieldSpec("Date", "s", "Time", mlvlg.MLG_U32, digits=0),
                mlvlg.FieldSpec("Elapsed", "s", "Time", mlvlg.MLG_F32, digits=3),
                mlvlg.FieldSpec("engine_rpm", "RPM", "Engine", mlvlg.MLG_F32, digits=0),
                mlvlg.FieldSpec("coolant_temp_c", "degC", "Temperatures", mlvlg.MLG_F32, digits=1),
                mlvlg.FieldSpec("Custom Boost", "kPa", "Aux", mlvlg.MLG_F32, digits=1),
            )
            with mlg_path.open("wb") as fh:
                writer = mlvlg.StreamWriter(fh, field_specs, 1_776_000_000)
                writer.write((1_776_000_000, 0.0, 2500.0, 88.0, 120.5), 0.0)
                writer.write((1_776_000_001, 0.5, 4200.0, 89.0, 165.0), 0.5)

            tl_mlg_empty = replay.load_mlg(mlg_path)
            self.assertEqual(len(tl_mlg_empty.channel_specs), 3)
            self.assertEqual(
                {s.key for s in tl_mlg_empty.channel_specs},
                set(tl_mlg_empty.columns.keys()),
            )

            tl_mlg_ref = replay.load_timeline(mlg_path, catalog=ref_catalog)
            self.assertEqual(len(tl_mlg_ref.channel_specs), 3)
            specs_by_key = {s.key: s for s in tl_mlg_ref.channel_specs}
            self.assertEqual(
                set(specs_by_key.keys()),
                {"engine_rpm", "coolant_temp_c", "custom_boost"},
            )
            self.assertEqual(specs_by_key["engine_rpm"].semantics, ("engine_speed",))
            self.assertEqual(specs_by_key["custom_boost"].unit, "kPa")

            # 2. CSV with 2 matched columns + 1 unmatched column.
            csv_path = root / "mixed.csv"
            csv_path.write_text(
                "time_s,Engine Speed (RPM),Coolant Temperature (C),Aux Lambda (V)\n"
                "0.0,2200,86.0,2.45\n"
                "0.5,3800,87.5,2.10\n",
                encoding="utf-8",
            )
            tl_csv_empty = replay.load_csv(csv_path)
            self.assertEqual(len(tl_csv_empty.channel_specs), 3)
            self.assertEqual(
                {s.key for s in tl_csv_empty.channel_specs},
                set(tl_csv_empty.columns.keys()),
            )

            tl_csv_ref = replay.load_timeline(csv_path, catalog=ref_catalog)
            self.assertEqual(len(tl_csv_ref.channel_specs), 3)
            self.assertEqual(
                {s.key for s in tl_csv_ref.channel_specs},
                {"engine_rpm", "coolant_temp_c", "csv:aux_lambda"},
            )

            # 3. open_replay() exposes ONLY the replay's channels (not demo_channels or CAN).
            ws_no_fx = Workspace(
                active_tab_id="t1",
                tabs=(TabSpec(id="t1", name="Replay", widgets=()),),
                virtuals=(),
            )
            ctrl = DashboardController(
                plugin_host=host,
                settings=settings.Settings(workspace=ws_no_fx),
            )
            try:
                ctrl.open_replay(tl_mlg_ref)
                assert ctrl.catalog is not None
                self.assertEqual(
                    set(ctrl.catalog.keys()),
                    {"engine_rpm", "coolant_temp_c", "custom_boost"},
                )
                self.assertNotIn("oil_pressure_kpa", ctrl.catalog)
                self.assertNotIn("alpha_rpm", ctrl.catalog)

                ctrl.open_replay(tl_csv_ref)
                assert ctrl.catalog is not None
                self.assertEqual(
                    set(ctrl.catalog.keys()),
                    {"engine_rpm", "coolant_temp_c", "csv:aux_lambda"},
                )
                self.assertNotIn("oil_pressure_kpa", ctrl.catalog)
                self.assertNotIn("alpha_rpm", ctrl.catalog)
            finally:
                ctrl.close(timeout=2.0)

    def test_frame_timeline_composes_catalog_from_matched_can_decoders_only(self) -> None:
        host = _host_with_alpha_beta()
        ws_no_fx = Workspace(
            active_tab_id="t1",
            tabs=(TabSpec(id="t1", name="CAN", widgets=()),),
            virtuals=(),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            alpha_trc = root / "alpha_only.trc"
            alpha_trc.write_text(
                ";$FILEVERSION=1.1\n"
                ";$STARTTIME=46250.0\n"
                "     1)         0.0  Rx         0310  8  0B B8 05 DC 00 00 00 00\n"
                "     2)       100.0  Rx         0310  8  0D AC 06 40 00 00 00 00\n",
                encoding="ascii",
            )
            tl_alpha = replay.load_timeline(alpha_trc, can_decoders=host.can_decoders)
            assert isinstance(tl_alpha, replay.FrameTimeline)
            self.assertEqual(tl_alpha.matched_decoder_ids, ("alpha.can",))

            unmatched_trc = root / "unmatched.trc"
            unmatched_trc.write_text(
                ";$FILEVERSION=1.1\n"
                ";$STARTTIME=46250.0\n"
                "     1)         0.0  Rx         0555  8  01 02 03 04 05 06 07 08\n",
                encoding="ascii",
            )
            tl_unmatched = replay.load_timeline(unmatched_trc, can_decoders=host.can_decoders)
            assert isinstance(tl_unmatched, replay.FrameTimeline)
            self.assertEqual(tl_unmatched.matched_decoder_ids, ())

            ctrl = DashboardController(
                plugin_host=host,
                settings=settings.Settings(workspace=ws_no_fx),
            )
            try:
                ctrl.open_replay(tl_alpha)
                assert ctrl.catalog is not None
                self.assertEqual(
                    set(ctrl.catalog.keys()),
                    {"alpha_rpm", "alpha_boost_kpa"},
                )
                self.assertNotIn("beta_rpm", ctrl.catalog)
                self.assertNotIn("engine_rpm", ctrl.catalog)

                ctrl.open_replay(tl_unmatched)
                assert ctrl.catalog is not None
                self.assertEqual(set(ctrl.catalog.keys()), set())
            finally:
                ctrl.close(timeout=2.0)

    def test_semantic_vehicle_speed_mph_drives_acceleration_timer_across_all_sources(
        self,
    ) -> None:
        # Linear ramp from 0 mph at t=0.0 to 70 mph at t=7.0 s (10 mph/s => 100 km/h @ ~6.21 s).
        expected_0_100 = (100.0 / 1.609344) / 10.0 - 0.1

        # 1. Live controller with CAN decoder exposing semantic vehicle_speed in mph.
        host = _isolated_host()
        host.can_decoders.register(_MphSpeedDecoder())
        ctrl = DashboardController(plugin_host=host)
        try:
            ctrl.set_primary_source("can_decoder")
            for step in range(72):
                t = step * 0.1
                mph = 0.0 if step == 0 else t * 10.0
                payload = struct.pack(">H6x", round(mph * 10.0))
                ctrl.model.ingest_frame(
                    FrameRecord(0x311, payload, timestamp=t, received_monotonic=t),
                    now=t,
                )
            live_run = ctrl.model.acceleration.run("0-100").last
            self.assertIsNotNone(live_run)
            assert live_run is not None
            self.assertAlmostEqual(live_run.seconds, expected_0_100, delta=0.15)
        finally:
            ctrl.close(timeout=2.0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 2. MLG replay with non-standard speed key wheel_mph in mph.
            mlg_spec = ChannelSpec(
                key="wheel_mph",
                label="Wheel Speed",
                group="Vehicle",
                unit="mph",
                digits=1,
                semantics=("vehicle_speed",),
                semantic_priority=10,
            )
            mlg_path = root / "mph_pull.mlg"
            rec_m = TelemetryModel()
            rec = recording.TelemetryMlgRecorder(
                mlg_path, 1_776_000_000.0, channels=(mlg_spec,), force=True
            )
            for step in range(72):
                t = step * 0.1
                mph = 0.0 if step == 0 else t * 10.0
                rec_m.set_value("wheel_mph", mph)
                rec.append(rec_m, t)
            rec.close()

            mlg_tl = replay.load_timeline(mlg_path, catalog=ChannelCatalog((mlg_spec,)))
            mlg_run = mlg_tl.drive_at(len(mlg_tl)).acceleration.run("0-100").last
            self.assertIsNotNone(mlg_run)
            assert mlg_run is not None
            self.assertAlmostEqual(mlg_run.seconds, expected_0_100, delta=0.15)

            ctrl_mlg = DashboardController(plugin_host=_isolated_host())
            try:
                ctrl_mlg.open_replay(mlg_tl)
                ctrl_mlg.replay_seek(mlg_tl.duration)
                ctrl_mlg_run = ctrl_mlg.model.acceleration.run("0-100").last
                self.assertIsNotNone(ctrl_mlg_run)
                assert ctrl_mlg_run is not None
                self.assertAlmostEqual(ctrl_mlg_run.seconds, expected_0_100, delta=0.15)
            finally:
                ctrl_mlg.close(timeout=2.0)

            # 3. CSV replay with non-standard speed column mapped to semantic vehicle_speed (mph).
            csv_spec = ChannelSpec(
                key="dash_vss_mph",
                label="Dash Speed",
                group="Vehicle",
                unit="mph",
                digits=1,
                semantics=("vehicle_speed",),
                semantic_priority=10,
            )
            csv_path = root / "mph_pull.csv"
            csv_lines = ["time_s,Dash Speed (mph)"]
            for step in range(72):
                t = step * 0.1
                mph = 0.0 if step == 0 else t * 10.0
                csv_lines.append(f"{t:.2f},{mph:.2f}")
            csv_path.write_text("\n".join(csv_lines) + "\n", encoding="utf-8")

            csv_tl = replay.load_timeline(csv_path, catalog=ChannelCatalog((csv_spec,)))
            csv_run = csv_tl.drive_at(len(csv_tl)).acceleration.run("0-100").last
            self.assertIsNotNone(csv_run)
            assert csv_run is not None
            self.assertAlmostEqual(csv_run.seconds, expected_0_100, delta=0.15)

            ctrl_csv = DashboardController(plugin_host=_isolated_host())
            try:
                ctrl_csv.open_replay(csv_tl)
                ctrl_csv.replay_seek(csv_tl.duration)
                ctrl_csv_run = ctrl_csv.model.acceleration.run("0-100").last
                self.assertIsNotNone(ctrl_csv_run)
                assert ctrl_csv_run is not None
                self.assertAlmostEqual(ctrl_csv_run.seconds, expected_0_100, delta=0.15)
            finally:
                ctrl_csv.close(timeout=2.0)

            # 4. TRC replay with CAN decoder exposing semantic vehicle_speed in mph.
            trc_path = root / "mph_pull.trc"
            trc_rows = [";$FILEVERSION=1.1", ";$STARTTIME=46250.0"]
            for step in range(72):
                t_ms = step * 100.0
                mph = 0.0 if step == 0 else (step * 0.1) * 10.0
                raw = round(mph * 10.0)
                hi, lo = (raw >> 8) & 0xFF, raw & 0xFF
                trc_rows.append(
                    f"{step + 1:6d}) {t_ms:10.1f}  Rx         0311  8  "
                    f"{hi:02X} {lo:02X} 00 00 00 00 00 00"
                )
            trc_path.write_text("\n".join(trc_rows) + "\n", encoding="ascii")

            trc_host = _isolated_host()
            trc_host.can_decoders.register(_MphSpeedDecoder())
            trc_tl = replay.load_timeline(trc_path, can_decoders=trc_host.can_decoders)
            assert isinstance(trc_tl, replay.FrameTimeline)
            self.assertEqual(trc_tl.matched_decoder_ids, ("mph.vss",))

            ctrl_trc = DashboardController(plugin_host=trc_host)
            try:
                ctrl_trc.open_replay(trc_tl)
                assert ctrl_trc.player is not None
                ctrl_trc.player.play(0.0)
                for tick in range(1, 80):
                    ctrl_trc.advance_replay(tick * 0.1)
                trc_run = ctrl_trc.model.acceleration.run("0-100").last
                self.assertIsNotNone(trc_run)
                assert trc_run is not None
                self.assertAlmostEqual(trc_run.seconds, expected_0_100, delta=0.15)
            finally:
                ctrl_trc.close(timeout=2.0)

    def test_benchmark_generate_and_measure_load_succeed_with_empty_default_catalog(
        self,
    ) -> None:
        self.assertEqual(len(ChannelCatalog.default()), 0)
        with tempfile.TemporaryDirectory() as td:
            mlg_path = benchmark.generate_synthetic_mlg(Path(td) / "bench.mlg", n_snapshots=60)
            tl, metrics = benchmark.measure_load(mlg_path)
            self.assertEqual(metrics.kind, "MLG")
            self.assertEqual(metrics.items, 60)
            self.assertGreater(metrics.size_mb, 0.0)
            self.assertGreaterEqual(metrics.total_s, 0.0)
            self.assertEqual(len(tl.channel_specs), 47)
            assert tl.series is not None
            self.assertIn("engine_rpm", tl.series.columns)
            self.assertIn("vehicle_speed_kmh", tl.series.columns)

    def test_csv_excerpt_works_from_timeline_channel_specs_without_external_catalog(
        self,
    ) -> None:
        self.assertEqual(len(ChannelCatalog.default()), 0)
        specs = (
            ChannelSpec("engine_rpm", "Engine speed", "Engine", "RPM", 0),
            ChannelSpec("stft_pct", "Short-term fuel trim", "Fuel & Air", "%", 2),
            ChannelSpec("ltft_pct", "Long-term fuel trim", "Fuel & Air", "%", 2),
            ChannelSpec("custom_temp_c", "Custom Temp", "Aux", "degC", 1),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mlg_path = root / "source.mlg"
            rec_model = TelemetryModel()
            rec = recording.TelemetryMlgRecorder(
                mlg_path, 1_776_000_000.0, channels=specs, force=True
            )
            for idx in range(5):
                t = idx * 0.25
                rec_model.ingest_snapshot(
                    SnapshotRecord(
                        timestamp=t,
                        values={
                            "engine_rpm": 2000.0 + idx * 500.0,
                            "stft_pct": 1.5,
                            "ltft_pct": -0.5,
                            "custom_temp_c": 75.5 + idx,
                        },
                        received_monotonic=t,
                    ),
                    now=t,
                )
                rec.append(rec_model, t)
            rec.close()

            tl = replay.load_timeline(mlg_path, catalog=ChannelCatalog(specs))
            self.assertEqual(len(tl.channel_specs), 4)

            out_csv = root / "excerpt.csv"
            vp = VirtualParam(
                id="vp-trim-sum",
                name="Total Trim",
                alias="total_trim",
                formula="stft_pct + ltft_pct",
                unit="%",
                digits=2,
            )
            saved = excerpt.save_excerpt(
                tl,
                0.0,
                1.0,
                out_csv,
                virtuals=(vp,),
                catalog=None,
            )
            self.assertEqual(saved.records, 5)
            with out_csv.open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.reader(fh))
            header = rows[0]
            self.assertEqual(header[0], "time_s")
            self.assertIn("Engine speed", header)
            self.assertIn("Custom Temp", header)
            self.assertIn("Total Trim", header)
            rpm_idx = header.index("Engine speed")
            temp_idx = header.index("Custom Temp")
            trim_idx = header.index("Total Trim")
            self.assertEqual(rows[1][rpm_idx], "2000")
            self.assertEqual(rows[1][temp_idx], "75.5")
            self.assertEqual(rows[1][trim_idx], "1.00")

    def test_mlg_mph_unit_preserved_against_reference_catalog(self) -> None:
        mph_specs = (
            ChannelSpec(
                "vehicle_speed_kmh",
                "Vehicle speed",
                "Vehicle",
                "mph",
                1,
                semantics=("vehicle_speed",),
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            mlg_path = Path(td) / "speed_mph.mlg"
            rec_model = TelemetryModel()
            rec = recording.TelemetryMlgRecorder(
                mlg_path, 1_776_000_000.0, channels=mph_specs, force=True
            )
            for idx in range(25):
                t = idx * 0.2
                rec_model.ingest_snapshot(
                    SnapshotRecord(
                        timestamp=t,
                        values={"vehicle_speed_kmh": idx * 3.0},
                        received_monotonic=t,
                    ),
                    now=t,
                )
                rec.append(rec_model, t)
            rec.close()

            ctrl = DashboardController(plugin_host=PluginHost())
            try:
                ctrl.start_replay(mlg_path)
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
                assert ctrl.player is not None
                tl = ctrl.player.timeline
                vss = next(s for s in tl.channel_specs if s.key == "vehicle_speed_kmh")
                self.assertEqual(vss.unit, "mph")
                self.assertEqual(vss.base_unit, "mph")
                # 62.137 mph (~100 km/h) reached around idx=21 -> t=4.2s; 72 mph at end.
                obs_drive = tl.checkpoint_before(len(tl.times))[1]
                for i in range(len(tl.times)):
                    tl.observe(obs_drive, i)
                self.assertIsNotNone(obs_drive.acceleration.run("0-100").best)
            finally:
                ctrl.close(timeout=2.0)

    def test_multi_decoder_semantic_speed_candidates_selects_active_decoder(self) -> None:
        class _VssDec:
            def __init__(self, did: str, key: str, unit: str, prio: int, can_id: int) -> None:
                self.decoder_id = did
                self.display_name = did
                self.priority = prio
                self._spec = ChannelSpec(
                    key,
                    did,
                    "Vehicle",
                    unit,
                    1,
                    semantics=("vehicle_speed",),
                    semantic_priority=prio,
                )
                self._can_id = can_id

            def channel_defs(self) -> tuple[ChannelSpec, ...]:
                return (self._spec,)

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, float] | None:
                del is_extended_id, timestamp
                if can_id == self._can_id and len(data) >= 2:
                    return {self._spec.key: float(int.from_bytes(data[:2], "big")) / 10.0}
                return None

        class _MultiPlugin:
            manifest = PluginManifest(
                plugin_id="acme.multi_vss",
                name="Acme Multi VSS",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=("can_decoder",),
            )

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_can_decoder(_VssDec("multi.a", "a_vss_kmh", "km/h", 10, 0x201))
                ctx.register_can_decoder(_VssDec("multi.b", "b_vss_mph", "mph", 20, 0x202))

        host = PluginHost()
        host.register_builtin(_MultiPlugin())
        host.load_core(include_entry_points=False)

        with tempfile.TemporaryDirectory() as td:
            trc_path = Path(td) / "multi_b_mph.trc"
            lines = [";$FILEVERSION=1.1", ";$STARTTIME=45000.0"]
            for idx in range(25):
                t_ms = idx * 100.0  # 0.0 .. 2.4s (within WARMUP_SECONDS=3.0)
                mph_x10 = int(idx * 30)  # 0.0 .. 72.0 mph (> 100 km/h)
                b0, b1 = mph_x10.to_bytes(2, "big")
                lines.append(f"{idx + 1:6d}) {t_ms:9.1f}  Rx         0202  2  {b0:02X} {b1:02X}")
            trc_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            ctrl = DashboardController(plugin_host=host)
            try:
                # Live multi-decoder model resolves b_vss_mph despite higher-priority a_vss_kmh.
                ctrl.set_primary_source("can_decoder", "", persist=False)
                for idx in range(25):
                    t = idx * 0.1
                    mph_x10 = int(idx * 30)
                    ctrl.model.ingest_frame(
                        FrameRecord(
                            arbitration_id=0x202,
                            data=mph_x10.to_bytes(2, "big"),
                            timestamp=t,
                            received_monotonic=t,
                        ),
                        now=t,
                    )
                self.assertIsNotNone(ctrl.model.drive.acceleration.run("0-100").best)

                ctrl.start_replay(trc_path)
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
                assert ctrl.player is not None
                tl = ctrl.player.timeline
                assert isinstance(tl, replay.FrameTimeline)
                self.assertEqual(tl.matched_decoder_ids, ("multi.b",))
                ctrl.start_seek(tl.duration)
                for _ in range(32):
                    if not ctrl.replay_seeking:
                        break
                    ctrl.pump()
                self.assertFalse(ctrl.replay_seeking)
                self.assertIsNotNone(ctrl.model.drive.acceleration.run("0-100").best)
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
