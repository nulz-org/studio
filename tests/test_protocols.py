"""Deterministic simulator and loopback tests for Step 0B-2 protocols and units.

Covers:
- SAE J1979 OBD-II (Mode 01 discovery & batched polling, Mode 03/07/04 DTC, Mode 09 VIN/CALID/CVN)
- ISO 14229-1 UDS (0x10/0x3E/0x22/0x2C DDDI/0x23/0x19/0x14, NRC 0x78 Response Pending)
- RomRaider logger_*.xml parser (P*/E*/S*/DTCs/multi-unit conversions + XXE defense)
- Subaru SSM2 over CAN (ISO-TP) and K-Line (4800 baud with echo stripping)
- Metric/Imperial global & per-channel unit switching across ChannelCatalog, metric_value,
  series_window, sparkline_windows, range_stats, and RomLiveTracker logparam/unit alignment
"""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from nulz import settings as dashboard_settings
from nulz.controller import DashboardController
from nulz.protocols import (
    Obd2Session,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    UdsDidSpec,
    UdsProtocol,
    default_protocol_registry,
)
from nulz.rom.defs import (
    AxisDef,
    RomDefinition,
    RomIdDef,
    ScalingDef,
    TableDef,
)
from nulz.rom.engine import RomSession
from nulz.rom.tracker import RomLiveTracker
from nulz.transport.base import (
    TransportConfig,
)
from nulz.transport.serial_kline import SerialKlineTransport
from tests._protocols_helpers import (
    SAMPLE_LOGGER_XML,
    _FakeKlineSsmSerial,
    _IsoTpLoopbackEcuConnection,
)

__all__ = ["SAMPLE_LOGGER_XML", "_FakeKlineSsmSerial", "_IsoTpLoopbackEcuConnection"]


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

        def ecu_handler(req: bytes) -> bytes | list[bytes]:
            mode = req[0]
            result: bytes | list[bytes] = b"\x7f" + bytes([mode, 0x11])
            if mode == 0x01:
                pids = list(req[1:])
                if len(pids) > 1 and reject_multi[0]:
                    result = b"\x7f\x01\x13"
                else:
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
                        result = [b"\x7f\x01\x78", bytes(resp)]
                    else:
                        result = bytes(resp)
            elif mode == 0x03:
                # 2 confirmed DTCs: P0300 (0x0300) and U1000 (0xD000) + trailing 0x0000
                result = b"\x43\x02\x03\x00\xd0\x00\x00\x00"
            elif mode == 0x07:
                # 1 pending DTC: P0171 (0x0171)
                result = b"\x47\x01\x01\x71"
            elif mode == 0x04:
                cleared[0] = True
                result = b"\x44"
            elif mode == 0x09 and len(req) >= 2:
                mode09_replies = {
                    0x02: b"\x49\x02\x01" + b"JN1CV61E08M123456",
                    0x04: b"\x49\x04\x01" + b"CAL01A".ljust(16, b"\x00"),
                    0x06: b"\x49\x06\x01\x12\x34\xab\xcd",
                }
                result = mode09_replies.get(req[1], result)
            return result

        conn = _IsoTpLoopbackEcuConnection(ecu_handler)
        reg = default_protocol_registry()
        session = reg.create_session("obd2", conn)
        assert isinstance(session, Obd2Session)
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
            self.assertEqual(
                [(d.code, d.status) for d in dtcs],
                [
                    ("P0300", "confirmed"),
                    ("U1000", "confirmed"),
                    ("P0171", "pending"),
                ],
            )
            self.assertTrue(session.clear_dtcs())
            self.assertTrue(cleared[0])

            # Mode 09 multi-frame ISO-TP VIN, CALID, CVN.
            info = session.read_ecu_info()
            self.assertEqual(info.vin, "JN1CV61E08M123456")
            self.assertEqual(info.cal_id, "CAL01A")
            self.assertEqual(info.cvn, "1234ABCD")


