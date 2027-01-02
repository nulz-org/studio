"""Host-side integration tests for TransportBridgeServer with nulz transport adapters."""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import nulz_studio_sdk as sdk
from nulz_studio_sdk.transport_bridge import VALID_BRIDGE_OPS, BridgeRpcRequest

from nulz.transport import (
    J2534Connection,
    PythonCanConnection,
    SerialKlineConnection,
    Sm2Connection,
    TransportBridgeServer,
    TransportConfig,
    default_transport_registry,
)
from nulz.transport.bridge_cli import main as studio_bridge_cli_main
from nulz.transport.gs_usb_connection import GsUsbConnection
from nulz.transport.j2534_defs import (
    J2534_ERR_BUFFER_EMPTY,
    J2534_PROTOCOL_ISO15765,
    J2534_STATUS_NOERROR,
)

ROOT = Path(__file__).resolve().parents[1]


class _FakeSm2IsoTpChannel:
    def __init__(self, *, mode: str, bus_idx: int = 0) -> None:
        self.mode = mode
        self.bus_idx = bus_idx
        self.flushed = 0
        self.sent: list[bytes] = []
        self.requests: list[bytes] = []

    def flush(self) -> None:
        self.flushed += 1

    def send_pdu(self, payload: bytes, *, timeout_s: float = 1.0) -> None:
        del timeout_s
        self.sent.append(bytes(payload))

    def recv_pdu(self, *, timeout_s: float = 1.0) -> bytes:
        del timeout_s
        last = self.sent[-1] if self.sent else b"\x10\x03"
        return bytes([last[0] + 0x40]) + last[1:]

    def request(self, payload: bytes, *, timeout_s: float = 2.0) -> bytes:
        del timeout_s
        self.requests.append(bytes(payload))
        return bytes([payload[0] + 0x40]) + payload[1:]


class _FakeSm2Device:
    def __init__(self) -> None:
        self.opened_modes: list[str] = []
        self.opened_pairs: list[tuple[int, int, bool, int]] = []
        self.vprog_calls: list[tuple[str, int | None, int | None]] = []
        self.can_sent: list[Any] = []
        self.closed = False

    def configure_can(self, **_kwargs: Any) -> int:
        return 0

    def send_can_frames(
        self, bus_idx: int, frames: list[Any], *, timeout_s: float = 0.5
    ) -> list[Any]:
        del bus_idx, timeout_s
        self.can_sent.extend(frames)
        return []

    def poll_can_frames(self, bus_idx: int, *, timeout_s: float = 0.1) -> list[Any]:
        del bus_idx, timeout_s
        return []

    def open_isotp(
        self,
        *,
        tx_id: int,
        rx_id: int,
        is_extended_id: bool = False,
        pad_byte: int = 0x00,
        mode: str = "j2534_hw_fc",
        **_kwargs: Any,
    ) -> _FakeSm2IsoTpChannel:
        self.opened_modes.append(mode)
        self.opened_pairs.append((tx_id, rx_id, is_extended_id, pad_byte))
        return _FakeSm2IsoTpChannel(mode=mode, bus_idx=0)

    def read_vbatt(self) -> float:
        return 12.75

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        self.vprog_calls.append(("set", pin, voltage_mv))

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        self.vprog_calls.append(("disable", pin, None))

    def close(self) -> None:
        self.closed = True


