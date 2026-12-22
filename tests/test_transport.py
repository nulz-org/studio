"""Unit and integration tests for Step 0B-1 multi-adapter transport layer and shared ISO-TP."""

from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast
from unittest import mock

if TYPE_CHECKING:
    from collections.abc import Mapping

from nulz.model import FrameRecord
from nulz.sources import PcanConfiguration, SourceStatus, run_transport
from nulz.transport import (
    ISOTP_FS_CTS,
    ISOTP_FS_OVERFLOW,
    ISOTP_FS_WAIT,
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
    J2534_START_OF_MESSAGE,
    J2534_STATUS_NOERROR,
    J2534_TX_INDICATION,
    PASSTHRU_MSG,
    SBYTE_ARRAY,
    SCONFIG_LIST,
    IsoTpChannel,
    IsoTpConfig,
    IsoTpError,
    IsoTpReceiver,
    IsoTpSender,
    IsoTpTimeoutError,
    J2534Error,
    J2534Transport,
    PythonCanTransport,
    TransportConfig,
    TransportError,
    TransportRegistry,
    discover_j2534_devices,
    encode_flow_control,
    encode_single_frame,
    parse_flow_control,
    parse_st_min,
    read_pe_bitness,
    segment_payload,
)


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

        sf_nopad = encode_single_frame(b"\x10\xc0", pad_byte=None)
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
        assert ov.flow_control_frame is not None
        self.assertEqual(parse_flow_control(ov.flow_control_frame).status, ISOTP_FS_OVERFLOW)

    def test_isotp_channel_full_loopback_and_timeout(self) -> None:
        clock = _FakeClock(0.0)
        tx_log: list[tuple[int, bytes, bool]] = []
        rx_queue: list[tuple[int, bytes, bool]] = []

        # Simulated ECU responding with a 24-byte multi-frame message to a 20-byte request.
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
        req_payload = b"\x2e\x12\x34" + bytes(range(27))
        resp = chan.request(req_payload, timeout_s=1.0)
        self.assertEqual(resp, ecu_resp_payload)
        self.assertGreaterEqual(len(tx_log), 6)

        # Stale frames queued before request() are drained instead of masquerading as a response.
        stale_q: list[tuple[int, bytes, bool]] = [
            (0x7E8, encode_single_frame(b"\x7f\x22\x11"), False),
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
        nrc = rx_t21.feed(encode_single_frame(b"\x7f\x22\x31"), arbitration_id=0x7E8, now=0.02)
        self.assertTrue(nrc.complete)
        self.assertEqual(nrc.payload, b"\x7f\x22\x31")

        # Corrupted Flow Control marks IsoTpSender errored and clears waiting_for_fc.
        sender = IsoTpSender(bytes(range(20)))
        self.assertIsNotNone(sender.next_frame(now=0.0))
        with self.assertRaises(IsoTpError):
            sender.feed_flow_control(b"\x3f\x00\x00", now=0.01)
        self.assertIsNotNone(sender.error)
        self.assertFalse(sender.waiting_for_fc)


class _FakeCanBus:
    """In-memory virtual python-can Bus for deterministic testing without hardware."""

    _channels: ClassVar[dict[str, list[_FakeCanBus]]] = {}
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
            if lst is not None and self in lst:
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
            is_rx: bool = True,
            timestamp: float = 0.0,
        ) -> None:
            self.arbitration_id = arbitration_id
            self.data = bytes(data)
            self.dlc = len(self.data)
            self.is_extended_id = is_extended_id
            self.is_remote_frame = is_remote_frame
            self.is_error_frame = is_error_frame
            self.is_rx = is_rx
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
            TransportConfig(
                provider_id="python-can", interface="pcan", channel="PCAN_USBBUS1", listen_only=True
            )
        ) as pcan_conn:
            self.assertEqual(pcan_conn.bus.kwargs.get("state"), _FakeCanModule.BusState.PASSIVE)
            self.assertTrue(pcan_conn.bus.kwargs.get("ignore_config"))
        with prov.open(
            TransportConfig(
                provider_id="python-can", interface="kvaser", channel="0", listen_only=True
            )
        ) as kv_conn:
            self.assertIs(kv_conn.bus.kwargs.get("driver_mode"), False)
            self.assertNotIn("listen_only", kv_conn.bus.kwargs)
            self.assertNotIn("state", kv_conn.bus.kwargs)
            self.assertTrue(kv_conn.bus.kwargs.get("ignore_config"))
        with prov.open(
            TransportConfig(
                provider_id="python-can", interface="kvaser", channel="0", listen_only=False
            )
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
            TransportConfig(
                provider_id="python-can", interface="vector", channel="0", listen_only=True
            )
        ) as vec_conn:
            self.assertTrue(vec_conn.bus.kwargs.get("listen_only"))
        with prov.open(
            TransportConfig(provider_id="python-can", interface="gs_usb", channel="2:5")
        ) as gs_conn:
            self.assertEqual(gs_conn.bus.kwargs.get("bus"), 2)
            self.assertEqual(gs_conn.bus.kwargs.get("address"), 5)
        with prov.open(
            TransportConfig(
                provider_id="python-can", interface="socketcan", channel="can0", listen_only=True
            )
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
        with prov.open(
            TransportConfig(provider_id="python-can", interface="virtual", channel=ch_rt)
        ) as tx_peer:
            tx_peer.send_frame(0x6F0, b"\x11\x22\x33\x44\x55\x66\x77\x88")
            deadline2 = time.monotonic() + 2.0
            while time.monotonic() < deadline2:
                if any(isinstance(e, FrameRecord) and e.arbitration_id == 0x6F0 for e in events):
                    break
                time.sleep(0.01)
        stop.set()
        t.join(timeout=2.0)
        self.assertTrue(
            any(
                isinstance(e, FrameRecord) and e.data == b"\x11\x22\x33\x44\x55\x66\x77\x88"
                for e in events
            )
        )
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

    def PassThruConnect(
        self, device_id: int, protocol_id: int, flags: int, baudrate: int, ch_id_ptr
    ) -> int:
        ch_id_ptr._obj.value = 202
        self.connected.append((int(device_id), int(protocol_id), int(flags), int(baudrate)))
        return J2534_STATUS_NOERROR

    def PassThruDisconnect(self, channel_id: int) -> int:
        self.disconnected.append(int(channel_id))
        return J2534_STATUS_NOERROR

    def PassThruStartMsgFilter(
        self, channel_id: int, filter_type: int, mask_ptr, pattern_ptr, fc_ptr, fid_ptr
    ) -> int:
        m = mask_ptr._obj
        p = pattern_ptr._obj
        f_bytes = None
        if fc_ptr is not None:
            f = fc_ptr._obj
            f_bytes = bytes(f.Data[: f.DataSize])
        self.filters.append(
            (
                int(channel_id),
                int(filter_type),
                int(m.TxFlags),
                bytes(m.Data[: m.DataSize]),
                bytes(p.Data[: p.DataSize]),
                f_bytes,
            )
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
            cfg_list = cast("SCONFIG_LIST", in_ptr._obj)
            for i in range(cfg_list.NumOfParams):
                self.baudrates.append(int(cfg_list.ConfigPtr[i].Value))
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_FAST_INIT:
            self.fast_inits += 1
            rx = out_ptr._obj
            resp = b"\x83\xf1\x10\xc1\xef\x8f\xc4"
            rx.DataSize = len(resp)
            for i, b in enumerate(resp):
                rx.Data[i] = b
            return J2534_STATUS_NOERROR
        if ioctl_id == J2534_IOCTL_FIVE_BAUD_INIT:
            in_arr = cast("SBYTE_ARRAY", in_ptr._obj)
            out_arr = cast("SBYTE_ARRAY", out_ptr._obj)
            self.five_baud_addrs.append(int(in_arr.BytePtr[0]))
            out_arr.BytePtr[0] = 0xE9
            out_arr.BytePtr[1] = 0x8F
            out_arr.NumOfBytes = 2
            return J2534_STATUS_NOERROR
        return J2534_STATUS_NOERROR


class J2534TransportTests(unittest.TestCase):
    """Windows PassThru 04.04 registry discovery and mocked DLL contract tests."""

    def test_windows_registry_discovery_and_deduplication(self) -> None:
        fake_reg: list[tuple[str, str, Mapping[str, Any]]] = [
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
            self.assertEqual(
                dll_can.tx_msgs[0][2],
                struct.pack(">I", 0x7E0) + b"\x02\x09\x04\x00\x00\x00\x00\x00",
            )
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

        # 2. ISO15765 hardware ISO-TP mode (FLOW_CONTROL_FILTER + START_OF_MESSAGE skip).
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
            full_raw = struct.pack(">I", 0x7E8) + b"\x62\x12\x34\xab\xcd"
            full_msg.DataSize = len(full_raw)
            for i, b in enumerate(full_raw):
                full_msg.Data[i] = b
            dll_iso.rx_queue.extend([som, full_msg])
            self.assertEqual(conn.recv_isotp(0x7E8, timeout_s=0.2), b"\x62\x12\x34\xab\xcd")

        # 3. ISO14230 / ISO9141 K-Line: default 10400 baud, buffered read_bytes, IOCTLs.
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
            self.assertEqual(fi_rx, b"\x83\xf1\x10\xc1\xef\x8f\xc4")
            kb = conn.five_baud_init(0x33)
            self.assertEqual(kb, b"\xe9\x8f")
            self.assertEqual(conn.write_bytes(b"\x80\x10\xf0\x01\xbf\x40"), 6)
            # Queue a 0-byte START_OF_MESSAGE then a 6-byte frame; read_bytes buffers remainder.
            k_som = PASSTHRU_MSG()
            k_som.ProtocolID = J2534_PROTOCOL_ISO14230
            k_som.RxStatus = J2534_START_OF_MESSAGE
            k_som.DataSize = 0
            k_msg = PASSTHRU_MSG()
            k_msg.ProtocolID = J2534_PROTOCOL_ISO14230
            k_payload = b"\x80\xf0\x10\x02\xff\x81"
            k_msg.DataSize = len(k_payload)
            for i, b in enumerate(k_payload):
                k_msg.Data[i] = b
            dll_k.rx_queue.extend([k_som, k_msg])
            self.assertEqual(conn.read_bytes(2, timeout_s=0.1), b"\x80\xf0")
            self.assertEqual(conn.read_bytes(4, timeout_s=0.1), b"\x10\x02\xff\x81")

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
            prov_fail.open(
                TransportConfig(provider_id="j2534", interface="can", channel="mock.dll")
            )
        self.assertEqual(ctx.exception.code_name, "ERR_DEVICE_NOT_CONNECTED")

    def test_j2534_32bit_discovery_routing_and_subprocess_rpc_roundtrip(self) -> None:
        from nulz.transport.j2534 import (
            _default_j2534_api_loader,
            _SubprocessJ2534Api,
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

            reg_entries: list[tuple[str, str, Mapping[str, Any]]] = [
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
            # With 32-bit bridge enabled, both 64-bit and 32-bit drivers include bitness metadata.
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

            # Without 32-bit bridge available, 32-bit DLL is filtered out on 64-bit host.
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
            with (
                mock.patch("nulz.transport.j2534.find_j2534_bridge_x86", return_value=None),
                self.assertRaisesRegex(TransportError, "32-bit bridge helper"),
            ):
                _default_j2534_api_loader(str(dll32))

            # Full binary RPC protocol roundtrip over real stdin/stdout pipes.
            bridge_script = Path(td) / "mock_bridge.py"
            bridge_script.write_text(
                """import struct, sys
stdin = sys.stdin.buffer
stdout = sys.stdout.buffer
rx_queue = []
baudrates = []
def read_exact(n):
    buf = bytearray()
    while len(buf) < n:
        chunk = stdin.read(n - len(buf))
        if not chunk: return b''
        buf.extend(chunk)
    return bytes(buf)
def send(status, body=b''):
    payload = struct.pack('<i', status) + body
    stdout.write(struct.pack('<I', len(payload)) + payload)
    stdout.flush()
def dec_msg(buf, off):
    proto, rx, tx, ts, ex, sz = struct.unpack_from('<6I', buf, off)
    off += 24
    return (proto, rx, tx, ts, ex, buf[off:off+sz]), off + sz
def enc_msg(proto, rx, tx, ts, ex, data):
    return struct.pack('<6I', proto, rx, tx, ts, ex, len(data)) + data
while True:
    hdr = read_exact(4)
    if not hdr: break
    (plen,) = struct.unpack('<I', hdr)
    req = read_exact(plen)
    if not req: break
    op, body = req[0], req[1:]
    if op == 0x00:
        send(0, struct.pack('<I', 32))
    elif op == 0x01:
        (n,) = struct.unpack_from('<I', body, 0)
        dll = body[4:4+n].decode('utf-8')
        if 'bad' in dll:
            err = b'simulated load failure'
            send(-2, struct.pack('<I', len(err)) + err)
        else:
            send(0)
    elif op == 0x02:
        send(0, struct.pack('<I', 101))
    elif op == 0x03:
        send(0)
    elif op == 0x04:
        send(0, struct.pack('<I', 202))
    elif op == 0x05:
        send(0)
    elif op == 0x06:
        if not rx_queue:
            send(0x10, struct.pack('<I', 0))
        else:
            m = rx_queue.pop(0)
            send(0, struct.pack('<I', 1) + enc_msg(*m))
    elif op == 0x07:
        ch, to, cnt = struct.unpack_from('<3I', body, 0)
        m, _ = dec_msg(body, 12)
        # Echo back a deterministic reply for K-Line / CAN / ISO15765
        if m[0] == 4:
            rx_queue.append((4, 0, 0, 1000, 0, b'\\x82\\xF1\\x18\\x7E\\x00\\x09'))
        elif m[0] == 5:
            can_rep = struct.pack('>I', 0x7E8) + b'\\x02\\x50\\x01'
            rx_queue.append((5, 0, 0, 2000000, 0, can_rep))
        send(0, struct.pack('<I', cnt))
    elif op == 0x08:
        send(0, struct.pack('<I', 303))
    elif op == 0x09:
        send(0)
    elif op == 0x0A:
        ch, iid = struct.unpack_from('<2I', body, 0)
        if iid == 0x03:
            send(0, struct.pack('<I', 12450))
        elif iid == 0x02:
            (n,) = struct.unpack_from('<I', body, 8)
            off = 12
            for _ in range(n):
                p, v = struct.unpack_from('<2I', body, off)
                off += 8
                if p == 1: baudrates.append(v)
            send(0)
        elif iid == 0x04:
            send(0, struct.pack('<I', 2) + b'\\xE9\\x8F')
        elif iid == 0x05:
            fi = b'\\x83\\xF1\\x18\\xC1\\xEF\\x8F\\xC8'
            send(0, enc_msg(4, 0, 0, 0, 0, fi))
        else:
            send(0)
    elif op == 0x0B:
        msg = b'bridge mock ok'
        send(0, struct.pack('<I', len(msg)) + msg)
    elif op == 0x0F:
        send(0)
        break
""",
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
                self.assertEqual(
                    conn.fast_init(b"\x81\x18\xf1\x81"), b"\x83\xf1\x18\xc1\xef\x8f\xc8"
                )
                self.assertEqual(conn.five_baud_init(0x18), b"\xe9\x8f")
                conn.set_baudrate(57_600)
                conn.set_kline_timings(p3_min=10, p4_min=2, loopback=0)
                conn.write_bytes(b"\x81\x18\xf1\x3e")
                self.assertEqual(
                    conn.read_kline_message(timeout_s=1.0), b"\x82\xf1\x18\x7e\x00\x09"
                )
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
                """#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef struct {
    uint32_t ProtocolID, RxStatus, TxFlags, Timestamp, DataSize, ExtraDataIndex;
    uint8_t Data[4128];
} PT_MSG;
typedef struct { uint32_t Parameter, Value; } PT_SCONFIG;
typedef struct { uint32_t NumOfParams; PT_SCONFIG *ConfigPtr; } PT_SCONFIG_LIST;
typedef struct { uint32_t NumOfBytes; uint8_t *BytePtr; } PT_SBYTE_ARRAY;
static PT_MSG g_rx; static int g_has_rx = 0;
long __stdcall PassThruOpen(void *pName, uint32_t *pDev) {
    (void)pName;
    printf("noisy vendor stdout\\n"); fflush(stdout);
    *pDev = 7; return 0;
}
long __stdcall PassThruClose(uint32_t dev) { (void)dev; return 0; }
long __stdcall PassThruConnect(
    uint32_t dev, uint32_t p, uint32_t f, uint32_t b, uint32_t *ch
) {
    (void)dev; (void)p; (void)f; (void)b; *ch = 11; return 0;
}
long __stdcall PassThruDisconnect(uint32_t ch) { (void)ch; return 0; }
long __stdcall PassThruStartMsgFilter(
    uint32_t ch, uint32_t ft, PT_MSG *m, PT_MSG *p, PT_MSG *fc, uint32_t *fid
) {
    (void)ch; (void)ft; (void)m; (void)p; (void)fc; *fid = 19; return 0;
}
long __stdcall PassThruStopMsgFilter(uint32_t ch, uint32_t fid) {
    (void)ch; (void)fid; return 0;
}
long __stdcall PassThruWriteMsgs(uint32_t ch, PT_MSG *msgs, uint32_t *cnt, uint32_t to) {
    (void)ch; (void)to;
    printf("tx debug\\n"); fflush(stdout);
    if (*cnt > 0) { g_rx = msgs[0]; g_rx.Data[0] ^= 0x40; g_has_rx = 1; }
    return 0;
}
long __stdcall PassThruReadMsgs(uint32_t ch, PT_MSG *msgs, uint32_t *cnt, uint32_t to) {
    (void)ch; (void)to;
    if (!g_has_rx) { *cnt = 0; return 0x10; }
    msgs[0] = g_rx; g_has_rx = 0; *cnt = 1; return 0;
}
long __stdcall PassThruIoctl(uint32_t ch, uint32_t iid, void *in_p, void *out_p) {
    (void)ch;
    if (iid == 0x03 && out_p) { *(uint32_t *)out_p = 13120; return 0; }
    if (iid == 0x04 && in_p && out_p) {
        PT_SBYTE_ARRAY *out_a = (PT_SBYTE_ARRAY *)out_p;
        if (out_a->NumOfBytes >= 2 && out_a->BytePtr) {
            out_a->BytePtr[0] = 0xE9;
            out_a->BytePtr[1] = 0x8F;
            out_a->NumOfBytes = 2;
        }
        return 0;
    }
    if (iid == 0x05 && in_p && out_p) {
        PT_MSG *rx = (PT_MSG *)out_p;
        const uint8_t rep[7] = {0x83, 0xF1, 0x18, 0xC1, 0xEF, 0x8F, 0xC8};
        rx->ProtocolID = ((PT_MSG *)in_p)->ProtocolID;
        rx->DataSize = 7; memcpy(rx->Data, rep, 7); return 0;
    }
    return 0;
}
long __stdcall PassThruGetLastError(char *buf) {
    strcpy(buf, "x86 ok"); return 0;
}
""",
                encoding="utf-8",
            )
            dll_def.write_text(
                "EXPORTS\n"
                "    PassThruOpen\n"
                "    PassThruClose\n"
                "    PassThruConnect\n"
                "    PassThruDisconnect\n"
                "    PassThruReadMsgs\n"
                "    PassThruWriteMsgs\n"
                "    PassThruStartMsgFilter\n"
                "    PassThruStopMsgFilter\n"
                "    PassThruIoctl\n"
                "    PassThruGetLastError\n",
                encoding="utf-8",
            )
            vcvars_call = f'call "{vcvars_path}"'
            if vcvars_args:
                vcvars_call += " " + " ".join(vcvars_args)
            cl_cmd = f'cl.exe /nologo /LD /MT "{dll_src}" /Fe:"{dll_out}" /link /DEF:"{dll_def}"'
            bat_path.write_text(
                "\r\n".join(
                    (
                        "@echo off",
                        f"{vcvars_call} || exit /b 1",
                        cl_cmd,
                    )
                )
                + "\r\n",
                encoding="utf-8",
            )
            res = subprocess.run(
                ["cmd.exe", "/d", "/c", str(bat_path)],
                cwd=td,
                check=False,
                capture_output=True,
                text=True,
            )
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
                self.assertEqual(
                    conn.fast_init(b"\x81\x18\xf1\x81"), b"\x83\xf1\x18\xc1\xef\x8f\xc8"
                )
                self.assertEqual(conn.five_baud_init(0x18), b"\xe9\x8f")
                conn.set_baudrate(57_600)
                conn.write_bytes(b"\x81\x18\xf1\x3e")
                self.assertEqual(conn.read_kline_message(timeout_s=1.0), b"\xc1\x18\xf1\x3e")


if __name__ == "__main__":
    unittest.main()