class UdsProtocolTests(unittest.TestCase):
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

        def ecu_handler(req: bytes) -> bytes | list[bytes]:
            sid = req[0]
            result: bytes | list[bytes] = bytes([0x7F, sid, 0x11])
            if sid == 0x10:
                result = bytes([0x50, req[1], 0x00, 0x32, 0x01, 0xF4])
            elif sid == 0x3E:
                tester_presents[0] += 1
                result = bytes([0x7E, req[1] & 0x7F])
            elif sid == 0x2C:
                sub = req[1]
                dddi = struct.unpack(">H", req[2:4])[0]
                if sub == 0x03:
                    dddi_map.pop(dddi, None)
                    result = bytes([0x6C, 0x03]) + req[2:4]
                elif sub == 0x01:
                    src_dids: list[int] = []
                    pos = 4
                    while pos + 4 <= len(req):
                        src_dids.append(struct.unpack(">H", req[pos : pos + 2])[0])
                        pos += 4
                    dddi_map[dddi] = src_dids
                    result = bytes([0x6C, 0x01]) + req[2:4]
                else:
                    result = b"\x7f\x2c\x12"
            elif sid == 0x22:
                if nrc78_once[0]:
                    nrc78_once[0] = False
                    result = [
                        b"\x7f\x22\x78",
                        b"\x62" + req[1:3] + did_store[struct.unpack(">H", req[1:3])[0]],
                    ]
                else:
                    resp = bytearray([0x62])
                    pos = 1
                    missing = False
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
                            missing = True
                            break
                    result = b"\x7f\x22\x31" if missing else bytes(resp)
            elif sid == 0x23:
                alfid = req[1]
                addr_len = alfid & 0x0F
                size_len = (alfid >> 4) & 0x0F
                addr = int.from_bytes(req[2 : 2 + addr_len], "big")
                size = int.from_bytes(req[2 + addr_len : 2 + addr_len + size_len], "big")
                result = b"\x63" + mem_store[addr][:size]
            elif sid == 0x19 and req[1] == 0x02:
                # 0x59 0x02 <avail_mask> <3B DTC + status>...
                # P0300-00 (confirmed 0x08), P0171-12 (pending 0x04)
                result = b"\x59\x02\xff\x03\x00\x00\x08\x01\x71\x12\x04"
            elif sid == 0x14:
                dtc_cleared[0] = True
                result = b"\x54"
            return result

        now_t = [10.0]
        conn = _IsoTpLoopbackEcuConnection(ecu_handler)
        dids = (
            UdsDidSpec("rpm", "RPM", "Engine", "RPM", 0, did=0x1001, length=2, scale=1.0),
            UdsDidSpec(
                "ect", "Coolant", "Temps", "degC", 1, did=0x1002, length=1, scale=1.0, offset=-40.0
            ),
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
            # Second poll reuses DDDI without redefining 0x2C and triggers TesterPresent.
            now_t[0] += 1.5
            before_tx = len(conn.tx_payloads)
            s2 = session.poll_once()
            self.assertEqual(tester_presents[0], 1)
            new_sids = [p[0] for p in conn.tx_payloads[before_tx:]]
            self.assertEqual(new_sids, [0x3E, 0x22])
            self.assertAlmostEqual(s2.values["uds:rpm"], 2400.0, places=2)

            # ReadMemoryByAddress (0x23).
            self.assertEqual(session.read_memory_by_address(0xFFFF1000, 4), b"\xaa\xbb\xcc\xdd")

            # UDS DTC read (0x19 0x02) & clear (0x14).
            dtcs = session.read_dtcs()
            self.assertEqual(
                [(d.code, d.status) for d in dtcs],
                [
                    ("P0300", "confirmed"),
                    ("P0171-12", "pending"),
                ],
            )
            self.assertTrue(session.clear_dtcs())
            self.assertTrue(dtc_cleared[0])


class SsmAndLoggerXmlTests(unittest.TestCase):
    def _make_ssm_ecu_handler(self, ram_map: dict[int, int]):
        # ECU ID 4B12784007, cap byte 0 = 0b1111_0000 (P2/P8/P9/S10 supported, P99 unsupported).
        init_payload = b"\xff\x12\x34\x56" + bytes.fromhex("4B12784007") + bytes([0xF0])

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
            0x000008: 128,  # ECT = 88.0 degC
            0x00000E: 0x3E,  # RPM = 0x3E80 / 4 = 4000 RPM
            0x00000F: 0x80,
            0x000010: 120,  # VSS = 120.0 km/h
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
        with kline_prov.open(
            TransportConfig(provider_id="serial-kline", interface="ssm", channel="COM4")
        ) as kconn:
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
                self.assertEqual(ssm_k.read_block(0x00000E, 2), b"\x3e\x80")
                dtcs = ssm_k.read_dtcs()
                self.assertEqual(
                    [(d.code, d.status) for d in dtcs],
                    [
                        ("P0011", "confirmed"),
                        ("P0300", "pending"),
                    ],
                )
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

                # Ingest Metric samples: P8=2000 RPM (col 1), P2=50 degC (122 degF -> row 1).
                from nulz.protocols import ProtocolSample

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

                # RomLiveTracker converts 100 degC -> 212 degF and lands on (row=2, col=1).
                st = tracker.state_for("ign_table")
                self.assertEqual(st.active_c, 1)
                self.assertEqual(st.active_r, 2)
                self.assertAlmostEqual(st.y_val or 0.0, 212.0, places=1)

                # Metric mode readouts & plot series.
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degC")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "km/h")
                p2_metric = ctrl.metric_value("ssm:P2")
                p9_metric = ctrl.metric_value("ssm:P9")
                assert isinstance(p2_metric, float) and isinstance(p9_metric, float)
                self.assertAlmostEqual(p2_metric, 100.0, places=2)
                self.assertAlmostEqual(p9_metric, 160.9344, places=2)
                win_m = ctrl.series_window(("ssm:P2", "ssm:P9"), window_seconds=10.0)
                self.assertAlmostEqual(win_m.series["ssm:P2"][-1] or 0.0, 100.0, places=2)

                # Switch globally to Imperial: catalog, metrics, series, sparklines, and stats flip.
                ctrl.set_unit_system("imperial")
                assert ctrl.catalog is not None
                self.assertEqual(ctrl.catalog.unit_for("ssm:P2"), "degF")
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "mph")
                self.assertEqual(ctrl.catalog.unit_for("coolant_temp_c"), "degF")
                self.assertEqual(ctrl.catalog.unit_for("vehicle_speed_kmh"), "mph")
                p2_imp = ctrl.metric_value("ssm:P2")
                p9_imp = ctrl.metric_value("ssm:P9")
                assert isinstance(p2_imp, float) and isinstance(p9_imp, float)
                self.assertAlmostEqual(p2_imp, 212.0, places=2)
                self.assertAlmostEqual(p9_imp, 100.0, places=2)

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
                p2_override = ctrl.metric_value("ssm:P2")
                p9_override = ctrl.metric_value("ssm:P9")
                assert isinstance(p2_override, float) and isinstance(p9_override, float)
                self.assertAlmostEqual(p2_override, 100.0, places=2)
                self.assertEqual(ctrl.catalog.unit_for("ssm:P9"), "mph")
                self.assertAlmostEqual(p9_override, 100.0, places=2)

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
