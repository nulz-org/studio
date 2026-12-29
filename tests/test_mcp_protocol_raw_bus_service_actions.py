"""Unit tests for issue #139: get_protocol_info, RawBusMonitor, and list_service_actions."""

from __future__ import annotations

import json
import math
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    TELEMETRY_DEF_SCHEMA,
    CanFrameDecoderRegistry,
    ServiceActionParamChoice,
    ServiceActionParamSpec,
    ServiceActionPrecondition,
    ServiceActionProvider,
    ServiceActionResult,
    ServiceActionSpec,
    TelemetryFrameDecoder,
    compute_wire_crc16,
    load_telemetry_def,
)

from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.model import FrameRecord, TelemetryModel
from nulz.plugins import create_plugin_host
from nulz.protocols.base import (
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
)
from nulz.raw_bus import (
    DEFAULT_DIAG_RING_CAPACITY,
    DEFAULT_RAW_BUS_CAPACITY,
    RawBusMonitor,
    is_diagnostic_can_id,
)
from nulz.transport.base import TransportConfig, TransportConnection

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


def _build_server(
    tmp_path: Path,
    *,
    include_dbc: bool = True,
) -> tuple[DashboardMcpServer, HeadlessWorkbenchBridge, DashboardController]:
    host = create_plugin_host(
        include_entry_points=False,
        plugin_dirs=(),
        include_dbc=include_dbc,
        include_flashers=False,
        include_subaru=False,
    )
    ctrl = DashboardController(
        settings_path=tmp_path / "settings.json",
        plugin_host=host,
    )
    bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "auth"),
        write_runtime_file=False,
        auto_register_plugin_servers=False,
    )
    return server, bridge, ctrl


def _call_mcp(
    server: DashboardMcpServer,
    name: str,
    args: dict[str, Any] | None = None,
    *,
    read_only: bool = False,
) -> tuple[bool, dict[str, Any] | str]:
    resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args or {}},
        },
        read_only=read_only,
    )
    assert isinstance(resp, dict)
    result = resp["result"]
    text = result["content"][0]["text"]
    if result["isError"]:
        return True, text
    # Verify strict JSON round-trip with allow_nan=False (matching HTTP handler).
    parsed = json.loads(text)
    json.dumps(parsed, allow_nan=False)
    return False, parsed


def _sample_wire_telemetry_decoder() -> tuple[TelemetryFrameDecoder, int]:
    raw_doc: dict[str, Any] = {
        "schema": TELEMETRY_DEF_SCHEMA,
        "id": "synth.stream",
        "display_name": "Synthetic CAN Stream v3",
        "transport": "can",
        "byte_order": "big",
        "base_can_id": "0x6F0",
        "wire_identity": {
            "algorithm": "crc16_ccitt_false",
            "protocol_version": 3,
            "frame_group": "ecu_stream",
            "version_key": "protocol_version",
            "crc_key": "schema_crc16",
        },
        "frames": [
            {
                "id": "data0",
                "group": "ecu_stream",
                "can_id_offset": 0,
                "dlc_exact": 8,
                "signals": [
                    {
                        "key": "engine_rpm",
                        "offset": 0,
                        "width": 2,
                        "byte_order": "big",
                        "codec": {"kind": "linear", "factor": 0.25, "offset": 0.0},
                        "channel": {"label": "RPM", "group": "Engine", "unit": "rpm"},
                    }
                ],
            },
            {
                "id": "identity",
                "group": "ecu_stream",
                "can_id_offset": 8,
                "dlc_exact": 8,
                "signals": [
                    {
                        "key": "protocol_version",
                        "offset": 0,
                        "width": 1,
                        "channel": {"label": "Protocol Version", "group": "Health"},
                    },
                    {
                        "key": "schema_crc16",
                        "offset": 2,
                        "width": 2,
                        "byte_order": "big",
                        "channel": {"label": "Schema CRC16", "group": "Health"},
                    },
                ],
            },
        ],
    }
    tdef = load_telemetry_def(raw_doc)
    crc = compute_wire_crc16(tdef)
    raw_doc["wire_identity"]["expected_crc16"] = crc
    locked = load_telemetry_def(raw_doc)
    return TelemetryFrameDecoder(locked, base_can_id=0x6F0), crc


class _StubConn(TransportConnection):
    def __init__(self) -> None:
        super().__init__(
            TransportConfig(
                provider_id="mock",
                interface="virtual",
                channel="vcan0",
                bitrate=500_000,
                listen_only=False,
            )
        )
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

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


class _StubPollingSession(ProtocolSession):
    protocol_id = "obd2"

    def __init__(self, conn: TransportConnection) -> None:
        super().__init__(conn)
        self._open = True

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id=self.protocol_id, timestamp=0.0, values={})


class _CustomProtocol(ProtocolProvider):
    protocol_id = "acme.diag"
    display_name = "Acme Diagnostics"
    capabilities = ProtocolCapabilities(read_dtc=True)

    def create_session(self, connection: TransportConnection, **options: Any) -> ProtocolSession:
        del options
        return _StubPollingSession(connection)


