"""Toolkit-free unit tests for DashboardController transport, STREAM/AUTO, and PAGE."""

from __future__ import annotations

import queue
import types
import unittest
from unittest import mock

from tools.can_dashboard import controller as dashboard_controller
from tools.can_dashboard import model, settings as dashboard_settings, sources
from tools.can_dashboard.inbox import LegacyInbox, SourceEnvelope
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
            inbox=LegacyInbox(generation=1),
            clock=used_clock,
            on_source_status=lambda state, detail: source_statuses.append((state, detail)),
            on_control_status=control_statuses.append,
            on_stream_command=stream_commands.append,
        )
        return ctrl, used_clock, source_statuses, control_statuses, stream_commands

    def test_pump_initializes_frame_clock_on_connected_and_flips_stream_on_sent(self):
        ctrl, clock, source_statuses, control_statuses, stream_commands = self.make_controller()
        emit = ctrl.inbox.emitter()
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
        emit = ctrl.inbox.emitter()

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
        ctrl.inbox.queue.put(SourceEnvelope(1, model.FrameRecord(0x6F0, bytes(8), 1.0)))
        ctrl.inbox.queue.put(SourceEnvelope(1, model.FrameRecord(0x6F0, bytes(8), 2.0)))

        with self.assertRaisesRegex(ValueError, "bad frame"):
            ctrl.pump()

        self.assertFalse(ctrl.inbox.queue.empty())
        ctrl.pump()
        self.assertTrue(ctrl.inbox.queue.empty())
        self.assertEqual(ctrl.model.process_frame.call_count, 2)


if __name__ == "__main__":
    unittest.main()
