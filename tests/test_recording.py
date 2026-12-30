"""Unit tests for universal TelemetryMlgRecorder, bindings, bridging, and prefix recovery."""

from __future__ import annotations

import errno
import math
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nulz import model, recording
from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.formats import mlvlg


def read_f32_records(path: Path | str):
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
    markers = []
    while offset < len(data):
        block_type = data[offset]
        if block_type == 0:
            payload = data[offset + 4 : offset + 4 + record_length]
            values = {}
            value_offset = 0
            for field_type, name in fields:
                format_string = mlvlg.FIELD_STRUCTS[field_type]
                size = struct.calcsize(format_string)
                values[name] = struct.unpack(
                    format_string,
                    payload[value_offset : value_offset + size],
                )[0]
                value_offset += size
            records.append(values)
            offset += 4 + record_length + 1
        elif block_type == 1:
            msg = (
                data[offset + 4 : offset + 4 + mlvlg.MLG_MARKER_MESSAGE_SIZE]
                .split(b"\x00", 1)[0]
                .decode("ascii")
            )
            markers.append(msg)
            offset += 4 + mlvlg.MLG_MARKER_MESSAGE_SIZE
        else:
            raise AssertionError(f"unexpected block type {block_type}")
    return header, fields, records, markers


class TelemetryMlgRecorderTest(unittest.TestCase):
    def _one_record(self, output: Path):
        catalog = ChannelCatalog(model.demo_channels())
        gen = model.DemoGenerator()
        dashboard = model.TelemetryModel()
        dashboard.ingest_snapshot(gen.step(0.1, received_monotonic=0.1))
        recorder = recording.TelemetryMlgRecorder(output, 1_776_000_000, channels=tuple(catalog))
        recorder.append(dashboard, 0.0)
        recorder._stream.flush()
        return recorder, dashboard

    def test_roundtrip_records_values_markers_and_gap_bridging(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "session.mlg"
            catalog = ChannelCatalog(model.demo_channels())
            gen = model.DemoGenerator()
            dashboard = model.TelemetryModel()
            recorder = recording.TelemetryMlgRecorder(
                output, 1_776_000_000, channels=tuple(catalog)
            )
            dashboard.ingest_snapshot(gen.step(0.1, received_monotonic=0.1))
            recorder.append(dashboard, 0.0)
            recorder.append_marker("Pull Start", 0.2)
            # 1.0s gap exceeds MAX_GAP_SECONDS (0.3s) and generates bridge records.
            dashboard.ingest_snapshot(gen.step(1.0, received_monotonic=1.1))
            recorder.append(dashboard, 1.0)
            summary = recorder.close()

            self.assertEqual(summary.output, output)
            self.assertEqual(summary.event_records, 2)
            self.assertGreater(summary.bridge_records, 0)
            self.assertEqual(summary.marker_records, 1)
            self.assertEqual(summary.records, summary.event_records + summary.bridge_records)

            validation = mlvlg.validate_mlg(output)
            self.assertEqual(validation.data_records, summary.records)
            self.assertEqual(validation.marker_records, 1)

            _header, _fields, records, markers = read_f32_records(output)
            self.assertEqual(len(records), summary.records)
            self.assertEqual(markers, ["Pull Start"])
            self.assertAlmostEqual(records[0]["Elapsed"], 0.0, places=5)
            self.assertAlmostEqual(records[-1]["Elapsed"], 1.0, places=5)
            self.assertAlmostEqual(
                records[-1]["engine_rpm"], dashboard.value("engine_rpm"), places=2
            )

    def test_empty_recording_does_not_create_output_file(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "empty.mlg"
            recorder = recording.TelemetryMlgRecorder(
                output, 1_776_000_000, channels=("engine_rpm",)
            )
            summary = recorder.close()
            self.assertEqual(summary.event_records, 0)
            self.assertEqual(summary.marker_records, 0)
            self.assertFalse(output.exists())
            self.assertFalse(recorder.temp_path.exists())

    def test_abort_preserves_recorded_prefix_and_discards_empty_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "aborted.mlg"
            recorder, _dashboard = self._one_record(output)
            retained = recorder.abort()
            self.assertEqual(retained, recorder.temp_path)
            self.assertTrue(recorder.temp_path.exists())
            self.assertFalse(output.exists())
            self.assertEqual(mlvlg.validate_mlg(recorder.temp_path).data_records, 1)

            empty_rec = recording.TelemetryMlgRecorder(
                Path(directory) / "empty-abort.mlg", 1_776_000_000, channels=("engine_rpm",)
            )
            self.assertIsNone(empty_rec.abort())
            self.assertFalse(empty_rec.temp_path.exists())

    def test_append_and_close_reject_after_close_and_protect_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "conflict.mlg"
            recorder, dashboard = self._one_record(output)
            try:
                output.write_bytes(b"existing recording")
                with self.assertRaises(FileExistsError):
                    recorder.close()
                self.assertEqual(output.read_bytes(), b"existing recording")
                with self.assertRaisesRegex(ValueError, "closed"):
                    recorder.append(dashboard, 0.2)
            finally:
                recorder.abort()

            # Constructing over existing output without force raises immediately.
            with self.assertRaises(FileExistsError):
                recording.TelemetryMlgRecorder(output, 1_776_000_000, channels=("engine_rpm",))

            # Force allows overwrite on close.
            forced = recording.TelemetryMlgRecorder(
                output, 1_776_000_000, force=True, channels=("engine_rpm",)
            )
            forced.append({"engine_rpm": 2500.0}, 0.0)
            summary = forced.close()
            self.assertTrue(summary.output_existed)
            self.assertEqual(mlvlg.validate_mlg(output).data_records, 1)

    def test_append_io_failure_preserves_prior_records_on_abort(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "full-disk.mlg"
            recorder, dashboard = self._one_record(output)
            try:
                with (
                    mock.patch.object(
                        recorder._writer, "write", side_effect=OSError(errno.ENOSPC, "disk full")
                    ),
                    self.assertRaises(OSError),
                ):
                    recorder.append(dashboard, 0.05)
                retained = recorder.abort()
                self.assertIsNotNone(retained)
                self.assertFalse(output.exists())
                self.assertEqual(mlvlg.validate_mlg(retained).data_records, 1)
            finally:
                recorder.abort()

    def test_bindings_deduplicate_names_and_skip_non_numeric_channels(self):
        bindings = recording.build_bindings(
            (
                ChannelSpec("engine_rpm", "Engine speed", "Engine", "RPM", 0, numeric=True),
                ChannelSpec("gps_status", "GPS status", "Context", "", 0, numeric=False),
                "custom_sensor",
            ),
            external_channels=(
                ChannelSpec("ext_afr", "Wideband", "External", "AFR", 2, numeric=True),
            ),
            protocol_channels=(
                ChannelSpec("proto_load", "Proto Load", "OBD2", "%", 1, numeric=True),
            ),
        )
        keys = [b.key for b in bindings]
        self.assertEqual(keys[:2], ["__date__", "__elapsed__"])
        self.assertIn("engine_rpm", keys)
        self.assertIn("custom_sensor", keys)
        self.assertIn("ext_afr", keys)
        self.assertIn("proto_load", keys)
        self.assertNotIn("gps_status", keys)

        row = recording.capture_row_values(
            bindings, 1_700_000_000.0, {"engine_rpm": 3100.0, "ext_afr": None}, 1.5
        )
        self.assertEqual(row[0], 1_700_000_001)
        self.assertAlmostEqual(row[1], 1.5)
        self.assertAlmostEqual(row[2], 3100.0)
        self.assertTrue(math.isnan(row[4]))

    def test_recover_recording_extracts_valid_prefix_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "interrupted.part"
            with source.open("wb") as stream:
                writer = mlvlg.StreamWriter(
                    stream,
                    (
                        mlvlg.FieldSpec("Date", "s", "Time", mlvlg.MLG_U32, digits=0),
                        mlvlg.FieldSpec("Elapsed", "s", "Time", mlvlg.MLG_F32, digits=3),
                        mlvlg.FieldSpec("engine_rpm", "RPM", "Engine", mlvlg.MLG_F32, digits=0),
                    ),
                    1_776_000_000,
                )
                writer.write((1_776_000_000, 0.0, 1200.0), 0.0)
                writer.write_marker("Start", 0.05)
                writer.write((1_776_000_001, 0.1, 2400.0), 0.1)
                stream.write(b"\x00\x02\x03\x04\x05")
            original = source.read_bytes()

            recovered_path = root / "recovered.mlg"
            summary = recording.recover_recording(source, recovered_path)
            self.assertEqual(summary.data_records, 2)
            self.assertEqual(summary.marker_records, 1)
            self.assertEqual(summary.discarded_bytes, 5)
            self.assertIsNotNone(summary.tail_error)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(mlvlg.validate_mlg(recovered_path).data_records, 2)

            with self.assertRaises(ValueError):
                recording.recover_recording(source, source)
            with self.assertRaises(FileExistsError):
                recording.recover_recording(source, recovered_path)

    def test_build_bindings_filters_inactive_watch_channels_when_active_set_provided(self):
        watch_inactive_spec = ChannelSpec("watch:inactive_a", "Inactive A", "Watch", "V", 2)
        watch_active_spec = ChannelSpec("watch:active_b", "Active B", "Watch", "V", 2)
        watch_binding = recording.FieldBinding(
            key="watch:inactive_binding",
            spec=mlvlg.FieldSpec("watch:inactive_binding", "V", "Watch"),
        )
        watch_field_spec = mlvlg.FieldSpec("watch:inactive_fieldspec", "V", "Watch")

        # Default (active_watch_keys=None) preserves backward-compatible inclusion.
        unfiltered = recording.build_bindings(
            (
                ChannelSpec("engine_rpm", "RPM", "Engine", "RPM", 0),
                watch_inactive_spec,
                watch_active_spec,
                watch_binding,
                watch_field_spec,
                "watch:inactive_str",
            ),
            protocol_channels=(ChannelSpec("watch:proto_inactive", "Proto", "Watch", "V", 2),),
        )
        unfiltered_keys = {b.key for b in unfiltered}
        self.assertIn("watch:inactive_a", unfiltered_keys)
        self.assertIn("watch:active_b", unfiltered_keys)
        self.assertIn("watch:inactive_binding", unfiltered_keys)
        self.assertIn("watch:inactive_fieldspec", unfiltered_keys)
        self.assertIn("watch:inactive_str", unfiltered_keys)
        self.assertIn("watch:proto_inactive", unfiltered_keys)

        # Empty active_watch_keys excludes every watch:* channel across all inputs.
        none_active = recording.build_bindings(
            (
                ChannelSpec("engine_rpm", "RPM", "Engine", "RPM", 0),
                watch_inactive_spec,
                watch_active_spec,
                watch_binding,
                watch_field_spec,
                "watch:inactive_str",
            ),
            external_channels=(ChannelSpec("ext:wb_afr", "AFR", "External", "AFR", 2),),
            protocol_channels=(
                ChannelSpec("obd:ect", "ECT", "OBD", "degC", 1),
                ChannelSpec("watch:proto_inactive", "Proto", "Watch", "V", 2),
            ),
            active_watch_keys=(),
        )
        none_active_keys = {b.key for b in none_active}
        self.assertIn("engine_rpm", none_active_keys)
        self.assertIn("ext:wb_afr", none_active_keys)
        self.assertIn("obd:ect", none_active_keys)
        self.assertFalse(any(k.startswith("watch:") for k in none_active_keys))

        # Non-empty active_watch_keys includes only the subscribed watch:* keys.
        selective = recording.build_bindings(
            (
                ChannelSpec("engine_rpm", "RPM", "Engine", "RPM", 0),
                watch_inactive_spec,
                watch_active_spec,
            ),
            protocol_channels=(
                ChannelSpec("watch:proto_inactive", "Proto", "Watch", "V", 2),
                ChannelSpec("watch:proto_active", "Proto Active", "Watch", "V", 2),
            ),
            active_watch_keys=("watch:active_b", "watch:proto_active"),
        )
        watch_keys = {b.key for b in selective if b.key.startswith("watch:")}
        self.assertEqual(watch_keys, {"watch:active_b", "watch:proto_active"})

    def test_periodic_flush_decoupled_from_time_based_fsync_and_final_close_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "fsync_decoupled.mlg"
            now = [100.0]
            with mock.patch("nulz.recording.os.fsync") as mock_fsync:
                recorder = recording.TelemetryMlgRecorder(
                    output,
                    1_776_000_000,
                    channels=("engine_rpm",),
                    sync_interval=500,
                    fsync_interval_s=3.0,
                    clock=lambda: now[0],
                )
                with mock.patch.object(
                    recorder._writer, "flush", wraps=recorder._writer.flush
                ) as mock_flush:
                    # 1,200 rows within 1.2s: flushes at 500 & 1000, 0 fsync stalls.
                    for idx in range(1200):
                        now[0] = 100.0 + idx * 0.001
                        recorder.append_values((1_776_000_000, idx * 0.001, 2000.0), idx * 0.001)
                    self.assertEqual(mock_flush.call_count, 2)
                    self.assertEqual(mock_fsync.call_count, 0)

                    # Crossing 3.0s triggers 1 flush + 1 fsync.
                    now[0] = 103.1
                    recorder.append_values((1_776_000_003, 3.1, 2100.0), 3.1)
                    self.assertEqual(mock_flush.call_count, 3)
                    self.assertEqual(mock_fsync.call_count, 1)

                    # Crossing 6.1s triggers another fsync.
                    now[0] = 106.2
                    recorder.append_values((1_776_000_006, 6.2, 2200.0), 6.2)
                    self.assertEqual(mock_fsync.call_count, 2)

                    summary = recorder.close()
                    self.assertEqual(summary.event_records, 1202)
                    # Final sync on close().
                    self.assertEqual(mock_fsync.call_count, 3)
            self.assertEqual(mlvlg.validate_mlg(output).data_records, summary.records)

    def test_fsync_interval_zero_and_none_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [10.0]
            # fsync_interval_s=0.0 couples fsync back to sync_interval.
            out_zero = Path(directory) / "sync_zero.mlg"
            with mock.patch("nulz.recording.os.fsync") as mock_fsync:
                rec = recording.TelemetryMlgRecorder(
                    out_zero,
                    1_776_000_000,
                    channels=("engine_rpm",),
                    sync_interval=5,
                    fsync_interval_s=0.0,
                    clock=lambda: now[0],
                )
                for idx in range(10):
                    rec.append_values((1_776_000_000, idx * 0.01, 1500.0), idx * 0.01)
                self.assertEqual(mock_fsync.call_count, 2)
                rec.close()
                self.assertEqual(mock_fsync.call_count, 3)

            # fsync_interval_s=None skips periodic fsync and syncs only on close().
            out_none = Path(directory) / "sync_none.mlg"
            with mock.patch("nulz.recording.os.fsync") as mock_fsync:
                rec = recording.TelemetryMlgRecorder(
                    out_none,
                    1_776_000_000,
                    channels=("engine_rpm",),
                    sync_interval=5,
                    fsync_interval_s=None,
                    clock=lambda: now[0],
                )
                for idx in range(10):
                    now[0] += 10.0
                    rec.append_values((1_776_000_000, idx * 0.01, 1500.0), idx * 0.01)
                self.assertEqual(mock_fsync.call_count, 0)
                rec.close()
                self.assertEqual(mock_fsync.call_count, 1)


if __name__ == "__main__":
    unittest.main()
