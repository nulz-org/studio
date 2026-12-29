"""Hardening tests for OBD-II, UDS, SSM, logger XML, and unit conversion paths."""

from __future__ import annotations

import struct
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from typing import Any, cast

from nulz import units as dashboard_units
from nulz.controller import DashboardController, PumpBudget
from nulz.protocols import (
    OBD2_MODE01_PIDS,
    NegativeResponseError,
    Obd2Protocol,
    ProtocolError,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    SsmSession,
    UdsDidSpec,
    UdsProtocol,
    decode_logger_raw_bytes,
    decode_ssm_kline_packet,
    encode_ssm_kline_packet,
    parse_logger_xml_bytes,
)
from nulz.rom.defs import (
    AxisDef,
    RomDefinition,
    RomIdDef,
    ScalingDef,
    TableDef,
)
from nulz.rom.engine import RomSession
from nulz.transport.base import (
    TransportConfig,
    TransportConnection,
    TransportError,
)
from nulz.transport.serial_kline import SerialKlineTransport
from tests._protocols_helpers import (
    SAMPLE_LOGGER_XML,
    _FakeKlineSsmSerial,
    _IsoTpLoopbackEcuConnection,
)


class ProtocolAndUnitsHardeningTests(unittest.TestCase):
    def test_uds_iso14229_session_keepalive_bounds_and_listen_only_guards(self) -> None:
        from nulz.protocols import UDS_SESSION_DEFAULT, UDS_SESSION_EXTENDED

        seen_reqs: list[bytes] = []

        def iso_uds_ecu(req: bytes):
            seen_reqs.append(bytes(req))
            sid = req[0]
            if sid == 0x10:
                return bytes([0x50, req[1], 0x00, 0x32, 0x01, 0xF4])
            if sid == 0x3E:
                return bytes([0x7E, req[1] & 0x7F]) if req[1] == 0x00 else None
            if sid == 0x14:
                return b"\x54" if req[1:] == b"\xff\xff\xff" else b"\x7f\x14\x12"
            if sid == 0x23:
                return b"\x63\xde\xad\xbe\xef"
            return bytes([0x7F, sid, 0x11])

        now_t = [100.0]
        conn = _IsoTpLoopbackEcuConnection(iso_uds_ecu)
        sess = UdsProtocol().create_session(conn, tester_present_interval_s=1.0)
        sess._clock = lambda: now_t[0]
        with sess:
            # Default session 0x01 does not transmit TesterPresent.
            self.assertFalse(sess.maybe_send_tester_present())
            sess.start_diagnostic_session(UDS_SESSION_EXTENDED)
            now_t[0] += 1.5
            self.assertTrue(sess.maybe_send_tester_present())
            self.assertEqual(seen_reqs[-1], b"\x3e\x00")
            sess.tester_present(suppress_response=True)
            self.assertEqual(seen_reqs[-1], b"\x3e\x80")
            # Returning to default session 0x01 disables keep-alive.
            sess.start_diagnostic_session(UDS_SESSION_DEFAULT)
            now_t[0] += 5.0
            self.assertFalse(sess.maybe_send_tester_present())
            # Standard 3-byte ISO 14229 clear_dtcs and read_memory_by_address.
            self.assertTrue(sess.clear_dtcs())
            self.assertEqual(seen_reqs[-1], b"\x14\xff\xff\xff")
            self.assertEqual(sess.read_memory_by_address(0xFFFF1000, 4), b"\xde\xad\xbe\xef")
            # Bounds validation rejects negative addresses and empty DDDI definitions.
            with self.assertRaises(ProtocolError):
                sess.read_memory_by_address(-1, 4)
            with self.assertRaises(ProtocolError):
                sess.define_dddi_by_identifiers([])

        # listen_only blocks active UDS requests and TesterPresent.
        lo_conn = _IsoTpLoopbackEcuConnection(iso_uds_ecu, listen_only=True)
        lo_sess = UdsProtocol().create_session(lo_conn)
        with lo_sess:
            with self.assertRaises(ProtocolError):
                lo_sess.tester_present(suppress_response=True)
            with self.assertRaises(ProtocolError):
                lo_sess.read_ecu_info()

    def test_obd2_dtc_edge_cases_partial_multi_pid_and_timeout_preservation(self) -> None:
        from nulz.protocols import parse_obd2_dtc_response

        # Legacy even-length responses without count byte must decode P00xx and P01xx cleanly.
        self.assertEqual(
            [
                d.code
                for d in parse_obd2_dtc_response(b"\x43\x00\x11\x00\x00\x00\x00", 0x43, "confirmed")
            ],
            ["P0011"],
        )
        self.assertEqual(
            [
                d.code
                for d in parse_obd2_dtc_response(b"\x43\x01\x71\x00\x00\x00\x00", 0x43, "confirmed")
            ],
            ["P0171"],
        )
        # Truncated CAN response (declares 3 DTCs, sends 2) must not shift count into fake DTCs.
        self.assertEqual(
            [
                d.code
                for d in parse_obd2_dtc_response(b"\x43\x03\x03\x00\x01\x71", 0x43, "confirmed")
            ],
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
            return b"\x7f" + bytes([req[0], 0x11])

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
        did_vals = {0x1001: b"\x00\x64", 0x1002: b"\x5a"}

        def ecu(req: bytes) -> bytes:
            sid = req[0]
            result = bytes([0x7F, sid, 0x11])
            if sid == 0x10:
                if req[1] == 0x03:
                    dddi_enabled[0] = True
                dddi_defined[0] = False
                result = bytes([0x50, req[1]])
            elif sid == 0x2C:
                if not dddi_enabled[0]:
                    result = b"\x7f\x2c\x7f"
                elif req[1] == 0x03:
                    dddi_defined[0] = False
                    result = b"\x6c\x03" + req[2:4]
                elif req[1] == 0x01:
                    dddi_defined[0] = True
                    result = b"\x6c\x01" + req[2:4]
            elif sid == 0x22:
                did = struct.unpack(">H", req[1:3])[0]
                if did == 0xF200:
                    result = (
                        b"\x7f\x22\x31"
                        if not dddi_defined[0]
                        else b"\x62\xf2\x00" + did_vals[0x1001] + did_vals[0x1002]
                    )
                else:
                    out = bytearray([0x62])
                    for pos in range(1, len(req), 2):
                        d = struct.unpack(">H", req[pos : pos + 2])[0]
                        out.extend(struct.pack(">H", d) + did_vals[d])
                    result = bytes(out)
            return result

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
        from nulz.protocols import decode_logger_raw_bytes, parse_logger_xml_bytes

        # decode_ssm_kline_packet rejects plen == 0 and trailing garbage.
        with self.assertRaises(ProtocolError):
            decode_ssm_kline_packet(b"\x80\xf0\x10\x00\x80\x99")
        valid_pkt = encode_ssm_kline_packet(b"\xff\x01", dst=0xF0, src=0x10)
        with self.assertRaises(ProtocolError):
            decode_ssm_kline_packet(valid_pkt + b"\x00")

        # SerialKlineTransport preserves listen_only=True and blocks clear_dtcs().
        kline_ser = _FakeKlineSsmSerial(lambda _p: b"\xf8\x40")
        kline_prov = SerialKlineTransport(serial_factory=lambda *_a, **_kw: kline_ser)
        with kline_prov.open(
            TransportConfig(
                provider_id="serial-kline", interface="ssm", channel="COM4", listen_only=True
            )
        ) as lo_kconn:
            self.assertTrue(lo_kconn.config.listen_only)
            lo_ssm = SsmProtocol().create_session(lo_kconn)
            with lo_ssm, self.assertRaises(ProtocolError):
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
            if req[0] == 0xAA:
                return b"\xea\x12\x34\x56\x4b\x12\x78\x40\x07\x80"
            return b"\xff\x12\x34\x56\x4b\x12\x78\x40\x07\x80"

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

        # logger.xml hardening: protocol mismatch rejected, negative addr rejected, target &
        # per-ecu length respected, and ZeroDivisionError does not crash poll_once().
        with self.assertRaises(ValueError):
            parse_logger_xml_bytes(
                b'<logger><protocols><protocol id="DS2"/></protocols></logger>', protocol_id="SSM"
            )
        bad_addr_xml = (
            b'<logger><protocols><protocol id="SSM"><parameters>'
            b'<parameter id="P1" name="Bad"><address>-0x10</address></parameter>'
            b"</parameters></protocol></protocols></logger>"
        )
        with self.assertRaises(ValueError):
            parse_logger_xml_bytes(bad_addr_xml, protocol_id="SSM")
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\x3f", storage_type="float")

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
        mem[0] = 0  # triggers ZeroDivisionError in P1
        mem[1] = 5  # P2 = 15.0
        mem[5] = (
            0x01  # E10 = 0x0102 = 258 (must use uint16 for 4B12784007, not uint8 from 1B04400605)
        )
        mem[6] = 0x02
        can_conn = _IsoTpLoopbackEcuConnection(block_handler)
        ssm_edge = SsmProtocol().create_session(can_conn, logger_def=edge_def, transport_mode="can")
        with ssm_edge:
            params = ssm_edge.discover_parameters()
            pkeys = {p.key for p in params}
            self.assertIn("ssm:P1", pkeys)
            self.assertIn("ssm:P2", pkeys)
            self.assertIn("ssm:E10", pkeys)
            self.assertNotIn("ssm:P3", pkeys)  # TCU-only excluded on ECU session
            self.assertNotIn("ssm:P200", pkeys)  # computed <depends> without address excluded
            sample = ssm_edge.poll_once()
            self.assertNotIn("ssm:P1", sample.values)
            self.assertAlmostEqual(sample.values["ssm:P2"], 15.0, places=2)
            self.assertAlmostEqual(sample.values["ssm:E10"], 258.0, places=2)

    def test_units_gauge_vs_absolute_and_compound_units_preserved(self) -> None:
        # Gauge vs absolute pressure includes sea-level offset (101.325 kPa / ~14.696 psi).
        self.assertAlmostEqual(
            dashboard_units.convert_value(0.0, "psig", "kPa abs"), 101.325, places=3
        )
        self.assertAlmostEqual(
            dashboard_units.convert_value(101.325, "kPa(abs)", "psi relative sea level"),
            0.0,
            places=3,
        )
        self.assertAlmostEqual(
            dashboard_units.convert_value(0.0, "psig", "psia"), 14.6959, places=3
        )
        self.assertAlmostEqual(
            dashboard_units.convert_value(15.0, "psig", "kPa"), 204.746, places=2
        )

        # Compound / differential units must NOT be corrupted by first_word fallback.
        disp_rate, conv_rate = dashboard_units.resolve_display_unit(
            "degC / s", unit_system="imperial"
        )
        self.assertEqual(disp_rate, "degC / s")
        self.assertIsNone(conv_rate)
        disp_ms, conv_ms = dashboard_units.resolve_display_unit("m / s", unit_system="imperial")
        self.assertEqual(disp_ms, "m / s")
        self.assertIsNone(conv_ms)
        self.assertEqual(dashboard_units.display_unit_label("AFR error"), "AFR error")

    def test_controller_logger_xml_preservation_store_settings_and_protocol_mlg(self) -> None:
        from nulz.formats import mlvlg
        from nulz.protocols import ProtocolSample

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "settings.json")
            try:
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn, ecu_id="4B12784007")
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))

                # Attach and detach a session: load_logger_xml channels remain intact and
                # data_epoch bumps.
                conn = _IsoTpLoopbackEcuConnection(lambda _r: b"\x41\x05\x7d")
                sess = Obd2Protocol().create_session(conn)
                sid = ctrl.attach_protocol_session(sess, start_thread=False)
                self.assertIsNotNone(ctrl.base_catalog().get("obd:ect"))
                epoch_before = ctrl.data_epoch
                ctrl.detach_protocol_session(sid)
                self.assertGreater(ctrl.data_epoch, epoch_before)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("ssm:P8"))

                # store_settings(unit_system=...) bumps data_epoch and clears hero_history.
                ctrl.hero_history["coolant_temp_c"] = deque([90.0])
                ep2 = ctrl.data_epoch
                ctrl.store_settings(unit_system="imperial")
                self.assertGreater(ctrl.data_epoch, ep2)
                self.assertEqual(len(ctrl.hero_history), 0)
                self.assertEqual(ctrl.catalog.unit_for("coolant_temp_c"), "degF")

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
        from nulz.protocols import ProtocolSample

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
                    collected_notices.extend(ctrl.pump_step(PumpBudget(max_ns=0)).notices)
                    time.sleep(0.01)
                collected_notices.extend(ctrl.pump_step(PumpBudget(max_ns=0)).notices)
                self.assertNotIn(sid, ctrl.active_protocol_sessions())
                proto_notices = [n for n in collected_notices if n.kind == "protocol"]
                self.assertTrue(proto_notices)
                self.assertEqual(proto_notices[-1].severity, "warning")
                self.assertIn("adapter unplugged", proto_notices[-1].detail)

                # When live CAN source is connected, ingest_protocol_sample must NOT emit
                # extra out-of-band MLG rows via record_snapshot(None, ts).
                ctrl.source_state = "connected"
                calls: list[tuple[object, float]] = []
                ctrl.recorder = cast("Any", object())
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

    def test_round2_read_ecu_info_listen_only_and_closed_transport_guards(self) -> None:
        # read_ecu_info() must raise ProtocolError in listen-only mode or on closed transport.
        ro_conn = _IsoTpLoopbackEcuConnection(lambda _r: b"\x49\x02\x01", listen_only=True)
        ro_conn.open()
        with self.assertRaises(ProtocolError):
            Obd2Protocol().create_session(ro_conn).read_ecu_info()
        with self.assertRaises(ProtocolError):
            UdsProtocol().create_session(ro_conn).read_ecu_info()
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
                return b"\x7f\x01\x12"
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
        from nulz.protocols.base import IsoTpRequestClient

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

            def send_isotp(
                self,
                tx_id: int,
                payload: bytes,
                *,
                is_extended_id: bool = False,
                timeout_s: float = 1.0,
            ) -> None:
                del tx_id, payload, is_extended_id, timeout_s

        conn = _HwFcConn()
        client = IsoTpRequestClient(conn, tx_id=0x7E1, rx_id=0x7E9, use_hardware_isotp=True)
        conn.open()
        client.send_only(b"\x3e\x00")
        self.assertIn((0x7E1, 0x7E9, False), conn.installed)
        self.assertEqual(conn.install_calls, 1)

        conn.close()
        conn.open()
        self.assertNotIn((0x7E1, 0x7E9, False), conn.installed)
        client.send_only(b"\x3e\x00")
        self.assertIn((0x7E1, 0x7E9, False), conn.installed)
        self.assertEqual(conn.install_calls, 2)

    def test_round2_ssm_kline_deadline_bounds_close_bit_conv_and_nan(self) -> None:
        # 1) K-Line deadline starts AFTER write_bytes() finishes (slow 4800 baud TX).
        now_t = [100.0]

        class _SlowTxKline(TransportConnection):
            def __init__(self) -> None:
                super().__init__(
                    TransportConfig(
                        provider_id="serial-kline", interface="ssm", channel="/dev/null"
                    )
                )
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
                if payload == b"\xbf":
                    init_payload = (
                        b"\xff" + bytes([0xA2, 0x10, 0x11]) + bytes.fromhex("4B12784007") + b"\xff"
                    )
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
                return b"\xe8" + bytes(mem.get(a, 0) for a in addrs)
            return b"\x7f"

        can_conn = _IsoTpLoopbackEcuConnection(mem_handler)
        ssm_dup = SsmProtocol().create_session(can_conn, logger_def=dup_def, transport_mode="can")
        with ssm_dup:
            sample = ssm_dup.poll_once()
            self.assertAlmostEqual(sample.values["ssm:P50"], 20.0, places=2)
            self.assertAlmostEqual(sample.values["ssm:P51"], 0.0, places=2)
            self.assertNotIn("ssm:P52", sample.values)

    def test_round2_logger_xml_int24_dtc_code_serial_kline_and_catalog(self) -> None:
        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.protocols.logger_xml import LoggerDtcDef
        from nulz.transport.serial_kline import SerialKlineConnection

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
        self.assertEqual(decode_logger_raw_bytes(b"\xff\xff\xfe\x99", storage_type="int24"), -2.0)
        self.assertEqual(
            decode_logger_raw_bytes(b"\x01\x02\x03\x99", storage_type="uint24"), 66051.0
        )
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\xff\xfe", storage_type="int24")
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\x01", storage_type="intA8")

        # 2) LoggerDtcDef.dtc_code strict J2012 hex check + lowercase support.
        self.assertEqual(LoggerDtcDef(id="D10", name="Power Steering Switch").dtc_code, "D10")
        self.assertEqual(LoggerDtcDef(id="D11", name="Boost Control Solenoid").dtc_code, "D11")
        self.assertEqual(LoggerDtcDef(id="D12", name="p0300 Random Misfire").dtc_code, "P0300")

        # 3) SerialKlineConnection wraps OSError -> TransportError, rejects short write,
        # and sleeps on empty read.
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
            sleep=sleeps.append,
        )
        sconn.open()
        flaky.fail_flush = True
        with self.assertRaises(TransportError):
            sconn.flush()
        flaky.fail_flush = False
        flaky.short_write = True
        with self.assertRaises(TransportError):
            sconn.write_bytes(b"\x80\x10\xf0\x01\xbf\x40", strip_echo=False)
        self.assertEqual(sconn.read_bytes(4, timeout_s=0.015), b"")
        self.assertTrue(sleeps)
        sconn.close()

        # 4) units lb/hr preferred digits + case-insensitive logparam override +
        # config_labels in with_watch_session.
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
        cat_u = cat.with_unit_preferences("metric", {"p2": "degF"})
        self.assertEqual(cat_u.unit_for("ssm:P2"), "degF")
        self.assertEqual(cat_u._config_labels, {0: "Map 1"})

    def test_round3_j2534_read_msgs_fatal_error_with_num_zero(self) -> None:
        from nulz.transport.j2534 import (
            J2534_ERR_DEVICE_NOT_CONNECTED,
            J2534Connection,
            J2534Error,
        )
        from tests.test_transport import _MockJ2534Dll

        class _FailingReadDll(_MockJ2534Dll):
            def PassThruReadMsgs(self, _channel_id, msg_ptr, num_ptr, _timeout_ms):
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
                return b"\x49\x04\x01" + b"TESTCAL01A      "
            return b"\x7f\x09\x12"

        conn1 = _IsoTpLoopbackEcuConnection(no_vin_ecu)
        obd1 = Obd2Protocol().create_session(conn1)
        with obd1:
            info1 = obd1.read_ecu_info(timeout_s=0.02)
            self.assertEqual(info1.vin, "")
            self.assertEqual(info1.cal_id, "TESTCAL01A")

        # 2) OBD-II: TransportError after a reply must propagate, not return partial info.
        def drop_after_vin(req: bytes):
            if req == b"\x09\x02":
                return b"\x49\x02\x01" + b"JN1CV61E08M123456"
            raise TransportError("adapter disconnected")

        conn2 = _IsoTpLoopbackEcuConnection(drop_after_vin)
        obd2 = Obd2Protocol().create_session(conn2)
        with obd2, self.assertRaises(ProtocolError):
            obd2.read_ecu_info(timeout_s=0.02)

        # 3) UDS: silent timeout on 0xF190 (VIN) must still query 0xF187 (part number).
        def uds_partial_timeout(req: bytes):
            if req == b"\x22\xf1\x90":
                return None
            if req == b"\x22\xf1\x87":
                return b"\x62\xf1\x87" + b"ECU-1000A"
            return bytes([0x7F, req[0], 0x31])

        conn3 = _IsoTpLoopbackEcuConnection(uds_partial_timeout)
        uds3 = UdsProtocol().create_session(conn3)
        with uds3:
            info3 = uds3.read_ecu_info(timeout_s=0.02)
            self.assertEqual(info3.part_number, "ECU-1000A")

        # 4) UDS: TransportError after first DID must propagate.
        def uds_drop_after_vin(req: bytes):
            if req == b"\x22\xf1\x90":
                return b"\x62\xf1\x90" + b"JN1CV61E08M654321"
            raise TransportError("bus failure")

        conn4 = _IsoTpLoopbackEcuConnection(uds_drop_after_vin)
        uds4 = UdsProtocol().create_session(conn4)
        with uds4, self.assertRaises(ProtocolError):
            uds4.read_ecu_info(timeout_s=0.02)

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
                return b"\x7f\x01\x12"
            return bytes(out)

        conn2 = _IsoTpLoopbackEcuConnection(unsupported_tail_ecu)
        sess2 = Obd2Protocol().create_session(conn2)
        with sess2:
            sess2.select_parameters(
                [
                    "obd:calc_load",
                    "obd:ect",
                    "obd:stft_b1",
                    "obd:ltft_b1",
                    "obd:map",
                    "obd:rpm",
                    "obd:stft_b2",
                    "obd:ltft_b2",
                ]
            )
            s2 = sess2.poll_once(timeout_s=0.02)
            self.assertTrue(sess2.multi_pid)
            self.assertAlmostEqual(s2.values["obd:rpm"], 2000.0, places=1)
            self.assertNotIn("obd:stft_b2", s2.values)

    def test_round3_logger_xml_uint64_and_kline_break_release_error(self) -> None:
        from nulz.transport.serial_kline import SerialKlineConnection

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
            decode_logger_raw_bytes(b"\xff\xff\xff\xff\xff\xff\xff\xfe", storage_type="int64"),
            -2.0,
        )
        with self.assertRaises(ValueError):
            decode_logger_raw_bytes(b"\x01\x02\x03\x04", storage_type="uint64")

        # 2) SerialKlineConnection fast_init & five_baud_init raise TransportError if
        # break release fails.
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

        from nulz.mcp.bridge import HeadlessWorkbenchBridge
        from nulz.mcp.grants import AuthStore
        from nulz.mcp.server import DashboardMcpServer
        from nulz.protocols import ProtocolSample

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
                assert isinstance(resp, dict)
                result = cast("dict[str, Any]", resp["result"])
                self.assertFalse(result.get("isError"), result)
                payload = json.loads(result["content"][0]["text"])
                self.assertEqual(payload["samples_matched"], 1)
                self.assertEqual(payload["hits"][0][2], 1)
                self.assertAlmostEqual(payload["channels"]["P2"]["mean"][0][2], 92.0, places=2)
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
