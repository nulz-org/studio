"""Generic CAN frame decoding, MLG recording, unit preservation, and replay round-trip."""

from __future__ import annotations

import math
import struct
import tempfile
import unittest
from pathlib import Path

from nulz import replay
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.formats import mlvlg
from nulz.model import FrameRecord, SnapshotRecord, TelemetryModel, demo_channels
from nulz.recording import TelemetryMlgRecorder


def _read_f32_records(path: Path):
    data = Path(path).read_bytes()
    header = struct.unpack(">6sHIIIHH", data[: mlvlg.MLG_HEADER_SIZE])
    record_length = header[-2]
    field_count = header[-1]
    offset = mlvlg.MLG_HEADER_SIZE
    fields = []
    for _ in range(field_count):
        descriptor = data[offset : offset + mlvlg.MLG_FIELD_SIZE]
        fields.append(
            (
                descriptor[0],
                descriptor[1:35].split(b"\x00", 1)[0].decode("ascii"),
            )
        )
        offset += mlvlg.MLG_FIELD_SIZE

    records = []
    while offset < len(data):
        block_type = data[offset]
        if block_type == 0:
            payload = data[offset + 4 : offset + 4 + record_length]
            values = {}
            value_offset = 0
            for field_type, name in fields:
                fmt = mlvlg.FIELD_STRUCTS[field_type]
                size = struct.calcsize(fmt)
                values[name] = struct.unpack(fmt, payload[value_offset : value_offset + size])[0]
                value_offset += size
            records.append(values)
            offset += 4 + record_length + 1
        elif block_type == 1:
            offset += 4 + mlvlg.MLG_MARKER_MESSAGE_SIZE
        else:
            raise AssertionError(f"unexpected MLG block type {block_type}")
    return header, fields, records


def _generic_can_decoder(can_id: int, data: bytes, **_kwargs):
    if can_id == 0x200 and len(data) >= 6:
        rpm_raw, speed_raw, gear_raw = struct.unpack(">HHH", data[:6])
        return {
            "engine_rpm": None if rpm_raw == 0xFFFF else rpm_raw * 0.25,
            "vehicle_speed_kmh": None if speed_raw == 0xFFFF else speed_raw * 0.01,
            "gear_selected": None if gear_raw == 0xFFFF else float(gear_raw),
        }
    if can_id == 0x201 and len(data) >= 4:
        coolant_raw, batt_raw = struct.unpack(">HH", data[:4])
        return {
            "coolant_temp_c": None if coolant_raw == 0xFFFF else coolant_raw * 0.1 - 40.0,
            "battery_v": None if batt_raw == 0xFFFF else batt_raw * 0.01,
        }
    return None


class GenericCanMlgRecordingTest(unittest.TestCase):
    def test_decoded_can_frames_record_values_units_and_replay_cleanly(self):
        catalog = ChannelCatalog(demo_channels()).with_channels(
            (
                ChannelSpec(
                    key="gear_selected",
                    label="Gear",
                    group="Drivetrain",
                    unit="gear",
                    digits=0,
                ),
            )
        )
        dashboard = TelemetryModel(can_decoders=_generic_can_decoder)
        dashboard.ingest_frame(
            FrameRecord(0x200, struct.pack(">HHH2x", 14000, 12345, 4)),
            now=0.01,
        )
        dashboard.ingest_frame(
            FrameRecord(0x201, struct.pack(">HH4x", 1300, 1425)),
            now=0.02,
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drive.mlg"
            recorder = TelemetryMlgRecorder(path, 1_700_000_000, channels=tuple(catalog))
            recorder.append(dashboard, 0.02)
            recorder.close()

            _header, _fields, records = _read_f32_records(path)
            values = records[0]
            self.assertAlmostEqual(values["engine_rpm"], 3500.0, places=3)
            self.assertAlmostEqual(values["vehicle_speed_kmh"], 123.45, places=2)
            self.assertAlmostEqual(values["gear_selected"], 4.0, places=3)
            self.assertAlmostEqual(values["coolant_temp_c"], 90.0, places=2)
            self.assertAlmostEqual(values["battery_v"], 14.25, places=2)

            specs = {binding.spec.name: binding.spec for binding in recorder.bindings}
            self.assertEqual(specs["gear_selected"].units, "gear")
            self.assertEqual(specs["engine_rpm"].units, "RPM")
            self.assertEqual(specs["coolant_temp_c"].units, "degC")

            timeline = replay.load_timeline(path)
            restored = TelemetryModel()
            item = timeline.item(0, 1.0)
            assert isinstance(item, SnapshotRecord)
            restored.ingest_snapshot(item, now=1.0)
            self.assertAlmostEqual(restored.value("engine_rpm"), 3500.0, places=3)
            self.assertAlmostEqual(restored.value("vehicle_speed_kmh"), 123.45, places=2)
            self.assertAlmostEqual(restored.value("coolant_temp_c"), 90.0, places=2)
            self.assertAlmostEqual(restored.value("battery_v"), 14.25, places=2)

    def test_unavailable_and_unreceived_values_are_nan_not_zero(self):
        catalog = ChannelCatalog(demo_channels())
        dashboard = TelemetryModel(can_decoders=_generic_can_decoder)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drive.mlg"
            recorder = TelemetryMlgRecorder(path, 1_700_000_000, channels=tuple(catalog))
            # Before any frame arrives, every numeric channel is NaN.
            recorder.append(dashboard, 0.0)
            # Frame with sentinel 0xFFFF values records unavailable signals as NaN.
            dashboard.ingest_frame(
                FrameRecord(0x200, struct.pack(">HHH2x", 0xFFFF, 0xFFFF, 0xFFFF)),
                now=0.05,
            )
            recorder.append(dashboard, 0.05)
            recorder.close()

            records = _read_f32_records(path)[2]
            for key in ("engine_rpm", "vehicle_speed_kmh", "coolant_temp_c", "battery_v"):
                self.assertTrue(math.isnan(records[0][key]), key)
            for key in ("engine_rpm", "vehicle_speed_kmh"):
                self.assertTrue(math.isnan(records[1][key]), key)


if __name__ == "__main__":
    unittest.main()
