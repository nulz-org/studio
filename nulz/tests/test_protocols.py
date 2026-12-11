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
    OBD2_MODE01_PIDS,
    NegativeResponseError,
    NissanNcsProtocol,
    Obd2Protocol,
    ProtocolError,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    SsmSession,
    UdsDidSpec,
    UdsProtocol,
    decode_logger_raw_bytes,
    decode_ssm_kline_packet,
    default_protocol_registry,
    encode_ssm_kline_packet,
    parse_logger_xml_bytes,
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
    TransportError,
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
        <parameter id="P2" name="Coolant Temperature" desc="Engine coolant temp" ecubyteindex="8" ecubit="7">
          <address length="1">0x000008</address>
          <conversions>
            <conversion units="degC" expr="x-40" format="0.0" />
            <conversion units="degF" expr="32+9*(x-40)/5" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P8" name="Engine Speed" desc="Engine RPM" ecubyteindex="8" ecubit="6">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="RPM" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P9" name="Vehicle Speed" desc="Vehicle speed" ecubyteindex="8" ecubit="5">
          <address length="1">0x000010</address>
          <conversions>
            <conversion units="km/h" expr="x" format="0.0" />
            <conversion units="mph" expr="x*0.621371" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P99" name="Unsupported Param" desc="Not supported by ECU" ecubyteindex="8" ecubit="0">
          <address length="1">0x000099</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
      </parameters>
      <switches>
        <switch id="S10" name="AT Vehicle ID" desc="Auto transmission" byte="0x000061" bit="7" ecubyteindex="8" ecubit="4" />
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


