"""Hardening tests for gs_usb, ISO-TP, K-Line, CAN TX gate, and J2534 edge cases."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from nulz.controller import DashboardController
from nulz.model import FrameRecord
from nulz.transport import (
    J2534_ERR_BUFFER_EMPTY,
    J2534_ERR_DEVICE_NOT_CONNECTED,
    J2534_PROTOCOL_CAN,
    J2534_TX_INDICATION,
    PASSTHRU_MSG,
    GsUsbTransport,
    IsoTpChannel,
    IsoTpConfig,
    IsoTpReceiver,
    IsoTpTimeoutError,
    J2534Error,
    J2534Transport,
    PythonCanTransport,
    SerialKlineTransport,
    TransportConfig,
    TransportError,
)
from tests.test_transport import _FakeCanModule, _MockJ2534Dll
from tests.test_transport_sensors import _MockSerialPort


class TransportHardeningTests(unittest.TestCase):
    """Hardening tests for adapter lifecycle, CAN TX gating, ISO-TP, and J2534 reads."""

    def test_gs_usb_discover_isolation_disposal_and_isotp_no_zero_drain(self) -> None:
        import types

        from nulz.protocols.base import IsoTpRequestClient

        # 1. PythonCanTransport must NOT touch host pyusb gs_usb discovery.
        with mock.patch("nulz.transport.gs_usb.find_gs_usb_devices") as mock_find:
            prov = PythonCanTransport(can_module=_FakeCanModule)
            prov.discover()
        mock_find.assert_not_called()

        # 2. GsUsbTransport discovery bounds default_timeout and disposes handles.
        class _FakeUsbDev:
            def __init__(self) -> None:
                self.bus = 128
                self.address = 5
                self.default_timeout = 1000
                self.seen_timeout: int | None = None

            @property
            def product(self) -> str:
                self.seen_timeout = self.default_timeout
                return "canable F072 gs_usb"

        fake_dev = _FakeUsbDev()
        disposed: list[object] = []

        fake_usb_util = types.SimpleNamespace(dispose_resources=disposed.append)
        fake_usb_mod = types.SimpleNamespace(util=fake_usb_util)
        with (
            mock.patch.dict(
                "sys.modules",
                {"usb": fake_usb_mod, "usb.util": fake_usb_util},
            ),
            mock.patch("nulz.transport.gs_usb.find_gs_usb_devices", return_value=[fake_dev]),
        ):
            found = GsUsbTransport().discover()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].provider_id, "gs_usb")
        self.assertEqual(found[0].interface, "can")
        self.assertEqual(found[0].channel, "128:5")
        self.assertIn("canable F072 gs_usb", found[0].label)
        self.assertEqual(fake_dev.seen_timeout, 200)
        self.assertEqual(fake_dev.default_timeout, 1000)
        self.assertEqual(disposed, [fake_dev])

        # 3. IsoTpRequestClient skips 0.0s drain_rx() on gs_usb (no nonblocking burst drain).
        class _FakeNativeBus:
            def __init__(self, **_kwargs: Any) -> None:
                self.rx: list[Any] = []
                self.tx: list[tuple[int, bytes]] = []

            def send_frame(self, can_id: int, data: bytes, **_kwargs: Any) -> None:
                self.tx.append((can_id, bytes(data)))

            def recv(self, timeout: float | None = None) -> Any:
                del timeout
                return self.rx.pop(0) if self.rx else None

            def shutdown(self) -> None:
                pass

        gs_prov = GsUsbTransport(bus_factory=_FakeNativeBus)
        with gs_prov.open(
            TransportConfig(provider_id="gs_usb", interface="can", channel="0", listen_only=False)
        ) as gs_conn:
            recv_timeouts: list[float] = []
            orig_recv = gs_conn.recv_frame

            def _tracked_recv(timeout_s: float = 0.1):
                recv_timeouts.append(timeout_s)
                return orig_recv(timeout_s=timeout_s)

            gs_conn.recv_frame = _tracked_recv  # type: ignore[method-assign]
            reply = _FakeCanModule.Message(
                arbitration_id=0x7E8, data=b"\x02\x7e\x00\x00\x00\x00\x00\x00"
            )
            reply.is_rx = True
            gs_conn.bus.rx.append(reply)
            client = IsoTpRequestClient(gs_conn, tx_id=0x7E0, rx_id=0x7E8)
            resp = client.request(b"\x3e\x00", timeout_s=0.5)
            self.assertEqual(resp, b"\x7e\x00")
            self.assertTrue(
                all(t > 0.0 for t in recv_timeouts), f"unexpected 0.0s recv: {recv_timeouts}"
            )

    def test_native_gs_usb_batch_rx_stock_fallback_ep1_recovery_and_hung_ep0(self) -> None:
        import struct

        from nulz.transport.gs_usb import (
            CAN_EFF_FLAG,
            GS_CAN_FEATURE_BATCH_RX,
            GS_CAN_MODE_HW_TIMESTAMP,
            GS_CAN_MODE_RESET,
            GS_CAN_MODE_START,
            GS_USB_BATCH_RX_READ_SIZE,
            GS_USB_BREQ_BITTIMING,
            GS_USB_BREQ_BT_CONST,
            GS_USB_BREQ_HOST_FORMAT,
            GS_USB_BREQ_MODE,
            GS_USB_NONE_ECHO_ID,
            NativeGsUsbBus,
        )

        class _FakeUsbTimeoutError(Exception):
            errno = 60

        class _FakeUsbDev:
            def __init__(
                self,
                feature: int,
                reads: list[bytes | Exception],
                *,
                bus: int = 128,
                address: int = 1,
            ) -> None:
                self.bus = bus
                self.address = address
                self.feature = feature
                self.reads = list(reads)
                self.ctrl_log: list[tuple[int, int, bytes]] = []
                self.read_sizes: list[int] = []
                self.writes: list[bytes] = []
                self.alt_resets: list[tuple[int, int]] = []
                self.reset_called = False

            def reset(self) -> None:
                self.reset_called = True

            def ctrl_transfer(
                self, bm: int, breq: int, wval: int, _widx: int, data_or_len, timeout=None
            ):
                if bm == 0xC1 and breq == GS_USB_BREQ_BT_CONST:
                    return struct.pack("<10I", self.feature, 48_000_000, 1, 16, 1, 8, 4, 1, 1024, 1)
                self.ctrl_log.append((breq, wval, bytes(data_or_len)))
                return len(data_or_len)

            def read(self, _ep: int, size: int, timeout: int | None = None) -> bytes:
                self.read_sizes.append(size)
                if not self.reads:
                    raise _FakeUsbTimeoutError("Operation timed out")
                item = self.reads.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

            def write(self, _ep: int, data: bytes, timeout: int | None = None) -> int:
                self.writes.append(bytes(data))
                return len(data)

            def set_interface_altsetting(self, intf: int, alt: int) -> None:
                self.alt_resets.append((intf, alt))

        def _pack(
            cid: int, payload: bytes, ts_us: int, echo_id: int = GS_USB_NONE_ECHO_ID
        ) -> bytes:
            return struct.pack(
                "<IIBBBB8sI", echo_id, cid, len(payload), 0, 0, 0, payload.ljust(8, b"\x00"), ts_us
            )

        # 1. Batch-capable firmware: BATCH_RX, TX echo skip, multi-frame URB, EP1 IN recovery.
        batch_pkt = (
            _pack(0x6FF, b"\xaa", 5, echo_id=0)
            + _pack(0x6FE, b"\x11\x22", 10)
            + _pack(0x12345678 | CAN_EFF_FLAG, b"\x33\x44\x55", 20)
        )
        dev_b = _FakeUsbDev(
            GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX,
            [batch_pkt, _FakeUsbTimeoutError("timeout")],
        )
        released: list[str] = []
        bus_b: Any = NativeGsUsbBus(
            bitrate=500_000,
            device=dev_b,
            release_fn=lambda: released.append("b"),
            macos_ep1_recover=True,
        )
        self.assertFalse(dev_b.reset_called)
        self.assertIs(bus_b.usb_dev, dev_b)
        self.assertTrue(bus_b.batch_rx_enabled)
        self.assertEqual(bus_b.device_flags, GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX)
        self.assertEqual(
            [c[0] for c in dev_b.ctrl_log],
            [GS_USB_BREQ_HOST_FORMAT, GS_USB_BREQ_MODE, GS_USB_BREQ_BITTIMING, GS_USB_BREQ_MODE],
        )
        self.assertEqual(struct.unpack("<II", dev_b.ctrl_log[1][2]), (GS_CAN_MODE_RESET, 0))
        self.assertEqual(
            struct.unpack("<II", dev_b.ctrl_log[3][2]),
            (GS_CAN_MODE_START, GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX),
        )

        f1 = bus_b.recv(timeout=0.05)
        self.assertIsNotNone(f1)
        assert f1 is not None
        self.assertEqual(
            (f1.arbitration_id, f1.data, f1.is_extended_id, f1.is_rx),
            (0x6FE, b"\x11\x22", False, True),
        )
        # timeout=0.0 drains queued frame from batch without issuing a 0ms USB read.
        f2 = bus_b.recv(timeout=0.0)
        self.assertIsNotNone(f2)
        assert f2 is not None
        self.assertEqual(
            (f2.arbitration_id, f2.data, f2.is_extended_id), (0x12345678, b"\x33\x44\x55", True)
        )
        self.assertIsNone(bus_b.recv(timeout=0.0))
        self.assertEqual(dev_b.read_sizes, [GS_USB_BATCH_RX_READ_SIZE])

        # Startup sync + idle timeout each trigger SET_INTERFACE(0, 0) on macOS.
        self.assertIsNone(bus_b.recv(timeout=0.05))
        self.assertEqual(dev_b.alt_resets, [(0, 0), (0, 0)])

        bus_b.send_frame(0x6FF, b"\x01\x02\x03")
        self.assertEqual(len(dev_b.writes), 1)
        self.assertEqual(len(dev_b.writes[0]), 24)

        bus_b.shutdown()
        bus_b.shutdown()  # idempotent
        self.assertEqual(released, ["b"])
        self.assertEqual(struct.unpack("<II", dev_b.ctrl_log[-1][2]), (GS_CAN_MODE_RESET, 0))

        # 2. Stock firmware without BATCH_RX: stays on single-frame 24B Bulk IN reads.
        dev_s = _FakeUsbDev(GS_CAN_MODE_HW_TIMESTAMP, [_pack(0x180, b"\x55", 30)])
        bus_s: Any = NativeGsUsbBus(bitrate=500_000, device=dev_s, macos_ep1_recover=False)
        self.assertFalse(bus_s.batch_rx_enabled)
        fs = bus_s.recv(timeout=0.05)
        self.assertIsNotNone(fs)
        assert fs is not None
        self.assertEqual((fs.arbitration_id, fs.data), (0x180, b"\x55"))
        self.assertEqual(dev_s.read_sizes, [24])
        bus_s.shutdown()

        # 3. Hung EP0 ghost handle is skipped without calling release(), falling through.
        release_calls: list[int] = []
        hung_release_gate = threading.Event()

        class _HungUsbDev:
            bus = 128
            address = 2

            def ctrl_transfer(self, *_a, **_kw):
                hung_release_gate.wait(timeout=2.0)
                return b""

        live_dev0 = _FakeUsbDev(
            GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX, [], bus=128, address=1
        )
        live_dev1 = _FakeUsbDev(
            GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX, [], bus=128, address=3
        )
        try:
            bus_live: Any = NativeGsUsbBus(
                channel="1",
                bitrate=500_000,
                find_fn=lambda **_kw: [_HungUsbDev(), live_dev0, live_dev1],
                claim_fn=lambda d: lambda addr=d.address: release_calls.append(addr),
                ep0_hard_timeout_s=0.1,
                macos_ep1_recover=False,
            )
            self.assertIs(bus_live.usb_dev, live_dev1)
            # Non-target live_dev0 receives only read-only BT_CONST (no OUT writes / MODE(RESET)).
            self.assertEqual(live_dev0.ctrl_log, [])
            bus_live.shutdown()
            self.assertEqual(
                release_calls, [1, 3]
            )  # ghost handle (addr=2) was NOT released while blocked

            # 4. Hung SET_INTERFACE(0, 0) during EP1 IN timeout recovery raises TransportError
            # and skips release on shutdown.
            hung_alt_released: list[bool] = []
            dev_hung_alt = _FakeUsbDev(
                GS_CAN_MODE_HW_TIMESTAMP, [_FakeUsbTimeoutError("timed out")]
            )
            bus_hung_alt: Any = NativeGsUsbBus(
                bitrate=500_000,
                device=dev_hung_alt,
                release_fn=lambda: hung_alt_released.append(True),
                ep0_hard_timeout_s=0.08,
                macos_ep1_recover=False,
            )
            bus_hung_alt._macos_ep1_recover = True
            dev_hung_alt.set_interface_altsetting = cast(
                "Any", lambda _i, _a: hung_release_gate.wait(timeout=2.0)
            )
            with self.assertRaises(TransportError):
                bus_hung_alt.recv(timeout=0.05)
            bus_hung_alt.shutdown()
            self.assertEqual(hung_alt_released, [])

            # 5. Hung MODE(START) inside __init__ raises TransportError without calling release_fn.
            hung_start_released: list[bool] = []

            class _HungStartDev(_FakeUsbDev):
                def ctrl_transfer(
                    self, bm: int, breq: int, wval: int, _widx: int, data_or_len, timeout=None
                ):
                    if (
                        bm == 0x41
                        and breq == GS_USB_BREQ_MODE
                        and struct.unpack("<II", bytes(data_or_len))[0] == GS_CAN_MODE_START
                    ):
                        hung_release_gate.wait(timeout=2.0)
                    return super().ctrl_transfer(
                        bm, breq, wval, _widx, data_or_len, timeout=timeout
                    )

            with self.assertRaises(TransportError):
                NativeGsUsbBus(
                    bitrate=500_000,
                    device=_HungStartDev(GS_CAN_MODE_HW_TIMESTAMP, []),
                    release_fn=lambda: hung_start_released.append(True),
                    ep0_hard_timeout_s=0.08,
                    macos_ep1_recover=False,
                )
            self.assertEqual(hung_start_released, [])
        finally:
            hung_release_gate.set()

    def test_isotp_invalid_sf_ff_preserves_active_rx_and_ncr_timeout_type(self) -> None:
        rx = IsoTpReceiver(require_exact_dlc=False, n_cr_timeout=0.5)
        r_ff = rx.feed(bytes([0x10, 0x0A, 1, 2, 3, 4, 5, 6]), arbitration_id=0x7E8, now=1.0)
        self.assertTrue(r_ff.accepted and r_ff.need_flow_control)
        # Invalid SF (len=0) and invalid FF (len=5 / truncated) from same peer preserve RX.
        r_bad_sf = rx.feed(bytes([0x00, 0, 0, 0, 0, 0, 0, 0]), arbitration_id=0x7E8, now=1.05)
        self.assertFalse(r_bad_sf.accepted)
        self.assertEqual(rx.expected_len, 10)
        r_bad_ff = rx.feed(bytes([0x10, 0x05, 0, 0, 0, 0, 0, 0]), arbitration_id=0x7E8, now=1.06)
        self.assertFalse(r_bad_ff.accepted)
        self.assertEqual(rx.expected_len, 10)
        r_short_ff = rx.feed(bytes([0x10, 0x10, 1, 2]), arbitration_id=0x7E8, now=1.07)
        self.assertFalse(r_short_ff.accepted)
        self.assertEqual(rx.expected_len, 10)
        # Valid CF completes the original transfer intact.
        r_cf = rx.feed(bytes([0x21, 7, 8, 9, 10, 0x55, 0x55, 0x55]), arbitration_id=0x7E8, now=1.1)
        self.assertTrue(r_cf.complete)
        self.assertEqual(r_cf.payload, bytes(range(1, 11)))

        # IsoTpChannel.receive() raises IsoTpTimeoutError (not base IsoTpError) on N_Cr expiry.
        t = [0.0]
        frames = [
            (0x7E8, bytes([0x10, 0x0A, 1, 2, 3, 4, 5, 6]), False),
            (0x7E8, bytes([0x21, 7, 8, 9, 10, 0x55, 0x55, 0x55]), False),
        ]
        idx = [0]

        def _recv(_timeout: float):
            if idx[0] >= len(frames):
                return None
            item = frames[idx[0]]
            idx[0] += 1
            if idx[0] == 2:
                t[0] += 0.6  # Exceeds n_cr_timeout=0.5 while waiting inside _recv_frame
            return item

        ch = IsoTpChannel(
            send_frame=lambda _cid, _d, _ext: None,
            recv_frame=_recv,
            config=IsoTpConfig(tx_id=0x7E0, rx_id=0x7E8, n_cr_timeout=0.5),
            clock=lambda: t[0],
        )
        with self.assertRaises(IsoTpTimeoutError):
            ch.receive(timeout_s=2.0)

    def test_j2534_nonblocking_recv_skips_status_frames_and_rejects_typo_interface(self) -> None:
        api = _MockJ2534Dll()
        prov = J2534Transport(dll_loader=lambda _path: api)
        with self.assertRaises(TransportError):
            prov.open(
                TransportConfig(provider_id="j2534", interface="j1850vpw", channel="fake.dll")
            )
        with prov.open(
            TransportConfig(
                provider_id="j2534", interface="can", channel="fake.dll", listen_only=False
            )
        ) as conn:
            m_tx = PASSTHRU_MSG(ProtocolID=J2534_PROTOCOL_CAN, RxStatus=J2534_TX_INDICATION)
            raw_tx = struct.pack(">I", 0x7E0) + b"\x02\x3e\x00"
            m_tx.DataSize = len(raw_tx)
            for i, b in enumerate(raw_tx):
                m_tx.Data[i] = b
            m_rx = PASSTHRU_MSG(ProtocolID=J2534_PROTOCOL_CAN, RxStatus=0)
            raw_rx = struct.pack(">I", 0x7E8) + b"\x02\x7e\x00"
            m_rx.DataSize = len(raw_rx)
            for i, b in enumerate(raw_rx):
                m_rx.Data[i] = b
            api.rx_queue.extend([m_tx, m_rx])
            frame = conn.recv_frame(timeout_s=0.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.arbitration_id, 0x7E8)

    def test_kline_flush_runs_after_post_break_sleep(self) -> None:
        events: list[str] = []

        class _OrderSerial(_MockSerialPort):
            def reset_input_buffer(self) -> None:
                events.append("flush")
                super().reset_input_buffer()

        ser = _OrderSerial("COM4", 10400, 0.1, echo=True)

        def _sleep(sec: float) -> None:
            events.append(f"sleep:{sec:.3f}")
            # Simulate USB-UART 0x00 framing noise arriving during post-break T_iniH / stop-bit.
            if sec in (0.025, 0.200) and not ser.break_condition:
                ser.rx_buf.extend(b"\x00")

        prov = SerialKlineTransport(serial_factory=lambda *_a, **_kw: ser)
        with prov.open(
            TransportConfig(provider_id="serial-kline", interface="kwp2000", channel="COM4")
        ) as conn:
            conn._sleep = _sleep
            conn.fast_init()
            # Expect flush AFTER the second 0.025s sleep (T_iniH).
            self.assertEqual(events[-2:], ["sleep:0.025", "flush"])
            self.assertEqual(bytes(ser.rx_buf), b"")

        events.clear()
        ser2 = _OrderSerial("COM4", 10400, 0.1, echo=True)

        def _sleep2(sec: float) -> None:
            events.append(f"sleep:{sec:.3f}")
            if sec == 0.200 and not ser2.break_condition:
                ser2.rx_buf.extend(b"\x00")

        orig_reset = ser2.reset_input_buffer

        def _reset_and_seed() -> None:
            orig_reset()
            # After post-stop-bit flush, ECU replies with 0x55 + KB1 + KB2 + ~addr.
            if events.count("sleep:0.200") >= 10:
                ser2.rx_buf.extend(b"\x55\x08\x08\xcc")

        ser2.reset_input_buffer = _reset_and_seed  # type: ignore[method-assign]
        prov2 = SerialKlineTransport(serial_factory=lambda *_a, **_kw: ser2)
        with prov2.open(
            TransportConfig(provider_id="serial-kline", interface="iso9141", channel="COM4")
        ) as conn2:
            conn2._sleep = _sleep2
            kbs = conn2.five_baud_init(0x33)
            self.assertEqual(kbs, b"\x08\x08")

    def test_can_tx_gate_bus_scope_flow_control_and_mcp_validation(self) -> None:
        from nulz.mcp.bridge import (
            CanTxApprovalDecision,
            CanTxConfirmationRequest,
            HeadlessWorkbenchBridge,
        )
        from nulz.mcp.grants import AuthStore
        from nulz.mcp.server import DashboardMcpServer
        from nulz.mcp.tools_can import _collect_responses

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_gate.json")
            try:
                bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=Path(td) / "art")
                server = DashboardMcpServer(
                    bridge,
                    auth=AuthStore(config_dir=Path(td) / "cfg"),
                    port=0,
                    write_runtime_file=False,
                    auto_register_repo_proxies=False,
                )
                # 1. CanTxGate scopes session grants to (interface, bitrate, source_generation).
                gate = bridge.can_tx_gate()
                req_vcan = CanTxConfirmationRequest(
                    kind="send_frames",
                    action="send_can_frames",
                    rationale="grant on virtual",
                    interface="python-can:virtual:vcan0",
                    bitrate=500_000,
                    ack_mode=True,
                    tx_ids=(0x7E0,),
                    source_generation=1,
                )
                ok1, _, used1 = gate.evaluate(
                    req_vcan, lambda _r: CanTxApprovalDecision("approve_session_ids")
                )
                self.assertTrue(ok1 and not used1)
                # Switching interface to live PCAN must NOT auto-approve with virtual grant.
                req_pcan = CanTxConfirmationRequest(
                    kind="send_frames",
                    action="send_can_frames",
                    rationale="attempt on live pcan",
                    interface="python-can:pcan:PCAN_USBBUS1",
                    bitrate=500_000,
                    ack_mode=True,
                    tx_ids=(0x7E0,),
                    source_generation=1,
                )
                ok2, _, used2 = gate.evaluate(req_pcan, None)
                self.assertFalse(ok2)
                self.assertFalse(used2)
                self.assertEqual(gate.granted_tx_ids(), ())

                # Re-grant and verify controller.stop_source() immediately revokes session grants.
                gate.evaluate(req_vcan, lambda _r: CanTxApprovalDecision("approve_session_ids"))
                self.assertEqual(gate.granted_tx_ids(), (0x7E0,))
                ctrl.stop_source()
                self.assertEqual(gate.granted_tx_ids(), ())

                # 2. control_can_connection(connect) rejects invalid 11-bit can_id > 0x7FF without
                # stopping demo, and denies j2534 listen_only=True with rationale without confirmer.
                self.assertTrue(ctrl.start_demo())
                resp_cid = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {
                                "action": "connect",
                                "provider": "python-can",
                                "interface": "virtual",
                                "channel": "vcan0",
                                "can_id": "0x800",
                                "listen_only": True,
                            },
                        },
                    },
                    read_only=False,
                )
                assert isinstance(resp_cid, dict)
                self.assertTrue(cast("dict[str, Any]", resp_cid["result"]).get("isError", False))
                self.assertTrue(ctrl.source_is_active())

                resp_j2534_deny = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {
                                "action": "connect",
                                "provider": "j2534",
                                "interface": "can",
                                "channel": "m.dll",
                                "listen_only": True,
                                "rationale": "passive listen attempt",
                            },
                        },
                    },
                    read_only=False,
                )
                assert isinstance(resp_j2534_deny, dict)
                deny_res = cast("dict[str, Any]", resp_j2534_deny["result"])
                self.assertFalse(deny_res.get("isError", False))
                deny_body = json.loads(deny_res["content"][0]["text"])
                self.assertFalse(deny_body["approved"])
                self.assertFalse(deny_body["connected"])
                self.assertFalse(deny_body["hardware_listen_only"])
                self.assertTrue(ctrl.source_is_active())

                # 3. send_can_frames includes distinct flow_control_tx_id in confirmation tx_ids
                # and rejects transmit if ctrl.generation changes during confirmation.
                ctrl.transport_registry.register(PythonCanTransport(can_module=_FakeCanModule))
                self.assertTrue(
                    ctrl.start_pcan(
                        "vcan_fc", listen_only=False, provider_id="python-can", interface="virtual"
                    )
                )
                seen_reqs: list[CanTxConfirmationRequest] = []

                def _confirm_switch(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
                    seen_reqs.append(req)
                    # Simulate operator switching bus while confirmation prompt is open.
                    ctrl.stop_source()
                    return CanTxApprovalDecision("approve_once")

                bridge.set_can_tx_confirmer(_confirm_switch)
                resp_fc = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "send_can_frames",
                            "arguments": {
                                "frames": [
                                    {"can_id": "0x7E0", "data_hex": "02 22 F1 90 00 00 00 00"}
                                ],
                                "rationale": "read VIN with custom FC ID",
                                "expect_response": {
                                    "can_ids": ["0x7E8"],
                                    "isotp_reassemble": True,
                                    "flow_control_tx_id": "0x123",
                                },
                            },
                        },
                    },
                    read_only=False,
                )
                assert isinstance(resp_fc, dict)
                fc_body = json.loads(
                    cast("dict[str, Any]", resp_fc["result"])["content"][0]["text"]
                )
                self.assertEqual(len(seen_reqs), 1)
                self.assertEqual(seen_reqs[0].tx_ids, (0x123, 0x7E0))
                self.assertFalse(fc_body["transmitted"])
                self.assertIn("changed", fc_body["reason"].lower())

                # 4. _collect_responses() transmits a second FC on Table 21 FF restart.
                sent_fcs: list[bytes] = []
                orig_submit = ctrl.submit_raw_can_frames

                def _capture_submit(items):
                    for _cid, payload, *_rest in items:
                        sent_fcs.append(bytes(payload))
                    return True, "ok", 1

                ctrl.submit_raw_can_frames = cast("Any", _capture_submit)
                try:
                    seq0 = ctrl.raw_bus_monitor.latest_seq()
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(0x7E8, bytes([0x10, 0x0A, 1, 2, 3, 4, 5, 6]), 1.0, 1.0, dlc=8)
                    )
                    # Second FF from same peer restarts reception per Table 21.
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(
                            0x7E8,
                            bytes([0x10, 0x08, 0xA, 0xB, 0xC, 0xD, 0xE, 0xF]),
                            1.1,
                            1.1,
                            dlc=8,
                        )
                    )
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(
                            0x7E8,
                            bytes([0x21, 0x10, 0x11, 0x55, 0x55, 0x55, 0x55, 0x55]),
                            1.2,
                            1.2,
                            dlc=8,
                        )
                    )
                    col = _collect_responses(
                        bridge,
                        since_seq=seq0,
                        can_ids={0x7E8},
                        timeout_ms=200,
                        max_frames=8,
                        isotp_reassemble=True,
                        flow_control_tx_id=0x7E0,
                        flow_control_extended=False,
                    )
                    self.assertTrue(col["isotp"]["complete"])
                    self.assertTrue(col["isotp"]["flow_control_sent"])
                    self.assertEqual(len(sent_fcs), 2)
                finally:
                    ctrl.submit_raw_can_frames = orig_submit  # type: ignore[method-assign]
            finally:
                ctrl.close(timeout=2.0)

    def test_round3_hardening_toctou_grants_j2534_isotp_and_custom_can_provider(self) -> None:
        from nulz.mcp.bridge import (
            CanTxApprovalDecision,
            CanTxConfirmationRequest,
            CanTxFrameSpec,
            HeadlessWorkbenchBridge,
        )
        from nulz.mcp.tools_can import _collect_responses, _submit_frames_chunked
        from nulz.transport.base import TransportCapabilities, TransportProvider

        # 1. J2534 ISO15765 refuses listen_only=True (would install TX Flow Control filter),
        #    and recv_frame(timeout_s > 0) sleeps through ERR_BUFFER_EMPTY instead of spinning.
        dll = _MockJ2534Dll()
        prov = J2534Transport(dll_loader=lambda _p: dll)
        with self.assertRaises(TransportError):
            prov.open(
                TransportConfig(
                    provider_id="j2534",
                    interface="iso15765",
                    channel="fake.dll",
                    listen_only=True,
                )
            )
        self.assertEqual(dll.filters, [])
        with prov.open(
            TransportConfig(
                provider_id="j2534", interface="can", channel="fake.dll", listen_only=True
            )
        ) as conn:
            t0 = time.monotonic()
            self.assertIsNone(conn.recv_frame(timeout_s=0.02))
            self.assertGreaterEqual(time.monotonic() - t0, 0.015)

        # 2. IsoTpSender.feed_flow_control() and IsoTpChannel.send() enforce N_Bs expiry.
        t = [0.0]

        def _late_fc(_timeout: float):
            t[0] += 0.6  # Exceeds n_bs_timeout=0.5 while inside _recv_frame
            return (0x7E8, bytes([0x30, 0x00, 0x00, 0, 0, 0, 0, 0]), False)

        ch = IsoTpChannel(
            IsoTpConfig(tx_id=0x7E0, rx_id=0x7E8, n_bs_timeout=0.5),
            send_frame=lambda *_a: None,
            recv_frame=_late_fc,
            clock=lambda: t[0],
            sleep=lambda _s: None,
        )
        with self.assertRaises(IsoTpTimeoutError):
            ch.send(bytes(range(1, 15)))

        # 3. Custom non-python-can CAN provider with protocol="can" passes live-CAN validation.
        class _CustomCanProv(TransportProvider):
            provider_id = "lawicel"
            display_name = "Lawicel"
            kind = "can"
            capabilities = TransportCapabilities(can_frames=True)

            def supported_interfaces(self) -> tuple[str, ...]:
                return ("usbcan",)

            def open(self, config: TransportConfig):
                raise NotImplementedError

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_r3.json")
            try:
                ctrl.transport_registry.register(_CustomCanProv())
                cfg_custom = ctrl.transport_registry.get("lawicel").default_config()
                ok_v, err_v, _p, _i = ctrl.validate_live_can_transport(
                    cfg_custom.provider_id, cfg_custom.interface, protocol=cfg_custom.protocol
                )
                self.assertTrue(ok_v, err_v)

                # 4. CanTxGate: denied control_connection does NOT wipe active grants,
                #    and stale approve_session_ids after stop_source() does NOT record dead grants.
                bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=Path(td) / "art")
                gate = bridge.can_tx_gate()
                req_send = CanTxConfirmationRequest(
                    kind="send_frames",
                    action="send_can_frames",
                    rationale="seed grant",
                    interface="python-can:virtual:vcan0",
                    bitrate=500_000,
                    ack_mode=True,
                    tx_ids=(0x7E0,),
                    source_generation=1,
                )
                gate.evaluate(req_send, lambda _r: CanTxApprovalDecision("approve_session_ids"))
                self.assertEqual(gate.granted_tx_ids(), (0x7E0,))
                req_conn_deny = CanTxConfirmationRequest(
                    kind="control_connection",
                    action="connect_ack",
                    rationale="try j2534",
                    interface="j2534:can:m.dll",
                    bitrate=500_000,
                    ack_mode=True,
                    allow_session_grant=False,
                )
                ok_c, _, _ = gate.evaluate(req_conn_deny, lambda _r: CanTxApprovalDecision("deny"))
                self.assertFalse(ok_c)
                self.assertEqual(gate.granted_tx_ids(), (0x7E0,))

                # Stale approve_session_ids when revoke happened during confirmer clears grants.
                def _confirm_after_revoke(_r: CanTxConfirmationRequest) -> CanTxApprovalDecision:
                    ctrl.stop_source()
                    return CanTxApprovalDecision("approve_session_ids")

                req_send2 = CanTxConfirmationRequest(
                    kind="send_frames",
                    action="send_can_frames",
                    rationale="stale grant attempt",
                    interface="python-can:virtual:vcan0",
                    bitrate=500_000,
                    ack_mode=True,
                    tx_ids=(0x7E1,),
                    source_generation=1,
                )
                gate.evaluate(req_send2, _confirm_after_revoke)
                self.assertEqual(gate.granted_tx_ids(), ())

                # 5. _collect_responses() does not send FC if ctrl.generation changed.
                sent_fcs: list[bytes] = []
                orig_submit = ctrl.submit_raw_can_frames

                def _cap(items):
                    for _cid, payload, *_rest in items:
                        sent_fcs.append(bytes(payload))
                    return True, "ok", 1

                ctrl.submit_raw_can_frames = cast("Any", _cap)
                try:
                    gen_old = int(ctrl.generation)
                    ctrl.stop_source()  # Increments ctrl.generation
                    seq0 = ctrl.raw_bus_monitor.latest_seq()
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(0x7E8, bytes([0x10, 0x0A, 1, 2, 3, 4, 5, 6]), 1.0, 1.0, dlc=8)
                    )
                    col = _collect_responses(
                        bridge,
                        since_seq=seq0,
                        can_ids={0x7E8},
                        timeout_ms=100,
                        max_frames=4,
                        isotp_reassemble=True,
                        flow_control_tx_id=0x7E0,
                        flow_control_extended=False,
                        expected_generation=gen_old,
                    )
                    self.assertEqual(sent_fcs, [])
                    self.assertFalse(col["isotp"]["flow_control_sent"])
                finally:
                    ctrl.submit_raw_can_frames = orig_submit  # type: ignore[method-assign]

                # 6. _submit_frames_chunked() rejects mid-batch generation change before chunk 2.
                from nulz.mcp.bridge import McpToolError

                ctrl.transport_registry.register(PythonCanTransport(can_module=_FakeCanModule))
                self.assertTrue(
                    ctrl.start_pcan(
                        "vcan_chunk",
                        listen_only=False,
                        provider_id="python-can",
                        interface="virtual",
                    )
                )
                gen_chunk = int(ctrl.generation)
                calls = [0]

                def _switch_on_chunk1(items):
                    calls[0] += 1
                    if calls[0] == 1:
                        ctrl.stop_source()  # Switch bus between chunk 1 and chunk 2
                    return True, "ok", calls[0]

                ctrl.submit_raw_can_frames = cast("Any", _switch_on_chunk1)
                try:
                    batch = [
                        CanTxFrameSpec(can_id=0x7E0, data=b"\x02\x3e\x00\x00\x00\x00\x00\x00")
                    ] * 64
                    with self.assertRaises(McpToolError):
                        _submit_frames_chunked(bridge, batch, expected_generation=gen_chunk)
                    self.assertEqual(calls[0], 1)
                finally:
                    ctrl.submit_raw_can_frames = orig_submit  # type: ignore[method-assign]
            finally:
                ctrl.close(timeout=2.0)

    def test_j2534_overflow_partial_timeout_and_batched_bridge_reads(self) -> None:
        from nulz.transport.j2534 import (
            J2534_ERR_BUFFER_FULL,
            J2534_ERR_BUFFER_OVERFLOW,
            J2534_ERR_FAILED,
            J2534_ERR_INVALID_CHANNEL_ID,
            J2534_ERR_TIMEOUT,
            _SubprocessJ2534Api,
        )

        # 1. Single-msg DLL returning ERR_BUFFER_OVERFLOW (with and without frames)
        #    and ERR_TIMEOUT with a returned message must stay connected and preserve frames.
        class _OverflowDll(_MockJ2534Dll):
            def __init__(self) -> None:
                super().__init__()
                self.scripted: list[tuple[int, PASSTHRU_MSG | None]] = []

            def PassThruReadMsgs(self, _channel_id: int, msg_ptr, num_ptr, _timeout_ms: int) -> int:
                if not self.scripted:
                    num_ptr._obj.value = 0
                    return J2534_ERR_BUFFER_EMPTY
                st, src = self.scripted.pop(0)
                if src is None:
                    num_ptr._obj.value = 0
                    return st
                dst = msg_ptr._obj
                dst.ProtocolID = src.ProtocolID
                dst.RxStatus = src.RxStatus
                dst.TxFlags = src.TxFlags
                dst.Timestamp = src.Timestamp
                dst.DataSize = src.DataSize
                for idx in range(src.DataSize):
                    dst.Data[idx] = src.Data[idx]
                num_ptr._obj.value = 1
                return st

        def _can_msg(arb_id: int, payload: bytes, ts: int = 1_000_000) -> PASSTHRU_MSG:
            m = PASSTHRU_MSG()
            m.ProtocolID = J2534_PROTOCOL_CAN
            m.Timestamp = ts
            raw = struct.pack(">I", arb_id) + payload
            m.DataSize = len(raw)
            for idx, b in enumerate(raw):
                m.Data[idx] = b
            return m

        dll = _OverflowDll()
        dll.scripted = [
            (J2534_ERR_BUFFER_OVERFLOW, _can_msg(0x180, b"\x15\xe0\x00\x00\x00\x00\x00\x00", 1000)),
            (J2534_ERR_BUFFER_OVERFLOW, None),
            (J2534_ERR_TIMEOUT, _can_msg(0x551, b"\x78\x00\x00\x00\x00\x00\x00\x00", 2000)),
            (J2534_ERR_TIMEOUT, None),
        ]
        prov = J2534Transport(dll_loader=lambda _p: dll)
        with prov.open(
            TransportConfig(
                provider_id="j2534", interface="can", channel="smj2534.dll", bitrate=500_000
            )
        ) as conn:
            self.assertTrue(
                conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_BUFFER_OVERFLOW))
            )
            self.assertTrue(
                conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_BUFFER_EMPTY))
            )
            self.assertTrue(
                conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_TIMEOUT))
            )
            self.assertTrue(
                conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_BUFFER_FULL))
            )
            self.assertFalse(
                conn.is_transient_error(
                    J2534Error("PassThruReadMsgs", J2534_ERR_DEVICE_NOT_CONNECTED)
                )
            )
            self.assertFalse(
                conn.is_transient_error(
                    J2534Error("PassThruReadMsgs", J2534_ERR_INVALID_CHANNEL_ID)
                )
            )
            self.assertFalse(
                conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_FAILED))
            )

            f1 = conn.recv_frame(timeout_s=0.05)
            self.assertIsNotNone(f1)
            assert f1 is not None
            self.assertEqual(f1.arbitration_id, 0x180)
            self.assertEqual(conn.rx_overflow_count, 1)

            # Empty overflow on non-blocking poll returns None without raising.
            self.assertIsNone(conn.recv_frame(timeout_s=0.0))
            self.assertEqual(conn.rx_overflow_count, 2)

            # Partial timeout still returns the received message.
            f2 = conn.recv_frame(timeout_s=0.05)
            self.assertIsNotNone(f2)
            assert f2 is not None
            self.assertEqual(f2.arbitration_id, 0x551)

            # Empty timeout returns None.
            self.assertIsNone(conn.recv_frame(timeout_s=0.05))

        # 1b. Buggy DLL returning ERR_BUFFER_EMPTY without zeroing *pNumMsgs must NOT emit garbage.
        class _DirtyEmptyDll(_MockJ2534Dll):
            def PassThruReadMsgs(self, _channel_id: int, msg_ptr, num_ptr, _timeout_ms: int) -> int:
                del msg_ptr, num_ptr
                return J2534_ERR_BUFFER_EMPTY

        prov_dirty = J2534Transport(dll_loader=lambda _p: _DirtyEmptyDll())
        with prov_dirty.open(
            TransportConfig(
                provider_id="j2534", interface="can", channel="dirty.dll", bitrate=500_000
            )
        ) as conn_dirty:
            self.assertIsNone(conn_dirty.recv_frame(timeout_s=0.0))

        # 2. Subprocess RPC bridge drains multi-frame batches in a single RPC round-trip
        #    and flush() discards queued local batch frames.
        with tempfile.TemporaryDirectory() as td:
            bridge_script = Path(td) / "batch_bridge.py"
            bridge_script.write_text(
                """import struct, sys
