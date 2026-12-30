"""Unit tests for the universal toolkit-free TelemetryModel, FrameClock, and DemoGenerator."""

from __future__ import annotations

import math
import struct
import unittest

from nulz.model import (
    DEMO_CHANNEL_KEYS,
    DashboardModel,
    DemoGenerator,
    DriveObserver,
    FrameClock,
    FrameRecord,
    SnapshotRecord,
    TelemetryModel,
)


def _sample_can_decoder(can_id: int, data: bytes, **_kwargs):
    if can_id == 0x280 and len(data) >= 6:
        rpm_raw, speed_raw, tps_raw = struct.unpack(">HHH", data[:6])
        return {
            "engine_rpm": rpm_raw * 0.25,
            "vehicle_speed_kmh": speed_raw * 0.01,
            "throttle_pct": tps_raw * 0.1,
        }
    return None


class TelemetryModelTest(unittest.TestCase):
    def test_dashboard_model_alias_points_to_telemetry_model(self):
        self.assertIs(DashboardModel, TelemetryModel)

    def test_demo_generator_produces_coherent_physical_cycles(self):
        gen = DemoGenerator()
        dashboard = TelemetryModel()
        samples = []
        for idx in range(1, 241):
            snap = gen.step(0.1, received_monotonic=idx * 0.1)
            self.assertTrue(dashboard.ingest_snapshot(snap))
            samples.append(snap.values)

        for key in DEMO_CHANNEL_KEYS:
            self.assertIn(key, dashboard.values)
            self.assertIsNotNone(dashboard.value(key))

        rpms = [s["engine_rpm"] for s in samples]
        speeds = [s["vehicle_speed_kmh"] for s in samples]
        throttles = [s["throttle_pct"] for s in samples]
        self.assertLess(min(rpms), 950.0)
        self.assertGreater(max(rpms), 7000.0)
        self.assertEqual(min(speeds), 0.0)
        self.assertGreater(max(speeds), 200.0)
        self.assertGreater(max(throttles), 90.0)

        # Acceleration timer observes both 0-100 and 100-200 km/h runs, while
        # TelemetryModel does not inject zero_to_100_s / hundred_to_200_s into values.
        self.assertIsNotNone(dashboard.acceleration.run("0-100").last)
        self.assertIsNotNone(dashboard.acceleration.run("100-200").last)
        self.assertIsNotNone(dashboard.drive.derived_values().get("zero_to_100_s"))
        self.assertIsNotNone(dashboard.drive.derived_values().get("hundred_to_200_s"))
        self.assertIsNone(dashboard.value("zero_to_100_s"))
        self.assertIsNone(dashboard.value("hundred_to_200_s"))
        self.assertNotIn("zero_to_100_s", dashboard.values)
        self.assertNotIn("hundred_to_200_s", dashboard.values)
        self.assertNotIn("zero_to_100_s", dashboard.numeric_values())
        self.assertNotIn("hundred_to_200_s", dashboard.numeric_values())

        stats = dashboard.stats(now=24.1)
        self.assertEqual(stats.completed_groups, 240)
        self.assertGreater(stats.snapshot_hz, 5.0)
        assert stats.last_snapshot_age is not None
        self.assertAlmostEqual(stats.last_snapshot_age, 0.1, places=5)

    def test_can_frame_decoder_and_error_frame_accounting(self):
        dashboard = TelemetryModel(can_decoders=_sample_can_decoder)
        payload = struct.pack(">HHH2x", 16000, 8550, 425)
        ok = dashboard.ingest_frame(
            FrameRecord(0x280, payload, timestamp=1.0, received_monotonic=10.0),
            now=10.0,
        )
        self.assertTrue(ok)
        self.assertAlmostEqual(dashboard.value("engine_rpm"), 4000.0)
        self.assertIsNone(dashboard.value("rpm"))
        self.assertAlmostEqual(dashboard.value("vehicle_speed_kmh"), 85.5)
        self.assertAlmostEqual(dashboard.value("throttle_pct"), 42.5)

        # Unknown CAN ID does not increment completed groups.
        self.assertFalse(dashboard.ingest_frame(FrameRecord(0x777, b"\x00" * 8), now=10.05))
        # Error frame increments error counter.
        self.assertFalse(
            dashboard.ingest_frame(
                FrameRecord(0x008, b"\x00\x01\x02\x03", is_error_frame=True),
                now=10.1,
            )
        )
        stats = dashboard.stats(now=10.1)
        self.assertEqual(stats.completed_groups, 1)
        self.assertEqual(stats.error_frames, 1)
        self.assertGreater(stats.telemetry_frame_hz, 0.0)

    def test_tx_frames_are_ignored_by_ingest_frame(self):
        seen: list[int] = []

        def _decoder(arb_id: int, data: bytes, *, is_extended_id: bool, timestamp: float):
            del data, is_extended_id, timestamp
            seen.append(arb_id)
            return {"decoded_tx": 1.0}

        dashboard = TelemetryModel(can_decoders=_decoder)
        tx_frame = FrameRecord(
            0x280,
            b"\x01\x02\x03\x04\x05\x06\x07\x08",
            timestamp=1.0,
            received_monotonic=10.0,
            is_tx=True,
        )
        self.assertFalse(dashboard.ingest_frame(tx_frame, now=10.0))
        rtr_frame = FrameRecord(
            0x280,
            b"",
            timestamp=1.05,
            received_monotonic=10.05,
            is_remote_frame=True,
            dlc=4,
        )
        self.assertFalse(dashboard.ingest_frame(rtr_frame, now=10.05))
        self.assertEqual(seen, [])
        self.assertEqual(dashboard.values, {})
        self.assertEqual(len(dashboard._frame_times), 0)
        stats = dashboard.stats(now=10.05)
        self.assertEqual(stats.completed_groups, 0)
        self.assertEqual(stats.telemetry_frame_hz, 0.0)

    def test_protocol_and_external_sensor_ingest_and_selective_clear(self):
        dashboard = TelemetryModel()
        self.assertTrue(
            dashboard.ingest_protocol_sample(
                {"coolant_temp_c": 91.5, "ignition_timing_deg": 18.0},
                timestamp=1.0,
                received_monotonic=50.0,
                logparam_values={"P2": 91.5},
            )
        )
        self.assertAlmostEqual(dashboard.value("coolant_temp_c"), 91.5)
        self.assertIsNone(dashboard.value("coolant"))
        self.assertEqual(dashboard.logparam_values["P2"], 91.5)
        age = dashboard.field_age("coolant_temp_c", now=52.5)
        assert age is not None
        self.assertAlmostEqual(age, 2.5)

        self.assertTrue(
            dashboard.ingest_external_sample(
                {"ext_wb_afr": 12.8, "ext_status": "OK"},
                source_id="wb1",
                timestamp=1.2,
                received_monotonic=51.0,
            )
        )
        self.assertAlmostEqual(dashboard.value("ext_wb_afr"), 12.8)
        self.assertEqual(dashboard.value("ext_status"), "OK")

        nums = dashboard.numeric_values()
        self.assertIn("ext_wb_afr", nums)
        self.assertNotIn("ext_status", nums)

        self.assertTrue(dashboard.clear_external_values(["ext_wb_afr"]))
        self.assertIsNone(dashboard.value("ext_wb_afr"))
        self.assertTrue(dashboard.clear_protocol_values(["coolant_temp_c"], logparams=["P2"]))
        self.assertIsNone(dashboard.value("coolant_temp_c"))
        self.assertNotIn("P2", dashboard.logparam_values)
        self.assertAlmostEqual(dashboard.value("ignition_timing_deg"), 18.0)

        self.assertTrue(dashboard.clear_protocol_values())
        self.assertIsNone(dashboard.value("ignition_timing_deg"))

    def test_clone_and_reset_isolate_state(self):
        dashboard = TelemetryModel()
        dashboard.ingest_snapshot(
            SnapshotRecord(
                1.0, {"engine_rpm": 3200.0, "coolant_temp_c": 88.0}, received_monotonic=10.0
            )
        )
        cloned = dashboard.clone()
        cloned.ingest_snapshot(SnapshotRecord(2.0, {"engine_rpm": 6400.0}, received_monotonic=11.0))
        self.assertAlmostEqual(dashboard.value("engine_rpm"), 3200.0)
        self.assertAlmostEqual(cloned.value("engine_rpm"), 6400.0)

        dashboard.reset()
        self.assertEqual(dashboard.values, {})
        self.assertEqual(dashboard.stats(now=12.0).completed_groups, 0)
        self.assertIsNone(dashboard.last_snapshot_monotonic)

    def test_set_speed_channel_supports_custom_key_mph_conversion_and_clone(self):
        dashboard = TelemetryModel()
        dashboard.set_speed_channel("ecu_vss_mph", base_unit="mph")

        # Standstill at t=0.0 arms 0-100 km/h; ramp linearly from 0 to 70 mph over 7.0 s
        # (10 mph/s = 16.09344 km/h/s => 100 km/h crossed at t ~= 6.2137 s).
        for step in range(36):
            t = step * 0.1
            mph = 0.0 if step == 0 else t * 10.0
            dashboard.ingest_snapshot(
                SnapshotRecord(t, {"ecu_vss_mph": mph}, received_monotonic=t),
                now=t,
            )
        self.assertIsNone(dashboard.acceleration.run("0-100").last)

        # Clone mid-pull and finish the acceleration run on the clone only; the clone must
        # preserve both _speed_channel_key and the mph -> km/h conversion factor.
        cloned = dashboard.clone()
        for step in range(36, 75):
            t = step * 0.1
            mph = t * 10.0
            cloned.ingest_snapshot(
                SnapshotRecord(t, {"ecu_vss_mph": mph}, received_monotonic=t),
                now=t,
            )
        self.assertIsNone(dashboard.acceleration.run("0-100").last)
        run = cloned.acceleration.run("0-100").last
        self.assertIsNotNone(run)
        assert run is not None
        expected_s = (100.0 / 1.609344) / 10.0 - 0.1
        self.assertAlmostEqual(run.seconds, expected_s, delta=0.15)
        self.assertIsNone(cloned.value("zero_to_100_s"))
        self.assertIsNotNone(cloned.drive.derived_values().get("zero_to_100_s"))

        # Clearing speed channel reverts to standard vehicle_speed_kmh / speed_kmh lookup.
        dashboard.set_speed_channel(None)
        dashboard.reset()
        for step in range(60):
            t = step * 0.1
            kmh = 0.0 if step == 0 else t * 25.0
            dashboard.ingest_snapshot(
                SnapshotRecord(t, {"speed_kmh": kmh}, received_monotonic=t),
                now=t,
            )
        self.assertIsNotNone(dashboard.acceleration.run("0-100").last)


