"""Unit and integration tests for Step 0B-1 multi-adapter transport layer and shared ISO-TP."""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest

from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.sources import PcanConfiguration, SourceStatus, run_transport
from tools.can_dashboard.transport import (
    AemUegoSerialParser,
    AemXSeriesCanParser,
    ExternalSensorConnection,
    ExternalSensorSample,
    ExternalSensorTransport,
    ISOTP_FS_CTS,
    ISOTP_FS_OVERFLOW,
    ISOTP_FS_WAIT,
    InnovateMtsParser,
    IsoTpChannel,
    IsoTpConfig,
    IsoTpError,
    IsoTpReceiver,
    IsoTpSender,
    IsoTpTimeoutError,
    J2534Error,
    J2534Transport,
    J2534_CAN_29BIT_ID,
    J2534_ERR_BUFFER_EMPTY,
    J2534_ERR_DEVICE_NOT_CONNECTED,
    J2534_IOCTL_FAST_INIT,
    J2534_IOCTL_FIVE_BAUD_INIT,
    J2534_IOCTL_READ_VBATT,
    J2534_IOCTL_SET_CONFIG,
    J2534_PROTOCOL_CAN,
    J2534_PROTOCOL_ISO15765,
    J2534_PROTOCOL_ISO9141,
    J2534_STATUS_NOERROR,
    NmeaGpsParser,
    PASSTHRU_MSG,
    PythonCanTransport,
    SBYTE_ARRAY,
    SCONFIG_LIST,
    SerialKlineTransport,
    TransportConfig,
    TransportError,
    TransportRegistry,
    UdpJsonSensorParser,
    default_transport_registry,
    discover_j2534_devices,
    encode_flow_control,
    encode_single_frame,
    parse_flow_control,
    parse_st_min,
    segment_payload,
)
from tools.logs import mlvlg


class _FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.t = float(initial)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += float(dt)