class ProtocolAndUnitsHardeningTests(unittest.TestCase):
    def test_nissan_ncs_standard_dids_and_can_kwp_wire_format(self) -> None:
        from tools.can_dashboard.protocols import (
            NISSAN_NCS_SESSION_DEFAULT,
            NISSAN_NCS_STANDARD_DIDS,
        )

        by_key = {d.key: d for d in NISSAN_NCS_STANDARD_DIDS}
        self.assertEqual(by_key["battery_voltage"].did, 0x1103)
        self.assertEqual(by_key["iat"].did, 0x1106)
        self.assertEqual(by_key["ignition_timing"].did, 0x110A)
        self.assertEqual((by_key["stft_b2"].did, by_key["stft_b2"].logparam), (0x1124, "P5"))
        self.assertEqual((by_key["ltft_b1"].did, by_key["ltft_b1"].logparam), (0x1125, "P4"))
        self.assertAlmostEqual(by_key["exhaust_vtc_duty_b1"].decode(struct.pack(">H", 1024)), 100.0, places=2)
        self.assertAlmostEqual(by_key["exhaust_vtc_duty_b2"].decode(struct.pack(">H", 512)), 50.0, places=2)

        seen_reqs: list[bytes] = []

        def ncs_can_ecu(req: bytes):
            seen_reqs.append(bytes(req))
            sid = req[0]
            if sid == 0x10:
                return bytes([0x50, req[1]])
            if sid == 0x3E:
                # JK08A CAN accepts only KWP2000 0x01 / 0x02, rejecting ISO 14229 0x00 / 0x80.
                if req[1] not in (0x01, 0x02):
                    return b"\x7F\x3E\x12"
                return bytes([0x7E, req[1]]) if req[1] == 0x01 else None
            if sid == 0x14:
                # JK08A CAN requires 2-byte KWP2000 0xFF00.
                if req[1:] != b"\xFF\x00":
                    return b"\x7F\x14\x12"
                return b"\x54"
            if sid == 0x23:
                # JK08A CAN 0x23 takes 6 bytes (4B addr + 2B size, no ALFID).
                if len(req) != 7:
                    return b"\x7F\x23\x13"
                return b"\x63\xDE\xAD\xBE\xEF"
            return bytes([0x7F, sid, 0x11])

        now_t = [100.0]
        conn = _IsoTpLoopbackEcuConnection(ncs_can_ecu)
        sess = NissanNcsProtocol().create_session(conn, tester_present_interval_s=1.0)
        sess._clock = lambda: now_t[0]
        with sess:
            # Default NCS session 0x81 does not transmit TesterPresent.
            self.assertFalse(sess.maybe_send_tester_present())
            sess.start_diagnostic_session(0xC0)
            now_t[0] += 1.5
            self.assertTrue(sess.maybe_send_tester_present())
            self.assertEqual(seen_reqs[-1], b"\x3E\x01")
            sess.tester_present(suppress_response=True)
            self.assertEqual(seen_reqs[-1], b"\x3E\x02")
            # Return to default session 0x81 disables keep-alive.
            sess.start_diagnostic_session(NISSAN_NCS_SESSION_DEFAULT)
            now_t[0] += 5.0
            self.assertFalse(sess.maybe_send_tester_present())
            # 2-byte KWP clear_dtcs and 6-byte CAN read_memory_by_address.
            self.assertTrue(sess.clear_dtcs())
            self.assertEqual(seen_reqs[-1], b"\x14\xFF\x00")
            self.assertEqual(sess.read_memory_by_address(0xFFFF1000, 4), b"\xDE\xAD\xBE\xEF")
            self.assertEqual(seen_reqs[-1], b"\x23\xFF\xFF\x10\x00\x00\x04")
            # Bounds validation rejects out-of-range control / addresses / empty DDDI.
            with self.assertRaises(ProtocolError):
                sess.nissan_work_support(0x01, 0x00, 0x155)
            with self.assertRaises(ProtocolError):
                sess.read_memory_by_address(-1, 4)
            with self.assertRaises(ProtocolError):
                sess.define_dddi_by_identifiers([])

        # listen_only blocks even nissan_work_support(0x00) and IsoTpRequestClient.send_only.
        lo_conn = _IsoTpLoopbackEcuConnection(ncs_can_ecu, listen_only=True)
        lo_sess = NissanNcsProtocol().create_session(lo_conn)
        with lo_sess:
            with self.assertRaises(ProtocolError):
                lo_sess.nissan_work_support(0x00)
            with self.assertRaises(ProtocolError):
                lo_sess.tester_present(suppress_response=True)

    def test_obd2_dtc_edge_cases_partial_multi_pid_and_timeout_preservation(self) -> None:
        from tools.can_dashboard.protocols import parse_obd2_dtc_response

        # Legacy even-length responses without count byte must decode P00xx and P01xx cleanly.
        self.assertEqual(
            [d.code for d in parse_obd2_dtc_response(b"\x43\x00\x11\x00\x00\x00\x00", 0x43, "confirmed")],
            ["P0011"],
        )
        self.assertEqual(
            [d.code for d in parse_obd2_dtc_response(b"\x43\x01\x71\x00\x00\x00\x00", 0x43, "confirmed")],
            ["P0171"],
        )
        # Truncated CAN response (declares 3 DTCs, sends 2) must not shift count into fake DTCs.
        self.assertEqual(
            [d.code for d in parse_obd2_dtc_response(b"\x43\x03\x03\x00\x01\x71", 0x43, "confirmed")],
            ["P0300", "P0171"],
        )

        # Single-PID ECU that only echoes the first PID in a multi-PID request + silent Mode 07.
        def partial_ecu(req: bytes):
            if req[0] == 0x01:
                pid = req[1]
                vals = {0x05: bytes([125]), 0x0C: struct.pack(">H", 8000), 0x0D: bytes([60])}
                return bytes([0x41, pid]) + vals[pid]
            if req[0] == 0x03:
                return b"\x43\x01\x03\x00"
            if req[0] == 0x07:
                return None  # Timeout on optional Mode 07
            return b"\x7F" + bytes([req[0], 0x11])

        conn = _IsoTpLoopbackEcuConnection(partial_ecu)
        sess = Obd2Protocol().create_session(conn)
        with sess:
            sess.select_parameters(["obd:ect", "obd:rpm", "obd:vss"])
            sample = sess.poll_once()
            self.assertFalse(sess.multi_pid)
            self.assertAlmostEqual(sample.values["obd:ect"], 85.0, places=2)
            self.assertAlmostEqual(sample.values["obd:rpm"], 2000.0, places=2)
            self.assertAlmostEqual(sample.values["obd:vss"], 60.0, places=2)
            # Mode 07 timeout must preserve already-read Mode 03 DTCs.
            dtcs = sess.read_dtcs(timeout_s=0.05, include_pending=True)
            self.assertEqual([(d.code, d.status) for d in dtcs], [("P0300", "confirmed")])

        # listen_only fails immediately without swallowing errors or disabling multi_pid.
        lo_conn = _IsoTpLoopbackEcuConnection(partial_ecu, listen_only=True)
        lo_sess = Obd2Protocol().create_session(lo_conn)
        with lo_sess:
            lo_sess.select_parameters(["obd:ect", "obd:rpm"])
            with self.assertRaises(ProtocolError):
                lo_sess.poll_once()
            self.assertTrue(lo_sess.multi_pid)

    def test_uds_state_machine_reset_dddi_reconfig_and_owned_connection_close(self) -> None:
        dddi_enabled = [False]
        dddi_defined = [False]
        did_vals = {0x1001: b"\x00\x64", 0x1002: b"\x5A"}

        def ecu(req: bytes):
            sid = req[0]
            if sid == 0x10:
                if req[1] == 0x03:
                    dddi_enabled[0] = True
                dddi_defined[0] = False
                return bytes([0x50, req[1]])
            if sid == 0x2C:
                if not dddi_enabled[0]:
                    return b"\x7F\x2C\x7F"
                if req[1] == 0x03:
                    dddi_defined[0] = False
                    return b"\x6C\x03" + req[2:4]
                if req[1] == 0x01:
                    dddi_defined[0] = True
                    return b"\x6C\x01" + req[2:4]
            if sid == 0x22:
                did = struct.unpack(">H", req[1:3])[0]
                if did == 0xF200:
                    if not dddi_defined[0]:
                        return b"\x7F\x22\x31"
                    return b"\x62\xF2\x00" + did_vals[0x1001] + did_vals[0x1002]
                out = bytearray([0x62])
                for pos in range(1, len(req), 2):
                    d = struct.unpack(">H", req[pos : pos + 2])[0]
                    out.extend(struct.pack(">H", d) + did_vals[d])
                return bytes(out)
            return bytes([0x7F, sid, 0x11])

        conn = _IsoTpLoopbackEcuConnection(ecu)
        conn.close()  # Unopened -> session owns it and must close it on exit.
        specs = (
            UdsDidSpec("a", "A", "G", "", 0, did=0x1001, length=2),
            UdsDidSpec("b", "B", "G", "", 0, did=0x1002, length=1),
        )
        sess = UdsProtocol().create_session(conn, dids=specs, fast_poll_mode="dddi")
        with sess:
            self.assertTrue(conn.is_open)
            sess.select_parameters(["uds:a", "uds:b"])
            # Explicit fast_poll_mode="dddi" must fail repeatedly (never silently fall back).
            with self.assertRaises(NegativeResponseError):
                sess.poll_once()
            with self.assertRaises(NegativeResponseError):
                sess.poll_once()
            # Switching to extended session unlocks 0x2C and clears stale flags.
            sess.start_diagnostic_session(0x03)
            s1 = sess.poll_once()
            self.assertEqual((s1.values["uds:a"], s1.values["uds:b"]), (100.0, 90.0))
            # Simulate ECU reset clearing volatile DDDI: session auto-reconfigures once.
            dddi_defined[0] = False
            s2 = sess.poll_once()
            self.assertEqual((s2.values["uds:a"], s2.values["uds:b"]), (100.0, 90.0))
        self.assertFalse(conn.is_open)

    def test_ssm_kline_hardening_and_logger_xml_edge_cases(self) -> None:
        from tools.can_dashboard.protocols import decode_logger_raw_bytes, parse_logger_xml_bytes

        # decode_ssm_kline_packet rejects plen == 0 and trailing garbage.
        with self.assertRaises(ProtocolError):
            decode_ssm_kline_packet(b"\x80\xF0\x10\x00\x80\x99")
        valid_pkt = encode_ssm_kline_packet(b"\xFF\x01", dst=0xF0, src=0x10)
        with self.assertRaises(ProtocolError):
            decode_ssm_kline_packet(valid_pkt + b"\x00")

        # SerialKlineTransport preserves listen_only=True and blocks clear_dtcs().
        kline_ser = _FakeKlineSsmSerial(lambda _p: b"\xF8\x40")
        kline_prov = SerialKlineTransport(serial_factory=lambda *_a, **_kw: kline_ser)
        with kline_prov.open(
            TransportConfig(provider_id="serial-kline", interface="ssm", channel="COM4", listen_only=True)
        ) as lo_kconn:
            self.assertTrue(lo_kconn.config.listen_only)
            lo_ssm = SsmProtocol().create_session(lo_kconn)
            with lo_ssm:
                with self.assertRaises(ProtocolError):
                    lo_ssm.clear_dtcs()

        # K-Line read_block(256) chunks cleanly without overflowing 1-byte plen.
        mem = {i: (i & 0xFF) for i in range(300)}

        def block_handler(req: bytes) -> bytes:
            if req[0] == 0xA0:
                addr = int.from_bytes(req[2:5], "big")
                ln = req[5] + 1
                return bytes([0xE0]) + bytes(mem.get(addr + i, 0) for i in range(ln))
            if req[0] == 0xA8:
                out = bytearray([0xE8])
                for pos in range(2, len(req), 3):
                    a = int.from_bytes(req[pos : pos + 3], "big")
                    out.append(mem.get(a, 0))
                return bytes(out)
            return b"\xFF\x12\x34\x56\x4B\x12\x78\x40\x07\x80"

        kline_ser2 = _FakeKlineSsmSerial(block_handler)
        kline_prov2 = SerialKlineTransport(serial_factory=lambda *_a, **_kw: kline_ser2)
        with kline_prov2.open(
            TransportConfig(provider_id="serial-kline", interface="ssm", channel="COM4")
        ) as kconn:
            ssm = SsmProtocol().create_session(kconn)
            with ssm:
                blk = ssm.read_block(0, 256)
                self.assertEqual(len(blk), 256)
                self.assertEqual(blk[0], 0)
                self.assertEqual(blk[255], 255)

        # logger.xml hardening: protocol mismatch rejected, negative addr rejected, target & per-ecu length respected,
        # ZeroDivisionError does not crash poll_once().
        with self.assertRaises(ValueError):
            parse_logger_xml_bytes(b'<logger><protocols><protocol id="DS2"/></protocols></logger>', protocol_id="SSM")
        with self.assertRaises(ValueError):
            parse_logger_xml_bytes(
                b'<logger><protocols><protocol id="SSM"><parameters><parameter id="P1" name="Bad"><address>-0x10</address></parameter></parameters></protocol></protocols></logger>',
                protocol_id="SSM",
            )
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\x3F", storage_type="float")

        edge_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <logger><protocols><protocol id="SSM">
          <parameters>
            <parameter id="P1" name="DivZero" target="1">
              <address length="0x01">0x000000</address>
              <conversions><conversion units="raw" expr="100/x" format="0.0" /></conversions>
            </parameter>
            <parameter id="P2" name="Good" target="1">
              <address length=" ">0x000001</address>
              <conversions><conversion units="raw" expr="x+10" format="0.0" /></conversions>
            </parameter>
            <parameter id="P3" name="TcuOnly" target="2">
              <address length="1">0x000002</address>
              <conversions><conversion units="raw" expr="x" format="0" /></conversions>
            </parameter>
            <parameter id="P200" name="ComputedNoAddr" target="1">
              <depends><ref parameter="P2"/></depends>
              <conversions><conversion units="raw" expr="x" format="0" /></conversions>
            </parameter>
          </parameters>
          <ecuparams>
            <ecuparam id="E10" name="IAM" target="1">
              <ecu id="4B12784007"><address length="2">0x000005</address></ecu>
              <ecu id="1B04400605"><address length="1">0x000008</address></ecu>
              <conversions><conversion units="raw" expr="x" format="0" /></conversions>
            </ecuparam>
          </ecuparams>
        </protocol></protocols></logger>"""
        edge_def = parse_logger_xml_bytes(edge_xml, protocol_id="SSM")
        mem[0] = 0      # triggers ZeroDivisionError in P1
        mem[1] = 5      # P2 = 15.0
        mem[5] = 0x01   # E10 = 0x0102 = 258 (must use uint16 for 4B12784007, not uint8 from 1B04400605)
        mem[6] = 0x02
        can_conn = _IsoTpLoopbackEcuConnection(block_handler)
        ssm_edge = SsmProtocol().create_session(can_conn, logger_def=edge_def, transport_mode="can")
        with ssm_edge:
            params = ssm_edge.discover_parameters()
            pkeys = {p.key for p in params}
            self.assertIn("ssm:P1", pkeys)
            self.assertIn("ssm:P2", pkeys)
            self.assertIn("ssm:E10", pkeys)
            self.assertNotIn("ssm:P3", pkeys)    # TCU-only excluded on ECU session
            self.assertNotIn("ssm:P200", pkeys)  # computed <depends> without address excluded
            sample = ssm_edge.poll_once()
            self.assertNotIn("ssm:P1", sample.values)
            self.assertAlmostEqual(sample.values["ssm:P2"], 15.0, places=2)
            self.assertAlmostEqual(sample.values["ssm:E10"], 258.0, places=2)

    def test_units_gauge_vs_absolute_and_compound_units_preserved(self) -> None:
        # Gauge vs absolute pressure includes sea-level atmospheric offset (101.325 kPa / ~14.696 psi).
        self.assertAlmostEqual(dashboard_units.convert_value(0.0, "psig", "kPa abs"), 101.325, places=3)
        self.assertAlmostEqual(dashboard_units.convert_value(101.325, "kPa(abs)", "psi relative sea level"), 0.0, places=3)
        self.assertAlmostEqual(dashboard_units.convert_value(0.0, "psig", "psia"), 14.6959, places=3)
        self.assertAlmostEqual(dashboard_units.convert_value(15.0, "psig", "kPa"), 204.746, places=2)

        # Compound / differential units must NOT be corrupted by first_word fallback.
        disp_rate, conv_rate = dashboard_units.resolve_display_unit("degC / s", unit_system="imperial")
        self.assertEqual(disp_rate, "degC / s")
        self.assertIsNone(conv_rate)
        disp_ms, conv_ms = dashboard_units.resolve_display_unit("m / s", unit_system="imperial")
        self.assertEqual(disp_ms, "m / s")
        self.assertIsNone(conv_ms)
        self.assertEqual(dashboard_units.display_unit_label("AFR error"), "AFR error")

    def test_controller_logger_xml_preservation_store_settings_and_protocol_mlg(self) -> None:
        from tools.logs import mlvlg
        from tools.can_dashboard.protocols import ProtocolSample

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json")
            try:
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn, ecu_id="4B12784007")
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))

                # Attach and detach a session: load_logger_xml channels must remain intact and data_epoch must bump.
                conn = _IsoTpLoopbackEcuConnection(lambda _r: b"\x41\x05\x7D")
                sess = Obd2Protocol().create_session(conn)
                sid = ctrl.attach_protocol_session(sess, start_thread=False)
                self.assertIsNotNone(ctrl.base_catalog().get("obd:ect"))
                epoch_before = ctrl.data_epoch
                ctrl.detach_protocol_session(sid)
                self.assertGreater(ctrl.data_epoch, epoch_before)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))

                # store_settings(unit_system=...) bumps data_epoch and clears hero_history.
                ctrl.hero_history["coolant"] = deque([90.0])
                ep2 = ctrl.data_epoch
                ctrl.store_settings(unit_system="imperial")
                self.assertGreater(ctrl.data_epoch, ep2)
                self.assertEqual(len(ctrl.hero_history), 0)
                self.assertEqual(ctrl.catalog.unit_for("coolant"), "degF")

                # Protocol-only MLG recording must actually write rows instead of 0 rows.
                out_mlg = Path(td) / "proto_only.mlg"
                ctrl.set_unit_system("metric")
                self.assertTrue(ctrl.start_recording(out_mlg))
                t0 = ctrl.clock.monotonic() + 0.05
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="ssm",
                        timestamp=t0,
                        values={"ssm:P8": 2500.0, "ssm:P2": 88.0},
                        logparam_values={"P8": 2500.0, "P2": 88.0},
                    ),
                    now=t0,
                )
                ctrl.stop_recording()
                ctrl.drain_until_idle(2.0)
                summary = mlvlg.validate_mlg(out_mlg)
                self.assertGreaterEqual(summary.data_records, 1)
            finally:
                ctrl.close(timeout=2.0)

    def test_round2_worker_exit_notice_and_connected_source_mlg(self) -> None:
        from tools.can_dashboard.protocols import ProtocolSample

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json")
            try:
                def failing_ecu(_req: bytes):
                    raise TransportError("adapter unplugged")

                conn = _IsoTpLoopbackEcuConnection(failing_ecu)
                sess = Obd2Protocol().create_session(conn)
                sid = ctrl.attach_protocol_session(sess, start_thread=True, poll_interval_s=0.01)
                collected_notices = []
                deadline = time.monotonic() + 2.0
                while sid in ctrl.active_protocol_sessions() and time.monotonic() < deadline:
                    collected_notices.extend(ctrl.pump_step().notices)
                    time.sleep(0.01)
                collected_notices.extend(ctrl.pump_step().notices)
                self.assertNotIn(sid, ctrl.active_protocol_sessions())
                proto_notices = [n for n in collected_notices if n.kind == "protocol"]
                self.assertTrue(proto_notices)
                self.assertEqual(proto_notices[-1].severity, "warning")
                self.assertIn("adapter unplugged", proto_notices[-1].detail)

                # When live CAN source is connected, ingest_protocol_sample must NOT emit
                # extra out-of-band MLG rows via record_snapshot(None, ts).
                ctrl.source_state = "connected"
                calls: list[tuple[object, float]] = []
                ctrl.recorder = object()  # type: ignore[assignment]
                orig_record_snapshot = ctrl.record_snapshot
                ctrl.record_snapshot = lambda item, now: calls.append((item, now))  # type: ignore[method-assign]
                try:
                    t0 = ctrl.clock.monotonic()
                    ctrl.ingest_protocol_sample(
                        ProtocolSample(
                            protocol_id="obd2",
                            timestamp=t0,
                            values={"obd:ect": 91.0},
                        ),
                        now=t0,
                    )
                    self.assertEqual(calls, [])
                finally:
                    ctrl.record_snapshot = orig_record_snapshot  # type: ignore[method-assign]
                    ctrl.recorder = None
                    ctrl.source_state = "stopped"
            finally:
                ctrl.close(timeout=2.0)

    def test_round2_nissan_ncs_kwp2000_dtc_and_read_ecu_info_guards(self) -> None:
        # 1) Nissan CAN KWP2000 uses SID 0x17 FF 00 -> 57 <count> (<hi> <lo> <status>)*
        seen_reqs: list[bytes] = []

        def kwp_ecu(req: bytes):
            seen_reqs.append(bytes(req))
            if req == b"\x17\xFF\x00":
                # 2 DTCs: P0300 (0x0300, status 0xC0 confirmed) and P0171 (0x0171, status 0x80 pending)
                return b"\x57\x02\x03\x00\xC0\x01\x71\x80"
            return bytes([0x7F, req[0], 0x11])

        conn = _IsoTpLoopbackEcuConnection(kwp_ecu)
        ncs = NissanNcsProtocol().create_session(conn)
        with ncs:
            dtcs = ncs.read_dtcs()
            self.assertEqual(seen_reqs, [b"\x17\xFF\x00"])
            self.assertEqual([(d.code, d.status) for d in dtcs], [
                ("P0300", "confirmed"),
                ("P0171", "pending"),
            ])

        # 2) If a newer Nissan ECU rejects 0x17 with NRC 0x11, fall back to UDS 0x19 0x02.
        uds_only_reqs: list[bytes] = []

        def uds_fallback_ecu(req: bytes):
            uds_only_reqs.append(bytes(req))
            if req[0] == 0x17:
                return b"\x7F\x17\x11"
            if req[:2] == b"\x19\x02":
                return b"\x59\x02\xFF\x03\x00\x00\x08"
            return bytes([0x7F, req[0], 0x11])

        conn_fb = _IsoTpLoopbackEcuConnection(uds_fallback_ecu)
        ncs_fb = NissanNcsProtocol().create_session(conn_fb)
        with ncs_fb:
            dtcs_fb = ncs_fb.read_dtcs()
            self.assertEqual([r[0] for r in uds_only_reqs], [0x17, 0x19])
            self.assertEqual([(d.code, d.status) for d in dtcs_fb], [("P0300", "confirmed")])

        # 3) read_ecu_info() must raise ProtocolError in listen-only mode or on closed transport.
        ro_conn = _IsoTpLoopbackEcuConnection(lambda _r: b"\x49\x02\x01", listen_only=True)
        ro_conn.open()
        with self.assertRaises(ProtocolError):
            Obd2Protocol().create_session(ro_conn).read_ecu_info()
        with self.assertRaises(ProtocolError):
            NissanNcsProtocol().create_session(ro_conn).read_ecu_info()
        ro_conn.close()

        closed_conn = _IsoTpLoopbackEcuConnection(lambda _r: b"\x49\x02\x01")
        closed_conn.close()
        with self.assertRaises(ProtocolError):
            Obd2Protocol().create_session(closed_conn).read_ecu_info()
        with self.assertRaises(ProtocolError):
            UdsProtocol().create_session(closed_conn).read_ecu_info()

    def test_round2_obd2_multi_pid_unsupported_pid_and_gauge_fuel_pressure(self) -> None:
        # Verify SAE J1979 gauge pressure units on PIDs 0x0A and 0x23.
        self.assertEqual(OBD2_MODE01_PIDS[0x0A].unit, "kPa(g)")
        self.assertEqual(OBD2_MODE01_PIDS[0x23].unit, "kPa(g)")
        self.assertAlmostEqual(
            dashboard_units.convert_value(300.0, OBD2_MODE01_PIDS[0x0A].unit, "psig"),
            300.0 / 6.894757293,
            places=3,
        )

        # Single-bank ECU supports multi-PID, omits unsupported Bank 2 trims 0x08/0x09 (NRC 0x12).
        def single_bank_ecu(req: bytes):
            if req[0] != 0x01:
                return bytes([0x7F, req[0], 0x11])
            pids = list(req[1:])
            out = bytearray([0x41])
            for p in pids:
                if p == 0x04:
                    out.extend([0x04, 128])
                elif p == 0x05:
                    out.extend([0x05, 130])
                elif p == 0x06:
                    out.extend([0x06, 128])
                elif p == 0x07:
                    out.extend([0x07, 128])
            if len(out) == 1:
                return b"\x7F\x01\x12"
            return bytes(out)

        conn = _IsoTpLoopbackEcuConnection(single_bank_ecu)
        sess = Obd2Protocol().create_session(conn)
        with sess:
            # Default selection picks first 6 PIDs including 0x08/0x09.
            s1 = sess.poll_once()
            self.assertTrue(sess.multi_pid)
            self.assertAlmostEqual(s1.values["obd:ect"], 90.0, places=2)
            # Second poll must NOT crash with NegativeResponseError.
            s2 = sess.poll_once()
            self.assertTrue(sess.multi_pid)
            self.assertAlmostEqual(s2.values["obd:ect"], 90.0, places=2)

            # Single-PID mode with mixed supported + unsupported PIDs also succeeds cleanly.
            sess.multi_pid = False
            sess.select_parameters(["obd:ect", "obd:stft_b2"])
            s3 = sess.poll_once()
            self.assertAlmostEqual(s3.values["obd:ect"], 90.0, places=2)
            self.assertNotIn("obd:stft_b2", s3.values)

    def test_round2_isotp_client_reinstalls_hw_fc_filter_after_reopen(self) -> None:
        from tools.can_dashboard.protocols.base import IsoTpRequestClient

        class _HwFcConn(TransportConnection):
            def __init__(self) -> None:
                super().__init__(
                    TransportConfig(
                        provider_id="j2534",
                        interface="iso15765",
                        channel="mock.dll",
                        protocol="iso15765",
                    )
                )
                self.installed: set[tuple[int, int, bool]] = set()
                self.install_calls = 0

            def open(self) -> None:
                self._open = True
                self.installed = {(0x7E0, 0x7E8, False)}

            def close(self) -> None:
                self._open = False
                self.installed.clear()

            def ensure_isotp_flow_control_filter(
                self, tx_id: int, rx_id: int, *, is_extended_id: bool = False
            ) -> None:
                key = (int(tx_id), int(rx_id), bool(is_extended_id))
                if key not in self.installed:
                    self.installed.add(key)
                    self.install_calls += 1

            def send_isotp(self, tx_id: int, payload: bytes, *, is_extended_id: bool = False) -> None:
                return None

        conn = _HwFcConn()
        client = IsoTpRequestClient(conn, tx_id=0x7E1, rx_id=0x7E9, use_hardware_isotp=True)
        conn.open()
        client.send_only(b"\x3E\x00")
        self.assertIn((0x7E1, 0x7E9, False), conn.installed)
        self.assertEqual(conn.install_calls, 1)

        conn.close()
        conn.open()
        self.assertNotIn((0x7E1, 0x7E9, False), conn.installed)
        client.send_only(b"\x3E\x00")
        self.assertIn((0x7E1, 0x7E9, False), conn.installed)
        self.assertEqual(conn.install_calls, 2)

    def test_round2_ssm_kline_deadline_bounds_close_bit_conv_and_nan(self) -> None:
        # 1) K-Line deadline starts AFTER write_bytes() finishes (slow 4800 baud TX).
        now_t = [100.0]

        class _SlowTxKline(TransportConnection):
            def __init__(self) -> None:
                super().__init__(TransportConfig(provider_id="serial-kline", interface="ssm", channel="/dev/null"))
                self._rx = bytearray()

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def flush(self) -> None:
                self._rx.clear()

            def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
                # Simulate 0.40s wire TX + echo (> 0.35s timeout_s).
                now_t[0] += 0.40
                _, _, payload = decode_ssm_kline_packet(data)
                if payload == b"\xBF":
                    init_payload = b"\xFF" + bytes([0xA2, 0x10, 0x11]) + bytes.fromhex("4B12784007") + b"\xFF"
                    self._rx.extend(encode_ssm_kline_packet(init_payload, dst=0xF0, src=0x10))
                return len(data)

            def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
                out = bytes(self._rx[:size])
                del self._rx[:size]
                return out

        kconn = _SlowTxKline()
        ssm = SsmSession(kconn, transport_mode="kline", clock=lambda: now_t[0])
        with ssm:
            info = ssm.ecu_init(timeout_s=0.35)
            self.assertEqual(info.ecu_id, "4B12784007")
            # Out-of-range SSM2 addresses and values must raise ProtocolError instead of bitmasking.
            with self.assertRaises(ProtocolError):
                ssm.read_addresses([-1])
            with self.assertRaises(ProtocolError):
                ssm.read_addresses([0x1000000])
            with self.assertRaises(ProtocolError):
                ssm.read_block(0xFFFFF0, 32)
            with self.assertRaises(ProtocolError):
                ssm.write_address(0xFF000060, 0x40)
            with self.assertRaises(ProtocolError):
                ssm.write_address(0x000060, 0x140)
        # close() clears cached init_info.
        self.assertIsNone(ssm.init_info)
        self.assertEqual(ssm.ecu_id, "")

        # 2) Duplicate ID (computed before address-backed), bit conversion, and NaN filtering.
        dup_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger>
  <protocols>
    <protocol id="SSM">
      <parameters>
        <parameter id="P50" name="Dup Computed" target="1">
          <depends><ref parameter="P51"/></depends>
          <conversions>
            <conversion units="X" expr="x*999" format="0.0"/>
          </conversions>
        </parameter>
        <parameter id="P50" name="Dup Real" target="1">
          <address>0x000010</address>
          <conversions>
            <conversion units="X" expr="x*2" format="0.0"/>
          </conversions>
        </parameter>
        <parameter id="P51" name="Bit Inverted" target="1">
          <address bit="2">0x000011</address>
          <conversions>
            <conversion units="flag" expr="1-x" format="0"/>
          </conversions>
        </parameter>
        <parameter id="P52" name="Float NaN" target="1">
          <address length="4">0x000020</address>
          <conversions>
            <conversion units="V" expr="x" format="0.00" storagetype="float"/>
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""
        dup_def = parse_logger_xml_bytes(dup_xml)
        mem = {
            0x000010: 10,
            0x000011: 0x04,  # bit 2 = 1 -> inverted (1 - 1) = 0.0
            0x000020: 0x7F,  # IEEE-754 quiet NaN
            0x000021: 0xC0,
            0x000022: 0x00,
            0x000023: 0x00,
        }

        def mem_handler(req: bytes):
            if req[0] == 0xA8:
                addrs = [int.from_bytes(req[i : i + 3], "big") for i in range(2, len(req), 3)]
                return b"\xE8" + bytes(mem.get(a, 0) for a in addrs)
            return b"\x7F"

        can_conn = _IsoTpLoopbackEcuConnection(mem_handler)
        ssm_dup = SsmProtocol().create_session(can_conn, logger_def=dup_def, transport_mode="can")
        with ssm_dup:
            sample = ssm_dup.poll_once()
            self.assertAlmostEqual(sample.values["ssm:P50"], 20.0, places=2)
            self.assertAlmostEqual(sample.values["ssm:P51"], 0.0, places=2)
            self.assertNotIn("ssm:P52", sample.values)

    def test_round2_logger_xml_int24_dtc_code_serial_kline_and_catalog(self) -> None:
        from tools.can_dashboard.channels import ChannelCatalog, ChannelSpec
        from tools.can_dashboard.protocols.logger_xml import LoggerDtcDef
        from tools.can_dashboard.transport.serial_kline import SerialKlineConnection

        # 1) int24/uint24 XML parsing + decode_logger_raw_bytes bounds & validation.
        xml24 = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger>
  <protocols>
    <protocol id="SSM">
      <parameters>
        <parameter id="P90" name="Signed 24" target="1">
          <address>0x000030</address>
          <conversions>
            <conversion units="cnt" expr="x" format="0" storagetype="int24"/>
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""
        defn24 = parse_logger_xml_bytes(xml24)
        pp90 = defn24.parameters_for_ecu()[0]
        self.assertEqual(pp90.storage_type, "int24")
        self.assertEqual(pp90.length, 3)
        self.assertEqual(decode_logger_raw_bytes(b"\xFF\xFF\xFE\x99", storage_type="int24"), -2.0)
        self.assertEqual(decode_logger_raw_bytes(b"\x01\x02\x03\x99", storage_type="uint24"), 66051.0)
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\xFF\xFE", storage_type="int24")
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\x01", storage_type="intA8")

        # 2) LoggerDtcDef.dtc_code strict J2012 hex check + lowercase support.
        self.assertEqual(LoggerDtcDef(id="D10", name="Power Steering Switch").dtc_code, "D10")
        self.assertEqual(LoggerDtcDef(id="D11", name="Boost Control Solenoid").dtc_code, "D11")
        self.assertEqual(LoggerDtcDef(id="D12", name="p0300 Random Misfire").dtc_code, "P0300")

        # 3) SerialKlineConnection wraps OSError -> TransportError, rejects short write, sleeps on empty read.
        sleeps: list[float] = []

        class _FlakySerial:
            def __init__(self) -> None:
                self.timeout = 0.2
                self.baudrate = 4800
                self.fail_flush = False
                self.short_write = False

            def reset_input_buffer(self) -> None:
                if self.fail_flush:
                    raise OSError("usb unplugged")

            def reset_output_buffer(self) -> None:
                return None

            def write(self, data: bytes) -> int:
                return 1 if self.short_write else len(data)

            def flush(self) -> None:
                return None

            def read(self, _n: int) -> bytes:
                return b""

            def close(self) -> None:
                return None

        flaky = _FlakySerial()
        sconn = SerialKlineConnection(
            TransportConfig(provider_id="serial-kline", interface="ssm", channel="COM9"),
            serial_factory=lambda _p, _b, _t: flaky,
            sleep=lambda dt: sleeps.append(dt),
        )
        sconn.open()
        flaky.fail_flush = True
        with self.assertRaises(TransportError):
            sconn.flush()
        flaky.fail_flush = False
        flaky.short_write = True
        with self.assertRaises(TransportError):
            sconn.write_bytes(b"\x80\x10\xF0\x01\xBF\x40", strip_echo=False)
        self.assertEqual(sconn.read_bytes(4, timeout_s=0.015), b"")
        self.assertTrue(sleeps)
        sconn.close()

        # 4) units lb/hr preferred digits + case-insensitive logparam override + config_labels in with_watch_session.
        disp_inj, conv_inj = dashboard_units.resolve_display_unit("cc/min", unit_system="imperial")
        self.assertEqual(disp_inj, "lb/hr")
        self.assertIsNotNone(conv_inj)
        assert conv_inj is not None
        self.assertEqual(conv_inj.digits, 2)

        cat = ChannelCatalog(
            (
                ChannelSpec(
                    key="ssm:P2",
                    label="Coolant",
                    group="Temps",
                    unit="degC",
                    base_unit="degC",
                    digits=1,
                    numeric=True,
                    logparam="P2",
                ),
            ),
            config_labels={0: "Map 1"},
        )
        cat_w = cat.with_watch_session(None)
        self.assertEqual(cat_w._config_labels, {0: "Map 1"})
        cat_u = cat.with_unit_preferences("metric", {"p2": "degF"})
        self.assertEqual(cat_u.unit_for("ssm:P2"), "degF")

    def test_round3_j2534_read_msgs_fatal_error_with_num_zero(self) -> None:
        from tools.can_dashboard.tests.test_transport import _MockJ2534Dll
        from tools.can_dashboard.transport.j2534 import (
            J2534Connection,
            J2534Error,
            J2534_ERR_DEVICE_NOT_CONNECTED,
        )

        class _FailingReadDll(_MockJ2534Dll):
            def PassThruReadMsgs(self, ch_id, msgs_ptr, num_ptr, timeout_ms):
                num_ptr._obj.value = 0
                return J2534_ERR_DEVICE_NOT_CONNECTED

        for proto, call_fn in (
            ("can", lambda c: c.recv_frame(timeout_s=0.05)),
            ("iso15765", lambda c: c.recv_isotp(0x7E8, timeout_s=0.05)),
            ("iso9141", lambda c: c.read_bytes(4, timeout_s=0.05)),
        ):
            dll = _FailingReadDll()
            conn = J2534Connection(
                TransportConfig(
                    provider_id="j2534",
                    interface=proto,
                    channel="mock.dll",
                    protocol=proto,
                ),
                dll_loader=lambda _p, _d=dll: _d,
            )
            conn.open()
            try:
                with self.assertRaises(J2534Error):
                    call_fn(conn)
            finally:
                conn.close()

    def test_round3_read_ecu_info_timeout_fallback_and_transport_error(self) -> None:
        # 1) OBD-II: silent timeout on 0x09 0x02 (VIN) must still query 0x09 0x04 (CALID).
        def no_vin_ecu(req: bytes):
            if req == b"\x09\x02":
                return None
            if req == b"\x09\x04":
                return b"\x49\x04\x01" + b"23710JK08A      "
            return b"\x7F\x09\x12"

        conn1 = _IsoTpLoopbackEcuConnection(no_vin_ecu)
        obd1 = Obd2Protocol().create_session(conn1)
        with obd1:
            info1 = obd1.read_ecu_info(timeout_s=0.02)
            self.assertEqual(info1.vin, "")
            self.assertEqual(info1.cal_id, "23710JK08A")

        # 2) OBD-II: TransportError after a successful reply must propagate, not return partial info.
        def drop_after_vin(req: bytes):
            if req == b"\x09\x02":
                return b"\x49\x02\x01" + b"JN1CV61E08M123456"
            raise TransportError("adapter disconnected")

        conn2 = _IsoTpLoopbackEcuConnection(drop_after_vin)
        obd2 = Obd2Protocol().create_session(conn2)
        with obd2:
            with self.assertRaises(ProtocolError):
                obd2.read_ecu_info(timeout_s=0.02)

        # 3) Nissan NCS: silent timeout on 0x21 0x10 must still query 0x22 0xF190 (VIN).
        def uds_only_nissan(req: bytes):
            if req == b"\x21\x10":
                return None
            if req == b"\x22\xF1\x90":
                return b"\x62\xF1\x90" + b"JN1CV61E08M654321"
            return bytes([0x7F, req[0], 0x31])

        conn3 = _IsoTpLoopbackEcuConnection(uds_only_nissan)
        ncs3 = NissanNcsProtocol().create_session(conn3)
        with ncs3:
            info3 = ncs3.read_ecu_info(timeout_s=0.02)
            self.assertEqual(info3.vin, "JN1CV61E08M654321")

        # 4) Nissan NCS: TransportError after 0x21 0x10 must propagate.
        def ncs_drop_after_id(req: bytes):
            if req == b"\x21\x10":
                return b"\x61\x10" + b"23710-JK08A"
            raise TransportError("bus failure")

        conn4 = _IsoTpLoopbackEcuConnection(ncs_drop_after_id)
        ncs4 = NissanNcsProtocol().create_session(conn4)
        with ncs4:
            with self.assertRaises(ProtocolError):
                ncs4.read_ecu_info(timeout_s=0.02)

    def test_round3_obd2_poll_silent_fallback_and_unsupported_chunk(self) -> None:
        # 1) Partial batch where single-PID probe for unsupported PID silently times out.
        def silent_missing_ecu(req: bytes):
            if req == b"\x01\x05\x08":
                return b"\x41\x05\x82"
            if req == b"\x01\x08":
                return None
            return bytes([0x7F, req[0], 0x12])

        conn1 = _IsoTpLoopbackEcuConnection(silent_missing_ecu)
        sess1 = Obd2Protocol().create_session(conn1)
        with sess1:
            sess1.select_parameters(["obd:ect", "obd:stft_b2"])
            s1 = sess1.poll_once(timeout_s=0.02)
            self.assertTrue(sess1.multi_pid)
            self.assertAlmostEqual(s1.values["obd:ect"], 90.0, places=2)

        # 2) Chunk made entirely of unsupported PIDs returning NRC 0x12 preserves multi_pid=True.
        def unsupported_tail_ecu(req: bytes):
            if req[0] != 0x01:
                return bytes([0x7F, req[0], 0x11])
            pids = list(req[1:])
            out = bytearray([0x41])
            for p in pids:
                if p in (0x04, 0x05, 0x06, 0x07, 0x0B, 0x0C):
                    if p == 0x0C:
                        out.extend([0x0C, 0x1F, 0x40])
                    else:
                        out.extend([p, 128])
            if len(out) == 1:
                return b"\x7F\x01\x12"
            return bytes(out)

        conn2 = _IsoTpLoopbackEcuConnection(unsupported_tail_ecu)
        sess2 = Obd2Protocol().create_session(conn2)
        with sess2:
            sess2.select_parameters([
                "obd:calc_load",
                "obd:ect",
                "obd:stft_b1",
                "obd:ltft_b1",
                "obd:map",
                "obd:rpm",
                "obd:stft_b2",
                "obd:ltft_b2",
            ])
            s2 = sess2.poll_once(timeout_s=0.02)
            self.assertTrue(sess2.multi_pid)
            self.assertAlmostEqual(s2.values["obd:rpm"], 2000.0, places=1)
            self.assertNotIn("obd:stft_b2", s2.values)

    def test_round3_logger_xml_uint64_and_kline_break_release_error(self) -> None:
        from tools.can_dashboard.transport.serial_kline import SerialKlineConnection

        # 1) 8-byte uint64 (default from length="8") and explicit int64 decode cleanly.
        xml64 = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger>
  <protocols>
    <protocol id="SSM">
      <parameters>
        <parameter id="P95" name="Wide Counter" target="1">
          <address length="8">0x000100</address>
          <conversions>
            <conversion units="cnt" expr="x" format="0"/>
          </conversions>
        </parameter>
        <parameter id="P96" name="Signed 64" target="1">
          <address length="8">0x000108</address>
          <conversions>
            <conversion units="cnt" expr="x" format="0" storagetype="int64"/>
          </conversions>
        </parameter>
      </parameters>
    </protocol>
  </protocols>
</logger>
"""
        defn64 = parse_logger_xml_bytes(xml64)
        params64 = {p.param_id: p for p in defn64.parameters_for_ecu()}
        self.assertEqual(params64["P95"].storage_type, "uint64")
        self.assertEqual(params64["P96"].storage_type, "int64")
        self.assertEqual(
            decode_logger_raw_bytes(b"\x00\x00\x00\x00\x00\x00\x01\x02", storage_type="uint64"),
            258.0,
        )
        self.assertEqual(
            decode_logger_raw_bytes(b"\xFF\xFF\xFF\xFF\xFF\xFF\xFF\xFE", storage_type="int64"),
            -2.0,
        )
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\x01\x02\x03\x04", storage_type="uint64")

        # 2) SerialKlineConnection fast_init & five_baud_init raise TransportError if break release fails.
        class _FailBreakReleaseSerial:
            def __init__(self) -> None:
                self.timeout = 0.2
                self.baudrate = 10400
                self._brk = False

            @property
            def break_condition(self) -> bool:
                return self._brk

            @break_condition.setter
            def break_condition(self, value: bool) -> None:
                if not value and self._brk:
                    raise OSError("TIOCCBRK failed")
                self._brk = bool(value)

            def reset_input_buffer(self) -> None:
                return None

            def reset_output_buffer(self) -> None:
                return None

            def close(self) -> None:
                return None

        sconn = SerialKlineConnection(
            TransportConfig(provider_id="serial-kline", interface="kwp2000", channel="COM9"),
            serial_factory=lambda _p, _b, _t: _FailBreakReleaseSerial(),
            sleep=lambda _dt: None,
        )
        sconn.open()
        try:
            with self.assertRaises(TransportError):
                sconn.fast_init()
            with self.assertRaises(TransportError):
                sconn.five_baud_init(0x33)
        finally:
            sconn.close()

    def test_round3_correlate_logparam_fallback_with_logger_xml_and_obd2(self) -> None:
        import json
        from tools.can_dashboard.mcp.bridge import HeadlessWorkbenchBridge
        from tools.can_dashboard.mcp.grants import AuthStore
        from tools.can_dashboard.mcp.server import DashboardMcpServer
        from tools.can_dashboard.protocols import ProtocolSample

        u8_rpm = ScalingDef(units="RPM", expression="x*100", to_raw="x/100", format="0")
        u8_raw = ScalingDef(units="deg", expression="x", to_raw="x", format="0")
        tbl = TableDef(
            id="t_lp_2d",
            type="2D",
            name="Logparam 2D",
            category="Fuel",
            description="Logparam 2D test table",
            address=0x10,
            storage_type="uint8",
            endian="big",
            size_x=3,
            size_y=1,
            scaling=u8_raw,
            x_axis=AxisDef(
                kind="rom",
                name="RPM",
                address=0x00,
                storage_type="uint8",
                endian="big",
                length=3,
                scaling=u8_rpm,
                static_values=None,
                logparam="P8",
            ),
        )
        rom_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="LP2D",
                internal_id_address=0,
                internal_id_string="LP2D",
                ecu_id="4B12784007",
            ),
            checksum_layout=None,
            tables=(tbl,),
        )
        raw = bytearray(64)
        raw[0:3] = bytes([10, 20, 30])  # 1000, 2000, 3000 RPM
        raw[0x10:0x13] = bytes([15, 20, 25])
        session = RomSession(rom_def, bytes(raw), source_path=Path("lp2d.bin"))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ctrl = DashboardController(settings_path=td_path / "settings.json")
            try:
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn, ecu_id="4B12784007")
                # logger.xml registers P8 -> ssm:P8, P2 -> ssm:P2; now ingest OBD-II samples
                # which populate logparam_values "P8"/"P2" (and obd:rpm/obd:ect, NOT ssm:P8/ssm:P2).
                t0 = ctrl.clock.monotonic()
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="obd2",
                        timestamp=t0,
                        values={"obd:rpm": 3000.0, "obd:ect": 92.0},
                        logparam_values={"P8": 3000.0, "P2": 92.0},
                    ),
                    now=t0,
                )
                bridge = HeadlessWorkbenchBridge(
                    ctrl,
                    rom_session=session,
                    artifacts_dir=td_path / "artifacts",
                )
                server = DashboardMcpServer(
                    bridge,
                    auth=AuthStore(config_dir=td_path / "cfg"),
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
                            "name": "correlate_replay_with_rom_table",
                            "arguments": {
                                "table_id": "t_lp_2d",
                                "target_channels": ["P2"],
                                "where": {"channel": "P8", "op": ">=", "value": 2500.0},
                            },
                        },
                    }
                )
                assert resp is not None
                result = resp["result"]
                self.assertFalse(result.get("isError"), result)
                payload = json.loads(result["content"][0]["text"])
                self.assertEqual(payload["samples_matched"], 1)
                self.assertEqual(payload["hits"][0][2], 1)
                self.assertAlmostEqual(payload["channels"]["P2"]["mean"][0][2], 92.0, places=2)
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
