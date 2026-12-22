"""Raw receive capture, asynchronous failures, and TRC/MLG timestamp alignment."""

from __future__ import annotations

import io
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from nulz.channels import ChannelCatalog
from nulz.formats import mlvlg, trc
from nulz.model import FrameRecord, TelemetryModel
from nulz.raw_log import LOG as RAW_LOG_LOGGER
from nulz.raw_log import BusRecording, RawLogWriter, row
from nulz.recording import TelemetryMlgRecorder


def _read_mlg_records(path: Path) -> list[dict[str, float | int]]:
    data = Path(path).read_bytes()
    header = struct.unpack(">6sHIIIHH", data[: mlvlg.MLG_HEADER_SIZE])
    record_length = header[-2]
    field_count = header[-1]
    offset = mlvlg.MLG_HEADER_SIZE
    fields: list[tuple[int, str]] = []
    for _ in range(field_count):
        descriptor = data[offset : offset + mlvlg.MLG_FIELD_SIZE]
        fields.append(
            (
                descriptor[0],
                descriptor[1:35].split(b"\x00", 1)[0].decode("ascii"),
            )
        )
        offset += mlvlg.MLG_FIELD_SIZE

    records: list[dict[str, float | int]] = []
    while offset < len(data):
        block_type = data[offset]
        if block_type == 0:
            payload = data[offset + 4 : offset + 4 + record_length]
            values: dict[str, float | int] = {}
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
    return records


def _decode_generic_engine_frame(can_id: int, data: bytes, **_kwargs):
    if can_id == 0x280 and len(data) >= 6:
        rpm_raw, speed_raw, tps_raw = struct.unpack(">HHH", data[:6])
        return {
            "engine_rpm": rpm_raw * 0.25,
            "vehicle_speed_kmh": speed_raw * 0.01,
            "throttle_pct": tps_raw * 0.1,
        }
    return None