class IsoTpEngineTests(unittest.TestCase):
    """Shared ISO 15765-2 single-frame, multi-frame, Flow Control, padding, and timeout tests."""

    def test_single_frame_padding_and_decode(self) -> None:
        sf_pad0 = encode_single_frame(b"\x22\x12\x34", pad_byte=0x00, pad_length=8)
        self.assertEqual(sf_pad0, bytes.fromhex("03 22 12 34 00 00 00 00"))

        sf_pad55 = encode_single_frame(b"\x09\x04", pad_byte=0x55, pad_length=8)
        self.assertEqual(sf_pad55, bytes.fromhex("02 09 04 55 55 55 55 55"))

        sf_nopad = encode_single_frame(b"\x10\xC0", pad_byte=None)
        self.assertEqual(sf_nopad, bytes.fromhex("02 10 C0"))

        rx = IsoTpReceiver()
        res = rx.feed(sf_pad55, arbitration_id=0x7E8, now=1.0)
        self.assertTrue(res.accepted)
        self.assertTrue(res.complete)
        self.assertFalse(res.need_flow_control)
        self.assertEqual(res.payload, b"\x09\x04")
        self.assertEqual(res.source_id, 0x7E8)

        with self.assertRaises(IsoTpError):
            encode_single_frame(b"")
        with self.assertRaises(IsoTpError):
            encode_single_frame(bytes(8))

    def test_multi_frame_sequence_wrap_and_block_size_flow_control(self) -> None:
        # 130 bytes crosses SN wrap (1..15 -> 0 -> 1 -> 2 -> 3).
        payload = bytes((i * 7 + 3) & 0xFF for i in range(130))
        frames = segment_payload(payload, pad_byte=0xAA, pad_length=8)
        self.assertEqual(len(frames[0]), 8)
        self.assertEqual(len(frames[-1]), 8)
        self.assertEqual(frames[-1][-1], 0xAA)

        # Receiver with block_size=3 requests periodic Flow Control every 3 CFs.
        rx = IsoTpReceiver(block_size=3, st_min=5, pad_byte=0x55)
        fc_count = 0
        final_payload = None
        for idx, frame in enumerate(frames):
            res = rx.feed(frame, arbitration_id=0x7E8, now=float(idx) * 0.01)
            self.assertIsNone(res.error)
            if res.need_flow_control:
                fc_count += 1
                assert res.flow_control_frame is not None
                fc = parse_flow_control(res.flow_control_frame)
                self.assertEqual(fc.status, ISOTP_FS_CTS)
                self.assertEqual(fc.block_size, 3)
                self.assertAlmostEqual(fc.st_min_s, 0.005, places=6)
                self.assertEqual(res.flow_control_frame[3:], b"\x55\x55\x55\x55\x55")
            if res.complete:
                final_payload = res.payload
        self.assertEqual(final_payload, payload)
        # 1 FF FC + periodic CFs (18 CFs -> FC after 3, 6, 9, 12, 15 = 5 more)
        self.assertGreaterEqual(fc_count, 6)

    def test_st_min_decoding_and_sender_wait_overflow_and_timeouts(self) -> None:
        self.assertAlmostEqual(parse_st_min(0x00), 0.0)
        self.assertAlmostEqual(parse_st_min(0x14), 0.020)
        self.assertAlmostEqual(parse_st_min(0x7F), 0.127)
        self.assertAlmostEqual(parse_st_min(0xF1), 0.0001)
        self.assertAlmostEqual(parse_st_min(0xF9), 0.0009)
        self.assertAlmostEqual(parse_st_min(0x80), 0.127)

        clock = _FakeClock(10.0)
        sender = IsoTpSender(bytes(range(30)), n_bs_timeout=0.5, max_wft=2)
        ff = sender.next_frame(now=clock())
        self.assertIsNotNone(ff)
        self.assertTrue(sender.waiting_for_fc)
        self.assertIsNone(sender.next_frame(now=clock()))

        # WAIT extends deadline up to max_wft.
        clock.advance(0.4)
        sender.feed_flow_control(encode_flow_control(status=ISOTP_FS_WAIT), now=clock())
        clock.advance(0.4)
        self.assertIsNone(sender.check_timeout(now=clock()))
        # Overflow aborts transfer.
        with self.assertRaises(IsoTpError):
            sender.feed_flow_control(encode_flow_control(status=ISOTP_FS_OVERFLOW), now=clock())

        # N_Bs timeout when no FC arrives.
        sender2 = IsoTpSender(bytes(range(20)), n_bs_timeout=0.25)
        self.assertIsNotNone(sender2.next_frame(now=1.0))
        self.assertIsNone(sender2.check_timeout(now=1.2))
        self.assertIn("N_Bs timeout", sender2.check_timeout(now=1.26) or "")

        # N_Cr timeout when CF does not arrive.
        rx = IsoTpReceiver(n_cr_timeout=0.3)
        res_ff = rx.feed(segment_payload(bytes(range(20)))[0], arbitration_id=0x7E8, now=2.0)
        self.assertTrue(res_ff.need_flow_control)
        self.assertIsNone(rx.check_timeout(now=2.2))
        self.assertIn("N_Cr timeout", rx.check_timeout(now=2.31) or "")

        # Sequence mismatch and oversized payload overflow FC.
        rx_seq = IsoTpReceiver()
        segs = segment_payload(bytes(range(20)))
        rx_seq.feed(segs[0], arbitration_id=0x7E8, now=0.0)
        bad = rx_seq.feed(segs[2], arbitration_id=0x7E8, now=0.01)
        self.assertIn("sequence mismatch", bad.error or "")

        rx_small = IsoTpReceiver(max_payload=16)
        ov = rx_small.feed(segs[0], arbitration_id=0x7E8, now=0.0)
        self.assertTrue(ov.need_flow_control)
        self.assertIsNotNone(ov.flow_control_frame)
        self.assertEqual(parse_flow_control(ov.flow_control_frame).status, ISOTP_FS_OVERFLOW)  # type: ignore[arg-type]

    def test_isotp_channel_full_loopback_and_timeout(self) -> None:
        clock = _FakeClock(0.0)
        tx_log: list[tuple[int, bytes, bool]] = []
        rx_queue: list[tuple[int, bytes, bool]] = []

        # Simulated ECU responding with a 24-byte multi-frame message when receiving a 20-byte request.
        ecu_rx = IsoTpReceiver(block_size=2, st_min=0)
        ecu_tx_frames: list[bytes] = []
        ecu_resp_payload = b"\x62\x12\x34" + bytes(range(21))

        def _send(arb_id: int, data: bytes, is_ext: bool) -> None:
            tx_log.append((arb_id, data, is_ext))
            pci = (data[0] >> 4) & 0x0F
            if pci == 3 and ecu_tx_frames:
                # Host sent Flow Control -> release remaining CFs.
                while ecu_tx_frames:
                    rx_queue.append((0x7E8, ecu_tx_frames.pop(0), is_ext))
                return
            r = ecu_rx.feed(data, arbitration_id=arb_id, now=clock())
            if r.need_flow_control and r.flow_control_frame is not None:
                rx_queue.append((0x7E8, r.flow_control_frame, is_ext))
            if r.complete:
                segs = list(segment_payload(ecu_resp_payload))
                rx_queue.append((0x7E8, segs[0], is_ext))
                ecu_tx_frames.extend(segs[1:])

        def _recv(timeout_s: float) -> tuple[int, bytes, bool] | None:
            if rx_queue:
                return rx_queue.pop(0)
            clock.advance(timeout_s)
            return None

        chan = IsoTpChannel(
            IsoTpConfig(tx_id=0x7E0, rx_id=0x7E8, n_bs_timeout=0.5, n_cr_timeout=0.5),
            send_frame=_send,
            recv_frame=_recv,
            clock=clock,
            sleep=clock.advance,
        )
        req_payload = b"\x2E\x12\x34" + bytes(range(17))
        resp = chan.request(req_payload, timeout_s=1.0)
        self.assertEqual(resp, ecu_resp_payload)
        self.assertGreaterEqual(len(tx_log), 4)

        # Timeout when ECU is silent.
        chan_silent = IsoTpChannel(
            IsoTpConfig(tx_id=0x7E0, rx_id=0x7E8),
            send_frame=lambda *_a: None,
            recv_frame=lambda dt: (clock.advance(dt), None)[1],
            clock=clock,
            sleep=clock.advance,
        )
        with self.assertRaises(IsoTpTimeoutError):
            chan_silent.request(b"\x22\x00\x01", timeout_s=0.1)


