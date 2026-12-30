"""Targeted regression tests for replay catalog isolation, presets, and controller lifecycle."""

from __future__ import annotations

import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    DemoSourceMode,
    PluginContext,
    PluginManifest,
)
from nulz_telemetry import ChannelDef

from nulz import channels as dashboard_channels
from nulz import presets as dashboard_presets
from nulz import replay as dashboard_replay
from nulz import settings as dashboard_settings
from nulz._replay_timelines import FrameTimeline, build_mlg_channel_spec
from nulz.controller import DashboardController
from nulz.controller_types import (
    PrimarySource,
    infer_primary_source_for_plugin_preset_id,
)
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.formats import mlvlg
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.model import FrameRecord, demo_channels
from nulz.plugins import PluginHost, create_plugin_host
from nulz.plugins.api import CanFrameDecoderProvider, PresetProvider, ProtocolProvider
from nulz.protocols.base import (
    EcuInfo,
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.sources import SourceStatus
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from nulz.virtuals import VirtualEngine, VirtualParam
from nulz.workspace import SessionPreset, TabSpec, Workspace

if TYPE_CHECKING:
    from collections.abc import Callable


def _isolated_host() -> PluginHost:
    return create_plugin_host(include_entry_points=False, plugin_dirs=())


def _wait_until(
    ctrl: DashboardController,
    predicate: Callable[[], bool],
    *,
    timeout: float = 4.0,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ctrl.pump()
        if predicate():
            return True
        time.sleep(0.01)
    ctrl.pump()
    return bool(predicate())


class _VqLikeDecoder(CanFrameDecoderProvider):
    """Plugin CAN decoder sharing rpm/ect/ign aliases and label text with built-in Demo."""

    decoder_id = "vq_can"
    display_name = "VQ-Like CAN"
    priority = 10

    def channel_defs(self) -> tuple[ChannelDef, ...]:
        return (
            ChannelDef(
                key="rpm",
                label="Engine speed",
                group="Engine",
                unit="RPM",
                digits=0,
                alias="rpm",
                semantics=("engine_speed",),
            ),
            ChannelDef(
                key="coolant",
                label="Coolant temp",
                group="Temperatures",
                unit="degC",
                digits=1,
                alias="ect",
                semantics=("coolant_temp",),
            ),
            ChannelDef(
                key="coolant_551_c",
                label="Coolant temperature",
                group="Temperatures",
                unit="degC",
                digits=1,
                alias="ect_551",
            ),
            ChannelDef(
                key="final_timing",
                label="Final timing",
                group="Ignition",
                unit="deg",
                digits=1,
                alias="ign",
                semantics=("ignition_timing",),
            ),
        )

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (not is_extended_id) and can_id == 0x180

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id == 0x180 and len(data) >= 2:
            return {"rpm": float((data[0] << 8) | data[1])}
        return None


class _AcmeCanDecoder(CanFrameDecoderProvider):
    decoder_id = "acme_can"
    display_name = "Acme CAN"
    priority = 10

    def channel_defs(self) -> tuple[ChannelDef, ...]:
        return (
            ChannelDef(
                key="acme_rpm",
                label="Acme RPM",
                group="Engine",
                unit="RPM",
                digits=0,
                alias="rpm",
                semantics=("engine_speed",),
            ),
        )

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (not is_extended_id) and can_id == 0x200

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> dict[str, float] | None:
        del is_extended_id, timestamp
        if can_id == 0x200 and len(data) >= 2:
            return {"acme_rpm": float((data[0] << 8) | data[1])}
        return None


class _AcmeDemoProvider:
    source_id = "acme_demo"
    display_name = "Acme Demo"
    mode: DemoSourceMode = "frames"
    priority = 20
    interval_seconds = 0.005

    def reset(self, *, scenario: str | None = None) -> None:
        del scenario

    def step(self, elapsed_s: float, dt_s: float) -> tuple[FrameRecord, ...]:
        del elapsed_s, dt_s
        return (FrameRecord(arbitration_id=0x200, data=struct.pack(">H6x", 3000)),)


class _SimplePresetProvider(PresetProvider):
    def __init__(self, pid: str, name: str) -> None:
        self.provider_id = f"{pid}.provider"
        self.display_name = name
        self.default_preset_id = pid
        self._preset = SessionPreset(
            id=pid,
            name=name,
            workspace=Workspace(
                active_tab_id="tab-main",
                tabs=(TabSpec(id="tab-main", name="Main", widgets=()),),
            ),
            builtin=True,
        )

    def presets(self) -> tuple[SessionPreset, ...]:
        return (self._preset,)


class _FailingTransportProvider(TransportProvider):
    provider_id = "fail-can"
    name = "Failing CAN"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=True, kline_bytes=True)

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def probe_devices(self) -> tuple[Any, ...]:
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        raise RuntimeError("adapter unavailable")


class _StubProtocolSession(ProtocolSession):
    protocol_id = "fail_proto"

    def open(self) -> None:
        return None

    def close(self) -> None:
        return None

    @property
    def is_open(self) -> bool:
        return False

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        del timeout_s
        return EcuInfo(protocol_id=self.protocol_id)

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id=self.protocol_id, timestamp=time.monotonic(), values={})


