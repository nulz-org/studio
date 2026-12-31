"""Unit and mock-transport tests for protocol-agnostic and K-Line raw bus MCP tools (#171)."""

from __future__ import annotations

import json
import threading
from collections import deque
from typing import Any, Literal

from nulz.controller import DashboardController
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    HeadlessWorkbenchBridge,
)
from nulz.mcp.bus_arbiter import bind_mcp_session_context, can_tx_request_from_dict
from nulz.mcp.bus_sessions import get_bus_session_manager
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.protocols.kline import (
    decode_iso9141_frame,
    decode_iso14230_frame,
    decode_kline_keywords,
    detect_dangerous_kline_sids,
    encode_iso9141_frame,
    encode_iso14230_frame,
    extract_start_comm_keywords,
    kline_checksum,
)
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
)


class _MockMsgKlineConnection(TransportConnection):
    """Message-oriented K-Line connection mimicking SM2 / J2534 PassThru behavior."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        hardware_checksum: bool = True,
        fast_init_reply: bytes | None = b"\x83\xf1\x28\xc1\xef\x8f",
        five_baud_keywords: bytes = b"\xe9\x8f",
        fail_fast_init: bool = False,
    ) -> None:
        super().__init__(config)
        self._hardware_checksum = hardware_checksum and not bool(
            config.option("no_checksum", default=False)
        )
        self.fast_init_reply = fast_init_reply
        self.five_baud_keywords = five_baud_keywords
        self.fail_fast_init = fail_fast_init
        self.rx_messages: deque[bytes] = deque()
        self.tx_writes: list[bytes] = []
        self.fast_init_calls: list[bytes | None] = []
        self.five_baud_calls: list[int] = []
        self.baudrate_changes: list[int] = []
        self.timing_calls: list[dict[str, int | None]] = []
        self.flush_count = 0
        self.close_count = 0
        self.fail_next_write: str | None = None

    @property
    def has_hardware_checksum(self) -> bool:
        return self._hardware_checksum

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self.close_count += 1
        self._open = False

    def flush(self) -> None:
        self.flush_count += 1

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        if not self._open:
            raise TransportError("connection closed")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self.fail_next_write is not None:
            msg = self.fail_next_write
            self.fail_next_write = None
            raise TransportError(msg)
        raw = bytes(data)
        self.tx_writes.append(raw)
        return len(raw)

    def read_kline_message(self, timeout_s: float = 0.5) -> bytes | None:
        del timeout_s
        if not self._open:
            raise TransportError("connection closed")
        if self.rx_messages:
            return self.rx_messages.popleft()
        return None

    def set_baudrate(self, baudrate: int) -> None:
        self.baudrate_changes.append(int(baudrate))

    def set_kline_timings(
        self,
        *,
        p1_max: int | None = None,
        p3_min: int | None = None,
        p4_min: int | None = None,
        loopback: int | None = None,
    ) -> None:
        self.timing_calls.append(
            {"p1_max": p1_max, "p3_min": p3_min, "p4_min": p4_min, "loopback": loopback}
        )

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        if self.config.listen_only:
            raise TransportError("cannot run fast_init in listen-only mode")
        self.fast_init_calls.append(None if request is None else bytes(request))
        if self.fail_fast_init:
            raise TransportError("ECU did not respond to fast_init")
        return self.fast_init_reply

    def five_baud_init(self, address: int) -> bytes:
        if self.config.listen_only:
            raise TransportError("cannot run five_baud_init in listen-only mode")
        self.five_baud_calls.append(int(address) & 0xFF)
        return self.five_baud_keywords


class _MockStreamKlineConnection(TransportConnection):
    """Byte-stream K-Line connection mimicking SerialKlineConnection (fast_init -> None)."""

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        self.rx_stream = bytearray()
        self.tx_writes: list[bytes] = []
        self.fast_init_calls: list[bytes | None] = []
        self.five_baud_calls: list[int] = []
        self.close_count = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self.close_count += 1
        self._open = False

    def flush(self) -> None:
        pass

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        raw = bytes(data)
        self.tx_writes.append(raw)
        return len(raw)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        del timeout_s
        if not self.rx_stream:
            return b""
        take = min(int(size), len(self.rx_stream))
        out = bytes(self.rx_stream[:take])
        del self.rx_stream[:take]
        return out

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        if self.config.listen_only:
            raise TransportError("cannot run fast_init in listen-only mode")
        self.fast_init_calls.append(None if request is None else bytes(request))
        return None

    def five_baud_init(self, address: int) -> bytes:
        self.five_baud_calls.append(int(address) & 0xFF)
        return b"\x08\x08"


class _MockKlineProvider(TransportProvider):
    """Configurable mock TransportProvider exposing K-Line capabilities."""

    def __init__(
        self,
        provider_id: str,
        *,
        stream_mode: bool = False,
        hardware_checksum: bool = True,
        can_frames: bool = False,
        fail_fast_init: bool = False,
    ) -> None:
        self.provider_id = provider_id
        self.display_name = f"Mock {provider_id}"
        self.kind = "can" if can_frames else "kline"
        self.capabilities = TransportCapabilities(
            can_frames=can_frames,
            raw_tx=can_frames,
            listen_only=can_frames,
            kline_bytes=True,
        )
        self._stream_mode = stream_mode
        self._hardware_checksum = hardware_checksum
        self.fail_fast_init = fail_fast_init
        self.opened: list[_MockMsgKlineConnection | _MockStreamKlineConnection] = []
        self.next_stream_rx: bytes = b""
        self.next_msg_rx: list[bytes] = []

    def supported_interfaces(self) -> tuple[str, ...]:
        if self.capabilities.can_frames:
            return ("can", "iso9141", "iso14230")
        return ("kline", "iso9141", "kwp2000")

    def discover(self) -> list[DiscoveredDevice]:
        return [
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="iso14230",
                channel="0" if self.provider_id == "sm2" else "/dev/mock-kline0",
                label=f"Mock {self.provider_id}",
                protocol_hint="kline",
            )
        ]

    def open(self, config: TransportConfig) -> TransportConnection:
        if self._stream_mode:
            conn = _MockStreamKlineConnection(config)
            conn.rx_stream.extend(self.next_stream_rx)
            self.next_stream_rx = b""
        else:
            conn = _MockMsgKlineConnection(
                config,
                hardware_checksum=self._hardware_checksum,
                fail_fast_init=self.fail_fast_init,
            )
            for msg in self.next_msg_rx:
                conn.rx_messages.append(msg)
            self.next_msg_rx.clear()
        conn.open()
        self.opened.append(conn)
        return conn


def _make_server(
    tmp_path,
    *,
    providers: list[TransportProvider] | None = None,
    confirmer=None,
) -> tuple[DashboardMcpServer, HeadlessWorkbenchBridge, DashboardController]:
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    if providers is not None:
        for prov in providers:
            ctrl.transport_registry.register(prov)
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        can_tx_confirmer=confirmer,
        artifacts_dir=tmp_path / "artifacts",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "auth"),
        port=0,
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
    parsed = json.loads(text)
    json.dumps(parsed, allow_nan=False)
    return False, parsed


# -- 1. Protocol framing & sensitive-service unit tests ------------------------


def test_kline_iso14230_and_iso9141_framing_and_keywords():
    # ISO 14230 short header with software checksum
    wire = encode_iso14230_frame(b"\x21\x01", target=0x28, source=0xF1, include_checksum=True)
    assert wire == bytes([0x82, 0x28, 0xF1, 0x21, 0x01, kline_checksum(b"\x82\x28\xf1\x21\x01")])
    dec = decode_iso14230_frame(wire, hardware_checksum=False)
    assert dec.parse_error is None
    assert dec.checksum_ok is True
    assert dec.checksum_mode == "software"
    assert dec.target == 0x28
    assert dec.source == 0xF1
    assert dec.payload == b"\x21\x01"

    # Hardware-stripped checksum frame (SM2 style)
    hw_wire = encode_iso14230_frame(
        b"\xc1\xef\x8f", target=0xF1, source=0x28, include_checksum=False
    )
    dec_hw = decode_iso14230_frame(hw_wire, hardware_checksum=True)
    assert dec_hw.parse_error is None
    assert dec_hw.checksum_ok is True
    assert dec_hw.checksum_mode == "hardware"
    kw = extract_start_comm_keywords(dec_hw)
    assert kw == b"\xef\x8f"
    kw_info = decode_kline_keywords(kw)
    assert kw_info is not None
    assert kw_info.protocol_hint == "iso14230"
    assert kw_info.supports_length_in_format is True
    assert kw_info.supports_additional_length is True
    assert kw_info.supports_target_source_header is True

    # Missing checksum when hardware_checksum=False is flagged
    dec_missing = decode_iso14230_frame(hw_wire, hardware_checksum=False)
    assert dec_missing.checksum_ok is False
    assert dec_missing.parse_error is not None

    # Additional length byte (> 63 bytes auto, and explicit length_byte)
    long_payload = bytes(range(70))
    long_wire = encode_iso14230_frame(
        long_payload, target=0x10, source=0xF1, header_mode="auto", include_checksum=True
    )
    assert long_wire[0] == 0x80
    assert long_wire[3] == 70
    dec_long = decode_iso14230_frame(long_wire, hardware_checksum=False)
    assert dec_long.parse_error is None
    assert dec_long.length_byte == 70
    assert dec_long.payload == long_payload

    # Headerless (no_address) mode
    no_addr_wire = encode_iso14230_frame(b"\x3e", header_mode="no_address", include_checksum=True)
    assert no_addr_wire == bytes([0x01, 0x3E, 0x3F])
    dec_no_addr = decode_iso14230_frame(no_addr_wire, hardware_checksum=False)
    assert dec_no_addr.parse_error is None
    assert dec_no_addr.target is None
    assert dec_no_addr.payload == b"\x3e"

    # Bad checksum detection
    bad_wire = bytearray(wire)
    bad_wire[-1] ^= 0x01
    dec_bad = decode_iso14230_frame(bytes(bad_wire), hardware_checksum=False)
    assert dec_bad.checksum_ok is False
    assert dec_bad.parse_error is not None

    # ISO 9141 software vs hardware-stripped checksum
    iso9141_wire = encode_iso9141_frame(
        b"\x01\x0c", target=0x6A, source=0xF1, priority=0x68, include_checksum=True
    )
    dec9141 = decode_iso9141_frame(iso9141_wire, hardware_checksum=False)
    assert dec9141.parse_error is None
    assert dec9141.checksum_ok is True
    assert dec9141.payload == b"\x01\x0c"

    dec9141_hw = decode_iso9141_frame(
        b"\x48\x6b\x10\x41\x0c\x1a\xf8",
        hardware_checksum=True,
        rx_strips_checksum=True,
    )
    assert dec9141_hw.checksum_mode == "hardware"
    assert dec9141_hw.payload == b"\x41\x0c\x1a\xf8"

    iso9141_kw = decode_kline_keywords(b"\x08\x08")
    assert iso9141_kw is not None
    assert iso9141_kw.protocol_hint == "iso9141"


def test_detect_dangerous_kline_sids_blocks_framed_and_raw_bypass():
    # Safe read-only diagnostic probes
    assert detect_dangerous_kline_sids([(0x28, b"\x21\x01", False)]) == ()
    assert detect_dangerous_kline_sids([(0x28, b"\x1a\x80", False)]) == ()
    assert detect_dangerous_kline_sids([(0x28, b"\x10\x03", False)]) == ()

    # Framed sensitive services
    hits_framed = detect_dangerous_kline_sids(
        [
            (0x28, b"\x27\x01", False),
            (0x28, b"\x3b\x01\x00", False),
            (0x28, b"\x14\xff\x00", False),
            (0x28, b"\x10\x02", False),
        ]
    )
    sids = {sid for _tgt, sid, _name in hits_framed}
    assert sids == {0x27, 0x3B, 0x14, 0x10}

    # Raw ISO 14230 short & additional-length wire frames cannot bypass detection
    raw_sec = encode_iso14230_frame(b"\x27\x01", target=0x28, source=0xF1, include_checksum=True)
    raw_write = encode_iso14230_frame(
        b"\x3b\x02\xaa", target=0x10, source=0xF1, header_mode="length_byte", include_checksum=True
    )
    raw_obd_clear = encode_iso9141_frame(b"\x04", target=0x6A, source=0xF1, include_checksum=True)
    raw_hits = detect_dangerous_kline_sids(
        [
            (0, raw_sec, True),
            (0, raw_write, True),
            (0, raw_obd_clear, True),
        ]
    )
    assert {(tgt, sid) for tgt, sid, _name in raw_hits} == {
        (0x28, 0x27),
        (0x10, 0x3B),
        (0x6A, 0x04),
    }


# -- 2. Adapter discovery, K-Line fast_init & five_baud_init, and cleanup ------


def test_discover_bus_adapters_and_future_bus_type_validation(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True)
    ser_mock = _MockKlineProvider("serial-kline", stream_mode=True, hardware_checksum=False)
    server, bridge, _ctrl = _make_server(tmp_path, providers=[sm2_mock, ser_mock])
    try:
        err, doc = _call_mcp(server, "discover_bus_adapters", {"bus_type": "kline"}, read_only=True)
        assert not err
        assert isinstance(doc, dict)
        prov_ids = {p["provider_id"] for p in doc["providers"]}
        assert {"sm2", "serial-kline"}.issubset(prov_ids)
        assert "python-can" not in prov_ids
        assert doc["supported_non_can_bus_types"] == ["kline"]

        # Future bus types (e.g. LIN) fail cleanly with a structured error.
        err_lin, msg_lin = _call_mcp(
            server,
            "control_bus_connection",
            {"action": "open", "bus_type": "lin", "rationale": "LIN test"},
        )
        assert err_lin
        assert isinstance(msg_lin, str)
        assert "lin" in msg_lin.lower()
    finally:
        bridge.close()


def test_kline_open_fast_init_five_baud_and_fail_closed_cleanup(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    seen_confirm: list[CanTxConfirmationRequest] = []
    server, bridge, _ctrl = _make_server(tmp_path, providers=[sm2_mock])
    try:
        # 1. Active open / fast_init is fail-closed without operator confirmer.
        err, denied = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "bus_type": "kline",
                "provider": "sm2",
                "protocol": "iso14230",
                "baudrate": 10400,
                "pins": "7/15",
                "target_address": "0x28",
                "source_address": "0xF1",
                "init_mode": "fast_init",
                "rationale": "Wake K-Line ECU on pin 7/15",
            },
        )
        assert not err
        assert isinstance(denied, dict)
        assert denied["approved"] is False
        assert denied["connected"] is False
        assert not sm2_mock.opened

        # 2. Approve fast_init -> opens SM2 K-Line, strips software CS (hw checksum),
        #    returns StartCommunication keywords [0xEF, 0x8F].
        def _approve_once(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
            seen_confirm.append(req)
            return CanTxApprovalDecision("approve_once", "Operator approved")

        bridge.set_can_tx_confirmer(_approve_once)
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "bus_type": "kline",
                "provider": "sm2",
                "protocol": "iso14230",
                "baudrate": 10400,
                "pins": "7/15",
                "target_address": "0x28",
                "source_address": "0xF1",
                "init_mode": "fast_init",
                "rationale": "Wake K-Line ECU on pin 7/15",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        assert opened["approved"] is True
        assert opened["connected"] is True
        assert opened["hardware_checksum"] is True
        assert opened["pins"]["label"] == "7/15"
        assert opened["init"]["mode"] == "fast_init"
        assert opened["init"]["ok"] is True
        assert opened["init"]["keywords"] == [0xEF, 0x8F]
        assert opened["init"]["keywords_hex"] == "EF 8F"
        assert opened["init"]["keyword_info"]["protocol_hint"] == "iso14230"

        # Confirmation payload carries K-Line bus metadata & disallows session grant on init.
        assert len(seen_confirm) == 1
        req_dict = seen_confirm[0].to_dict()
        roundtrip = can_tx_request_from_dict(req_dict)
        assert roundtrip.bus_type == "kline"
        assert roundtrip.bitrate == 10400
        assert roundtrip.allow_session_grant is False
        assert roundtrip.frames[0].target_label == "0xF1->0x28"

        conn = sm2_mock.opened[0]
        assert isinstance(conn, _MockMsgKlineConnection)
        # Hardware checksum active -> StartCommunication sent without trailing CS byte.
        assert conn.fast_init_calls == [b"\x81\x28\xf1\x81"]

        # 3. Run 5-baud init on the already-open session.
        err, init5 = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "init",
                "session_id": opened["session_id"],
                "init_mode": "five_baud",
                "init_address": "0x33",
                "rationale": "Try ISO 9141 5-baud wake-up",
            },
        )
        assert not err
        assert isinstance(init5, dict)
        assert init5["approved"] is True
        assert init5["ok"] is True
        assert init5["init"]["keywords"] == [0xE9, 0x8F]
        assert conn.five_baud_calls == [0x33]

        # 4. Close session releases transport handle cleanly.
        err, closed = _call_mcp(
            server,
            "control_bus_connection",
            {"action": "close", "session_id": opened["session_id"]},
        )
        assert not err
        assert isinstance(closed, dict)
        assert closed["connected"] is False
        assert opened["session_id"] in closed["closed_sessions"]
        assert conn.close_count == 1

        # 5. If fast_init raises during action='open', transport is closed and no orphan remains.
        sm2_mock.fail_fast_init = True
        err_fail, err_msg = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "bus_type": "kline",
                "provider": "sm2",
                "protocol": "iso14230",
                "target_address": "0x28",
                "init_mode": "fast_init",
                "rationale": "Attempt wake-up on offline ECU",
            },
        )
        assert err_fail
        assert "fast_init" in str(err_msg).lower()
        assert sm2_mock.opened[-1].close_count == 1
        assert get_bus_session_manager(bridge).list_sessions() == ()
    finally:
        bridge.close()


def test_kline_stream_serial_fast_init_and_software_checksum(tmp_path):
    ser_mock = _MockKlineProvider("serial-kline", stream_mode=True, hardware_checksum=False)
    # Preload ISO 14230 StartCommunication reply with software checksum on the RX stream.
    ser_mock.next_stream_rx = encode_iso14230_frame(
        b"\xc1\xef\x8f", target=0xF1, source=0x28, include_checksum=True
    )
    server, bridge, _ctrl = _make_server(
        tmp_path,
        providers=[ser_mock],
        confirmer=lambda _r: CanTxApprovalDecision("approve_once"),
    )
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "serial-kline",
                "channel": "/dev/mock-kline0",
                "protocol": "iso14230",
                "baudrate": 10400,
                "target_address": "0x28",
                "source_address": "0xF1",
                "init_mode": "fast_init",
                "rationale": "Serial K-Line fast init",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        assert opened["hardware_checksum"] is False
        assert opened["init"]["ok"] is True
        assert opened["init"]["keywords"] == [0xEF, 0x8F]

        conn = ser_mock.opened[0]
        assert isinstance(conn, _MockStreamKlineConnection)
        expected_tx = encode_iso14230_frame(
            b"\x81", target=0x28, source=0xF1, include_checksum=True
        )
        assert conn.fast_init_calls == [expected_tx]
    finally:
        bridge.close()


# -- 3. Guarded send_kline_request, grants, dangerous SIDs, NRC 0x78, errors ---


def test_send_kline_request_gating_session_grants_and_dangerous_sids(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    prompts: list[CanTxConfirmationRequest] = []
    decision_mode: list[Literal["deny", "approve_once", "approve_session_ids"]] = ["approve_once"]

    def _confirmer(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        prompts.append(req)
        return CanTxApprovalDecision(decision_mode[0])

    server, bridge, _ctrl = _make_server(tmp_path, providers=[sm2_mock], confirmer=_confirmer)
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "protocol": "iso14230",
                "baudrate": 10400,
                "pins": "7",
                "target_address": "0x28",
                "source_address": "0xF1",
                "init_mode": "none",
                "rationale": "Open K-Line channel for probes",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        sid = opened["session_id"]
        conn = sm2_mock.opened[0]
        assert isinstance(conn, _MockMsgKlineConnection)
        prompts.clear()

        # 1. Approve with session target grant on 0x28 (includes NRC 0x78 -> positive reply).
        decision_mode[0] = "approve_session_ids"
        conn.rx_messages.append(b"\x83\xf1\x28\x7f\x21\x78")
        conn.rx_messages.append(b"\x84\xf1\x28\x61\x01\xaa\xbb")
        with bind_mcp_session_context("chat-A"):
            err, res1 = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "payload_hex": "21 01",
                    "rationale": "Read local identifier 0x01",
                },
            )
            assert not err
            assert isinstance(res1, dict)
            assert res1["transmitted"] is True
            assert res1["used_session_grant"] is False
            assert res1["response"]["payload_hex"] == "61 01 AA BB"
            assert len(res1["results"][0]["pending_responses"]) == 1
            assert res1["results"][0]["pending_responses"][0]["nrc"] == "0x78"
            assert len(prompts) == 1
            assert prompts[-1].allow_session_grant is True
            assert prompts[-1].tx_ids == (0x28,)
            assert bridge.can_tx_gate().granted_tx_ids(session_id="chat-A", bus_type="kline") == (
                0x28,
            )

            # 2. Second safe read to 0x28 in same chat-A reuses target grant (no prompt!).
            conn.rx_messages.append(b"\x83\xf1\x28\x61\x02\x55")
            err, res2 = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "payload_hex": "21 02",
                    "rationale": "Read local identifier 0x02",
                },
            )
            assert not err
            assert isinstance(res2, dict)
            assert res2["used_session_grant"] is True
            assert res2["response"]["payload_hex"] == "61 02 55"
            assert len(prompts) == 1

            # 3. Different target address (0x10) must NOT reuse 0x28 grant.
            conn.rx_messages.append(b"\x82\xf1\x10\x5a\x80")
            decision_mode[0] = "approve_once"
            err, res3 = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "target_address": "0x10",
                    "payload_hex": "1A 80",
                    "rationale": "Read ECU ID on 0x10",
                },
            )
            assert not err
            assert isinstance(res3, dict)
            assert res3["used_session_grant"] is False
            assert len(prompts) == 2

            # 4. Sensitive service (0x27 SecurityAccess) on ALREADY-GRANTED 0x28 must prompt
            #    with dangerous_sids warning and disallow session grant!
            decision_mode[0] = "deny"
            err, res4 = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "payload_hex": "27 01",
                    "rationale": "Request security seed",
                },
            )
            assert not err
            assert isinstance(res4, dict)
            assert res4["approved"] is False
            assert res4["transmitted"] is False
            assert len(prompts) == 3
            assert prompts[-1].allow_session_grant is False
            assert prompts[-1].dangerous_sids == ((0x28, 0x27, "SecurityAccess"),)

            # 5. Raw frame on hardware_checksum=True fails closed (prevents double checksum).
            err_hw, msg_hw = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "raw_hex": "83 28 F1 3B 01 99",
                    "rationale": "Raw write probe on hardware-checksum session",
                },
            )
            assert err_hw
            assert isinstance(msg_hw, str)
            assert "no_checksum=true" in msg_hw
            assert len(prompts) == 3

        # 6. Separate chat session chat-B does NOT inherit chat-A's 0x28 target grant!
        with bind_mcp_session_context("chat-B"):
            assert bridge.can_tx_gate().granted_tx_ids(session_id="chat-B", bus_type="kline") == ()
            decision_mode[0] = "deny"
            err, res_b = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "payload_hex": "21 01",
                    "rationale": "Probe from session B",
                },
            )
            assert not err
            assert isinstance(res_b, dict)
            assert res_b["approved"] is False
            assert len(prompts) == 4
    finally:
        bridge.close()


def test_kline_batch_timeout_error_and_echo_skip(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    server, bridge, _ctrl = _make_server(
        tmp_path,
        providers=[sm2_mock],
        confirmer=lambda _r: CanTxApprovalDecision("approve_once"),
    )
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "protocol": "iso14230",
                "target_address": "0x28",
                "source_address": "0xF1",
                "rationale": "Open K-Line for batch test",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        conn = sm2_mock.opened[0]
        assert isinstance(conn, _MockMsgKlineConnection)

        # First message echoes TX frame, second message is real ECU response; second request
        # times out cleanly when stop_on_error=False.
        conn.rx_messages.append(b"\x82\x28\xf1\x21\x01")  # TX echo
        conn.rx_messages.append(b"\x83\xf1\x28\x61\x01\x42")  # real reply
        err, batch = _call_mcp(
            server,
            "send_kline_request",
            {
                "requests": [
                    {"payload_hex": "21 01", "timeout_ms": 100},
                    {"payload_hex": "21 02", "timeout_ms": 60},
                ],
                "stop_on_error": False,
                "rationale": "Batch probe two LIDs",
            },
        )
        assert not err
        assert isinstance(batch, dict)
        assert batch["sent_count"] == 2
        assert batch["results"][0]["responses"][0]["payload_hex"] == "61 01 42"
        assert batch["results"][0]["timed_out"] is False
        assert batch["results"][1]["timed_out"] is True
        assert batch["results"][1]["responses"] == []

        # Transport error during write is reported cleanly without crashing session.
        conn.fail_next_write = "USB bulk write error"
        err, err_res = _call_mcp(
            server,
            "send_kline_request",
            {"payload_hex": "21 03", "rationale": "Probe after write fault"},
        )
        assert not err
        assert isinstance(err_res, dict)
        assert err_res["transmitted"] is False
        assert "USB bulk write error" in str(err_res["error"])
    finally:
        bridge.close()


def test_kline_session_changed_during_confirm_cancels_tx(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    server, bridge, _ctrl = _make_server(
        tmp_path,
        providers=[sm2_mock],
        confirmer=lambda _r: CanTxApprovalDecision("approve_once"),
    )
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "protocol": "iso14230",
                "target_address": "0x28",
                "rationale": "Open K-Line",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        sid = opened["session_id"]
        conn = sm2_mock.opened[0]
        assert isinstance(conn, _MockMsgKlineConnection)

        def _reconfigure_mid_confirm(_req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
            mgr = get_bus_session_manager(bridge)
            live = mgr.get_session(sid)
            assert live is not None
            mgr.bump_session_generation(live)
            return CanTxApprovalDecision("approve_once")

        bridge.set_can_tx_confirmer(_reconfigure_mid_confirm)
        err, res = _call_mcp(
            server,
            "send_kline_request",
            {"session_id": sid, "payload_hex": "21 01", "rationale": "Stale generation test"},
        )
        assert not err
        assert isinstance(res, dict)
        assert res["transmitted"] is False
        assert res["approved"] is False
        assert "changed" in res["reason"].lower()
        assert conn.tx_writes == []
    finally:
        bridge.close()


# -- 4. Passive capture, listen-only safety, reconfigure, conflicts, cleanup ---


def test_kline_listen_only_passive_capture_and_monitor_bus(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    sm2_mock.next_msg_rx = [
        b"\x83\xf1\x28\x61\x01\x77",
        b"\x82\xf1\x10\x5a\x80",
    ]
    # No confirmer configured -> passive listen-only open & monitor_bus must still succeed!
    server, bridge, _ctrl = _make_server(tmp_path, providers=[sm2_mock], confirmer=None)
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "protocol": "iso14230",
                "baudrate": 10400,
                "listen_only": True,
                "init_mode": "none",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        assert opened["listen_only"] is True
        sid = opened["session_id"]

        # Active TX and init are rejected on listen-only session.
        err_tx, msg_tx = _call_mcp(
            server,
            "send_kline_request",
            {"session_id": sid, "payload_hex": "21 01", "rationale": "Should be blocked"},
        )
        assert err_tx
        assert "listen-only" in str(msg_tx).lower()

        err_init, msg_init = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "init",
                "session_id": sid,
                "init_mode": "fast_init",
                "init_address": "0x28",
                "rationale": "Should be blocked",
            },
        )
        assert err_init
        assert "listen-only" in str(msg_init).lower()

        # Passive capture runs in read-only MCP mode without transmitting a byte.
        err_cap, cap = _call_mcp(
            server,
            "monitor_bus",
            {
                "bus_type": "kline",
                "mode": "capture",
                "session_id": sid,
                "timeout_ms": 100,
                "max_frames": 2,
            },
            read_only=True,
        )
        assert not err_cap
        assert isinstance(cap, dict)
        assert cap["captured_count"] == 2
        assert cap["frames"][0]["payload_hex"] == "61 01 77"
        assert cap["frames"][1]["payload_hex"] == "5A 80"
        conn = sm2_mock.opened[0]
        assert isinstance(conn, _MockMsgKlineConnection)
        assert conn.tx_writes == []

        # Buffered ring query filters by source_address and payload_prefix.
        err_fr, frames_doc = _call_mcp(
            server,
            "monitor_bus",
            {
                "bus_type": "kline",
                "mode": "frames",
                "session_id": sid,
                "source_address": "0x28",
                "payload_prefix": "61 01",
            },
            read_only=True,
        )
        assert not err_fr
        assert isinstance(frames_doc, dict)
        assert frames_doc["matched_count"] == 1
        assert frames_doc["frames"][0]["payload_hex"] == "61 01 77"

        # Status mode supports bus_type='all' (K-Line + CAN summary).
        err_st, status_doc = _call_mcp(
            server,
            "monitor_bus",
            {"bus_type": "all", "mode": "status"},
            read_only=True,
        )
        assert not err_st
        assert isinstance(status_doc, dict)
        assert status_doc["active_count"] == 1
        assert "can" in status_doc
    finally:
        bridge.close()


def test_kline_reconfigure_adapter_conflicts_and_flashing_cleanup(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    server, bridge, _ctrl = _make_server(
        tmp_path,
        providers=[sm2_mock],
        confirmer=lambda _r: CanTxApprovalDecision("approve_session_ids"),
    )
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "protocol": "iso14230",
                "baudrate": 10400,
                "target_address": "0x28",
                "rationale": "Open K-Line",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        sid = opened["session_id"]
        conn = sm2_mock.opened[0]
        assert isinstance(conn, _MockMsgKlineConnection)

        # Grant target 0x28 via a safe request.
        conn.rx_messages.append(b"\x82\xf1\x28\x61\x01")
        err, _tx = _call_mcp(
            server,
            "send_kline_request",
            {"session_id": sid, "payload_hex": "21 01", "rationale": "Probe 0x28"},
        )
        assert not err
        assert bridge.can_tx_gate().granted_tx_ids(bus_type="kline") == (0x28,)

        # Opening CAN on the same SM2 adapter while K-Line holds it is rejected cleanly.
        err_can, msg_can = _call_mcp(
            server,
            "control_can_connection",
            {"action": "connect", "provider": "sm2", "interface": "can", "channel": "0"},
        )
        assert err_can
        assert sid in str(msg_can)

        # Reconfigure updates baudrate + timings (in 0.5 ms J2534 ticks) and revokes target grants.
        err_rec, rec = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "reconfigure",
                "session_id": sid,
                "baudrate": 19200,
                "p1_max_ms": 10,
                "p3_min_ms": 25,
                "p4_min_ms": 2,
                "target_address": "0x10",
            },
        )
        assert not err_rec
        assert isinstance(rec, dict)
        assert rec["baudrate"] == 19200
        assert rec["target_address"] == "0x10"
        assert rec["revoked_target_grants"] == ["0x28"]
        assert conn.baudrate_changes == [19200]
        assert conn.timing_calls[-1] == {"p1_max": 20, "p3_min": 50, "p4_min": 4, "loopback": None}
        assert bridge.can_tx_gate().granted_tx_ids(bus_type="kline") == ()

        # Starting ECU flashing immediately closes open K-Line sessions and blocks new opens.
        bridge.set_flashing_active(True)
        assert conn.close_count == 1
        assert get_bus_session_manager(bridge).list_sessions() == ()
        err_fl, msg_fl = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "listen_only": True,
            },
        )
        assert err_fl
        assert "flashing" in str(msg_fl).lower()
    finally:
        bridge.close()


def test_kline_close_on_bridge_close_and_concurrent_arbiter_serialization(tmp_path):
    sm2_mock = _MockKlineProvider("sm2", can_frames=True, hardware_checksum=True)
    server, bridge, _ctrl = _make_server(
        tmp_path,
        providers=[sm2_mock],
        confirmer=lambda _r: CanTxApprovalDecision("approve_session_ids"),
    )
    err, opened = _call_mcp(
        server,
        "control_bus_connection",
        {
            "action": "open",
            "provider": "sm2",
            "protocol": "iso14230",
            "target_address": "0x28",
            "rationale": "Open K-Line",
        },
    )
    assert not err
    assert isinstance(opened, dict)
    conn = sm2_mock.opened[0]
    assert isinstance(conn, _MockMsgKlineConnection)

    # Concurrent calls serialize cleanly via BusToolArbiter.
    conn.rx_messages.append(b"\x82\xf1\x28\x61\x01")
    conn.rx_messages.append(b"\x82\xf1\x28\x61\x02")
    results: list[tuple[bool, Any]] = []

    def _worker(payload_hex: str) -> None:
        results.append(
            _call_mcp(
                server,
                "send_kline_request",
                {"payload_hex": payload_hex, "rationale": f"Probe {payload_hex}"},
            )
        )

    t1 = threading.Thread(target=_worker, args=("21 01",))
    t2 = threading.Thread(target=_worker, args=("21 02",))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert len(results) == 2
    assert all(not is_err and doc["transmitted"] for is_err, doc in results)

    # bridge.close() deterministically tears down the K-Line transport handle.
    bridge.close()
    assert conn.close_count == 1
    assert get_bus_session_manager(bridge).list_sessions() == ()


def test_kline_cannot_reuse_can_grants_and_can_disconnect_preserves_kline_grants(tmp_path):
    ser_mock = _MockKlineProvider("serial-kline", stream_mode=True, hardware_checksum=False)
    server, bridge, _ctrl = _make_server(
        tmp_path,
        providers=[ser_mock],
        confirmer=lambda _r: CanTxApprovalDecision("approve_session_ids"),
    )
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "serial-kline",
                "channel": "/dev/mock-kline0",
                "protocol": "iso14230",
                "target_address": "0x28",
                "rationale": "Open serial K-Line",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        conn = ser_mock.opened[0]
        assert isinstance(conn, _MockStreamKlineConnection)
        conn.rx_stream.extend(
            encode_iso14230_frame(b"\x61\x01", target=0xF1, source=0x28, include_checksum=True)
        )
        err, _res = _call_mcp(
            server,
            "send_kline_request",
            {"payload_hex": "21 01", "rationale": "Grant K-Line 0x28"},
        )
        assert not err
        assert bridge.can_tx_gate().granted_tx_ids(bus_type="kline") == (0x28,)
        assert bridge.can_tx_gate().granted_tx_ids(bus_type="can") == ()

        # Disconnecting CAN revokes only CAN grants, preserving serial K-Line grants.
        err_disc, _disc = _call_mcp(server, "control_can_connection", {"action": "disconnect"})
        assert not err_disc
        assert bridge.can_tx_gate().granted_tx_ids(bus_type="kline") == (0x28,)
    finally:
        bridge.close()