class _FakeCanBus:
    """In-memory virtual python-can Bus for deterministic testing without hardware."""

    _channels: dict[str, list["_FakeCanBus"]] = {}
    _lock = threading.Lock()

    def __init__(self, *, interface: str, channel: object, **kwargs) -> None:
        self.interface = interface
        self.channel = str(channel)
        self.kwargs = dict(kwargs)
        self._rx: list[object] = []
        self._cond = threading.Condition(threading.Lock())
        self.closed = False
        with self._lock:
            self._channels.setdefault(self.channel, []).append(self)

    def send(self, msg, timeout: float = 0.1) -> None:
        del timeout
        with self._lock:
            peers = [p for p in self._channels.get(self.channel, ()) if p is not self]
        for peer in peers:
            with peer._cond:
                peer._rx.append(msg)
                peer._cond.notify_all()

    def recv(self, timeout: float = 0.1):
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while not self._rx:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None
                self._cond.wait(timeout=rem)
            return self._rx.pop(0)

    def shutdown(self) -> None:
        self.closed = True
        with self._lock:
            lst = self._channels.get(self.channel)
            if lst and self in lst:
                lst.remove(self)


class _FakeCanModule:
    class BusState:
        ACTIVE = "ACTIVE"
        PASSIVE = "PASSIVE"

    class Message:
        def __init__(
            self,
            *,
            arbitration_id: int,
            data: bytes,
            is_extended_id: bool = False,
            is_remote_frame: bool = False,
            is_error_frame: bool = False,
            timestamp: float = 0.0,
        ) -> None:
            self.arbitration_id = arbitration_id
            self.data = bytes(data)
            self.dlc = len(self.data)
            self.is_extended_id = is_extended_id
            self.is_remote_frame = is_remote_frame
            self.is_error_frame = is_error_frame
            self.timestamp = timestamp

    Bus = _FakeCanBus

    @staticmethod
    def detect_available_configs(interfaces=None):
        if interfaces and "socketcan" in interfaces:
            return [{"interface": "socketcan", "channel": "can0"}]
        return []


class PythonCanTransportTests(unittest.TestCase):
    """Tests for PythonCanTransport across virtual loopback and backend kwargs."""

    def test_virtual_bus_loopback_and_run_transport(self) -> None:
        prov = PythonCanTransport(can_module=_FakeCanModule)
        avail, _detail = prov.is_available()
        self.assertTrue(avail)
        self.assertIn("socketcan", prov.supported_interfaces())
        self.assertIn("slcan", prov.supported_interfaces())
        self.assertIn("gs_usb", prov.supported_interfaces())
        self.assertIn("kvaser", prov.supported_interfaces())
        self.assertIn("vector", prov.supported_interfaces())
        self.assertIn("virtual", prov.supported_interfaces())
        discovered = prov.discover()
        self.assertTrue(any(d.interface == "pcan" and d.channel == "PCAN_USBBUS1" for d in discovered))

        # Verify listen_only maps to BusState.PASSIVE for PCAN and does not pass state for socketcan.
        with prov.open(
            TransportConfig(provider_id="python-can", interface="pcan", channel="PCAN_USBBUS1", listen_only=True)
        ) as pcan_conn:
            self.assertEqual(pcan_conn.bus.kwargs.get("state"), _FakeCanModule.BusState.PASSIVE)
        with prov.open(
            TransportConfig(provider_id="python-can", interface="socketcan", channel="can0", listen_only=True)
        ) as sock_conn:
            self.assertNotIn("state", sock_conn.bus.kwargs)

        ch_name = f"vq_test_virt_{time.monotonic_ns()}"
        cfg_a = TransportConfig(provider_id="python-can", interface="virtual", channel=ch_name)
        cfg_b = TransportConfig(provider_id="python-can", interface="virtual", channel=ch_name)
        with prov.open(cfg_a) as conn_a, prov.open(cfg_b) as conn_b:
            conn_a.send_frame(0x6F0, b"\x01\x02\x03\x04\x05\x06\x07\x08")
            rx = conn_b.recv_frame(timeout_s=0.5)
            self.assertIsNotNone(rx)
            assert rx is not None
            self.assertEqual(rx.arbitration_id, 0x6F0)
            self.assertEqual(rx.data, b"\x01\x02\x03\x04\x05\x06\x07\x08")

        # Exercise run_transport over virtual python-can bus.
        ch_rt = f"vq_test_rt_{time.monotonic_ns()}"
        stop = threading.Event()
        events: list[object] = []
        reg = TransportRegistry((prov,))
        t = threading.Thread(
            target=run_transport,
            args=(
                PcanConfiguration(
                    channel=ch_rt,
                    can_id=0x6F0,
                    provider_id="python-can",
                    interface="virtual",
                ),
                stop,
                events.append,
            ),
            kwargs={"registry": reg},
            daemon=True,
        )
        t.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if any(isinstance(e, SourceStatus) and e.state == "connected" for e in events):
                break
            time.sleep(0.01)
        with prov.open(TransportConfig(provider_id="python-can", interface="virtual", channel=ch_rt)) as tx_peer:
            tx_peer.send_frame(0x6F0, b"\x11\x22\x33\x44\x55\x66\x77\x88")
            deadline2 = time.monotonic() + 2.0
            while time.monotonic() < deadline2:
                if any(isinstance(e, FrameRecord) and e.arbitration_id == 0x6F0 for e in events):
                    break
                time.sleep(0.01)
        stop.set()
        t.join(timeout=2.0)
        self.assertTrue(any(isinstance(e, FrameRecord) and e.data == b"\x11\x22\x33\x44\x55\x66\x77\x88" for e in events))
        self.assertTrue(any(isinstance(e, SourceStatus) and e.state == "stopped" for e in events))