class _FakeJ2534Api:
    def __init__(self) -> None:
        self.filters: list[tuple[int, bytes, bytes]] = []
        self.written: list[bytes] = []
        self.rx_queue: list[bytes] = []
        self._next_fid = 1

    def PassThruOpen(self, _name: Any, dev_id_ptr: Any) -> int:
        dev_id_ptr._obj.value = 1
        return J2534_STATUS_NOERROR

    def PassThruClose(self, _dev_id: int) -> int:
        return J2534_STATUS_NOERROR

    def PassThruConnect(
        self, _dev_id: int, _proto: int, _flags: int, _baud: int, ch_id_ptr: Any
    ) -> int:
        ch_id_ptr._obj.value = 10
        return J2534_STATUS_NOERROR

    def PassThruDisconnect(self, _ch_id: int) -> int:
        return J2534_STATUS_NOERROR

    def PassThruStartMsgFilter(
        self, _ch_id: int, filter_type: int, _mask: Any, pattern: Any, fc: Any, fid_ptr: Any
    ) -> int:
        pat = bytes(pattern._obj.Data[: pattern._obj.DataSize])
        fc_bytes = bytes(fc._obj.Data[: fc._obj.DataSize]) if fc is not None else b""
        self.filters.append((filter_type, pat, fc_bytes))
        fid_ptr._obj.value = self._next_fid
        self._next_fid += 1
        return J2534_STATUS_NOERROR

    def PassThruWriteMsgs(self, _ch_id: int, msg_ptr: Any, _num_ptr: Any, _timeout: int) -> int:
        raw = bytes(msg_ptr._obj.Data[: msg_ptr._obj.DataSize])
        self.written.append(raw)
        # Queue an ISO15765 response on 0x7E8 for 0x7E0 requests.
        if len(raw) > 4:
            payload = raw[4:]
            self.rx_queue.append(b"\x00\x00\x07\xe8" + bytes([payload[0] + 0x40]) + payload[1:])
        return J2534_STATUS_NOERROR

    def PassThruReadMsgs(self, _ch_id: int, msg_ptr: Any, num_ptr: Any, _timeout: int) -> int:
        if not self.rx_queue:
            num_ptr._obj.value = 0
            return J2534_ERR_BUFFER_EMPTY
        raw = self.rx_queue.pop(0)
        msg = msg_ptr._obj
        msg.ProtocolID = J2534_PROTOCOL_ISO15765
        msg.RxStatus = 0
        msg.DataSize = len(raw)
        for idx, b in enumerate(raw):
            msg.Data[idx] = b
        num_ptr._obj.value = 1
        return J2534_STATUS_NOERROR

    def PassThruIoctl(self, _handle: int, ioctl_id: int, _inp: Any, outp: Any) -> int:
        if ioctl_id == 0x03 and outp is not None:  # READ_VBATT
            outp._obj.value = 12_450
        return J2534_STATUS_NOERROR


class _FakeSerialPort:
    def __init__(self) -> None:
        self.baudrate = 4800
        self.timeout: float | None = 0.2
        self.break_condition = False
        self.buf = bytearray()
        self.closed = False

    def reset_input_buffer(self) -> None:
        self.buf.clear()

    def reset_output_buffer(self) -> None:
        return None

    def flush(self) -> None:
        return None

    def write(self, data: bytes) -> int:
        # Echo TX bytes then append a response byte.
        self.buf.extend(data)
        self.buf.extend(b"\xaa")
        return len(data)

    def read(self, size: int) -> bytes:
        out = bytes(self.buf[:size])
        del self.buf[: len(out)]
        return out

    def close(self) -> None:
        self.closed = True


