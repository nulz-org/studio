"""Toolkit-free unit tests for DashboardController transport, STREAM/AUTO, and PAGE."""

from __future__ import annotations

from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from tools.can_dashboard import controller as dashboard_controller
from tools.can_dashboard import model, replay, settings as dashboard_settings, sources
from tools.can_dashboard.inbox import Inbox, Origin
from tools.logs import can_telemetry


class FakeClock:
    def __init__(self, monotonic: float = 100.0, wall_time: float = 1700000000.0) -> None:
        self._monotonic = monotonic
        self._wall_time = wall_time
        self._stamp = "2026-11-30_10-00-00"

    def advance(self, seconds: float) -> float:
        self._monotonic += seconds
        self._wall_time += seconds
        return self._monotonic

    def monotonic(self) -> float:
        return self._monotonic

    def wall_time(self) -> float:
        return self._wall_time

    def strftime(self, _fmt: str) -> str:
        return self._stamp


class ControllerTransportAndPageTest(unittest.TestCase):
    def make_controller(self, *, clock: FakeClock | None = None):
        used_clock = FakeClock() if clock is None else clock
        source_statuses = []
        control_statuses = []
        stream_commands = []
        ctrl = dashboard_controller.DashboardController(
            model=model.DashboardModel("tuning", 0x6F0, 1),
            configurations=can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
            settings=dashboard_settings.Settings(),
            inbox=Inbox(used_clock),
            clock=used_clock,
            on_source_status=lambda state, detail: source_statuses.append((state, detail)),
            on_control_status=control_statuses.append,
            on_stream_command=stream_commands.append,
        )
        ctrl.generation = 1
        return ctrl, used_clock, source_statuses, control_statuses, stream_commands

    def test_pump_initializes_frame_clock_on_connected_and_flips_stream_on_sent(self):
        ctrl, clock, source_statuses, control_statuses, stream_commands = self.make_controller()
        emit = ctrl.allocate_source_port()
        emit(sources.SourceStatus("connected", "PCAN_USBBUS1"))
        emit(sources.ControlStatus("sent", "telemetry START sent on 0x6F1", "start"))

        self.assertFalse(ctrl.pump())
        self.assertEqual(source_statuses, [("connected", "PCAN_USBBUS1")])
        self.assertIsNotNone(ctrl.model.clock)
        self.assertEqual(ctrl.model.clock.started, clock.monotonic())
        self.assertEqual(ctrl.stream_command, "stop")
        self.assertEqual(stream_commands, ["stop"])
        self.assertEqual(control_statuses[-1], "Control: telemetry START sent on 0x6F1")

    def test_autostart_face_tracks_enabled_and_saved_bits(self):
        ctrl, _clock, _src, _ctl, _stream = self.make_controller()
        ctrl.control_requests = queue.Queue(maxsize=8)
        ctrl.worker = types.SimpleNamespace(is_alive=lambda: True)
        ctrl.control_active = True

        self.assertEqual(ctrl.autostart_face(), ("AUTO", False))
        self.assertTrue(ctrl.toggle_autostart())
        self.assertEqual(ctrl.control_requests.get_nowait().command, "autostart_on")
        self.assertTrue(ctrl.toggle_autostart())
        self.assertEqual(ctrl.control_requests.get_nowait().command, "autostart_off")

        ctrl.model.schema_verified = True
        ctrl.model.raw["telemetry_status"] = 0x10
        self.assertEqual(ctrl.autostart_face(), ("AUTO...", True))

        ctrl.model.raw["telemetry_status"] = 0x30
        self.assertEqual(ctrl.autostart_face(), ("AUTO ON", True))

        ctrl.model.raw["telemetry_status"] = 0x20
        self.assertEqual(ctrl.autostart_face(), ("AUTO OFF", False))

        ctrl.model.raw["telemetry_status"] = 0x00
        self.assertEqual(ctrl.autostart_face(), ("AUTO...", False))

    def test_start_pcan_rejects_empty_channel_after_stopping_previous_source(self):
        ctrl, _clock, source_statuses, _ctl, _stream = self.make_controller()
        stop_recording = mock.Mock()
        clear_player = mock.Mock()

        started = ctrl.start_pcan(
            "   ",
            "0x6F0",
            listen_only=False,
            on_stop_recording=stop_recording,
            on_clear_player=clear_player,
        )
        self.assertFalse(started)
        stop_recording.assert_called_once_with()
        clear_player.assert_called_once_with()
        self.assertEqual(source_statuses[-1], ("error", "PCAN channel is empty"))

    def test_pump_processes_demo_frames_and_page_echo_with_fake_clock(self):
        ctrl, clock, _src, control_statuses, _stream = self.make_controller()
        ctrl.control_requests = queue.Queue(maxsize=dashboard_controller.CONTROL_QUEUE_SIZE)
        ctrl.worker = types.SimpleNamespace(is_alive=lambda: True)
        ctrl.control_active = True
        ctrl.demo_source = True
        generator = model.DemoGenerator()
        emit = ctrl.allocate_source_port()

        self.assertTrue(ctrl.send_page_configuration(3))
        deadline = ctrl.page_request.deadline
        self.assertEqual(ctrl.page_echo(clock.monotonic()), "waiting")

        recorded = []
        published = []
        for tick in range(1, 20):
            now = clock.advance(model.BASE_TICK_SECONDS)
            sources._demo_control(generator, ctrl.control_requests, emit)
            for frame in generator.group(tick, now):
                emit(frame)
            ctrl.pump(
                on_record_snapshot=lambda frame, ts: recorded.append((frame, ts)),
                on_publish_feed=published.append,
            )

        self.assertGreater(len(recorded), 0)
        self.assertGreater(len(published), 0)
        self.assertEqual(ctrl.page_echo(deadline + 1.0), "confirmed")
        ctrl.report_page_echo(deadline + 1.0)
        self.assertEqual(
            control_statuses[-1],
            "Control: page configuration Rolling Launch regulator echoed",
        )
        self.assertEqual(ctrl.page_memory, 3)

    def test_pump_preserves_queue_tail_when_frame_processing_raises(self):
        ctrl, _clock, _src, _ctl, _stream = self.make_controller()
        ctrl.model = types.SimpleNamespace(
            process_frame=mock.Mock(side_effect=[ValueError("bad frame"), None])
        )
        port = ctrl.allocate_source_port()
        port.post(model.FrameRecord(0x6F0, bytes(8), 1.0))
        port.post(model.FrameRecord(0x6F0, bytes(8), 2.0))

        with self.assertRaisesRegex(ValueError, "bad frame"):
            ctrl.pump()

        self.assertEqual(ctrl.inbox.try_stats().pending_frames, 1)
        ctrl.pump()
        self.assertEqual(ctrl.inbox.try_stats().pending_frames, 0)
        self.assertEqual(ctrl.model.process_frame.call_count, 2)