class _SampleServiceActionProvider(ServiceActionProvider):
    provider_id = "acme.service_actions"
    display_name = "Acme Service Actions"

    def __init__(self) -> None:
        self.predicate_calls = 0
        self.exec_calls: list[str] = []

        def _rpm_idle_check(values: Mapping[str, Any]) -> bool:
            self.predicate_calls += 1
            rpm = values.get("engine_rpm")
            return isinstance(rpm, (int, float)) and 500.0 <= float(rpm) <= 1000.0

        self._specs: tuple[ServiceActionSpec, ...] = (
            ServiceActionSpec(
                action_id="acme.fan_override",
                name="Cooling Fan Override",
                category="active_test",
                target_id="acme.ecm",
                description="Force cooling fan PWM duty cycle.",
                group="Cooling",
                mutex_group="cooling",
                parameters=(
                    ServiceActionParamSpec(
                        name="duty",
                        label="Fan Duty",
                        kind="int",
                        default=50,
                        min_value=0,
                        max_value=100,
                        step=5,
                        unit="%",
                        description="Target fan duty percentage.",
                    ),
                    ServiceActionParamSpec(
                        name="stage",
                        label="Stage",
                        kind="enum",
                        default="high",
                        choices=(
                            ServiceActionParamChoice("low", "Low", "Low speed relay"),
                            ServiceActionParamChoice("high", "High", "High speed relay"),
                        ),
                    ),
                ),
                preconditions=(
                    ServiceActionPrecondition(
                        precondition_id="ect_warm",
                        label="Coolant Temp >= 60 C",
                        channel_key="coolant_temp_c",
                        min_value=60.0,
                        blocking=True,
                    ),
                    ServiceActionPrecondition(
                        precondition_id="rpm_idle",
                        label="Engine at idle",
                        description="RPM must be between 500 and 1000",
                        predicate=_rpm_idle_check,
                        blocking=True,
                    ),
                ),
                safety_warning="Keep hands clear of cooling fans.",
                requires_confirmation=True,
                requires_keepalive=True,
                keepalive_interval_s=1.0,
                supports_update=True,
                supports_poll=True,
                poll_interval_s=0.25,
                timeout_s=4.0,
                order=10,
            ),
            ServiceActionSpec(
                action_id="acme.idle_relearn",
                name="Idle Air Volume Learn",
                category="work_support",
                target_id="acme.ecm",
                description="Store learned idle throttle position to NVM.",
                group="Idle",
                exclusive_target=True,
                commits_nvm=True,
                requires_confirmation=True,
                safety_warning="Writes adaptation values to ECU NVM.",
                parameters=(
                    ServiceActionParamSpec(
                        name="seed_mask",
                        label="Seed Mask",
                        kind="bytes",
                        default=b"\x01\xab",
                        min_length=2,
                        max_length=4,
                    ),
                ),
                preconditions=(
                    ServiceActionPrecondition(
                        precondition_id="park_brake",
                        label="Parking brake engaged",
                        description="Verify vehicle is stationary with parking brake set.",
                    ),
                ),
                order=20,
            ),
            ServiceActionSpec(
                action_id="acme.abs_bleed",
                name="ABS Hydraulic Bleed Routine",
                category="routine",
                target_id="acme.abs",
                description="Cycle ABS pump and solenoids.",
                group="Brakes",
                parameters=(
                    ServiceActionParamSpec(
                        name="corner",
                        label="Corner",
                        kind="string",
                        default="FL",
                        min_length=2,
                        max_length=2,
                    ),
                    ServiceActionParamSpec(
                        name="dry_run",
                        label="Dry Run",
                        kind="bool",
                        default=False,
                        required=False,
                    ),
                ),
                order=30,
            ),
        )

    def actions(self) -> Sequence[ServiceActionSpec]:
        return self._specs

    def start_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        confirmed: bool = False,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, params, confirmed, timeout_s
        self.exec_calls.append(f"start:{action_id}")
        raise AssertionError("MCP must never execute service actions")

    def stop_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, timeout_s
        self.exec_calls.append(f"stop:{action_id}")
        raise AssertionError("MCP must never stop service actions")


def test_get_protocol_info_registered_protocols_clean_strings(tmp_path: Path) -> None:
    server, _bridge, ctrl = _build_server(tmp_path)
    try:
        ctrl.protocol_registry.register(_CustomProtocol())
        is_err, info = _call_mcp(server, "get_protocol_info", read_only=True)
        assert is_err is False
        assert isinstance(info, dict)
        protos = info["registered_protocols"]
        assert "obd2" in protos
        assert "uds" in protos
        assert "dbc-can" in protos
        assert "acme.diag" in protos
        assert all("<" not in pid and "object at 0x" not in pid for pid in protos)

        # Fallback resolution when a mock provider lacks protocol_id/provider_id/id
        # or registry only implements describe_providers().
        from nulz.mcp._protocol_state import resolve_registered_protocols

        class _UnnamedProvider:
            pass

        class _MockProvidersReg:
            def providers(self) -> tuple[object, ...]:
                return (_UnnamedProvider(), "plain_id")

        class _MockDescribeReg:
            def describe_providers(self) -> list[dict[str, str]]:
                return [{"protocol_id": "obd2"}, {"provider_id": "legacy_id"}]

        class _MockCtrl:
            def __init__(self, reg: object) -> None:
                self.protocol_registry = reg

        resolved = resolve_registered_protocols(_MockCtrl(_MockProvidersReg()))
        assert resolved == ["_UnnamedProvider", "plain_id"]
        assert all("object at 0x" not in item for item in resolved)
        assert resolve_registered_protocols(_MockCtrl(_MockDescribeReg())) == ["obd2", "legacy_id"]
    finally:
        ctrl.close()