class _MockJ2534Dll:
    """In-memory SAE J2534-1 (04.04) DLL stub for cross-platform contract testing."""

    def __init__(self, *, fail_open: bool = False) -> None:
        self.fail_open = fail_open
        self.opened: list[int] = []
        self.closed: list[int] = []
        self.connected: list[tuple[int, int, int, int]] = []
        self.disconnected: list[int] = []
        self.filters: list[tuple[int, int, bytes, bytes, bytes | None]] = []
        self.tx_msgs: list[tuple[int, int, bytes]] = []
        self.rx_queue: list[PASSTHRU_MSG] = []
        self.vbatt_mv = 12_650
        self.baudrates: list[int] = []
        self.fast_inits = 0
        self.five_baud_addrs: list[int] = []

    def PassThruOpen(self, _name_ptr, dev_id_ptr) -> int:
        if self.fail_open:
            return J2534_ERR_DEVICE_NOT_CONNECTED
        dev_id_ptr._obj.value = 101
        self.opened.append(101)
        return J2534_STATUS_NOERROR

    def PassThruClose(self, device_id: int) -> int:
        self.closed.append(int(device_id))
        return J2534_STATUS_NOERROR

    def PassThruConnect(self, device_id: int, protocol_id: int, flags: int, baudrate: int, ch_id_ptr) -> int:
        ch_id_ptr._obj.value = 202
        self.connected.append((int(device_id), int(protocol_id), int(flags), int(baudrate)))
        return J2534_STATUS_NOERROR

    def PassThruDisconnect(self, channel_id: int) -> int:
        self.disconnected.append(int(channel_id))
        return J2534_STATUS_NOERROR

    def PassThruStartMsgFilter(self, channel_id: int, filter_type: int, mask_ptr, pattern_ptr, fc_ptr, fid_ptr) -> int:
        m = mask_ptr._obj
        p = pattern_ptr._obj
        f_bytes = None
        if fc_ptr is not None:
            f = fc_ptr._obj
            f_bytes = bytes(f.Data[: f.DataSize])
        self.filters.append(
            (int(channel_id), int(filter_type), bytes(m.Data[: m.DataSize]), bytes(p.Data[: p.DataSize]), f_bytes)
        )
        fid_ptr._obj.value = len(self.filters)
        return J2534_STATUS_NOERROR

    def PassThruReadMsgs(self, _channel_id: int, msg_ptr, num_ptr, _timeout_ms: int) -> int:
        if not self.rx_queue:
            num_ptr._obj.value = 0
            return J2534_ERR_BUFFER_EMPTY
        src = self.rx_queue.pop(0)
        dst = msg_ptr._obj
        dst.ProtocolID = src.ProtocolID
        dst.RxStatus = src.RxStatus
        dst.TxFlags = src.TxFlags
        dst.Timestamp = src.Timestamp
        dst.DataSize = src.DataSize
        for i in range(src.DataSize):
            dst.Data[i] = src.Data[i]
        num_ptr._obj.value = 1
        return J2534_STATUS_NOERROR

    def PassThruWriteMsgs(self, channel_id: int, msg_ptr, _num_ptr, _timeout_ms: int) -> int:
        m = msg_ptr._obj
        self.tx_msgs.append((int(channel_id), int(m.ProtocolID), bytes(m.Data[: m.DataSize])))
        return J2534_STATUS_NOERROR

    def PassThruIoctl(self, _handle: int, ioctl_id: int, in_ptr, out_ptr) -> int:
        if ioctl_id == J2534_IOCTL_READ_VBATT:
            out_ptr._obj.value = self.vbatt_mv
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_SET_CONFIG:
            cfg_list: SCONFIG_LIST = in_ptr._obj
            for i in range(cfg_list.NumOfParams):
                self.baudrates.append(int(cfg_list.ConfigPtr[i].Value))
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_FAST_INIT:
            self.fast_inits += 1
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_FIVE_BAUD_INIT:
            in_arr: SBYTE_ARRAY = in_ptr._obj
            out_arr: SBYTE_ARRAY = out_ptr._obj
            self.five_baud_addrs.append(int(in_arr.BytePtr[0]))
            out_arr.BytePtr[0] = 0xE9
            out_arr.BytePtr[1] = 0x8F
            out_arr.NumOfBytes = 2
            return J2534_STATUS_NOERROR
        return J2534_STATUS_NOERROR


