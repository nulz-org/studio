"""Regression and hardening tests for K-Line raw bus safety, concurrency, and transport quirks."""

from __future__ import annotations

import json
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Literal

from nulz.controller import DashboardController
from nulz.diagnostics import BUILTIN_OBD2_TARGET
from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest, HeadlessWorkbenchBridge
from nulz.mcp.bus_arbiter import bind_mcp_session_context
from nulz.mcp.bus_sessions import (
    KlineBusSession,
    _channels_conflict,
    close_bus_sessions,
    get_bus_session_manager,
)
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.mcp.tools_diagnostics_runtime import _build_adapter_info
from nulz.protocols.kline import (
    ISO9141_DEFAULT_OBD_TARGET,
    decode_iso9141_frame,
    decode_kline_frame_for_connection,
    detect_dangerous_kline_sids,
    encode_iso9141_frame,
    encode_iso14230_frame,
)
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from nulz.transport.j2534_connection import J2534Connection
from nulz.transport.j2534_defs import J2534_PROTOCOL_ISO9141, PASSTHRU_MSG
from nulz.transport.serial_kline import SerialKlineConnection

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest


class _FakeMsgConn(TransportConnection):
    def __init__(
        self,
        config: TransportConfig,
        *,
        hardware_checksum: bool = True,
        fast_init_returns: bytes | None = b"",
        on_fast_init: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(config)
        self._hw_cs = bool(hardware_checksum and not config.option("no_checksum", default=False))
        self.fast_init_returns = fast_init_returns
        self._on_fast_init = on_fast_init
        self.tx_writes: list[bytes] = []
        self.rx_messages: list[bytes] = []
        self.close_count = 0

    @property
    def has_hardware_checksum(self) -> bool:
        return self._hw_cs

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False
        self.close_count += 1

    def flush(self) -> None:
        pass

    def set_baudrate(self, baudrate: int) -> None:
        self.config = TransportConfig(
            provider_id=self.config.provider_id,
            interface=self.config.interface,
            channel=self.config.channel,
            bitrate=baudrate,
            listen_only=self.config.listen_only,
            protocol=self.config.protocol,
            options=dict(self.config.options),
        )

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        self.tx_writes.append(bytes(data))
        return len(data)

    def read_kline_message(self, timeout_s: float = 0.5) -> bytes | None:
        del timeout_s
        if self.rx_messages:
            return self.rx_messages.pop(0)
        return None

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        del request
        if self._on_fast_init is not None:
            self._on_fast_init()
        return self.fast_init_returns


class _FakeProvider(TransportProvider):
    def __init__(
        self,
        pid: str,
        *,
        hardware_checksum: bool = True,
        can_frames: bool = False,
        fast_init_returns: bytes | None = b"",
        on_fast_init: Callable[[], None] | None = None,
    ) -> None:
        self.provider_id = pid
        self.display_name = f"Fake {pid}"
        self.kind = "can" if can_frames else "kline"
        self.capabilities = TransportCapabilities(
            can_frames=can_frames,
            raw_tx=can_frames,
            listen_only=True,
            kline_bytes=True,
        )
        self._hw_cs = hardware_checksum
        self._fast_init_returns = fast_init_returns
        self._on_fast_init = on_fast_init
        self.opened: list[_FakeMsgConn] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "fake"

    def supported_interfaces(self) -> tuple[str, ...]:
        if self.provider_id == "serial-kline":
            return ("kline", "iso9141", "kwp2000")
        return ("can", "iso14230", "iso9141")

    def open(self, config: TransportConfig) -> TransportConnection:
        conn = _FakeMsgConn(
            config,
            hardware_checksum=self._hw_cs,
            fast_init_returns=self._fast_init_returns,
            on_fast_init=self._on_fast_init,
        )
        conn.open()
        self.opened.append(conn)
        return conn


def _make_server(
    tmp_path: Path,
    providers: list[TransportProvider],
    *,
    confirmer: Callable[[CanTxConfirmationRequest], CanTxApprovalDecision] | None = None,
) -> tuple[DashboardMcpServer, HeadlessWorkbenchBridge, DashboardController]:
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    for p in providers:
        ctrl.transport_registry.register(p)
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
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[bool, dict[str, Any] | str]:
    resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        read_only=False,
    )
    assert isinstance(resp, dict)
    result = resp["result"]
    is_error = bool(result.get("isError", False))
    text = result["content"][0]["text"]
    if is_error:
        return True, text
    return False, json.loads(text)