def test_get_protocol_info_passive_can_decoder_lifecycle_and_polling_coexistence(
    tmp_path: Path,
) -> None:
    server, _bridge, ctrl = _build_server(tmp_path)
    try:
        # 1. Neutral workbench: no passive decoders registered.
        is_err, neutral = _call_mcp(server, "get_protocol_info", read_only=True)
        assert is_err is False and isinstance(neutral, dict)
        assert neutral["neutral_model"] is True
        assert neutral["schema_verified"] is False
        assert neutral["protocol_version"] is None
        assert neutral["schema_crc16"] is None
        assert neutral["can_id"] is None
        assert neutral["can_id_hex"] is None
        assert neutral["active_protocol_sessions"] == []
        assert neutral["active_can_decoders"] == []
        assert neutral["passive_can_decoders"] == []

        # 2. Register passive TelemetryFrameDecoder (idle, 0 frames received).
        decoder, crc = _sample_wire_telemetry_decoder()
        ctrl.plugin_host.can_decoders.register(decoder)
        is_err, idle_info = _call_mcp(server, "get_protocol_info", read_only=True)
        assert is_err is False and isinstance(idle_info, dict)
        assert idle_info["neutral_model"] is True
        assert idle_info["schema_verified"] is False
        assert idle_info["can_id"] is None
        assert idle_info["protocol_version"] is None
        assert idle_info["active_can_decoders"] == []
        assert len(idle_info["passive_can_decoders"]) == 1
        idle_dec = idle_info["passive_can_decoders"][0]
        assert idle_dec["decoder_id"] == "synth.stream"
        assert idle_dec["active"] is False
        assert idle_dec["decoded_frames"] == 0
        assert idle_dec["can_id"] == 0x6F0
        assert idle_dec["expected_identity"] == [3, crc]

        # 3. Ingest a data frame (0x6F0) before identity frame: decoder becomes active.
        assert ctrl.model.ingest_frame(
            FrameRecord(
                arbitration_id=0x6F0,
                data=(3200).to_bytes(2, "big") + bytes(6),
                timestamp=1.0,
                received_monotonic=10.0,
            ),
            now=10.0,
        )
        is_err, pre_id = _call_mcp(server, "get_protocol_info", read_only=True)
        assert is_err is False and isinstance(pre_id, dict)
        assert pre_id["neutral_model"] is False
        assert pre_id["schema_verified"] is False
        assert pre_id["protocol_version"] == 3
        assert pre_id["schema_crc16"] == f"0x{crc:04X}"
        assert pre_id["can_id"] == 0x6F0
        assert pre_id["can_id_hex"] == "0x6F0"
        assert pre_id["expected_identity"] == [3, crc]
        assert pre_id["received_identity"] is None
        assert pre_id["active_can_decoders"] == ["synth.stream"]
        assert pre_id["passive_can_decoders"][0]["active"] is True
        assert pre_id["passive_can_decoders"][0]["decoded_frames"] == 1

        # 4. Ingest matching identity frame (0x6F8): schema becomes verified.
        id_payload = bytes([3, 0, (crc >> 8) & 0xFF, crc & 0xFF, 0, 0, 0, 0])
        assert ctrl.model.ingest_frame(
            FrameRecord(
                arbitration_id=0x6F8,
                data=id_payload,
                timestamp=1.1,
                received_monotonic=10.1,
            ),
            now=10.1,
        )
        is_err, verified = _call_mcp(server, "get_protocol_info", read_only=True)
        assert is_err is False and isinstance(verified, dict)
        assert verified["neutral_model"] is False
        assert verified["schema_verified"] is True
        assert verified["protocol_version"] == 3
        assert verified["schema_crc16"] == f"0x{crc:04X}"
        assert verified["can_id"] == 0x6F0
        assert verified["can_id_hex"] == "0x6F0"
        assert verified["expected_identity"] == [3, crc]
        assert verified["received_identity"] == [3, crc]
        assert verified["active_can_decoders"] == ["synth.stream"]
        assert verified["passive_can_decoders"][0]["decoded_frames"] == 2
        assert verified["passive_can_decoders"][0]["schema_verified"] is True

        # Consistency across get_dashboard_state, get_live_snapshot, and server.health_payload.
        _, state = _call_mcp(server, "get_dashboard_state", {"section": "summary"}, read_only=True)
        assert isinstance(state, dict)
        assert state["connection"]["can_id"] == 0x6F0
        assert state["connection"]["protocol_version"] == 3
        assert state["connection"]["schema_crc16"] == f"0x{crc:04X}"
        assert state["connection"]["active_can_decoders"] == ["synth.stream"]
        assert state["health"]["neutral_model"] is False
        assert state["health"]["schema_verified"] is True
        assert state["health"]["received_identity"] == [3, crc]
        assert state["health"]["active_can_decoders"] == ["synth.stream"]

        _, snap = _call_mcp(
            server, "get_live_snapshot", {"channels": ["engine_rpm"]}, read_only=True
        )
        assert isinstance(snap, dict)
        assert snap["schema_verified"] is True

        health = server.health_payload(authenticated=True)["dashboard"]
        assert health["neutral_model"] is False
        assert health["protocol_version"] == 3
        assert health["schema_crc16"] == f"0x{crc:04X}"
        assert health["active_can_decoders"] == ["synth.stream"]

        # 5. Coexistence with an active diagnostic polling session keeps both distinct.
        conn = _StubConn()
        sess = _StubPollingSession(conn)
        sid = ctrl.attach_protocol_session(sess, session_id="obd2_poll", start_thread=False)
        try:
            assert ctrl.active_protocol_sessions() == (sid,)
            _, both = _call_mcp(server, "get_protocol_info", read_only=True)
            assert isinstance(both, dict)
            assert both["active_protocol_sessions"] == [sid]
            assert both["active_can_decoders"] == ["synth.stream"]
        finally:
            ctrl.detach_protocol_session(sid)

        # 6. Mismatched wire identity frame reports schema_verified=False with received_identity.
        bad_crc = crc ^ 0x00FF
        bad_payload = bytes([3, 0, (bad_crc >> 8) & 0xFF, bad_crc & 0xFF, 0, 0, 0, 0])
        ctrl.model.ingest_frame(
            FrameRecord(
                arbitration_id=0x6F8,
                data=bad_payload,
                timestamp=1.2,
                received_monotonic=10.2,
            ),
            now=10.2,
        )
        _, mismatch = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(mismatch, dict)
        assert mismatch["schema_verified"] is False
        assert mismatch["expected_identity"] == [3, crc]
        assert mismatch["received_identity"] == [3, bad_crc]

        # 7. new_model() resets passive decoder activity and schema state cleanly.
        ctrl.new_model()
        _, after_reset = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(after_reset, dict)
        assert after_reset["neutral_model"] is True
        assert after_reset["schema_verified"] is False
        assert after_reset["active_can_decoders"] == []
        assert after_reset["passive_can_decoders"][0]["decoded_frames"] == 0
    finally:
        ctrl.close()