stdin = sys.stdin.buffer
stdout = sys.stdout.buffer
def read_exact(n):
    b = bytearray()
    while len(b) < n:
        c = stdin.read(n - len(b))
        if not c: return b''
        b.extend(c)
    return bytes(b)
def send(st, body=b''):
    p = struct.pack('<i', st) + body
    stdout.write(struct.pack('<I', len(p)) + p)
    stdout.flush()
def enc(proto, rx, tx, ts, ex, data):
    return struct.pack('<6I', proto, rx, tx, ts, ex, len(data)) + data
rx_queue = [
    (5, 0, 0, 1000, 0, struct.pack('>I', 0x180) + bytes([1, 2, 3, 4, 5, 6, 7, 8])),
    (5, 0x08, 0, 1100, 0, struct.pack('>I', 0x7E0) + bytes([0]*8)),
    (5, 0, 0, 1200, 0, struct.pack('>I', 0x551) + bytes([9, 8, 7, 6, 5, 4, 3, 2])),
    (5, 0, 0, 1300, 0, struct.pack('>I', 0x280) + bytes([4, 4, 4, 4, 4, 4, 4, 4])),
]
read_calls = 0
while True:
    hdr = read_exact(4)
    if not hdr: break
    (plen,) = struct.unpack('<I', hdr)
    req = read_exact(plen)
    if not req: break
    op, body = req[0], req[1:]
    if op == 0x01:
        send(0)
    elif op == 0x02:
        send(0, struct.pack('<I', 1))
    elif op == 0x04:
        send(0, struct.pack('<I', 2))
    elif op == 0x08:
        send(0, struct.pack('<I', 3))
    elif op == 0x06:
        read_calls += 1
        _ch, max_msgs, _to_ms = struct.unpack_from('<3I', body, 0)
        if not rx_queue:
            send(0x10, struct.pack('<I', 0))
        else:
            taken = rx_queue[:max_msgs]
            del rx_queue[:max_msgs]
            # Return ERR_BUFFER_OVERFLOW on first batch to verify non-fatal batch drain.
            st = 0x12 if read_calls == 1 else 0
            payload = struct.pack('<I', len(taken)) + b''.join(enc(*m) for m in taken)
            send(st, payload)
    elif op == 0x0A:
        _ch, iid = struct.unpack_from('<2I', body, 0)
        if iid == 0x03:
            send(0, struct.pack('<I', read_calls * 1000))
        else:
            send(0)
    elif op in (0x03, 0x05, 0x09):
        send(0)
    elif op == 0x0F:
        send(0)
        break