def test_raw_hex_spoofing_override_and_double_checksum_blocked(tmp_path: Path) -> None:
    ser_prov = _FakeProvider("serial-kline", hardware_checksum=False)
    sm2_prov = _FakeProvider("sm2", hardware_checksum=True, can_frames=True)
    prompts: list[CanTxConfirmationRequest] = []
    decision: list[Literal["deny", "approve_once", "approve_session_ids"]] = ["approve_session_ids"]

    def _confirm(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        prompts.append(req)
        return CanTxApprovalDecision(decision[0])

    server, bridge, _ctrl = _make_server(tmp_path, [ser_prov, sm2_prov], confirmer=_confirm)
    try:
        # 1. Open serial K-Line session and grant target 0x28.
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "serial-kline",
                "channel": "/dev/ttyMock0",
                "protocol": "iso14230",
                "target_address": "0x28",
                "source_address": "0xF1",
                "rationale": "Open serial K-Line for security tests",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        sid = opened["session_id"]
        conn = ser_prov.opened[0]
        prompts.clear()

        with bind_mcp_session_context("chat-sec"):
            conn.rx_messages.append(
                encode_iso14230_frame(b"\x61\x01", target=0xF1, source=0x28, include_checksum=True)
            )
            err, _r1 = _call_mcp(
                server,
                "send_kline_request",
                {"session_id": sid, "payload_hex": "21 01", "rationale": "Grant 0x28"},
            )
            assert not err
            assert bridge.can_tx_gate().granted_tx_ids(session_id="chat-sec", bus_type="kline") == (
                0x28,
            )

            # 2. Combining raw_hex with target_address must be rejected (anti-spoofing).
            err_spoof, msg_spoof = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "target_address": "0x28",
                    "raw_hex": "82 10 F1 21 01 A5",
                    "rationale": "Attempt target spoof",
                },
            )
            assert err_spoof
            assert isinstance(msg_spoof, str)
            assert "cannot be combined" in msg_spoof

            # 3. Even raw_hex targeting 0x28 must never reuse session grant and warns on 0x3B.
            decision[0] = "deny"
            err, res_raw = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "raw_hex": "83 28 F1 3B 01 99 77",
                    "rationale": "Raw write probe",
                },
            )
            assert not err
            assert isinstance(res_raw, dict)
            assert res_raw["approved"] is False
            assert prompts[-1].allow_session_grant is False
            assert prompts[-1].tx_ids == ()
            assert "RAW" in prompts[-1].frames[0].target_label
            assert "unverified" in prompts[-1].frames[0].meta_label
            assert any(s == 0x3B for _t, s, _n in prompts[-1].dangerous_sids)

            # 4. Per-request override (source_address / framing) must NOT reuse 0x28 grant and
            #    must surface overridden Framing/Source in bus_details!
            err, res_ov = _call_mcp(
                server,
                "send_kline_request",
                {
                    "session_id": sid,
                    "payload_hex": "21 02",
                    "source_address": "0xF2",
                    "framing": "iso9141",
                    "rationale": "Override framing and source",
                },
            )
            assert not err
            assert isinstance(res_ov, dict)
            assert res_ov["approved"] is False
            assert prompts[-1].allow_session_grant is False
            assert prompts[-1].tx_ids == ()
            details_map = dict(prompts[-1].bus_details)
            assert details_map["Source"] == "0xF2"
            assert details_map["Framing"] == "iso9141"

        # 5. ISO 9141 default target 0x6A preserved even with header_mode='no_address'.
        decision[0] = "approve_once"
        err, opened_9141 = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "serial-kline",
                "channel": "/dev/ttyMock1",
                "protocol": "iso9141",
                "framing": "iso9141",
                "header_mode": "no_address",
                "rationale": "Open ISO 9141 without explicit target",
            },
        )
        assert not err
        assert isinstance(opened_9141, dict)
        sid_9141 = opened_9141["session_id"]
        conn_9141 = ser_prov.opened[1]
        conn_9141.rx_messages.append(
            encode_iso9141_frame(b"\x41\x00", target=0x6B, source=0x10, priority=0x48)
        )
        decision[0] = "approve_once"
        prompts.clear()
        err, res_9141 = _call_mcp(
            server,
            "send_kline_request",
            {"session_id": sid_9141, "payload_hex": "01 00", "rationale": "OBD PID 00"},
        )
        assert not err
        assert isinstance(res_9141, dict)
        assert prompts[-1].tx_ids == (ISO9141_DEFAULT_OBD_TARGET,)
        assert res_9141["results"][0]["target_address"] == f"0x{ISO9141_DEFAULT_OBD_TARGET:02X}"

        # 6. Hardware-checksum SM2 open rejects init_request_hex unless no_checksum=true.
        err_init_cs, msg_init_cs = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "protocol": "iso14230",
                "init_mode": "fast_init",
                "init_request_hex": "81 28 F1 81 1B",
                "rationale": "Should reject raw init_request_hex with hardware checksum",
            },
        )
        assert err_init_cs
        assert isinstance(msg_init_cs, str)
        assert "no_checksum=true" in msg_init_cs
    finally:
        bridge.close()