def test_get_protocol_info_can_protocol_tap_and_absolute_id_decoder(tmp_path: Path) -> None:
    server, _bridge, ctrl = _build_server(tmp_path)
    try:
        # 1. Pure absolute-ID TelemetryDef with unlocked wire_identity still has can_id=None.
        abs_doc = {
            "schema": TELEMETRY_DEF_SCHEMA,
            "id": "synth.abs_can",
            "display_name": "Absolute CAN Decoder",
            "transport": "can",
            "wire_identity": {
                "algorithm": "crc16_ccitt_false",
                "protocol_version": 2,
                "frame_group": "abs_stream",
                "version_key": "protocol_version",
                "crc_key": "schema_crc16",
            },
            "frames": [
                {
                    "id": "engine",
                    "group": "abs_stream",
                    "can_id": "0x180",
                    "signals": [
                        {
                            "key": "engine_rpm",
                            "offset": 0,
                            "width": 2,
                            "channel": {"label": "RPM", "group": "Engine"},
                        }
                    ],
                }
            ],
        }
        abs_dec = TelemetryFrameDecoder(load_telemetry_def(abs_doc))
        ctrl.plugin_host.can_decoders.register(abs_dec)
        ctrl.model.ingest_frame(
            FrameRecord(
                arbitration_id=0x180,
                data=(2000).to_bytes(2, "big") + bytes(6),
                timestamp=1.0,
                received_monotonic=5.0,
            ),
            now=5.0,
        )
        _, abs_info = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(abs_info, dict)
        assert abs_info["neutral_model"] is False
        assert abs_info["active_can_decoders"] == ["synth.abs_can"]
        assert abs_info["can_id"] is None
        assert abs_info["can_id_hex"] is None

        # 2. Passive CAN protocol tap (like dbc_can) surfaced with kind='can_tap'.
        ctrl.plugin_host.can_decoders.unregister("synth.abs_can")
        ctrl.new_model()

        param = ProtocolParameter(key="dbc:chassis.speed", param_id="0x200:Speed", label="Speed")

        def _tap_decode(frame: FrameRecord, now: float) -> ProtocolSample | None:
            if frame.arbitration_id != 0x200:
                return None
            return ProtocolSample(
                protocol_id="dbc-can",
                timestamp=now,
                values={"dbc:chassis.speed": float(frame.data[0])},
            )

        ctrl.register_can_protocol_tap("dbc_can", _tap_decode, (param,))
        _, tap_idle = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(tap_idle, dict)
        assert tap_idle["active_can_decoders"] == []
        assert any(
            d["decoder_id"] == "dbc_can" and d["kind"] == "can_tap" and d["active"] is False
            for d in tap_idle["passive_can_decoders"]
        )

        port = ctrl.start_manual_live_source(demo=False)
        port.post(
            FrameRecord(
                arbitration_id=0x200,
                data=b"\x3c\x00\x00\x00",
                timestamp=2.0,
                received_monotonic=2.0,
            )
        )
        ctrl.pump(now=2.0)

        _, tap_active = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(tap_active, dict)
        assert tap_active["neutral_model"] is False
        assert "dbc_can" in tap_active["active_can_decoders"]
        tap_row = next(
            d for d in tap_active["passive_can_decoders"] if d["decoder_id"] == "dbc_can"
        )
        assert tap_row["active"] is True
        assert tap_row["decoded_frames"] == 1

        # Re-registering the same tap (e.g. loading a new DBC) resets tap counters.
        ctrl.register_can_protocol_tap("dbc_can", _tap_decode, (param,))
        _, tap_rereg = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(tap_rereg, dict)
        assert tap_rereg["active_can_decoders"] == []
        tap_row_rereg = next(
            d for d in tap_rereg["passive_can_decoders"] if d["decoder_id"] == "dbc_can"
        )
        assert tap_row_rereg["active"] is False
        assert tap_row_rereg["decoded_frames"] == 0
        assert tap_row_rereg["last_seen_age_s"] is None

        ctrl.unregister_can_protocol_tap("dbc_can")
        _, tap_gone = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(tap_gone, dict)
        assert all(d["decoder_id"] != "dbc_can" for d in tap_gone["passive_can_decoders"])
    finally:
        ctrl.close()