class TransportBridgeHostIntegrationTest(unittest.TestCase):
    def test_single_source_identity_and_spec_doc_coverage(self) -> None:
        self.assertIs(TransportBridgeServer, sdk.TransportBridgeServer)
        spec_path = ROOT / "packages/nulz-studio-sdk/docs/transport-bridge-v1.md"
        self.assertTrue(spec_path.is_file())
        spec_text = spec_path.read_text(encoding="utf-8")
        for op in VALID_BRIDGE_OPS:
            self.assertIn(f"`{op}`", spec_text)

    def test_sm2_iso15765_mode_isolation_bulk_and_crash_rollback(self) -> None:
        dev = _FakeSm2Device()
        cfg = TransportConfig(
            provider_id="sm2",
            interface="iso15765",
            channel="0",
            bitrate=500_000,
            protocol="iso15765",
            options={"pad_byte": 0x00},
        )
        conn = Sm2Connection(cfg, device=dev)
        conn.open()
        try:
            server = TransportBridgeServer(conn)
            self.assertEqual(server.capabilities.bus_mode, "hw_isotp")
            self.assertFalse(server.capabilities.can_frames)
            self.assertTrue(server.capabilities.isotp_native)
            self.assertTrue(server.capabilities.vbatt)
            self.assertTrue(server.capabilities.prog_voltage)

            # Raw CAN and mismatched hardware pad_byte must be rejected on SM2 ISO15765 mode.
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, bus_mode="raw_can")
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, pad_byte=0x55)
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, pad_byte=0x55)
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, pad_byte=None)
            self.assertEqual(server.capabilities.pad_byte, 0)
            bad = server.dispatch_rpc(
                BridgeRpcRequest(id=1, op="can_send", params={"can_id": 0x7E0, "data_b64": "AQ=="})
            )
            self.assertFalse(bad.ok)
            self.assertEqual(bad.error_code, "unsupported_mode")

            # Real subprocess enters SM2 sync_0b bulk mode + sets Vprog, then crashes hard.
            crash_child = textwrap.dedent(
                """
                import base64, json, os, sys
                h = json.loads(sys.stdin.readline())
                assert h["capabilities"]["bus_mode"] == "hw_isotp"
                assert h["capabilities"]["prog_voltage"] is True

                def rpc(rid, op, params):
                    msg = {"type": "rpc", "id": rid, "op": op, "params": params}
                    sys.stdout.write(json.dumps(msg) + "\\n")
                    sys.stdout.flush()
                    return json.loads(sys.stdin.readline())

                assert rpc(1, "read_vbatt", {})["volts"] == 12.75
                assert rpc(2, "set_prog_voltage", {"pin": 12, "voltage_mv": 12000})["ok"]
                assert rpc(3, "isotp_bulk_begin", {})["ok"]
                r = rpc(4, "isotp_request", {
                    "tx_id": 0x7E0, "rx_id": 0x7E8, "extended_id": False,
                    "payload_b64": base64.b64encode(b"\\x36\\x01\\x11").decode("ascii"),
                    "timeout_ms": 500,
                })
                assert r["ok"] and base64.b64decode(r["data_b64"]) == b"\\x76\\x01\\x11"
                os._exit(77)
                """
            )
            with tempfile.TemporaryDirectory() as td:
                script = Path(td) / "sm2_crash.py"
                script.write_text(crash_child, encoding="utf-8")
                session = server.run_subprocess([sys.executable, str(script)])

            self.assertEqual(session.returncode, 77)
            self.assertEqual(session.outcome_kind, "crash")
            # SM2 opened in j2534_hw_fc -> switched to sync_0b -> rolled back to j2534_hw_fc!
            self.assertEqual(dev.opened_modes, ["j2534_hw_fc", "sync_0b", "j2534_hw_fc"])
            self.assertEqual(conn.isotp_mode, "j2534_hw_fc")
            # Vprog disabled on rollback!
            self.assertEqual(dev.vprog_calls[-1], ("disable", None, None))
        finally:
            conn.close()

    def test_sm2_raw_can_mode_rejects_hw_isotp_override(self) -> None:
        dev = _FakeSm2Device()
        cfg = TransportConfig(
            provider_id="sm2", interface="can", channel="0", bitrate=500_000, protocol="can"
        )
        conn = Sm2Connection(cfg, device=dev)
        conn.open()
        try:
            server = TransportBridgeServer(conn)
            self.assertEqual(server.capabilities.bus_mode, "raw_can")
            self.assertTrue(server.capabilities.can_frames)
            self.assertFalse(server.capabilities.isotp_native)
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, bus_mode="hw_isotp")
        finally:
            conn.close()

    def test_j2534_iso15765_mode_isolation_and_rpc(self) -> None:
        api = _FakeJ2534Api()
        cfg = TransportConfig(
            provider_id="j2534",
            interface="iso15765",
            channel="fake.dll",
            bitrate=500_000,
            protocol="iso15765",
        )
        conn = J2534Connection(cfg, dll_loader=lambda _path: api)
        conn.open()
        try:
            server = TransportBridgeServer(conn)
            self.assertEqual(server.capabilities.bus_mode, "hw_isotp")
            self.assertFalse(server.capabilities.can_frames)
            self.assertTrue(server.capabilities.isotp_native)
            self.assertTrue(server.capabilities.vbatt)
            self.assertFalse(server.capabilities.prog_voltage)

            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, bus_mode="raw_can")
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, pad_byte=0x55)
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, pad_byte=None)
            self.assertEqual(server.capabilities.pad_byte, 0)

            r_bad = server.dispatch_rpc(
                BridgeRpcRequest(id=1, op="can_recv", params={"timeout_ms": 10})
            )
            self.assertFalse(r_bad.ok)
            self.assertEqual(r_bad.error_code, "unsupported_mode")

            r_vbatt = server.dispatch_rpc(BridgeRpcRequest(id=2, op="read_vbatt", params={}))
            self.assertTrue(r_vbatt.ok)
            self.assertAlmostEqual(r_vbatt.result["volts"], 12.45)

            r_iso = server.dispatch_rpc(
                BridgeRpcRequest(
                    id=3,
                    op="isotp_request",
                    params={
                        "tx_id": 0x7E0,
                        "rx_id": 0x7E8,
                        "extended_id": False,
                        "payload_b64": base64.b64encode(b"\x10\x03").decode("ascii"),
                        "timeout_ms": 500,
                    },
                )
            )
            self.assertTrue(r_iso.ok)
            self.assertEqual(base64.b64decode(r_iso.result["data_b64"]), b"\x50\x03")
        finally:
            conn.close()

    def test_gs_usb_patched_firmware_mode_isolation_hw_vs_pinned_raw_can(self) -> None:
        fake_bus = SimpleNamespace(
            recv=lambda timeout=0.1: None,
            send_frame=lambda *a, **kw: None,
            clear_rx_queue=lambda: None,
            shutdown=lambda: None,
        )
        cfg = TransportConfig(
            provider_id="gs_usb", interface="can", channel="0", bitrate=500_000, protocol="can"
        )
        fake_info = SimpleNamespace(max_pdu_size=4095, features=0)
        with mock.patch(
            "nulz.transport.gs_usb_defs.probe_gs_usb_hardware_isotp", return_value=fake_info
        ):
            conn = GsUsbConnection(cfg, bus_factory=lambda **_kw: fake_bus)
            conn.open()
        try:
            # Auto mode selects hw_isotp and blocks raw CAN to prevent disarming HW ISO-TP.
            hw_server = TransportBridgeServer(conn)
            self.assertEqual(hw_server.capabilities.bus_mode, "hw_isotp")
            self.assertEqual(hw_server.capabilities.pad_byte, 0)
            self.assertFalse(hw_server.capabilities.can_frames)
            with self.assertRaises(ValueError):
                TransportBridgeServer(conn, pad_byte=0x55)
            bad = hw_server.dispatch_rpc(
                BridgeRpcRequest(id=1, op="can_send", params={"can_id": 0x7E0, "data_b64": "AQ=="})
            )
            self.assertFalse(bad.ok)
            self.assertEqual(bad.error_code, "unsupported_mode")

            # Explicit bus_mode="raw_can" pins software ISO-TP and allows custom pad_byte.
            raw_server = TransportBridgeServer(conn, bus_mode="raw_can", pad_byte=0x55)
            self.assertEqual(raw_server.capabilities.bus_mode, "raw_can")
            self.assertEqual(raw_server.capabilities.pad_byte, 0x55)
            self.assertTrue(raw_server.capabilities.can_frames)
            self.assertFalse(raw_server.capabilities.isotp_native)
        finally:
            conn.close()

    def test_python_can_flush_drains_stale_frames(self) -> None:
        queued = [
            SimpleNamespace(
                arbitration_id=0x7E8,
                data=b"\x02\x50\x03\x00\x00\x00\x00\x00",
                timestamp=1.0,
                is_extended_id=False,
                is_remote_frame=False,
                is_error_frame=False,
                dlc=8,
                is_rx=True,
            )
        ]

        class _FakeBus:
            def recv(self, timeout: float = 0.0) -> Any:
                del timeout
                return queued.pop(0) if queued else None

            def send(self, _msg: Any, timeout: float = 0.1) -> None:
                del timeout

            def shutdown(self) -> None:
                return None

        fake_can = SimpleNamespace(
            Bus=lambda **_kw: _FakeBus(),
            Message=SimpleNamespace,
        )
        cfg = TransportConfig(
            provider_id="python-can",
            interface="virtual",
            channel="vcan0",
            bitrate=500_000,
            protocol="can",
        )
        conn = PythonCanConnection(cfg, can_module=fake_can)
        conn.open()
        try:
            server = TransportBridgeServer(conn)
            self.assertEqual(server.capabilities.bus_mode, "raw_can")
            r = server.dispatch_rpc(BridgeRpcRequest(id=1, op="flush", params={}))
            self.assertTrue(r.ok)
            self.assertEqual(queued, [])
        finally:
            conn.close()

    def test_serial_kline_connection_bridge_operations(self) -> None:
        port = _FakeSerialPort()
        cfg = TransportConfig(
            provider_id="serial-kline",
            interface="kline",
            channel="/dev/ttyMOCK0",
            bitrate=4800,
            protocol="kline",
        )
        conn = SerialKlineConnection(
            cfg,
            serial_factory=lambda _p, _b, _t: port,
            sleep=lambda _dt: None,
        )
        conn.open()
        try:
            server = TransportBridgeServer(conn)
            self.assertEqual(server.capabilities.bus_mode, "kline")
            self.assertTrue(server.capabilities.kline_bytes)
            r_wr = server.dispatch_rpc(
                BridgeRpcRequest(
                    id=1,
                    op="kline_write",
                    params={
                        "data_b64": base64.b64encode(b"\x80\x10").decode("ascii"),
                        "strip_echo": True,
                    },
                )
            )
            self.assertTrue(r_wr.ok)
            self.assertEqual(r_wr.result["written"], 2)
            r_rd = server.dispatch_rpc(
                BridgeRpcRequest(id=2, op="kline_read", params={"size": 1, "timeout_ms": 100})
            )
            self.assertTrue(r_rd.ok)
            self.assertEqual(base64.b64decode(r_rd.result["data_b64"]), b"\xaa")
        finally:
            conn.close()

    def test_studio_bridge_cli_exposes_builtin_adapters_and_runs_mock_subprocess(self) -> None:
        # Verify built-in registry exposes real adapters.
        reg_ids = {p.provider_id for p in default_transport_registry().providers()}
        self.assertTrue({"python-can", "gs_usb", "sm2", "j2534", "serial-kline"} <= reg_ids)

        # Verify studio bridge_cli --list-adapters and mock execution.
        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with (
            mock.patch("sys.stdout", buf_out),
            mock.patch("sys.stderr", buf_err),
        ):
            rc = studio_bridge_cli_main(["--list-adapters"])
        self.assertEqual(rc, 0)
        listed_ids = {row["provider_id"] for row in json.loads(buf_out.getvalue())}
        self.assertTrue(
            {"python-can", "sm2", "j2534", "gs_usb", "serial-kline", "loopback"} <= listed_ids
        )

        buf_out2 = io.StringIO()
        buf_err2 = io.StringIO()
        with (
            mock.patch("sys.stdout", buf_out2),
            mock.patch("sys.stderr", buf_err2),
        ):
            rc2 = studio_bridge_cli_main(
                [
                    "--adapter",
                    "loopback",
                    "--json-events",
                    "--",
                    sys.executable,
                    "-c",
                    (
                        "import json, sys; "
                        "_ = json.loads(sys.stdin.readline()); "
                        "sys.stdout.write(json.dumps({'type':'event','event':'result','ok':True,"
                        "'ecu_modified':False,'summary':{'ok':True}}) + '\\n'); sys.stdout.flush()"
                    ),
                ]
            )
        self.assertEqual(rc2, 0, msg=buf_err2.getvalue())
        ev = json.loads(buf_out2.getvalue().strip())
        self.assertTrue(ev["ok"])
        self.assertIs(ev["ecu_modified"], False)


if __name__ == "__main__":
    unittest.main()