""",
                encoding="utf-8",
            )
            prov_rpc = J2534Transport(
                dll_loader=lambda path: _SubprocessJ2534Api(
                    path, bridge_command=[sys.executable, str(bridge_script)]
                )
            )
            with prov_rpc.open(
                TransportConfig(
                    provider_id="j2534", interface="can", channel="smj2534.dll", bitrate=500_000
                )
            ) as conn_rpc:
                f_a = conn_rpc.recv_frame(timeout_s=0.1)
                self.assertIsNotNone(f_a)
                assert f_a is not None
                self.assertEqual(f_a.arbitration_id, 0x180)
                self.assertEqual(conn_rpc.rx_overflow_count, 1)
                # Second frame comes directly from local batch queue (still 1 RPC total!).
                f_b = conn_rpc.recv_frame(timeout_s=0.0)
                self.assertIsNotNone(f_b)
                assert f_b is not None
                self.assertEqual(f_b.arbitration_id, 0x551)
                # Expose read_calls via mocked READ_VBATT (1.0 V == 1 RPC).
                self.assertAlmostEqual(conn_rpc.read_battery_voltage(), 1.0, places=3)
                # flush() discards the remaining locally queued frame (0x280).
                conn_rpc.flush()
                self.assertIsNone(conn_rpc.recv_frame(timeout_s=0.0))


if __name__ == "__main__":
    unittest.main()