class J2534TransportTests(unittest.TestCase):
    """Windows PassThru 04.04 registry discovery and mocked DLL contract tests."""

    def test_windows_registry_discovery_and_deduplication(self) -> None:
        fake_reg = [
            (
                r"SOFTWARE\PassThruSupport.04.04",
                "OpenPort 2.0",
                {
                    "Name": "Tactrix OpenPort 2.0 J2534",
                    "Vendor": "Tactrix Inc.",
                    "FunctionLibrary": r"C:\Windows\SysWOW64\op20pt32.dll",
                    "CAN": 1,
                    "ISO15765": 1,
                    "ISO9141": 1,
                    "ISO14230": 1,
                },
            ),
            (
                r"SOFTWARE\WOW6432Node\PassThruSupport.04.04",
                "OpenPort 2.0",
                {
                    "Name": "Tactrix OpenPort 2.0 J2534",
                    "Vendor": "Tactrix Inc.",
                    "FunctionLibrary": r"C:\Windows\SysWOW64\op20pt32.dll",
                    "CAN": 1,
                },
            ),
            (
                r"SOFTWARE\WOW6432Node\PassThruSupport.04.04",
                "SM2PRO",
                {
                    "Name": "SM2 USB",
                    "Vendor": "Scanmatik",
                    "FunctionLibrary": r"C:\Program Files (x86)\Scanmatik\smj2534.dll",
                    "CAN": 1,
                    "ISO15765": 1,
                },
            ),
            (
                r"SOFTWARE\PassThruSupport.04.04",
                "BrokenEntry",
                {"Name": "No DLL"},
            ),
        ]
        devs = discover_j2534_devices(registry_reader=lambda: fake_reg)
        self.assertEqual(len(devs), 2)
        self.assertEqual(devs[0].name, "Tactrix OpenPort 2.0 J2534")
        self.assertIn("iso15765", devs[0].protocols)
        self.assertIn("iso9141", devs[0].protocols)
        self.assertEqual(devs[1].vendor, "Scanmatik")

        prov = J2534Transport(registry_reader=lambda: fake_reg)
        discovered = prov.discover()
        self.assertEqual(len(discovered), 2)
        self.assertEqual(discovered[0].provider_id, "j2534")
        self.assertEqual(discovered[0].channel, r"C:\Windows\SysWOW64\op20pt32.dll")

    def test_mocked_dll_can_iso15765_and_kline_contracts(self) -> None:
        # 1. CAN mode + READ_VBATT
        dll_can = _MockJ2534Dll()
        prov_can = J2534Transport(dll_loader=lambda _path: dll_can)
        cfg_can = TransportConfig(
            provider_id="j2534",
            interface="can",
            channel="mock_op20.dll",
            bitrate=500_000,
        )
        with prov_can.open(cfg_can) as conn:
            self.assertAlmostEqual(conn.read_battery_voltage(), 12.65, places=3)
            conn.send_frame(0x7E0, b"\x02\x09\x04\x00\x00\x00\x00\x00")
            self.assertEqual(dll_can.tx_msgs[0][2], struct.pack(">I", 0x7E0) + b"\x02\x09\x04\x00\x00\x00\x00\x00")
            # Queue an extended CAN RX frame.
            rx_msg = PASSTHRU_MSG()
            rx_msg.ProtocolID = J2534_PROTOCOL_CAN
            rx_msg.RxStatus = J2534_CAN_29BIT_ID
            rx_msg.Timestamp = 2_500_000
            raw = struct.pack(">I", 0x18DAF110) + b"\x03\x49\x04\x01"
            rx_msg.DataSize = len(raw)
            for i, b in enumerate(raw):
                rx_msg.Data[i] = b
            dll_can.rx_queue.append(rx_msg)
            frame = conn.recv_frame(timeout_s=0.1)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.arbitration_id, 0x18DAF110)
            self.assertTrue(frame.is_extended_id)
            self.assertEqual(frame.data, b"\x03\x49\x04\x01")
        self.assertEqual(dll_can.disconnected, [202])
        self.assertEqual(dll_can.closed, [101])

        # 2. ISO15765 hardware ISO-TP mode (installs FLOW_CONTROL_FILTER and skips 4-byte FF indication).
        dll_iso = _MockJ2534Dll()
        prov_iso = J2534Transport(dll_loader=lambda _path: dll_iso)
        with prov_iso.open(
            TransportConfig(provider_id="j2534", interface="iso15765", channel="mock.dll")
        ) as conn:
            self.assertEqual(len(dll_iso.filters), 1)
            self.assertEqual(dll_iso.filters[0][4], struct.pack(">I", 0x7E0))
            conn.send_isotp(0x7E0, b"\x22\x12\x34")
            # Push 4-byte FF indication (should be skipped) followed by complete payload.
            ff_ind = PASSTHRU_MSG()
            ff_ind.ProtocolID = J2534_PROTOCOL_ISO15765
            ff_raw = struct.pack(">I", 0x7E8)
            ff_ind.DataSize = 4
            for i, b in enumerate(ff_raw):
                ff_ind.Data[i] = b
            full_msg = PASSTHRU_MSG()
            full_msg.ProtocolID = J2534_PROTOCOL_ISO15765
            full_raw = struct.pack(">I", 0x7E8) + b"\x62\x12\x34\xAB\xCD"
            full_msg.DataSize = len(full_raw)
            for i, b in enumerate(full_raw):
                full_msg.Data[i] = b
            dll_iso.rx_queue.extend([ff_ind, full_msg])
            self.assertEqual(conn.recv_isotp(0x7E8, timeout_s=0.2), b"\x62\x12\x34\xAB\xCD")

        # 3. ISO9141 K-Line mode + IOCTLs.
        dll_k = _MockJ2534Dll()
        prov_k = J2534Transport(dll_loader=lambda _path: dll_k)
        with prov_k.open(
            TransportConfig(provider_id="j2534", interface="iso9141", channel="mock.dll", bitrate=4800)
        ) as conn:
            conn.set_baudrate(10_400)
            self.assertEqual(dll_k.baudrates, [10_400])
            conn.fast_init()
            self.assertEqual(dll_k.fast_inits, 1)
            kb = conn.five_baud_init(0x33)
            self.assertEqual(kb, b"\xE9\x8F")
            self.assertEqual(conn.write_bytes(b"\x80\x10\xF0\x01\xBF\x40"), 6)

        # 4. Open failure surfaces J2534Error cleanly.
        prov_fail = J2534Transport(dll_loader=lambda _path: _MockJ2534Dll(fail_open=True))
        with self.assertRaises(J2534Error) as ctx:
            prov_fail.open(TransportConfig(provider_id="j2534", interface="can", channel="mock.dll"))
        self.assertEqual(ctx.exception.code_name, "ERR_DEVICE_NOT_CONNECTED")


