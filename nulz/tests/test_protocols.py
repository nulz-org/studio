"""Deterministic simulator and loopback tests for Step 0B-2 protocols and units.

Covers:
- SAE J1979 OBD-II (Mode 01 discovery & batched polling, Mode 03/07/04 DTC, Mode 09 VIN/CALID/CVN)
- ISO 14229-1 UDS (0x10/0x3E/0x22/0x2C DDDI/0x23/0x19/0x14, NRC 0x78 Response Pending)
- Nissan NCS / KWP2000 profile (0x10 0xC0, 0x21 0x10, 0xAC 0x81 + 0x21 0x81 fast-poll, 0x30, 0x31, 0x3B)
- RomRaider logger_*.xml parser (P*/E*/S*/DTCs/multi-unit conversions + XXE defense)
- Subaru SSM2 over CAN (ISO-TP) and K-Line (4800 baud with echo stripping)
- Metric/Imperial global & per-channel unit switching across ChannelCatalog, metric_value,
  series_window, sparkline_windows, range_stats, and RomLiveTracker logparam/unit alignment
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest

from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard import units as dashboard_units
from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.protocols import (
    NISSAN_DYNAMIC_LID_MAX_BYTES,
    NISSAN_WORK_SUPPORT_APPLY,
    NISSAN_WORK_SUPPORT_FINISH,
    NISSAN_WORK_SUPPORT_STORE,
    NegativeResponseError,
    NissanNcsProtocol,
    Obd2Protocol,
    ProtocolError,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    UdsDidSpec,
    UdsProtocol,
    decode_ssm_kline_packet,
    default_protocol_registry,
    encode_ssm_kline_packet,
)
from tools.can_dashboard.rom.defs import (
    AxisDef,
    RomDefinition,
    RomIdDef,
    ScalingDef,
    TableDef,
)
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.rom.tracker import RomLiveTracker
from tools.can_dashboard.transport.base import (
    TransportConfig,
    TransportConnection,
)
from tools.can_dashboard.transport.isotp import (
    ISOTP_FS_CTS,
    IsoTpReceiver,
    IsoTpSender,
)
from tools.can_dashboard.transport.serial_kline import SerialKlineTransport


class _IsoTpLoopbackEcuConnection(TransportConnection):
    """Deterministic in-memory CAN TransportConnection backed by a simulated ISO-TP ECU."""

    def __init__(
        self,
        handler,
        *,
        rx_id: int = 0x7E0,
        tx_id: int = 0x7E8,
        listen_only: bool = False,
        protocol: str = "can",
    ) -> None:
        super().__init__(
            TransportConfig(
                provider_id="sim",
                interface="can",
                channel="sim0",
                listen_only=listen_only,
                protocol=protocol,
            )
        )
        self._handler = handler
        self._ecu_rx_id = rx_id
        self._ecu_tx_id = tx_id
        self._rx_from_ecu: deque[FrameRecord] = deque()
        self._ecu_isotp_rx = IsoTpReceiver()
        self._active_senders: deque[IsoTpSender] = deque()
        self._pending_responses: deque[bytes] = deque()
        self.tx_payloads: list[bytes] = []
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def _enqueue_ecu_payload(self, payload: bytes) -> None:
        sender = IsoTpSender(payload, pad_byte=0x00)
        first = sender.next_frame()
        assert first is not None
        self._rx_from_ecu.append(
            FrameRecord(self._ecu_tx_id, first, 0.0, time.monotonic(), dlc=len(first))
        )
        if not sender.complete:
            self._active_senders.append(sender)

    def _drain_pending_responses(self) -> None:
        while self._pending_responses and not self._active_senders:
            self._enqueue_ecu_payload(self._pending_responses.popleft())

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del is_extended_id, is_remote_frame, timeout_s
        if self.config.listen_only:
            raise ProtocolError("cannot transmit in listen-only mode")
        raw = bytes(data)
        pci = (raw[0] >> 4) & 0x0F if raw else -1
        if pci == 0x3 and self._active_senders:
            # Flow Control from tester -> pump ECU sender frames.
            sender = self._active_senders[0]
            sender.feed_flow_control(raw)
            while not sender.complete and not sender.waiting_for_fc:
                nxt = sender.next_frame()
                if nxt is None:
                    break
                self._rx_from_ecu.append(
                    FrameRecord(self._ecu_tx_id, nxt, 0.0, time.monotonic(), dlc=len(nxt))
                )
            if sender.complete:
                self._active_senders.popleft()
                self._drain_pending_responses()
            return

        res = self._ecu_isotp_rx.feed(raw, arbitration_id=can_id)
        if res.need_flow_control and res.flow_control_frame is not None:
            self._rx_from_ecu.append(
                FrameRecord(
                    self._ecu_tx_id,
                    res.flow_control_frame,
                    0.0,
                    time.monotonic(),
                    dlc=len(res.flow_control_frame),
                )
            )
        if res.complete and res.payload is not None:
            req_payload = bytes(res.payload)
            self._ecu_isotp_rx.reset()
            self.tx_payloads.append(req_payload)
            replies = self._handler(req_payload)
            if replies is None:
                return
            if isinstance(replies, (bytes, bytearray)):
                replies = [bytes(replies)]
            for rep in replies:
                self._pending_responses.append(bytes(rep))
            self._drain_pending_responses()

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        del timeout_s
        self._drain_pending_responses()
        if not self._rx_from_ecu:
            return None
        return self._rx_from_ecu.popleft()


class _FakeKlineSsmSerial:
    """Single-wire K-Line serial port mock that echoes TX and answers SSM2 packets."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.rx_buf = bytearray()
        self.tx_buf = bytearray()
        self.timeout: float | None = 0.1
        self.break_condition = False
        self.closed = False

    def reset_input_buffer(self) -> None:
        self.rx_buf.clear()

    def reset_output_buffer(self) -> None:
        pass

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_buf.extend(raw)
        # Single-wire K-Line echo: tester receives its own transmitted bytes first.
        self.rx_buf.extend(raw)
        # Decode full SSM2 packet and append ECU reply.
        if len(self.tx_buf) >= 6:
            try:
                dst, src, payload = decode_ssm_kline_packet(bytes(self.tx_buf))
            except ProtocolError:
                pass
            else:
                self.tx_buf.clear()
                reply_payload = self._handler(payload)
                if reply_payload is not None:
                    self.rx_buf.extend(
                        encode_ssm_kline_packet(reply_payload, dst=src, src=dst)
                    )
        return len(raw)

    def flush(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        n = min(size, len(self.rx_buf))
        if n <= 0:
            return b""
        out = bytes(self.rx_buf[:n])
        del self.rx_buf[:n]
        return out

    def close(self) -> None:
        self.closed = True


SAMPLE_LOGGER_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger version="370">
  <protocols>
    <protocol id="SSM" baud="4800">
      <parameters>
        <parameter id="P2" name="Coolant Temperature" desc="Engine coolant temp" ecubyteindex="0" ecubit="7">
          <address length="1">0x000008</address>
          <conversions>
            <conversion units="degC" expr="x-40" format="0.0" />
            <conversion units="degF" expr="32+9*(x-40)/5" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P8" name="Engine Speed" desc="Engine RPM" ecubyteindex="0" ecubit="6">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="RPM" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P9" name="Vehicle Speed" desc="Vehicle speed" ecubyteindex="0" ecubit="5">
          <address length="1">0x000010</address>
          <conversions>
            <conversion units="km/h" expr="x" format="0.0" />
            <conversion units="mph" expr="x*0.621371" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P99" name="Unsupported Param" desc="Not supported by ECU" ecubyteindex="0" ecubit="0">
          <address length="1">0x000099</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
      </parameters>
      <switches>
        <switch id="S10" name="AT Vehicle ID" desc="Auto transmission" byte="0x000061" bit="7" ecubyteindex="0" ecubit="4" />
      </switches>
      <ecuparams>
        <ecuparam id="E2" name="Feedback Knock Correction" desc="FBKC">
          <ecu id="4B12784007, 4B12784008">
            <address length="4">0xFF6B80</address>
          </ecu>
          <conversions>
            <conversion units="deg" expr="x" format="0.00" storagetype="float" />
          </conversions>
        </ecuparam>
        <ecuparam id="E99" name="Other ECU Only" desc="Different ECU">
          <ecu id="DEADBEEF01">
            <address length="2">0xFF7000</address>
          </ecu>
          <conversions>
            <conversion units="g/s" expr="x*0.01" format="0.00" />
          </conversions>
        </ecuparam>
      </ecuparams>
      <dtcodes>
        <dtcode id="D1" name="P0011 Intake Camshaft Position Timing" tmpaddr="0x00008E" memaddr="0x000090" bit="7" />
        <dtcode id="D2" name="P0300 Random Misfire Detected" tmpaddr="0x00008E" memaddr="0x000090" bit="6" />
      </dtcodes>
    </protocol>
  </protocols>
</logger>
"""


class Obd2ProtocolTests(unittest.TestCase):
    def test_obd2_discovery_polling_fallback_dtc_and_mode09(self) -> None:
        reject_multi = [False]
        cleared = [False]
        pending_once = [True]

        # Supported PIDs bitmap for 0x00:
        # 0x05 (ECT), 0x0C (RPM), 0x0D (VSS), 0x0E (Timing), 0x10 (MAF), 0x20 (next page)
        mask_00 = (
            (1 << (32 - 5))
            | (1 << (32 - 12))
            | (1 << (32 - 13))
            | (1 << (32 - 14))
            | (1 << (32 - 16))
            | (1 << 0)
        )
        # Page 0x20: 0x33 (Baro = 0x20 + 0x13 -> bit 19), no 0x40 continuation
        mask_20 = 1 << (32 - (0x33 - 0x20))

        pid_values = {
            0x05: bytes([125]),  # 85 degC
            0x0C: struct.pack(">H", 3200 * 4),  # 3200 RPM
            0x0D: bytes([100]),  # 100 km/h
            0x0E: bytes([168]),  # 20.0 degBTDC
            0x10: struct.pack(">H", 1234),  # 12.34 g/s
            0x33: bytes([101]),  # 101 kPa
        }

        def ecu_handler(req: bytes):
            mode = req[0]
            if mode == 0x01:
                pids = list(req[1:])
                if len(pids) > 1 and reject_multi[0]:
                    return b"\x7F\x01\x13"
                resp = bytearray([0x41])
                for pid in pids:
                    if pid == 0x00:
                        resp.append(0x00)
                        resp.extend(struct.pack(">I", mask_00))
                    elif pid == 0x20:
                        resp.append(0x20)
                        resp.extend(struct.pack(">I", mask_20))
                    elif pid in pid_values:
                        resp.append(pid)
                        resp.extend(pid_values[pid])
                if pending_once[0] and pids == [0x0C]:
                    pending_once[0] = False
                    return [b"\x7F\x01\x78", bytes(resp)]
                return bytes(resp)
            if mode == 0x03:
                # 2 confirmed DTCs: P0300 (0x0300) and U1000 (0xD000) + trailing 0x0000
                return b"\x43\x02\x03\x00\xD0\x00\x00\x00"
            if mode == 0x07:
                # 1 pending DTC: P0171 (0x0171)
                return b"\x47\x01\x01\x71"
            if mode == 0x04:
                cleared[0] = True
                return b"\x44"
            if mode == 0x09 and len(req) >= 2:
                if req[1] == 0x02:
                    return b"\x49\x02\x01" + b"JN1CV61E08M123456"
                if req[1] == 0x04:
                    return b"\x49\x04\x01" + b"1JK08A".ljust(16, b"\x00")
                if req[1] == 0x06:
                    return b"\x49\x06\x01\x12\x34\xAB\xCD"
            return b"\x7F" + bytes([mode, 0x11])

        conn = _IsoTpLoopbackEcuConnection(ecu_handler)
        reg = default_protocol_registry()
        session = reg.create_session("obd2", conn)
        with session:
            params = session.discover_parameters()
            keys = {p.key for p in params}
            self.assertEqual(
                keys,
                {"obd:ect", "obd:rpm", "obd:vss", "obd:timing", "obd:maf", "obd:baro"},
            )
            # NRC 0x78 Response Pending on single read_pid(0x0C) resolves transparently.
            self.assertAlmostEqual(session.read_pid(0x0C), 3200.0, places=2)

            # Batched multi-PID polling in a single ISO-TP round-trip.
            session.select_parameters(["P8", "obd:ect", "obd:vss", "obd:maf"])
            before_tx = len(conn.tx_payloads)
            sample = session.poll_once()
            self.assertEqual(len(conn.tx_payloads) - before_tx, 1)
            self.assertAlmostEqual(sample.values["obd:rpm"], 3200.0, places=2)
            self.assertAlmostEqual(sample.values["obd:ect"], 85.0, places=2)
            self.assertAlmostEqual(sample.values["obd:vss"], 100.0, places=2)
            self.assertAlmostEqual(sample.values["obd:maf"], 12.34, places=2)
            self.assertAlmostEqual(sample.logparam_values["P8"], 3200.0, places=2)

            # Automatic degradation to single-PID polling when ECU rejects multi-PID frame.
            reject_multi[0] = True
            sample_fb = session.poll_once()
            self.assertFalse(session.multi_pid)
            self.assertAlmostEqual(sample_fb.values["obd:rpm"], 3200.0, places=2)
            self.assertAlmostEqual(sample_fb.values["obd:ect"], 85.0, places=2)

            # DTC read (Mode 03 + Mode 07) and clear (Mode 04).
            dtcs = session.read_dtcs(include_pending=True)
            self.assertEqual([(d.code, d.status) for d in dtcs], [
                ("P0300", "confirmed"),
                ("U1000", "confirmed"),
                ("P0171", "pending"),
            ])
            self.assertTrue(session.clear_dtcs())
            self.assertTrue(cleared[0])

            # Mode 09 multi-frame ISO-TP VIN, CALID, CVN.
            info = session.read_ecu_info()
            self.assertEqual(info.vin, "JN1CV61E08M123456")
            self.assertEqual(info.cal_id, "1JK08A")
            self.assertEqual(info.cvn, "1234ABCD")


class UdsAndNissanNcsTests(unittest.TestCase):
    def test_uds_session_nrc78_dddi_memory_and_dtc(self) -> None:
        dddi_map: dict[int, list[int]] = {}
        did_store: dict[int, bytes] = {
            0xF190: b"JN1CV61E08M999999",
            0x1001: struct.pack(">H", 2400),
            0x1002: bytes([130]),
        }
        mem_store = {0xFFFF1000: bytes([0xAA, 0xBB, 0xCC, 0xDD])}
        tester_presents = [0]
        dtc_cleared = [False]
        nrc78_once = [True]

        def ecu_handler(req: bytes):
            sid = req[0]
            if sid == 0x10:
                return bytes([0x50, req[1], 0x00, 0x32, 0x01, 0xF4])
            if sid == 0x3E:
                tester_presents[0] += 1
                return bytes([0x7E, req[1] & 0x7F])
            if sid == 0x2C:
                sub = req[1]
                dddi = struct.unpack(">H", req[2:4])[0]
                if sub == 0x03:
                    dddi_map.pop(dddi, None)
                    return bytes([0x6C, 0x03]) + req[2:4]
                if sub == 0x01:
                    src_dids: list[int] = []
                    pos = 4
                    while pos + 4 <= len(req):
                        src_dids.append(struct.unpack(">H", req[pos : pos + 2])[0])
                        pos += 4
                    dddi_map[dddi] = src_dids
                    return bytes([0x6C, 0x01]) + req[2:4]
                return b"\x7F\x2C\x12"
            if sid == 0x22:
                if nrc78_once[0]:
                    nrc78_once[0] = False
                    return [b"\x7F\x22\x78", b"\x62" + req[1:3] + did_store[struct.unpack(">H", req[1:3])[0]]]
                resp = bytearray([0x62])
                pos = 1
                while pos + 2 <= len(req):
                    did = struct.unpack(">H", req[pos : pos + 2])[0]
                    pos += 2
                    if did in dddi_map:
                        resp.extend(struct.pack(">H", did))
                        for src_did in dddi_map[did]:
                            resp.extend(did_store[src_did])
                    elif did in did_store:
                        resp.extend(struct.pack(">H", did))
                        resp.extend(did_store[did])
                    else:
                        return b"\x7F\x22\x31"
                return bytes(resp)
            if sid == 0x23:
                alfid = req[1]
                addr_len = alfid & 0x0F
                size_len = (alfid >> 4) & 0x0F
                addr = int.from_bytes(req[2 : 2 + addr_len], "big")
                size = int.from_bytes(req[2 + addr_len : 2 + addr_len + size_len], "big")
                return b"\x63" + mem_store[addr][:size]
            if sid == 0x19 and req[1] == 0x02:
                # 0x59 0x02 <avail_mask> <3B DTC + status>...
                # P0300-00 (0x03 0x00 0x00, confirmed 0x08), P0171-12 (0x01 0x71 0x12, pending 0x04)
                return b"\x59\x02\xFF\x03\x00\x00\x08\x01\x71\x12\x04"
            if sid == 0x14:
                dtc_cleared[0] = True
                return b"\x54"
            return bytes([0x7F, sid, 0x11])

        now_t = [10.0]
        conn = _IsoTpLoopbackEcuConnection(ecu_handler)
        dids = (
            UdsDidSpec("rpm", "RPM", "Engine", "RPM", 0, did=0x1001, length=2, scale=1.0),
            UdsDidSpec("ect", "Coolant", "Temps", "degC", 1, did=0x1002, length=1, scale=1.0, offset=-40.0),
        )
        session = UdsProtocol().create_session(conn, dids=dids, tester_present_interval_s=1.0)
        session._clock = lambda: now_t[0]
        with session:
            session.start_diagnostic_session(0x03)
            # First read hits NRC 0x78 Response Pending then resolves cleanly.
            info = session.read_ecu_info()
            self.assertEqual(info.vin, "JN1CV61E08M999999")

            # Fast-poll via 0x2C DDDI: defines 0xF200 once and polls both DIDs in 1 round-trip.
            session.select_parameters(["uds:rpm", "uds:ect"])
            s1 = session.poll_once()
            self.assertAlmostEqual(s1.values["uds:rpm"], 2400.0, places=2)
            self.assertAlmostEqual(s1.values["uds:ect"], 90.0, places=2)
            # Second poll reuses DDDI without redefining 0x2C, and advances clock to trigger TesterPresent.
            now_t[0] += 1.5
            before_tx = len(conn.tx_payloads)
            s2 = session.poll_once()
            self.assertEqual(tester_presents[0], 1)
            new_sids = [p[0] for p in conn.tx_payloads[before_tx:]]
            self.assertEqual(new_sids, [0x3E, 0x22])
            self.assertAlmostEqual(s2.values["uds:rpm"], 2400.0, places=2)

            # ReadMemoryByAddress (0x23).
            self.assertEqual(session.read_memory_by_address(0xFFFF1000, 4), b"\xAA\xBB\xCC\xDD")

            # UDS DTC read (0x19 0x02) & clear (0x14).
            dtcs = session.read_dtcs()
            self.assertEqual([(d.code, d.status) for d in dtcs], [
                ("P0300", "confirmed"),
                ("P0171-12", "pending"),
            ])
            self.assertTrue(session.clear_dtcs())
            self.assertTrue(dtc_cleared[0])

    def test_nissan_ncs_session_dynamic_lid_fast_poll_active_test_and_work_support(self) -> None:
        ram = {
            0xFFFF11F4: 0x01,  # RPM word hi (0x0100 = 256 -> *12.5 = 3200 RPM)
            0xFFFF11F5: 0x00,
            0xFFFF2324: 138,   # Exhaust CVTC B1 = (138-128)*0.5 = +5.0 degCA
        }
        dyn_addrs: list[int] = []
        io_calls: list[bytes] = []
        ws_calls: list[bytes] = []
        routine_calls: list[bytes] = []

        def nissan_ecu(req: bytes):
            sid = req[0]
            if sid == 0x10 and req[1] == 0xC0:
                return b"\x50\xC0"
            if sid == 0x21 and req[1] == 0x10:
                return b"\x61\x10" + b"23710-JK08A"
            if sid == 0xAC and req[1] == 0x81:
                dyn_addrs.clear()
                pos = 2
                while pos + 5 <= len(req) and req[pos] == 0x83:
                    addr = struct.unpack(">I", req[pos + 1 : pos + 5])[0]
                    dyn_addrs.append(addr)
                    pos += 5
                return b"\xEC\x81"
            if sid == 0x21 and req[1] == 0x81:
                return b"\x61\x81" + bytes(ram.get(a, 0) for a in dyn_addrs)
            if sid == 0x30:
                io_calls.append(bytes(req))
                return b"\x70" + req[1:2] + b"\x01"
            if sid == 0x31:
                routine_calls.append(bytes(req))
                return b"\x71" + req[1:4] + b"\x00"
            if sid == 0x3B:
                ws_calls.append(bytes(req))
                if req[1] == 0x00:
                    return b"\x7B\x00\xC0\x00\x00\x00"
                return b"\x7B" + req[1:2]
            return bytes([0x7F, sid, 0x11])

        conn = _IsoTpLoopbackEcuConnection(nissan_ecu)
        ram_specs = (
            UdsDidSpec("rpm_ram", "RPM", "Engine", "RPM", 0, ram_address=0xFFFF11F4, length=2, scale=12.5, logparam="P8"),
            UdsDidSpec("ex_cvtc_b1", "Exhaust CVTC B1", "CVTC", "degCA", 1, ram_address=0xFFFF2324, length=1, scale=0.5, offset=-64.0),
        )
        session = NissanNcsProtocol().create_session(conn, dids=ram_specs, fast_poll_mode="nissan_lid")
        with session:
            # 0x10 0xC0 + 0x21 0x10 ECU ID.
            self.assertEqual(session.start_diagnostic_session(), b"\xC0")
            info = session.read_ecu_info()
            self.assertEqual(info.part_number, "23710-JK08A")

            # 0xAC 0x81 + 0x21 0x81 dynamic LID fast-poll.
            session.select_parameters(["ncs:rpm_ram", "ncs:ex_cvtc_b1"])
            s1 = session.poll_once()
            self.assertEqual(dyn_addrs, [0xFFFF11F4, 0xFFFF11F5, 0xFFFF2324])
            self.assertAlmostEqual(s1.values["ncs:rpm_ram"], 3200.0, places=2)
            self.assertAlmostEqual(s1.values["ncs:ex_cvtc_b1"], 5.0, places=2)
            self.assertAlmostEqual(s1.logparam_values["P8"], 3200.0, places=2)

            # Enforce JK08A 62-byte dynamic LID ceiling.
            with self.assertRaises(ProtocolError):
                session.nissan_define_dynamic_lid([0xFFFF1000 + i for i in range(NISSAN_DYNAMIC_LID_MAX_BYTES + 1)])

            # 0x30 Active Test, 0x31 RoutineControl, 0x3B Work Support.
            self.assertEqual(session.nissan_io_control(0x11, 0x03, b"\x01"), b"\x11\x01")
            self.assertEqual(session.routine_control(0x01, 0x0201), b"\x01\x02\x01\x00")
            self.assertEqual(session.nissan_work_support(0x00), b"\xC0\x00\x00\x00")
            self.assertEqual(session.nissan_work_support(0x01, 0xFE, NISSAN_WORK_SUPPORT_APPLY), b"")
            self.assertEqual(session.nissan_work_support(0x01, 0xFE, NISSAN_WORK_SUPPORT_STORE), b"")
            self.assertEqual(session.nissan_work_support(0x01, 0x00, NISSAN_WORK_SUPPORT_FINISH), b"")
            self.assertEqual(len(io_calls), 1)
            self.assertEqual(len(routine_calls), 1)
            self.assertEqual(len(ws_calls), 4)


class SsmAndLoggerXmlTests(unittest.TestCase):
    def _make_ssm_ecu_handler(self, ram_map: dict[int, int]):
        # ECU ID 4B12784007, capability byte 0 = 0b1111_0000 (supports P2 bit7, P8 bit6, P9 bit5, S10 bit4; NOT P99 bit0)
        init_payload = b"\xFF\x12\x34\x56" + bytes.fromhex("4B12784007") + bytes([0xF0])

        def handler(req: bytes) -> bytes:
            cmd = req[0]
            if cmd == 0xBF:
                return init_payload
            if cmd == 0xA8:
                out = bytearray([0xE8])
                pos = 2
                while pos + 3 <= len(req):
                    addr = int.from_bytes(req[pos : pos + 3], "big")
                    pos += 3
                    out.append(ram_map.get(addr, 0))
                return bytes(out)
            if cmd == 0xA0:
                addr = int.from_bytes(req[2:5], "big")
                length = req[5] + 1
                return bytes([0xE0]) + bytes(ram_map.get(addr + i, 0) for i in range(length))
            if cmd == 0xB8:
                addr = int.from_bytes(req[1:4], "big")
                val = req[4]
                ram_map[addr] = val
                return bytes([0xF8, val])
            raise AssertionError(f"unexpected SSM cmd 0x{cmd:02X}")

        return handler

    def test_logger_xml_xxe_rejected_and_ssm_kline_and_can_polling(self) -> None:
        provider = RomRaiderLoggerXmlProvider()
        # XXE / DOCTYPE must be rejected cleanly.
        with self.assertRaises(ValueError):
            provider.load_bytes(b'<!DOCTYPE foo [<!ENTITY xxe "bad">]><logger/>')

        defn = provider.load_bytes(SAMPLE_LOGGER_XML)
        self.assertEqual(defn.protocol_id, "SSM")
        self.assertEqual(len(defn.parameters), 4)
        self.assertEqual(len(defn.ecu_params), 2)
        self.assertEqual(len(defn.switches), 1)
        self.assertEqual(len(defn.dtcodes), 2)

        fbkc_bytes = struct.pack(">f", -1.40)
        ram_map = {
            0x000008: 128,   # ECT = 88.0 degC
            0x00000E: 0x3E,  # RPM = 0x3E80 / 4 = 4000 RPM
            0x00000F: 0x80,
            0x000010: 120,   # VSS = 120.0 km/h
            0x000061: 0x80,  # S10 bit7 = 1
            0xFF6B80: fbkc_bytes[0],
            0xFF6B81: fbkc_bytes[1],
            0xFF6B82: fbkc_bytes[2],
            0xFF6B83: fbkc_bytes[3],
            0x000090: 0x80,  # D1 P0011 stored (memaddr bit 7)
            0x00008E: 0x40,  # D2 P0300 pending (tmpaddr bit 6)
        }
        ecu_handler = self._make_ssm_ecu_handler(ram_map)

        # 1. SSM2 over K-Line (4800 baud with echo stripping).
        kline_ser = _FakeKlineSsmSerial(ecu_handler)
        kline_prov = SerialKlineTransport(serial_factory=lambda *_a, **_kw: kline_ser)
        with kline_prov.open(TransportConfig(provider_id="serial-kline", interface="ssm", channel="COM4")) as kconn:
            ssm_k = SsmProtocol().create_session(kconn, logger_def=defn)
            self.assertEqual(ssm_k.transport_mode, "kline")
            with ssm_k:
                params = ssm_k.discover_parameters()
                pkeys = {p.key for p in params}
                # Capability byte filters out P99; ECU ID 4B12784007 includes E2 and excludes E99.
                self.assertEqual(pkeys, {"ssm:P2", "ssm:P8", "ssm:P9", "ssm:E2", "ssm:S10"})
                ssm_k.select_parameters(["P2", "P8", "P9", "E2", "S10"])
                sample = ssm_k.poll_once()
                self.assertAlmostEqual(sample.values["ssm:P2"], 88.0, places=2)
                self.assertAlmostEqual(sample.values["ssm:P8"], 4000.0, places=2)
                self.assertAlmostEqual(sample.values["ssm:P9"], 120.0, places=2)
                self.assertAlmostEqual(sample.values["ssm:E2"], -1.40, places=2)
                self.assertEqual(sample.values["ssm:S10"], 1.0)
                self.assertAlmostEqual(sample.logparam_values["P8"], 4000.0, places=2)
                self.assertAlmostEqual(sample.logparam_values["E2"], -1.40, places=2)
                # Block read & DTC read & clear DTC.
                self.assertEqual(ssm_k.read_block(0x00000E, 2), b"\x3E\x80")
                dtcs = ssm_k.read_dtcs()
                self.assertEqual([(d.code, d.status) for d in dtcs], [
                    ("P0011", "confirmed"),
                    ("P0300", "pending"),
                ])
                self.assertTrue(ssm_k.clear_dtcs())
                self.assertEqual(ram_map[0x000060], 0x40)

        # 2. SSM2 over CAN (ISO-TP 0x7E0/0x7E8).
        can_conn = _IsoTpLoopbackEcuConnection(ecu_handler)
        ssm_can = SsmProtocol().create_session(can_conn, logger_def=defn, transport_mode="can")
        with ssm_can:
            info = ssm_can.read_ecu_info()
            self.assertEqual(info.ecu_id, "4B12784007")
            ssm_can.select_parameters(["P8", "E2"])
            sample_can = ssm_can.poll_once()
            self.assertAlmostEqual(sample_can.values["ssm:P8"], 4000.0, places=2)
            self.assertAlmostEqual(sample_can.values["ssm:E2"], -1.40, places=2)


class UnitsAndTrackerIntegrationTests(unittest.TestCase):
    def test_logger_xml_catalog_rom_tracker_logparam_and_metric_imperial_switching(self) -> None:
        # Build a tiny ROM definition whose 3D map axes use RomRaider logparam IDs:
        # X axis = P8 (RPM), Y axis = P2 (Coolant Temp in degF breakpoints!).
        rom_bytes = bytearray(0x200)
        # X breakpoints: 1000, 2000, 4000 RPM (uint16 big-endian at 0x10)
        struct.pack_into(">HHH", rom_bytes, 0x10, 1000, 2000, 4000)
        # Y breakpoints: 32 degF (0 C), 122 degF (50 C), 212 degF (100 C) (uint16 at 0x20)
        struct.pack_into(">HHH", rom_bytes, 0x20, 32, 122, 212)
        # 3x3 table data at 0x30 (values 10..90)
        for idx in range(9):
            rom_bytes[0x30 + idx] = (idx + 1) * 10

        tbl = TableDef(
            id="ign_table",
            type="3D",
            name="Base Ignition",
            category="Ignition",
            description="Test ignition map",
            address=0x30,
            storage_type="uint8",
            endian="big",
            size_x=3,
            size_y=3,
            scaling=ScalingDef(units="degBTDC", expression="x", to_raw="x", format="0.0"),
            x_axis=AxisDef(
                kind="rom",
                name="Engine Speed",
                address=0x10,
                storage_type="uint16",
                endian="big",
                length=3,
                scaling=ScalingDef(units="RPM", expression="x", to_raw="x", format="0"),
                static_values=None,
                logparam="P8",
            ),
            y_axis=AxisDef(
                kind="rom",
                name="Coolant Temp",
                address=0x20,
                storage_type="uint16",
                endian="big",
                length=3,
                scaling=ScalingDef(units="degF", expression="x", to_raw="x", format="0.0"),
                static_values=None,
                logparam="P2",
            ),
        )
        rom_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="TEST01",
                internal_id_address=0,
                internal_id_string="TEST01",
                ecu_id="4B12784007",
            ),
            checksum_layout=None,
            tables=(tbl,),
        )
        session = RomSession(rom_def, bytes(rom_bytes), source_path=Path("test.bin"))

        with tempfile.TemporaryDirectory() as td:
            settings_path = Path(td) / "settings.json"
            ctrl = DashboardController(settings_path=settings_path)
            try:
                # Load RomRaider logger.xml into controller -> P*/E*/S* appear in ChannelCatalog.
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn, ecu_id="4B12784007")
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))
                self.assertIsNotNone(ctrl.catalog.get("ssm:P2"))
                self.assertIsNotNone(ctrl.catalog.get("ssm:E2"))
                self.assertIsNotNone(ctrl.catalog.get("ssm:S10"))
                self.assertEqual(ctrl.catalog.resolve_key("P8"), "ssm:P8")
                self.assertEqual(ctrl.catalog.resolve_key("E2"), "ssm:E2")

                # Attach RomLiveTracker to controller: logparam P8 / P2 bind directly!
                tracker = RomLiveTracker(session)
                tracker.attach_controller(ctrl)
                tracker.watch_table("ign_table")
                binding = tracker.binding_for("ign_table")
                self.assertEqual(binding.x_channel, "P8")
                self.assertEqual(binding.y_channel, "P2")

                # Ingest Metric protocol samples: P8 = 2000 RPM (col 1), P2 = 50.0 degC (= 122 degF -> row 1!), P9 = 100 km/h.
                from tools.can_dashboard.protocols import ProtocolSample

                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=1.0,
                        values={"ssm:P8": 2000.0, "ssm:P2": 50.0, "ssm:P9": 100.0},
                        logparam_values={"P8": 2000.0, "P2": 50.0, "P9": 100.0},
                    ),
                    now=1.0,
                )
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=1.1,
                        values={"ssm:P8": 2000.0, "ssm:P2": 100.0, "ssm:P9": 160.9344},
                        logparam_values={"P8": 2000.0, "P2": 100.0, "P9": 160.9344},
                    ),
                    now=1.1,
                )

                # Verify RomLiveTracker converted 100 degC -> 212 degF and landed squarely on (row=2, col=1)!
                st = tracker.state_for("ign_table")
                self.assertEqual(st.active_c, 1)
                self.assertEqual(st.active_r, 2)
                self.assertAlmostEqual(st.y_val or 0.0, 212.0, places=1)

                # Metric mode readouts & plot series.
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degC")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "km/h")
                self.assertAlmostEqual(ctrl.metric_value("ssm:P2"), 100.0, places=2)
                self.assertAlmostEqual(ctrl.metric_value("ssm:P9"), 160.9344, places=2)
                win_m = ctrl.series_window(("ssm:P2", "ssm:P9"), window_seconds=10.0)
                self.assertAlmostEqual(win_m.series["ssm:P2"][-1] or 0.0, 100.0, places=2)

                # Switch globally to Imperial: catalog units, metric_value, series_window, sparkline_windows, range_stats all flip!
                ctrl.set_unit_system("imperial")
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degF")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "mph")
                self.assertEqual(ctrl.catalog.unit_for("coolant"), "degF")
                self.assertEqual(ctrl.catalog.unit_for("vehicle_speed_kmh"), "mph")
                self.assertAlmostEqual(ctrl.metric_value("ssm:P2"), 212.0, places=2)
                self.assertAlmostEqual(ctrl.metric_value("ssm:P9"), 100.0, places=2)

                win_i = ctrl.series_window(("ssm:P2", "ssm:P9"), window_seconds=10.0)
                self.assertAlmostEqual(win_i.series["ssm:P2"][0] or 0.0, 122.0, places=1)
                self.assertAlmostEqual(win_i.series["ssm:P2"][-1] or 0.0, 212.0, places=1)
                self.assertAlmostEqual(win_i.series["ssm:P9"][-1] or 0.0, 100.0, places=1)
                sparks_i = ctrl.sparkline_windows(("ssm:P2",), window_seconds=10.0)
                self.assertAlmostEqual(sparks_i["ssm:P2"].values[-1] or 0.0, 212.0, places=1)
                stats_i = ctrl.range_stats(("ssm:P2",), window_seconds=10.0)
                self.assertAlmostEqual(stats_i["ssm:P2"].minimum or 0.0, 122.0, places=1)
                self.assertAlmostEqual(stats_i["ssm:P2"].maximum or 0.0, 212.0, places=1)

                # Per-channel override: keep ssm:P2 in degC while global remains Imperial!
                ctrl.set_channel_unit("ssm:P2", "degC")
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degC")
                self.assertAlmostEqual(ctrl.metric_value("ssm:P2"), 100.0, places=2)
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "mph")
                self.assertAlmostEqual(ctrl.metric_value("ssm:P9"), 100.0, places=2)

                # Verify RomLiveTracker still tracks identically after unit_system switches.
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=1.2,
                        values={"ssm:P8": 4000.0, "ssm:P2": 0.0},
                        logparam_values={"P8": 4000.0, "P2": 0.0},
                    ),
                    now=1.2,
                )
                self.assertEqual(st.active_c, 2)
                self.assertEqual(st.active_r, 0)
                self.assertAlmostEqual(st.y_val or 0.0, 32.0, places=1)

                # Settings persistence round-trip preserves unit_system and channel_units.
                ctrl.wait_background(2.0)
                loaded = dashboard_settings.load(settings_path)
                self.assertEqual(loaded.unit_system, "imperial")
                self.assertEqual(loaded.channel_units.get("ssm:P2"), "degC")
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
