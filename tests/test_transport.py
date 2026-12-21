"""Unit and integration tests for Step 0B-1 multi-adapter transport layer and shared ISO-TP."""

from __future__ import annotations

import ctypes
import json
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from nulz import settings as dashboard_settings
from nulz.controller import DashboardController
from nulz.model import FrameRecord
from nulz.sources import PcanConfiguration, SourceStatus, run_transport
from nulz.transport import (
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
    J2534_PROTOCOL_ISO14230,
    J2534_PROTOCOL_ISO15765,
    J2534_PROTOCOL_ISO9141,
    J2534_START_OF_MESSAGE,
    J2534_STATUS_NOERROR,
    J2534_TX_INDICATION,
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
    read_pe_bitness,
    segment_payload,
)
from nulz.formats import mlvlg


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
        # 30-byte request crosses block_size=2 boundary (FF + CF1 + CF2 -> FC -> CF3 + CF4).
        req_payload = b"\x2E\x12\x34" + bytes(range(27))
        resp = chan.request(req_payload, timeout_s=1.0)
        self.assertEqual(resp, ecu_resp_payload)
        self.assertGreaterEqual(len(tx_log), 6)

        # Stale frames queued before request() are drained instead of masquerading as a response.
        stale_q: list[tuple[int, bytes, bool]] = [
            (0x7E8, encode_single_frame(b"\x7F\x22\x11"), False),
        ]

        def _send_fresh(_arb_id: int, _data: bytes, is_ext: bool) -> None:
            stale_q.append((0x7E8, encode_single_frame(b"\x62\x00\x01"), is_ext))

        chan_stale = IsoTpChannel(
            IsoTpConfig(tx_id=0x7E0, rx_id=0x7E8),
            send_frame=_send_fresh,
            recv_frame=lambda _dt: stale_q.pop(0) if stale_q else None,
            clock=clock,
            sleep=clock.advance,
        )
        self.assertEqual(chan_stale.request(b"\x22\x00\x01", timeout_s=0.5), b"\x62\x00\x01")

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

    def test_isotp_32bit_ff_foreign_dlc_table21_restart_and_sender_bad_fc(self) -> None:
        # 32-bit escaped First Frame (> 4095 bytes).
        big_payload = bytes((i * 13 + 5) & 0xFF for i in range(4200))
        segs = segment_payload(big_payload, max_payload=8192)
        self.assertEqual(segs[0][:2], b"\x10\x00")
        self.assertEqual(int.from_bytes(segs[0][2:6], "big"), 4200)
        rx_big = IsoTpReceiver(max_payload=8192)
        out_big = None
        for idx, frame in enumerate(segs):
            r = rx_big.feed(frame, arbitration_id=0x7E8, now=idx * 0.001)
            self.assertIsNone(r.error)
            if r.complete:
                out_big = r.payload
        self.assertEqual(out_big, big_payload)

        # Foreign short CAN frame must not abort an active require_exact_dlc=True reception.
        rx_strict = IsoTpReceiver(require_exact_dlc=True)
        segs_20 = segment_payload(bytes(range(20)))
        self.assertTrue(rx_strict.feed(segs_20[0], arbitration_id=0x7E8, now=0.0).need_flow_control)
        ign = rx_strict.feed(b"\x01\x02\x03", arbitration_id=0x180, now=0.01)
        self.assertFalse(ign.accepted)
        self.assertIsNone(ign.error)
        self.assertIsNone(rx_strict.error)
        self.assertIsNone(rx_strict.feed(segs_20[1], arbitration_id=0x7E8, now=0.02).error)
        done = rx_strict.feed(segs_20[2], arbitration_id=0x7E8, now=0.03)
        self.assertTrue(done.complete)
        self.assertEqual(done.payload, bytes(range(20)))

        # ISO 15765-2 Table 21: SF from same peer aborts in-progress multi-frame and completes.
        rx_t21 = IsoTpReceiver()
        rx_t21.feed(segs_20[0], arbitration_id=0x7E8, now=0.0)
        nrc = rx_t21.feed(encode_single_frame(b"\x7F\x22\x31"), arbitration_id=0x7E8, now=0.02)
        self.assertTrue(nrc.complete)
        self.assertEqual(nrc.payload, b"\x7F\x22\x31")

        # Corrupted Flow Control marks IsoTpSender errored and clears waiting_for_fc.
        sender = IsoTpSender(bytes(range(20)))
        self.assertIsNotNone(sender.next_frame(now=0.0))
        with self.assertRaises(IsoTpError):
            sender.feed_flow_control(b"\x3F\x00\x00", now=0.01)
        self.assertIsNotNone(sender.error)
        self.assertFalse(sender.waiting_for_fc)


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
        # Absent PCAN adapters must not be fabricated when detect_available_configs returns none.
        self.assertFalse(any(d.interface == "pcan" for d in discovered))
        self.assertTrue(any(d.interface == "virtual" and d.channel == "vcan0" for d in discovered))

        # Verify listen_only & backend kwargs across PCAN, Kvaser, slcan, Vector, gs_usb, socketcan.
        self.assertTrue(prov.supports_hardware_listen_only("pcan"))
        self.assertTrue(prov.supports_hardware_listen_only("kvaser"))
        self.assertTrue(prov.supports_hardware_listen_only("slcan"))
        self.assertTrue(prov.supports_hardware_listen_only("vector"))
        self.assertFalse(prov.supports_hardware_listen_only("socketcan"))
        self.assertFalse(prov.supports_hardware_listen_only("gs_usb"))

        with prov.open(
            TransportConfig(provider_id="python-can", interface="pcan", channel="PCAN_USBBUS1", listen_only=True)
        ) as pcan_conn:
            self.assertEqual(pcan_conn.bus.kwargs.get("state"), _FakeCanModule.BusState.PASSIVE)
            self.assertTrue(pcan_conn.bus.kwargs.get("ignore_config"))
        with prov.open(
            TransportConfig(provider_id="python-can", interface="kvaser", channel="0", listen_only=True)
        ) as kv_conn:
            self.assertIs(kv_conn.bus.kwargs.get("driver_mode"), False)
            self.assertNotIn("listen_only", kv_conn.bus.kwargs)
            self.assertNotIn("state", kv_conn.bus.kwargs)
            self.assertTrue(kv_conn.bus.kwargs.get("ignore_config"))
        with prov.open(
            TransportConfig(provider_id="python-can", interface="kvaser", channel="0", listen_only=False)
        ) as kv_active:
            self.assertIs(kv_active.bus.kwargs.get("driver_mode"), True)
            self.assertNotIn("listen_only", kv_active.bus.kwargs)
        with prov.open(
            TransportConfig(
                provider_id="python-can",
                interface="slcan",
                channel="/dev/ttyACM0",
                listen_only=True,
                options={"tty_baudrate": 115200},
            )
        ) as sl_conn:
            self.assertTrue(sl_conn.bus.kwargs.get("listen_only"))
            self.assertEqual(sl_conn.bus.kwargs.get("tty_baudrate"), 115200)
            self.assertNotIn("ttyBaudrate", sl_conn.bus.kwargs)
        with prov.open(
            TransportConfig(provider_id="python-can", interface="vector", channel="0", listen_only=True)
        ) as vec_conn:
            self.assertTrue(vec_conn.bus.kwargs.get("listen_only"))
        with prov.open(
            TransportConfig(provider_id="python-can", interface="gs_usb", channel="2:5")
        ) as gs_conn:
            self.assertEqual(gs_conn.bus.kwargs.get("bus"), 2)
            self.assertEqual(gs_conn.bus.kwargs.get("address"), 5)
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
        ch_rt = f"nulz_test_rt_{time.monotonic_ns()}"
        stop = threading.Event()
        events: list[object] = []
        reg = TransportRegistry((prov,))
        t = threading.Thread(
            target=run_transport,
            args=(
                PcanConfiguration(
                    channel=ch_rt,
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
        self.filters: list[tuple[int, int, int, bytes, bytes, bytes | None]] = []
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
            (int(channel_id), int(filter_type), int(m.TxFlags), bytes(m.Data[: m.DataSize]), bytes(p.Data[: p.DataSize]), f_bytes)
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
            rx = out_ptr._obj
            resp = b"\x83\xF1\x10\xC1\xEF\x8F\xC4"
            rx.DataSize = len(resp)
            for i, b in enumerate(resp):
                rx.Data[i] = b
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
        devs = discover_j2534_devices(
            registry_reader=lambda: fake_reg,
            allow_bridged_32bit=True,
        )
        self.assertEqual(len(devs), 2)
        self.assertEqual(devs[0].name, "Tactrix OpenPort 2.0 J2534")
        self.assertIn("iso15765", devs[0].protocols)
        self.assertIn("iso9141", devs[0].protocols)
        self.assertEqual(devs[1].vendor, "Scanmatik")

        prov = J2534Transport(
            registry_reader=lambda: fake_reg,
            allow_bridged_32bit=True,
        )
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
            # Queue a TX_INDICATION (must be skipped) before the real extended CAN RX frame.
            tx_ind = PASSTHRU_MSG()
            tx_ind.ProtocolID = J2534_PROTOCOL_CAN
            tx_ind.RxStatus = J2534_TX_INDICATION
            tx_ind.DataSize = 4
            rx_msg = PASSTHRU_MSG()
            rx_msg.ProtocolID = J2534_PROTOCOL_CAN
            rx_msg.RxStatus = J2534_CAN_29BIT_ID
            rx_msg.Timestamp = 2_500_000
            raw = struct.pack(">I", 0x18DAF110) + b"\x03\x49\x04\x01"
            rx_msg.DataSize = len(raw)
            for i, b in enumerate(raw):
                rx_msg.Data[i] = b
            dll_can.rx_queue.extend([tx_ind, rx_msg])
            frame = conn.recv_frame(timeout_s=0.1)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.arbitration_id, 0x18DAF110)
            self.assertTrue(frame.is_extended_id)
            self.assertEqual(frame.data, b"\x03\x49\x04\x01")
        self.assertEqual(dll_can.disconnected, [202])
        self.assertEqual(dll_can.closed, [101])

        # 1b. Extended 29-bit CAN sets J2534_CAN_29BIT_ID on PASS_FILTER as well as PassThruConnect.
        dll_ext = _MockJ2534Dll()
        prov_ext = J2534Transport(dll_loader=lambda _path: dll_ext)
        with prov_ext.open(
            TransportConfig(
                provider_id="j2534",
                interface="can",
                channel="mock_ext.dll",
                options={"extended_id": True},
            )
        ):
            self.assertTrue(dll_ext.connected[0][2] & J2534_CAN_29BIT_ID)
            self.assertTrue(dll_ext.filters[0][2] & J2534_CAN_29BIT_ID)

        # 2. ISO15765 hardware ISO-TP mode (installs FLOW_CONTROL_FILTER with hex IDs and skips START_OF_MESSAGE).
        dll_iso = _MockJ2534Dll()
        prov_iso = J2534Transport(dll_loader=lambda _path: dll_iso)
        with prov_iso.open(
            TransportConfig(
                provider_id="j2534",
                interface="iso15765",
                channel="mock.dll",
                options={"isotp_tx_id": "0x7E0", "isotp_rx_id": "0x7E8"},
            )
        ) as conn:
            self.assertEqual(len(dll_iso.filters), 1)
            self.assertEqual(dll_iso.filters[0][5], struct.pack(">I", 0x7E0))
            conn.send_isotp(0x7E0, b"\x22\x12\x34")
            # Push START_OF_MESSAGE (even with >4 bytes) followed by complete payload.
            som = PASSTHRU_MSG()
            som.ProtocolID = J2534_PROTOCOL_ISO15765
            som.RxStatus = J2534_START_OF_MESSAGE
            som_raw = struct.pack(">I", 0x7E8) + b"\x10\x14"
            som.DataSize = len(som_raw)
            for i, b in enumerate(som_raw):
                som.Data[i] = b
            full_msg = PASSTHRU_MSG()
            full_msg.ProtocolID = J2534_PROTOCOL_ISO15765
            full_raw = struct.pack(">I", 0x7E8) + b"\x62\x12\x34\xAB\xCD"
            full_msg.DataSize = len(full_raw)
            for i, b in enumerate(full_raw):
                full_msg.Data[i] = b
            dll_iso.rx_queue.extend([som, full_msg])
            self.assertEqual(conn.recv_isotp(0x7E8, timeout_s=0.2), b"\x62\x12\x34\xAB\xCD")

        # 3. ISO14230 / ISO9141 K-Line mode: default 10400 baud, buffered read_bytes(size), and IOCTLs.
        dll_k = _MockJ2534Dll()
        prov_k = J2534Transport(dll_loader=lambda _path: dll_k)
        with prov_k.open(
            TransportConfig(
                provider_id="j2534",
                interface="iso14230",
                channel="mock.dll",
                options={"no_checksum": True},
            )
        ) as conn:
            # Default 500000 CAN bitrate must normalize to 10400 for K-Line, with NO_CHECKSUM flag.
            self.assertEqual(dll_k.connected[0][1], J2534_PROTOCOL_ISO14230)
            self.assertEqual(dll_k.connected[0][3], 10_400)
            self.assertTrue(dll_k.connected[0][2] & 0x200)
            conn.set_baudrate(4_800)
            self.assertEqual(dll_k.baudrates, [4_800])
            fi_rx = conn.fast_init()
            self.assertEqual(dll_k.fast_inits, 1)
            self.assertEqual(fi_rx, b"\x83\xF1\x10\xC1\xEF\x8F\xC4")
            kb = conn.five_baud_init(0x33)
            self.assertEqual(kb, b"\xE9\x8F")
            self.assertEqual(conn.write_bytes(b"\x80\x10\xF0\x01\xBF\x40"), 6)
            # Queue a 0-byte START_OF_MESSAGE followed by a 6-byte frame; read_bytes must buffer remainder.
            k_som = PASSTHRU_MSG()
            k_som.ProtocolID = J2534_PROTOCOL_ISO14230
            k_som.RxStatus = J2534_START_OF_MESSAGE
            k_som.DataSize = 0
            k_msg = PASSTHRU_MSG()
            k_msg.ProtocolID = J2534_PROTOCOL_ISO14230
            k_payload = b"\x80\xF0\x10\x02\xFF\x81"
            k_msg.DataSize = len(k_payload)
            for i, b in enumerate(k_payload):
                k_msg.Data[i] = b
            dll_k.rx_queue.extend([k_som, k_msg])
            self.assertEqual(conn.read_bytes(2, timeout_s=0.1), b"\x80\xF0")
            self.assertEqual(conn.read_bytes(4, timeout_s=0.1), b"\x10\x02\xFF\x81")

        # 4. PE bitness detection rejects mismatched 32/64-bit DLL headers.
        with tempfile.TemporaryDirectory() as td:
            pe32 = Path(td) / "fake32.dll"
            hdr32 = bytearray(0x90)
            hdr32[0:2] = b"MZ"
            struct.pack_into("<I", hdr32, 0x3C, 0x80)
            hdr32[0x80:0x84] = b"PE\x00\x00"
            struct.pack_into("<H", hdr32, 0x84, 0x014C)
            pe32.write_bytes(bytes(hdr32))
            self.assertEqual(read_pe_bitness(str(pe32)), 32)
            pe64 = Path(td) / "fake64.dll"
            hdr64 = bytearray(hdr32)
            struct.pack_into("<H", hdr64, 0x84, 0x8664)
            pe64.write_bytes(bytes(hdr64))
            self.assertEqual(read_pe_bitness(str(pe64)), 64)

        # 5. Open failure surfaces J2534Error cleanly.
        prov_fail = J2534Transport(dll_loader=lambda _path: _MockJ2534Dll(fail_open=True))
        with self.assertRaises(J2534Error) as ctx:
            prov_fail.open(TransportConfig(provider_id="j2534", interface="can", channel="mock.dll"))
        self.assertEqual(ctx.exception.code_name, "ERR_DEVICE_NOT_CONNECTED")

    def test_j2534_32bit_discovery_routing_and_subprocess_rpc_roundtrip(self) -> None:
        from nulz.transport.j2534 import (
            _SubprocessJ2534Api,
            _default_j2534_api_loader,
        )

        def _make_pe(path: Path, machine: int) -> None:
            hdr = bytearray(0x90)
            hdr[0:2] = b"MZ"
            struct.pack_into("<I", hdr, 0x3C, 0x80)
            hdr[0x80:0x84] = b"PE\x00\x00"
            struct.pack_into("<H", hdr, 0x84, machine)
            path.write_bytes(bytes(hdr))

        with tempfile.TemporaryDirectory() as td:
            dll32 = Path(td) / "smj2534.dll"
            dll64 = Path(td) / "op20pt64.dll"
            _make_pe(dll32, 0x014C)
            _make_pe(dll64, 0x8664)

            reg_entries = [
                (
                    r"SOFTWARE\PassThruSupport.04.04",
                    "OpenPort64",
                    {
                        "Name": "OpenPort 2.0",
                        "Vendor": "Tactrix",
                        "FunctionLibrary": str(dll64),
                        "CAN": 1,
                        "ISO15765": 1,
                    },
                ),
                (
                    r"SOFTWARE\WOW6432Node\PassThruSupport.04.04",
                    "SM2PRO",
                    {
                        "Name": "SM2 USB",
                        "Vendor": "Scanmatik",
                        "FunctionLibrary": str(dll32),
                        "CAN": 1,
                        "ISO15765": 1,
                        "ISO14230": 1,
                    },
                ),
            ]
            # With 32-bit bridge enabled, both 64-bit and 32-bit drivers are discovered with bitness metadata.
            both = discover_j2534_devices(
                registry_reader=lambda: reg_entries,
                allow_bridged_32bit=True,
            )
            self.assertEqual(len(both), 2)
            self.assertEqual(both[0].bitness, 64)
            self.assertEqual(both[1].bitness, 32)
            prov = J2534Transport(registry_reader=lambda: reg_entries, allow_bridged_32bit=True)
            disc = prov.discover()
            self.assertIn("[64-bit]", disc[0].label)
            self.assertIn("[32-bit]", disc[1].label)
            self.assertEqual(disc[1].details["bitness"], 32)

            # Without 32-bit bridge available (explicit or auto-detected), 32-bit DLL is filtered out on 64-bit host.
            native_only = discover_j2534_devices(
                registry_reader=lambda: reg_entries,
                allow_bridged_32bit=False,
            )
            self.assertEqual([d.name for d in native_only], ["OpenPort 2.0"])
            with mock.patch("nulz.transport.j2534.find_j2534_bridge_x86", return_value=None):
                auto_no_bridge = discover_j2534_devices(registry_reader=lambda: reg_entries)
            self.assertEqual([d.name for d in auto_no_bridge], ["OpenPort 2.0"])

            # WOW64 System32 -> SysWOW64 fallback resolves 32-bit DLLs registered under System32.
            syswow_dir = Path(td) / "Windows" / "SysWOW64"
            syswow_dir.mkdir(parents=True)
            op_dll = syswow_dir / "op20pt32.dll"
            _make_pe(op_dll, 0x014C)
            sys32_alias = str(Path(td) / "Windows" / "System32" / "op20pt32.dll")
            self.assertEqual(read_pe_bitness(sys32_alias), 32)

            # Missing bridge executable fails closed with an actionable TransportError.
            with mock.patch("nulz.transport.j2534.find_j2534_bridge_x86", return_value=None):
                with self.assertRaisesRegex(TransportError, "32-bit bridge helper"):
                    _default_j2534_api_loader(str(dll32))

            # Full binary RPC protocol roundtrip over real stdin/stdout pipes.
            bridge_script = Path(td) / "mock_bridge.py"
            bridge_script.write_text(
                "\n".join(
                    [
                        "import struct, sys",
                        "stdin = sys.stdin.buffer",
                        "stdout = sys.stdout.buffer",
                        "rx_queue = []",
                        "baudrates = []",
                        "def read_exact(n):",
                        "    buf = bytearray()",
                        "    while len(buf) < n:",
                        "        chunk = stdin.read(n - len(buf))",
                        "        if not chunk: return b''",
                        "        buf.extend(chunk)",
                        "    return bytes(buf)",
                        "def send(status, body=b''):",
                        "    payload = struct.pack('<i', status) + body",
                        "    stdout.write(struct.pack('<I', len(payload)) + payload)",
                        "    stdout.flush()",
                        "def dec_msg(buf, off):",
                        "    proto, rx, tx, ts, ex, sz = struct.unpack_from('<6I', buf, off)",
                        "    off += 24",
                        "    return (proto, rx, tx, ts, ex, buf[off:off+sz]), off + sz",
                        "def enc_msg(proto, rx, tx, ts, ex, data):",
                        "    return struct.pack('<6I', proto, rx, tx, ts, ex, len(data)) + data",
                        "while True:",
                        "    hdr = read_exact(4)",
                        "    if not hdr: break",
                        "    (plen,) = struct.unpack('<I', hdr)",
                        "    req = read_exact(plen)",
                        "    if not req: break",
                        "    op, body = req[0], req[1:]",
                        "    if op == 0x00:",
                        "        send(0, struct.pack('<I', 32))",
                        "    elif op == 0x01:",
                        "        (n,) = struct.unpack_from('<I', body, 0)",
                        "        dll = body[4:4+n].decode('utf-8')",
                        "        if 'bad' in dll:",
                        "            err = b'simulated load failure'",
                        "            send(-2, struct.pack('<I', len(err)) + err)",
                        "        else:",
                        "            send(0)",
                        "    elif op == 0x02:",
                        "        send(0, struct.pack('<I', 101))",
                        "    elif op == 0x03:",
                        "        send(0)",
                        "    elif op == 0x04:",
                        "        send(0, struct.pack('<I', 202))",
                        "    elif op == 0x05:",
                        "        send(0)",
                        "    elif op == 0x06:",
                        "        if not rx_queue:",
                        "            send(0x10, struct.pack('<I', 0))",
                        "        else:",
                        "            m = rx_queue.pop(0)",
                        "            send(0, struct.pack('<I', 1) + enc_msg(*m))",
                        "    elif op == 0x07:",
                        "        ch, to, cnt = struct.unpack_from('<3I', body, 0)",
                        "        m, _ = dec_msg(body, 12)",
                        "        # Echo back a deterministic reply for K-Line / CAN / ISO15765",
                        "        if m[0] == 4:",
                        "            rx_queue.append((4, 0, 0, 1000, 0, b'\\x82\\xF1\\x18\\x7E\\x00\\x09'))",
                        "        elif m[0] == 5:",
                        "            rx_queue.append((5, 0, 0, 2000000, 0, struct.pack('>I', 0x7E8) + b'\\x02\\x50\\x01'))",
                        "        send(0, struct.pack('<I', cnt))",
                        "    elif op == 0x08:",
                        "        send(0, struct.pack('<I', 303))",
                        "    elif op == 0x09:",
                        "        send(0)",
                        "    elif op == 0x0A:",
                        "        ch, iid = struct.unpack_from('<2I', body, 0)",
                        "        if iid == 0x03:",
                        "            send(0, struct.pack('<I', 12450))",
                        "        elif iid == 0x02:",
                        "            (n,) = struct.unpack_from('<I', body, 8)",
                        "            off = 12",
                        "            for _ in range(n):",
                        "                p, v = struct.unpack_from('<2I', body, off)",
                        "                off += 8",
                        "                if p == 1: baudrates.append(v)",
                        "            send(0)",
                        "        elif iid == 0x04:",
                        "            send(0, struct.pack('<I', 2) + b'\\xE9\\x8F')",
                        "        elif iid == 0x05:",
                        "            send(0, enc_msg(4, 0, 0, 0, 0, b'\\x83\\xF1\\x18\\xC1\\xEF\\x8F\\xC8'))",
                        "        else:",
                        "            send(0)",
                        "    elif op == 0x0B:",
                        "        msg = b'bridge mock ok'",
                        "        send(0, struct.pack('<I', len(msg)) + msg)",
                        "    elif op == 0x0F:",
                        "        send(0)",
                        "        break",
                    ]
                ),
                encoding="utf-8",
            )

            # Bad DLL load fails cleanly and closes bridge subprocess.
            with self.assertRaisesRegex(TransportError, "simulated load failure"):
                _SubprocessJ2534Api(
                    str(Path(td) / "bad.dll"),
                    bridge_command=[sys.executable, str(bridge_script)],
                )

            # Full J2534Connection over RPC bridge for K-Line ISO14230 + CAN.
            prov_rpc = J2534Transport(
                dll_loader=lambda path: _SubprocessJ2534Api(
                    path, bridge_command=[sys.executable, str(bridge_script)]
                )
            )
            with prov_rpc.open(
                TransportConfig(
                    provider_id="j2534",
                    interface="iso14230",
                    channel=str(dll32),
                    bitrate=10_400,
                )
            ) as conn:
                self.assertAlmostEqual(conn.read_battery_voltage(), 12.45, places=3)
                self.assertEqual(conn.fast_init(b"\x81\x18\xF1\x81"), b"\x83\xF1\x18\xC1\xEF\x8F\xC8")
                self.assertEqual(conn.five_baud_init(0x18), b"\xE9\x8F")
                conn.set_baudrate(57_600)
                conn.set_kline_timings(p3_min=10, p4_min=2, loopback=0)
                conn.write_bytes(b"\x81\x18\xF1\x3E")
                self.assertEqual(conn.read_kline_message(timeout_s=1.0), b"\x82\xF1\x18\x7E\x00\x09")
                conn.flush()

            with prov_rpc.open(
                TransportConfig(
                    provider_id="j2534",
                    interface="can",
                    channel=str(dll32),
                    bitrate=500_000,
                )
            ) as conn_can:
                conn_can.send_frame(0x7E0, b"\x02\x10\x01")
                frame = conn_can.recv_frame(timeout_s=1.0)
                self.assertIsNotNone(frame)
                assert frame is not None
                self.assertEqual(frame.arbitration_id, 0x7E8)
                self.assertEqual(frame.data, b"\x02\x50\x01")

    @unittest.skipUnless(sys.platform == "win32", "Windows live 32-bit J2534 bridge ABI test")
    def test_windows_compiled_32bit_bridge_against_real_x86_passthru_dll(self) -> None:
        from nulz.transport.j2534 import find_j2534_bridge_x86
        from nulz.transport.j2534_bridge.build import find_msvc_vcvars32

        bridge = find_j2534_bridge_x86()
        vc = find_msvc_vcvars32()
        if bridge is None or vc is None:
            self.skipTest("compiled nulz-j2534-x86.exe or MSVC x86 not available")
        vcvars_path, vcvars_args = vc
        with tempfile.TemporaryDirectory() as td:
            dll_src = Path(td) / "mock_pt32.c"
            dll_def = Path(td) / "mock_pt32.def"
            dll_out = Path(td) / "mock_pt32.dll"
            bat_path = Path(td) / "build_mock_pt32.cmd"
            dll_src.write_text(
                "\n".join(
                    [
                        "#include <stdint.h>",
                        "#include <stdio.h>",
                        "#include <string.h>",
                        "typedef struct {",
                        "    uint32_t ProtocolID, RxStatus, TxFlags, Timestamp, DataSize, ExtraDataIndex;",
                        "    uint8_t Data[4128];",
                        "} PT_MSG;",
                        "typedef struct { uint32_t Parameter, Value; } PT_SCONFIG;",
                        "typedef struct { uint32_t NumOfParams; PT_SCONFIG *ConfigPtr; } PT_SCONFIG_LIST;",
                        "typedef struct { uint32_t NumOfBytes; uint8_t *BytePtr; } PT_SBYTE_ARRAY;",
                        "static PT_MSG g_rx; static int g_has_rx = 0;",
                        "long __stdcall PassThruOpen(void *pName, uint32_t *pDev) {",
                        "    (void)pName;",
                        "    printf(\"noisy vendor stdout\\n\"); fflush(stdout);",
                        "    *pDev = 7; return 0;",
                        "}",
                        "long __stdcall PassThruClose(uint32_t dev) { (void)dev; return 0; }",
                        "long __stdcall PassThruConnect(uint32_t dev, uint32_t p, uint32_t f, uint32_t b, uint32_t *ch) {",
                        "    (void)dev; (void)p; (void)f; (void)b; *ch = 11; return 0;",
                        "}",
                        "long __stdcall PassThruDisconnect(uint32_t ch) { (void)ch; return 0; }",
                        "long __stdcall PassThruStartMsgFilter(uint32_t ch, uint32_t ft, PT_MSG *m, PT_MSG *p, PT_MSG *fc, uint32_t *fid) {",
                        "    (void)ch; (void)ft; (void)m; (void)p; (void)fc; *fid = 19; return 0;",
                        "}",
                        "long __stdcall PassThruStopMsgFilter(uint32_t ch, uint32_t fid) { (void)ch; (void)fid; return 0; }",
                        "long __stdcall PassThruWriteMsgs(uint32_t ch, PT_MSG *msgs, uint32_t *cnt, uint32_t to) {",
                        "    (void)ch; (void)to;",
                        "    printf(\"tx debug\\n\"); fflush(stdout);",
                        "    if (*cnt > 0) { g_rx = msgs[0]; g_rx.Data[0] ^= 0x40; g_has_rx = 1; }",
                        "    return 0;",
                        "}",
                        "long __stdcall PassThruReadMsgs(uint32_t ch, PT_MSG *msgs, uint32_t *cnt, uint32_t to) {",
                        "    (void)ch; (void)to;",
                        "    if (!g_has_rx) { *cnt = 0; return 0x10; }",
                        "    msgs[0] = g_rx; g_has_rx = 0; *cnt = 1; return 0;",
                        "}",
                        "long __stdcall PassThruIoctl(uint32_t ch, uint32_t iid, void *in_p, void *out_p) {",
                        "    (void)ch;",
                        "    if (iid == 0x03 && out_p) { *(uint32_t *)out_p = 13120; return 0; }",
                        "    if (iid == 0x04 && in_p && out_p) {",
                        "        PT_SBYTE_ARRAY *out_a = (PT_SBYTE_ARRAY *)out_p;",
                        "        if (out_a->NumOfBytes >= 2 && out_a->BytePtr) {",
                        "            out_a->BytePtr[0] = 0xE9; out_a->BytePtr[1] = 0x8F; out_a->NumOfBytes = 2;",
                        "        }",
                        "        return 0;",
                        "    }",
                        "    if (iid == 0x05 && in_p && out_p) {",
                        "        PT_MSG *rx = (PT_MSG *)out_p;",
                        "        const uint8_t rep[7] = {0x83, 0xF1, 0x18, 0xC1, 0xEF, 0x8F, 0xC8};",
                        "        rx->ProtocolID = ((PT_MSG *)in_p)->ProtocolID;",
                        "        rx->DataSize = 7; memcpy(rx->Data, rep, 7); return 0;",
                        "    }",
                        "    return 0;",
                        "}",
                        "long __stdcall PassThruGetLastError(char *buf) { strcpy(buf, \"x86 ok\"); return 0; }",
                    ]
                ),
                encoding="utf-8",
            )
            dll_def.write_text(
                "\n".join(
                    [
                        "EXPORTS",
                        "    PassThruOpen",
                        "    PassThruClose",
                        "    PassThruConnect",
                        "    PassThruDisconnect",
                        "    PassThruReadMsgs",
                        "    PassThruWriteMsgs",
                        "    PassThruStartMsgFilter",
                        "    PassThruStopMsgFilter",
                        "    PassThruIoctl",
                        "    PassThruGetLastError",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            vcvars_call = f'call "{vcvars_path}"'
            if vcvars_args:
                vcvars_call += " " + " ".join(vcvars_args)
            bat_path.write_text(
                "\r\n".join(
                    (
                        "@echo off",
                        f"{vcvars_call} || exit /b 1",
                        f'cl.exe /nologo /LD /MT "{dll_src}" /Fe:"{dll_out}" /link /DEF:"{dll_def}"',
                    )
                )
                + "\r\n",
                encoding="utf-8",
            )
            res = subprocess.run(["cmd.exe", "/d", "/c", str(bat_path)], cwd=td, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(read_pe_bitness(str(dll_out)), 32)

            prov = J2534Transport()
            # Also pass forward-slash path (as Qt QFileDialog returns on Windows).
            with prov.open(
                TransportConfig(
                    provider_id="j2534",
                    interface="iso14230",
                    channel=str(dll_out).replace("\\", "/"),
                    bitrate=10_400,
                )
            ) as conn:
                self.assertAlmostEqual(conn.read_battery_voltage(), 13.12, places=3)
                self.assertEqual(conn.fast_init(b"\x81\x18\xF1\x81"), b"\x83\xF1\x18\xC1\xEF\x8F\xC8")
                self.assertEqual(conn.five_baud_init(0x18), b"\xE9\x8F")
                conn.set_baudrate(57_600)
                conn.write_bytes(b"\x81\x18\xF1\x3E")
                self.assertEqual(conn.read_kline_message(timeout_s=1.0), b"\xC1\x18\xF1\x3E")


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
        if self._break_condition:
            # Emulate single-wire K-Line break framing noise (0x00) that flush() must discard.
            self.rx_buf.append(0x00)
        if self.on_break_count_reply is not None and len(self.break_history) == self.on_break_count_reply[0]:
            # Pending reply arrives after stop-bit flush (emulated via sleep callback in test).
            pass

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

        # Default bitrate normalizes 500000 CAN default to 4800 (ssm) or 10400 (iso9141).
        cfg_default = TransportConfig(provider_id="serial-kline", interface="iso9141", channel="/dev/ttyUSB0")
        with prov.open(cfg_default) as conn_iso:
            self.assertEqual(conn_iso.config.bitrate, 10_400)

        cfg = TransportConfig(provider_id="serial-kline", interface="ssm", channel="/dev/ttyUSB0", bitrate=4800)
        conn = prov.open(cfg)
        sp = created[-1]
        sleep_calls: list[float] = []

        def _fake_sleep(dt: float) -> None:
            sleep_calls.append(dt)

        orig_reset_input = sp.reset_input_buffer

        def _reset_and_reply() -> None:
            orig_reset_input()
            if sp.on_break_count_reply is not None and len(sp.break_history) == sp.on_break_count_reply[0]:
                sp.rx_buf.extend(sp.on_break_count_reply[1])
                sp.on_break_count_reply = None

        sp.reset_input_buffer = _reset_and_reply  # type: ignore[method-assign]

        conn._sleep = _fake_sleep
        try:
            # Write with automatic single-wire echo stripping leaves ECU reply intact.
            sp.rx_buf.extend(b"\x80\xF0\x10\x02\xFF\x12\x93")
            self.assertEqual(conn.write_bytes(b"\x80\x10\xF0\x01\xBF\x40", strip_echo=True), 6)
            reply = conn.read_bytes(7, timeout_s=0.1)
            self.assertEqual(reply, b"\x80\xF0\x10\x02\xFF\x12\x93")

            # Fast init toggles break_condition True -> False and flushes break 0x00 noise.
            conn.fast_init()
            self.assertEqual(sp.break_history[-2:], [True, False])
            self.assertEqual(bytes(sp.rx_buf), b"")

            # 5-baud init flushes break noise, waits W4, sends ~KB2, consumes ~addr, returns [KB1, KB2].
            sp.break_history.clear()
            sp.on_break_count_reply = (10, b"\x55\x08\x08" + bytes([0x33 ^ 0xFF]))
            kb = conn.five_baud_init(0x33)
            self.assertEqual(kb, b"\x08\x08")
            self.assertEqual(len(sp.break_history), 10)
            self.assertEqual(sp.tx_log[-1], bytes([0x08 ^ 0xFF]))
            self.assertEqual(bytes(sp.rx_buf), b"")

            # Echo mismatch or total echo timeout raises TransportError.
            sp.echo = False
            sp.rx_buf.extend(b"\xDE\xAD")
            with self.assertRaises(TransportError):
                conn.write_bytes(b"\xAA\xBB", strip_echo=True)
            sp.rx_buf.clear()
            with self.assertRaises(TransportError):
                conn.write_bytes(b"\xAA\xBB", strip_echo=True)
        finally:
            conn.close()
        self.assertTrue(sp.closed)


class ExternalSensorsAndTimelineMergeTests(unittest.TestCase):
    """Tests for Innovate/AEM wideband, GPS NMEA, UDP input, and shared timeline + MLG recording."""

    def test_parsers_innovate_aem_nmea_and_udp(self) -> None:
        # 1. Innovate MTS ISP2 packet: 0xB2 (R=1) and 0xA2 (R=0), LC-1 signature bit (0x42),
        # resync on corrupted high-bit payload byte, and NaN clear on status != 0.
        af_mult = 147  # 0b10010011 -> bit7=1 (in d0 bit0), bits6..0=0x13 (in d1)
        d0 = 0x42 | ((af_mult >> 7) & 0x01)
        d1 = af_mult & 0x7F
        raw_lam = 500  # (500 + 500) / 1000 = 1.000
        d2 = (raw_lam >> 7) & 0x3F
        d3 = raw_lam & 0x7F
        pkt_r1 = bytes([0xB2, 0x82, d0, d1, d2, d3])
        pkt_r0 = bytes([0xA2, 0x82, d0, d1, d2, d3])
        d0_freeair = 0x42 | (1 << 2) | ((af_mult >> 7) & 0x01)
        pkt_dfco = bytes([0xB2, 0x82, d0_freeair, d1, d2, d3])
        innov = InnovateMtsParser()
        # Prefix with a false header followed immediately by a real packet (bit7=1 in payload must resync).
        s_in = innov.feed_bytes(b"\xB2\x82" + pkt_r1 + pkt_r0 + pkt_dfco, now=1.0)
        self.assertEqual(len(s_in), 3)
        self.assertAlmostEqual(s_in[0].values["ext:wb_lambda"], 1.0, places=3)
        self.assertAlmostEqual(s_in[0].values["ext:wb_afr"], 14.7, places=2)
        self.assertAlmostEqual(s_in[1].values["ext:wb_lambda"], 1.0, places=3)
        self.assertEqual(s_in[2].values["ext:wb_status"], 1.0)
        self.assertTrue(s_in[2].values["ext:wb_lambda"] != s_in[2].values["ext:wb_lambda"])  # NaN

        # 2. AEM UEGO ASCII serial.
        aem_ser = AemUegoSerialParser()
        s_as = aem_ser.feed_bytes(b"12.5\r\n12.8\r\n", now=2.0)
        self.assertEqual(len(s_as), 2)
        self.assertAlmostEqual(s_as[0].values["ext:wb_afr"], 12.5, places=2)
        self.assertAlmostEqual(s_as[1].values["ext:wb_lambda"], 12.8 / 14.7, places=3)

        # 3. AEM X-Series CAN (29-bit extended 0x00000180): lambda=0.8500, O2=0.0%, vbat=13.8V (138 * 0.1).
        aem_can = AemXSeriesCanParser()
        data_ok = struct.pack(">HhBBBB", 8500, 0, 138, 0, 0x80, 0x00)
        # Standard 11-bit frame 0x180 MUST be ignored.
        self.assertEqual(
            aem_can.feed_can_frame(FrameRecord(0x180, data_ok, 0.0, 2.9, is_extended_id=False)),
            [],
        )
        s_ac = aem_can.feed_can_frame(FrameRecord(0x180, data_ok, 0.0, 3.0, is_extended_id=True))
        self.assertEqual(len(s_ac), 1)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_lambda"], 0.85, places=4)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_afr"], 0.85 * 14.7, places=2)
        self.assertAlmostEqual(s_ac[0].values["ext:wb_vbat"], 13.8, places=2)
        # Fault bit set -> emits NaN clear for lambda/AFR so stale values do not freeze.
        data_fault = struct.pack(">HhBBBB", 8500, 0, 138, 0, 0x80, 0x40)
        s_fault = aem_can.feed_can_frame(FrameRecord(0x180, data_fault, 0.0, 3.1, is_extended_id=True))
        self.assertEqual(len(s_fault), 1)
        self.assertTrue(s_fault[0].values["ext:wb_lambda"] != s_fault[0].values["ext:wb_lambda"])
        # config.channel="0x181" configures CAN ID on ExternalSensorConnection.
        aem_conn = ExternalSensorTransport().open(
            TransportConfig(provider_id="external-sensor", interface="aem_xseries_can", channel="0x181")
        )
        self.assertEqual(getattr(aem_conn.parser, "can_id", None), 0x181)
        aem_conn.close()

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

                # Send a real UDP datagram including a >33-byte key to verify MLG label truncation.
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    sender.sendto(
                        b'{"wb_afr": 12.45, "gps_speed_kmh": 98.5, "boost_pressure_manifold_absolute_kpa": 120.5}',
                        ("127.0.0.1", port),
                    )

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
                self.assertTrue(ctrl.start_demo())
                self.assertTrue(ctrl.start_recording(mlg_path))
                rec_deadline = time.monotonic() + 2.5
                while time.monotonic() < rec_deadline:
                    ctrl.pump()
                    if ctrl.model.stats().completed_groups >= 3:
                        break
                    time.sleep(0.01)
                ctrl.stop_recording()
                ctrl.stop_source()
                ctrl.detach_external_sensor(sid)
                # Detaching must clear stale values, catalog entries, and allow re-attaching on same ID/port.
                self.assertNotIn("ext:wb_afr", ctrl.model.external_values)
                assert ctrl.catalog is not None
                self.assertIsNone(ctrl.catalog.get("ext:wb_afr"))
                self.assertTrue(ctrl.drain_until_idle(timeout=3.0))
            finally:
                ctrl.close(timeout=2.0)

            self.assertTrue(mlg_path.is_file())
            val = mlvlg.validate_mlg(mlg_path)
            self.assertGreaterEqual(val.data_records, 1)
            # Confirm recorded MLG fields and payload rows include both ECU and external sensor channels.
            fields = mlvlg.read_fields(mlg_path)
            field_names = [f.name for f in fields]
            self.assertIn("ext:wb_afr", field_names)
            self.assertIn("ext:gps_speed_kmh", field_names)
            raw_mlg = mlg_path.read_bytes()
            data_begin, rec_len, parsed_fields = mlvlg.parse_header_and_fields(mlg_path, raw_mlg)
            afr_offset = mlvlg.record_length(parsed_fields[: field_names.index("ext:wb_afr")])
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
        from nulz.mcp.bridge import HeadlessWorkbenchBridge
        from nulz.mcp.grants import AuthStore
        from nulz.mcp.server import DashboardMcpServer
        from nulz.mcp.tools_can import _IsoTpCollector
        from nulz.raw_bus import RawCanFrame

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_mcp.json")
            try:
                # 1. PcanConfiguration remains hashable and non-CAN providers are rejected without stopping active source.
                self.assertIsInstance(hash(PcanConfiguration()), int)
                self.assertTrue(ctrl.start_demo())
                self.assertFalse(
                    ctrl.start_transport(
                        TransportConfig(provider_id="serial-kline", interface="ssm", channel="/dev/ttyUSB0", bitrate=0),
                    )
                )
                self.assertTrue(ctrl.source_is_active())
                self.assertEqual(ctrl.bitrate, 500_000)

                # 2. _IsoTpCollector preserves OVERFLOW Flow Control bytes (0x32) rather than sending CTS (0x30).
                coll = _IsoTpCollector()
                ov_ff = RawCanFrame(
                    seq=1,
                    direction="rx",
                    arbitration_id=0x7E8,
                    data=b"\x10\x00\x00\x00\x20\x00\xAA\xBB",
                    dlc=8,
                    timestamp=0.0,
                    received_monotonic=1.0,
                )
                self.assertTrue(coll.feed(ov_ff))
                self.assertIsNotNone(coll.error)
                self.assertIsNotNone(coll.last_flow_control_frame)
                assert coll.last_flow_control_frame is not None
                self.assertEqual(coll.last_flow_control_frame[0], 0x32)

                bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=Path(td) / "art")
                server = DashboardMcpServer(
                    bridge,
                    auth=AuthStore(config_dir=Path(td) / "cfg"),
                    port=0,
                    write_runtime_file=False,
                    auto_register_repo_proxies=False,
                )
                # 3. Read-only discover_can_adapters works under default read_only=True policy.
                resp_ro = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "discover_can_adapters", "arguments": {}},
                    },
                    read_only=True,
                )
                self.assertIsNotNone(resp_ro)
                assert resp_ro is not None
                res = resp_ro["result"]
                self.assertFalse(res.get("isError", False))
                body = json.loads(res["content"][0]["text"])
                pids = [p["provider_id"] for p in body["providers"]]
                self.assertIn("python-can", pids)
                self.assertIn("j2534", pids)
                self.assertIn("serial-kline", pids)
                self.assertIn("external-sensor", pids)
                self.assertTrue(isinstance(body["devices"], list))
                self.assertTrue(any(d["provider_id"] == "python-can" for d in body["devices"]))

                # 4. control_can_connection rejects non-CAN interface cleanly, requires confirmation for
                # J2534 (hardware_listen_only=False), and revokes prior session TX grants on connect.
                resp_bad = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {"action": "connect", "provider": "j2534", "interface": "iso15765", "channel": "m.dll"},
                        },
                    },
                    read_only=False,
                )
                assert resp_bad is not None
                self.assertTrue(resp_bad["result"].get("isError", False))

                # J2534 CAN with listen_only=True still requires rationale/operator confirmation (no hw listen-only).
                resp_j2534_no_rat = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {"action": "connect", "provider": "j2534", "interface": "can", "channel": "m.dll", "listen_only": True},
                        },
                    },
                    read_only=False,
                )
                assert resp_j2534_no_rat is not None
                self.assertTrue(resp_j2534_no_rat["result"].get("isError", False))

                # Session TX grants from a previous bus are revoked on connect.
                from nulz.mcp.bridge import (
                    CanTxApprovalDecision,
                    CanTxConfirmationRequest,
                )

                grant_req = CanTxConfirmationRequest(
                    kind="send_frames",
                    action="send_can_frames",
                    rationale="seed session grant",
                    interface="python-can:virtual:vcan0",
                    bitrate=500_000,
                    ack_mode=True,
                    tx_ids=(0x7E0,),
                    allow_session_grant=True,
                )
                bridge.can_tx_gate().evaluate(
                    grant_req,
                    lambda _r: CanTxApprovalDecision("approve_session_ids"),
                )
                self.assertIn(0x7E0, bridge.can_tx_gate().granted_tx_ids())
                ctrl.transport_registry.register(PythonCanTransport(can_module=_FakeCanModule))
                resp_conn = server.protocol.handle_payload(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "control_can_connection",
                            "arguments": {
                                "action": "connect",
                                "provider": "python-can",
                                "interface": "virtual",
                                "channel": "vcan_revoke_test",
                                "listen_only": True,
                            },
                        },
                    },
                    read_only=False,
                )
                assert resp_conn is not None
                self.assertFalse(resp_conn["result"].get("isError", False))
                conn_body = json.loads(resp_conn["result"]["content"][0]["text"])
                self.assertEqual(conn_body["revoked_tx_grants"], ["0x7E0"])
                self.assertEqual(bridge.can_tx_gate().granted_tx_ids(), ())
            finally:
                ctrl.close(timeout=2.0)

    def test_external_sensor_reattach_same_port_and_model_namespace_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_reattach.json")
            try:
                # Re-attaching same sensor_id on the exact same UDP port must not raise EADDRINUSE.
                prov = ExternalSensorTransport()
                c1 = prov.open(TransportConfig(provider_id="external-sensor", interface="udp_json", channel="127.0.0.1:0"))
                port = c1.bound_port
                assert port is not None
                ctrl.attach_external_sensor(c1.config, sensor_id="udp-re", connection=c1, start_thread=False)
                cfg_same = TransportConfig(provider_id="external-sensor", interface="udp_json", channel=f"127.0.0.1:{port}")
                ctrl.attach_external_sensor(cfg_same, sensor_id="udp-re", start_thread=False)
                self.assertEqual(ctrl.active_external_sensors(), ("udp-re",))

                # External update through ingest_external_sample is normalized under ext: and cannot clobber built-in rpm.
                ctrl.model.values["engine_rpm"] = 2500.0
                ctrl.ingest_external_sample(
                    ExternalSensorSample("wb", 10.0, {"rpm": 9999.0}),
                    now=10.0,
                )
                self.assertEqual(ctrl.model.value("rpm"), 2500.0)
                self.assertEqual(ctrl.model.numeric_values().get("engine_rpm"), 2500.0)
                self.assertEqual(ctrl.model.value("ext:rpm"), 9999.0)
                self.assertIsNotNone(ctrl.model.field_age("ext:rpm", now=11.5))
                self.assertAlmostEqual(ctrl.model.field_age("ext:rpm", now=11.5) or 0.0, 1.5, places=3)
                # clear_external_values removes the stale external key.
                self.assertTrue(ctrl.model.clear_external_values(("ext:rpm",)))
                self.assertNotIn("ext:rpm", ctrl.model.external_values)
            finally:
                ctrl.close(timeout=2.0)

    def test_python_can_skips_tx_echo_is_rx_false(self) -> None:
        prov = PythonCanTransport(can_module=_FakeCanModule)
        with prov.open(
            TransportConfig(provider_id="python-can", interface="gs_usb", channel="0", listen_only=False)
        ) as conn:
            echo = _FakeCanModule.Message(arbitration_id=0x7E0, data=b"\x02\x3E\x00\x00\x00\x00\x00\x00")
            echo.is_rx = False
            reply = _FakeCanModule.Message(arbitration_id=0x7E8, data=b"\x02\x7E\x00\x00\x00\x00\x00\x00")
            reply.is_rx = True
            conn.bus._rx.extend([echo, reply])
            frame = conn.recv_frame(timeout_s=0.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.arbitration_id, 0x7E8)
            self.assertFalse(conn.supports_nonblocking_burst_drain)
        with prov.open(
            TransportConfig(provider_id="python-can", interface="pcan", channel="PCAN_USBBUS1", listen_only=True)
        ) as pcan_conn:
            self.assertTrue(pcan_conn.supports_nonblocking_burst_drain)

    def test_gs_usb_discover_isolation_disposal_and_isotp_no_zero_drain(self) -> None:
        import types
        from unittest import mock

        from nulz.protocols.base import IsoTpRequestClient

        # 1. Injected can_module must NOT touch host pyusb discovery or patch global libusb1.
        with (
            mock.patch("nulz.transport.python_can.ensure_pyusb_libusb_backend") as mock_ensure,
            mock.patch("nulz.transport.gs_usb.find_gs_usb_devices") as mock_find,
        ):
            prov = PythonCanTransport(can_module=_FakeCanModule)
            prov.discover()
        mock_ensure.assert_not_called()
        mock_find.assert_not_called()

        # 2. Live native discovery (can_module=None) bounds dev.default_timeout and disposes handles.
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

        class _FakeEmptyCan:
            @staticmethod
            def detect_available_configs(interfaces=None):
                return []

        fake_usb_util = types.SimpleNamespace(dispose_resources=lambda d: disposed.append(d))
        fake_usb_mod = types.SimpleNamespace(util=fake_usb_util)
        with (
            mock.patch.dict("sys.modules", {"can": _FakeEmptyCan, "usb": fake_usb_mod, "usb.util": fake_usb_util}),
            mock.patch("nulz.transport.python_can.ensure_pyusb_libusb_backend", return_value=True),
            mock.patch("nulz.transport.gs_usb.find_gs_usb_devices", return_value=[fake_dev]),
        ):
            found = PythonCanTransport().discover()
        gs_devs = [d for d in found if d.interface == "gs_usb"]
        self.assertEqual(len(gs_devs), 1)
        self.assertEqual(gs_devs[0].channel, "128:5")
        self.assertIn("canable F072 gs_usb", gs_devs[0].label)
        self.assertEqual(fake_dev.seen_timeout, 200)
        self.assertEqual(fake_dev.default_timeout, 1000)
        self.assertEqual(disposed, [fake_dev])

        # 3. IsoTpRequestClient skips 0.0s drain_rx() on gs_usb (supports_nonblocking_burst_drain=False).
        prov_inj = PythonCanTransport(can_module=_FakeCanModule)
        with prov_inj.open(
            TransportConfig(provider_id="python-can", interface="gs_usb", channel="0", listen_only=False)
        ) as gs_conn:
            recv_timeouts: list[float] = []
            orig_recv = gs_conn.recv_frame

            def _tracked_recv(timeout_s: float = 0.1):
                recv_timeouts.append(timeout_s)
                return orig_recv(timeout_s=timeout_s)

            gs_conn.recv_frame = _tracked_recv  # type: ignore[method-assign]
            reply = _FakeCanModule.Message(arbitration_id=0x7E8, data=b"\x02\x7E\x00\x00\x00\x00\x00\x00")
            reply.is_rx = True
            gs_conn.bus._rx.append(reply)
            client = IsoTpRequestClient(gs_conn, tx_id=0x7E0, rx_id=0x7E8)
            resp = client.request(b"\x3E\x00", timeout_s=0.5)
            self.assertEqual(resp, b"\x7E\x00")
            self.assertTrue(all(t > 0.0 for t in recv_timeouts), f"unexpected 0.0s recv: {recv_timeouts}")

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

        class _FakeUsbTimeout(Exception):
            errno = 60

        class _FakeUsbDev:
            def __init__(self, feature: int, reads: list[bytes | Exception], *, bus: int = 128, address: int = 1) -> None:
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

            def ctrl_transfer(self, bm: int, breq: int, wval: int, _widx: int, data_or_len, timeout=None):
                if bm == 0xC1 and breq == GS_USB_BREQ_BT_CONST:
                    return struct.pack("<10I", self.feature, 48_000_000, 1, 16, 1, 8, 4, 1, 1024, 1)
                self.ctrl_log.append((breq, wval, bytes(data_or_len)))
                return len(data_or_len)

            def read(self, _ep: int, size: int, timeout: int | None = None) -> bytes:
                self.read_sizes.append(size)
                if not self.reads:
                    raise _FakeUsbTimeout("Operation timed out")
                item = self.reads.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

            def write(self, _ep: int, data: bytes, timeout: int | None = None) -> int:
                self.writes.append(bytes(data))
                return len(data)

            def set_interface_altsetting(self, intf: int, alt: int) -> None:
                self.alt_resets.append((intf, alt))

        def _pack(cid: int, payload: bytes, ts_us: int, echo_id: int = GS_USB_NONE_ECHO_ID) -> bytes:
            return struct.pack("<IIBBBB8sI", echo_id, cid, len(payload), 0, 0, 0, payload.ljust(8, b"\x00"), ts_us)

        # 1. Batch-capable firmware: requests BATCH_RX, skips TX echo, unpacks multi-frame URB, recovers EP1 IN on timeout.
        batch_pkt = (
            _pack(0x6FF, b"\xAA", 5, echo_id=0)
            + _pack(0x6FE, b"\x11\x22", 10)
            + _pack(0x12345678 | CAN_EFF_FLAG, b"\x33\x44\x55", 20)
        )
        dev_b = _FakeUsbDev(GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX, [batch_pkt, _FakeUsbTimeout("timeout")])
        released: list[str] = []
        bus_b = NativeGsUsbBus(
            bitrate=500_000,
            device=dev_b,
            release_fn=lambda: released.append("b"),
            macos_ep1_recover=True,
        )
        self.assertFalse(dev_b.reset_called)
        self.assertIs(bus_b.usb_dev, dev_b)
        self.assertTrue(bus_b.batch_rx_enabled)
        self.assertEqual(bus_b.device_flags, GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX)
        self.assertEqual([c[0] for c in dev_b.ctrl_log], [GS_USB_BREQ_HOST_FORMAT, GS_USB_BREQ_MODE, GS_USB_BREQ_BITTIMING, GS_USB_BREQ_MODE])
        self.assertEqual(struct.unpack("<II", dev_b.ctrl_log[1][2]), (GS_CAN_MODE_RESET, 0))
        self.assertEqual(struct.unpack("<II", dev_b.ctrl_log[3][2]), (GS_CAN_MODE_START, GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX))

        f1 = bus_b.recv(timeout=0.05)
        self.assertIsNotNone(f1)
        assert f1 is not None
        self.assertEqual((f1.arbitration_id, f1.data, f1.is_extended_id, f1.is_rx), (0x6FE, b"\x11\x22", False, True))
        # timeout=0.0 drains queued frame from batch without issuing a 0ms USB read.
        f2 = bus_b.recv(timeout=0.0)
        self.assertIsNotNone(f2)
        assert f2 is not None
        self.assertEqual((f2.arbitration_id, f2.data, f2.is_extended_id), (0x12345678, b"\x33\x44\x55", True))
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
        bus_s = NativeGsUsbBus(bitrate=500_000, device=dev_s, macos_ep1_recover=False)
        self.assertFalse(bus_s.batch_rx_enabled)
        fs = bus_s.recv(timeout=0.05)
        self.assertIsNotNone(fs)
        assert fs is not None
        self.assertEqual((fs.arbitration_id, fs.data), (0x180, b"\x55"))
        self.assertEqual(dev_s.read_sizes, [24])
        bus_s.shutdown()

        # 3. Hung EP0 ghost handle is skipped without calling release(), falling through to live adapter.
        release_calls: list[int] = []
        hung_release_gate = threading.Event()

        class _HungUsbDev:
            bus = 128
            address = 2

            def ctrl_transfer(self, *_a, **_kw):
                hung_release_gate.wait(timeout=2.0)
                return b""

        live_dev0 = _FakeUsbDev(GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX, [], bus=128, address=1)
        live_dev1 = _FakeUsbDev(GS_CAN_MODE_HW_TIMESTAMP | GS_CAN_FEATURE_BATCH_RX, [], bus=128, address=3)
        try:
            bus_live = NativeGsUsbBus(
                channel="1",
                bitrate=500_000,
                find_fn=lambda **_kw: [_HungUsbDev(), live_dev0, live_dev1],
                claim_fn=lambda d: (lambda addr=d.address: release_calls.append(addr)),
                ep0_hard_timeout_s=0.1,
                macos_ep1_recover=False,
            )
            self.assertIs(bus_live.usb_dev, live_dev1)
            # Non-target live_dev0 must only receive read-only BT_CONST (zero OUT writes / no MODE(RESET)).
            self.assertEqual(live_dev0.ctrl_log, [])
            bus_live.shutdown()
            self.assertEqual(release_calls, [1, 3])  # ghost handle (addr=2) was NOT released while blocked

            # 4. Hung SET_INTERFACE(0, 0) during EP1 IN timeout recovery raises TransportError and skips release on shutdown.
            hung_alt_released: list[bool] = []
            dev_hung_alt = _FakeUsbDev(GS_CAN_MODE_HW_TIMESTAMP, [_FakeUsbTimeout("timed out")])
            bus_hung_alt = NativeGsUsbBus(
                bitrate=500_000,
                device=dev_hung_alt,
                release_fn=lambda: hung_alt_released.append(True),
                ep0_hard_timeout_s=0.08,
                macos_ep1_recover=False,
            )
            bus_hung_alt._macos_ep1_recover = True
            dev_hung_alt.set_interface_altsetting = lambda _i, _a: hung_release_gate.wait(timeout=2.0)  # type: ignore[method-assign]
            with self.assertRaises(TransportError):
                bus_hung_alt.recv(timeout=0.05)
            bus_hung_alt.shutdown()
            self.assertEqual(hung_alt_released, [])

            # 5. Hung MODE(START) inside __init__ raises TransportError without calling release_fn().
            hung_start_released: list[bool] = []

            class _HungStartDev(_FakeUsbDev):
                def ctrl_transfer(self, bm: int, breq: int, wval: int, widx: int, data_or_len, timeout=None):
                    if bm == 0x41 and breq == GS_USB_BREQ_MODE and struct.unpack("<II", bytes(data_or_len))[0] == GS_CAN_MODE_START:
                        hung_release_gate.wait(timeout=2.0)
                    return super().ctrl_transfer(bm, breq, wval, widx, data_or_len, timeout=timeout)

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
        # Invalid SF (len=0) and invalid FF (len=5 / truncated) from same peer must NOT reset active RX.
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

        # IsoTpChannel.receive() must raise IsoTpTimeoutError (not base IsoTpError) if N_Cr expires during _recv_frame().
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
            prov.open(TransportConfig(provider_id="j2534", interface="j1850vpw", channel="fake.dll"))
        with prov.open(
            TransportConfig(provider_id="j2534", interface="can", channel="fake.dll", listen_only=False)
        ) as conn:
            m_tx = PASSTHRU_MSG(ProtocolID=J2534_PROTOCOL_CAN, RxStatus=J2534_TX_INDICATION)
            raw_tx = struct.pack(">I", 0x7E0) + b"\x02\x3E\x00"
            m_tx.DataSize = len(raw_tx)
            for i, b in enumerate(raw_tx):
                m_tx.Data[i] = b
            m_rx = PASSTHRU_MSG(ProtocolID=J2534_PROTOCOL_CAN, RxStatus=0)
            raw_rx = struct.pack(">I", 0x7E8) + b"\x02\x7E\x00"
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
        with prov.open(TransportConfig(provider_id="serial-kline", interface="kwp2000", channel="COM4")) as conn:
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
                ser2.rx_buf.extend(b"\x55\x08\x08\xCC")

        ser2.reset_input_buffer = _reset_and_seed  # type: ignore[method-assign]
        prov2 = SerialKlineTransport(serial_factory=lambda *_a, **_kw: ser2)
        with prov2.open(TransportConfig(provider_id="serial-kline", interface="iso9141", channel="COM4")) as conn2:
            conn2._sleep = _sleep2
            kbs = conn2.five_baud_init(0x33)
            self.assertEqual(kbs, b"\x08\x08")

    def test_inbox_external_worker_exited_and_poll_crash_and_rollback(self) -> None:
        from nulz.inbox import Inbox, Origin, WorkerExited
        from nulz.transport.external_sensors import ExternalChannelDef

        inbox = Inbox(frame_limit=1)
        port = inbox.producer(Origin("external", 1, 0))
        self.assertEqual(
            port.post(ExternalSensorSample("s1", 1.0, {"ext:wb_afr": 14.7})),
            "accepted",
        )
        self.assertEqual(port.post(WorkerExited(at=1.1, detail="eof")), "accepted")

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_crash.json")
            try:
                # 1. thread_factory failure must not leak channel defs / catalog / MLG bindings.
                c_fail = ExternalSensorTransport(
                    serial_factory=lambda port, baud, timeout: _MockSerialPort(port, baud, timeout, echo=False)
                ).open(
                    TransportConfig(provider_id="external-sensor", interface="nmea_gps", channel="COM9")
                )
                orig_tf = ctrl.thread_factory
                ctrl.thread_factory = lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[assignment]
                with self.assertRaises(RuntimeError):
                    ctrl.attach_external_sensor(c_fail.config, sensor_id="gps-fail", connection=c_fail, start_thread=True)
                ctrl.thread_factory = orig_tf
                self.assertEqual(ctrl.active_external_sensors(), ())
                self.assertEqual(ctrl.external_sensor_channels(), ())
                self.assertIsNone(ctrl.catalog.get("ext:gps_lat"))

                # 2. poll_samples() failure posts WorkerExited(at=...) and pump_step() auto-detaches cleanly.
                class _FailingConn(ExternalSensorConnection):
                    def __init__(self) -> None:
                        super().__init__(
                            TransportConfig(provider_id="external-sensor", interface="udp_json", channel="127.0.0.1:0")
                        )
                        self._open = True
                        self._calls = 0

                    def open(self) -> None:
                        self._open = True

                    def close(self) -> None:
                        self._open = False

                    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
                        return (ExternalChannelDef("ext:wb_afr", "Wideband AFR", "AFR", 2),)

                    def poll_samples(self, timeout_s: float = 0.05) -> list[ExternalSensorSample]:
                        self._calls += 1
                        if self._calls == 1:
                            return [ExternalSensorSample("wb", time.monotonic(), {"ext:wb_afr": 14.2})]
                        raise TransportError("usb disconnected")

                fconn = _FailingConn()
                sid = ctrl.attach_external_sensor(fconn.config, sensor_id="wb-crash", connection=fconn, start_thread=True)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and sid in ctrl.active_external_sensors():
                    ctrl.pump_step()
                    time.sleep(0.01)
                self.assertNotIn(sid, ctrl.active_external_sensors())
                self.assertNotIn("ext:wb_afr", ctrl.model.external_values)
            finally:
                ctrl.close(timeout=2.0)

    def test_mlg_fit_ascii_expansion_and_protocol_validation_preserves_active_source(self) -> None:
        from nulz import recording
        from nulz.formats import mlvlg
        from nulz.transport.external_sensors import ExternalChannelDef

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s_proto.json")
            try:
                ext_ch = ExternalChannelDef(
                    key="ext:egt_1",
                    label="Exhaust Gas Temp Sensor 1 (°C) X",
                    unit="123456°C",
                    digits=1,
                    group="External Exhaust Sensors (°C) Extra",
                )
                bindings = recording.build_bindings(external_channels=(ext_ch,))
                ext_b = [b for b in bindings if b.source_kind == "external"]
                self.assertEqual(len(ext_b), 1)
                # Must encode cleanly without raising MlvlgError after ° -> deg expansion.
                encoded = mlvlg.encode_field(ext_b[0].spec)
                self.assertEqual(len(encoded), mlvlg.MLG_FIELD_SIZE)

                self.assertTrue(ctrl.start_demo())
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and ctrl.source_state != "connected":
                    ctrl.pump_step()
                    time.sleep(0.01)
                self.assertEqual(ctrl.source_state, "connected")
                # J2534 with protocol="iso15765" must be rejected without stopping or clobbering active source_state.
                ok = ctrl.start_transport(
                    TransportConfig(provider_id="j2534", interface="can", protocol="iso15765", channel="m.dll"),
                )
                self.assertFalse(ok)
                self.assertTrue(ctrl.source_is_active())
                self.assertEqual(ctrl.source_state, "connected")
                notices = ctrl.drain_notices()
                self.assertTrue(any(n.severity == "error" and "iso15765" in n.detail for n in notices))
            finally:
                ctrl.close(timeout=2.0)

    def test_can_tx_gate_bus_scope_flow_control_and_mcp_validation(self) -> None:
        from nulz.mcp.grants import AuthStore
        from nulz.mcp.bridge import (
            CanTxApprovalDecision,
            CanTxConfirmationRequest,
            HeadlessWorkbenchBridge,
        )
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
                ok1, _, used1 = gate.evaluate(req_vcan, lambda _r: CanTxApprovalDecision("approve_session_ids"))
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

                # 2. control_can_connection(connect) rejects invalid 11-bit can_id > 0x7FF without stopping active demo,
                # and denies j2534 listen_only=True with rationale when no confirmer is present.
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
                assert resp_cid is not None
                self.assertTrue(resp_cid["result"].get("isError", False))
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
                assert resp_j2534_deny is not None
                self.assertFalse(resp_j2534_deny["result"].get("isError", False))
                deny_body = json.loads(resp_j2534_deny["result"]["content"][0]["text"])
                self.assertFalse(deny_body["approved"])
                self.assertFalse(deny_body["connected"])
                self.assertFalse(deny_body["hardware_listen_only"])
                self.assertTrue(ctrl.source_is_active())

                # 3. send_can_frames includes distinct flow_control_tx_id in CanTxConfirmationRequest.tx_ids
                # and rejects transmit if ctrl.generation changes during confirmation.
                ctrl.transport_registry.register(PythonCanTransport(can_module=_FakeCanModule))
                self.assertTrue(
                    ctrl.start_pcan("vcan_fc", listen_only=False, provider_id="python-can", interface="virtual")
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
                                "frames": [{"can_id": "0x7E0", "data_hex": "02 22 F1 90 00 00 00 00"}],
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
                assert resp_fc is not None
                fc_body = json.loads(resp_fc["result"]["content"][0]["text"])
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

                ctrl.submit_raw_can_frames = _capture_submit  # type: ignore[method-assign]
                try:
                    seq0 = ctrl.raw_bus_monitor.latest_seq()
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(0x7E8, bytes([0x10, 0x0A, 1, 2, 3, 4, 5, 6]), 1.0, 1.0, dlc=8)
                    )
                    # Second FF from same peer restarts reception per Table 21.
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(0x7E8, bytes([0x10, 0x08, 0xA, 0xB, 0xC, 0xD, 0xE, 0xF]), 1.1, 1.1, dlc=8)
                    )
                    ctrl.raw_bus_monitor.record_frame(
                        FrameRecord(0x7E8, bytes([0x21, 0x10, 0x11, 0x55, 0x55, 0x55, 0x55, 0x55]), 1.2, 1.2, dlc=8)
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
            HeadlessWorkbenchBridge,
        )
        from nulz.mcp.tools_can import _collect_responses, _submit_frames_chunked
        from nulz.mcp.bridge import CanTxFrameSpec
        from nulz.transport.base import TransportCapabilities, TransportProvider

        # 1. J2534 ISO15765 refuses listen_only=True (would install hardware TX Flow Control filter),
        #    and recv_frame(timeout_s > 0) sleeps through ERR_BUFFER_EMPTY instead of busy-spinning.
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
            TransportConfig(provider_id="j2534", interface="can", channel="fake.dll", listen_only=True)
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

        # 3. Custom non-python-can CAN provider with default protocol="can" passes live-CAN validation.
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

                # Stale approve_session_ids when revoke happened during confirmer leaves grants empty.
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

                ctrl.submit_raw_can_frames = _cap  # type: ignore[method-assign]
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
                    ctrl.start_pcan("vcan_chunk", listen_only=False, provider_id="python-can", interface="virtual")
                )
                gen_chunk = int(ctrl.generation)
                calls = [0]

                def _switch_on_chunk1(items):
                    calls[0] += 1
                    if calls[0] == 1:
                        ctrl.stop_source()  # Switch bus between chunk 1 and chunk 2
                    return True, "ok", calls[0]

                ctrl.submit_raw_can_frames = _switch_on_chunk1  # type: ignore[method-assign]
                try:
                    batch = [CanTxFrameSpec(can_id=0x7E0, data=b"\x02\x3E\x00\x00\x00\x00\x00\x00")] * 64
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

            def PassThruReadMsgs(self, _ch: int, msg_ptr, num_ptr, _to_ms: int) -> int:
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
            (J2534_ERR_BUFFER_OVERFLOW, _can_msg(0x180, b"\x15\xE0\x00\x00\x00\x00\x00\x00", 1000)),
            (J2534_ERR_BUFFER_OVERFLOW, None),
            (J2534_ERR_TIMEOUT, _can_msg(0x551, b"\x78\x00\x00\x00\x00\x00\x00\x00", 2000)),
            (J2534_ERR_TIMEOUT, None),
        ]
        prov = J2534Transport(dll_loader=lambda _p: dll)
        with prov.open(
            TransportConfig(provider_id="j2534", interface="can", channel="smj2534.dll", bitrate=500_000)
        ) as conn:
            self.assertTrue(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_BUFFER_OVERFLOW)))
            self.assertTrue(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_BUFFER_EMPTY)))
            self.assertTrue(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_TIMEOUT)))
            self.assertTrue(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_BUFFER_FULL)))
            self.assertFalse(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_DEVICE_NOT_CONNECTED)))
            self.assertFalse(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_INVALID_CHANNEL_ID)))
            self.assertFalse(conn.is_transient_error(J2534Error("PassThruReadMsgs", J2534_ERR_FAILED)))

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
            def PassThruReadMsgs(self, _ch: int, _msg_ptr, _num_ptr, _to_ms: int) -> int:
                return J2534_ERR_BUFFER_EMPTY

        prov_dirty = J2534Transport(dll_loader=lambda _p: _DirtyEmptyDll())
        with prov_dirty.open(
            TransportConfig(provider_id="j2534", interface="can", channel="dirty.dll", bitrate=500_000)
        ) as conn_dirty:
            self.assertIsNone(conn_dirty.recv_frame(timeout_s=0.0))

        # 2. Subprocess RPC bridge drains multi-frame batches in a single RPC round-trip
        #    and flush() discards queued local batch frames.
        with tempfile.TemporaryDirectory() as td:
            bridge_script = Path(td) / "batch_bridge.py"
            bridge_script.write_text(
                "\n".join(
                    [
                        "import struct, sys",
                        "stdin = sys.stdin.buffer",
                        "stdout = sys.stdout.buffer",
                        "def read_exact(n):",
                        "    b = bytearray()",
                        "    while len(b) < n:",
                        "        c = stdin.read(n - len(b))",
                        "        if not c: return b''",
                        "        b.extend(c)",
                        "    return bytes(b)",
                        "def send(st, body=b''):",
                        "    p = struct.pack('<i', st) + body",
                        "    stdout.write(struct.pack('<I', len(p)) + p)",
                        "    stdout.flush()",
                        "def enc(proto, rx, tx, ts, ex, data):",
                        "    return struct.pack('<6I', proto, rx, tx, ts, ex, len(data)) + data",
                        "rx_queue = [",
                        "    (5, 0, 0, 1000, 0, struct.pack('>I', 0x180) + bytes([1, 2, 3, 4, 5, 6, 7, 8])),",
                        "    (5, 0x08, 0, 1100, 0, struct.pack('>I', 0x7E0) + bytes([0]*8)),",
                        "    (5, 0, 0, 1200, 0, struct.pack('>I', 0x551) + bytes([9, 8, 7, 6, 5, 4, 3, 2])),",
                        "    (5, 0, 0, 1300, 0, struct.pack('>I', 0x280) + bytes([4, 4, 4, 4, 4, 4, 4, 4])),",
                        "]",
                        "read_calls = 0",
                        "while True:",
                        "    hdr = read_exact(4)",
                        "    if not hdr: break",
                        "    (plen,) = struct.unpack('<I', hdr)",
                        "    req = read_exact(plen)",
                        "    if not req: break",
                        "    op, body = req[0], req[1:]",
                        "    if op == 0x01:",
                        "        send(0)",
                        "    elif op == 0x02:",
                        "        send(0, struct.pack('<I', 1))",
                        "    elif op == 0x04:",
                        "        send(0, struct.pack('<I', 2))",
                        "    elif op == 0x08:",
                        "        send(0, struct.pack('<I', 3))",
                        "    elif op == 0x06:",
                        "        read_calls += 1",
                        "        _ch, max_msgs, _to_ms = struct.unpack_from('<3I', body, 0)",
                        "        if not rx_queue:",
                        "            send(0x10, struct.pack('<I', 0))",
                        "        else:",
                        "            taken = rx_queue[:max_msgs]",
                        "            del rx_queue[:max_msgs]",
                        "            # Return ERR_BUFFER_OVERFLOW on the first batch to verify non-fatal batch drain.",
                        "            st = 0x12 if read_calls == 1 else 0",
                        "            send(st, struct.pack('<I', len(taken)) + b''.join(enc(*m) for m in taken))",
                        "    elif op == 0x0A:",
                        "        _ch, iid = struct.unpack_from('<2I', body, 0)",
                        "        if iid == 0x03:",
                        "            send(0, struct.pack('<I', read_calls * 1000))",
                        "        else:",
                        "            send(0)",
                        "    elif op in (0x03, 0x05, 0x09):",
                        "        send(0)",
                        "    elif op == 0x0F:",
                        "        send(0)",
                        "        break",
                    ]
                ),
                encoding="utf-8",
            )
            prov_rpc = J2534Transport(
                dll_loader=lambda path: _SubprocessJ2534Api(
                    path, bridge_command=[sys.executable, str(bridge_script)]
                )
            )
            with prov_rpc.open(
                TransportConfig(provider_id="j2534", interface="can", channel="smj2534.dll", bitrate=500_000)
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