class _MockSerialPort:
    """Deterministic half-duplex K-Line serial stub with optional automatic TX echo."""

    def __init__(self, port: str, baudrate: int, timeout: float, *, echo: bool = True) -> None:
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.echo = echo
        self.closed = False
        self.break_history: list[bool] = []
        self._break_condition = False
        self.on_break_count_reply: tuple[int, bytes] | None = None
        self.tx_log: list[bytes] = []
        self.rx_buf = bytearray()

    @property
    def break_condition(self) -> bool:
        return self._break_condition

    @break_condition.setter
    def break_condition(self, value: bool) -> None:
        self._break_condition = bool(value)
        self.break_history.append(self._break_condition)
        if self.on_break_count_reply is not None and len(self.break_history) == self.on_break_count_reply[0]:
            self.rx_buf.extend(self.on_break_count_reply[1])
            self.on_break_count_reply = None

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_log.append(raw)
        if self.echo:
            self.rx_buf = bytearray(raw) + self.rx_buf
        return len(raw)

    def read(self, n: int) -> bytes:
        chunk = bytes(self.rx_buf[:n])
        del self.rx_buf[:n]
        return chunk

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self.rx_buf.clear()

    def reset_output_buffer(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class SerialKlineTransportTests(unittest.TestCase):
    """Tests for SerialKlineTransport discovery, echo stripping, fast init, and 5-baud init."""

    def test_serial_kline_echo_strip_fast_init_and_five_baud_init(self) -> None:
        created: list[_MockSerialPort] = []

        def _factory(port: str, baud: int, timeout: float) -> _MockSerialPort:
            sp = _MockSerialPort(port, baud, timeout, echo=True)
            created.append(sp)
            return sp

        prov = SerialKlineTransport(
            serial_factory=_factory,
            port_lister=lambda: [("/dev/ttyUSB0", "FT232R USB UART")],
        )
        devs = prov.discover()
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0].channel, "/dev/ttyUSB0")

        cfg = TransportConfig(provider_id="serial-kline", interface="ssm", channel="/dev/ttyUSB0", bitrate=4800)
        conn = prov.open(cfg)
        conn._sleep = lambda _s: None
        try:
            sp = created[0]
            # Write with automatic single-wire echo stripping leaves ECU reply intact.
            sp.rx_buf.extend(b"\x80\xF0\x10\x02\xFF\x12\x93")
            self.assertEqual(conn.write_bytes(b"\x80\x10\xF0\x01\xBF\x40", strip_echo=True), 6)
            reply = conn.read_bytes(7, timeout_s=0.1)
            self.assertEqual(reply, b"\x80\xF0\x10\x02\xFF\x12\x93")

            # Fast init toggles break_condition True -> False.
            conn.fast_init()
            self.assertEqual(sp.break_history[-2:], [True, False])

            # 5-baud init sends 10 bit transitions and replies with ~KB2.
            sp.break_history.clear()
            sp.on_break_count_reply = (10, b"\x55\x08\x08")
            hdr = conn.five_baud_init(0x33)
            self.assertEqual(hdr, b"\x55\x08\x08")
            self.assertEqual(len(sp.break_history), 10)
            self.assertEqual(sp.tx_log[-1], bytes([0x08 ^ 0xFF]))

            # Echo mismatch raises TransportError.
            sp.echo = False
            sp.rx_buf.extend(b"\xDE\xAD")
            with self.assertRaises(TransportError):
                conn.write_bytes(b"\xAA\xBB", strip_echo=True)
        finally:
            conn.close()
        self.assertTrue(created[0].closed)