def test_passive_decoder_isolation_subregistry_and_primary_selection(tmp_path: Path) -> None:
    server, _bridge, ctrl = _build_server(tmp_path)
    try:
        decoder, crc = _sample_wire_telemetry_decoder()
        ctrl.plugin_host.can_decoders.register(decoder)

        # 1. Background model decoding on shared TelemetryFrameDecoder must not leak into
        # live_model when live_model has decoded_frames == 0.
        bg_model = TelemetryModel(can_decoders=ctrl.plugin_host.can_decoders)
        id_payload = bytes([3, 0, (crc >> 8) & 0xFF, crc & 0xFF, 0, 0, 0, 0])
        assert bg_model.ingest_frame(
            FrameRecord(arbitration_id=0x6F8, data=id_payload, timestamp=1.0),
            now=1.0,
        )
        assert decoder.schema_verified is True
        assert ctrl.model.decoder_frame_count("synth.stream") == 0

        _, live_info = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(live_info, dict)
        assert live_info["neutral_model"] is True
        assert live_info["schema_verified"] is False
        assert live_info["received_identity"] is None
        assert live_info["active_can_decoders"] == []
        assert live_info["passive_can_decoders"][0]["active"] is False
        assert live_info["passive_can_decoders"][0]["schema_verified"] is False
        assert live_info["passive_can_decoders"][0]["received_identity"] is None

        # 2. Once live_model verifies identity, background mismatch on shared decoder does not
        # overwrite live_model's captured snapshot, and clone() preserves the snapshot.
        assert ctrl.model.ingest_frame(
            FrameRecord(arbitration_id=0x6F8, data=id_payload, timestamp=2.0),
            now=2.0,
        )
        bad_crc = crc ^ 0x00FF
        bad_payload = bytes([3, 0, (bad_crc >> 8) & 0xFF, bad_crc & 0xFF, 0, 0, 0, 0])
        assert bg_model.ingest_frame(
            FrameRecord(arbitration_id=0x6F8, data=bad_payload, timestamp=2.1),
            now=2.1,
        )
        assert decoder.schema_verified is False
        _, isolated = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(isolated, dict)
        assert isolated["schema_verified"] is True
        assert isolated["received_identity"] == [3, crc]
        cloned = ctrl.model.clone()
        assert cloned.decoder_identity_snapshot("synth.stream") == (True, [3, crc])

        # 3. CanFrameDecoderRegistry subclass dispatches and tracks decoder hits uniformly.
        class _SubRegistry(CanFrameDecoderRegistry):
            pass

        sub_reg = _SubRegistry()
        sub_dec, _sub_crc = _sample_wire_telemetry_decoder()
        sub_reg.register(sub_dec)
        sub_model = TelemetryModel(can_decoders=sub_reg)
        assert sub_model.ingest_frame(
            FrameRecord(
                arbitration_id=0x6F0,
                data=(1600).to_bytes(2, "big") + bytes(6),
                timestamp=3.0,
            ),
            now=3.0,
        )
        assert sub_model.decoder_frame_count("synth.stream") == 1

        # 4. Primary selection prefers an active decoder with received_identity (even mismatch)
        # over an earlier active decoder that only has expected_identity.
        ctrl.plugin_host.can_decoders.unregister("synth.stream")
        ctrl.new_model()

        class _StubPassiveDecoder:
            def __init__(
                self,
                decoder_id: str,
                can_id: int,
                *,
                expected: tuple[int, int],
                reported: tuple[int, int] | None,
            ) -> None:
                self.decoder_id = decoder_id
                self.display_name = decoder_id
                self.can_id = can_id
                self.expected_identity = expected
                self.reported_identity = reported
                self.schema_verified = False

            def can_handle_frame(self, cid: int, *, is_extended_id: bool = False) -> bool:
                return (not is_extended_id) and cid == self.can_id

            def decode_frame(
                self,
                cid: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, Any] | None:
                del data, timestamp
                if not self.can_handle_frame(cid, is_extended_id=is_extended_id):
                    return None
                return {"engine_rpm": 1200.0}

        ctrl.plugin_host.can_decoders.register(
            _StubPassiveDecoder("dec.first", 0x6A0, expected=(1, 0x1111), reported=None)
        )
        ctrl.plugin_host.can_decoders.register(
            _StubPassiveDecoder("dec.second", 0x6B0, expected=(2, 0x2222), reported=(2, 0xDEAD))
        )
        ctrl.model.ingest_frame(FrameRecord(arbitration_id=0x6A0, data=bytes(8), timestamp=1.0))
        ctrl.model.ingest_frame(FrameRecord(arbitration_id=0x6B0, data=bytes(8), timestamp=1.1))

        _, multi = _call_mcp(server, "get_protocol_info", read_only=True)
        assert isinstance(multi, dict)
        assert multi["active_can_decoders"] == ["dec.first", "dec.second"]
        assert multi["schema_verified"] is False
        assert multi["expected_identity"] == [2, 0x2222]
        assert multi["received_identity"] == [2, 0xDEAD]
        assert multi["can_id"] == 0x6B0
    finally:
        ctrl.close()


