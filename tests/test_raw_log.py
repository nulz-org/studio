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
from nulz.controller_types import SystemClock
from nulz.formats import mlvlg, trc
from nulz.model import FrameClock, FrameRecord, TelemetryModel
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

    def test_timestamp_source_owner_fencing_prevents_retiring_worker_clobber(self):
        capture = BusRecording()
        owner1 = object()
        owner2 = object()
        owner3 = object()
        clk1 = lambda: 10.0  # noqa: E731
        clk2 = lambda: 20.0  # noqa: E731

        capture.set_timestamp_source("sm2_old", owner=owner1, monotonic_clock=clk1)
        self.assertEqual(capture._timestamp_source, "sm2_old")
        self.assertIs(capture._monotonic_clock, clk1)

        # New transport claims ownership before old worker finishes closing.
        capture.set_timestamp_source("sm2_new", owner=owner2, monotonic_clock=clk2)
        capture.clear_timestamp_source(owner=owner1)
        self.assertEqual(capture._timestamp_source, "sm2_new")
        self.assertIs(capture._monotonic_clock, clk2)

        # Switching to a transport with no custom source/clock clears stale SM2 metadata.
        capture.set_timestamp_source(None, owner=owner3)
        self.assertIsNone(capture._timestamp_source)
        self.assertIsNone(capture._monotonic_clock)
        capture.clear_timestamp_source(owner=owner2)
        self.assertIs(capture._timestamp_source_owner, owner3)
        capture.clear_timestamp_source(owner=owner3)
        self.assertIsNone(capture._timestamp_source_owner)

    def test_monotonic_now_aligns_system_clock_with_transport_clock_and_preserves_fake_clock(self):
        capture = BusRecording()
        sm2_now = [100.002]
        owner = object()
        capture.set_timestamp_source(
            "host_monotonic",
            owner=owner,
            monotonic_clock=lambda: sm2_now[0],
        )

        # Even if raw time.monotonic() jumped ahead by a 15.625 ms Windows tick,
        # SystemClock samples the active SM2 clock so post-start frames are not dropped.
        with mock.patch("nulz.controller_types.time.monotonic", return_value=100.015625):
            started = capture.monotonic_now(SystemClock())
        self.assertAlmostEqual(started, 100.002)

        frame_clock = FrameClock(started)
        self.assertIsNone(
            frame_clock.elapsed(
                FrameRecord(0x180, b"\x00", timestamp=1700000000.001, received_monotonic=100.001)
            )
        )
        elapsed = frame_clock.elapsed(
            FrameRecord(0x180, b"\x01", timestamp=1700000000.003, received_monotonic=100.003)
        )
        assert elapsed is not None
        self.assertAlmostEqual(elapsed, 0.001, places=6)

        class _FakeClock:
            def monotonic(self) -> float:
                return 555.0

        self.assertAlmostEqual(capture.monotonic_now(_FakeClock()), 555.0)
        capture.clear_timestamp_source(owner=owner)
        with mock.patch("nulz.controller_types.time.monotonic", return_value=100.015625):
            self.assertAlmostEqual(capture.monotonic_now(SystemClock()), 100.015625)

    def test_run_transport_retiring_worker_does_not_clobber_active_timestamp_source(self):
        from nulz import sources
        from nulz.transport.base import (
            TransportCapabilities,
            TransportConfig,
            TransportConnection,
            TransportProvider,
            TransportRegistry,
        )

        old_in_recv = threading.Event()
        release_old_recv = threading.Event()
        new_connected = threading.Event()
        new_clock = lambda: 777.0  # noqa: E731

        class _Conn(TransportConnection):
            def __init__(self, cfg: TransportConfig, label: str, *, is_old: bool) -> None:
                super().__init__(cfg)
                self.timestamp_source = label
                self.monotonic_clock = (lambda: 111.0) if is_old else new_clock
                self._is_old = is_old

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
                if self._is_old:
                    old_in_recv.set()
                    release_old_recv.wait(timeout=3.0)
                    return None
                new_connected.set()
                time.sleep(min(0.01, max(0.0, timeout_s)))
                return None

            def send_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                is_remote_frame: bool = False,
                timeout_s: float = 0.1,
            ) -> None:
                del can_id, data, is_extended_id, is_remote_frame, timeout_s

        class _Prov(TransportProvider):
            provider_id = "mock_race"
            display_name = "Mock Race"
            capabilities = TransportCapabilities(can_frames=True)
            supported_protocols = ("can",)

            def live_can_interfaces(self) -> tuple[str, ...]:
                return ("can",)

            def list_devices(self) -> list[object]:
                return []

            def open(self, config: TransportConfig) -> TransportConnection:
                conn = _Conn(config, f"src_{config.channel}", is_old=(config.channel == "old"))
                conn.open()
                return conn

        reg = TransportRegistry()
        reg.register(_Prov())
        capture = BusRecording()
        stop_old = threading.Event()
        stop_new = threading.Event()
        cfg_old = sources.PcanConfiguration(
            channel="old", bitrate=500_000, provider_id="mock_race", interface="can", protocol="can"
        )
        cfg_new = sources.PcanConfiguration(
            channel="new", bitrate=500_000, provider_id="mock_race", interface="can", protocol="can"
        )
        t_old = threading.Thread(
            target=sources._run_transport,
            args=(cfg_old, stop_old, lambda _e: None, None, capture.capture),
            kwargs={"registry": reg},
            daemon=True,
        )
        t_new = threading.Thread(
            target=sources._run_transport,
            args=(cfg_new, stop_new, lambda _e: None, None, capture.capture),
            kwargs={"registry": reg},
            daemon=True,
        )
        try:
            t_old.start()
            self.assertTrue(old_in_recv.wait(timeout=2.0))
            self.assertEqual(capture._timestamp_source, "src_old")

            # Retiring worker is still blocked in recv_frame while new worker starts and claims
            # ownership; releasing old worker runs its finally clear_timestamp_source().
            stop_old.set()
            t_new.start()
            self.assertTrue(new_connected.wait(timeout=2.0))
            self.assertEqual(capture._timestamp_source, "src_new")

            release_old_recv.set()
            t_old.join(timeout=2.0)
            self.assertEqual(capture._timestamp_source, "src_new")
            self.assertAlmostEqual(capture.monotonic_now(SystemClock()), 777.0)

            # Already-stopped worker opening late does not overwrite active worker.
            stop_late = threading.Event()
            stop_late.set()
            sources._run_transport(
                cfg_old, stop_late, lambda _e: None, None, capture.capture, registry=reg
            )
            self.assertEqual(capture._timestamp_source, "src_new")

            stop_new.set()
            t_new.join(timeout=2.0)
            self.assertIsNone(capture._timestamp_source)
        finally:
            stop_old.set()
            release_old_recv.set()
            stop_new.set()
            if t_old.is_alive():
                t_old.join(timeout=2.0)
            if t_new.is_alive():
                t_new.join(timeout=2.0)

    def test_row_and_bus_recording_emit_tx_direction_without_perturbing_hw_clock(self):
        self.assertIn(
            " Tx 06FF 2 AA BB\n", row(1, 0.015, FrameRecord(0x6FF, b"\xaa\xbb", is_tx=True))
        )
        self.assertIn(
            " Tx 18DAF110 3 02 22 11\n",
            row(
                2, 0.020, FrameRecord(0x18DAF110, b"\x02\x22\x11", is_extended_id=True, is_tx=True)
            ),
        )
        self.assertIn(
            " Tx 0321 4 RTR\n",
            row(3, 0.025, FrameRecord(0x321, b"", is_remote_frame=True, dlc=4, is_tx=True)),
        )
        self.assertIn(
            " Error 00000008 4 01 02 03 04 ",
            row(
                4, 0.030, FrameRecord(0x0008, b"\x01\x02\x03\x04", is_error_frame=True, is_tx=True)
            ),
        )
        self.assertIn(" Rx 06FE 1 55\n", row(5, 0.035, FrameRecord(0x6FE, b"\x55")))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mixed_rx_tx.trc"
            capture = BusRecording()
            capture.start(path, 1_700_000_000.0, 500.0)

            # Pre-start TX frame must be ignored just like pre-start RX frames.
            pre_tx = capture.capture(
                FrameRecord(
                    0x6FF, b"\x00" * 8, timestamp=None, received_monotonic=499.9, is_tx=True
                )
            )
            self.assertIsNone(pre_tx.recording_elapsed)
            self.assertTrue(pre_tx.is_tx)

            # Interleave RX frames with Unix-epoch hardware timestamps and host TX frames
            # carrying only monotonic received_monotonic (timestamp=None).
            rx1 = capture.capture(
                FrameRecord(
                    0x6F0, b"\x11" * 8, timestamp=1_700_000_000.100, received_monotonic=500.100
                )
            )
            tx1 = capture.capture(
                FrameRecord(
                    0x6FF,
                    bytes.fromhex("01 02 03 04 05 06 07 08"),
                    timestamp=None,
                    received_monotonic=500.150,
                    is_tx=True,
                )
            )
            rx2 = capture.capture(
                FrameRecord(
                    0x6FE, b"\xaa" * 8, timestamp=1_700_000_000.180, received_monotonic=500.181
                )
            )
            tx_ext = capture.capture(
                FrameRecord(
                    0x18DAF110,
                    b"\x02\x22\xf1\x90",
                    timestamp=None,
                    received_monotonic=500.220,
                    is_extended_id=True,
                    is_tx=True,
                )
            )
            tx_rtr = capture.capture(
                FrameRecord(
                    0x321,
                    b"",
                    timestamp=None,
                    received_monotonic=500.250,
                    is_remote_frame=True,
                    dlc=0,
                    is_tx=True,
                )
            )
            self.finish(capture)

            self.assertFalse(rx1.is_tx)
            self.assertTrue(tx1.is_tx)
            self.assertTrue(tx_ext.is_tx)
            self.assertTrue(tx_rtr.is_tx)
            # Hardware RX timestamp origin stayed intact across TX frames (0.180, not 0.181).
            assert rx2.recording_elapsed is not None
            self.assertAlmostEqual(rx2.recording_elapsed, 0.180, places=6)

            trace = trc.load_trace(path)
            self.assertEqual(
                [(f.direction, f.can_id, f.extended, f.remote) for f in trace.frames],
                [
                    ("Rx", 0x6F0, False, False),
                    ("Tx", 0x6FF, False, False),
                    ("Rx", 0x6FE, False, False),
                    ("Tx", 0x18DAF110, True, False),
                    ("Tx", 0x321, False, True),
                ],
            )
            offsets = [f.offset_ms for f in trace.frames]
            self.assertEqual(offsets, sorted(offsets))
            self.assertAlmostEqual(offsets[0], 100.0, places=3)
            self.assertAlmostEqual(offsets[1], 150.0, places=3)
            self.assertAlmostEqual(offsets[2], 180.0, places=3)
            # rx2 established a -1 ms hardware-to-monotonic offset (180 ms vs 181 ms);
            # subsequent TX frames track the hardware clock domain at 219 ms and 249 ms.
            self.assertAlmostEqual(offsets[3], 219.0, places=3)
            self.assertAlmostEqual(offsets[4], 249.0, places=3)

    def test_source_capture_records_live_tx_frames_to_trc_with_transport_clock_and_roundtrips(self):
        from nulz import controller as dashboard_controller
        from nulz import excerpt, raw_bus, replay, settings, sources
        from nulz.inbox import Inbox
        from nulz.plugins import create_plugin_host
        from nulz.transport.base import (
            TransportCapabilities,
            TransportConfig,
            TransportConnection,
            TransportProvider,
        )

        # Transport uses a dedicated monotonic clock offset from real time.monotonic()
        # (like SM2 high-res clock on Windows) to verify TX pacing and BusRecording stay aligned.
        fake_now = [250.000]
        sent_frames: list[tuple[int, bytes, bool, bool]] = []
        tx_done = threading.Event()

        class _LoopbackConn(TransportConnection):
            timestamp_source = "test_transport_clock"

            @property
            def monotonic_clock(self):
                return lambda: fake_now[0]

            def __init__(self, cfg: TransportConfig) -> None:
                super().__init__(cfg)
                self._rx_queue: list[FrameRecord] = []

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
                if self._rx_queue:
                    return self._rx_queue.pop(0)
                if len(sent_frames) >= 5:
                    tx_done.set()
                time.sleep(min(0.005, max(0.0, timeout_s)))
                return None

            def send_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                is_remote_frame: bool = False,
                timeout_s: float = 0.1,
            ) -> None:
                del timeout_s
                fake_now[0] += 0.010
                sent_frames.append((can_id, data, is_extended_id, is_remote_frame))
                if can_id == 0x6FF:
                    self._rx_queue.append(
                        FrameRecord(
                            0x6FE,
                            b"\x01\x00\x00\x00\x00\x00\x00\x00",
                            timestamp=1_700_000_000.0 + (fake_now[0] - 250.0) + 0.002,
                            received_monotonic=fake_now[0] + 0.002,
                        )
                    )
                elif can_id == 0x745:
                    self._rx_queue.append(
                        FrameRecord(
                            0x74D,
                            bytes.fromhex("02 62 F1 89 00 00 00 00"),
                            timestamp=1_700_000_000.0 + (fake_now[0] - 250.0) + 0.003,
                            received_monotonic=fake_now[0] + 0.003,
                        )
                    )

        class _LoopbackProv(TransportProvider):
            provider_id = "mock_tx_trc"
            display_name = "Mock TX TRC"
            capabilities = TransportCapabilities(can_frames=True, raw_tx=True)
            supported_protocols = ("can",)

            def live_can_interfaces(self) -> tuple[str, ...]:
                return ("can",)

            def list_devices(self) -> list[object]:
                return []

            def open(self, config: TransportConfig) -> TransportConnection:
                conn = _LoopbackConn(config)
                conn.open()
                return conn

        host = create_plugin_host(include_entry_points=False, plugin_dirs=())
        host.transports.register(_LoopbackProv())
        ctrl = dashboard_controller.DashboardController(
            settings=settings.Settings(record_trc=True),
            inbox=Inbox(),
            plugin_host=host,
        )
        rx_listener_ids: list[int] = []
        ctrl.add_can_rx_listener(None, lambda cid, _data: rx_listener_ids.append(cid))
        try:
            with tempfile.TemporaryDirectory() as directory:
                mlg_path = Path(directory) / "session.mlg"
                trc_path = mlg_path.with_suffix(".trc")
                self.assertTrue(ctrl.start_pcan("ch0", provider_id="mock_tx_trc", interface="can"))
                deadline = time.monotonic() + 3.0
                while ctrl.source_state != "connected" and time.monotonic() < deadline:
                    ctrl.pump()
                    time.sleep(0.005)
                self.assertEqual(ctrl.source_state, "connected")

                # Start recording before transmitting; SystemClock samples fake_now (250.000).
                self.assertTrue(ctrl.start_recording(mlg_path))
                fake_now[0] += 0.005
                self.assertTrue(
                    ctrl.send_can_frame(0x6FF, bytes.fromhex("10 01 02 03 04 05 06 07"))
                )
                self.assertTrue(
                    ctrl.send_can_batch(
                        0x6FF,
                        (bytes.fromhex("20 01 02 03 04 05 06 07"),),
                        command="dynamic_watch",
                    )
                )
                ok_raw, _detail, _req_id = ctrl.submit_raw_can_frames(
                    [
                        (0x745, bytes.fromhex("03 22 F1 89 00 00 00 00"), False, False, 0.0),
                        (0x18DAF110, bytes.fromhex("02 10 03"), True, False, 0.0),
                        (0x321, b"", False, True, 0.0),
                    ]
                )
                self.assertTrue(ok_raw)
                self.assertTrue(tx_done.wait(timeout=3.0))

                # Give RX replies one short poll slice to arrive and be captured.
                wait_until = time.monotonic() + 2.0
                while len(rx_listener_ids) < 3 and time.monotonic() < wait_until:
                    ctrl.pump()
                    time.sleep(0.005)

                # Stale capture generation must not record TX into bus_recording or monitor.
                stale_capture = ctrl.source_capture()
                ctrl.generation += 1
                stale_capture.record_tx(
                    sources.ControlRequest("raw_tx", 0x7E0, b"\x02\x3e\x00"),
                    fake_now[0] + 0.050,
                )

                ctrl.stop_recording()
                ctrl.stop_source()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))

                # TX frames must never fire CAN RX listeners.
                self.assertEqual(sorted(rx_listener_ids), [0x6FE, 0x6FE, 0x74D])

                # 1) TRC parser round-trip
                trace = trc.load_trace(trc_path)
                tx_frames = [f for f in trace.frames if f.direction == "Tx"]
                rx_frames = [f for f in trace.frames if f.direction == "Rx"]
                self.assertEqual(
                    [(f.can_id, f.extended, f.remote) for f in tx_frames],
                    [
                        (0x6FF, False, False),
                        (0x6FF, False, False),
                        (0x745, False, False),
                        (0x18DAF110, True, False),
                        (0x321, False, True),
                    ],
                )
                self.assertEqual([f.can_id for f in rx_frames], [0x6FE, 0x6FE, 0x74D])
                self.assertNotIn(0x7E0, [f.can_id for f in trace.frames])
                offsets = [f.offset_ms for f in trace.frames]
                self.assertEqual(offsets, sorted(offsets))
                self.assertGreater(offsets[0], 0.0)

                # 2) Replay FrameTimeline round-trip preserves is_tx, is_extended_id, and RTR
                timeline = replay.load_timeline(trc_path)
                assert isinstance(timeline, replay.FrameTimeline)
                replayed = [timeline.item(idx) for idx in range(len(timeline))]
                self.assertEqual(
                    [
                        (fr.is_tx, fr.arbitration_id, fr.is_extended_id, fr.is_remote_frame)
                        for fr in replayed
                    ],
                    [(f.direction == "Tx", f.can_id, f.extended, f.remote) for f in trace.frames],
                )

                # 3) Replay raw bus query reads in-memory FrameTimeline directly without
                # re-parsing the TRC file from disk, preserving both Tx and RTR frames.
                with mock.patch(
                    "nulz.formats.trc.iter_records",
                    side_effect=AssertionError("FrameTimeline query must not re-read TRC disk"),
                ):
                    q_tx = raw_bus.query_replay_raw_bus(timeline, mode="frames", direction="tx")
                self.assertEqual(q_tx["matched_count"], 5)
                self.assertTrue(all(item["dir"] == "tx" for item in q_tx["frames"]))
                self.assertTrue(any(item["rtr"] for item in q_tx["frames"]))
                mem_tl = replay.FrameTimeline(
                    Path(directory) / "missing.trc",
                    "TRC",
                    timeline.times,
                    timeline.ids,
                    timeline.flags,
                    timeline.payloads,
                )
                q_mem_tx = raw_bus.query_replay_raw_bus(mem_tl, mode="frames", direction="tx")
                self.assertEqual(q_mem_tx["matched_count"], 5)
                self.assertTrue(all(item["dir"] == "tx" for item in q_mem_tx["frames"]))
                self.assertTrue(any(item["rtr"] for item in q_mem_tx["frames"]))

                # 4) Excerpt preserves Tx rows cleanly.
                cut_path = Path(directory) / "cut.trc"
                saved = excerpt.save_excerpt(timeline, 0.0, timeline.duration + 1.0, cut_path)
                self.assertEqual(saved.records, len(trace.frames))
                cut_trace = trc.load_trace(cut_path)
                self.assertEqual(
                    [(f.direction, f.can_id, f.remote) for f in cut_trace.frames],
                    [(f.direction, f.can_id, f.remote) for f in trace.frames],
                )
        finally:
            ctrl.close(timeout=5.0)

    def test_calibration_followup_tx_frames_are_recorded_to_trc(self):
        from nulz import controller as dashboard_controller
        from nulz import settings, sources
        from nulz.inbox import Inbox
        from nulz.plugins import create_plugin_host
        from nulz.transport.base import (
            TransportCapabilities,
            TransportConfig,
            TransportConnection,
            TransportProvider,
        )

        fake_now = [100.0]
        done = threading.Event()

        class _CalConn(TransportConnection):
            @property
            def monotonic_clock(self):
                return lambda: fake_now[0]

            def __init__(self, cfg: TransportConfig) -> None:
                super().__init__(cfg)
                self._rx: list[FrameRecord] = []

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
                if self._rx:
                    return self._rx.pop(0)
                time.sleep(min(0.005, max(0.0, timeout_s)))
                return None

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
                fake_now[0] += 0.010
                if can_id == 0x7E0 and data == sources.CALIBRATION_REQUEST:
                    self._rx.append(
                        FrameRecord(
                            0x7E8,
                            bytes.fromhex("03 7F 09 11 00 00 00 00"),
                            timestamp=fake_now[0] + 0.002,
                            received_monotonic=fake_now[0] + 0.002,
                        )
                    )
                elif can_id == 0x7E0 and data == sources.UDS_SWVER_REQUEST:
                    self._rx.append(
                        FrameRecord(
                            0x7E8,
                            bytes.fromhex("10 0B 62 F1 89 53 57 2D"),
                            timestamp=fake_now[0] + 0.002,
                            received_monotonic=fake_now[0] + 0.002,
                        )
                    )
                elif can_id == 0x7E0 and data == sources.CALIBRATION_FLOW_CONTROL:
                    self._rx.append(
                        FrameRecord(
                            0x7E8,
                            bytes.fromhex("21 32 30 32 36 41 00 00"),
                            timestamp=fake_now[0] + 0.002,
                            received_monotonic=fake_now[0] + 0.002,
                        )
                    )
                    done.set()

        class _CalProv(TransportProvider):
            provider_id = "mock_cal_tx"
            display_name = "Mock Cal TX"
            capabilities = TransportCapabilities(can_frames=True, raw_tx=True)
            supported_protocols = ("can",)

            def live_can_interfaces(self) -> tuple[str, ...]:
                return ("can",)

            def list_devices(self) -> list[object]:
                return []

            def open(self, config: TransportConfig) -> TransportConnection:
                conn = _CalConn(config)
                conn.open()
                return conn

        host = create_plugin_host(include_entry_points=False, plugin_dirs=())
        host.transports.register(_CalProv())
        ctrl = dashboard_controller.DashboardController(
            settings=settings.Settings(record_trc=True),
            inbox=Inbox(),
            plugin_host=host,
        )
        try:
            with tempfile.TemporaryDirectory() as directory:
                mlg_path = Path(directory) / "cal.mlg"
                trc_path = mlg_path.with_suffix(".trc")
                self.assertTrue(ctrl.start_pcan("ch0", provider_id="mock_cal_tx", interface="can"))
                deadline = time.monotonic() + 3.0
                while ctrl.source_state != "connected" and time.monotonic() < deadline:
                    ctrl.pump()
                    time.sleep(0.005)
                self.assertEqual(ctrl.source_state, "connected")
                self.assertTrue(ctrl.start_recording(mlg_path))
                fake_now[0] += 0.005
                self.assertTrue(
                    ctrl.send_can_frame(
                        0x7E0,
                        sources.CALIBRATION_REQUEST,
                        command=sources.IDENTIFY_ECU,
                    )
                )
                self.assertTrue(done.wait(timeout=3.0))
                wait_until = time.monotonic() + 2.0
                while (
                    len(ctrl.raw_bus_monitor.snapshot_frames()["frames"]) < 6
                    and time.monotonic() < wait_until
                ):
                    ctrl.pump()
                    time.sleep(0.005)
                mon_frames = ctrl.raw_bus_monitor.snapshot_frames()["frames"]
                expected_seq = [
                    ("Tx", 0x7E0, sources.CALIBRATION_REQUEST),
                    ("Rx", 0x7E8, bytes.fromhex("03 7F 09 11 00 00 00 00")),
                    ("Tx", 0x7E0, sources.UDS_SWVER_REQUEST),
                    ("Rx", 0x7E8, bytes.fromhex("10 0B 62 F1 89 53 57 2D")),
                    ("Tx", 0x7E0, sources.CALIBRATION_FLOW_CONTROL),
                    ("Rx", 0x7E8, bytes.fromhex("21 32 30 32 36 41 00 00")),
                ]
                self.assertEqual(
                    [(f["seq"], f["dir"], f["can_id"]) for f in mon_frames],
                    [(i + 1, d.lower(), cid) for i, (d, cid, _data) in enumerate(expected_seq)],
                )
                mon_ts = [f["ts"] for f in mon_frames]
                self.assertEqual(mon_ts, sorted(mon_ts))
                self.assertAlmostEqual(mon_ts[0], 100.015, places=3)
                self.assertAlmostEqual(mon_ts[1], 100.017, places=3)
                self.assertAlmostEqual(mon_ts[2], 100.025, places=3)
                self.assertAlmostEqual(mon_ts[3], 100.027, places=3)
                self.assertAlmostEqual(mon_ts[4], 100.035, places=3)
                self.assertAlmostEqual(mon_ts[5], 100.037, places=3)

                ctrl.stop_recording()
                ctrl.stop_source()
                self.assertTrue(ctrl.drain_until_idle(timeout=5.0))

                trace = trc.load_trace(trc_path)
                self.assertEqual(
                    [(f.direction, f.can_id, f.data) for f in trace.frames],
                    expected_seq,
                )
                offsets = [f.offset_ms for f in trace.frames]
                for got, want in zip(offsets, (15.0, 17.0, 25.0, 27.0, 35.0, 37.0), strict=True):
                    self.assertAlmostEqual(got, want, places=3)
        finally:
            ctrl.close(timeout=5.0)