class _FailingProtocolProvider(ProtocolProvider):
    protocol_id = "fail_proto"
    name = "Failing Proto"
    capabilities = ProtocolCapabilities(live_polling=True)

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> ProtocolSession:
        del options
        return _StubProtocolSession(connection)


class _VqLikePlugin:
    manifest = PluginManifest(
        plugin_id="acme.vq",
        name="Acme VQ",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("can_decoder",),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_can_decoder(_VqLikeDecoder())


class _AcmeCanPlugin:
    manifest = PluginManifest(
        plugin_id="acme.can",
        name="Acme CAN",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("can_decoder",),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_can_decoder(_AcmeCanDecoder())


class _AcmePlatformPlugin:
    manifest = PluginManifest(
        plugin_id="acme.platform",
        name="Acme Platform",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("can_decoder", "demo_source", "preset"),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_can_decoder(_AcmeCanDecoder())
        ctx.register_demo_source(_AcmeDemoProvider())
        ctx.register_preset(_SimplePresetProvider("acme-preset", "Acme Session"))


class _ProtocolOnlyPlugin:
    manifest = PluginManifest(
        plugin_id="acme.obd",
        name="Acme OBD",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("protocol", "preset"),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_protocol(_FailingProtocolProvider())
        ctx.register_preset(_SimplePresetProvider("proto-preset", "OBD Session"))


class _PureLayoutPlugin:
    manifest = PluginManifest(
        plugin_id="acme.layout",
        name="Acme Layout",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("preset",),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_preset(_SimplePresetProvider("layout-preset", "Pure Layout"))


def _write_trc(path: Path, frame_id: int) -> None:
    lines = [
        ";$FILEVERSION=1.1",
        ";$STARTTIME=45000.0",
        f"     1)      10.0  Rx         {frame_id:04X}  8  0B B8 00 00 00 00 00 00",
        f"     2)      60.0  Rx         {frame_id:04X}  8  0B B8 00 00 00 00 00 00",
        f"     3)     110.0  Rx         {frame_id:04X}  8  0B B8 00 00 00 00 00 00",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class ReplayCatalogAndLifecycleHardeningTest(unittest.TestCase):
    def test_csv_replay_aliases_and_mapping_are_independent_of_previous_primary_source(
        self,
    ) -> None:
        host = _isolated_host()
        host.register_builtin(_VqLikePlugin())
        host.load_core(include_entry_points=False)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vq_csv = root / "vq.csv"
            vq_csv.write_text(
                "time_s,rpm,coolant,final_timing\n0.0,1500,88.0,14.5\n0.1,2400,89.0,18.0\n",
                encoding="utf-8",
            )
            demo_csv = root / "demo.csv"
            demo_csv.write_text(
                "time_s,engine_rpm,coolant_temp_c,ignition_timing_deg\n"
                "0.0,1500,88.0,14.5\n0.1,2400,89.0,18.0\n",
                encoding="utf-8",
            )
            generic_csv = root / "generic.csv"
            generic_csv.write_text(
                "time_s,Engine speed (RPM),Coolant temperature (degC)\n"
                "0.0,1500,88.0\n0.1,2400,89.0\n",
                encoding="utf-8",
            )

            settings = dashboard_settings.Settings(
                workspace=Workspace(
                    active_tab_id="t1",
                    tabs=(TabSpec(id="t1", name="Main", widgets=()),),
                    virtuals=(
                        VirtualParam(
                            id="vp-t",
                            name="Sum",
                            alias="t",
                            formula="ect + ign",
                            unit="",
                            digits=1,
                        ),
                    ),
                )
            )
            ctrl = DashboardController(settings=settings, plugin_host=host)
            try:
                # 1) Opening VQ CSV from builtin_demo must keep clean ect/ign aliases (zero *_2).
                ctrl.set_primary_source("builtin_demo", persist=False)
                self.assertTrue(ctrl.start_replay(vq_csv))
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.player is not None))
                assert ctrl.catalog is not None
                assert ctrl.virtual_engine is not None
                self.assertEqual(
                    [(s.key, s.alias) for s in ctrl.catalog if not s.is_virtual],
                    [("rpm", "rpm"), ("coolant", "ect"), ("final_timing", "ign")],
                )
                self.assertIsNone(ctrl.virtual_engine.error_for("fx:t"))
                ctrl.stop_source()

                # 2) Opening Demo CSV from can_decoder must keep clean rpm/ect/ign aliases.
                ctrl.set_primary_source("can_decoder", "plugin:acme.vq", persist=False)
                self.assertTrue(ctrl.start_replay(demo_csv))
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.player is not None))
                assert ctrl.catalog is not None
                self.assertEqual(
                    [(s.key, s.alias) for s in ctrl.catalog if not s.is_virtual],
                    [
                        ("engine_rpm", "rpm"),
                        ("coolant_temp_c", "ect"),
                        ("ignition_timing_deg", "ign"),
                    ],
                )
                ctrl.stop_source()

                # 3) Generic label-only CSV must map deterministically regardless of prior primary.
                ctrl.set_primary_source("builtin_demo", persist=False)
                self.assertTrue(ctrl.start_replay(generic_csv))
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.player is not None))
                assert ctrl.catalog is not None
                keys_after_demo = [s.key for s in ctrl.catalog if not s.is_virtual]
                ctrl.stop_source()

                ctrl.set_primary_source("can_decoder", "plugin:acme.vq", persist=False)
                self.assertTrue(ctrl.start_replay(generic_csv))
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.player is not None))
                assert ctrl.catalog is not None
                keys_after_vq = [s.key for s in ctrl.catalog if not s.is_virtual]
                self.assertEqual(keys_after_demo, keys_after_vq)
            finally:
                ctrl.close(timeout=2.0)

    def test_mlg_spec_mph_recomputes_unit_choices_and_restores_unmangled_alias(self) -> None:
        vq_specs = tuple(
            dashboard_channels.ChannelSpec(
                key=d.key,
                label=d.label,
                group=d.group,
                unit=d.unit,
                digits=d.digits,
                alias=d.alias,
                semantics=d.semantics,
            )
            for d in _VqLikeDecoder().channel_defs()
        )
        merged = dashboard_channels.ChannelCatalog((*demo_channels(), *vq_specs))
        vq_rpm_in_merged = merged.get("rpm")
        assert vq_rpm_in_merged is not None
        self.assertEqual(vq_rpm_in_merged.alias, "rpm_2")

        rpm_fld = mlvlg.FieldSpec("rpm", "RPM", "Engine", mlvlg.MLG_F32, digits=0)
        rpm_spec = build_mlg_channel_spec("rpm", "rpm", rpm_fld, merged)
        self.assertEqual(rpm_spec.alias, "rpm")

        vss_fld = mlvlg.FieldSpec("vehicle_speed_kmh", "mph", "Vehicle", mlvlg.MLG_F32, digits=1)
        vss_spec = build_mlg_channel_spec("vehicle_speed_kmh", "Vehicle speed", vss_fld, merged)
        self.assertEqual(vss_spec.unit, "mph")
        self.assertEqual(vss_spec.base_unit, "mph")
        self.assertEqual(vss_spec.unit_choices, ("mph", "km/h"))

        replay_cat = dashboard_channels.ChannelCatalog((rpm_spec, vss_spec))
        rpm_in_replay = replay_cat.get("rpm")
        assert rpm_in_replay is not None
        self.assertEqual(rpm_in_replay.alias, "rpm")
        eng = VirtualEngine(
            replay_cat,
            (VirtualParam(id="vp-r", name="Half", alias="half_r", formula="rpm / 2"),),
        )
        self.assertIsNone(eng.error_for("fx:half_r"))

    def test_frame_timeline_plugin_reload_updates_catalog_and_keeps_unmatched_empty(self) -> None:
        host = _isolated_host()
        host.load_core(include_entry_points=False)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            matched_trc = root / "matched.trc"
            unmatched_trc = root / "unmatched.trc"
            _write_trc(matched_trc, 0x200)
            _write_trc(unmatched_trc, 0x7E0)

            ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
            try:
                # Open matched TRC before plugin is enabled -> empty catalog, matched == ().
                self.assertTrue(ctrl.start_replay(matched_trc))
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.player is not None))
                assert ctrl.player is not None
                tl = ctrl.player.timeline
                assert isinstance(tl, FrameTimeline)
                self.assertEqual(tl.matched_decoder_ids, ())
                assert ctrl.catalog is not None
                self.assertEqual([s.key for s in ctrl.catalog if not s.is_virtual], [])

                # Enable plugin while replay is loaded -> on_plugins_reloaded rematches timeline.
                host.register_builtin(_AcmeCanPlugin())
                host.load_core(include_entry_points=False)
                ctrl.on_plugins_reloaded()
                self.assertEqual(tl.matched_decoder_ids, ("acme_can",))
                assert ctrl.catalog is not None
                self.assertIn("acme_rpm", ctrl.catalog)

                # Also verify _advance_replay_budgeted() syncs catalog when decoder activates live.
                tl.matched_decoder_ids = ()
                ctrl.new_model()
                ctrl.sync_workspace_runtime()
                assert ctrl.catalog is not None
                self.assertNotIn("acme_rpm", ctrl.catalog)
                ctrl.player.play(0.0)
                ctrl.advance_replay(now=0.2)
                self.assertEqual(ctrl.model.active_decoder_ids(), ("acme_can",))
                assert ctrl.catalog is not None
                self.assertIn("acme_rpm", ctrl.catalog)
                ctrl.stop_source()

                # Unmatched TRC must still keep zero CAN channels even after on_plugins_reloaded.
                self.assertTrue(ctrl.start_replay(unmatched_trc))
                self.assertTrue(_wait_until(ctrl, lambda: ctrl.player is not None))
                assert ctrl.player is not None
                tl_un = ctrl.player.timeline
                assert isinstance(tl_un, FrameTimeline)
                self.assertEqual(tl_un.matched_decoder_ids, ())
                ctrl.on_plugins_reloaded()
                self.assertEqual(tl_un.matched_decoder_ids, ())
                assert ctrl.catalog is not None
                self.assertEqual([s.key for s in ctrl.catalog if not s.is_virtual], [])
            finally:
                ctrl.close(timeout=2.0)

    def test_protocol_only_plugin_preset_switches_primary_source_to_none(self) -> None:
        host = _isolated_host()
        host.register_builtin(_ProtocolOnlyPlugin())
        host.register_builtin(_PureLayoutPlugin())
        host.load_core(include_entry_points=False)

        self.assertEqual(
            infer_primary_source_for_plugin_preset_id(host, "proto-preset"),
            PrimarySource("none", ""),
        )
        self.assertIsNone(infer_primary_source_for_plugin_preset_id(host, "layout-preset"))

        ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
        try:
            self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
            proto_preset = host.presets.get_preset("proto-preset")
            assert proto_preset is not None
            ctrl.apply_catalog_source_for_preset(proto_preset)
            self.assertEqual(ctrl.primary_source(), PrimarySource("none", ""))
            assert ctrl.catalog is not None
            self.assertNotIn("engine_rpm", ctrl.catalog)
        finally:
            ctrl.close(timeout=2.0)

    def test_preset_switch_preserves_live_session_and_headless_bridge_aligns_demo(self) -> None:
        host = _isolated_host()
        host.register_builtin(_AcmePlatformPlugin())
        host.load_core(include_entry_points=False)
        ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
        try:
            # Active live CAN session: applying Demo Preset must NOT clobber primary_source.
            ctrl.set_primary_source("can_decoder", "", persist=False)
            ctrl.demo_source = False
            ctrl.set_source_status("connected", "live can")
            self.assertEqual(ctrl.connection_mode(), "live")
            demo_preset = dashboard_presets.builtin_presets()[0]
            ctrl.apply_catalog_source_for_preset(demo_preset)
            self.assertEqual(ctrl.primary_source(), PrimarySource("can_decoder", ""))
            ctrl.set_source_status("idle", "")

            # HeadlessWorkbenchBridge.apply_preset aligns demo_source_selection & running demo.
            bridge = HeadlessWorkbenchBridge(ctrl)
            ctrl.start_demo(source_id="universal")
            self.assertEqual(ctrl.active_demo_source_id, "universal")
            acme_preset = host.presets.get_preset("acme-preset")
            assert acme_preset is not None
            bridge.apply_preset(acme_preset)
            self.assertEqual(ctrl.demo_source_selection, "acme_demo")
            self.assertEqual(ctrl.active_demo_source_id, "acme_demo")

            bridge.apply_preset(demo_preset)
            self.assertEqual(ctrl.demo_source_selection, "universal")
            self.assertEqual(ctrl.active_demo_source_id, "universal")
        finally:
            ctrl.close(timeout=2.0)

    def test_failed_connect_preserves_catalog_source_and_connected_persists_it(self) -> None:
        host = _isolated_host()
        host.transports.register(_FailingTransportProvider())
        fail_proto = _FailingProtocolProvider()
        host.protocols.register(fail_proto)
        with tempfile.TemporaryDirectory() as td:
            settings_path = Path(td) / "settings.json"
            ctrl = DashboardController(
                settings=dashboard_settings.Settings(),
                settings_path=settings_path,
                plugin_host=host,
            )
            try:
                ctrl.set_primary_source("builtin_demo", "builtin_demo", persist=True)
                self.assertTrue(ctrl.wait_background(timeout=2.0))
                self.assertEqual(ctrl.settings.catalog_source, "builtin_demo")

                # Failing protocol connect must leave builtin_demo & 8 virtuals intact.
                target = DiagnosticTargetSpec(
                    target_id="fail_ecu",
                    name="Fail ECU",
                    protocol_id=fail_proto.protocol_id,
                    transport_hint="can",
                    supports_live_polling=True,
                )
                self.assertTrue(
                    ctrl.start_protocol_target(
                        target,
                        channel="fail0",
                        provider_id="fail-can",
                        interface="can",
                    )
                )
                self.assertTrue(
                    _wait_until(ctrl, lambda: ctrl.source_state == "error", timeout=3.0)
                )
                self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
                self.assertEqual(ctrl.settings.catalog_source, "builtin_demo")
                assert ctrl.catalog is not None
                assert ctrl.virtual_engine is not None
                self.assertIn("engine_rpm", ctrl.catalog)
                for vp in dashboard_presets.default_virtuals():
                    self.assertIsNone(ctrl.virtual_engine.error_for(vp.key))

                # Failing live CAN connect must also leave builtin_demo intact until connected.
                ctrl.set_source_status("idle", "")
                self.assertTrue(
                    ctrl.start_pcan(
                        channel="fail0",
                        provider_id="fail-can",
                        interface="can",
                    )
                )
                self.assertTrue(
                    _wait_until(ctrl, lambda: ctrl.source_state == "error", timeout=3.0)
                )
                self.assertEqual(ctrl.primary_source().kind, "builtin_demo")
                self.assertEqual(ctrl.settings.catalog_source, "builtin_demo")

                # Receiving SourceStatus("connected") on live CAN switches & persists can_decoder.
                ctrl.demo_source = False
                ctrl._pump_source_status(
                    SourceStatus("connected", "CAN live"),
                    time.monotonic(),
                    ctrl.stop_recording,
                )
                self.assertEqual(ctrl.primary_source(), PrimarySource("can_decoder", ""))
                self.assertEqual(ctrl.settings.catalog_source, "can_decoder")
                self.assertTrue(ctrl.wait_background(timeout=2.0))
                reloaded = dashboard_settings.load(settings_path)
                self.assertEqual(reloaded.catalog_source, "can_decoder")
            finally:
                ctrl.close(timeout=2.0)

    def test_drain_until_idle_rechecks_settings_writer_after_pump(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(
                settings=dashboard_settings.Settings(),
                settings_path=Path(td) / "settings.json",
            )
            try:
                ctrl.store_settings(catalog_source="builtin_demo")
                self.assertTrue(ctrl.wait_background(timeout=2.0))

                gate = threading.Event()
                orig_save = dashboard_settings.save

                def _slow_save(path: Path, settings_obj: Any) -> Path:
                    gate.wait(timeout=1.5)
                    return orig_save(path, settings_obj)

                fired = False
                orig_pump = ctrl.pump

                def _pump_that_enqueues(*args: Any, **kwargs: Any) -> Any:
                    nonlocal fired
                    res = orig_pump(*args, **kwargs)
                    if not fired:
                        fired = True
                        ctrl.store_settings(catalog_source="none")
                    return res

                with (
                    patch("nulz.runtime.dashboard_settings.save", side_effect=_slow_save),
                    patch.object(ctrl, "pump", side_effect=_pump_that_enqueues),
                ):
                    self.assertFalse(ctrl.drain_until_idle(timeout=0.05))
                    gate.set()
                    self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
            finally:
                ctrl.close(timeout=2.0)

    def test_mlg_loader_selects_candidate_without_primary_dependence(self) -> None:
        host = _isolated_host()
        host.register_builtin(_VqLikePlugin())
        host.load_core(include_entry_points=False)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mlg_path = root / "vq.mlg"
            field_specs = (
                mlvlg.FieldSpec("Date", "s", "Time", mlvlg.MLG_U32, digits=0),
                mlvlg.FieldSpec("Elapsed", "s", "Time", mlvlg.MLG_F32, digits=3),
                mlvlg.FieldSpec("rpm", "RPM", "Engine", mlvlg.MLG_F32, digits=0),
                mlvlg.FieldSpec("coolant", "degC", "Temperatures", mlvlg.MLG_F32, digits=1),
                mlvlg.FieldSpec("final_timing", "deg", "Ignition", mlvlg.MLG_F32, digits=1),
            )
            with mlg_path.open("wb") as fh:
                writer = mlvlg.StreamWriter(fh, field_specs, 1_776_000_000)
                writer.write((1_776_000_000, 0.0, 1500.0, 88.0, 14.5), 0.0)
                writer.write((1_776_000_001, 0.1, 2400.0, 89.0, 18.0), 0.1)

            ctrl = DashboardController(settings=dashboard_settings.Settings(), plugin_host=host)
            try:
                cands = ctrl._replay_candidate_catalogs()
                tl = dashboard_replay.load_mlg(mlg_path, candidate_catalogs=cands)
                self.assertEqual(
                    [(s.key, s.alias) for s in tl.channel_specs],
                    [("rpm", "rpm"), ("coolant", "ect"), ("final_timing", "ign")],
                )
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