class RawLogTest(unittest.TestCase):
    def finish(self, capture):
        capture.stop()
        self.assertTrue(capture.writer.done.wait(5), "raw writer did not finish")
        self.assertIsNone(capture.writer.error)

    def test_every_frame_and_timestamp_survive_a_long_session(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drive.trc"
            capture = BusRecording()
            capture.start(path, 1700000000.125, 10.0)
            frames = (
                FrameRecord(0x123, b"\x01", 1000.1, 10.1),
                FrameRecord(0x1ABCDE, b"\x02\x03", 1000.2, 10.1, is_extended_id=True),
                FrameRecord(0x321, b"", 1000.3, 10.1, is_remote_frame=True, dlc=8),
                FrameRecord(0x456, bytes(8), 1400.1, 410.1),
                FrameRecord(0, b"\x01\x02\x03\x04\x05", 1400.2, 410.2, is_error_frame=True),
            )
            # Pre-start driver events cannot enter either recording.
            self.assertIsNone(capture.capture(FrameRecord(1, b"", 999, 9)).recording_elapsed)
            stamped = [capture.capture(frame) for frame in frames]
            self.finish(capture)
            trace = trc.load_trace(path)
            self.assertEqual(
                [frame.can_id for frame in trace.frames], [0x123, 0x1ABCDE, 0x321, 0x456]
            )
            self.assertEqual(
                [frame.data for frame in trace.frames], [frame.data for frame in frames[:4]]
            )
            self.assertTrue(trace.frames[1].extended)
            self.assertTrue(trace.frames[2].remote)
            self.assertEqual(trace.frames[2].dlc, 8)
            for result, stamp in zip(trace.frames, stamped, strict=False):
                assert stamp.recording_elapsed is not None
                self.assertAlmostEqual(result.offset_ms / 1000, stamp.recording_elapsed, places=8)
            self.assertGreater(trace.frames[-1].offset_ms, 400000)
            description = trace.status_records[0].description
            assert description is not None
            self.assertIn("data=0102030405", description)
            assert capture.writer is not None
            self.assertEqual(capture.writer.frames, len(frames))
            self.assertIn("1000001)", row(1000001, 400, frames[0]))

    def test_paired_trc_and_mlg_share_exact_frame_elapsed_times(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drive.mlg"
            capture = BusRecording()
            capture.start(path.with_suffix(".trc"), 1700000000.125, 10.0)
            catalog = ChannelCatalog.default()
            recorder = TelemetryMlgRecorder(path, 1700000000.125, channels=tuple(catalog))
            model = TelemetryModel(can_decoders=_decode_generic_engine_frame)
            snapshots = []
            source_time = 1000.0
            for tick in range(1, 21):
                source_time += 0.02
                payload = struct.pack(">HHH2x", 3200 + tick * 400, tick * 500, 150 + tick * 20)
                raw = FrameRecord(0x280, payload, source_time, 10.1 + tick * 0.02)
                stamped = capture.capture(raw)
                if model.ingest_frame(stamped, now=stamped.received_monotonic):
                    assert stamped.recording_elapsed is not None
                    recorder.append(model, stamped.recording_elapsed)
                    snapshots.append(stamped.recording_elapsed)
            recorder.close()
            self.finish(capture)

            trace = trc.load_trace(path.with_suffix(".trc"))
            records = _read_mlg_records(path)
            self.assertEqual(len(trace.frames), 20)
            self.assertEqual(len(records), len(snapshots))
            for record, frame, elapsed in zip(records, trace.frames, snapshots, strict=True):
                self.assertAlmostEqual(record["Elapsed"], elapsed, places=6)
                self.assertAlmostEqual(frame.offset_ms / 1000.0, elapsed, places=8)

    def test_disk_io_and_finish_do_not_block_the_caller(self):
        entered, release = threading.Event(), threading.Event()

        class SlowStream(io.StringIO):
            def write(self, value):
                entered.set()
                if not release.wait(5):
                    raise OSError("test disk remained blocked")
                return super().write(value)

        with mock.patch.object(Path, "open", return_value=SlowStream()):
            writer = RawLogWriter(Path("drive.trc"), 1700000000)
            try:
                self.assertTrue(entered.wait(1))
                started = time.monotonic()
                writer.append(FrameRecord(0x123, b"\x01"), 0.1)
                writer.finish()
                self.assertLess(time.monotonic() - started, 0.1)
                self.assertFalse(writer.done.is_set())
            finally:
                release.set()
                self.assertTrue(writer.done.wait(5))
            self.assertEqual(writer.frames, 1)

    def test_disk_error_stops_raw_only_and_is_visible(self):
        with (
            mock.patch.object(Path, "open", side_effect=OSError("disk full")),
            self.assertLogs(RAW_LOG_LOGGER.name, level="ERROR"),
        ):
            capture = BusRecording()
            capture.start(Path("drive.trc"), 1700000000, 10)
            assert capture.writer is not None
            self.assertTrue(capture.writer.done.wait(2))
            stamped = capture.capture(FrameRecord(0x123, b"\x01", 1000, 10.1))
            assert stamped.recording_elapsed is not None
            self.assertAlmostEqual(stamped.recording_elapsed, 0.1)
            self.assertIn("TRC incomplete", capture.writer.status())
            self.assertIn("disk full", capture.writer.status())
            capture.stop()

    def test_backlog_exhaustion_is_reported_instead_of_silent_loss(self):
        entered, release = threading.Event(), threading.Event()

        def blocked_open(*_args, **_kwargs):
            entered.set()
            release.wait(5)
            return io.StringIO()

        with mock.patch.object(Path, "open", side_effect=blocked_open):
            writer = RawLogWriter(Path("drive.trc"), 1700000000, backlog=1)
            try:
                self.assertTrue(entered.wait(1))
                writer.append(FrameRecord(0x123, b""), 0.1)
                writer.append(FrameRecord(0x124, b""), 0.2)
                self.assertIn("backlog exhausted", writer.status())
            finally:
                with self.assertLogs(RAW_LOG_LOGGER.name, level="ERROR"):
                    release.set()
                    self.assertTrue(writer.done.wait(5))

    def test_existing_raw_file_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drive.trc"
            path.write_text("previous capture")
            with self.assertLogs(RAW_LOG_LOGGER.name, level="ERROR"):
                writer = RawLogWriter(path, 1700000000)
                self.assertTrue(writer.done.wait(2))
            self.assertEqual(path.read_text(), "previous capture")
            self.assertIn("TRC incomplete", writer.status())

    def test_a_retired_writer_failure_remains_visible_during_the_next_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = BusRecording()
            path = Path(directory) / "old.trc"
            path.write_text("previous capture")
            with self.assertLogs(RAW_LOG_LOGGER.name, level="ERROR"):
                capture.start(path, 1700000000, 10)
                assert capture.writer is not None
                self.assertTrue(capture.writer.done.wait(2))
            capture.stop()
            capture.start(Path(directory) / "new.trc", 1700000001, 11)
            try:
                self.assertIn("old.trc", capture.status())
                self.assertIn("TRC incomplete", capture.status())
                self.assertIn("new.trc", capture.status())
            finally:
                self.finish(capture)

    def test_capture_without_stamp_skips_copy_and_batches_large_burst(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "burst.trc"
            capture = BusRecording()
            capture.start(path, 1700000000.0, 10.0)
            total = 1200
            for idx in range(total):
                raw = FrameRecord(0x123, bytes([idx & 0xFF]) * 8, 100.0 + idx * 0.001, 10.1)
                returned = capture.capture(raw, stamp=False)
                self.assertIs(returned, raw)
            self.finish(capture)
            assert capture.writer is not None
            self.assertEqual(capture.writer.frames, total)
            trace = trc.load_trace(path)
            self.assertEqual(len(trace.frames), total)
            self.assertEqual(trace.frames[-1].data, bytes([(total - 1) & 0xFF]) * 8)
