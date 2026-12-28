"""Unit tests for PR 2 (#86): Layer 3 DynamicWatchManager, paced CAN batch TX, MLG & MCP."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nulz_telemetry import (
    ChannelDef,
    DynamicBinding,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchPreset,
    DynamicWatchStatus,
    EnumCodec,
    LinearCodec,
    pack_dynamic_groups,
)

from nulz import recording as dashboard_recording
from nulz import replay as dashboard_replay
from nulz import settings as dashboard_settings
from nulz.controller import DashboardController
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.plugins import PluginContext, create_plugin_host
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    CanFrameDecoderProvider,
    CanWatchConnection,
    DiagnosticsExtensionProvider,
    DynamicWatchProfileOption,
    PluginManifest,
    ProtocolProvider,
    canonical_watch_key,
    provider_ecu_profiles,
    provider_protocol_ids,
    provider_transport_mode,
)
from nulz.protocols.base import (
    EcuInfo,
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.sources import ControlMailbox, ControlStatus
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _isolated_host():
    return create_plugin_host(include_entry_points=False, plugin_dirs=())


def _make_sample_catalog(ecu_family: str = "test_ecu") -> DynamicSignalCatalog:
    sig_rpm = DynamicSignalDef(
        channel=ChannelDef(
            key="watch:engine_speed_ram",
            label="RAM Engine Speed",
            group="Engine",
            unit="rpm",
            digits=0,
        ),
        binding=DynamicBinding(kind="ram", address=0xFFFF8000, width=2, byte_order="big"),
        codec=LinearCodec(factor=12.5, offset=0.0),
        read_safety="safe",
    )
    sig_state = DynamicSignalDef(
        channel=ChannelDef(
            key="watch:fuel_loop_mode",
            label="Fuel Loop Mode",
            group="Fuel",
            kind="enum",
            digits=0,
        ),
        binding=DynamicBinding(kind="ram", address=0xFFFF8004, width=1),
        codec=EnumCodec(values=((0, "OPEN"), (1, "CLOSED")), default="UNK"),
        read_safety="candidate",
    )
    sig_restr = DynamicSignalDef(
        channel=ChannelDef(
            key="watch:restricted_diag_register",
            label="Restricted Diag Reg",
            group="Debug",
            unit="",
            digits=0,
        ),
        binding=DynamicBinding(kind="ram", address=0xFFFF8008, width=2),
        codec=LinearCodec(factor=1.0, offset=0.0),
        read_safety="restricted",
    )
    return DynamicSignalCatalog(
        catalog_id=f"{ecu_family}.sample",
        ecu_families=(ecu_family,),
        rom_ids=("ROM001", "ROM002"),
        signals=(sig_rpm, sig_state, sig_restr),
        presets=(
            DynamicWatchPreset(
                preset_id="basic",
                name="Basic Watch",
                signal_keys=("watch:engine_speed_ram", "watch:fuel_loop_mode"),
                default_divider=2,
            ),
        ),
    )


class _MockCanWatchProvider:
    provider_id = "mock.can_watch"
    display_name = "Mock CAN Watch"
    transport_mode = "can"

    def __init__(self, *, use_batch: bool = True) -> None:
        self._use_batch = use_batch
        self._catalog = _make_sample_catalog()
        self._plan_calls = 0
        self._next_gen = 1
        self._active_plan: DynamicWatchPlan | None = None
        self._confirmed = False
        self._disconnected_calls = 0
        self.sent_batches: list[tuple[int, tuple[bytes, ...], float]] = []
        self.sent_frames: list[tuple[int, bytes, float]] = []
        self.clear_calls = 0
        self.revision = 0

    def list_ecu_profiles(self) -> tuple[DynamicWatchProfileOption, ...]:
        return (
            DynamicWatchProfileOption(
                profile_id="rom001",
                display_name="Test ECU (ROM001)",
                ecu_identity={"rom_id": "ROM001"},
            ),
        )

    def capabilities(self) -> DynamicWatchCapabilities:
        return DynamicWatchCapabilities(
            supported_binding_kinds=frozenset({"ram"}),
            max_groups=4,
            max_bytes_per_group=7,
            max_slots_per_group=7,
            allowed_widths=(1, 2, 4),
            allowed_dividers=(1, 2, 4, 8),
            base_rate_hz=97.65625,
            address_alignment_required=True,
            address_range=(0xFFFF0000, 0xFFFFBFFF),
        )

    def catalog_for(
        self, ecu_identity: Mapping[str, Any] | None = None
    ) -> DynamicSignalCatalog | None:
        if ecu_identity is not None and ecu_identity.get("rom_id") == "UNKNOWN":
            return None
        return self._catalog

    def plan(self, signals: Sequence[DynamicSignalDef], *, divider: int = 1) -> DynamicWatchPlan:
        self._plan_calls += 1
        gen = self._next_gen
        self._next_gen += 1
        return pack_dynamic_groups(signals, self.capabilities(), divider=divider, generation=gen)

    def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
        payloads = (
            *(
                bytes([0x11, plan.generation, idx, 0, 0, 0, 0, 0])
                for idx in range(len(plan.signal_keys))
            ),
            bytes([0x12, plan.generation, len(plan.groups), 0, 0, 0, 0, 0]),
        )
        if self._use_batch and isinstance(connection, CanWatchConnection):
            ok = connection.send_batch(0x6FF, payloads, spacing_s=0.025)
            if not ok:
                raise RuntimeError("CAN batch rejected")
            self.sent_batches.append((0x6FF, payloads, 0.025))
        else:
            send_frame = getattr(connection, "send_frame", None)
            assert callable(send_frame)
            for p in payloads:
                if not send_frame(0x6FF, p, spacing_s=0.025):
                    raise RuntimeError("CAN frame rejected")
                self.sent_frames.append((0x6FF, p, 0.025))
        self._active_plan = plan
        self._confirmed = True
        self.revision += 1
        return self.status()

    def clear(self, connection: object) -> DynamicWatchStatus:
        self.clear_calls += 1
        if isinstance(connection, CanWatchConnection):
            connection.send_frame(0x6FF, b"\x10\x00\x00\x00\x00\x00\x00\x00", spacing_s=0.025)
        self._active_plan = None
        self._confirmed = False
        self.revision += 1
        return self.status()

    def on_bus_disconnected(self) -> None:
        self._disconnected_calls += 1
        self._active_plan = None
        self._confirmed = False

    def status(self) -> DynamicWatchStatus:
        if self._active_plan is None:
            return DynamicWatchStatus(active=False)
        return DynamicWatchStatus(
            active=True,
            confirmed=self._confirmed,
            generation=self._active_plan.generation,
            group_count=len(self._active_plan.groups),
            signal_keys=self._active_plan.signal_keys,
            effective_hz=self._active_plan.estimated_rate_hz,
        )


class _MockProtoWatchProvider:
    provider_id = "mock.proto_watch"
    display_name = "Mock Protocol Watch"
    transport_mode = "protocol"
    protocol_ids = ("mock_proto",)

    def __init__(self) -> None:
        self._catalog = _make_sample_catalog("proto_ecu")
        self._active_plan: DynamicWatchPlan | None = None
        self.apply_sessions: list[object] = []
        self.clear_sessions: list[object] = []
        self.read_calls = 0
        self.disconnected_calls = 0

    def capabilities(self) -> DynamicWatchCapabilities:
        return DynamicWatchCapabilities(
            supported_binding_kinds=frozenset({"ram"}),
            max_groups=1,
            max_bytes_per_group=62,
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
        self.apply_sessions.append(connection)
        self._active_plan = plan
        return self.status()

    def clear(self, connection: object) -> DynamicWatchStatus:
        self.clear_sessions.append(connection)
        self._active_plan = None
        return self.status()

    def read_sample(self, connection: object) -> Mapping[str, Any]:
        del connection
        self.read_calls += 1
        if self._active_plan is None:
            return {}
        return {
            "engine_speed_ram": 2450.0,
            "watch:fuel_loop_mode": "CLOSED",
        }

    def on_bus_disconnected(self) -> None:
        self.disconnected_calls += 1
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


class _FakeConn(TransportConnection):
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


class _FakeTransportProvider(TransportProvider):
    provider_id = "mock-can"
    display_name = "Mock CAN"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=True)

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def open(self, config: TransportConfig) -> TransportConnection:
        c = _FakeConn(config)
        c.open()
        return c


class _MockProtoSession(ProtocolSession):
    protocol_id = "mock_proto"

    def __init__(self, connection: TransportConnection) -> None:
        super().__init__(connection)
        self._params = (
            ProtocolParameter(
                key="mock:rpm", param_id="rpm", label="RPM", unit="rpm", group="Engine", digits=0
            ),
        )

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return self._params

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        del timeout_s
        return EcuInfo(
            protocol_id=self.protocol_id,
            part_number="ECU-PART-1",
            ecu_id="ECUID01",
            cal_id="CAL001",
            vin="1HGCM82633A123456",
        )

    def poll_once(self, *, timeout_s: float = 0.5) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(
            protocol_id=self.protocol_id,
            timestamp=time.monotonic(),
            values={"mock:rpm": 950.0},
        )


class _MockProtoProvider(ProtocolProvider):
    protocol_id = "mock_proto"
    display_name = "Mock Proto"
    capabilities = ProtocolCapabilities(live_polling=True, read_ecu_info=True)

    def create_session(self, connection: TransportConnection, **options: Any) -> ProtocolSession:
        del options
        return _MockProtoSession(connection)


class _MockDiagProvider(DiagnosticsExtensionProvider):
    provider_id = "mock.diag"

    def __init__(self, targets: Sequence[DiagnosticTargetSpec]) -> None:
        self._targets = tuple(targets)

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return self._targets


class _MockDecoderWithCache(CanFrameDecoderProvider):
    decoder_id = "mock.cache_decoder"
    display_name = "Mock Cache Decoder"

    def __init__(self) -> None:
        self.watch_cache_cleared = 0

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> Mapping[str, Any] | None:
        del can_id, data, is_extended_id, timestamp
        return None

    def clear_watch_cache(self) -> None:
        self.watch_cache_cleared += 1


def _wait_until(ctrl: DashboardController, pred: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ctrl.pump()
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


class DynamicWatchManagerTests(unittest.TestCase):
    def test_sdk_helpers_and_send_can_batch_pacing_and_validation(self) -> None:
        self.assertEqual(canonical_watch_key("rpm"), "watch:rpm")
        self.assertEqual(canonical_watch_key("watch:rpm"), "watch:rpm")
        self.assertEqual(provider_transport_mode(object()), "can")
        self.assertEqual(provider_protocol_ids(object()), ())
        self.assertEqual(provider_ecu_profiles(object()), ())

        prov = _MockCanWatchProvider()
        self.assertEqual(provider_transport_mode(prov), "can")
        self.assertEqual(len(provider_ecu_profiles(prov)), 1)

        host = _isolated_host()
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                mailbox = ControlMailbox(capacity=32)
                ctrl.control_requests = mailbox
                ctrl.control_active = True
                ctrl.pcan_listen_only = False

                # 1..8 byte single frame accepted with spacing_s.
                self.assertTrue(ctrl.send_can_frame(0x6FF, b"\x01\x02", spacing_s=0.025))
                req = mailbox.get_nowait()
                self.assertEqual(req.payload, b"\x01\x02")
                self.assertAlmostEqual(req.spacing, 0.025)

                # Invalid payload sizes rejected.
                with self.assertRaises(ValueError):
                    ctrl.send_can_frame(0x6FF, b"")
                with self.assertRaises(ValueError):
                    ctrl.send_can_frame(0x6FF, b"\x00" * 9)

                # Atomic batch shares one request_id and applies pacing.
                payloads = [bytes([i, 0, 0, 0, 0, 0, 0, 0]) for i in range(5)]
                self.assertTrue(
                    ctrl.send_can_batch(0x6FF, payloads, spacing_s=0.025, command="dynamic_watch")
                )
                drained = [mailbox.get_nowait() for _ in range(5)]
                req_ids = {r.request_id for r in drained}
                self.assertEqual(len(req_ids), 1)
                self.assertEqual([r.frame_index for r in drained], [0, 1, 2, 3, 4])
                self.assertEqual([r.final for r in drained], [False, False, False, False, True])
                self.assertTrue(all(abs(r.spacing - 0.025) < 1e-9 for r in drained))

                # bus_exclusive_active blocks both send_can_frame and send_can_batch.
                ctrl.acquire_bus_exclusive("test")
                self.assertFalse(ctrl.send_can_frame(0x6FF, b"\x01\x02"))
                self.assertFalse(ctrl.send_can_batch(0x6FF, payloads))
                ctrl.release_bus_exclusive("test")

                # Dynamic watch sent ControlStatus does not spam control_status banner.
                prev_status = ctrl.control_status
                port = ctrl.inbox.producer(ctrl.allocate_source_port().origin)
                port.post(ControlStatus("sent", "slot 0 sent", command="dynamic_watch"))
                ctrl.pump()
                self.assertEqual(ctrl.control_status, prev_status)
                port.post(ControlStatus("error", "tx failed", command="dynamic_watch"))
                ctrl.pump()
                self.assertIn("tx failed", ctrl.control_status)
            finally:
                ctrl.close(timeout=2.0)

    def test_can_watch_lifecycle_catalog_gating_clear_and_live_reload(self) -> None:
        host = _isolated_host()
        prov = _MockCanWatchProvider(use_batch=True)
        decoder = _MockDecoderWithCache()
        host.dynamic_watch.register(prov)
        host.can_decoders.register(decoder)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                cat = ctrl.watch_manager.catalog_for(prov.provider_id)
                assert cat is not None
                safe_sig, cand_sig, restr_sig = cat.signals

                # Pure preview does NOT call mutating provider.plan().
                preview = ctrl.watch_manager.preview_plan(
                    prov.provider_id, (safe_sig, cand_sig), divider=2
                )
                self.assertEqual(prov._plan_calls, 0)
                self.assertEqual(preview.bytes_used, 3)

                # Fail-closed when disconnected / demo / listen-only / bus_exclusive / restricted.
                with self.assertRaises(RuntimeError):
                    ctrl.watch_manager.apply(prov.provider_id, (safe_sig,))

                # Simulate an active ACK live CAN worker.
                mailbox = ControlMailbox(capacity=64)
                stop_ev = threading.Event()
                dummy_worker = threading.Thread(
                    target=lambda: stop_ev.wait(5.0),
                    name="mock-live-can",
                    daemon=True,
                )
                dummy_worker.start()
                ctrl.worker = dummy_worker
                ctrl.control_requests = mailbox
                ctrl.source_state = "connected"
                ctrl.demo_source = False
                ctrl.control_active = False
                ctrl.pcan_listen_only = True

                # Listen-only rejected.
                with self.assertRaises(RuntimeError):
                    ctrl.watch_manager.apply(prov.provider_id, (safe_sig,))

                # Enable ACK TX.
                ctrl.control_active = True
                ctrl.pcan_listen_only = False

                # Restricted signal without explicit confirmation rejected.
                with self.assertRaises(RuntimeError):
                    ctrl.watch_manager.apply(prov.provider_id, (restr_sig,))

                # bus_exclusive rejected.
                ctrl.acquire_bus_exclusive("flash")
                with self.assertRaises(RuntimeError):
                    ctrl.watch_manager.apply(prov.provider_id, (safe_sig,))
                ctrl.release_bus_exclusive("flash")

                # When watch is OFF, MLG bindings do NOT include watch:* channels.
                self.assertFalse(any(b.key.startswith("watch:") for b in ctrl._mlg_bindings))

                # Apply safe + non-numeric enum candidate signals.
                rev_before = ctrl.watch_manager.revision
                status = ctrl.watch_manager.apply(prov.provider_id, (safe_sig, cand_sig), divider=2)
                self.assertTrue(status.active)
                self.assertGreater(ctrl.watch_manager.revision, rev_before)
                self.assertEqual(len(prov.sent_batches), 1)
                self.assertEqual(prov.sent_batches[0][0], 0x6FF)
                self.assertAlmostEqual(prov.sent_batches[0][2], 0.025)

                # Active watch signals appear in catalog under "Dynamic Watch" (numeric + enum).
                assert ctrl.catalog is not None
                rpm_spec = ctrl.catalog.get("watch:engine_speed_ram")
                mode_spec = ctrl.catalog.get("watch:fuel_loop_mode")
                self.assertIsNotNone(rpm_spec)
                self.assertIsNotNone(mode_spec)
                assert rpm_spec is not None and mode_spec is not None
                self.assertEqual(rpm_spec.group, "Dynamic Watch")
                self.assertTrue(rpm_spec.numeric)
                self.assertEqual(mode_spec.group, "Dynamic Watch")
                self.assertFalse(mode_spec.numeric)
                self.assertIsNone(ctrl.catalog.get("watch:restricted_diag_register"))

                # Seed live watch values and verify clear() purges model + decoder cache + catalog.
                ctrl.model.values["watch:engine_speed_ram"] = 1800.0
                ctrl.model.raw["watch:engine_speed_ram"] = 1800.0
                ctrl.model.values["watch:fuel_loop_mode"] = "CLOSED"
                ctrl.watch_manager.clear()
                self.assertNotIn("watch:engine_speed_ram", ctrl.model.values)
                self.assertNotIn("watch:fuel_loop_mode", ctrl.model.values)
                self.assertGreaterEqual(decoder.watch_cache_cleared, 1)
                self.assertIsNone(ctrl.catalog.get("watch:engine_speed_ram"))
                self.assertFalse(any(b.key.startswith("watch:") for b in ctrl._mlg_bindings))

                # Apply with restricted confirmed, then test ecu_reset + live plugin reload.
                ctrl.watch_manager.apply(
                    prov.provider_id, (safe_sig, restr_sig), confirmed_restricted=True
                )
                self.assertTrue(ctrl.watch_manager.snapshot().active)
                ctrl.emit_bus_lifecycle("ecu_reset")
                ctrl.pump()
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                self.assertGreaterEqual(prov._disconnected_calls, 1)
                self.assertIsNone(ctrl.catalog.get("watch:engine_speed_ram"))

                # on_plugins_reloaded drops active watch cleanly.
                ctrl.watch_manager.apply(prov.provider_id, (safe_sig,))
                ctrl.on_plugins_reloaded()
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                self.assertIsNone(ctrl.catalog.get("watch:engine_speed_ram"))
                stop_ev.set()
                dummy_worker.join(timeout=1.0)
            finally:
                ctrl.close(timeout=2.0)

    def test_protocol_watch_fallback_poll_mutating_invalidation_identity_and_mcp(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _MockProtoProvider()
        wp = _MockProtoWatchProvider()
        tgt = DiagnosticTargetSpec(
            target_id="mock.proto.ecu",
            name="Mock Proto ECU",
            protocol_id="mock_proto",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.transports.register(tp)
        host.protocols.register(pp)
        host.diagnostics.register(_MockDiagProvider((tgt,)))
        host.dynamic_watch.register(wp)

        @dataclass
        class _FakeRomId:
            xmlid: str = "ROMXML01"
            memmodel: str = "SH7058"
            ecu_family: str = "IGNORED_FAMILY"

        @dataclass
        class _FakeRomDef:
            rom_id: _FakeRomId

        @dataclass
        class _FakeRomSess:
            definition: _FakeRomDef

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            bridge = HeadlessWorkbenchBridge(ctrl)
            server = DashboardMcpServer(
                bridge,
                auth=AuthStore(config_dir=Path(td)),
                write_runtime_file=False,
                auto_register_plugin_servers=False,
            )

            def _call_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
                resp = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    },
                    read_only=True,
                )
                assert isinstance(resp, dict)
                return json.loads(resp["result"]["content"][0]["text"])

            try:
                # 1. ROM identity uses xmlid + memmodel (never ecu_family).
                rom_ident = ctrl.watch_manager.resolve_ecu_identity(
                    rom_session=_FakeRomSess(_FakeRomDef(_FakeRomId()))
                )
                self.assertEqual(rom_ident, {"rom_id": "ROMXML01", "mcu": "SH7058"})
                self.assertNotIn("ecu_family", rom_ident)

                # 2. Start live protocol target and verify EcuInfo overrides ROM identity.
                self.assertTrue(
                    ctrl.start_protocol_target(
                        tgt,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                self.assertTrue(
                    _wait_until(ctrl, lambda: ctrl.primary_protocol_session() is not None)
                )
                ident = ctrl.watch_manager.resolve_ecu_identity()
                self.assertEqual(ident["part_number"], "ECU-PART-1")
                self.assertEqual(ident["cal_id"], "CAL001")

                # 3. Apply protocol watch and confirm fallback poll populates model.values.
                cat = ctrl.watch_manager.catalog_for(wp.provider_id)
                assert cat is not None
                ctrl.watch_manager.apply(wp.provider_id, cat.signals[:2])
                self.assertTrue(
                    _wait_until(
                        ctrl,
                        lambda: ctrl.model.values.get("watch:engine_speed_ram") == 2450.0,
                    )
                )
                self.assertEqual(ctrl.model.values.get("watch:fuel_loop_mode"), "CLOSED")

                # 4. MCP get_dashboard_state and get_protocol_info expose read-only dynamic_watch.
                state = _call_mcp("get_dashboard_state", {"section": "connection"})
                dw_state = state["connection"]["dynamic_watch"]
                self.assertTrue(dw_state["active"])
                self.assertEqual(dw_state["provider_id"], "mock.proto_watch")
                self.assertEqual(dw_state["signal_count"], 2)
                proto_info = _call_mcp("get_protocol_info", {})
                self.assertEqual(proto_info["dynamic_watch"]["provider_id"], "mock.proto_watch")

                # 5. Mutating borrow invalidates active protocol watch and clears model watch:*!
                sid = ctrl._primary_protocol_session_id
                assert sid is not None
                with ctrl.borrow_protocol_session(sid, mutating=True):
                    pass
                ctrl.pump()
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                self.assertGreaterEqual(wp.disconnected_calls, 1)
                self.assertNotIn("watch:engine_speed_ram", ctrl.model.values)
            finally:
                ctrl.close(timeout=2.0)

    def test_mlg_recording_and_replay_preserves_long_colliding_watch_keys_and_settings(
        self,
    ) -> None:
        # Two >33 char watch:* keys sharing an identical 33-byte prefix.
        k1 = "watch:long_shared_prefix_sensor_alpha_bank1"
        k2 = "watch:long_shared_prefix_sensor_alpha_bank2"
        self.assertEqual(k1[:33], k2[:33])

        cat = DynamicSignalCatalog(
            catalog_id="collide.sample",
            ecu_families=("collide_test",),
            signals=(
                DynamicSignalDef(
                    channel=ChannelDef(key=k1, label="Bank 1", group="Fuel", unit="V", digits=2),
                    binding=DynamicBinding(kind="ram", address=0xFFFF8010, width=2),
                    codec=LinearCodec(factor=0.01, offset=0.0),
                ),
                DynamicSignalDef(
                    channel=ChannelDef(key=k2, label="Bank 2", group="Fuel", unit="V", digits=2),
                    binding=DynamicBinding(kind="ram", address=0xFFFF8014, width=2),
                    codec=LinearCodec(factor=0.01, offset=0.0),
                ),
            ),
        )
        prov = _MockCanWatchProvider()
        prov._catalog = cat

        host = _isolated_host()
        host.dynamic_watch.register(prov)
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            stop_ev = threading.Event()
            worker = threading.Thread(target=lambda: stop_ev.wait(5.0), daemon=True)
            worker.start()
            try:
                ctrl.worker = worker
                ctrl.control_requests = ControlMailbox(capacity=64)
                ctrl.source_state = "connected"
                ctrl.control_active = True
                ctrl.pcan_listen_only = False

                ctrl.watch_manager.apply(prov.provider_id, cat.signals)
                mlg_path = Path(td) / "watch_run.mlg"
                self.assertTrue(ctrl.start_recording(mlg_path, force=True))
                ctrl.model.values[k1] = 1.23
                ctrl.model.raw[k1] = 1.23
                ctrl.model.values[k2] = 4.56
                ctrl.model.raw[k2] = 4.56
                ctrl.record_snapshot(None, ctrl.clock.monotonic())
                ctrl.stop_recording()
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))

                self.assertTrue(dashboard_recording.channels_sidecar_path(mlg_path).is_file())
                loaded = dashboard_replay.load_mlg(mlg_path)
                self.assertIn(k1, loaded.columns)
                self.assertIn(k2, loaded.columns)

                # Persisted dynamic_watch_selections round-trip cleanly via Settings.
                s_obj = dashboard_settings.Settings(
                    dynamic_watch_selections={
                        "mock.can_watch": {"signal_keys": [k1, k2], "divider": 4}
                    }
                )
                doc = dashboard_settings.to_document(s_obj)
                norm = dashboard_settings.normalize(doc)
                self.assertEqual(
                    norm.dynamic_watch_selections,
                    {"mock.can_watch": {"signal_keys": [k1, k2], "divider": 4}},
                )
            finally:
                stop_ev.set()
                worker.join(timeout=1.0)
                ctrl.close(timeout=2.0)

    def test_review_regressions_inactive_apply_auto_caps_epoch_fence_purge_and_catalog_sig(
        self,
    ) -> None:
        host = _isolated_host()
        caps_seen: list[Mapping[str, Any] | None] = []
        apply_entered = threading.Event()
        release_apply = threading.Event()

        class _HookCanProvider(_MockCanWatchProvider):
            provider_id = "mock.hook_can"
            return_inactive = False
            block_apply = False

            def capabilities(
                self, ecu_identity: Mapping[str, Any] | None = None
            ) -> DynamicWatchCapabilities:
                caps_seen.append(ecu_identity)
                return super().capabilities()

            def apply(self, connection: object, plan: DynamicWatchPlan) -> DynamicWatchStatus:
                if self.return_inactive:
                    return DynamicWatchStatus(active=False, last_error="ecu refused watch")
                if self.block_apply:
                    apply_entered.set()
                    release_apply.wait(timeout=3.0)
                return super().apply(connection, plan)

        prov = _HookCanProvider()
        host.dynamic_watch.register(prov)
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.watch_manager.set_ecu_identity_resolver(
                lambda: {"rom_id": "AUTO77", "mcu": "SH7058"}
            )
            stop_ev = threading.Event()
            worker = threading.Thread(target=lambda: stop_ev.wait(5.0), daemon=True)
            worker.start()
            try:
                ctrl.worker = worker
                ctrl.control_requests = ControlMailbox(capacity=64)
                ctrl.source_state = "connected"
                ctrl.control_active = True
                ctrl.pcan_listen_only = False

                # 1. capabilities_for / preview_plan use auto-resolved identity when manual is None.
                cat = ctrl.watch_manager.catalog_for(prov.provider_id)
                assert cat is not None
                caps_seen.clear()
                ctrl.watch_manager.preview_plan(prov.provider_id, cat.signals[:1])
                self.assertEqual(caps_seen[-1], {"rom_id": "AUTO77", "mcu": "SH7058"})

                # 2. apply() rejects status.active == False without projecting active channels.
                prov.return_inactive = True
                with self.assertRaisesRegex(RuntimeError, "ecu refused watch"):
                    ctrl.watch_manager.apply(prov.provider_id, cat.signals[:1])
                self.assertEqual(ctrl.watch_manager.active_channel_specs(), ())
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                prov.return_inactive = False

                # 3. Disconnect during in-flight apply() does not block UI on _op_lock and
                # triggers epoch-fence rollback in apply().
                prov.block_apply = True
                apply_errors: list[Exception] = []

                def _bg_apply() -> None:
                    try:
                        ctrl.watch_manager.apply(
                            prov.provider_id, cat.signals[:1], sync_runtime=False
                        )
                    except Exception as exc:  # noqa: BLE001
                        apply_errors.append(exc)

                t = threading.Thread(target=_bg_apply, daemon=True)
                t.start()
                self.assertTrue(apply_entered.wait(timeout=2.0))
                t0 = time.monotonic()
                ctrl.emit_bus_lifecycle("disconnected")
                self.assertLess(time.monotonic() - t0, 0.5)
                release_apply.set()
                t.join(timeout=2.0)
                self.assertEqual(len(apply_errors), 1)
                self.assertIn("interrupted", str(apply_errors[0]))
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                self.assertEqual(ctrl.watch_manager.active_channel_specs(), ())
                prov.block_apply = False

                # 4. Deferred model purge on sync_runtime=False and no catalog rebuild on rev bump.
                ctrl.watch_manager.apply(prov.provider_id, cat.signals[:1], sync_runtime=True)
                prev_cat = ctrl.catalog
                prov.revision += 5
                ctrl.sync_workspace_runtime()
                self.assertIs(ctrl.catalog, prev_cat)

                ctrl.model.values["watch:engine_speed_ram"] = 1800.0
                ctrl.watch_manager.clear(notify_bus=False, sync_runtime=False)
                # Not mutated off-thread yet; drained on pump().
                self.assertIn("watch:engine_speed_ram", ctrl.model.values)
                ctrl.pump()
                self.assertNotIn("watch:engine_speed_ram", ctrl.model.values)
            finally:
                stop_ev.set()
                worker.join(timeout=1.0)
                ctrl.close(timeout=2.0)

    def test_review_regressions_aux_detach_mapping_sample_channel_defs_unload_and_clear_err(
        self,
    ) -> None:
        host = _isolated_host()
        clear_error_mode = [False]

        class _MappingProtoWatch(_MockProtoWatchProvider):
            provider_id = "mock.map_watch"

            def read_sample(self, connection: object) -> Mapping[str, Any]:
                del connection
                self.read_calls += 1
                return MappingProxyType({"watch:engine_speed_ram": 3100.0})

            def clear(self, connection: object) -> DynamicWatchStatus:
                if connection is not None and clear_error_mode[0]:
                    raise RuntimeError("bus clear nack")
                return super().clear(connection)

        class _CountingProtoSession(_MockProtoSession):
            def __init__(self, connection: TransportConnection) -> None:
                super().__init__(connection)
                self.channel_defs_calls = 0

            def channel_defs(self) -> tuple[ProtocolParameter, ...]:
                self.channel_defs_calls += 1
                return super().channel_defs()

        watch_prov = _MappingProtoWatch()

        class _WatchBuiltinPlugin:
            manifest = PluginManifest(
                plugin_id="mock.watch_plugin",
                name="Mock Watch Plugin",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=("dynamic_watch",),
            )

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_dynamic_watch(watch_prov)

        host.register_builtin(_WatchBuiltinPlugin())
        host.load_core(include_entry_points=False)

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            conn = _FakeConn(TransportConfig(interface="can", channel="aux0"))
            conn.open()
            sess = _CountingProtoSession(conn)
            try:
                aux_sid = ctrl.attach_protocol_session(
                    sess, poll_interval_s=0.02, owned_connection=conn
                )
                cat = ctrl.watch_manager.catalog_for(watch_prov.provider_id)
                assert cat is not None
                ctrl.watch_manager.apply(watch_prov.provider_id, cat.signals[:1])
                self.assertTrue(
                    _wait_until(
                        ctrl, lambda: ctrl.model.values.get("watch:engine_speed_ram") == 3100.0
                    )
                )
                # Repeated watch ticks must not re-call session.channel_defs().
                calls_after_first = sess.channel_defs_calls
                time.sleep(0.08)
                ctrl.pump()
                self.assertEqual(sess.channel_defs_calls, calls_after_first)

                # Mutating borrow notifies on_bus_disconnected() exactly once without deadlock.
                disc_before = watch_prov.disconnected_calls
                with ctrl.borrow_protocol_session(aux_sid, mutating=True):
                    pass
                self.assertEqual(watch_prov.disconnected_calls, disc_before + 1)
                self.assertFalse(ctrl.watch_manager.snapshot().active)

                # Re-apply, verify clear() preserves bus error in last_error.
                ctrl.watch_manager.apply(watch_prov.provider_id, cat.signals[:1])
                clear_error_mode[0] = True
                st = ctrl.watch_manager.clear(notify_bus=True, sync_runtime=True)
                self.assertIn("bus clear nack", st.last_error)
                clear_error_mode[0] = False

                # Re-apply, verify unload_plugin() detaches watch BEFORE rollback.
                ctrl.watch_manager.apply(watch_prov.provider_id, cat.signals[:1])
                self.assertIs(sess._dynamic_watch_provider, watch_prov)
                self.assertTrue(host.unload_plugin("mock.watch_plugin"))
                self.assertIsNone(sess._dynamic_watch_provider)
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                self.assertEqual(ctrl.watch_manager.active_channel_specs(), ())

                # Re-register directly and verify auxiliary session detach clears watch state.
                host.dynamic_watch.register(watch_prov)
                ctrl.watch_manager.apply(watch_prov.provider_id, cat.signals[:1])
                self.assertTrue(ctrl.watch_manager.snapshot().active)
                self.assertTrue(ctrl.detach_protocol_session(aux_sid))
                self.assertFalse(ctrl.watch_manager.snapshot().active)
                self.assertEqual(ctrl.watch_manager.active_channel_specs(), ())
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
