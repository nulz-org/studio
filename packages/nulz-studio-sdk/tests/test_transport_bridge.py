"""Unit, loopback subprocess, and standalone CLI tests for TransportBridgeServer v1."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import zipapp
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    BridgeProgressEvent,
    BridgeRawStderrLine,
    BridgeResultEvent,
    BridgeStageEvent,
    FrameRecord,
    IsoTpRequestClient,
    NegativeResponseError,
    TransportBridgeServer,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
    TransportRegistry,
)
from nulz_studio_sdk.isotp import (
    ISOTP_PCI_FC,
    IsoTpReceiver,
    IsoTpSender,
    encode_flow_control,
    segment_payload,
)
from nulz_studio_sdk.transport_bridge import (
    BridgeRpcRequest,
    _readline_bounded,
    encode_json_line,
    parse_stderr_line,
)
from nulz_studio_sdk.transport_bridge_cli import (
    LoopbackTransportConnection,
    run_bridge_cli,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


class _LoopbackCanEcuConnection(TransportConnection):
    """Full software ISO-TP CAN loopback connection with optional responder hook."""

    supports_non_intrusive_vbatt: bool = True

    def __init__(
        self,
        *,
        on_isotp_rx: Callable[[bytes], list[bytes]] | None = None,
        tx_id: int = 0x7E0,
        rx_id: int = 0x7E8,
        extended_id: bool = False,
        pad_byte: int | None = 0x00,
        vbatt: float | None = 12.6,
        on_tx_gate: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            TransportConfig(
                provider_id="loopback-can",
                interface="can",
                channel="ecu0",
                protocol="can",
                options={"pad_byte": pad_byte, "pad_frame": pad_byte is not None},
            )
        )
        self._open = True
        self._on_isotp_rx = on_isotp_rx
        self._tx_id = tx_id
        self._rx_id = rx_id
        self._extended_id = extended_id
        self._pad_byte = pad_byte
        self._vbatt = vbatt
        self._on_tx_gate = on_tx_gate
        self._lock = threading.Lock()
        self._rx_frames: deque[FrameRecord] = deque()
        self._ecu_rx = IsoTpReceiver(pad_byte=pad_byte)
        self._ecu_senders: deque[IsoTpSender] = deque()
        self.tx_frames: list[tuple[int, bytes, bool]] = []
        self.flush_calls = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def flush(self) -> None:
        self.flush_calls += 1

    def _enqueue_ecu_frame(self, data: bytes) -> None:
        self._rx_frames.append(
            FrameRecord(
                arbitration_id=self._rx_id,
                data=data,
                timestamp=1.0,
                is_extended_id=self._extended_id,
            )
        )

    def _pump_ecu_sender(self) -> None:
        while self._ecu_senders:
            sender = self._ecu_senders[0]
            while sender.has_more_frames() and not sender.waiting_for_fc:
                frame = sender.next_frame()
                if frame is None:
                    break
                self._enqueue_ecu_frame(frame)
            if sender.complete:
                self._ecu_senders.popleft()
            else:
                break

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del is_remote_frame, timeout_s
        if self._on_tx_gate is not None:
            self._on_tx_gate()
        with self._lock:
            self.tx_frames.append((can_id, bytes(data), is_extended_id))
            if can_id != self._tx_id or is_extended_id != self._extended_id:
                return
            if self._ecu_senders and data and ((data[0] >> 4) & 0x0F) == ISOTP_PCI_FC:
                self._ecu_senders[0].feed_flow_control(data)
                self._pump_ecu_sender()
                return
            res = self._ecu_rx.feed(data, arbitration_id=can_id)
            if res.need_flow_control and res.flow_control_frame is not None:
                self._enqueue_ecu_frame(res.flow_control_frame)
            if res.complete and res.payload is not None:
                req_payload = res.payload
                self._ecu_rx.reset()
                if self._on_isotp_rx is not None:
                    for resp in self._on_isotp_rx(req_payload):
                        if len(resp) <= 7:
                            for seg in segment_payload(resp, pad_byte=self._pad_byte):
                                self._enqueue_ecu_frame(seg)
                        else:
                            self._ecu_senders.append(IsoTpSender(resp, pad_byte=self._pad_byte))
                    self._pump_ecu_sender()

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        del timeout_s
        with self._lock:
            return self._rx_frames.popleft() if self._rx_frames else None

    def read_battery_voltage(self) -> float | None:
        return self._vbatt


class _StrictHwIsotpConnection(TransportConnection):
    """Strict hardware ISO-TP adapter tracking bulk sessions, filters, and Vprog."""

    supports_non_intrusive_vbatt: bool = True

    def __init__(self, *, handler: Callable[[bytes], bytes] | None = None) -> None:
        super().__init__(
            TransportConfig(
                provider_id="strict-hw",
                interface="iso15765",
                channel="hw0",
                protocol="iso15765",
                options={"pad_byte": 0x00},
            )
        )
        self._open = True
        self._handler = handler or (lambda p: bytes([p[0] + 0x40]) + p[1:])
        self._rx_queue: deque[bytes] = deque()
        self.bulk_active = False
        self.bulk_enters = 0
        self.bulk_exits = 0
        self.atomic_requests = 0
        self.filters: list[tuple[int, int, bool]] = []
        self.vprog_active_pins: dict[int, int] = {}
        self.disable_vprog_calls: list[int | None] = []
        self.flush_calls = 0

    @property
    def hardware_isotp_max_pdu_size(self) -> int:
        return 4095

    @property
    def prefers_atomic_isotp_request(self) -> bool:
        return self.bulk_active

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def flush(self) -> None:
        self.flush_calls += 1

    def ensure_isotp_flow_control_filter(
        self, tx_id: int, rx_id: int, *, is_extended_id: bool = False
    ) -> None:
        self.filters.append((tx_id, rx_id, is_extended_id))

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        del tx_id, is_extended_id, timeout_s
        self._rx_queue.append(self._handler(bytes(payload)))

    def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
        del rx_id, timeout_s
        return self._rx_queue.popleft() if self._rx_queue else None

    def request_isotp(
        self,
        tx_id: int,
        rx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 2.0,
    ) -> bytes:
        del timeout_s
        self.ensure_isotp_flow_control_filter(tx_id, rx_id, is_extended_id=is_extended_id)
        self.atomic_requests += 1
        return bytes(self._handler(bytes(payload)))

    @contextlib.contextmanager
    def bulk_isotp_session(self) -> Generator[None]:
        self.bulk_active = True
        self.bulk_enters += 1
        try:
            yield
        finally:
            self.bulk_active = False
            self.bulk_exits += 1

    def read_battery_voltage(self) -> float:
        return 12.8

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        self.vprog_active_pins[pin] = voltage_mv

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        self.disable_vprog_calls.append(pin)
        if pin is None:
            self.vprog_active_pins.clear()
        else:
            self.vprog_active_pins.pop(pin, None)


class _StrictKlineConnection(TransportConnection):
    """Strict K-Line adapter supporting all 5 K-Line ops."""

    def __init__(self) -> None:
        super().__init__(
            TransportConfig(
                provider_id="strict-kline",
                interface="kline",
                channel="/dev/ttyMOCK0",
                protocol="kline",
                bitrate=4800,
            )
        )
        self._open = True
        self.rx_buf = bytearray()
        self.baudrate = 4800
        self.writes: list[tuple[bytes, bool]] = []
        self.fast_inits: list[bytes | None] = []
        self.five_baud_addrs: list[int] = []

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        self.writes.append((bytes(data), strip_echo))
        self.rx_buf.extend(data[::-1])
        return len(data)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        del timeout_s
        out = bytes(self.rx_buf[:size])
        del self.rx_buf[: len(out)]
        return out

    def set_baudrate(self, baudrate: int) -> None:
        self.baudrate = baudrate

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        self.fast_inits.append(request)
        return None if request is None else b"\xc1\xe9\x8f"

    def five_baud_init(self, address: int) -> bytes:
        self.five_baud_addrs.append(address)
        return b"\xe9\x8f"


def _write_child_script(directory: Path, name: str, source: str) -> Path:
    path = directory / name
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    return path


class TransportBridgeServerSubprocessTest(unittest.TestCase):
    def test_loopback_subprocess_multiframe_isotp_padding_and_nrc78(self) -> None:
        def _ecu(payload: bytes) -> list[bytes]:
            if payload == b"\x10\x02":
                return [b"\x7f\x10\x78", b"\x7f\x10\x78", b"\x50\x02"]
            if payload[:1] == b"\x36":
                return [b"\x76" + payload[1:2] + b"OK_MULTIFRAME_RESPONSE_1234567890"]
            return [b"\x7f" + payload[:1] + b"\x11"]

        conn = _LoopbackCanEcuConnection(on_isotp_rx=_ecu, pad_byte=0x55)
        events_seen: list[Any] = []
        logs_seen: list[Any] = []
        server = TransportBridgeServer(
            conn,
            bus_mode="raw_can",
            pad_byte=0x55,
            on_event=events_seen.append,
            on_log=logs_seen.append,
        )
        self.assertEqual(server.capabilities.bus_mode, "raw_can")
        self.assertEqual(server.capabilities.pad_byte, 0x55)
        self.assertTrue(server.capabilities.can_frames)
        self.assertFalse(server.capabilities.isotp_native)

        child_code = """
        import base64, json, sys

        hello = json.loads(sys.stdin.readline())
        assert hello["type"] == "hello"
        assert hello["bridge_version"] == 1
        assert hello["capabilities"]["bus_mode"] == "raw_can"
        assert hello["capabilities"]["pad_byte"] == 0x55

        def send(obj):
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

        def rpc(rid, op, params):
            send({"type": "rpc", "id": rid, "op": op, "params": params})
            reply = json.loads(sys.stdin.readline())
            assert reply["type"] == "reply" and reply["id"] == rid
            return reply

        sys.stderr.write(json.dumps({
            "ts": 1735450000.5,
            "level": "info",
            "msg": "Entering programming session",
            "fields": {"session": "0x02"},
        }) + "\\n")
        sys.stderr.flush()

        send({"type": "event", "event": "stage", "stage": "session", "point_of_no_return": False})

        r1 = rpc(1, "read_vbatt", {})
        assert r1["ok"] and abs(r1["volts"] - 12.6) < 1e-6

        # NRC 0x78 retry success
        r2 = rpc(2, "isotp_request", {
            "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
            "payload_b64": base64.b64encode(b"\\x10\\x02").decode("ascii"),
            "timeout_ms": 500, "handle_nrc78": True, "pending_timeout_s": 2.0, "max_pending": 5,
        })
        assert r2["ok"] and base64.b64decode(r2["data_b64"]) == b"\\x50\\x02"

        # Multi-frame request + multi-frame response
        big_req = b"\\x36\\x01" + bytes(range(24))
        r3 = rpc(3, "isotp_request", {
            "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
            "payload_b64": base64.b64encode(big_req).decode("ascii"),
            "timeout_ms": 1000,
        })
        assert r3["ok"]
        assert base64.b64decode(r3["data_b64"]) == b"\\x76\\x01OK_MULTIFRAME_RESPONSE_1234567890"

        # NRC 0x78 limit exceeded when max_pending=1
        r4 = rpc(4, "isotp_request", {
            "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
            "payload_b64": base64.b64encode(b"\\x10\\x02").decode("ascii"),
            "timeout_ms": 500, "handle_nrc78": True, "pending_timeout_s": 1.0, "max_pending": 1,
        })
        assert not r4["ok"] and r4["error_code"] == "nrc78_limit"

        send({"type": "event", "event": "progress", "done": 26, "total": 26, "unit": "bytes"})
        send({
            "type": "event", "event": "result",
            "ok": True, "ecu_modified": False, "summary": {"vbatt": r1["volts"]},
        })
        """
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "child_isotp.py", child_code)
            session = server.run_subprocess([sys.executable, str(script)])

        self.assertTrue(session.ok, msg=f"{session.outcome_kind}: {session.stderr_raw_lines}")
        self.assertEqual(session.returncode, 0)
        self.assertEqual(session.rpc_count, 4)
        self.assertIs(session.ecu_modified, False)
        self.assertFalse(session.point_of_no_return)
        self.assertEqual(len(logs_seen), 1)
        self.assertEqual(logs_seen[0].msg, "Entering programming session")
        self.assertEqual(len(events_seen), 3)
        self.assertIsInstance(events_seen[0], BridgeStageEvent)
        self.assertIsInstance(events_seen[1], BridgeProgressEvent)
        self.assertIsInstance(events_seen[2], BridgeResultEvent)

        # Verify session-level pad_byte 0x55 was applied on transmitted CAN frames.
        sf_frames = [data for _cid, data, _ext in conn.tx_frames if data[:3] == b"\x02\x10\x02"]
        self.assertTrue(sf_frames)
        self.assertEqual(sf_frames[0], b"\x02\x10\x02\x55\x55\x55\x55\x55")

    def test_bulk_session_normal_and_guaranteed_host_rollback_on_child_crash(self) -> None:
        conn = _StrictHwIsotpConnection()
        server = TransportBridgeServer(conn)
        self.assertEqual(server.capabilities.bus_mode, "hw_isotp")
        self.assertTrue(server.capabilities.isotp_native)
        self.assertFalse(server.capabilities.can_frames)
        self.assertTrue(server.capabilities.prog_voltage)

        # 1. Normal paired bulk enter -> atomic request -> bulk exit
        normal_code = """
        import base64, json, sys
        hello = json.loads(sys.stdin.readline())
        assert hello["capabilities"]["bus_mode"] == "hw_isotp"
        assert not hello["capabilities"]["can_frames"]
        assert hello["capabilities"]["isotp_native"]

        def rpc(rid, op, params):
            msg = {"type": "rpc", "id": rid, "op": op, "params": params}
            sys.stdout.write(json.dumps(msg) + "\\n")
            sys.stdout.flush()
            return json.loads(sys.stdin.readline())

        # Mode isolation: raw CAN must be rejected in hw_isotp mode.
        r_bad = rpc(1, "can_send", {"can_id": 0x7E0, "data_b64": "AQID"})
        assert not r_bad["ok"] and r_bad["error_code"] == "unsupported_mode"

        assert rpc(2, "isotp_bulk_begin", {})["ok"]
        # Nested begin is rejected.
        r_nested = rpc(3, "isotp_bulk_begin", {})
        assert not r_nested["ok"] and r_nested["error_code"] == "bulk_state_error"

        r_req = rpc(4, "isotp_request", {
            "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
            "payload_b64": base64.b64encode(b"\\x36\\x01\\xaa\\xbb").decode("ascii"),
            "timeout_ms": 500,
        })
        assert r_req["ok"] and base64.b64decode(r_req["data_b64"]) == b"\\x76\\x01\\xaa\\xbb"
        assert rpc(5, "isotp_bulk_end", {})["ok"]

        sys.stdout.write(json.dumps({
            "type": "event", "event": "result", "ok": True, "ecu_modified": True, "summary": {}
        }) + "\\n")
        sys.stdout.flush()
        """
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "bulk_ok.py", normal_code)
            res = server.run_subprocess([sys.executable, str(script)])

        self.assertTrue(res.ok, msg=str(res.stderr_raw_lines))
        self.assertIs(res.ecu_modified, True)
        self.assertEqual(conn.bulk_enters, 1)
        self.assertEqual(conn.bulk_exits, 1)
        self.assertFalse(conn.bulk_active)
        self.assertEqual(conn.atomic_requests, 1)

        # 2. Child enters bulk mode + enables Vprog, then hard-crashes via os._exit(99).
        crash_code = """
        import json, os, sys
        _ = json.loads(sys.stdin.readline())

        def rpc(rid, op, params):
            msg = {"type": "rpc", "id": rid, "op": op, "params": params}
            sys.stdout.write(json.dumps(msg) + "\\n")
            sys.stdout.flush()
            return json.loads(sys.stdin.readline())

        assert rpc(1, "set_prog_voltage", {"pin": 12, "voltage_mv": 12000})["ok"]
        assert rpc(2, "isotp_bulk_begin", {})["ok"]
        os._exit(99)
        """
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "bulk_crash.py", crash_code)
            crash_res = server.run_subprocess([sys.executable, str(script)])

        self.assertEqual(crash_res.returncode, 99)
        self.assertEqual(crash_res.outcome_kind, "crash")
        self.assertIsNone(crash_res.ecu_modified)
        self.assertEqual(conn.bulk_enters, 2)
        self.assertEqual(conn.bulk_exits, 2)
        self.assertFalse(conn.bulk_active)
        self.assertFalse(server.bulk_active)
        self.assertFalse(server.prog_voltage_active)
        self.assertEqual(conn.vprog_active_pins, {})
        self.assertIn(None, conn.disable_vprog_calls)

    def test_cancel_before_ponr_guarantees_single_reply_per_rpc_id(self) -> None:
        in_rpc = threading.Event()
        allow_finish = threading.Event()

        def _gate() -> None:
            in_rpc.set()
            allow_finish.wait(timeout=5.0)

        conn = _LoopbackCanEcuConnection(
            on_isotp_rx=lambda p: [bytes([p[0] + 0x40]) + p[1:]],
            on_tx_gate=_gate,
        )
        server = TransportBridgeServer(conn, bus_mode="raw_can")

        child_code = """
        import base64, json, sys

        hello = json.loads(sys.stdin.readline())
        assert hello["type"] == "hello"

        sys.stdout.write(json.dumps({
            "type": "event", "event": "stage", "stage": "read", "point_of_no_return": False
        }) + "\\n")
        sys.stdout.write(json.dumps({
            "type": "rpc", "id": 7, "op": "isotp_request",
            "params": {
                "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
                "payload_b64": base64.b64encode(b"\\x10\\x03").decode("ascii"),
                "timeout_ms": 1000,
            },
        }) + "\\n")
        sys.stdout.flush()

        # Host sends cancel while id=7 is in flight, then sends strictly one reply for id=7.
        seen_cancel = 0
        replies_for_7 = []
        while len(replies_for_7) == 0:
            msg = json.loads(sys.stdin.readline())
            if msg["type"] == "cancel":
                seen_cancel += 1
            elif msg["type"] == "reply" and msg["id"] == 7:
                replies_for_7.append(msg)

        assert seen_cancel == 1, f"expected 1 cancel, got {seen_cancel}"
        assert len(replies_for_7) == 1
        assert replies_for_7[0]["ok"] is True
        assert base64.b64decode(replies_for_7[0]["data_b64"]) == b"\\x50\\x03"

        sys.stdout.write(json.dumps({
            "type": "event", "event": "result",
            "ok": False, "ecu_modified": False,
            "error_code": "cancelled", "error": "cancelled before PONR", "summary": {},
        }) + "\\n")
        sys.stdout.flush()
        sys.exit(130)
        """

        def _cancel_worker() -> None:
            self.assertTrue(in_rpc.wait(timeout=5.0))
            self.assertTrue(server.request_cancel())
            # Second cancel call is idempotent and does not emit a duplicate wire line.
            self.assertTrue(server.request_cancel())
            allow_finish.set()

        canceller = threading.Thread(target=_cancel_worker, daemon=True)
        canceller.start()
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "cancel_child.py", child_code)
            session = server.run_subprocess([sys.executable, str(script)])
        canceller.join(timeout=5.0)

        self.assertEqual(session.returncode, 130)
        self.assertEqual(session.outcome_kind, "cancelled")
        self.assertTrue(session.cancel_requested)
        self.assertTrue(session.cancel_sent)
        self.assertFalse(session.point_of_no_return)
        self.assertIs(session.ecu_modified, False)
        self.assertEqual(session.rpc_count, 1)

    def test_cancel_suppressed_after_ponr_and_latches_monotonically(self) -> None:
        in_write_rpc = threading.Event()
        allow_write = threading.Event()

        def _gate() -> None:
            in_write_rpc.set()
            allow_write.wait(timeout=5.0)

        conn = _LoopbackCanEcuConnection(
            on_isotp_rx=lambda p: [bytes([p[0] + 0x40]) + p[1:]],
            on_tx_gate=_gate,
        )
        server = TransportBridgeServer(conn, bus_mode="raw_can")
        cancel_results: list[bool] = []

        child_code = """
        import base64, json, sys
        _ = json.loads(sys.stdin.readline())

        sys.stdout.write(json.dumps({
            "type": "event", "event": "stage", "stage": "erase", "point_of_no_return": True
        }) + "\\n")
        sys.stdout.write(json.dumps({
            "type": "event", "event": "stage", "stage": "verify", "point_of_no_return": False
        }) + "\\n")
        sys.stdout.write(json.dumps({
            "type": "rpc", "id": 1, "op": "isotp_request",
            "params": {
                "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
                "payload_b64": base64.b64encode(b"\\x37").decode("ascii"),
                "timeout_ms": 1000,
            },
        }) + "\\n")
        sys.stdout.flush()

        msg = json.loads(sys.stdin.readline())
        assert msg["type"] == "reply" and msg["id"] == 1 and msg["ok"], f"unexpected: {msg}"

        sys.stdout.write(json.dumps({
            "type": "event", "event": "result",
            "ok": True, "ecu_modified": True, "summary": {},
        }) + "\\n")
        sys.stdout.flush()
        """

        def _cancel_after_ponr() -> None:
            self.assertTrue(in_write_rpc.wait(timeout=5.0))
            cancel_results.append(server.request_cancel())
            allow_write.set()

        t = threading.Thread(target=_cancel_after_ponr, daemon=True)
        t.start()
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "ponr_child.py", child_code)
            session = server.run_subprocess([sys.executable, str(script)])
        t.join(timeout=5.0)

        self.assertEqual(cancel_results, [False])
        self.assertTrue(session.ok, msg=str(session.stderr_raw_lines))
        self.assertTrue(session.point_of_no_return)
        self.assertFalse(session.cancel_sent)
        self.assertIs(session.ecu_modified, True)

    def test_non_json_stderr_argparse_exit_2_and_large_stderr_no_deadlock(self) -> None:
        conn = _LoopbackCanEcuConnection()
        server = TransportBridgeServer(conn, bus_mode="raw_can")

        # 1. Real argparse error on exit code 2 without reading hello.
        argparse_code = """
        import argparse
        p = argparse.ArgumentParser(prog="mock-flasher")
        p.add_argument("--protocol", required=True)
        p.parse_args([])
        """
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "arg_err.py", argparse_code)
            res = server.run_subprocess([sys.executable, str(script)])

        self.assertEqual(res.returncode, 2)
        self.assertEqual(res.outcome_kind, "invalid_args")
        self.assertFalse(res.ok)
        self.assertIsNone(res.ecu_modified)
        self.assertEqual(res.stderr_logs, ())
        self.assertTrue(any("--protocol" in line for line in res.stderr_raw_lines))

        # 2. Large stderr burst (512 KiB) mixed with JSON logs and warnings + exit 0.
        burst_code = """
        import json, sys
        _ = json.loads(sys.stdin.readline())
        for i in range(400):
            sys.stderr.write(f"warning line {i}: " + ("x" * 1024) + "\\n")
        sys.stderr.write(json.dumps({
            "ts": 100.0, "level": "info", "msg": "burst complete", "fields": {"count": 400}
        }) + "\\n")
        sys.stderr.flush()
        sys.stdout.write(json.dumps({"type": "rpc", "id": 1, "op": "flush", "params": {}}) + "\\n")
        sys.stdout.flush()
        assert json.loads(sys.stdin.readline())["ok"]
        sys.stdout.write(json.dumps({
            "type": "event", "event": "result", "ok": True, "ecu_modified": False, "summary": {}
        }) + "\\n")
        sys.stdout.flush()
        """
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "stderr_burst.py", burst_code)
            res2 = server.run_subprocess([sys.executable, str(script)])

        self.assertTrue(res2.ok)
        self.assertEqual(res2.outcome_kind, "ok")
        self.assertEqual(len(res2.stderr_raw_lines), 400)
        self.assertEqual(len(res2.stderr_logs), 1)
        self.assertEqual(res2.stderr_logs[0].msg, "burst complete")

    def test_kline_subprocess_end_to_end(self) -> None:
        conn = _StrictKlineConnection()
        server = TransportBridgeServer(conn)
        self.assertEqual(server.capabilities.bus_mode, "kline")
        self.assertTrue(server.capabilities.kline_bytes)
        self.assertIsNone(server.capabilities.pad_byte)

        child_code = """
        import base64, json, sys
        hello = json.loads(sys.stdin.readline())
        assert hello["capabilities"]["bus_mode"] == "kline"
        assert hello["capabilities"]["kline_bytes"] is True
        assert hello["capabilities"]["pad_byte"] is None

        def rpc(rid, op, params):
            msg = {"type": "rpc", "id": rid, "op": op, "params": params}
            sys.stdout.write(json.dumps(msg) + "\\n")
            sys.stdout.flush()
            return json.loads(sys.stdin.readline())

        assert rpc(1, "kline_set_baudrate", {"baudrate": 10400})["ok"]
        fi_req = base64.b64encode(b"\\x81\\x10\\xf1\\x81").decode()
        r_fi = rpc(2, "kline_fast_init", {"request_b64": fi_req})
        assert r_fi["ok"] and base64.b64decode(r_fi["data_b64"]) == b"\\xc1\\xe9\\x8f"
        r_5b = rpc(3, "kline_five_baud_init", {"address": 0x33})
        assert r_5b["ok"] and base64.b64decode(r_5b["data_b64"]) == b"\\xe9\\x8f"
        wr_b64 = base64.b64encode(b"\\x01\\x02\\x03").decode()
        r_wr = rpc(4, "kline_write", {"data_b64": wr_b64, "strip_echo": False})
        assert r_wr["ok"] and r_wr["written"] == 3
        r_rd = rpc(5, "kline_read", {"size": 3, "timeout_ms": 200})
        assert r_rd["ok"] and base64.b64decode(r_rd["data_b64"]) == b"\\x03\\x02\\x01"
        r_bad = rpc(6, "isotp_request", {
            "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
            "payload_b64": "EAM=", "timeout_ms": 100,
        })
        assert not r_bad["ok"] and r_bad["error_code"] == "unsupported_mode"
        sys.stdout.write(json.dumps({
            "type": "event", "event": "result", "ok": True, "ecu_modified": False, "summary": {}
        }) + "\\n")
        sys.stdout.flush()
        """
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "kline_child.py", child_code)
            session = server.run_subprocess([sys.executable, str(script)])

        self.assertTrue(session.ok, msg=str(session.stderr_raw_lines))
        self.assertEqual(conn.baudrate, 10400)
        self.assertEqual(conn.five_baud_addrs, [0x33])
        self.assertEqual(conn.writes, [(b"\x01\x02\x03", False)])

    def test_duplicate_rpc_id_and_oversized_stdout_line_fail_closed(self) -> None:
        conn = _LoopbackCanEcuConnection()
        server = TransportBridgeServer(conn, bus_mode="raw_can", max_line_bytes=256)
        stdin_buf = io.BytesIO()
        stdout_buf = io.BytesIO(
            encode_json_line({"type": "rpc", "id": 1, "op": "flush", "params": {}})
            + encode_json_line({"type": "rpc", "id": 1, "op": "flush", "params": {}})
            + (b"{" + b"a" * 400 + b"}\n")
        )
        session = server.serve_streams(stdin_buf, stdout_buf)
        self.assertEqual(session.outcome_kind, "protocol_error")
        self.assertEqual(session.rpc_count, 1)
        self.assertEqual(len(session.protocol_errors), 2)
        msgs = [json.loads(line.decode("utf-8")) for line in stdin_buf.getvalue().splitlines()]
        replies = [m for m in msgs if m["type"] == "reply"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["id"], 1)

    def test_constructor_rejects_mismatched_bus_mode_and_invalid_pad_byte(self) -> None:
        hw_conn = _StrictHwIsotpConnection()
        with self.assertRaises(ValueError):
            TransportBridgeServer(hw_conn, bus_mode="raw_can")
        kline_conn = _StrictKlineConnection()
        with self.assertRaises(ValueError):
            TransportBridgeServer(kline_conn, bus_mode="raw_can")
        with self.assertRaises(ValueError):
            TransportBridgeServer(kline_conn, pad_byte=0)
        can_conn = _LoopbackCanEcuConnection()
        with self.assertRaises(ValueError):
            TransportBridgeServer(can_conn, bus_mode="hw_isotp")
        with self.assertRaises(ValueError):
            TransportBridgeServer(can_conn, pad_byte=300)

    def test_isotp_send_and_recv_over_raw_can_with_29bit_extended_id(self) -> None:
        tx_id = 0x18DA10F1
        rx_id = 0x18DAF110
        conn = _LoopbackCanEcuConnection(
            on_isotp_rx=lambda p: [b"\x62" + p[1:] + b"EXT29"],
            tx_id=tx_id,
            rx_id=rx_id,
            extended_id=True,
        )
        server = TransportBridgeServer(conn, bus_mode="raw_can")
        r_send = server.dispatch_rpc(
            BridgeRpcRequest(
                id=1,
                op="isotp_send",
                params={
                    "tx_id": tx_id,
                    "rx_id": rx_id,
                    "extended_id": True,
                    "payload_b64": base64.b64encode(b"\x22\xf1\x90").decode("ascii"),
                    "timeout_ms": 500,
                },
            )
        )
        self.assertTrue(r_send.ok)
        r_recv = server.dispatch_rpc(
            BridgeRpcRequest(
                id=2,
                op="isotp_recv",
                params={"tx_id": tx_id, "rx_id": rx_id, "extended_id": True, "timeout_ms": 500},
            )
        )
        self.assertTrue(r_recv.ok)
        self.assertEqual(base64.b64decode(r_recv.result["data_b64"]), b"\x62\xf1\x90EXT29")
        self.assertTrue(all(ext for _cid, _data, ext in conn.tx_frames))

    def test_transport_error_mapped_to_transport_error_code(self) -> None:
        class _FailingCanConn(_LoopbackCanEcuConnection):
            def send_frame(self, *args: Any, **kwargs: Any) -> None:
                raise TransportError("USB disconnected")

        server = TransportBridgeServer(_FailingCanConn(), bus_mode="raw_can")
        reply = server.dispatch_rpc(
            BridgeRpcRequest(
                id=1,
                op="can_send",
                params={"can_id": 0x7E0, "data_b64": "AQID"},
            )
        )
        self.assertFalse(reply.ok)
        self.assertEqual(reply.error_code, "transport_error")
        self.assertIn("USB disconnected", reply.error)

    def test_encode_flow_control_helper_smoke(self) -> None:
        # Sanity check ISO-TP helper compatibility alongside bridge tests.
        fc = encode_flow_control(pad_byte=0x55)
        self.assertEqual(len(fc), 8)

    def test_prog_voltage_error_still_triggers_fail_closed_rollback(self) -> None:
        class _FailOnSetVprogConn(_StrictHwIsotpConnection):
            def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
                super().set_programming_voltage(pin, voltage_mv)
                raise TransportError("USB glitch after energizing Vprog")

        conn = _FailOnSetVprogConn()
        server = TransportBridgeServer(conn)
        reply = server.dispatch_rpc(
            BridgeRpcRequest(id=1, op="set_prog_voltage", params={"pin": 12, "voltage_mv": 12000})
        )
        self.assertFalse(reply.ok)
        self.assertEqual(reply.error_code, "transport_error")
        self.assertTrue(server.prog_voltage_active)
        self.assertEqual(server.rollback(), ())
        self.assertFalse(server.prog_voltage_active)
        self.assertEqual(conn.disable_vprog_calls, [None])

    def test_reused_hw_isotp_server_marks_rx_dirty_and_flushes_on_next_session(self) -> None:
        conn = _StrictHwIsotpConnection()
        server = TransportBridgeServer(conn)
        req = encode_json_line(
            {
                "type": "rpc",
                "id": 1,
                "op": "isotp_request",
                "params": {
                    "tx_id": 0x7E0,
                    "rx_id": 0x7E8,
                    "extended_id": False,
                    "payload_b64": base64.b64encode(b"\x10\x03").decode("ascii"),
                    "timeout_ms": 500,
                },
            }
        )
        s1 = server.serve_streams(io.BytesIO(), io.BytesIO(req))
        self.assertTrue(s1.ok)
        self.assertEqual(conn.flush_calls, 1)
        # Second session on the same server must flush HW RX again before first request.
        s2 = server.serve_streams(io.BytesIO(), io.BytesIO(req))
        self.assertTrue(s2.ok)
        self.assertEqual(conn.flush_calls, 2)

    def test_stderr_non_standard_nan_infinity_degrades_to_raw_line(self) -> None:
        entry = parse_stderr_line('{"ts":1.0,"level":"info","msg":"x","fields":{"v":Infinity}}')
        self.assertIsInstance(entry, BridgeRawStderrLine)
        entry_nan = parse_stderr_line('{"ts":NaN,"level":"info","msg":"x"}')
        self.assertIsInstance(entry_nan, BridgeRawStderrLine)

    def test_readline_bounded_accepts_exact_max_crlf_and_rejects_overflow_without_eating_next(
        self,
    ) -> None:
        exact_crlf = (b"a" * 16) + b"\r\n" + b"next\n"
        stream = io.BytesIO(exact_crlf)
        line1, ov1 = _readline_bounded(stream, 16)
        self.assertFalse(ov1)
        self.assertEqual(line1, (b"a" * 16) + b"\r\n")
        line2, ov2 = _readline_bounded(stream, 16)
        self.assertFalse(ov2)
        self.assertEqual(line2, b"next\n")

        over_lf = (b"b" * 17) + b"\n" + b"after\n"
        stream2 = io.BytesIO(over_lf)
        ov_line, is_ov = _readline_bounded(stream2, 16)
        self.assertTrue(is_ov)
        self.assertEqual(ov_line, b"b" * 16)
        after_line, after_ov = _readline_bounded(stream2, 16)
        self.assertFalse(after_ov)
        self.assertEqual(after_line, b"after\n")

    def test_isotp_request_hw_send_timeout_and_atomic_nrc78_override_bypass(self) -> None:
        class _AtomicNrc78Conn(_StrictHwIsotpConnection):
            def __init__(self) -> None:
                super().__init__()
                self.send_timeouts: list[float] = []
                self.atomic_calls = 0
                self.queued_resps: deque[bytes] = deque()

            @property
            def prefers_atomic_isotp_request(self) -> bool:
                return True

            @property
            def handles_nrc78_in_atomic_request(self) -> bool:
                return True

            def send_isotp(
                self,
                tx_id: int,
                payload: bytes,
                *,
                is_extended_id: bool = False,
                timeout_s: float = 1.0,
            ) -> None:
                del tx_id, payload, is_extended_id
                self.send_timeouts.append(timeout_s)

            def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
                del rx_id, timeout_s
                return self.queued_resps.popleft() if self.queued_resps else None

            def request_isotp(
                self,
                tx_id: int,
                rx_id: int,
                payload: bytes,
                *,
                is_extended_id: bool = False,
                timeout_s: float = 2.0,
            ) -> bytes:
                del tx_id, rx_id, is_extended_id, timeout_s
                self.atomic_calls += 1
                return bytes([payload[0] + 0x40]) + payload[1:]

        conn = _AtomicNrc78Conn()
        client = IsoTpRequestClient(conn, tx_id=0x7E0, rx_id=0x7E8, use_hardware_isotp=True)
        # Default NRC78 tuning (max_pending=10, pending_timeout_s=5.0) keeps atomic fast path.
        self.assertEqual(client.request(b"\x10\x03", timeout_s=2.5), b"\x50\x03")
        self.assertEqual(conn.atomic_calls, 1)
        self.assertEqual(conn.send_timeouts, [])

        # Custom max_pending=0 bypasses atomic path, enforces limit, and passes send timeout_s.
        conn.queued_resps.append(b"\x7f\x10\x78")
        with self.assertRaises(NegativeResponseError) as ctx:
            client.request(b"\x10\x03", timeout_s=3.5, max_pending=0)
        self.assertEqual(ctx.exception.nrc, 0x78)
        self.assertEqual(conn.atomic_calls, 1)
        self.assertEqual(conn.send_timeouts, [3.5])

        # Custom pending_timeout_s != 5.0 also bypasses atomic path.
        conn.queued_resps.extend([b"\x7f\x10\x78", b"\x50\x03"])
        self.assertEqual(
            client.request(b"\x10\x03", timeout_s=2.0, pending_timeout_s=1.0),
            b"\x50\x03",
        )
        self.assertEqual(conn.atomic_calls, 1)
        self.assertEqual(conn.send_timeouts, [3.5, 2.0])


class StandaloneBridgeCliTest(unittest.TestCase):
    def test_cli_drives_mock_subprocess_over_stdio_end_to_end(self) -> None:
        mock_flasher = """
        import base64, json, sys

        hello = json.loads(sys.stdin.readline())
        assert hello["type"] == "hello"
        assert hello["capabilities"]["bus_mode"] == "hw_isotp"
        assert hello["capabilities"]["pad_byte"] == 0xAA

        def rpc(rid, op, params):
            msg = {"type": "rpc", "id": rid, "op": op, "params": params}
            sys.stdout.write(json.dumps(msg) + "\\n")
            sys.stdout.flush()
            return json.loads(sys.stdin.readline())

        sys.stderr.write(json.dumps({
            "ts": 1.0,
            "level": "info",
            "msg": "mock flasher started",
            "fields": {"arg": sys.argv[1]},
        }) + "\\n")
        sys.stderr.flush()

        assert rpc(1, "isotp_bulk_begin", {})["ok"]
        r = rpc(2, "isotp_request", {
            "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
            "payload_b64": base64.b64encode(b"\\x22\\xf1\\x90").decode("ascii"),
            "timeout_ms": 500,
        })
        assert r["ok"] and base64.b64decode(r["data_b64"]) == b"\\x22\\xf1\\x90"
        assert rpc(3, "isotp_bulk_end", {})["ok"]
        vb = rpc(4, "read_vbatt", {})
        assert vb["ok"] and abs(vb["volts"] - 12.6) < 1e-6

        sys.stdout.write(json.dumps({
            "type": "event", "event": "stage", "stage": "read", "point_of_no_return": False
        }) + "\\n")
        sys.stdout.write(json.dumps({
            "type": "event", "event": "result",
            "ok": True, "ecu_modified": False, "summary": {"vbatt": vb["volts"]},
        }) + "\\n")
        sys.stdout.flush()
        """
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "mock_flasher.py", mock_flasher)
            rc = run_bridge_cli(
                [
                    "--adapter",
                    "loopback",
                    "--bus-mode",
                    "hw_isotp",
                    "--pad-byte",
                    "0xAA",
                    "--json-events",
                    "--",
                    sys.executable,
                    str(script),
                    "--protocol=demo",
                ],
                stdout=out_buf,
                stderr=err_buf,
                install_signal_handlers=False,
            )

        self.assertEqual(rc, 0, msg=err_buf.getvalue())
        json_events = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(json_events), 2)
        self.assertEqual(json_events[0]["event"], "stage")
        self.assertEqual(json_events[1]["event"], "result")
        self.assertIs(json_events[1]["ecu_modified"], False)
        self.assertIn("mock flasher started", err_buf.getvalue())

    def test_cli_module_execution_list_adapters_and_error_codes(self) -> None:
        list_out = io.StringIO()
        list_err = io.StringIO()
        self.assertEqual(
            run_bridge_cli(["--list-adapters"], stdout=list_out, stderr=list_err),
            0,
        )
        providers = json.loads(list_out.getvalue())
        self.assertTrue(any(p["provider_id"] == "loopback" for p in providers))

        # Missing child command -> exit 2
        missing_err = io.StringIO()
        self.assertEqual(
            run_bridge_cli(["--adapter", "loopback"], stdout=io.StringIO(), stderr=missing_err),
            2,
        )
        self.assertIn("--", missing_err.getvalue())

        # Invalid pad byte -> exit 2
        bad_pad_err = io.StringIO()
        self.assertEqual(
            run_bridge_cli(
                ["--adapter", "loopback", "--pad-byte", "999", "--", sys.executable, "-c", "pass"],
                stdout=io.StringIO(),
                stderr=bad_pad_err,
            ),
            2,
        )

        # Subprocess invocation of `python -m nulz_studio_sdk.transport_bridge_cli`
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "nulz_studio_sdk.transport_bridge_cli",
                "--adapter",
                "loopback",
                "--bus-mode",
                "raw_can",
                "--json-events",
                "--",
                sys.executable,
                "-c",
                (
                    "import json, sys; "
                    "h = json.loads(sys.stdin.readline()); "
                    "assert h['capabilities']['bus_mode'] == 'raw_can'; "
                    "sys.stdout.write(json.dumps({'type':'rpc','id':1,'op':'can_send',"
                    "'params':{'can_id':0x123,'data_b64':'AQID'}}) + '\\n'); sys.stdout.flush(); "
                    "assert json.loads(sys.stdin.readline())['ok']; "
                    "sys.stdout.write(json.dumps({'type':'rpc','id':2,'op':'can_recv',"
                    "'params':{'timeout_ms':10}}) + '\\n'); sys.stdout.flush(); "
                    "r = json.loads(sys.stdin.readline()); "
                    "assert r['ok'] and r['frame']['can_id'] == 0x123; "
                    "sys.stdout.write(json.dumps({'type':'event','event':'result','ok':True,"
                    "'ecu_modified':False,'summary':{}}) + '\\n'); sys.stdout.flush()"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["ok"])

    def test_cli_drives_real_pyz_zipapp_end_to_end(self) -> None:
        main_src = textwrap.dedent(
            """
            import base64, json, sys

            hello = json.loads(sys.stdin.readline())
            assert hello["bridge_version"] == 1
            assert hello["capabilities"]["bus_mode"] == "hw_isotp"

            sys.stdout.write(json.dumps({
                "type": "rpc", "id": 1, "op": "isotp_request",
                "params": {
                    "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
                    "payload_b64": base64.b64encode(b"\\x10\\x03").decode("ascii"),
                    "timeout_ms": 500,
                },
            }) + "\\n")
            sys.stdout.flush()
            reply = json.loads(sys.stdin.readline())
            assert reply["ok"] and base64.b64decode(reply["data_b64"]) == b"\\x10\\x03"

            sys.stdout.write(json.dumps({
                "type": "event", "event": "result",
                "ok": True, "ecu_modified": False, "summary": {"zipapp": True},
            }) + "\\n")
            sys.stdout.flush()
            """
        )
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "app"
            src_dir.mkdir()
            (src_dir / "__main__.py").write_text(main_src, encoding="utf-8")
            pyz_path = Path(td) / "mock-flasher.pyz"
            zipapp.create_archive(src_dir, pyz_path)
            rc = run_bridge_cli(
                [
                    "--adapter",
                    "loopback",
                    "--bus-mode",
                    "hw_isotp",
                    "--json-events",
                    "--",
                    sys.executable,
                    str(pyz_path),
                ],
                stdout=out_buf,
                stderr=err_buf,
                install_signal_handlers=False,
            )
        self.assertEqual(rc, 0, msg=err_buf.getvalue())
        ev = json.loads(out_buf.getvalue().strip())
        self.assertTrue(ev["ok"])
        self.assertTrue(ev["summary"]["zipapp"])

    def test_cli_propagates_pad_byte_rejects_conflicts_and_fails_on_result_ok_false(self) -> None:
        captured_cfgs: list[TransportConfig] = []

        class _SpyProvider(TransportProvider):
            provider_id = "spy"
            display_name = "Spy Adapter"

            def supported_interfaces(self) -> tuple[str, ...]:
                return ("can", "iso15765", "iso14230")

            def open(self, config: TransportConfig) -> TransportConnection:
                captured_cfgs.append(config)
                conn = LoopbackTransportConnection(config)
                conn.open()
                return conn

        reg = TransportRegistry((_SpyProvider(),))

        # 1. --pad-byte is rejected with --bus-mode kline BEFORE opening adapter.
        err_kline = io.StringIO()
        rc_kline = run_bridge_cli(
            [
                "--adapter",
                "spy",
                "--bus-mode",
                "kline",
                "--pad-byte",
                "0x00",
                "--",
                sys.executable,
                "-c",
                "pass",
            ],
            registry=reg,
            stdout=io.StringIO(),
            stderr=err_kline,
            install_signal_handlers=False,
        )
        self.assertEqual(rc_kline, 2)
        self.assertEqual(captured_cfgs, [])

        # 2. Conflicting --interface can --bus-mode kline fails closed BEFORE opening adapter.
        err_conflict = io.StringIO()
        rc_conflict = run_bridge_cli(
            [
                "--adapter",
                "spy",
                "--interface",
                "can",
                "--bus-mode",
                "kline",
                "--",
                sys.executable,
                "-c",
                "pass",
            ],
            registry=reg,
            stdout=io.StringIO(),
            stderr=err_conflict,
            install_signal_handlers=False,
        )
        self.assertEqual(rc_conflict, 2)
        self.assertIn("conflicts", err_conflict.getvalue())
        self.assertEqual(captured_cfgs, [])

        # 3. --pad-byte is passed into TransportConfig.options before open() in hw_isotp mode.
        rc_pad = run_bridge_cli(
            [
                "--adapter",
                "spy",
                "--bus-mode",
                "hw_isotp",
                "--pad-byte",
                "0x55",
                "--",
                sys.executable,
                "-c",
                (
                    "import json, sys; "
                    "h = json.loads(sys.stdin.readline()); "
                    "assert h['capabilities']['pad_byte'] == 0x55; "
                    "sys.stdout.write(json.dumps({'type':'event','event':'result','ok':True,"
                    "'ecu_modified':False,'summary':{}}) + '\\n'); sys.stdout.flush()"
                ),
            ],
            registry=reg,
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            install_signal_handlers=False,
        )
        self.assertEqual(rc_pad, 0)
        self.assertEqual(len(captured_cfgs), 1)
        self.assertIs(captured_cfgs[0].option("pad_frame"), True)
        self.assertEqual(captured_cfgs[0].option("pad_byte"), 0x55)

        # 4. Child exiting 0 with result.ok=false returns non-zero exit code 1 from CLI.
        err_fail = io.StringIO()
        rc_fail = run_bridge_cli(
            [
                "--adapter",
                "loopback",
                "--",
                sys.executable,
                "-c",
                (
                    "import json, sys; _ = json.loads(sys.stdin.readline()); "
                    "sys.stdout.write(json.dumps({'type':'event','event':'result','ok':False,"
                    "'ecu_modified':False,'error_code':'ecu_rejected','error':'seed denied',"
                    "'summary':{}}) + '\\n'); sys.stdout.flush()"
                ),
            ],
            stdout=io.StringIO(),
            stderr=err_fail,
            install_signal_handlers=False,
        )
        self.assertEqual(rc_fail, 1)
        self.assertIn("seed denied", err_fail.getvalue())

    @unittest.skipIf(sys.platform == "win32", "POSIX process-group SIGINT isolation test")
    def test_cli_sigint_after_ponr_does_not_kill_child_or_deadlock(self) -> None:
        if sys.platform == "win32":
            return
        child_src = textwrap.dedent(
            """
            import json, sys, time
            _ = json.loads(sys.stdin.readline())
            sys.stdout.write(json.dumps({
                "type": "event", "event": "stage",
                "stage": "erase_flash", "point_of_no_return": True,
            }) + "\\n")
            sys.stdout.flush()
            time.sleep(0.5)
            sys.stdout.write(json.dumps({
                "type": "event", "event": "result",
                "ok": True, "ecu_modified": True, "summary": {"survived_sigint": True},
            }) + "\\n")
            sys.stdout.flush()
            """
        )
        with tempfile.TemporaryDirectory() as td:
            script = _write_child_script(Path(td), "ponr_sigint.py", child_src)
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "nulz_studio_sdk.transport_bridge_cli",
                    "--adapter",
                    "loopback",
                    "--json-events",
                    "--",
                    sys.executable,
                    str(script),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert proc.stdout is not None and proc.stderr is not None
            first_line = proc.stdout.readline()
            first_ev = json.loads(first_line)
            self.assertEqual(first_ev["event"], "stage")
            self.assertTrue(first_ev["point_of_no_return"])

            # Send SIGINT to the bridge's entire process group (simulating terminal Ctrl+C).
            os.killpg(proc.pid, signal.SIGINT)
            rest_out, err_out = proc.communicate(timeout=10)

        self.assertEqual(proc.returncode, 0, msg=err_out)
        self.assertIn("cancel suppressed to protect ECU", err_out)
        result_ev = json.loads(rest_out.strip())
        self.assertTrue(result_ev["ok"])
        self.assertIs(result_ev["ecu_modified"], True)
        self.assertTrue(result_ev["summary"]["survived_sigint"])

    def test_loopback_connection_close_resets_state(self) -> None:
        conn = LoopbackTransportConnection(
            TransportConfig(provider_id="loopback", interface="can", channel="lb0", protocol="can")
        )
        conn.open()
        conn.set_programming_voltage(12, 12000)
        conn.close()
        self.assertFalse(conn.is_open)
        with self.assertRaises(TransportError):
            conn.read_battery_voltage()


if __name__ == "__main__":
    unittest.main()
