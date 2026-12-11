"""Deterministic tests for Step 0B-3 logger tools parity.

Covers:
- CsvLogProvider (LogFormatProvider): native CSV recording (comma/semicolon/TSV,
  Metric/Imperial), seekable replay, loop excerpting, RomRaider Logger CSV import
  (header/unit normalization -> ChannelCatalog + RomLiveTracker map-overlay hits/averages),
  and MLG protocol/external column replay round-trip.
- DiagnosticsProvider & EcuToolsProvider: protocol-agnostic DTC read, J2012/logger.xml
  description lookup, OBD-II Mode 02 & UDS/KWP Freeze Frame, SSM2/UDS/OBD-II LTV grids,
  and strict operator confirmation enforcement before Clear DTC / ECU Reset.
- Road Dyno physics engine: repeatable HP/kW and torque curves from synthetic pulls
  in both VSS and RPM+gear modes, SAE J1349 atmospheric correction, and CSV replay pulls.
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import tempfile
import unittest

from tools.can_dashboard import csv_log
from tools.can_dashboard import excerpt
from tools.can_dashboard import replay
from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.diagnostics import (
    ConfirmationRequiredError,
    DiagnosticsProvider,
    DtcDescriptionCatalog,
    EcuToolsProvider,
    SsmLtvProfile,
)
from tools.can_dashboard.protocols import (
    NissanNcsProtocol,
    Obd2Protocol,
    ProtocolError,
    ProtocolSample,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    UdsProtocol,
)
from tools.can_dashboard.road_dyno import (
    GRAVITY_MPS2,
    VEHICLE_DYNO_PRESETS,
    WATTS_PER_HP,
    VehicleDynoProfile,
    compute_road_dyno_pull,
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
from tools.can_dashboard.tests.test_protocols import (
    SAMPLE_LOGGER_XML,
    _IsoTpLoopbackEcuConnection,
)


ROMRAIDER_PULL_CSV = """\
Time (msec),Engine Speed (RPM),Engine Coolant Temperature (F),Vehicle Speed (mph),Throttle Opening Angle (%),Mass Airflow (g/s),A/F Sensor #1 (AFR),Fine Learning Knock Correction (degrees),IAM (multiplier)
1000,2500,194.0,40.0,100.0,45.2,12.80,-1.40,1.00
1200,3000,194.0,48.0,100.0,62.5,12.60,-1.40,1.00
1400,3500,194.0,56.0,100.0,81.0,12.50,-0.70,1.00
1600,4000,195.8,64.0,100.0,104.2,12.40,0.00,1.00
1800,4500,195.8,72.0,100.0,126.8,12.30,0.00,1.00
2000,5000,197.6,80.0,100.0,148.0,12.20,0.00,1.00
2200,5500,197.6,88.0,100.0,165.0,12.10,0.00,1.00
2400,6000,197.6,96.0,100.0,179.0,12.00,0.00,1.00
"""


class CsvLogAndReplayParityTests(unittest.TestCase):
    def test_log_format_registry_and_romraider_csv_replay_excerpt_and_map_overlay(self) -> None:
        reg = csv_log.default_log_format_registry()
        prov = reg.for_path("romraider_pull.csv")
        self.assertIsInstance(prov, csv_log.CsvLogProvider)
        self.assertIn(".csv", reg.replay_extensions())

        # Build a 3D ROM table keyed by RPM (P8) x Coolant degC (P2)
        u16_id = ScalingDef(units="RPM", expression="x", to_raw="x", format="0")
        u16_c = ScalingDef(units="degC", expression="x", to_raw="x", format="0.0")
        u8_deg = ScalingDef(units="degBTDC", expression="x", to_raw="x", format="0.0")
        tbl = TableDef(
            id="ign_3d",
            type="3D",
            name="Base Ignition",
            category="Ignition",
            description="Test 3D table",
            address=0x30,
            storage_type="uint8",
            endian="big",
            size_x=3,
            size_y=3,
            scaling=u8_deg,
            x_axis=AxisDef("rom", "RPM", 0x10, "uint16", "big", 3, u16_id, None, logparam="P8"),
            y_axis=AxisDef("rom", "Coolant", 0x20, "uint16", "big", 3, u16_c, None, logparam="P2"),
        )
        rom_bytes = bytearray(0x80)
        for i, v in enumerate((2500, 4000, 6000)):
            struct.pack_into(">H", rom_bytes, 0x10 + i * 2, v)
        for i, v in enumerate((70, 90, 110)):
            struct.pack_into(">H", rom_bytes, 0x20 + i * 2, v)
        rom_def = RomDefinition(
            rom_id=RomIdDef("CSV01", 0, "CSV01", ecu_id="4B12784007"),
            checksum_layout=None,
            tables=(tbl,),
        )
        session = RomSession(rom_def, bytes(rom_bytes), source_path=Path("csv01.bin"))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            csv_path = td_path / "romraider_pull.csv"
            csv_path.write_text(ROMRAIDER_PULL_CSV, encoding="utf-8")

            ctrl = DashboardController(settings_path=td_path / "settings.json")
            try:
                tl = replay.load_timeline(csv_path, 0x6F0, ctrl.schema, catalog=ctrl.base_catalog())
                self.assertEqual(tl.kind, "CSV")
                self.assertAlmostEqual(tl.duration, 1.4, places=3)
                assert tl.series is not None

                # Imperial F and mph headers converted into canonical Metric base units (degC, km/h).
                self.assertAlmostEqual(tl.columns["coolant"][0], 90.0, places=1)
                self.assertAlmostEqual(tl.columns["vehicle_speed_kmh"][0], 40.0 * 1.609344, places=1)
                # Unknown RomRaider columns are preserved as csv:* channel_defs.
                self.assertTrue(any(d.key.startswith("csv:") for d in tl.channel_defs))

                # Open replay in controller and drive RomLiveTracker overlays.
                tracker = RomLiveTracker(session, default_overlay_channel="afr_b1")
                tracker.attach_controller(ctrl)
                ctrl.open_replay(tl)
                ctrl.replay_seek(0.0)
                st = tracker.state_for("ign_3d")
                st.reset_hits()
                for idx in range(len(tl)):
                    item = tl.item(idx, tl.times[idx])
                    ctrl.model.process_record(item, tl.times[idx])
                    tracker.observe(
                        ctrl.model.numeric_values(),
                        tl.times[idx],
                        table_ids=["ign_3d"],
                    )

                self.assertGreater(st.max_hits(), 0)
                # 194 F = 90 C -> row 1; 2500..6000 RPM -> columns 0..2 populated with AFR overlay mean.
                row1_hits = sum(st.hits[1])
                self.assertEqual(row1_hits, len(tl))
                mean_10 = st.overlay_mean(1, 0)
                self.assertIsNotNone(mean_10)
                assert mean_10 is not None
                self.assertAlmostEqual(mean_10, 12.70, delta=0.15)

                # Excerpt middle region [0.4..1.0s] to a new CSV and verify re-loading.
                cut_path = td_path / "excerpt_pull.csv"
                ex = excerpt.save_excerpt(tl, 0.4, 1.0, cut_path, schema_path=ctrl.schema)
                self.assertEqual(ex.records, 4)
                self.assertAlmostEqual(ex.duration, 0.6, places=3)
                tl_cut = replay.load_timeline(cut_path, 0x6F0, ctrl.schema, catalog=ctrl.base_catalog())
                self.assertEqual(len(tl_cut), 4)
                self.assertAlmostEqual(tl_cut.duration, 0.6, places=3)
            finally:
                ctrl.close(timeout=2.0)

    def test_live_csv_recording_and_mlg_protocol_replay_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ctrl = DashboardController(settings_path=td_path / "settings.json")
            try:
                defn = RomRaiderLoggerXmlProvider().load_bytes(SAMPLE_LOGGER_XML)
                ctrl.load_logger_xml(defn, ecu_id="4B12784007")

                # 1) Live CSV recording via controller.start_recording(path.csv) in Imperial units.
                ctrl.set_unit_system("imperial")
                out_csv = td_path / "live_drive.csv"
                self.assertTrue(ctrl.start_recording(out_csv, force=True))
                t0 = ctrl.clock.monotonic() + 0.05
                for i in range(4):
                    ts = t0 + i * 0.25
                    ctrl.model.coolant_551_c = 90.0 + i
                    ctrl.model.stock_rpm = 2000.0 + i * 500.0
                    ctrl.model._numeric_cache = None
                    ctrl.ingest_protocol_sample(
                        ProtocolSample(
                            protocol_id="ssm",
                            timestamp=ts,
                            values={"ssm:P8": 2000.0 + i * 500.0},
                            logparam_values={"P8": 2000.0 + i * 500.0},
                        ),
                        now=ts,
                    )
                ctrl.stop_recording()
                self.assertTrue(out_csv.is_file())
                # Reload recorded Imperial CSV -> degF converted back to Metric degC (~90..93 C).
                tl_csv = replay.load_timeline(out_csv, 0x6F0, ctrl.schema, catalog=ctrl.base_catalog())
                self.assertEqual(len(tl_csv), 4)
                self.assertAlmostEqual(tl_csv.columns["coolant"][0], 90.0, places=1)
                self.assertAlmostEqual(tl_csv.columns["coolant"][-1], 93.0, places=1)

                # 2) MLG recording with protocol channel -> replay preserves extra MLG column.
                ctrl.set_unit_system("metric")
                out_mlg = td_path / "proto_roundtrip.mlg"
                self.assertTrue(ctrl.start_recording(out_mlg, force=True))
                t1 = ctrl.clock.monotonic() + 0.05
                for i in range(3):
                    ts = t1 + i * 0.1
                    ctrl.model.raw["seq8"] = i + 1
                    ctrl.model.schema_verified = True
                    ctrl.ingest_protocol_sample(
                        ProtocolSample(
                            protocol_id="ssm",
                            timestamp=ts,
                            values={"ssm:P8": 3100.0 + i * 100.0},
                            logparam_values={"P8": 3100.0 + i * 100.0},
                        ),
                        now=ts,
                    )
                ctrl.stop_recording()
                ctrl.drain_until_idle(2.0)
                tl_mlg = replay.load_timeline(out_mlg, 0x6F0, ctrl.schema)
                self.assertEqual(tl_mlg.kind, "MLG")
                extra_keys = [d.key for d in tl_mlg.channel_defs]
                self.assertTrue(any("engine_speed" in k for k in extra_keys))
                assert tl_mlg.series is not None
                matched_key = next(k for k in extra_keys if "engine_speed" in k)
                self.assertIn(matched_key, tl_mlg.series.columns)
            finally:
                ctrl.close(timeout=2.0)


class DiagnosticsAndEcuToolsTests(unittest.TestCase):
    def test_dtc_catalog_and_obd2_freeze_frame_and_confirmed_clear(self) -> None:
        cat = DtcDescriptionCatalog()
        self.assertIn("Misfire", cat.describe("P0300"))
        self.assertIn("FTB 0x12", cat.describe("P0171-12"))
        self.assertIn("Powertrain", cat.describe("P2999"))

        cleared = [False]
        tx_seen: list[bytes] = []

        def obd_ecu(req: bytes):
            tx_seen.append(bytes(req))
            if req == b"\x03":
                return b"\x43\x01\x03\x00"  # P0300
            if req == b"\x07":
                return b"\x47\x01\x01\x71"  # P0171
            if req == b"\x02\x02\x00":
                return b"\x42\x02\x00\x03\x00"  # Freeze frame DTC P0300
            if req == b"\x02\x05\x00":
                return b"\x42\x05\x00\x82"  # ECT = 90 C
            if req == b"\x02\x0C\x00":
                return b"\x42\x0C\x00\x2E\xE0"  # RPM = 3000
            if req == b"\x04":
                cleared[0] = True
                return b"\x44"
            return bytes([0x7F, req[0], 0x12])

        conn = _IsoTpLoopbackEcuConnection(obd_ecu)
        sess = Obd2Protocol().create_session(conn)
        with sess:
            diag = DiagnosticsProvider(sess, catalog=cat)
            dtcs = diag.read_dtcs(include_pending=True)
            self.assertEqual([d.code for d in dtcs], ["P0300", "P0171"])
            self.assertIn("Misfire", dtcs[0].description)

            ff = diag.read_freeze_frame()
            self.assertEqual(ff.dtc_code, "P0300")
            ff_map = {f.name: f.value for f in ff.fields}
            self.assertAlmostEqual(ff_map["Coolant Temperature"], 90.0, places=1)
            self.assertAlmostEqual(ff_map["Engine Speed"], 3000.0, places=1)

            # Clear DTCs without confirmed=True MUST fail without transmitting Mode 04.
            tx_before = len(tx_seen)
            with self.assertRaises(ConfirmationRequiredError):
                diag.clear_dtcs()
            self.assertEqual(len(tx_seen), tx_before)
            self.assertFalse(cleared[0])

            # Confirmed clear transmits Mode 04.
            self.assertTrue(diag.clear_dtcs(confirmed=True))
            self.assertTrue(cleared[0])

        # listen_only blocks clear even with confirmed=True.
        ro_conn = _IsoTpLoopbackEcuConnection(obd_ecu, listen_only=True)
        ro_sess = Obd2Protocol().create_session(ro_conn)
        with ro_sess:
            ro_diag = DiagnosticsProvider(ro_sess, catalog=cat)
            with self.assertRaises(ProtocolError):
                ro_diag.clear_dtcs(confirmed=True)

    def test_ecu_tools_ltv_grid_and_confirmed_reset(self) -> None:
        # 1) SSM2 LTV (A/F Learning A/B/C/D + 2x3 FLKC 2D grid) + confirmed reset.
        reset_written: list[tuple[int, int]] = []
        mem = {
            0x020001: 128,  # 0.0%
            0x020002: 132,  # +3.125%
            0x020003: 124,  # -3.125%
            0x020004: 128,  # 0.0%
            # 2x3 signed int8 FLKC grid at 0x020100 (scale 0.3515625)
            0x020100: 0x00,
            0x020101: 0xFC,  # -4 -> -1.406 deg
            0x020102: 0x00,
            0x020103: 0xFE,  # -2 -> -0.703 deg
            0x020104: 0x00,
            0x020105: 0x02,  # +2 -> +0.703 deg
        }

        def ssm_ecu(req: bytes):
            if req[0] == 0xA8:
                addrs = [int.from_bytes(req[i : i + 3], "big") for i in range(2, len(req), 3)]
                return b"\xE8" + bytes(mem.get(a, 0) for a in addrs)
            if req[0] == 0xA0:
                base = int.from_bytes(req[2:5], "big")
                cnt = req[5] + 1
                return b"\xE0" + bytes(mem.get(base + i, 0) for i in range(cnt))
            if req[0] == 0xB8:
                addr = int.from_bytes(req[1:4], "big")
                val = req[4]
                reset_written.append((addr, val))
                return bytes([0xF8, val])
            return b"\x7F"

        conn = _IsoTpLoopbackEcuConnection(ssm_ecu)
        ssm = SsmProtocol().create_session(conn, transport_mode="can")
        profile = SsmLtvProfile(
            af_band_addresses=(
                ("A", "0-5.6 g/s", 0x020001),
                ("B", "5.6-10 g/s", 0x020002),
                ("C", "10-40 g/s", 0x020003),
                ("D", "40+ g/s", 0x020004),
            ),
            flkc_address=0x020100,
            flkc_rows=2,
            flkc_cols=3,
            flkc_x_breakpoints=(0.8, 1.4, 2.0),
            flkc_y_breakpoints=(2400.0, 4000.0),
        )
        with ssm:
            tools = EcuToolsProvider(ssm)
            ltv = tools.read_learning_table_values(ssm_profile=profile)
            self.assertEqual(len(ltv.af_bands), 4)
            self.assertAlmostEqual(ltv.af_bands[1].value, 3.125, places=3)
            assert ltv.knock_grid is not None
            self.assertEqual(len(ltv.knock_grid.values), 2)
            self.assertAlmostEqual(ltv.knock_grid.values[0][1], -4 * 0.3515625, places=3)

            with self.assertRaises(ConfirmationRequiredError):
                tools.reset_ecu(mode="learned")
            self.assertEqual(reset_written, [])

            msg = tools.reset_ecu(mode="learned", confirmed=True)
            self.assertIn("SSM2", msg)
            self.assertEqual(reset_written, [(0x000060, 0x40)])

        # 2) UDS Hard Reset (0x11 0x01) requires confirmation and transmits 0x11 0x01.
        uds_tx: list[bytes] = []

        def uds_ecu(req: bytes):
            uds_tx.append(bytes(req))
            if req[0] == 0x11:
                return bytes([0x51, req[1]])
            return bytes([0x7F, req[0], 0x11])

        uconn = _IsoTpLoopbackEcuConnection(uds_ecu)
        uds = UdsProtocol().create_session(uconn)
        with uds:
            utools = EcuToolsProvider(uds)
            with self.assertRaises(ConfirmationRequiredError):
                utools.reset_ecu(mode="hard")
            self.assertEqual(uds_tx, [])
            utools.reset_ecu(mode="hard", confirmed=True)
            self.assertEqual(uds_tx, [b"\x11\x01"])


class RoadDynoPhysicsTests(unittest.TestCase):
    def _simulate_constant_power_pull(
        self,
        profile: VehicleDynoProfile,
        wheel_power_w: float,
        *,
        rpm_start: float = 2500.0,
        rpm_end: float = 7000.0,
        dt: float = 0.05,
    ) -> tuple[list[float], list[float], list[float]]:
        """Integrate exact F = ma + F_aero + F_roll forward at constant wheel power."""
        rho = profile.air_density_kg_m3()
        f_roll = profile.crr * profile.mass_kg * GRAVITY_MPS2
        aero_k = 0.5 * rho * profile.cd * profile.frontal_area_m2
        circumference_m = math.pi * (profile.tire_diameter_mm / 1000.0)
        ratio = profile.gear_ratio * profile.final_drive

        v = profile.speed_mps_for_rpm(rpm_start)
        t = 0.0
        times: list[float] = []
        rpms: list[float] = []
        speeds_kmh: list[float] = []
        for _ in range(400):
            rpm = (v / circumference_m) * 60.0 * ratio
            times.append(t)
            rpms.append(rpm)
            speeds_kmh.append(v * 3.6)
            if rpm >= rpm_end:
                break
            f_drive = wheel_power_w / max(v, 1.0)
            a = (f_drive - aero_k * v * v - f_roll) / profile.mass_kg
            v += a * dt
            t += dt
        return times, rpms, speeds_kmh

    def test_road_dyno_recovers_analytical_power_and_torque_vss_and_rpm_gear(self) -> None:
        prof = VehicleDynoProfile(
            name="Test V36",
            mass_kg=1620.0,
            cd=0.29,
            frontal_area_m2=2.22,
            crr=0.013,
            gear_ratio=1.531,
            final_drive=3.692,
            tire_diameter_mm=679.3,
            correction_std="none",
            smoothing_window=5,
            rpm_step=100.0,
        )
        target_kw = 150.0
        target_w = target_kw * 1000.0
        times, rpms, speeds_kmh = self._simulate_constant_power_pull(prof, target_w)

        res_vss = compute_road_dyno_pull(times, rpms, speeds_kmh=speeds_kmh, profile=prof)
        assert res_vss is not None
        self.assertEqual(res_vss.speed_source, "vss")
        self.assertGreater(len(res_vss.points), 20)
        mid = res_vss.points[len(res_vss.points) // 2]
        self.assertAlmostEqual(mid.kw, target_kw, delta=2.5)
        self.assertAlmostEqual(mid.hp, target_w / WATTS_PER_HP, delta=3.5)
        expected_tq_nm = target_w / (2.0 * math.pi * mid.rpm / 60.0)
        self.assertAlmostEqual(mid.torque_nm, expected_tq_nm, delta=5.0)

        # RPM+gear mode without VSS must reproduce the exact same curve.
        res_gear = compute_road_dyno_pull(times, rpms, speeds_kmh=None, profile=prof)
        assert res_gear is not None
        self.assertEqual(res_gear.speed_source, "rpm_gear")
        self.assertAlmostEqual(res_gear.peak_hp, res_vss.peak_hp, delta=0.5)

        # SAE J1349 correction on hot/high-altitude air scales power upward (> 1.0).
        hot_prof = VehicleDynoProfile.from_dict(
            {**prof.to_dict(), "ambient_temp_c": 35.0, "baro_kpa": 92.0, "correction_std": "sae_j1349"}
        )
        self.assertGreater(hot_prof.atmospheric_correction_factor(), 1.08)
        res_sae = compute_road_dyno_pull(times, rpms, speeds_kmh=speeds_kmh, profile=hot_prof)
        assert res_sae is not None
        self.assertGreater(res_sae.peak_hp, res_vss.peak_hp)

    def test_road_dyno_over_replayed_romraider_csv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "pull.csv"
            csv_path.write_text(ROMRAIDER_PULL_CSV, encoding="utf-8")
            tl = replay.load_timeline(csv_path, 0x6F0)
            assert tl.series is not None
            prof = VEHICLE_DYNO_PRESETS["subaru_wrx_5mt"]
            res = compute_road_dyno_pull(
                tl.series.times,
                tl.series.columns["rpm"],
                speeds_kmh=tl.series.columns.get("vehicle_speed_kmh"),
                throttle_pct=tl.series.columns.get("tps"),
                profile=prof,
            )
            assert res is not None
            self.assertGreater(res.peak_hp, 100.0)
            self.assertGreater(res.peak_torque_nm, 150.0)


if __name__ == "__main__":
    unittest.main()