class FrameClockTest(unittest.TestCase):
    def test_preserves_consistent_driver_timestamps_and_ignores_pre_start(self):
        clock = FrameClock(started=100.0)
        self.assertIsNone(
            clock.elapsed(FrameRecord(0x100, b"", timestamp=999.0, received_monotonic=99.9))
        )
        t1 = clock.elapsed(FrameRecord(0x100, b"", timestamp=1000.1, received_monotonic=100.1))
        assert t1 is not None
        self.assertAlmostEqual(t1, 0.1, places=6)
        # Driver timestamps stay precise within tolerance even when monotonic arrival jitters.
        t2 = clock.elapsed(FrameRecord(0x100, b"", timestamp=1000.25, received_monotonic=100.3))
        assert t2 is not None
        self.assertAlmostEqual(t2, 0.25, places=6)
        # Backward timestamp never decreases elapsed.
        t3 = clock.elapsed(FrameRecord(0x100, b"", timestamp=1000.20, received_monotonic=100.3))
        assert t3 is not None
        self.assertAlmostEqual(t3, 0.25, places=6)
        # Large driver-clock jump beyond tolerance re-anchors onto monotonic elapsed.
        t4 = clock.elapsed(FrameRecord(0x100, b"", timestamp=2000.0, received_monotonic=101.5))
        assert t4 is not None
        self.assertAlmostEqual(t4, 1.5, places=6)

    def test_tx_frames_track_hw_clock_offset_without_freezing_rx_or_collapsing_bursts(self):
        # Case 1: hardware clock lags host monotonic by 50 ms after anchor.
        lag_clock = FrameClock(started=100.0)
        self.assertAlmostEqual(
            lag_clock.elapsed(FrameRecord(0x100, b"", timestamp=1000.0, received_monotonic=700.0))
            or 0.0,
            600.0,
            places=6,
        )
        rx1 = lag_clock.elapsed(
            FrameRecord(0x100, b"", timestamp=1000.010, received_monotonic=700.060)
        )
        tx1 = lag_clock.elapsed(
            FrameRecord(0x6FF, b"\x01", timestamp=None, received_monotonic=700.062, is_tx=True)
        )
        rx2 = lag_clock.elapsed(
            FrameRecord(0x100, b"", timestamp=1000.014, received_monotonic=700.064)
        )
        rx3 = lag_clock.elapsed(
            FrameRecord(0x100, b"", timestamp=1000.032, received_monotonic=700.082)
        )
        assert rx1 is not None and tx1 is not None and rx2 is not None and rx3 is not None
        self.assertAlmostEqual(rx1, 600.010, places=6)
        self.assertAlmostEqual(tx1, 600.012, places=6)
        self.assertAlmostEqual(rx2, 600.014, places=6)
        self.assertAlmostEqual(rx3, 600.032, places=6)

        # Case 2: hardware clock leads host monotonic by 50 ms; TX burst keeps spacing.
        lead_clock = FrameClock(started=100.0)
        self.assertAlmostEqual(
            lead_clock.elapsed(FrameRecord(0x100, b"", timestamp=1000.0, received_monotonic=700.0))
            or 0.0,
            600.0,
            places=6,
        )
        lead_rx = lead_clock.elapsed(
            FrameRecord(0x100, b"", timestamp=1000.060, received_monotonic=700.010)
        )
        burst = [
            lead_clock.elapsed(
                FrameRecord(0x6FF, b"\x01", timestamp=None, received_monotonic=mono, is_tx=True)
            )
            for mono in (700.012, 700.022, 700.032)
        ]
        assert lead_rx is not None and all(v is not None for v in burst)
        self.assertAlmostEqual(lead_rx, 600.060, places=6)
        self.assertAlmostEqual(burst[0] or 0.0, 600.062, places=6)
        self.assertAlmostEqual(burst[1] or 0.0, 600.072, places=6)
        self.assertAlmostEqual(burst[2] or 0.0, 600.082, places=6)

        # Case 3: hardware jump beyond tolerance resets offset back to 0.0.
        reanchored = lead_clock.elapsed(
            FrameRecord(0x100, b"", timestamp=2000.0, received_monotonic=701.000)
        )
        tx_after = lead_clock.elapsed(
            FrameRecord(0x6FF, b"\x02", timestamp=None, received_monotonic=701.025, is_tx=True)
        )
        assert reanchored is not None and tx_after is not None
        self.assertAlmostEqual(reanchored, 601.000, places=6)
        self.assertAlmostEqual(tx_after, 601.025, places=6)


class DriveObserverTest(unittest.TestCase):
    def test_clone_preserves_acceleration_timer_progress(self):
        observer = DriveObserver()
        for idx in range(500):
            t = idx * 0.02
            speed = 0.0 if t < 1.0 else min(130.0, (t - 1.0) * 15.0)
            observer.update_speed(t, speed)
        cloned = observer.clone()
        self.assertEqual(observer.derived_values(), cloned.derived_values())
        self.assertIn("zero_to_100_s", cloned.derived_values())
        self.assertTrue(math.isfinite(cloned.derived_values()["zero_to_100_s"]))


if __name__ == "__main__":
    unittest.main()
