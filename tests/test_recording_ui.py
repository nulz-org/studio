"""Recording failure reports and offline recovery without a GUI toolkit."""

import contextlib
import errno
import io
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

from nulz import app
from nulz.controller import DashboardController
from nulz.formats import mlvlg
from nulz.model import FrameRecord
from nulz.raw_log import BusRecording


class RecordingFailureControllerTest(unittest.TestCase):
    def make_controller(self):
        retained = Path("retained directory/.drive.mlg.unfinished.tmp")
        error = OSError(errno.ENOSPC, "disk full")
        recorder = types.SimpleNamespace(
            append=mock.Mock(side_effect=error),
            close=mock.Mock(side_effect=error),
            abort=mock.Mock(return_value=retained),
            close_error=None,
        )
        statuses = []
        states = []
        ctrl = DashboardController(
            model=cast("Any", object()),
            on_record_status=statuses.append,
            on_record_state=states.append,
        )
        ctrl.recorder = cast("Any", recorder)
        ctrl.recording_clock = cast(
            "Any", types.SimpleNamespace(elapsed=mock.Mock(return_value=0.1))
        )
        return ctrl, recorder, retained, statuses, states

    def test_append_error_reports_the_retained_path_and_stops_recording(self):
        ctrl, recorder, retained, statuses, _states = self.make_controller()
        with self.assertLogs(app.LOG.name, level="ERROR") as logs:
            ctrl.record_snapshot(None, 1.0)
        self.assertIsNone(ctrl.recorder)
        self.assertIsNone(ctrl.recording_clock)
        self.assertEqual(statuses[-1], f"MLG incomplete: {retained}")
        self.assertIn(str(retained), " ".join(logs.output))
        ctrl.record_snapshot(None, 2.0)
        recorder.append.assert_called_once()
        recorder.abort.assert_called_once()

    def test_finalize_error_reports_the_retained_path(self):
        ctrl, recorder, retained, statuses, _states = self.make_controller()
        with self.assertLogs(app.LOG.name, level="ERROR") as logs:
            ctrl.stop_recording()
        self.assertIsNone(ctrl.recorder)
        self.assertIsNone(ctrl.recording_clock)
        self.assertEqual(statuses[-1], f"MLG incomplete: {retained}")
        self.assertIn(str(retained), " ".join(logs.output))
        ctrl.stop_recording()
        recorder.close.assert_called_once()
        recorder.abort.assert_called_once()

    def test_stream_close_error_remains_visible(self):
        ctrl, recorder, retained, statuses, _states = self.make_controller()
        recorder.close_error = OSError(errno.EIO, "stream close failed")
        with self.assertLogs(app.LOG.name, level="ERROR") as logs:
            ctrl.stop_recording()
        self.assertIn("stream close failed", " ".join(logs.output))
        self.assertEqual(statuses[-1], f"MLG incomplete: {retained}")


class ReceiveClockControllerTest(unittest.TestCase):
    def test_ui_backlog_keeps_the_raw_timestamp_of_each_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = BusRecording()
            clock = capture.start(Path(directory) / "drive.trc", 1700000000, 10)
            try:
                capture.capture(FrameRecord(0x123, b"", 1000, 10.1))
                snapshot = capture.capture(FrameRecord(0x280, bytes(8), 1000.01, 10.1))
                capture.capture(FrameRecord(0x123, b"", 1000.02, 10.1))
                ctrl = DashboardController(
                    model=cast("Any", object()),
                )
                recorder = types.SimpleNamespace(append=mock.Mock())
                ctrl.recorder = cast("Any", recorder)
                ctrl.recording_clock = clock
                ctrl.record_snapshot(snapshot, 11.0)
                recorder.append.assert_called_once()
                self.assertAlmostEqual(recorder.append.call_args.args[1], 0.11)
            finally:
                capture.stop()
                assert capture.writer is not None
                self.assertTrue(capture.writer.done.wait(2))


class RecordingRecoveryCommandTest(unittest.TestCase):
    def test_recovers_a_prefix_without_launching_gui(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "retained.tmp"
            with source.open("wb") as stream:
                writer = mlvlg.StreamWriter(stream, (mlvlg.FieldSpec("Probe"),), 123)
                writer.write((100,), 0.0)
                stream.write(b"\x00\x01\x00")
            original = source.read_bytes()
            output = Path(directory) / "recovered.mlg"
            stdout = io.StringIO()
            with (
                mock.patch.object(app, "_launch_qt") as launch_qt,
                contextlib.redirect_stdout(stdout),
                self.assertLogs(app.LOG.name),
            ):
                status = app.main(
                    [
                        "--recover-recording",
                        str(source),
                        "--recovery-output",
                        str(output),
                        "--no-log-file",
                    ]
                )
            self.assertEqual(status, 0)
            launch_qt.assert_not_called()
            self.assertEqual(mlvlg.validate_mlg(output).data_records, 1)
            self.assertEqual(source.read_bytes(), original)
            self.assertIn("Recovered prefix", stdout.getvalue())
            self.assertIn("3 damaged trailing bytes excluded", stdout.getvalue())
            self.assertIn(str(source), stdout.getvalue())

    def test_requires_both_recovery_paths(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            app.main(["--recover-recording", "retained.tmp", "--no-log-file"])
        self.assertEqual(error.exception.code, 2)

    def test_recovery_cannot_start_live_recording(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            app.main(
                [
                    "--recover-recording",
                    "retained.tmp",
                    "--recovery-output",
                    "recovered.mlg",
                    "--record",
                    "live.mlg",
                    "--no-log-file",
                ]
            )
        self.assertEqual(error.exception.code, 2)

    def test_recovery_rejects_diagnostic_modes_before_hardware_or_gui(self):
        for option in ("--pcan-driver-check", "--smoke-test"):
            with self.subTest(option=option), mock.patch.object(app, "_launch_qt") as launch_qt:
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    app.main(
                        [
                            "--recover-recording",
                            "retained.tmp",
                            "--recovery-output",
                            "recovered.mlg",
                            option,
                            "--no-log-file",
                        ]
                    )
                self.assertEqual(error.exception.code, 2)
                launch_qt.assert_not_called()