def test_raw_bus_monitor_default_capacity_and_diagnostic_retention_ring(tmp_path: Path) -> None:
    assert DEFAULT_RAW_BUS_CAPACITY == 65536
    assert DEFAULT_DIAG_RING_CAPACITY >= 4096
    assert is_diagnostic_can_id(0x700) is True
    assert is_diagnostic_can_id(0x7E0) is True
    assert is_diagnostic_can_id(0x7E8) is True
    assert is_diagnostic_can_id(0x7FF) is True
    assert is_diagnostic_can_id(0x6FF) is False
    assert is_diagnostic_can_id(0x180) is False
    assert is_diagnostic_can_id(0x7E8, is_extended_id=True) is False
    assert is_diagnostic_can_id(0x18DA10F1, is_extended_id=True) is True
    assert is_diagnostic_can_id(0x18DB33F1, is_extended_id=True) is True
    assert is_diagnostic_can_id(0x18FEF100, is_extended_id=True) is False

    default_mon = RawBusMonitor()
    assert default_mon.capacity == 65536
    assert default_mon.diag_capacity == DEFAULT_DIAG_RING_CAPACITY

    # Verify default ring holds >10 seconds of 500 kbps bus traffic (~2500 fps = 25,000 frames)
    # without dropping a single frame.
    for idx in range(15_000):
        default_mon.record_raw(
            arbitration_id=0x180 + (idx % 16),
            data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
            timestamp=idx * 0.0004,
            received_monotonic=idx * 0.0004,
        )
    snap_default = default_mon.snapshot_frames(limit=10)
    assert snap_default["dropped_total"] == 0
    assert snap_default["buffered_frames"] == 15_000

    # Dedicated diagnostic retention ring survives heavy broadcast wrap-around (5x main capacity).
    mon = RawBusMonitor(capacity=128, diag_capacity=64)
    seq_before = mon.latest_seq()
    tx_entry = mon.record_raw(
        arbitration_id=0x7E0,
        data=b"\x02\x22\xf1\x90\x00\x00\x00\x00",
        timestamp=1.0,
        received_monotonic=1.0,
        direction="tx",
    )
    rx_entry = mon.record_raw(
        arbitration_id=0x7E8,
        data=b"\x04\x62\xf1\x90\x41\x00\x00\x00",
        timestamp=1.01,
        received_monotonic=1.01,
        direction="rx",
    )
    ext_rx = mon.record_raw(
        arbitration_id=0x18DAF110,
        data=b"\x03\x62\x12\x34",
        timestamp=1.02,
        received_monotonic=1.02,
        is_extended_id=True,
        direction="rx",
    )
    # Error frame with arbitration_id 0x7E8 must NOT be stored in diagnostic ring.
    mon.record_raw(
        arbitration_id=0x7E8,
        data=b"\xff",
        timestamp=1.03,
        received_monotonic=1.03,
        is_error_frame=True,
    )

    # Flood 700 broadcast frames (>5x capacity) so tx_entry/rx_entry/ext_rx are evicted from main.
    for idx in range(700):
        mon.record_raw(
            arbitration_id=0x180 + (idx % 8),
            data=bytes([idx & 0xFF, 0, 0, 0, 0, 0, 0, 0]),
            timestamp=2.0 + idx * 0.001,
            received_monotonic=2.0 + idx * 0.001,
        )

    # Record one fresh diagnostic reply inside the main ring too -> verify zero duplicates.
    rx_recent = mon.record_raw(
        arbitration_id=0x7E8,
        data=b"\x04\x62\xf1\x91\x42\x00\x00\x00",
        timestamp=3.0,
        received_monotonic=3.0,
        direction="rx",
    )

    snap_diag = mon.snapshot_frames(can_ids=[0x7E0, 0x7E8])
    assert snap_diag["oldest_seq"] > rx_entry.seq
    assert snap_diag["diag_buffered_frames"] == 4
    assert snap_diag["diag_oldest_seq"] == tx_entry.seq
    seqs = [f["seq"] for f in snap_diag["frames"]]
    assert seqs == [tx_entry.seq, rx_entry.seq, rx_recent.seq]
    assert len(seqs) == len(set(seqs))

    # since_seq before main wrap-around still recovers evicted diagnostic frames.
    snap_since = mon.snapshot_frames(can_ids=[0x7E0, 0x7E8], since_seq=seq_before)
    assert [f["seq"] for f in snap_since["frames"]] == [tx_entry.seq, rx_entry.seq, rx_recent.seq]

    # 29-bit ISO-TP diagnostic frame is also retained.
    snap_ext = mon.snapshot_frames(extended=True, can_ids=[0x18DAF110])
    assert [f["seq"] for f in snap_ext["frames"]] == [ext_rx.seq]

    # summarize() includes retained diagnostic frames across main wrap-around.
    summary = mon.summarize(can_ids=[0x7E0, 0x7E8])
    by_id = {row["can_id"]: row for row in summary["ids"]}
    assert by_id[0x7E0]["count"] == 1
    assert by_id[0x7E8]["count"] == 2

    # wait_frames() and wait_for_frames() recover evicted diagnostic frames when since_seq is old.
    waited = mon.wait_frames(can_ids=[0x7E8], since_seq=seq_before, timeout_s=0.2)
    assert waited["timed_out"] is False
    assert [f["seq"] for f in waited["frames"]] == [rx_entry.seq, rx_recent.seq]

    rows, last_seq = mon.wait_for_frames(since_seq=seq_before, can_ids=[0x7E8], timeout_s=0.2)
    assert [f.seq for f in rows] == [rx_entry.seq, rx_recent.seq]
    assert last_seq == rx_recent.seq

    # wait_frames() wakes promptly when a background thread records a matching frame.
    live_since = mon.latest_seq()

    def _emit_live_reply() -> None:
        time.sleep(0.03)
        mon.record_raw(arbitration_id=0x7E8, data=b"\x02\x50\x03", timestamp=4.0)

    t0 = time.monotonic()
    thread = threading.Thread(target=_emit_live_reply, daemon=True)
    thread.start()
    woke = mon.wait_frames(can_ids=[0x7E8], since_seq=live_since, timeout_s=4.0)
    elapsed = time.monotonic() - t0
    thread.join(timeout=1.0)
    assert woke["timed_out"] is False
    assert woke["matched_count"] == 1
    assert elapsed < 1.5

    # When diag_capacity < capacity and diag ring overflows while frames remain in main ring,
    # snapshot_frames preserves every frame still in main ring without duplicates and reports drops.
    mon_small_diag = RawBusMonitor(capacity=32, diag_capacity=4)
    for i in range(10):
        mon_small_diag.record_raw(arbitration_id=0x7E8, data=bytes([i]), timestamp=float(i))
    all_10 = mon_small_diag.snapshot_frames(can_ids=[0x7E8])
    assert [f["seq"] for f in all_10["frames"]] == list(range(1, 11))
    assert all_10["diag_dropped_total"] == 6

    # clear() empties both rings and resets drop counters.
    mon.clear()
    cleared = mon.snapshot_frames(can_ids=[0x7E0, 0x7E8])
    assert cleared["matched_count"] == 0
    assert cleared["diag_buffered_frames"] == 0
    assert cleared["diag_oldest_seq"] is None
    assert cleared["diag_dropped_total"] == 0

    # End-to-end monitor_can_bus via MCP preserves diagnostic responses after broadcast flood.
    server, _bridge, ctrl = _build_server(tmp_path)
    try:
        ctrl.raw_bus_monitor = RawBusMonitor(capacity=64, diag_capacity=32)
        ctrl.raw_bus_monitor.record_raw(
            arbitration_id=0x7E8,
            data=b"\x03\x7f\x22\x31",
            timestamp=1.0,
            received_monotonic=1.0,
        )
        for idx in range(300):
            ctrl.raw_bus_monitor.record_raw(
                arbitration_id=0x280,
                data=bytes([idx & 0xFF, 0, 0, 0]),
                timestamp=2.0 + idx * 0.001,
                received_monotonic=2.0 + idx * 0.001,
            )
        is_err, can_res = _call_mcp(
            server,
            "monitor_can_bus",
            {"mode": "frames", "can_ids": ["0x7E8"]},
            read_only=True,
        )
        assert is_err is False and isinstance(can_res, dict)
        assert can_res["matched_count"] == 1
        assert can_res["frames"][0]["data_hex"] == "03 7F 22 31"
    finally:
        ctrl.close()


