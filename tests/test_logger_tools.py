"""Deterministic tests for CSV logging, diagnostics, ECU tools, and Road Dyno physics.

Covers:
- CsvLogProvider (LogFormatProvider): native CSV recording (comma/semicolon/TSV,
  Metric/Imperial), seekable replay, loop excerpting, RomRaider Logger CSV import
  (header/unit normalization -> ChannelCatalog + RomLiveTracker map-overlay hits/averages),
  and MLG protocol/external column replay round-trip.
- DiagnosticsProvider & EcuToolsProvider: protocol-agnostic DTC read, J2012/logger.xml
  description lookup, OBD-II Mode 02 & UDS Freeze Frame, SSM2/UDS/OBD-II LTV grids,
  and strict operator confirmation enforcement before Clear DTC / ECU Reset.
- Road Dyno physics engine: repeatable HP/kW and torque curves from synthetic pulls
  in both VSS and RPM+gear modes, SAE J1349 / DIN 70020 correction, and CSV replay pulls.
"""

from __future__ import annotations

import math
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, cast

from nulz import channels, csv_log, excerpt, replay
from nulz import events as dashboard_events
from nulz import recording as dashboard_recording
from nulz import virtuals as dashboard_virtuals
from nulz.controller import DashboardController
from nulz.csv_log import CsvLogRecorder, parse_csv_log
from nulz.diagnostics import (
    ConfirmationRequiredError,
    DiagnosticsProvider,
    DtcDescriptionCatalog,
    EcuToolsProvider,
    SsmLtvProfile,
)
from nulz.model import SnapshotRecord, TelemetryModel, demo_channels
from nulz.protocols import (
    DtcEntry,
    Obd2Protocol,
    ProtocolError,
    ProtocolParameter,
    ProtocolSample,
    RomRaiderLoggerXmlProvider,
    SsmProtocol,
    UdsProtocol,
)
from nulz.road_dyno import (
    GRAVITY_MPS2,
    VEHICLE_DYNO_PRESETS,
    WATTS_PER_HP,
    VehicleDynoProfile,
    compute_road_dyno_pull,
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
from nulz.transport.base import TransportConfig, TransportError
from tests.test_protocols import (
    SAMPLE_LOGGER_XML,
    _IsoTpLoopbackEcuConnection,
)

ROMRAIDER_PULL_CSV = (
    "Time (msec),Engine Speed (RPM),Engine Coolant Temperature (F),Vehicle Speed (mph),"
    "Throttle Opening Angle (%),Mass Airflow (g/s),A/F Sensor #1 (AFR),"
    "Fine Learning Knock Correction (degrees),IAM (multiplier)\n"
    "1000,2500,194.0,40.0,100.0,45.2,12.80,-1.40,1.00\n"
    "1200,3000,194.0,48.0,100.0,62.5,12.60,-1.40,1.00\n"
    "1400,3500,194.0,56.0,100.0,81.0,12.50,-0.70,1.00\n"
    "1600,4000,195.8,64.0,100.0,104.2,12.40,0.00,1.00\n"
    "1800,4500,195.8,72.0,100.0,126.8,12.30,0.00,1.00\n"
    "2000,5000,197.6,80.0,100.0,148.0,12.20,0.00,1.00\n"
    "2200,5500,197.6,88.0,100.0,165.0,12.10,0.00,1.00\n"
    "2400,6000,197.6,96.0,100.0,179.0,12.00,0.00,1.00\n"
)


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
                tl = replay.load_timeline(csv_path, catalog=ctrl.base_catalog())
                self.assertEqual(tl.kind, "CSV")
                self.assertAlmostEqual(tl.duration, 1.4, places=3)
                assert isinstance(tl, replay.CsvTimeline)
                assert tl.series is not None

                # Imperial F and mph headers converted to canonical Metric base units (degC, km/h).
                self.assertAlmostEqual(tl.columns["coolant_temp_c"][0], 90.0, places=1)
                self.assertAlmostEqual(
                    tl.columns["vehicle_speed_kmh"][0], 40.0 * 1.609344, places=1
                )
                # Unknown RomRaider columns are preserved as csv:* channel_defs.
                self.assertTrue(
                    any(getattr(d, "key", "").startswith("csv:") for d in tl.channel_defs)
                )

                # Open replay in controller and drive RomLiveTracker overlays.
                tracker = RomLiveTracker(session, default_overlay_channel="afr")
                tracker.attach_controller(ctrl)
                ctrl.open_replay(tl)
                ctrl.replay_seek(0.0)
                st = tracker.state_for("ign_3d")
                st.reset_hits()
                for idx in range(len(tl)):
                    item = tl.item(idx, tl.times[idx])
                    assert isinstance(item, SnapshotRecord)
                    ctrl.model.ingest_snapshot(item, now=tl.times[idx])
                    tracker.observe(
                        ctrl.model.numeric_values(),
                        tl.times[idx],
                        table_ids=["ign_3d"],
                    )

                self.assertGreater(st.max_hits(), 0)
                # 194 F = 90 C -> row 1; 2500..6000 RPM -> columns 0..2 get AFR overlay mean.
                row1_hits = sum(st.hits[1])
                self.assertEqual(row1_hits, len(tl))
                mean_10 = st.overlay_mean(1, 0)
                self.assertIsNotNone(mean_10)
                assert mean_10 is not None
                self.assertAlmostEqual(mean_10, 12.70, delta=0.15)

                # Excerpt middle region [0.4..1.0s] to a new CSV and verify re-loading.
                cut_path = td_path / "excerpt_pull.csv"
                ex = excerpt.save_excerpt(tl, 0.4, 1.0, cut_path)
                self.assertEqual(ex.records, 4)
                self.assertAlmostEqual(ex.duration, 0.6, places=3)
                tl_cut = replay.load_timeline(cut_path, catalog=ctrl.base_catalog())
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
                    ctrl.model.set_value("coolant_temp_c", 90.0 + i)
                    ctrl.model.set_value("engine_rpm", 2000.0 + i * 500.0)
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
                tl_csv = replay.load_timeline(out_csv, catalog=ctrl.base_catalog())
                assert isinstance(tl_csv, replay.CsvTimeline)
                self.assertEqual(len(tl_csv), 4)
                self.assertAlmostEqual(tl_csv.columns["coolant_temp_c"][0], 90.0, places=1)
                self.assertAlmostEqual(tl_csv.columns["coolant_temp_c"][-1], 93.0, places=1)

                # 2) MLG recording with protocol channel -> replay preserves extra MLG column.
                ctrl.set_unit_system("metric")
                out_mlg = td_path / "proto_roundtrip.mlg"
                self.assertTrue(ctrl.start_recording(out_mlg, force=True))
                t1 = ctrl.clock.monotonic() + 0.05
                for i in range(3):
                    ts = t1 + i * 0.1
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
                tl_mlg = replay.load_timeline(out_mlg)
                self.assertEqual(tl_mlg.kind, "MLG")
                assert tl_mlg.series is not None
                self.assertTrue(
                    any("ssm:P8" in k or "ssm" in k.lower() for k in tl_mlg.series.columns)
                )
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

        def obd_ecu(req: bytes) -> bytes:
            tx_seen.append(bytes(req))
            table: dict[bytes, bytes] = {
                b"\x03": b"\x43\x01\x03\x00",  # P0300
                b"\x07": b"\x47\x01\x01\x71",  # P0171
                b"\x02\x02\x00": b"\x42\x02\x00\x03\x00",  # Freeze frame DTC P0300
                b"\x02\x05\x00": b"\x42\x05\x00\x82",  # ECT = 90 C
                b"\x02\x0c\x00": b"\x42\x0c\x00\x2e\xe0",  # RPM = 3000
            }
            if req == b"\x04":
                cleared[0] = True
                return b"\x44"
            return table.get(req, bytes([0x7F, req[0], 0x12]))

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
            ect = ff_map["Coolant Temperature"]
            rpm = ff_map["Engine Speed"]
            assert isinstance(ect, (int, float))
            assert isinstance(rpm, (int, float))
            self.assertAlmostEqual(ect, 90.0, places=1)
            self.assertAlmostEqual(rpm, 3000.0, places=1)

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
                return b"\xe8" + bytes(mem.get(a, 0) for a in addrs)
            if req[0] == 0xA0:
                base = int.from_bytes(req[2:5], "big")
                cnt = req[5] + 1
                return b"\xe0" + bytes(mem.get(base + i, 0) for i in range(cnt))
            if req[0] == 0xB8:
                addr = int.from_bytes(req[1:4], "big")
                val = req[4]
                reset_written.append((addr, val))
                return bytes([0xF8, val])
            return b"\x7f"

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
            name="Test Sedan",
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
            {
                **prof.to_dict(),
                "ambient_temp_c": 35.0,
                "baro_kpa": 92.0,
                "correction_std": "sae_j1349",
            }
        )
        self.assertGreater(hot_prof.atmospheric_correction_factor(), 1.08)
        res_sae = compute_road_dyno_pull(times, rpms, speeds_kmh=speeds_kmh, profile=hot_prof)
        assert res_sae is not None
        self.assertGreater(res_sae.peak_hp, res_vss.peak_hp)

    def test_road_dyno_over_replayed_romraider_csv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "pull.csv"
            csv_path.write_text(ROMRAIDER_PULL_CSV, encoding="utf-8")
            tl = replay.load_timeline(csv_path)
            assert tl.series is not None
            prof = VEHICLE_DYNO_PRESETS["generic_sedan"]
            res = compute_road_dyno_pull(
                tl.series.times,
                tl.series.columns["engine_rpm"],
                speeds_kmh=tl.series.columns.get("vehicle_speed_kmh"),
                throttle_pct=tl.series.columns.get("throttle_pct"),
                profile=prof,
            )
            assert res is not None
            self.assertGreater(res.peak_hp, 100.0)
            self.assertGreater(res.peak_torque_nm, 150.0)

    def test_road_dyno_hardening_quantized_vss_duplicates_din_and_identities(self) -> None:
        prof = VehicleDynoProfile(
            mass_kg=1600.0,
            cd=0.29,
            frontal_area_m2=2.22,
            crr=0.013,
            gear_ratio=1.531,
            final_drive=3.692,
            tire_diameter_mm=679.3,
            correction_std="none",
            smoothing_window=7,
            rpm_step=250.0,
        )
        target_kw = 150.0
        times, rpms, speeds_kmh = self._simulate_constant_power_pull(prof, target_kw * 1000.0)

        # 1) 2 km/h quantized VSS must not produce huge +100% edge spikes.
        quant_vss = [round(s / 2.0) * 2.0 for s in speeds_kmh]
        res_q = compute_road_dyno_pull(times, rpms, speeds_kmh=quant_vss, profile=prof)
        assert res_q is not None
        self.assertLess(res_q.peak_kw, 175.0)
        self.assertGreater(res_q.peak_kw, 125.0)
        for pt in res_q.points:
            expected_tq = (pt.kw * 1000.0) / (2.0 * math.pi * pt.rpm / 60.0)
            self.assertAlmostEqual(pt.torque_nm, expected_tq, places=4)

        # 2) Duplicate timestamps (dt == 0) and a 4-point spike must not break segmentation.
        dup_t = [times[0], times[0], *times[1:]]
        dup_r = [rpms[0], rpms[0], *rpms[1:]]
        dup_s = [speeds_kmh[0], speeds_kmh[0], *speeds_kmh[1:]]
        spike_t = [-5.0, -4.9, -4.8, -4.7, *dup_t]
        spike_r = [1500.0, 3500.0, 5500.0, 7400.0, *dup_r]
        spike_s = [30.0, 60.0, 90.0, 120.0, *dup_s]
        res_dup = compute_road_dyno_pull(spike_t, spike_r, speeds_kmh=spike_s, profile=prof)
        assert res_dup is not None
        self.assertAlmostEqual(res_dup.peak_kw, target_kw, delta=5.0)

        # 3) Shorter speeds_kmh tail must not silently switch to rpm_gear and spike.
        short_vss = speeds_kmh[: len(speeds_kmh) // 2]
        res_short = compute_road_dyno_pull(times, rpms, speeds_kmh=short_vss, profile=prof)
        assert res_short is not None
        self.assertLess(res_short.peak_kw, 170.0)

        # 4) DIN 70020 depends on total baro_kpa, not humidity.
        din_dry = VehicleDynoProfile(
            ambient_temp_c=30.0, baro_kpa=101.325, humidity_pct=0.0, correction_std="din_70020"
        )
        din_wet = VehicleDynoProfile(
            ambient_temp_c=30.0, baro_kpa=101.325, humidity_pct=80.0, correction_std="din_70020"
        )
        self.assertAlmostEqual(
            din_dry.atmospheric_correction_factor(),
            din_wet.atmospheric_correction_factor(),
            places=6,
        )

        # 5) Non-finite smoothing_window in workspace JSON must not raise OverflowError.
        sanitized = VehicleDynoProfile.from_dict({"smoothing_window": "inf"})
        self.assertEqual(sanitized.smoothing_window, VehicleDynoProfile().smoothing_window)


class LoggerToolsHardeningTests(unittest.TestCase):
    def test_native_csv_roundtrip_playback_markers_and_edge_cases(self) -> None:
        catalog = channels.ChannelCatalog(demo_channels())
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "native.csv"
            rec = CsvLogRecorder(
                csv_path,
                catalog=catalog,
                channels=["engine_rpm", "coolant_temp_c", "intake_air_temp_c", "afr", "battery_v"],
                delimiter=",",
                force=True,
            )
            for i in range(6):
                rec.write_row(
                    i * 0.2,
                    {
                        "engine_rpm": 2000.0 + i * 300.0,
                        "coolant_temp_c": 85.0 + i,
                        "intake_air_temp_c": 30.0 + i,
                        "afr": 14.2 - i * 0.2,
                        "battery_v": 14.0 + i * 0.05,
                    },
                )
            rec.close()

            tl = replay.load_timeline(csv_path, catalog=catalog)
            assert tl.series is not None
            self.assertIn("intake_air_temp_c", tl.series.columns)
            self.assertIn("afr", tl.series.columns)
            self.assertIn("battery_v", tl.series.columns)

            ctrl = DashboardController()
            try:
                seen_snaps: list[tuple[float, dict[str, Any]]] = []
                ctrl.add_snapshot_listener(
                    lambda vals, t, is_seek=False: seen_snaps.append((t, dict(vals)))
                )
                ctrl.open_replay(tl)
                assert ctrl.player is not None
                ctrl.player.play(0.0)
                ctrl.advance_replay(0.65)
                # Mid-replay status is CSV REPLAY.
                view_mid = ctrl.snapshot(now=0.65)
                self.assertEqual(view_mid.status.label, "CSV REPLAY")
                ctrl.advance_replay(1.5)
                # Playback notifies listeners and keeps decoded channels fresh.
                self.assertGreater(len(seen_snaps), 1)
                rpm_val = ctrl.metric_value("engine_rpm")
                iat_val = ctrl.metric_value("intake_air_temp_c")
                afr_val = ctrl.metric_value("afr")
                assert isinstance(rpm_val, (int, float))
                assert isinstance(iat_val, (int, float))
                assert isinstance(afr_val, (int, float))
                self.assertAlmostEqual(rpm_val, 3500.0, delta=1.0)
                self.assertAlmostEqual(iat_val, 35.0, delta=0.2)
                self.assertAlmostEqual(afr_val, 13.2, delta=0.2)

                # Live CSV recording: 0-row capture discards temp file and leaves no orphan sidecar.
                ctrl.stop_source()
                live_csv = Path(td) / "live_marked.csv"
                self.assertTrue(ctrl.start_csv_recording(live_csv, force=True))
                ev = ctrl.mark_now("Pull 1", now=ctrl.clock.monotonic() + 0.5)
                self.assertIsNotNone(ev)
                self.assertFalse(live_csv.with_suffix(".events.json").is_file())
                ctrl.stop_recording()
                self.assertFalse(live_csv.exists())
                self.assertFalse(live_csv.with_suffix(".events.json").is_file())

                # Once at least one row is captured, manual markers persist to the sidecar.
                self.assertTrue(ctrl.start_csv_recording(live_csv, force=True))
                ctrl.model.set_value("engine_rpm", 2400.0)
                ctrl.record_snapshot(None, ctrl.clock.monotonic() + 0.1)
                ev2 = ctrl.mark_now("Pull 2", now=ctrl.clock.monotonic() + 0.5)
                self.assertIsNotNone(ev2)
                self.assertTrue(live_csv.with_suffix(".events.json").is_file())
                ctrl.stop_recording()
                self.assertTrue(live_csv.is_file())

                # CP1252 degree sign + European semicolon decimals + quoted header + unit mismatch.
                euro_csv = Path(td) / "euro.csv"
                euro_csv.write_bytes(
                    (
                        '"Time (s)";"Engine Speed, raw (RPM)";"Coolant (\xb0C)";'
                        '"Engine Load (g/rev)";"gear"\n'
                        "0,0;2500,5;90,5;1,85;3\n"
                        "0,5;3000,0;91,0;2,10;3\n"
                    ).encode("cp1252")
                )
                parsed = parse_csv_log(euro_csv, catalog=catalog)
                self.assertEqual(parsed.delimiter, ";")
                # Engine Load (g/rev) must not be mislabeled onto % engine_load_pct.
                self.assertNotIn("engine_load_pct", parsed.columns)
                self.assertAlmostEqual(parsed.columns["csv:engine_speed_raw"][0], 2500.5, places=1)

                # CLI SourceFile excerpt preserves delimiter and wraps broken CSV in ExcerptError.
                tsv_out = Path(td) / "cut.tsv"
                src_stub = excerpt.SourceFile(euro_csv, "CSV")
                ex = excerpt.save_excerpt(src_stub, 0.0, 0.5, tsv_out, force=True)
                self.assertEqual(ex.records, 2)
                self.assertIn("\t", tsv_out.read_text(encoding="utf-8").splitlines()[0])

                bad_csv = Path(td) / "bad.csv"
                bad_csv.write_text("colA,colB\n1,2\n", encoding="utf-8")
                with self.assertRaises(excerpt.ExcerptError):
                    excerpt.save_excerpt(
                        excerpt.SourceFile(bad_csv, "CSV"), 0.0, 1.0, Path(td) / "o.csv"
                    )
            finally:
                ctrl.close(timeout=2.0)

    def test_diagnostics_protocols_and_confirmation_hardening(self) -> None:
        # 1) DtcDescriptionCatalog: empty logger.xml kept out, hex checks, SAE B/C/U scope, FTB.
        from nulz.protocols.logger_xml import LoggerDtcDef, LoggerXmlDefinition

        ldef = LoggerXmlDefinition(
            protocol_id="SSM",
            dtcodes=(LoggerDtcDef(id="D1", name="P0300", description=""),),
        )
        cat = DtcDescriptionCatalog(logger_def=ldef)
        self.assertIn("Misfire", cat.describe("P0300"))
        self.assertEqual(cat.describe("PANIC"), "Diagnostic Trouble Code")
        self.assertIn("Manufacturer Specific", cat.describe("B2001"))
        self.assertIn("SAE Standard", cat.describe("B3001"))
        self.assertIn("(FTB 0x12)", cat.describe("P2999-12"))

        # 2) Truthy non-bool confirmation bypass rejected; standard UDS learned reset uses 0x14.
        tx_log: list[bytes] = []

        def uds_ecu(req: bytes):
            tx_log.append(bytes(req))
            if req[0] == 0x14:
                return b"\x54"
            if req[:2] == b"\x19\x04":
                return b"\x59\x04" + req[2:5] + b"\x08\x01\x01\x11\x02\x20"
            if req[0] == 0x11:
                return bytes([0x51, req[1]])
            return bytes([0x7F, req[0], 0x11])

        uconn = _IsoTpLoopbackEcuConnection(uds_ecu)
        uds = UdsProtocol().create_session(uconn)
        with uds:
            diag = DiagnosticsProvider(uds)
            tools = EcuToolsProvider(uds)
            for bad_confirm in ("false", "yes", 1, [True]):
                with self.assertRaises(ConfirmationRequiredError):
                    diag.clear_dtcs(confirmed=cast("Any", bad_confirm))
                with self.assertRaises(ConfirmationRequiredError):
                    tools.reset_ecu(mode="learned", confirmed=cast("Any", bad_confirm))
            self.assertEqual(tx_log, [])

            # Standard UDS learned reset sends 0x14 directly.
            msg = tools.reset_ecu(mode="learned", confirmed=True)
            self.assertIn("0x14", msg)
            self.assertTrue(any(frame[0] == 0x14 for frame in tx_log))

            # UDS 24-bit DTC snapshot preserves 0x030012 and explicit record 0x00.
            tx_log.clear()
            ff = diag.read_freeze_frame(
                dtc_entry=DtcEntry(code="P0300-12", raw_code=0x030012, status="confirmed"),
                frame_number=0,
            )
            self.assertTrue(ff.raw_hex)
            self.assertEqual(tx_log[-1], bytes([0x19, 0x04, 0x03, 0x00, 0x12, 0x00]))

            # ECUReset rejects subfunction 0x00.
            with self.assertRaises(ProtocolError):
                uds.ecu_reset(0x00)

        # Closed session must reject clear/reset; None session is fail-closed listen_only.
        with self.assertRaises(ProtocolError):
            diag.clear_dtcs(confirmed=True)
        self.assertTrue(EcuToolsProvider(None).is_listen_only)

        # 3) OBD-II freeze frame checks resp[2] == frame_idx and stops immediately on 00 00.
        obd_tx: list[bytes] = []

        def obd_empty_ff(req: bytes):
            obd_tx.append(bytes(req))
            if req == b"\x02\x02\x00":
                return b"\x42\x02\x00\x00\x00"
            return bytes([0x7F, req[0], 0x12])

        oconn = _IsoTpLoopbackEcuConnection(obd_empty_ff)
        obd = Obd2Protocol().create_session(oconn)
        with obd:
            dtc, vals = obd.read_freeze_frame(frame_number=0)
            self.assertIsNone(dtc)
            self.assertEqual(vals, {})
            self.assertEqual(obd_tx, [b"\x02\x02\x00"])

        # 4) SSM FLKC validates storage_type/flkc_signed/axis lengths and handles float NaN.
        nan_mem = {0x020100 + i: 0xFF for i in range(8)}

        def ssm_nan_ecu(req: bytes):
            if req[0] == 0xAA:
                return b"\xea\x00\x00\x00\x2f\x12\x78\x52\x06"
            if req[0] == 0xA0:
                base = int.from_bytes(req[2:5], "big")
                cnt = req[5] + 1
                return b"\xe0" + bytes(nan_mem.get(base + i, 0) for i in range(cnt))
            return b"\x7f"

        sconn = _IsoTpLoopbackEcuConnection(ssm_nan_ecu)
        ssm = SsmProtocol().create_session(sconn, transport_mode="can")
        with ssm:
            stools = EcuToolsProvider(ssm)
            ltv = stools.read_learning_table_values(
                ssm_profile=SsmLtvProfile(
                    flkc_address=0x020100,
                    flkc_rows=1,
                    flkc_cols=2,
                    flkc_storage_type="Float",
                )
            )
            assert ltv.knock_grid is not None
            self.assertTrue(math.isnan(ltv.knock_grid.values[0][0]))
            with self.assertRaises(ValueError):
                stools.read_learning_table_values(
                    ssm_profile=SsmLtvProfile(
                        flkc_address=0x020100,
                        flkc_rows=1,
                        flkc_cols=2,
                        flkc_x_breakpoints=(1.0,),
                    )
                )

    def test_round2_regressions(self) -> None:
        """Cover regressions across CSV, excerpt, replay, diagnostics, and protocols."""
        # 1) Nested parens in units (bar(g), kPa(g)) and logparam conflict / duplicate isolation.
        self.assertEqual(
            csv_log.parse_csv_header_column("Manifold Relative Pressure (bar(g))"),
            ("Manifold Relative Pressure", "bar(g)"),
        )
        self.assertEqual(
            csv_log.parse_csv_header_column("Intake Manifold Pressure (kPa(g))"),
            ("Intake Manifold Pressure", "kPa(g)"),
        )
        obd_maf_param = ProtocolParameter(
            key="obd:maf",
            param_id="0x10",
            label="Mass Airflow",
            group="OBD",
            unit="g/s",
            logparam="P12",
        )
        cat = channels.ChannelCatalog(demo_channels()).with_protocol_channels((obd_maf_param,))
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p_lp = tdir / "lp_conflict.csv"
            p_lp.write_text(
                "time_s,Mass Airflow (V),Mass Airflow (g/s),"
                "Engine Coolant Temperature (C),Coolant Temp (C)\n"
                "0.0,1.5,12.3,88,89\n",
                encoding="utf-8",
            )
            parsed = csv_log.parse_csv_log(p_lp, catalog=cat)
            self.assertEqual(parsed.logparam_to_key.get("P12"), "obd:maf")
            self.assertEqual(parsed.logparam_to_key.get("P2"), "coolant_temp_c")
            cat2 = cat.with_protocol_channels(
                (obd_maf_param, *parsed.channel_defs)
            ).with_logparam_aliases(parsed.logparam_to_key)
            self.assertEqual(cat2.resolve_logparam("P12"), "obd:maf")
            self.assertEqual(cat2.resolve_logparam("P2"), "coolant_temp_c")

            # 2) Custom protocol channel and unmatched gps_lat/lon columns in CSV replay.
            custom_param = ProtocolParameter(
                key="proto:my_ram",
                param_id="my_ram",
                label="proto:my_ram",
                group="Custom",
                unit="",
                numeric=True,
            )
            cat_custom = cat.with_protocol_channels((obd_maf_param, custom_param))
            p_csv = tdir / "state.csv"
            p_csv.write_text(
                "time_s,Engine Speed (RPM),Vehicle Speed (km/h),proto:my_ram,gps_lat,gps_lon\n"
                "0.0,3000,80.0,123.5,35.6895,139.6917\n"
                "0.5,3500,95.0,125.0,35.6900,139.6920\n",
                encoding="utf-8",
            )
            tl = replay.load_timeline(p_csv, catalog=cat_custom)
            ctrl = DashboardController()
            try:
                ctrl.open_replay(tl)
                ctrl.replay_seek(0.0, keep_recording=True)
                ram_val = ctrl.metric_value("proto:my_ram")
                lat_val = ctrl.metric_value("csv:gps_lat")
                lon_val = ctrl.metric_value("csv:gps_lon")
                assert isinstance(ram_val, (int, float))
                assert isinstance(lat_val, (int, float))
                assert isinstance(lon_val, (int, float))
                self.assertAlmostEqual(ram_val, 123.5, places=3)
                self.assertAlmostEqual(lat_val, 35.6895, places=4)
                self.assertAlmostEqual(lon_val, 139.6917, places=4)
                self.assertIsNone(ctrl.metric_value("gps_lat"))
                self.assertIsNone(ctrl.metric_value("gps_lon"))

                # 3) base_catalog(include_replay=False) isolates synthetic csv:* between replays.
                p_c1 = tdir / "c1.csv"
                p_c2 = tdir / "c2.csv"
                p_c1.write_text("time_s,Custom Sensor (psi)\n0.0,10.0\n", encoding="utf-8")
                p_c2.write_text("time_s,Custom Sensor (psi)\n0.0,12.0\n", encoding="utf-8")
                tl1 = replay.load_timeline(p_c1, catalog=ctrl.base_catalog(include_replay=False))
                ctrl.open_replay(tl1)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("csv:custom_sensor"))
                tl2 = replay.load_timeline(p_c2, catalog=ctrl.base_catalog(include_replay=False))
                ctrl.stop_source()
                ctrl.new_model()
                ctrl.open_replay(tl2)
                assert ctrl.catalog is not None
                self.assertIsNotNone(ctrl.catalog.get("csv:custom_sensor"))

                # 4) CSV rename_marker preserves sidecar markers; 0-row CSV discards orphan sidecar.
                ctrl.stop_source()
                empty_csv = tdir / "empty_marked.csv"
                self.assertTrue(ctrl.start_recording(empty_csv, force=True))
                ev_empty = ctrl.mark_now("Ghost")
                self.assertIsNotNone(ev_empty)
                ctrl.stop_recording()
                self.assertFalse(empty_csv.exists())
                self.assertFalse(dashboard_events.sidecar_path(empty_csv).exists())

                live_csv = tdir / "live_marked.csv"
                self.assertTrue(ctrl.start_recording(live_csv, force=True))
                ctrl.model.set_value("engine_rpm", 2500.0)
                ctrl.record_snapshot(None, ctrl.clock.monotonic() + 0.1)
                ev_live = ctrl.mark_now("Marker 1")
                self.assertIsNotNone(ev_live)
                ctrl.stop_recording()
                assert ev_live is not None
                renamed = ctrl.rename_marker(ev_live, "3rd Gear Pull")
                self.assertIsNotNone(renamed)
                reloaded = replay.load_timeline(live_csv, catalog=cat)
                self.assertEqual(len(reloaded.sidecar_markers), 1)
                self.assertTrue(any(e.label == "3rd Gear Pull" for e in reloaded.events))

                # 5) MLG -> CSV excerpt preserves embedded MLG markers (including CLI SourceFile).
                mlg_path = tdir / "src_markers.mlg"
                rec_model = TelemetryModel()
                rec_model.set_value("engine_rpm", 3200.0)
                rec = dashboard_recording.TelemetryMlgRecorder(
                    mlg_path,
                    1700000000.0,
                    force=True,
                    channels=tuple(channels.ChannelCatalog(demo_channels())),
                )
                rec.append(rec_model, 0.0)
                rec.append_marker("Launch Start", 0.25)
                rec.append(rec_model, 1.0)
                rec.close()
                out_ex = tdir / "mlg_excerpt.csv"
                src_file = excerpt.SourceFile(mlg_path, "MLG")
                excerpt.save_excerpt(src_file, 0.0, 1.0, out_ex, force=True)
                ex_tl = replay.load_timeline(out_ex, catalog=cat)
                self.assertTrue(any(e.label == "Launch Start" for e in ex_tl.events))
            finally:
                ctrl.close(timeout=2.0)

        # 6) UDS 24-bit P0011 (FTB=0x00) is not double-shifted; UDS DTC echo mismatch fails.
        tx_uds: list[bytes] = []
        bad_echo = False

        def uds_p0011_ecu(req: bytes):
            tx_uds.append(bytes(req))
            if req[:2] == b"\x19\x04":
                echo = b"\x99\x99\x99" if bad_echo else req[2:5]
                return b"\x59\x04" + echo + b"\x08\x01\x01\x11\x02\x20"
            return bytes([0x7F, req[0], 0x11])

        uconn = _IsoTpLoopbackEcuConnection(uds_p0011_ecu)
        uds = UdsProtocol().create_session(uconn)
        with uds:
            diag = DiagnosticsProvider(uds)
            ff = diag.read_freeze_frame(
                dtc_entry=DtcEntry(code="P0011", raw_code=0x001100, status="confirmed"),
                frame_number=0xFF,
            )
            self.assertTrue(ff.raw_hex)
            self.assertEqual(tx_uds[-1], bytes([0x19, 0x04, 0x00, 0x11, 0x00, 0xFF]))
            bad_echo = True
            with self.assertRaises(ProtocolError):
                diag.read_freeze_frame(
                    dtc_entry=DtcEntry(code="P0011", raw_code=0x001100, status="confirmed"),
                    frame_number=0xFF,
                )

        # 7) SSM uint8 FLKC stays unsigned unless flkc_signed=True is explicitly set;
        # closed SSM session over an open shared connection rejects clear_dtcs.
        u8_mem = {0x020100: 0xFE, 0x020101: 0x80}

        def ssm_u8_ecu(req: bytes):
            if req[0] == 0xAA:
                return b"\xea\x00\x00\x00\x2f\x12\x78\x52\x06"
            if req[0] == 0xA0:
                base = int.from_bytes(req[2:5], "big")
                cnt = req[5] + 1
                return b"\xe0" + bytes(u8_mem.get(base + i, 0) for i in range(cnt))
            return b"\x7f"

        shared_sconn = _IsoTpLoopbackEcuConnection(ssm_u8_ecu)
        shared_sconn.open()
        try:
            ssm = SsmProtocol().create_session(shared_sconn, transport_mode="can")
            with ssm:
                stools = EcuToolsProvider(ssm)
                ltv = stools.read_learning_table_values(
                    ssm_profile=SsmLtvProfile(
                        flkc_address=0x020100,
                        flkc_rows=1,
                        flkc_cols=2,
                        flkc_scale=1.0,
                        flkc_storage_type="uint8",
                    )
                )
                assert ltv.knock_grid is not None
                self.assertEqual(ltv.knock_grid.values, ((254.0, 128.0),))
            # Session is now closed while shared_sconn remains open.
            with self.assertRaises(ProtocolError):
                ssm.clear_dtcs()
            with self.assertRaises(ProtocolError):
                DiagnosticsProvider(ssm).read_dtcs()
            with self.assertRaises(ProtocolError):
                EcuToolsProvider(ssm).read_ecu_info()
            fallback_model = TelemetryModel()
            fallback_model.ingest_protocol_sample({"stft_b1": 1.5})
            ltv_fb = EcuToolsProvider(ssm).read_learning_table_values(model=fallback_model)
            self.assertEqual(ltv_fb.protocol_id, "live_model")
            self.assertTrue(ltv_fb.summary_fields)
        finally:
            shared_sconn.close()

        # 8) Single-bank OBD-II silent timeout on Bank 2 PIDs preserves Bank 1 trims;
        # Mode 02 freeze frame leaves dtc_code=None when ff_dtc is None and breaks after 3 timeouts.
        obd_ff_calls = 0

        def obd_single_bank(req: bytes) -> bytes | None:
            nonlocal obd_ff_calls
            fixed: dict[bytes, bytes | None] = {
                b"\x01\x06": b"\x41\x06\x88",
                b"\x01\x07": b"\x41\x07\x80",
                b"\x01\x08": None,  # silent timeout for unsupported Bank 2
                b"\x01\x09": None,
                b"\x01\x0e": b"\x41\x0e\x90",
                b"\x02\x02\x00": bytes([0x7F, 0x02, 0x12]),
            }
            if req in fixed:
                return fixed[req]
            if req[0] == 0x01:
                return bytes([0x7F, 0x01, 0x12])
            if req[0] == 0x02:
                obd_ff_calls += 1
                return None  # ECU stops responding mid-readout
            return None

        oconn = _IsoTpLoopbackEcuConnection(obd_single_bank)
        obd = Obd2Protocol().create_session(oconn)
        with obd:
            ltv_obd = EcuToolsProvider(obd).read_learning_table_values(timeout_s=0.05)
            labels = {f.label for f in ltv_obd.summary_fields}
            self.assertIn("Short Term Fuel Trim B1", labels)
            self.assertIn("Long Term Fuel Trim B1", labels)

            ff_obd = DiagnosticsProvider(obd).read_freeze_frame(
                dtc_entry=DtcEntry(code="P0300", raw_code=0x0300, status="confirmed"),
                timeout_s=0.05,
            )
            self.assertIsNone(ff_obd.dtc_code)
            self.assertEqual(obd_ff_calls, 3)

    def test_round3_regressions(self) -> None:
        """Cover regressions across CSV/excerpt/model and diagnostic protocols."""
        # 1) base_catalog(include_live_sessions=False) excludes active protocol sessions.
        ctrl = DashboardController()
        try:
            obd_conn_live = _IsoTpLoopbackEcuConnection(lambda req: None)
            obd_live = Obd2Protocol().create_session(obd_conn_live)
            ctrl._protocol_sessions["obd_live"] = (obd_live, threading.Event(), None, None, None)
            ctrl._rebuild_protocol_channel_defs()
            self.assertIsNotNone(ctrl.base_catalog(include_replay=False).get("obd:maf"))
            self.assertIsNone(
                ctrl.base_catalog(include_replay=False, include_live_sessions=False).get("obd:maf")
            )
            ctrl._protocol_sessions.clear()
            ctrl._rebuild_protocol_channel_defs()

            # 2) CSV rename_marker writes no orphan renames, so renaming back after reload works.
            with tempfile.TemporaryDirectory() as tmp:
                tdir = Path(tmp)
                live_csv = tdir / "rename_roundtrip.csv"
                self.assertTrue(ctrl.start_recording(live_csv, force=True))
                ctrl.model.set_value("engine_rpm", 3000.0)
                ctrl.record_snapshot(None, ctrl.clock.monotonic() + 0.1)
                ev = ctrl.mark_now("Marker 1")
                assert ev is not None
                ctrl.stop_recording()
                self.assertIsNotNone(ctrl.rename_marker(ev, "Pull 1"))
                _markers, renames = dashboard_events.load_sidecar(live_csv)
                self.assertEqual(renames, {})
                reloaded = replay.load_timeline(live_csv, catalog=ctrl.base_catalog())
                self.assertEqual(reloaded.sidecar_markers[0].label, "Pull 1")
                reverted = reloaded.rename_marker(reloaded.sidecar_markers[0], "Marker 1")
                self.assertIsNotNone(reverted)
                assert reverted is not None
                self.assertEqual(reverted.label, "Marker 1")

                # 3) excerpt._write_csv propagates logparam_to_key for fx:* and aligns markers
                # when origin < window.times[0].
                src_csv = tdir / "lp_excerpt_src.csv"
                src_csv.write_text(
                    "time_s,Engine Speed (RPM)\n0.0,1000\n11.5,3000\n12.0,4500\n14.0,6000\n",
                    encoding="utf-8",
                )
                tl_src = replay.load_timeline(src_csv, catalog=ctrl.base_catalog())
                tl_src.add_marker(12.0, "Peak")
                vp = dashboard_virtuals.VirtualParam(
                    id="vp-krpm",
                    name="KRPM",
                    formula="P8 / 1000",
                    unit="krpm",
                    digits=2,
                )
                out_csv = tdir / "lp_excerpt_out.csv"
                excerpt.save_excerpt(
                    tl_src,
                    10.0,
                    15.0,
                    out_csv,
                    force=True,
                    origin=10.0,
                    virtuals=(vp,),
                )
                re_tl = replay.load_timeline(out_csv, catalog=ctrl.base_catalog())
                self.assertAlmostEqual(re_tl.sidecar_markers[0].time, 0.5, places=3)
                out_text = out_csv.read_text(encoding="utf-8")
                self.assertIn("3.00", out_text)
                self.assertIn("4.50", out_text)
        finally:
            ctrl.close(timeout=2.0)

        # 4) unit_conflict resets when a later ROMRAIDER_CSV_ALIASES candidate matches;
        # Throttle Position (V) does not claim throttle_pct or P13.
        base_cat = channels.ChannelCatalog(demo_channels())
        cat_loads = base_cat.with_protocol_channels(
            (
                ProtocolParameter(
                    key="calculated_load",
                    param_id="cl",
                    label="Calculated Load",
                    group="T",
                    unit="%",
                ),
                ProtocolParameter(
                    key="engine_load", param_id="el", label="Engine Load", group="T", unit="g/rev"
                ),
            )
        )
        mappings, _defs, lp_map = csv_log.map_csv_columns_to_catalog(
            ["Time (s)", "Engine Load (g/rev)", "Throttle Position (V)"],
            time_col_index=0,
            catalog=cat_loads,
        )
        self.assertEqual(lp_map.get("P1"), "engine_load")
        self.assertNotIn("P13", lp_map)
        tps_map = next(m for m in mappings if "Throttle" in m.raw_header)
        self.assertTrue(tps_map.channel_key.startswith("csv:"))

        # 5) TelemetryModel.value() consistency across snapshot updates.
        dm = TelemetryModel()
        dm.ingest_snapshot(
            SnapshotRecord(
                timestamp=0.0,
                values={"engine_rpm": 3000.0, "vehicle_speed_kmh": 0.0, "afr": 14.5},
                decoded=True,
            ),
            now=1.0,
        )
        dm.ingest_snapshot(
            SnapshotRecord(
                timestamp=0.1,
                values={"engine_rpm": 3500.0, "vehicle_speed_kmh": 10.0, "afr": 13.8},
                decoded=True,
            ),
            now=1.1,
        )
        self.assertEqual(dm.value("engine_rpm"), 3500.0)
        self.assertIsNone(dm.value("rpm"))
        self.assertEqual(dm.value("vehicle_speed_kmh"), 10.0)
        self.assertAlmostEqual(dm.value("afr"), dm.numeric_values()["afr"], places=4)

        # 6) MAF-only single-bank OBD-II freeze frame reads VSS/Timing/IAT/MAF/TPS without MAP/B2;
        # open-loop OBD-II LTV reads ECT/Timing; Mode 07 TransportError propagates.
        def obd_maf_only_ecu(req: bytes) -> bytes | None:
            fixed: dict[bytes, bytes | None] = {
                b"\x02\x02\x00": b"\x42\x02\x00\x03\x00",
                b"\x02\x00\x00": bytes([0x7F, 0x02, 0x12]),
                b"\x02\x0c\x00": b"\x42\x0c\x00\x1f\x40",
                b"\x02\x0d\x00": b"\x42\x0d\x00\x50",
                b"\x02\x10\x00": b"\x42\x10\x00\x04\xe2",
                b"\x02\x11\x00": b"\x42\x11\x00\xd0",
                b"\x01\x05": b"\x41\x05\x82",
                b"\x01\x0e": b"\x41\x0e\x90",
                b"\x03": b"\x43\x00\x00",
            }
            if req == b"\x07":
                raise TransportError("adapter disconnected")
            if req in fixed:
                return fixed[req]
            if req[0] == 0x02 and req[1] in (0x08, 0x09, 0x0B):
                return None  # 3 optional sensors absent & silent
            if req[0] == 0x02:
                return bytes([0x7F, 0x02, 0x12])
            return None

        mconn = _IsoTpLoopbackEcuConnection(obd_maf_only_ecu)
        mobd = Obd2Protocol().create_session(mconn)
        with mobd:
            ff_dtc, ff_vals = mobd.read_freeze_frame(frame_number=0, timeout_s=0.05)
            self.assertEqual(ff_dtc, "P0300")
            self.assertIn("Vehicle Speed", ff_vals)
            self.assertIn("Mass Air Flow", ff_vals)
            self.assertIn("Throttle Position", ff_vals)
            ltv_open = EcuToolsProvider(mobd).read_learning_table_values(timeout_s=0.05)
            self.assertTrue(any(f.label == "Coolant Temperature" for f in ltv_open.summary_fields))
            with self.assertRaises(ProtocolError):
                mobd.read_dtcs(include_pending=True, timeout_s=0.05)

        # 7) listen_only LTV with model=None raises ProtocolError; closed UDS/SSM sessions block TX.
        lo_conn = _IsoTpLoopbackEcuConnection(lambda req: b"\x54")
        lo_conn.config = TransportConfig(provider_id="mock", channel="loop0", listen_only=True)
        lo_obd = Obd2Protocol().create_session(lo_conn)
        with lo_obd, self.assertRaises(ProtocolError):
            EcuToolsProvider(lo_obd).read_learning_table_values(model=None)

        shared_uconn = _IsoTpLoopbackEcuConnection(lambda req: b"\x70\x01\x00")
        shared_uconn.open()
        try:
            uds_s = UdsProtocol().create_session(shared_uconn)
            with uds_s:
                pass
            with self.assertRaises(ProtocolError):
                uds_s.routine_control(0x01, 0x0201)
            with self.assertRaises(ProtocolError):
                uds_s.read_ecu_info()
            ssm_s = SsmProtocol().create_session(shared_uconn, transport_mode="can")
            with ssm_s:
                pass
            with self.assertRaises(ProtocolError):
                ssm_s.ecu_init()
            with self.assertRaises(ProtocolError):
                ssm_s.read_addresses([0x000008])
            with self.assertRaises(ProtocolError):
                ssm_s.read_dtcs()
        finally:
            shared_uconn.close()


if __name__ == "__main__":
    unittest.main()