class ExternalSensorsAndTimelineMergeTests(unittest.TestCase):
    """Tests for Innovate/AEM wideband, GPS NMEA, UDP input, and shared timeline + MLG recording."""

    def test_parsers_innovate_aem_nmea_and_udp(self) -> None:
        # 1. Innovate MTS ISP2 packet: 2 words (0xB2 0x82), status=0, af_mult=147 (14.7), raw_lambda=500 -> lambda=1.000, AFR=14.700.
        af_mult = 147  # 0b10010011 -> bit7=1 (in d0 bit0), bits6..0=0x13 (in d1)
        d0 = 0x40 | ((af_mult >> 7) & 0x01)
        d1 = af_mult & 0x7F
        raw_lam = 500  # (500 + 500) / 1000 = 1.000
        d2 = (raw_lam >> 7) & 0x3F
        d3 = raw_lam & 0x7F
        pkt = bytes([0xB2, 0x82, d0, d1, d2, d3])
        innov = InnovateMtsParser()
        s_in = innov.feed_bytes(b"\x00\xFF" + pkt, now=1.0)
        self.assertEqual(len(s_in), 1)
        self.assertAlmostEqual(s_in[0].values["ext:wb_lambda"], 1.0, places=3)
        self.assertAlmostEqual(s_in[0].values["ext:wb_afr"], 14.7, places=2)

        # 2. AEM UEGO ASCII serial.
        aem_ser = AemUegoSerialParser()
        s_as = aem_ser.feed_bytes(b"12.5\r\n12.8\r\n", now=2.0)
        self.assertEqual(len(s_as), 2)
        self.assertAlmostEqual(s_as[0].values["ext:wb_afr"], 12.5, places=2)
        self.assertAlmostEqual(s_as[1].values["ext:wb_lambda"], 12.8 / 14.7, places=3)

        # 3. AEM X-Series CAN (0x180): lambda=0.8500 (8500), O2=0.0%, vbat=13.800V, valid=0x80.
        aem_can = AemXSeriesCanParser()
        data_ok = struct.pack(">HhHBB", 8500, 0, 13800, 0x80, 0x00)
        s_ac = aem_can.feed_can_frame(FrameRecord(0x180, data_ok, 0.0, 3.0))
        self.assertEqual(len(s_ac), 1)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_lambda"], 0.85, places=4)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_afr"], 0.85 * 14.7, places=2)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_vbat"], 13.8, places=2)
        # Fault bit set -> ignored.
        data_fault = struct.pack(">HhHBB", 8500, 0, 13800, 0x80, 0x40)
        self.assertEqual(aem_can.feed_can_frame(FrameRecord(0x180, data_fault, 0.0, 3.1)), [])

        # 4. GPS NMEA 0183 RMC + GGA with XOR checksum validation.
        def _nmea(body: str) -> bytes:
            cs = 0
            for c in body:
                cs ^= ord(c)
            return f"${body}*{cs:02X}\r\n".encode("ascii")

        gps = NmeaGpsParser()
        rmc = _nmea("GPRMC,123519,A,3540.8000,N,13945.9000,E,54.0,84.4,230326,003.1,W")
        gga = _nmea("GPGGA,123519,3540.8000,N,13945.9000,E,1,09,0.9,42.5,M,39.0,M,,")
        bad = b"$GPRMC,123519,A,3540.8000,N,13945.9000,E,54.0,84.4,230326,003.1,W*00\r\n"
        s_gps = gps.feed_bytes(bad + rmc + gga, now=4.0)
        self.assertEqual(len(s_gps), 2)
        self.assertAlmostEqual(s_gps[0].values["ext:gps_lat"], 35.68, places=4)
        self.assertAlmostEqual(s_gps[0].values["ext:gps_lon"], 139.765, places=4)
        self.assertAlmostEqual(s_gps[0].values["ext:gps_speed_kmh"], 54.0 * 1.852, places=2)
        self.assertAlmostEqual(s_gps[1].values["ext:gps_alt_m"], 42.5, places=1)
        self.assertEqual(s_gps[1].values["ext:gps_sats"], 9.0)

        # 5. UDP JSON and key=value parser.
        udp_p = UdpJsonSensorParser()
        s_u1 = udp_p.parse_datagram(b'{"wb_afr": 11.9, "fuel_psi": 51.5}', now=5.0)
        self.assertIsNotNone(s_u1)
        assert s_u1 is not None
        self.assertAlmostEqual(s_u1.values["ext:wb_afr"], 11.9)
        self.assertAlmostEqual(s_u1.values["ext:fuel_psi"], 51.5)
        s_u2 = udp_p.parse_datagram(b"oil_psi=62.4, ethanol_pct=85", now=5.1)
        self.assertIsNotNone(s_u2)
        assert s_u2 is not None
        self.assertAlmostEqual(s_u2.values["ext:oil_psi"], 62.4)
        self.assertAlmostEqual(s_u2.values["ext:ethanol_pct"], 85.0)

    def test_udp_sensor_merges_onto_shared_timeline_and_records_in_mlg(self) -> None:
        prov = ExternalSensorTransport()
        conn = prov.open(
            TransportConfig(provider_id="external-sensor", interface="udp_json", channel="127.0.0.1:0")
        )
        self.assertIsNotNone(conn.bound_port)
        port = conn.bound_port
        assert port is not None

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json")
            mlg_path = Path(td) / "merged.mlg"
            try:
                sid = ctrl.attach_external_sensor(
                    conn.config,
                    sensor_id="udp-wb",
                    connection=conn,
                    start_thread=True,
                )
                self.assertIn(sid, ctrl.active_external_sensors())

                # Send a real UDP datagram on loopback so the sensor thread ingests ext:wb_afr.
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    sender.sendto(b'{"wb_afr": 12.45, "gps_speed_kmh": 98.5}', ("127.0.0.1", port))

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    ctrl.pump()
                    if "ext:wb_afr" in ctrl.model.external_values:
                        break
                    time.sleep(0.01)

                self.assertAlmostEqual(ctrl.model.value("ext:wb_afr"), 12.45, places=3)
                self.assertAlmostEqual(ctrl.metric_value("ext:gps_speed_kmh"), 98.5, places=3)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ext:wb_afr"))
                self.assertIsNotNone(ctrl.catalog.get("ext:gps_speed_kmh"))

                # External channels appear on the shared live TimeSeriesBuffer timeline.
                win = ctrl.series_window(("ext:wb_afr", "ext:gps_speed_kmh"))
                self.assertTrue(win.times)
                self.assertAlmostEqual(win.series["ext:wb_afr"][-1], 12.45, places=3)

                # Record ECU demo snapshots + merged external sensor channels into one .mlg file.
                self.assertTrue(ctrl.start_demo(0x6F0))
                self.assertTrue(ctrl.start_recording(mlg_path))
                rec_deadline = time.monotonic() + 2.5
                while time.monotonic() < rec_deadline:
                    ctrl.pump()
                    if ctrl.model.recorded_groups >= 3:
                        break
                    time.sleep(0.01)
                ctrl.stop_recording()
                ctrl.stop_source()
                ctrl.detach_external_sensor(sid)
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
            finally:
                ctrl.close(timeout=2.0)

            self.assertTrue(mlg_path.is_file())
            val = mlvlg.validate_mlg(mlg_path)
            self.assertGreaterEqual(val.data_records, 1)
            # Confirm recorded MLG fields and payload rows include both ECU and external sensor channels.
            fields = mlvlg.read_fields(mlg_path)
            field_names = [f.name for f in fields]
            self.assertIn("Ext Wb Afr", field_names)
            self.assertIn("Ext Gps Speed Kmh", field_names)
            raw_mlg = mlg_path.read_bytes()
            data_begin, rec_len, parsed_fields = mlvlg.parse_header_and_fields(mlg_path, raw_mlg)
            afr_offset = mlvlg.record_length(parsed_fields[: field_names.index("Ext Wb Afr")])
            pos = data_begin
            recorded_afrs: list[float] = []
            while pos < len(raw_mlg):
                blk_type = raw_mlg[pos]
                if blk_type == 0:
                    payload = raw_mlg[pos + 4 : pos + 4 + rec_len]
                    recorded_afrs.append(struct.unpack_from(">f", payload, afr_offset)[0])
                    pos += 4 + rec_len + 1
                elif blk_type == 1:
                    pos += 54
                else:
                    break
            self.assertTrue(any(abs(v - 12.45) < 1e-3 for v in recorded_afrs))

    def test_transport_keys_never_persisted_to_settings_json(self) -> None:
        injected = {
            "version": 2,
            "theme": "dark",
            "provider": "j2534",
            "provider_id": "j2534",
            "interface": "iso15765",
            "j2534_dll": r"C:\Windows\SysWOW64\op20pt32.dll",
            "serial_port": "COM4",
            "baudrate": 4800,
            "external_sensors": [{"interface": "udp_json"}],
        }
        parsed = dashboard_settings.normalize(injected)
        doc = dashboard_settings.to_document(parsed)
        for key in dashboard_settings.FORBIDDEN_PERSISTED_KEYS:
            self.assertNotIn(key, doc)

    def test_mcp_discover_adapters_returns_registered_providers_and_devices(self) -> None:
        from tools.can_dashboard.mcp.bridge import HeadlessWorkbenchBridge
        from tools.can_dashboard.mcp.grants import AuthStore
        from tools.can_dashboard.mcp.server import DashboardMcpServer

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_mcp.json")
            try:
                bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=Path(td) / "art")
                server = DashboardMcpServer(
                    bridge,
                    auth=AuthStore(config_dir=Path(td) / "cfg"),
                    port=0,
                    write_runtime_file=False,
                    auto_register_repo_proxies=False,
                )
                resp = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {"action": "discover_adapters"},
                        },
                    },
                    read_only=False,
                )
                self.assertIsNotNone(resp)
                assert resp is not None
                res = resp["result"]
                self.assertFalse(res.get("isError", False))
                body = json.loads(res["content"][0]["text"])
                pids = [p["provider_id"] for p in body["providers"]]
                self.assertIn("python-can", pids)
                self.assertIn("j2534", pids)
                self.assertIn("serial-kline", pids)
                self.assertIn("external-sensor", pids)
                self.assertTrue(isinstance(body["devices"], list))
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