def test_dangerous_sid_detection_on_malformed_length_byte_raw_frames() -> None:
    # Addressed length_byte frame with BAD checksum 0x00 and SecurityAccess 0x27
    hits_addr = detect_dangerous_kline_sids([(0, bytes.fromhex("80 28 F1 02 27 01 00"), True)])
    assert (0x28, 0x27, "SecurityAccess") in hits_addr

    # Non-addressed length_byte frame with bad checksum
    hits_noaddr_len = detect_dangerous_kline_sids([(0, bytes.fromhex("00 02 27 01 00"), True)])
    assert any(sid == 0x27 for _t, sid, _n in hits_noaddr_len)

    # Non-addressed short header frame with bad checksum
    hits_noaddr_short = detect_dangerous_kline_sids([(0, bytes.fromhex("02 27 01 00"), True)])
    assert any(sid == 0x27 for _t, sid, _n in hits_noaddr_short)


def test_iso9141_hardware_checksum_j2534_extra_data_index_and_fast_init_fallback(
    tmp_path: Path,
) -> None:
    # 1. 4-byte hardware-stripped ISO 9141 frame decodes cleanly (no false 'too short').
    f4 = decode_iso9141_frame(
        bytes.fromhex("48 6B 10 41"), hardware_checksum=True, rx_strips_checksum=False
    )
    assert f4.parse_error is None
    assert f4.payload == b"\x41"
    assert f4.checksum_ok is None

    # 2. Mismatched trailing byte with hardware_checksum=True must NOT claim checksum_ok=True.
    f_ambig = decode_iso9141_frame(
        bytes.fromhex("48 6B 10 41 05 DE"), hardware_checksum=True, rx_strips_checksum=False
    )
    assert f_ambig.checksum_ok is None

    # 3. J2534Connection respects PASSTHRU_MSG.ExtraDataIndex when 0 < ExtraDataIndex < DataSize.
    cfg = TransportConfig(
        provider_id="j2534",
        interface="iso9141",
        channel="fake.dll",
        bitrate=10400,
        protocol="iso9141",
    )
    jconn = J2534Connection(cfg)
    jconn._protocol_id = J2534_PROTOCOL_ISO9141
    bad_msg = PASSTHRU_MSG()
    raw_bad = bytes.fromhex("48 6B 10 41 05 DE")
    bad_msg.DataSize = len(raw_bad)
    bad_msg.ExtraDataIndex = 5
    for idx, val in enumerate(raw_bad):
        bad_msg.Data[idx] = val
    extracted = jconn._extract_kline_rx_bytes(bad_msg)
    assert jconn.last_rx_checksum_present is True
    dec_bad = decode_kline_frame_for_connection(
        extracted, jconn, framing="iso9141", hardware_checksum=True, rx_strips_checksum=False
    )
    assert dec_bad.checksum_ok is False
    assert dec_bad.parse_error is not None

    # 4. fast_init() returning b'' (J2534 rx.DataSize == 0) falls back to read_kline_message;
    #    corrupt fast_init response reports ok=False.
    j_prov = _FakeProvider("j2534", hardware_checksum=True, fast_init_returns=b"")
    server, bridge, _ctrl = _make_server(
        tmp_path, [j_prov], confirmer=lambda _r: CanTxApprovalDecision("approve_once")
    )
    try:
        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "j2534",
                "channel": "/fake/pass.dll",
                "protocol": "iso14230",
                "target_address": "0x28",
                "init_mode": "none",
                "rationale": "Open J2534 K-Line",
            },
        )
        assert not err
        assert isinstance(opened, dict)
        sid = opened["session_id"]
        conn = j_prov.opened[0]

        # Queue valid StartCommunication response for fallback read after fast_init() -> b""
        conn.rx_messages.append(
            encode_iso14230_frame(b"\xc1\xe9\x8f", target=0xF1, source=0x28, include_checksum=True)
        )
        err, init_ok = _call_mcp(
            server,
            "control_bus_connection",
            {"action": "init", "session_id": sid, "init_mode": "fast_init", "rationale": "Init OK"},
        )
        assert not err
        assert isinstance(init_ok, dict)
        assert init_ok["ok"] is True
        assert init_ok["init"]["timed_out"] is False
        assert init_ok["init"]["keywords"] == [0xE9, 0x8F]

        # Corrupt/truncated response must yield ok=False (not ok=True).
        conn.fast_init_returns = b"\x83\xf1"
        err, init_bad = _call_mcp(
            server,
            "control_bus_connection",
            {"action": "init", "session_id": sid, "init_mode": "fast_init", "rationale": "Bad"},
        )
        assert not err
        assert isinstance(init_bad, dict)
        assert init_bad["ok"] is False
        assert init_bad["init"]["ok"] is False
    finally:
        bridge.close()