class ControllerSessionsAndSnapshotTest(unittest.TestCase):
    @staticmethod
    def _write_speed_trace(path: Path, speeds=(0.0, 10.0, 20.0, 30.0, 40.0, 50.0)) -> Path:
        lines = [";$FILEVERSION=1.1", ";$STARTTIME=46250.0", ";"]
        for number, kmh in enumerate(speeds, start=1):
            raw = round(kmh * 100)
            payload = f"00 00 00 00 {raw >> 8:02X} {raw & 0xFF:02X} 00 00"
            lines.append(
                f"{number:6d}) {number * 100.0:11.1f}  Rx         0280  8  {payload}"
            )
        path.write_text("\n".join(lines) + "\n", encoding="ascii")
        return path

    def test_snapshot_status_precedence_and_hero_history_sampling(self):
        clock = FakeClock(monotonic=10.0)
        ctrl = dashboard_controller.DashboardController(
            clock=clock,
            settings=dashboard_settings.Settings(hero=("rpm",)),
            configurations=can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
        )
        self.assertEqual(ctrl.snapshot().status.label, "STOPPED")

        ctrl.set_source_status("connected", "PCAN_USBBUS1")
        self.assertEqual(ctrl.snapshot().status.label, "WAITING FOR 0x6F0")

        generator = model.DemoGenerator()
        for frame in generator.stock_context(4, 10.0) + generator.group(4, 10.0):
            ctrl.model.process_frame(frame, now=10.0)
        view_live = ctrl.snapshot(10.1)
        self.assertEqual(view_live.status.label, "LIVE")
        self.assertTrue(view_live.new_group)
        self.assertEqual(len(view_live.series_for("rpm")), 1)

        view_same_group = ctrl.snapshot(10.2)
        self.assertFalse(view_same_group.new_group)
        self.assertEqual(len(view_same_group.series_for("rpm")), 1)

        view_stale = ctrl.snapshot(11.0)
        self.assertTrue(view_stale.status.label.startswith("STALE "))
        self.assertEqual(view_stale.status.role, "red")

        ctrl.set_source_status("error", "bus off")
        self.assertEqual(ctrl.snapshot(11.0).status.label, "ERROR")

    def test_replay_lifecycle_seek_loop_and_save_excerpt_headless(self):
        clock = FakeClock(monotonic=50.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trace = self._write_speed_trace(root / "drive.trc")
            ctrl = dashboard_controller.DashboardController(clock=clock)
            timeline = replay.load_timeline(trace, ctrl.model.can_id)
            ctrl.open_replay(timeline)
            self.assertTrue(ctrl.source_is_active())
            self.assertEqual(ctrl.snapshot(50.0).status.label, "WAITING FOR 0x6F0")

            ctrl.toggle_play()
            self.assertEqual(ctrl.snapshot(50.0).status.label, "PAUSED")

            ctrl.replay_seek(0.2)
            ctrl.toggle_loop_in()
            ctrl.replay_seek(0.4)
            ctrl.toggle_loop_out()
            excerpt_path = root / "loop.trc"
            self.assertTrue(ctrl.save_loop(excerpt_path))
            self.assertEqual(ctrl.replay_note, "saved loop.trc")
            self.assertFalse(ctrl.save_loop(excerpt_path))
            self.assertIn("already exists", ctrl.replay_note)

            saved = replay.load_timeline(excerpt_path, ctrl.model.can_id)
            self.assertEqual(list(saved.times), [0.0, 0.1, 0.2])

            ctrl.close()
            self.assertIsNone(ctrl.player)

    def test_recording_preflight_checks_trc_collision_before_mlg_overwrite(self):
        clock = FakeClock(monotonic=20.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / "settings.json"
            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                settings_path=settings_path,
            )
            mlg = root / "session.mlg"
            trc = root / "session.trc"
            mlg.write_bytes(b"existing")
            trc.write_text("existing", encoding="ascii")

            self.assertEqual(
                ctrl.preflight_recording(mlg, interactive=True),
                "confirm_overwrite",
            )
            self.assertEqual(
                ctrl.preflight_recording(mlg, interactive=False),
                "error",
            )

            enabled, err = ctrl.toggle_record_trc()
            self.assertTrue(enabled)
            self.assertIsNone(err)
            self.assertEqual(
                ctrl.preflight_recording(mlg, interactive=True),
                "error",
            )
            self.assertIn("raw destination unavailable", ctrl.record_status)

    def test_feed_override_runs_without_persisting_and_closes_on_controller_close(self):
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            fake_feeds = []

            class FakeFeed:
                def __init__(self, host, port, *, channels):
                    self.endpoint = (host, port)
                    self.channels = channels
                    self.closed = False
                    self.published = 0
                    fake_feeds.append(self)

                def status(self):
                    return f"udp {self.endpoint[0]}:{self.endpoint[1]}, {self.published} sent"

                def publish(self, _model):
                    self.published += 1

                def close(self):
                    self.closed = True

            ctrl = dashboard_controller.DashboardController(
                publish_udp=("127.0.0.1", 5001),
                settings_path=settings_path,
                feed_factory=FakeFeed,
            )
            ctrl.restart_feed()
            self.assertEqual(len(fake_feeds), 1)
            self.assertEqual(fake_feeds[0].endpoint, ("127.0.0.1", 5001))
            self.assertFalse(ctrl.settings.feed.enabled)

            theme, err = ctrl.toggle_theme()
            self.assertEqual(theme, "light")
            self.assertIsNone(err)
            self.assertIs(ctrl.feed, fake_feeds[0])
            self.assertFalse(ctrl.settings.feed.enabled)

            ctrl.close()
            self.assertTrue(fake_feeds[0].closed)
            self.assertIsNone(ctrl.feed)

    def test_headless_modules_import_without_tkinter(self):
        code = """
import importlib.abc
import sys

class _BlockTk(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "tkinter" or fullname.startswith("tkinter.") or fullname == "_tkinter":
            raise ModuleNotFoundError(f"blocked: {fullname}")
        return None

sys.meta_path.insert(0, _BlockTk())
from tools.can_dashboard import cli, controller, inbox
assert cli.parse_standard_can_id("0x6F0") == 0x6F0
assert inbox.Inbox().try_stats().last_sequence == 0
assert controller.DashboardController(configurations=None).source_state == "stopped"
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