def test_list_service_actions_read_only_metadata_filters_and_preconditions(tmp_path: Path) -> None:
    server, bridge, ctrl = _build_server(tmp_path)
    try:
        # 1. Tool is exposed in read_only=True tools/list and no execute tool exists.
        listed_resp = server.protocol.handle_payload(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            read_only=True,
        )
        assert isinstance(listed_resp, dict)
        ro_tools = {t["name"] for t in listed_resp["result"]["tools"]}
        assert "list_service_actions" in ro_tools

        all_tools_resp = server.protocol.handle_payload(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            read_only=False,
        )
        assert isinstance(all_tools_resp, dict)
        all_tools = {t["name"] for t in all_tools_resp["result"]["tools"]}
        assert "list_service_actions" in all_tools
        assert not any(
            t.startswith(("run_service_action", "start_service_action", "execute_service_action"))
            for t in all_tools
        )

        # 2. Empty registry returns clean structure.
        is_err, empty = _call_mcp(server, "list_service_actions", read_only=True)
        assert is_err is False and isinstance(empty, dict)
        assert empty["count"] == 0
        assert empty["execution_supported"] is False
        assert empty["service_action_active"] is False
        assert empty["providers"] == []
        assert empty["actions"] == []

        # 3. Register ServiceActionProvider and verify complete metadata serialization.
        provider = _SampleServiceActionProvider()
        ctrl.plugin_host.service_actions.register(provider, replace=True)

        is_err, full = _call_mcp(server, "list_service_actions", read_only=True)
        assert is_err is False and isinstance(full, dict)
        assert full["count"] == 3
        assert full["execution_supported"] is False
        assert full["target_ids"] == ["acme.abs", "acme.ecm"]
        assert full["categories"] == ["active_test", "routine", "work_support"]
        assert full["providers"] == [
            {"provider_id": "acme.service_actions", "display_name": "Acme Service Actions"}
        ]
        # Default include_precondition_status=False must NOT invoke predicates.
        assert provider.predicate_calls == 0

        by_id = {a["action_id"]: a for a in full["actions"]}
        fan = by_id["acme.fan_override"]
        assert fan["category"] == "active_test"
        assert fan["target_id"] == "acme.ecm"
        assert fan["safety"]["requires_confirmation"] is True
        assert fan["safety"]["requires_keepalive"] is True
        assert fan["safety"]["keepalive_interval_s"] == pytest.approx(1.0)
        assert fan["safety"]["mutex_group"] == "cooling"
        assert fan["safety"]["safety_warning"] == "Keep hands clear of cooling fans."
        duty_param = fan["parameters"][0]
        assert duty_param["name"] == "duty"
        assert duty_param["kind"] == "int"
        assert duty_param["min_value"] == 0
        assert duty_param["max_value"] == 100
        assert duty_param["step"] == 5
        assert duty_param["unit"] == "%"
        stage_param = fan["parameters"][1]
        assert [c["value"] for c in stage_param["choices"]] == ["low", "high"]
        assert "status" not in fan["preconditions"][0]
        assert fan["preconditions"][1]["has_predicate"] is True

        # bytes default parameter serializes as uppercase hex string.
        relearn = by_id["acme.idle_relearn"]
        assert relearn["safety"]["commits_nvm"] is True
        assert relearn["safety"]["exclusive_target"] is True
        assert relearn["parameters"][0]["kind"] == "bytes"
        assert relearn["parameters"][0]["default"] == "01 AB"
        assert relearn["parameters"][0]["min_length"] == 2
        assert relearn["parameters"][0]["max_length"] == 4
        assert relearn["preconditions"][0]["manual"] is True

        # 4. Filters: target_id (case-insensitive), category, search.
        _, by_target = _call_mcp(
            server, "list_service_actions", {"target_id": "ACME.ABS"}, read_only=True
        )
        assert isinstance(by_target, dict)
        assert [a["action_id"] for a in by_target["actions"]] == ["acme.abs_bleed"]

        _, by_cat = _call_mcp(
            server, "list_service_actions", {"category": "work_support"}, read_only=True
        )
        assert isinstance(by_cat, dict)
        assert [a["action_id"] for a in by_cat["actions"]] == ["acme.idle_relearn"]

        _, by_search = _call_mcp(
            server, "list_service_actions", {"search": "hydraulic"}, read_only=True
        )
        assert isinstance(by_search, dict)
        assert [a["action_id"] for a in by_search["actions"]] == ["acme.abs_bleed"]

        # Invalid category fails validation cleanly.
        is_err, err_msg = _call_mcp(
            server, "list_service_actions", {"category": "invalid_cat"}, read_only=True
        )
        assert is_err is True and isinstance(err_msg, str)

        # 5. Passive precondition evaluation reflects live model without bus TX or execution.
        ctrl.model.set_value("coolant_temp_c", 85.0)
        ctrl.model.set_value("engine_rpm", 750.0)
        bridge.set_service_action_active(True)
        _, with_eval = _call_mcp(
            server,
            "list_service_actions",
            {"target_id": "acme.ecm", "include_precondition_status": True},
            read_only=True,
        )
        assert isinstance(with_eval, dict)
        assert with_eval["service_action_active"] is True
        assert provider.predicate_calls == 1
        fan_eval = next(a for a in with_eval["actions"] if a["action_id"] == "acme.fan_override")
        assert fan_eval["preconditions"][0]["status"]["passed"] is True
        assert fan_eval["preconditions"][0]["status"]["observed_value"] == pytest.approx(85.0)
        assert fan_eval["preconditions"][1]["status"]["passed"] is True

        # Failing precondition reports passed=False cleanly.
        ctrl.model.set_value("coolant_temp_c", 35.0)
        _, fail_eval = _call_mcp(
            server,
            "list_service_actions",
            {"target_id": "acme.ecm", "include_precondition_status": True},
            read_only=True,
        )
        assert isinstance(fail_eval, dict)
        fan_fail = next(a for a in fail_eval["actions"] if a["action_id"] == "acme.fan_override")
        assert fan_fail["preconditions"][0]["status"]["passed"] is False
        assert provider.exec_calls == []

        # 6. Non-finite timing floats in ServiceActionSpec serialize cleanly to null.
        class _NonFiniteTimingProvider(ServiceActionProvider):
            provider_id = "acme.nonfinite"
            display_name = "Non-Finite Timing"

            def actions(self) -> Sequence[ServiceActionSpec]:
                return (
                    ServiceActionSpec(
                        action_id="acme.nonfinite_test",
                        name="Non-Finite Timing Test",
                        category="routine",
                        target_id="acme.ecm",
                        keepalive_interval_s=math.inf,
                        poll_interval_s=math.nan,
                        timeout_s=math.inf,
                    ),
                )

            def start_action(
                self,
                session: ProtocolSession,
                action_id: str,
                params: Mapping[str, Any],
                *,
                confirmed: bool = False,
                timeout_s: float | None = None,
            ) -> ServiceActionResult:
                del session, action_id, params, confirmed, timeout_s
                raise AssertionError("MCP must never execute service actions")

            def stop_action(
                self,
                session: ProtocolSession,
                action_id: str,
                *,
                timeout_s: float | None = None,
            ) -> ServiceActionResult:
                del session, action_id, timeout_s
                raise AssertionError("MCP must never stop service actions")

        ctrl.plugin_host.service_actions.register(_NonFiniteTimingProvider(), replace=True)
        is_err, nf_res = _call_mcp(
            server,
            "list_service_actions",
            {"search": "nonfinite"},
            read_only=True,
        )
        assert is_err is False and isinstance(nf_res, dict)
        assert nf_res["count"] == 1
        nf_safety = nf_res["actions"][0]["safety"]
        assert nf_safety["keepalive_interval_s"] is None
        assert nf_safety["poll_interval_s"] is None
        assert nf_safety["timeout_s"] is None
    finally:
        ctrl.close()