def test_parity_and_unsupported_timings_fail_closed(tmp_path: Path) -> None:
    # 1. SerialKlineConnection applies parity without breaking 3-arg custom serial_factory.
    class _FakePort:
        def __init__(self) -> None:
            self.parity = "N"
            self.closed = False

        def close(self) -> None:
            self.closed = True

    ports: list[_FakePort] = []

    def _factory(port: str, baud: int, timeout: float) -> _FakePort:
        del port, baud, timeout
        fp = _FakePort()
        ports.append(fp)
        return fp

    sconn = SerialKlineConnection(
        TransportConfig(
            provider_id="serial-kline",
            interface="kline",
            channel="/dev/ttyMock",
            bitrate=10400,
            options={"parity": "even"},
        ),
        serial_factory=_factory,
    )
    sconn.open()
    assert ports[0].parity == "E"
    sconn.close()

    # 2. J2534 rejects non-none parity; serial-kline rejects p3_min_ms/p4_min_ms on open & reconf.
    j_prov = _FakeProvider("j2534", hardware_checksum=True)
    ser_prov = _FakeProvider("serial-kline", hardware_checksum=False)
    server, bridge, _ctrl = _make_server(
        tmp_path, [j_prov, ser_prov], confirmer=lambda _r: CanTxApprovalDecision("approve_once")
    )
    try:
        err_p, msg_p = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "j2534",
                "channel": "/fake/j2534.dll",
                "parity": "even",
                "rationale": "Unsupported parity on J2534",
            },
        )
        assert err_p
        assert isinstance(msg_p, str)
        assert "parity" in msg_p.lower()

        err_t, msg_t = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "serial-kline",
                "channel": "/dev/ttyMock0",
                "p3_min_ms": 100,
                "rationale": "Unsupported p3 on serial",
            },
        )
        assert err_t
        assert isinstance(msg_t, str)
        assert "p3_min_ms" in msg_t

        err_o, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "serial-kline",
                "channel": "/dev/ttyMock0",
                "listen_only": True,
                "p1_max_ms": 25,
            },
        )
        assert not err_o
        assert isinstance(opened, dict)
        sid = opened["session_id"]

        err_r, msg_r = _call_mcp(
            server,
            "control_bus_connection",
            {"action": "reconfigure", "session_id": sid, "p4_min_ms": 15},
        )
        assert err_r
        assert isinstance(msg_r, str)
        assert "p3_min_ms/p4_min_ms" in msg_r

        err_r_ok, reconf = _call_mcp(
            server,
            "control_bus_connection",
            {"action": "reconfigure", "session_id": sid, "p1_max_ms": 30},
        )
        assert not err_r_ok
        assert isinstance(reconf, dict)
        assert reconf["timings_ms"]["p1_max_ms"] == 30
    finally:
        bridge.close()


