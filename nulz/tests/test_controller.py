"""Toolkit-free unit tests for DashboardController transport, STREAM/AUTO, and PAGE."""

from __future__ import annotations

from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from tools.can_dashboard import controller as dashboard_controller
from tools.can_dashboard import model, replay, settings as dashboard_settings, sources
from tools.can_dashboard.inbox import Inbox, Origin
from tools.can_dashboard.model import DemoGenerator
from tools.can_dashboard.sources import SourceStatus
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
            model=model.DashboardModel(0x6F0, 1),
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
        emit(sources.ControlStatus("sent", "telemetry START sent on 0x6FF", "start"))

        self.assertFalse(ctrl.pump())
        self.assertEqual(source_statuses, [("connected", "PCAN_USBBUS1")])
        self.assertIsNotNone(ctrl.model.clock)
        self.assertEqual(ctrl.model.clock.started, clock.monotonic())
        self.assertEqual(ctrl.stream_command, "stop")
        self.assertEqual(stream_commands, ["stop"])
        self.assertEqual(control_statuses[-1], "Control: telemetry START sent on 0x6FF")

    def test_live_stream_auto_syncs_play_stop_command_on_connect_and_timeout(self):
        ctrl, clock, _src, _ctl, stream_commands = self.make_controller()
        emit = ctrl.allocate_source_port()
        emit(sources.SourceStatus("connected", "PCAN_USBBUS1"))
        self.assertEqual(ctrl.stream_command, "start")
        gen = model.DemoGenerator(ctrl.model.can_id)
        t0 = clock.monotonic()
        for frame in gen.group(1, 0.0):
            emit(model.FrameRecord(frame.arbitration_id, frame.data, t0, t0))
        ctrl.pump()
        self.assertEqual(ctrl.stream_command, "stop")
        self.assertEqual(stream_commands[-1], "stop")
        # Once stream stops flowing past timeout, stream_command resets back to start.
        clock.advance(2.0)
        ctrl.snapshot(clock.monotonic())
        self.assertEqual(ctrl.stream_command, "start")
        self.assertEqual(stream_commands[-1], "start")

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

    def test_pump_processes_demo_frames_and_watch_echo_with_fake_clock(self):
        ctrl, clock, _src, control_statuses, _stream = self.make_controller()
        ctrl.control_requests = queue.Queue(maxsize=dashboard_controller.CONTROL_QUEUE_SIZE)
        ctrl.worker = types.SimpleNamespace(is_alive=lambda: True)
        ctrl.control_active = True
        ctrl.demo_source = True
        generator = model.DemoGenerator()
        emit = ctrl.allocate_source_port()

        self.assertTrue(ctrl.send_watch_preset("rl_regulator"))
        deadline = ctrl.watch_request.deadline
        self.assertEqual(ctrl.watch_echo(clock.monotonic()), "waiting")

        recorded = []
        published = []
        for tick in range(1, 32):
            now = clock.advance(model.BASE_TICK_SECONDS)
            sources._demo_control(
                generator, ctrl.control_requests, emit, clock=clock.monotonic
            )
            for frame in generator.group(tick, now):
                emit(frame)
            ctrl.pump(
                on_record_snapshot=lambda frame, ts: recorded.append((frame, ts)),
                on_publish_feed=published.append,
            )

        self.assertGreater(len(recorded), 0)
        self.assertGreater(len(published), 0)
        self.assertEqual(ctrl.watch_echo(deadline + 1.0), "confirmed")
        ctrl.report_watch_echo(deadline + 1.0)
        self.assertEqual(
            control_statuses[-1],
            "Control: Dynamic Watch gen 1 active",
        )
        self.assertEqual(ctrl.model.watch_active_generation, 1)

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

    def test_control_mailbox_counts_worker_held_paced_frame_and_cancels_on_failure(self):
        mailbox = sources.ControlMailbox(capacity=2)
        req_a = sources.ControlRequest("page-set", 0x6F1, b"\x01" * 8, spacing=0.02, request_id=7, frame_index=0)
        req_b = sources.ControlRequest("page-commit", 0x6F1, b"\x02" * 8, spacing=0.02, request_id=7, frame_index=1, final=True)
        self.assertEqual(mailbox.try_submit_batch((req_a, req_b)), "accepted")

        # Pop req_a as held; 1 queued + 1 held = 2, so capacity is still full.
        popped = mailbox.pop_for_send()
        self.assertEqual(popped, req_a)
        self.assertEqual(mailbox.qsize(), 2)
        self.assertEqual(
            mailbox.try_submit_batch((sources.ControlRequest("start", 0x6F1, bytes(8)),)),
            "full",
        )

        # Put req_a back via pacing and simulate a bus send error on req_a:
        # req_b (same request_id) must be cancelled explicitly.
        mailbox.release_held()
        mailbox2 = sources.ControlMailbox(capacity=4)
        self.assertEqual(mailbox2.try_submit_batch((req_a, req_b)), "accepted")
        now = [10.0]
        pacing = sources.ControlPacing(clock=lambda: now[0])
        bus = mock.Mock()
        bus.send.side_effect = OSError("tx failure")
        can_mod = types.SimpleNamespace(Message=types.SimpleNamespace, CanError=OSError)
        emitted = []
        sources._send_control_requests(
            bus,
            can_mod,
            sources.PcanConfiguration(),
            mailbox2,
            emitted.append,
            pacing,
        )
        self.assertEqual([e.state for e in emitted], ["error", "cancelled"])
        self.assertEqual([e.frame_index for e in emitted], [0, 1])
        self.assertEqual([e.request_id for e in emitted], [7, 7])
        self.assertTrue(mailbox2.empty())

    def test_worker_gate_revokes_expired_or_stale_lease_before_send(self):
        mailbox = sources.ControlMailbox(capacity=4)
        req0 = sources.ControlRequest(
            "page-set", 0x6F1, b"\x01" * 8, spacing=0.02,
            identity_run=1, request_id=9, frame_index=0, lease_id=3,
        )
        req1 = sources.ControlRequest(
            "page-commit", 0x6F1, b"\x02" * 8, spacing=0.02,
            identity_run=1, request_id=9, frame_index=1, lease_id=3, final=True,
        )
        self.assertEqual(mailbox.try_submit_batch((req0, req1)), "accepted")

        now = [20.0]
        pacing = sources.ControlPacing(clock=lambda: now[0])
        gate = sources.GateHolder(
            sources.SourceGate(
                generation=1, producer_run=1, lease_id=3,
                lease_expires_at=20.01, page_tx_id=9,
            )
        )
        bus = mock.Mock()
        can_mod = types.SimpleNamespace(Message=types.SimpleNamespace, CanError=OSError)
        emitted = []

        # First frame sends while lease is fresh; second waits for spacing.
        sources._send_control_requests(
            bus, can_mod, sources.PcanConfiguration(), mailbox,
            emitted.append, pacing, gate_holder=gate,
        )
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].state, "sent")
        self.assertEqual(emitted[0].sent_at, 20.0)

        # Advance past spacing AND lease expiry -> second frame is cancelled, not sent.
        now[0] = 20.05
        sources._send_control_requests(
            bus, can_mod, sources.PcanConfiguration(), mailbox,
            emitted.append, pacing, gate_holder=gate,
        )
        self.assertEqual(bus.send.call_count, 1)
        self.assertEqual([e.state for e in emitted], ["sent", "cancelled"])
        self.assertIn("expired", emitted[1].detail)

    def test_queued_timely_echo_survives_ui_backlog_and_late_echo_stays_timed_out(self):
        ctrl, clock, _src, _ctl, _stream = self.make_controller()
        ctrl.control_requests = sources.ControlMailbox(capacity=32)
        ctrl.worker = types.SimpleNamespace(is_alive=lambda: True)
        ctrl.control_active = True
        ctrl.demo_source = True
        port = ctrl.allocate_source_port()
        generator = model.DemoGenerator()
        # Prime schema verification with tick 7 (health frame 0x6F8).
        for frame in generator.group(7, clock.monotonic()):
            port.post(frame)
        ctrl.pump()
        self.assertTrue(ctrl.model.schema_verified)

        self.assertTrue(ctrl.send_watch_preset("rl_regulator"))
        tx = ctrl.watch_request
        frame_count = 0
        while not ctrl.control_requests.empty():
            req = ctrl.control_requests.pop_for_send()
            generator.control(req.payload)
            ctrl.control_requests.release_held()
            frame_count += 1
        clock.advance(0.1)
        sent_at = clock.monotonic()
        port.post(
            sources.ControlStatus(
                "sent",
                "watch_commit sent",
                "watch_commit",
                request_id=tx.request_id,
                frame_index=frame_count - 1,
                sent_at=sent_at,
            )
        )
        # Queue confirming health group (tick 15) exactly at echo_by = sent_at + WATCH_ECHO_TIMEOUT.
        clock._monotonic = sent_at + dashboard_controller.WATCH_ECHO_TIMEOUT
        for frame in generator.group(15, clock.monotonic()):
            port.post(frame)

        # Simulate long UI stall: clock is now +5s past deadline before pump() runs.
        clock.advance(5.0)
        ctrl.pump()
        self.assertEqual(ctrl.watch_request.phase, "confirmed")
        self.assertEqual(ctrl.watch_echo(clock.monotonic()), "confirmed")

        # Now test late echo: empty watermark past deadline times out and late echo cannot confirm.
        self.assertTrue(ctrl.send_watch_preset("rl_inputs"))
        tx2 = ctrl.watch_request
        frame_count2 = 0
        while not ctrl.control_requests.empty():
            req = ctrl.control_requests.pop_for_send()
            generator.control(req.payload)
            ctrl.control_requests.release_held()
            frame_count2 += 1
        sent2 = clock.advance(0.1)
        port.post(
            sources.ControlStatus(
                "sent", "watch_commit sent", "watch_commit",
                request_id=tx2.request_id, frame_index=frame_count2 - 1, sent_at=sent2,
            )
        )
        ctrl.pump()
        self.assertEqual(ctrl.watch_request.phase, "wait_echo")

        # Advance past echo_by and pump empty watermark -> times out.
        clock._monotonic = sent2 + dashboard_controller.WATCH_ECHO_TIMEOUT + 0.05
        ctrl.pump()
        self.assertEqual(ctrl.watch_request.phase, "not_echoed")

        # Late confirming health snapshot arrives after timeout -> remains not_echoed.
        for frame in generator.group(23, clock.monotonic()):
            port.post(frame)
        ctrl.pump()
        self.assertEqual(ctrl.watch_request.phase, "not_echoed")

    def test_rejected_watch_commit_reports_error_code_and_clear_resets(self):
        ctrl, clock, _src, _ctl, _stream = self.make_controller()
        ctrl.control_requests = sources.ControlMailbox(capacity=32)
        ctrl.worker = types.SimpleNamespace(is_alive=lambda: True)
        ctrl.control_active = True
        ctrl.demo_source = True
        port = ctrl.allocate_source_port()
        generator = model.DemoGenerator()
        for frame in generator.group(7, clock.monotonic()):
            port.post(frame)
        ctrl.pump()
        self.assertTrue(ctrl.model.schema_verified)

        self.assertTrue(ctrl.send_watch_preset("rl_regulator"))
        tx = ctrl.watch_request
        # Corrupt the last frame's CRC so the ECU rejects it with error code 1 (BAD_CRC).
        sent_frames = 0
        while not ctrl.control_requests.empty():
            req = ctrl.control_requests.pop_for_send()
            payload = bytearray(req.payload)
            if req.command == "watch_commit":
                payload[7] ^= 1
            generator.control(bytes(payload))
            ctrl.control_requests.release_held()
            sent_frames += 1
        sent_at = clock.advance(0.1)
        port.post(
            sources.ControlStatus(
                "sent", "watch_commit sent", "watch_commit",
                request_id=tx.request_id, frame_index=sent_frames - 1, sent_at=sent_at,
            )
        )
        clock.advance(0.05)
        for frame in generator.group(15, clock.monotonic()):
            port.post(frame)
        ctrl.pump()
        self.assertEqual(ctrl.watch_request.phase, "rejected")
        self.assertEqual(ctrl.watch_request.error_code, 1)
        self.assertIn("rejected", ctrl.watch_echo(clock.monotonic()))

        self.assertTrue(ctrl.clear_watch())
        req = ctrl.control_requests.pop_for_send()
        self.assertTrue(generator.control(req.payload))
        ctrl.control_requests.release_held()
        port.post(
            sources.ControlStatus(
                "sent", "watch_clear sent", "watch_clear",
                request_id=ctrl.watch_request.request_id, frame_index=0, sent_at=clock.advance(0.05),
            )
        )
        for frame in generator.group(23, clock.advance(0.05)):
            port.post(frame)
        ctrl.pump()
        self.assertEqual(ctrl.watch_request.phase, "confirmed")
        self.assertEqual(ctrl.model.watch_active_generation, 0)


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
        )
        self.assertEqual(ctrl.snapshot().status.label, "STOPPED")

        ctrl.set_source_status("connected", "PCAN_USBBUS1")
        self.assertEqual(ctrl.snapshot().status.label, "WAITING FOR 0x6F0")

        generator = model.DemoGenerator()
        for frame in generator.stock_context(7, 10.0) + generator.group(7, 10.0):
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
            self.assertTrue(ctrl.wait_background())
            self.assertEqual(ctrl.replay_note, "saved loop.trc")
            self.assertTrue(ctrl.save_loop(excerpt_path))
            self.assertTrue(ctrl.wait_background())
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
            self.assertTrue(ctrl.close())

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
            self.assertEqual(theme, "day")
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
from tools.can_dashboard import cli, controller, inbox, runtime
assert cli.parse_standard_can_id("0x6F0") == 0x6F0
assert inbox.Inbox().try_stats().last_sequence == 0
assert runtime.DEFAULT_MLG_BACKLOG > 0
assert controller.DashboardController().source_state == "stopped"
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class AsyncRuntimeAndTeardownTest(unittest.TestCase):
    def test_mlg_async_writer_lifecycle_publish_and_failure_retention(self):
        clock = FakeClock(monotonic=10.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "session.mlg"
            ctrl = dashboard_controller.DashboardController(clock=clock)
            self.assertTrue(ctrl.start_recording(output))
            self.assertIsNotNone(ctrl.recorder)

            gen = DemoGenerator()
            port = ctrl.inbox.producer(Origin("source", 1, generation=ctrl.generation))
            for frame in gen.stock_context(4) + gen.group(4):
                port.post(frame)
            self.assertTrue(ctrl.pump(now=10.04))
            ctrl.stop_recording()
            self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
            self.assertTrue(output.is_file())
            self.assertIn("MLG: saved session.mlg, 1 snapshots", ctrl.record_status)

            # Append failure retains partial file, reports close_error, and emits a Notice.
            retained_file = root / "failed.mlg.part"

            class FailingRecorder:
                def __init__(self, out, *_args, **_kwargs):
                    self.output = Path(out)
                    self.close_error = OSError("close failed")

                def append_values(self, _values, _elapsed):
                    retained_file.write_bytes(b"partial")
                    raise OSError("disk full")

                def abort(self):
                    return retained_file

            ctrl2 = dashboard_controller.DashboardController(
                clock=clock,
                recorder_factory=FailingRecorder,
            )
            self.assertTrue(ctrl2.start_recording(root / "failed.mlg"))
            port2 = ctrl2.inbox.producer(Origin("source", 1, generation=ctrl2.generation))
            for frame in gen.stock_context(4) + gen.group(4):
                port2.post(frame)
            ctrl2.pump(now=10.05)
            self.assertTrue(ctrl2.drain_until_idle(timeout=2.0))
            self.assertIsNone(ctrl2.recorder)
            self.assertIn("MLG incomplete:", ctrl2.record_status)
            notices = ctrl2.drain_notices()
            self.assertTrue(
                any(
                    notice.kind == "recording"
                    and notice.severity == "error"
                    and notice.retained == retained_file
                    for notice in notices
                )
            )
            self.assertTrue(ctrl.close())
            self.assertTrue(ctrl2.close())

    def test_mlg_deferred_row_on_busy_and_backlog_overflow_abort(self):
        clock = FakeClock(monotonic=20.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gate = threading.Event()
            appended = []

            class BlockingRecorder:
                def __init__(self, out, *_args, **_kwargs):
                    self.output = Path(out)
                    self.close_error = None

                def append_values(self, values, elapsed):
                    gate.wait(timeout=2.0)
                    appended.append((elapsed, len(values)))

                def abort(self):
                    return self.output.with_suffix(".mlg.part")

                def close(self):
                    return type(
                        "Summary",
                        (),
                        {
                            "output": self.output,
                            "event_records": len(appended),
                            "bridge_records": 0,
                            "output_existed": False,
                        },
                    )()

            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                recorder_factory=BlockingRecorder,
            )
            self.assertTrue(ctrl.start_recording(root / "busy.mlg"))
            writer = ctrl.recorder
            # Simulate contention on the writer lock: first try_put returns "busy"
            # and defers the row instead of blocking the UI thread.
            self.assertTrue(writer._lock.acquire(blocking=False))
            try:
                row = dashboard_controller.MlgRow(writer.recording_id, 0.1, (1, 2))
                self.assertFalse(ctrl._submit_mlg_row(row))
                self.assertEqual(ctrl._deferred_mlg_row, row)
            finally:
                writer._lock.release()
            self.assertFalse(ctrl.pump(now=20.1))
            self.assertIsNone(ctrl._deferred_mlg_row)

            # Force backlog exhaustion on the same writer.
            writer._backlog = 1
            row2 = dashboard_controller.MlgRow(writer.recording_id, 0.2, (1, 2))
            row3 = dashboard_controller.MlgRow(writer.recording_id, 0.3, (1, 2))
            ctrl._submit_mlg_row(row2)
            ctrl._submit_mlg_row(row3)
            self.assertIsNone(ctrl.recorder)
            gate.set()
            self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
            self.assertIn("MLG incomplete:", ctrl.record_status)
            self.assertTrue(ctrl.close())

    def test_retired_recording_failure_emits_retired_notice_without_stopping_new_session(self):
        clock = FakeClock(monotonic=30.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release_first = threading.Event()
            calls = {"count": 0}

            class TwoStageRecorder:
                def __init__(self, out, *_args, **_kwargs):
                    calls["count"] += 1
                    self.index = calls["count"]
                    self.output = Path(out)
                    self.close_error = None

                def append_values(self, _values, _elapsed):
                    pass

                def abort(self):
                    return self.output.with_suffix(".mlg.part")

                def close(self):
                    if self.index == 1:
                        release_first.wait(timeout=2.0)
                        raise OSError("rename failed")
                    return type(
                        "Summary",
                        (),
                        {
                            "output": self.output,
                            "event_records": 0,
                            "bridge_records": 0,
                            "output_existed": False,
                        },
                    )()

            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                recorder_factory=TwoStageRecorder,
            )
            self.assertTrue(ctrl.start_recording(root / "first.mlg"))
            ctrl.stop_recording()
            self.assertTrue(ctrl.start_recording(root / "second.mlg"))
            active_recorder = ctrl.recorder
            release_first.set()
            deadline = time.monotonic() + 2.0
            retired_notices = []
            while time.monotonic() < deadline and not retired_notices:
                ctrl.pump(now=30.1)
                retired_notices = [
                    n for n in ctrl.drain_notices() if n.retired and n.kind == "recording"
                ]
                if not retired_notices:
                    time.sleep(0.005)
            self.assertEqual(len(retired_notices), 1)
            self.assertEqual(retired_notices[0].severity, "error")
            self.assertIs(ctrl.recorder, active_recorder)
            self.assertIn("recording second.mlg", ctrl.record_status)
            self.assertTrue(ctrl.close())

    def test_async_feed_worker_gate_rejection_error_episodes_and_close(self):
        clock = FakeClock(monotonic=40.0)
        sent_packets = []
        fail_state = {"fail": False}
        closed_flag = {"closed": False}

        class FakeUdpSocket:
            def sendto(self, data, addr):
                if fail_state["fail"]:
                    raise OSError("network unreachable")
                sent_packets.append((data, addr))
                return len(data)

            def close(self):
                closed_flag["closed"] = True

        ctrl = dashboard_controller.DashboardController(
            clock=clock,
            publish_udp=("127.0.0.1", 5055),
            socket_factory=lambda _h, _p: FakeUdpSocket(),
        )
        ctrl.restart_feed()
        worker = ctrl.feed
        self.assertIsNotNone(worker)

        # Feed publishes verified snapshots through the async worker.
        gen = DemoGenerator()
        port = ctrl.inbox.producer(Origin("source", 1, generation=ctrl.generation))
        for frame in gen.stock_context(7) + gen.group(7):
            port.post(frame)
        self.assertTrue(ctrl.pump(now=40.07))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and "1 sent" not in ctrl.feed_status:
            ctrl.pump(now=40.05)
            time.sleep(0.005)
        self.assertIn("1 sent", ctrl.feed_status)
        self.assertEqual(len(sent_packets), 1)

        # A packet carrying a stale verification epoch is rejected by FeedGate before sendto.
        worker.try_offer(
            dashboard_controller.FeedPacket(
                feed_id=worker.feed_id,
                generation=ctrl.generation,
                verification_epoch=ctrl._verification_epoch + 99,
                datagram=b"stale",
            )
        )
        time.sleep(0.03)
        self.assertEqual(len(sent_packets), 1)

        # Repeated send errors emit one WriterFailed notice per error episode.
        fail_state["fail"] = True
        for tick in (9, 14):
            for frame in gen.group(tick):
                port.post(frame)
            ctrl.pump(now=40.0 + tick * 0.01)
            time.sleep(0.02)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and "2 errors" not in ctrl.feed_status:
            ctrl.pump(now=40.2)
            time.sleep(0.005)
        feed_notices = [n for n in ctrl.drain_notices() if n.kind == "feed"]
        self.assertEqual(len(feed_notices), 1)
        self.assertIn("network unreachable", feed_notices[0].detail)

        # Closing stops the worker and closes the socket on the worker thread.
        self.assertTrue(ctrl.close())
        self.assertTrue(worker.done.is_set())
        self.assertTrue(closed_flag["closed"])
        self.assertTrue(ctrl.close_ready)

    def test_async_settings_error_callback_and_close_ready_waits_for_all_resources(self):
        clock = FakeClock(monotonic=60.0)
        settings_errors = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Point settings_path at a directory so atomic write fails deterministically.
            bad_settings_path = root / "dir_not_file"
            bad_settings_path.mkdir()
            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                settings_path=bad_settings_path,
                on_settings_error=lambda path, detail: settings_errors.append((path, detail)),
            )
            ctrl.toggle_theme()
            self.assertTrue(ctrl.wait_background())
            self.assertEqual(len(settings_errors), 1)
            self.assertEqual(settings_errors[0][0], bad_settings_path)

            # Register a custom source worker that blocks until released; stop_source
            # must return immediately without joining, and close_ready stays False
            # until the worker posts WorkerExited.
            source_release = threading.Event()
            joined = {"called": False}

            class NoJoinThread(threading.Thread):
                def join(self, timeout=None):
                    joined["called"] = True
                    super().join(timeout=timeout)

            ctrl.thread_factory = NoJoinThread

            def fake_run_demo(_can_id, stop_event, port, *_args):
                port.post(SourceStatus("connected", "demo"))
                while not stop_event.is_set():
                    time.sleep(0.005)
                source_release.wait(timeout=2.0)

            with mock.patch.object(dashboard_controller, "run_demo", side_effect=fake_run_demo):
                ctrl.start_demo("0x6F0")
            self.assertIsNotNone(ctrl.worker)
            ctrl.request_close()
            # Idempotent second call does nothing.
            ctrl.request_close()
            self.assertFalse(joined["called"])
            ctrl.pump(now=60.1)
            self.assertFalse(ctrl.close_ready)

            source_release.set()
            self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
            self.assertTrue(ctrl.close_ready)