def test_controller_shared_ownership_exclusivity_and_deferred_io_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Channel normalization for SM2 and Win32 J2534 paths.
    assert _channels_conflict("sm2", "1", "sm2", "usb:1") is True
    assert _channels_conflict("sm2", "003:004", "sm2", "3:4") is True
    assert _channels_conflict("sm2", "", "sm2", "1") is True
    assert _channels_conflict("sm2", "0", "sm2", "usb:2") is True
    monkeypatch.setattr(sys, "platform", "win32")
    assert _channels_conflict("j2534", r"C:\PassThru\Foo.dll", "j2534", "c:/passthru/foo.dll")
    monkeypatch.undo()

    # 2. Manager is shared per DashboardController across bridges; start_pcan, protocol start,
    #    diagnostics adapter info, and acquire_bus_exclusive enforce exclusivity.
    sm2_prov = _FakeProvider("sm2", hardware_checksum=True, can_frames=True)
    server, bridge1, ctrl = _make_server(tmp_path, [sm2_prov])
    bridge2 = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts2")
    try:
        assert get_bus_session_manager(bridge1) is get_bus_session_manager(bridge2)
        assert get_bus_session_manager(bridge1) is get_bus_session_manager(ctrl)

        err, opened = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "sm2",
                "channel": "usb:1",
                "protocol": "iso14230",
                "listen_only": True,
            },
        )
        assert not err
        assert isinstance(opened, dict)
        conn = sm2_prov.opened[0]

        # start_pcan on normalized-equivalent channel '1' must be blocked cleanly.
        assert ctrl.start_pcan("1", provider_id="sm2", interface="can") is False
        assert "control_bus_connection" in ctrl.source_detail

        # _validate_start_protocol_target must also block colliding channel.
        ok_pt, _p, _i, _c = ctrl._validate_start_protocol_target(
            BUILTIN_OBD2_TARGET, channel="1", provider_id="sm2", interface="can"
        )
        assert ok_pt is False

        # tools_diagnostics_runtime._build_adapter_info sees the K-Line conflict.
        ctrl.transport_provider = "sm2"
        ctrl.pcan_channel = "1"
        info = _build_adapter_info(ctrl)
        assert "control_bus_connection" in info.live_bus_busy_reason

        # 3. Deferred close: while I/O is in flight, acquire_bus_exclusive marks closed=True
        #    without calling conn.close() until the I/O thread exits io_scope().
        mgr = get_bus_session_manager(ctrl)
        sess = mgr.get_session(opened["session_id"])
        assert isinstance(sess, KlineBusSession)
        io_entered = threading.Event()
        io_release = threading.Event()

        def _in_flight_io() -> None:
            with sess.io_scope():
                io_entered.set()
                io_release.wait(timeout=3.0)

        io_thread = threading.Thread(target=_in_flight_io)
        io_thread.start()
        assert io_entered.wait(timeout=2.0)

        ctrl.acquire_bus_exclusive("flash")
        assert sess.closed is True
        assert conn.close_count == 0  # Deferred while in-flight I/O is active!
        assert ctrl.close_external_bus_sessions(wait_timeout_s=0.02) is False

        io_release.set()
        assert ctrl.close_external_bus_sessions(wait_timeout_s=2.0) is True
        io_thread.join(timeout=2.0)
        assert conn.close_count == 1
        ctrl.release_bus_exclusive("flash")
    finally:
        bridge2.close()
        bridge1.close()


def test_open_init_aborted_by_concurrent_bus_exclusive_does_not_leak(tmp_path: Path) -> None:
    holder: dict[str, DashboardController] = {}

    def _trigger_exclusive_mid_init() -> None:
        holder["ctrl"].acquire_bus_exclusive("flash")
        time.sleep(0.01)

    j_prov = _FakeProvider(
        "j2534",
        hardware_checksum=True,
        fast_init_returns=b"\x83\xf1\x28\xc1\xe9\x8f",
        on_fast_init=_trigger_exclusive_mid_init,
    )
    server, bridge, ctrl = _make_server(
        tmp_path, [j_prov], confirmer=lambda _r: CanTxApprovalDecision("approve_once")
    )
    holder["ctrl"] = ctrl
    try:
        err, msg = _call_mcp(
            server,
            "control_bus_connection",
            {
                "action": "open",
                "provider": "j2534",
                "channel": "/fake/j2534.dll",
                "protocol": "iso14230",
                "target_address": "0x28",
                "init_mode": "fast_init",
                "rationale": "Open racing with exclusive lease",
            },
        )
        assert err
        assert isinstance(msg, str)
        assert len(j_prov.opened) == 1
        assert j_prov.opened[0].close_count == 1
        assert get_bus_session_manager(ctrl).list_sessions() == ()
    finally:
        ctrl.release_bus_exclusive("flash")
        close_bus_sessions(ctrl)
        bridge.close()