class BudgetedReplayAndSeekTokenTest(unittest.TestCase):
    @staticmethod
    def _write_trace(path: Path, entries: list[tuple[float, int, bytes]]) -> Path:
        lines = [";$FILEVERSION=1.1", ";$STARTTIME=46250.0", ";"]
        for number, (seconds, can_id, data) in enumerate(entries, start=1):
            payload = " ".join(f"{byte:02X}" for byte in data)
            lines.append(
                f"{number:6d}) {seconds * 1000.0:11.1f}  Rx         "
                f"{can_id:04X}  {len(data)}  {payload}"
            )
        path.write_text("\n".join(lines) + "\n", encoding="ascii")
        return path

    @staticmethod
    def _speed_frame(kmh: float) -> bytes:
        raw = int(round(kmh * 100.0))
        return bytes([0, 0, 0, 0, (raw >> 8) & 0xFF, raw & 0xFF, 0, 0])

    def test_budgeted_replay_advance_at_8x_and_duplicate_timestamps_at_stop(self):
        clock = FakeClock(monotonic=100.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Three distinct timestamps plus three duplicate timestamps right at stop (0.3s).
            entries = [
                (0.0, 0x280, self._speed_frame(10.0)),
                (0.1, 0x280, self._speed_frame(20.0)),
                (0.2, 0x280, self._speed_frame(30.0)),
                (0.3, 0x280, self._speed_frame(40.0)),
                (0.3, 0x280, self._speed_frame(50.0)),
                (0.3, 0x280, self._speed_frame(60.0)),
            ]
            trace = self._write_trace(root / "dup_stop.trc", entries)
            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                replay_speed=8.0,
            )
            timeline = replay.load_timeline(trace, ctrl.model.can_id)
            ctrl.open_replay(timeline)
            # open_replay consumed t=0.0 (index 0..1); 5 items remain (indices 1..6).
            self.assertEqual(ctrl.player.index, 1)

            seen_speeds = []
            orig_process = ctrl.process_item

            def record_process(item, now):
                result = orig_process(item, now)
                if ctrl.model.vehicle_speed_kmh is not None:
                    seen_speeds.append(ctrl.model.vehicle_speed_kmh)
                return result

            ctrl.process_item = record_process
            # Jump host clock well past EOF at 8x, but step with a tiny 2-item budget.
            clock.advance(1.0)
            tiny = dashboard_controller.PumpBudget(
                max_events=16,
                max_replay_items=2,
                max_ns=0,
            )

            r1 = ctrl.pump_step(tiny)
            self.assertEqual(r1.consumed_replay_items, 2)
            # Anchor moved to last consumed source time (0.2 s), so playback fell
            # behind rather than skipping; t=0.3 s is not due again until time advances.
            self.assertFalse(r1.more_work)
            self.assertTrue(ctrl.player.playing)
            self.assertEqual(ctrl.player.index, 3)
            self.assertAlmostEqual(ctrl.player.position, 0.2)

            # Advance host time by 20 ms (0.16 s at 8x -> reaches stop at 0.3 s).
            clock.advance(0.02)
            r2 = ctrl.pump_step(tiny)
            self.assertEqual(r2.consumed_replay_items, 2)
            # One equal-timestamp item remains at stop (t=0.3 s): must stay
            # playing and report more_work immediately at the same host time.
            self.assertTrue(r2.more_work)
            self.assertTrue(ctrl.player.playing)
            self.assertEqual(ctrl.player.index, 5)

            r3 = ctrl.pump_step(tiny)
            self.assertEqual(r3.consumed_replay_items, 1)
            self.assertFalse(r3.more_work)
            self.assertFalse(ctrl.player.playing)
            self.assertEqual(ctrl.player.index, 6)
            self.assertEqual(seen_speeds, [20.0, 30.0, 40.0, 50.0, 60.0])
            self.assertTrue(ctrl.close())

    def test_budgeted_seek_checkpoint_and_warmup_is_atomic_with_no_side_effects(self):
        clock = FakeClock(monotonic=200.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # 5.0 seconds of frames every 0.1 s (51 frames) so seek to 4.5s has both
            # checkpoint-observer catch-up (1.0s..1.5s) and 3.0s warmup (1.5s..4.5s).
            entries = [
                (i * 0.1, 0x280, self._speed_frame(float(i)))
                for i in range(51)
            ]
            # Include a valid telemetry group inside the warmup window to verify
            # warmup never leaks into feed or recording.
            gen = DemoGenerator()
            for frame in gen.stock_context(4) + gen.group(4):
                entries.append((4.4, frame.arbitration_id, frame.data))
            entries.sort(key=lambda item: item[0])
            trace = self._write_trace(root / "long.trc", entries)

            published_feed = []

            class SpyFeed:
                def __init__(self, host, port, *, channels):
                    self.endpoint = (host, port)

                def status(self):
                    return "spy"

                def publish(self, _model):
                    published_feed.append(True)

                def close(self):
                    pass

            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                publish_udp=("127.0.0.1", 5099),
                feed_factory=SpyFeed,
            )
            ctrl.restart_feed()
            timeline = replay.load_timeline(trace, ctrl.model.can_id)
            ctrl.open_replay(timeline)
            ctrl.toggle_play()  # Pause at 0.0
            ctrl.hero_history[next(iter(ctrl.hero_history))].append(12.3)

            start_epoch = ctrl.data_epoch
            start_model = ctrl.model
            token = ctrl.start_seek(4.5)
            self.assertIsNotNone(token)
            self.assertTrue(ctrl.replay_seeking)
            self.assertEqual(ctrl.replay_phase, "seeking")
            self.assertEqual(ctrl.replay_seek_target, 4.5)
            # Uncommitted cursor and model remain untouched; loop/export refuse while busy.
            self.assertEqual(ctrl.player.position, 0.0)
            self.assertIs(ctrl.model, start_model)
            self.assertFalse(ctrl.toggle_loop_in())
            self.assertFalse(ctrl.toggle_loop_out())
            self.assertFalse(ctrl.save_loop(root / "busy.trc"))
            self.assertIsNone(ctrl.player.loop_in)
            self.assertIsNone(ctrl.player.loop_out)

            tiny = dashboard_controller.PumpBudget(
                max_events=16,
                max_replay_items=4,
                max_ns=0,
            )
            slices = 0
            while ctrl.replay_seeking:
                res = ctrl.pump_step(tiny)
                slices += 1
                self.assertFalse(res.new_snapshot)
                if ctrl.replay_seeking:
                    self.assertTrue(res.more_work)
                    self.assertIs(ctrl.model, start_model)
                    self.assertEqual(ctrl.player.position, 0.0)
                else:
                    self.assertFalse(res.more_work)
            self.assertGreater(slices, 2)
            self.assertEqual(ctrl.player.position, 4.5)
            self.assertIsNot(ctrl.model, start_model)
            self.assertEqual(ctrl.data_epoch, start_epoch + 1)
            self.assertEqual(ctrl.model.vehicle_speed_kmh, 45.0)
            # Hero history was cleared atomically on seek commit.
            self.assertTrue(all(len(h) == 0 for h in ctrl.hero_history.values()))
            # Warmup emitted zero feed publications.
            self.assertEqual(published_feed, [])
            # Now IN/OUT work again against the committed cursor.
            self.assertTrue(ctrl.toggle_loop_in())
            self.assertEqual(ctrl.player.loop_in, 4.5)
            self.assertTrue(ctrl.close())

    def test_rapid_superseding_seeks_play_speed_intent_and_source_switch_mid_seek(self):
        clock = FakeClock(monotonic=300.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = [
                (i * 0.1, 0x280, self._speed_frame(float(i * 2)))
                for i in range(41)
            ]
            trace = self._write_trace(root / "supersede.trc", entries)
            ctrl = dashboard_controller.DashboardController(clock=clock)
            timeline = replay.load_timeline(trace, ctrl.model.can_id)
            ctrl.open_replay(timeline)
            self.assertTrue(ctrl.player.playing)

            t1 = ctrl.start_seek(3.5)
            tiny = dashboard_controller.PumpBudget(
                max_events=16,
                max_replay_items=2,
                max_ns=0,
            )
            ctrl.pump_step(tiny)
            self.assertTrue(ctrl.replay_seeking)

            # Supersede with a newer seek and toggle pause + speed while seeking.
            t2 = ctrl.start_seek(1.5)
            self.assertNotEqual(t1, t2)
            ctrl.toggle_play()  # Pause intent during seek
            ctrl.cycle_speed()  # 1.0x -> 2.0x during seek
            while ctrl.replay_seeking:
                ctrl.pump_step(tiny)

            self.assertEqual(ctrl.player.position, 1.5)
            self.assertEqual(ctrl.model.vehicle_speed_kmh, 30.0)
            self.assertFalse(ctrl.player.playing)
            self.assertEqual(ctrl.player.speed, 2.0)

            # Start another seek and replace/stop the source mid-seek.
            ctrl.start_seek(3.8)
            ctrl.pump_step(tiny)
            self.assertTrue(ctrl.replay_seeking)
            ctrl.stop_source()
            self.assertFalse(ctrl.replay_seeking)
            self.assertIsNone(ctrl.player)
            res = ctrl.pump_step(tiny)
            self.assertFalse(res.more_work)
            self.assertIsNone(ctrl.player)
            self.assertTrue(ctrl.close())

    def test_replay_loop_wrap_under_tiny_budget_uses_pending_seek(self):
        clock = FakeClock(monotonic=400.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = [
                (0.0, 0x280, self._speed_frame(5.0)),
                (0.1, 0x280, self._speed_frame(15.0)),
                (0.2, 0x280, self._speed_frame(25.0)),
            ]
            trace = self._write_trace(root / "loop.trc", entries)
            ctrl = dashboard_controller.DashboardController(
                clock=clock,
                replay_loop=True,
            )
            timeline = replay.load_timeline(trace, ctrl.model.can_id)
            ctrl.open_replay(timeline)
            clock.advance(1.0)
            # Budget of 2 consumes indices 1 and 2 (reaching EOF); remaining budget
            # is 0 so the loop wrap schedules a pending seek for the next turn.
            tiny = dashboard_controller.PumpBudget(
                max_events=16,
                max_replay_items=2,
                max_ns=0,
            )
            r1 = ctrl.pump_step(tiny)
            self.assertEqual(r1.consumed_replay_items, 2)
            self.assertTrue(r1.more_work)
            self.assertTrue(ctrl.replay_seeking)
            self.assertEqual(ctrl.replay_seek_target, 0.0)

            r2 = ctrl.pump_step(tiny)
            self.assertFalse(ctrl.replay_seeking)
            self.assertFalse(r2.more_work)
            self.assertEqual(ctrl.player.position, 0.0)
            self.assertTrue(ctrl.player.playing)
            self.assertTrue(ctrl.close())


if __name__ == "__main__":
    unittest.main()
