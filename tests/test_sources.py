"""Tests for PCAN/transport sources, reconnect serialization, pacing, burst drain, and identity."""

from __future__ import annotations

import struct
import sys
import threading
import time
import types
import unittest
from typing import Any, cast
from unittest import mock

from nulz import (
    PRODUCT_SLUG,
    app,
    cli,
    model,
    presentation,
    sources,
)
from nulz import controller as dashboard_controller
from nulz import inbox as dashboard_inbox


def _sample_decoder(can_id: int, data: bytes, **_kwargs):
    if can_id == 0x280 and len(data) >= 4:
        rpm_raw, speed_raw = struct.unpack(">HH", data[:4])
        return {
            "engine_rpm": rpm_raw * 0.25,
            "vehicle_speed_kmh": speed_raw * 0.01,
        }
    return None


class PcanReconnectTest(unittest.TestCase):
    def exercise_reconnect(self, *, cancel_waiting, stop_through_app=False):
        old_stop, new_stop = threading.Event(), threading.Event()
        old_connected, new_decision = threading.Event(), threading.Event()
        shutdown_entered, release_shutdown = threading.Event(), threading.Event()
        actions, new_events = [], []

        class FakeBus:
            def __init__(self, name, stop):
                self.name, self.stop = name, stop

            def recv(self, timeout):
                self.stop.wait(timeout)

            def shutdown(self):
                actions.append(("shutdown", self.name))
                if self.name == "old":
                    shutdown_entered.set()
                    if not release_shutdown.wait(2):
                        raise RuntimeError("test did not release shutdown")
                actions.append(("released", self.name))

        def open_bus(**_options):
            name = threading.current_thread().name
            actions.append(("open", name))
            if name == "new" and not cancel_waiting:
                new_stop.set()
            return FakeBus(name, old_stop if name == "old" else new_stop)

        def reset(_channel):
            actions.append(("reset", threading.current_thread().name))

        def emit_old(event):
            if isinstance(event, sources.SourceStatus) and event.state == "connected":
                old_connected.set()

        def emit_new(event):
            new_events.append(event)
            if isinstance(event, sources.SourceStatus) and event.state in {
                "connecting",
                "connected",
            }:
                new_decision.set()

        config = sources.PcanConfiguration(reset_channel=True)
        old = threading.Thread(
            target=sources.run_pcan, args=(config, old_stop, emit_old), name="old"
        )
        new = threading.Thread(
            target=sources.run_pcan, args=(config, new_stop, emit_new), name="new"
        )
        fake_can = types.SimpleNamespace(
            Bus=open_bus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with (
            mock.patch.dict(sys.modules, {"can": fake_can}),
            mock.patch.object(sources, "_reset_pcan_channel", side_effect=reset),
        ):
            try:
                old.start()
                self.assertTrue(old_connected.wait(1))
                old_stop.set()
                self.assertTrue(shutdown_entered.wait(1))
                if stop_through_app:
                    ctrl = app.DashboardController(
                        inbox=dashboard_inbox.Inbox(),
                        on_source_status=lambda _s, _d: None,
                    )
                    ctrl.generation = 1
                    ctrl.source_state = "connected"
                    ctrl.stop_event = old_stop
                    ctrl.worker = old
                    ctrl.stop_source()
                    self.assertTrue(old.is_alive())
                new.start()
                self.assertTrue(new_decision.wait(1))
                self.assertNotIn(("open", "new"), actions)
                self.assertNotIn(("reset", "new"), actions)
                if cancel_waiting:
                    new_stop.set()
                    new.join(timeout=1)
                    self.assertFalse(new.is_alive())
                    self.assertEqual(new_events[-1].state, "stopped")
                release_shutdown.set()
                old.join(timeout=1)
                new.join(timeout=1)
                self.assertFalse(old.is_alive())
                self.assertFalse(new.is_alive())
            finally:
                old_stop.set()
                new_stop.set()
                release_shutdown.set()
                old.join(timeout=1)
                if new.ident is not None:
                    new.join(timeout=1)
        if cancel_waiting:
            self.assertNotIn(("open", "new"), actions)
        else:
            last_old_reset = max(
                index for index, action in enumerate(actions) if action == ("reset", "old")
            )
            self.assertLess(actions.index(("released", "old")), last_old_reset)
            self.assertLess(last_old_reset, actions.index(("reset", "new")))
            self.assertLess(last_old_reset, actions.index(("open", "new")))

    def test_reconnect_waits_for_old_shutdown_and_channel_release(self):
        self.exercise_reconnect(cancel_waiting=False, stop_through_app=True)

    def test_cancelled_waiting_source_never_opens_or_resets_the_channel(self):
        self.exercise_reconnect(cancel_waiting=True)

    def test_source_cancelled_before_start_does_not_touch_the_channel(self):
        stopped = threading.Event()
        stopped.set()
        fake_can = types.SimpleNamespace(
            Bus=mock.Mock(),
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        events = []
        with (
            mock.patch.dict(sys.modules, {"can": fake_can}),
            mock.patch.object(sources, "_reset_pcan_channel") as reset,
        ):
            sources.run_pcan(sources.PcanConfiguration(reset_channel=True), stopped, events.append)
        fake_can.Bus.assert_not_called()
        reset.assert_not_called()
        self.assertEqual(events[-1].state, "stopped")

    def test_connected_status_error_still_closes_bus_and_allows_retry(self):
        shutdown = mock.Mock()

        class FakeBus:
            def recv(self, timeout):
                stop.set()

            def shutdown(self):
                shutdown()

        fake_can = types.SimpleNamespace(
            Bus=lambda **_kwargs: FakeBus(),
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        stop = threading.Event()

        def bad_emit(event):
            if isinstance(event, sources.SourceStatus) and event.state == "connected":
                raise RuntimeError("emit failed")

        with mock.patch.dict(sys.modules, {"can": fake_can}):
            with self.assertRaisesRegex(RuntimeError, "emit failed"):
                sources.run_pcan(sources.PcanConfiguration(), stop, bad_emit)
            stop.clear()
            sources.run_pcan(sources.PcanConfiguration(), stop, lambda _event: None)
        self.assertEqual(shutdown.call_count, 2)


class PcanFrameSelectionTest(unittest.TestCase):
    def receive(self, records, *, listen_only=False, capture=None):
        stop = threading.Event()
        events = []

        class FakeBus:
            def __init__(self, **options):
                self.filters = options["can_filters"]
                self.records = iter(records)

            def recv(self, timeout):
                for record in self.records:
                    return record
                stop.set()
                return None

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=FakeBus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(
                sources.PcanConfiguration(listen_only=listen_only),
                stop,
                events.append,
                capture=capture,
            )
        return [event for event in events if isinstance(event, model.FrameRecord)]

    def test_raw_capture_precedes_delivery_and_preserves_rtr_dlc(self):
        frames = [
            model.FrameRecord(0x123, b"\x01", 1),
            model.FrameRecord(0x1234, b"\x02", 2, is_extended_id=True),
            model.FrameRecord(0x456, b"", 3, is_remote_frame=True, dlc=8),
            model.FrameRecord(0x280, bytes(8), 4),
        ]
        captured = []

        def capture(frame):
            captured.append(frame)
            return frame

        delivered = self.receive(frames, capture=capture)
        self.assertEqual([f.arbitration_id for f in captured], [f.arbitration_id for f in frames])
        self.assertEqual(captured[2].dlc, 8)
        self.assertEqual([f.arbitration_id for f in delivered], [f.arbitration_id for f in frames])

    def test_live_errors_reach_the_model_and_visible_health_counter(self):
        records = [
            model.FrameRecord(0, b"", 0.0, is_error_frame=True),
            model.FrameRecord(0x280, struct.pack(">HH4x", 12000, 6000), 0.05),
            model.FrameRecord(0x1FFFFFFF, b"", 0.1, is_extended_id=True, is_error_frame=True),
        ]
        ctrl = app.DashboardController(
            model=model.TelemetryModel(can_decoders=_sample_decoder),
            inbox=dashboard_inbox.Inbox(),
        )
        for record in self.receive(records):
            ctrl.model.ingest_frame(record)
        self.assertEqual(ctrl.model.stats().error_frames, 2)
        self.assertEqual(ctrl.model.stats().completed_groups, 1)

        ctrl.source_state = "connected"
        view = ctrl.snapshot(time.monotonic())
        self.assertEqual(view.health.errors, 2)


class ReplayOptionTest(unittest.TestCase):
    def test_invalid_replay_speed_is_rejected_before_the_window_opens(self):
        for speed in ("0", "-1", "nan", "inf"):
            with self.subTest(speed=speed), mock.patch.object(app, "_launch_qt") as window:
                with self.assertRaises(SystemExit) as caught:
                    app.main(["--replay-speed", speed, "--no-log-file"])
                self.assertEqual(
                    str(caught.exception),
                    "replay speed must be positive",
                )
                window.assert_not_called()

    def test_replay_loop_is_a_command_line_option(self):
        self.assertFalse(app.build_parser().parse_args([]).replay_loop)
        self.assertTrue(app.build_parser().parse_args(["--replay-loop"]).replay_loop)


class PcanSourceTest(unittest.TestCase):
    def test_active_connection_sends_queued_control_request(self):
        sent = []
        events = []
        requests = sources.queue.Queue()
        requests.put(
            sources.ControlRequest(
                "start",
                0x7E0,
                bytes.fromhex("0201000000000000"),
            )
        )

        class FakeMessage:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        bus = types.SimpleNamespace(send=lambda message, timeout: sent.append((message, timeout)))
        can_module = types.SimpleNamespace(Message=FakeMessage)

        sources._send_control_requests(
            bus,
            can_module,
            sources.PcanConfiguration(listen_only=False),
            requests,
            events.append,
        )

        self.assertTrue(requests.empty())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0].arbitration_id, 0x7E0)
        self.assertEqual(sent[0][0].data, bytes.fromhex("0201000000000000"))
        self.assertEqual(sent[0][1], 0.1)
        self.assertEqual(events[0].state, "sent")

    def test_listen_only_connection_rejects_control_request(self):
        events = []
        requests = sources.queue.Queue()
        requests.put(sources.ControlRequest("stop", 0x7E0, bytes(8)))
        bus = types.SimpleNamespace(send=mock.Mock())

        sources._send_control_requests(
            bus,
            types.SimpleNamespace(Message=mock.Mock()),
            sources.PcanConfiguration(listen_only=True),
            requests,
            events.append,
        )

        bus.send.assert_not_called()
        self.assertTrue(requests.empty())
        self.assertEqual(events[0].state, "error")
        self.assertIn("active/ACK", events[0].detail)

    def test_reset_wraps_bus_lifecycle_when_enabled(self):
        actions = []

        class FakeBus:
            def shutdown(self):
                actions.append(("shutdown",))

        def open_bus(**kwargs):
            actions.append(("open", kwargs))
            stop_event.set()
            return FakeBus()

        fake_can = types.SimpleNamespace(
            Bus=open_bus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        stop_event = threading.Event()
        events = []

        def reset(channel):
            actions.append(("reset", channel))

        with (
            mock.patch.dict(sys.modules, {"can": fake_can}),
            mock.patch.object(
                sources,
                "_reset_pcan_channel",
                side_effect=reset,
            ),
        ):
            sources.run_pcan(
                sources.PcanConfiguration(reset_channel=True),
                stop_event,
                events.append,
            )

        self.assertEqual(
            [action[0] for action in actions],
            ["reset", "open", "shutdown", "reset"],
        )
        self.assertEqual(actions[0][1], "PCAN_USBBUS1")
        self.assertEqual(actions[1][1]["state"], "active")
        self.assertEqual(events[0].state, "connected")
        self.assertEqual(
            events[-1],
            sources.SourceStatus("stopped", "PCAN channel closed"),
        )

    def test_listen_only_configuration_opens_the_passive_state(self):
        states = []

        class FakeBus:
            def shutdown(self):
                pass

        def open_bus(**kwargs):
            states.append(kwargs["state"])
            stop_event.set()
            return FakeBus()

        fake_can = types.SimpleNamespace(
            Bus=open_bus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        stop_event = threading.Event()
        events = []

        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(
                sources.PcanConfiguration(listen_only=True),
                stop_event,
                events.append,
            )

        self.assertEqual(states, ["passive"])
        self.assertEqual(events[0].state, "connected")
        self.assertIn("listen-only", events[0].detail)

    def test_reset_releases_channel_after_bus_initialization_failure(self):
        actions = []

        def open_bus(**_kwargs):
            actions.append(("open",))
            raise RuntimeError("open failed")

        fake_can = types.SimpleNamespace(
            Bus=open_bus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        events = []

        def reset(channel):
            actions.append(("reset", channel))

        with (
            mock.patch.dict(sys.modules, {"can": fake_can}),
            mock.patch.object(
                sources,
                "_reset_pcan_channel",
                side_effect=reset,
            ),
        ):
            sources.run_pcan(
                sources.PcanConfiguration(reset_channel=True),
                threading.Event(),
                events.append,
            )

        self.assertEqual(
            actions,
            [
                ("reset", "PCAN_USBBUS1"),
                ("open",),
                ("reset", "PCAN_USBBUS1"),
            ],
        )
        self.assertEqual(events[0].state, "error")
        self.assertIn("open failed", events[0].detail)

    def test_receive_error_remains_terminal_status(self):
        class FakeBus:
            def recv(self, timeout):
                self.timeout = timeout
                raise RuntimeError("receive failed")

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=lambda **_kwargs: FakeBus(),
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        events = []
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(
                sources.PcanConfiguration(),
                threading.Event(),
                events.append,
            )

        self.assertEqual([event.state for event in events], ["connected", "error"])
        self.assertIn("receive failed", events[-1].detail)

    def test_shutdown_error_is_reported(self):
        class FakeBus:
            def __init__(self):
                stop_event.set()

            def shutdown(self):
                raise RuntimeError("shutdown failed")

        fake_can = types.SimpleNamespace(
            Bus=lambda **_kwargs: FakeBus(),
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        stop_event = threading.Event()
        events = []
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(
                sources.PcanConfiguration(),
                stop_event,
                events.append,
            )

        self.assertEqual([event.state for event in events], ["connected", "error"])
        self.assertIn("shutdown failed", events[-1].detail)

    def test_driver_check_loads_library_without_touching_channel(self):
        actions = []

        class FakePCANBasic:
            def __init__(self):
                actions.append("loaded")

            def Uninitialize(self, _channel):
                actions.append("uninitialized")

        modules = {
            name: types.ModuleType(name)
            for name in (
                "can",
                "can.interfaces",
                "can.interfaces.pcan",
                "can.interfaces.pcan.basic",
            )
        }
        cast("Any", modules["can.interfaces.pcan.basic"]).PCANBasic = FakePCANBasic
        with mock.patch.dict(sys.modules, modules):
            sources._check_pcan_driver()

        self.assertEqual(actions, ["loaded"])

    def test_macos_parser_defaults_to_channel_reset(self):
        with mock.patch.object(sys, "platform", "darwin"):
            args = app.build_parser().parse_args([])
        self.assertTrue(args.reset_channel)

        args = app.build_parser().parse_args(["--no-reset-channel"])
        self.assertFalse(args.reset_channel)

        args = app.build_parser().parse_args(["--smoke-test"])
        self.assertTrue(args.smoke_test)

        args = app.build_parser().parse_args(["--pcan-driver-check"])
        self.assertTrue(args.pcan_driver_check)

    def test_active_ack_state_is_the_default(self):
        self.assertFalse(sources.PcanConfiguration().listen_only)
        self.assertFalse(app.build_parser().parse_args([]).listen_only)
        self.assertTrue(app.build_parser().parse_args(["--listen-only"]).listen_only)
        with self.assertRaises(SystemExit), mock.patch.object(sys, "stderr"):
            app.build_parser().parse_args(["--active"])


class DemoSourceTest(unittest.TestCase):
    def test_run_demo_emits_connected_snapshots_and_stopped(self):
        stop = threading.Event()
        events = []

        def emit(event):
            events.append(event)
            if sum(1 for e in events if isinstance(e, model.SnapshotRecord)) >= 3:
                stop.set()

        sources.run_demo(stop, emit, interval_seconds=0.005)
        self.assertEqual(events[0].state, "connected")
        self.assertEqual(events[-1].state, "stopped")
        snaps = [e for e in events if isinstance(e, model.SnapshotRecord)]
        self.assertGreaterEqual(len(snaps), 3)
        self.assertIn("engine_rpm", snaps[0].values)


class ControlPacingTest(unittest.TestCase):
    def test_spaced_frames_wait_for_their_spacing(self):
        now = [10.0]
        pacing = sources.ControlPacing(clock=lambda: now[0])
        sent = []
        events = []
        requests = sources.queue.Queue()
        for index in range(3):
            requests.put(
                sources.ControlRequest("ctrl", 0x7E0, bytes((0xC1, index, 0, 0, 0, 0, 0, 0)), 0.02)
            )

        class FakeMessage:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        bus = types.SimpleNamespace(send=lambda message, timeout: sent.append(message.data[1]))

        def send():
            sources._send_control_requests(
                bus,
                types.SimpleNamespace(Message=FakeMessage),
                sources.PcanConfiguration(listen_only=False),
                requests,
                events.append,
                pacing,
            )

        send()
        self.assertEqual(sent, [0])
        self.assertAlmostEqual(pacing.wait(0.1), 0.02)
        now[0] = 10.015
        send()
        self.assertEqual(sent, [0])
        self.assertAlmostEqual(pacing.wait(0.1), 0.005)
        now[0] = 10.021
        send()
        self.assertEqual(sent, [0, 1])
        now[0] += 0.5
        send()
        self.assertEqual(sent, [0, 1, 2])
        self.assertIsNone(pacing.pending)
        self.assertEqual(pacing.wait(0.1), 0.1)
        self.assertEqual([event.state for event in events], ["sent"] * 3)

    def test_an_unspaced_request_follows_at_once(self):
        now = [5.0]
        pacing = sources.ControlPacing(clock=lambda: now[0])
        pacing.last_sent = 5.0
        requests = sources.queue.Queue()
        requests.put(sources.ControlRequest("stop", 0x7E0, bytes(8)))
        bus = types.SimpleNamespace(send=mock.Mock())
        sources._send_control_requests(
            bus,
            types.SimpleNamespace(Message=mock.Mock()),
            sources.PcanConfiguration(listen_only=False),
            requests,
            lambda event: None,
            pacing,
        )
        bus.send.assert_called_once()


class DashboardUtilityTest(unittest.TestCase):
    def test_default_recording_name_uses_nulz_brand_and_has_no_extension(self):
        with mock.patch.object(
            dashboard_controller.time,
            "strftime",
            return_value="2026-08-20_01-21-52",
        ):
            name = app.default_recording_name()

        self.assertEqual(
            name,
            f"2026-08-20_01-21-52_{PRODUCT_SLUG}-v{app.__version__}",
        )
        self.assertFalse(name.endswith(".mlg"))

    def test_standard_can_id_parser_rejects_invalid_values(self):
        self.assertEqual(cli.parse_standard_can_id("0x6f0"), 0x6F0)
        self.assertEqual(cli.parse_standard_can_id("0x7ff"), 0x7FF)
        for value in ("", "invalid", "0", "0x800", "-1"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    ValueError,
                    "0x001..0x7FF",
                ),
            ):
                cli.parse_standard_can_id(value)

    def test_retired_source_events_stay_ordered_without_mutating_active_state(self):
        statuses = []
        controller = app.DashboardController(
            inbox=dashboard_inbox.Inbox(frame_limit=1),
            on_source_status=lambda state, detail: statuses.append((state, detail)),
        )
        old_port = controller.allocate_source_port()
        old_port.post(sources.SourceStatus("connected", "old"))
        controller.pump()
        self.assertEqual(controller.source_state, "connected")

        controller.stop_source()
        new_port = controller.allocate_source_port()
        new_port.post(sources.SourceStatus("connected", "new"))

        # Old port frame is sealed, but its terminal error still arrives as a retired notice.
        self.assertEqual(old_port.post(model.FrameRecord(0x280, bytes(8))), "sealed")
        self.assertEqual(
            old_port.post(sources.SourceStatus("error", "old receive failed")),
            "accepted",
        )
        controller.pump()

        self.assertEqual(controller.source_state, "connected")
        self.assertEqual(controller.source_detail, "new")
        notices = controller.drain_notices()
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0].retired)
        self.assertEqual(notices[0].severity, "error")
        self.assertEqual(notices[0].detail, "old receive failed")

    def test_reliable_status_is_admitted_behind_full_frame_quota_without_eviction(self):
        inbox = dashboard_inbox.Inbox(frame_limit=1)
        port = inbox.producer(dashboard_inbox.Origin("source", 1, generation=2))
        frame = model.FrameRecord(0x280, bytes(8))
        status = sources.SourceStatus("error", "receive failed")
        self.assertEqual(port.post(frame), "accepted")
        self.assertEqual(port.post(model.FrameRecord(0x280, b"\x01" * 8)), "frame_limit")
        self.assertEqual(port.post(status), "accepted")

        first = inbox.try_pop()
        second = inbox.try_pop()
        assert first.envelope is not None and second.envelope is not None
        self.assertEqual(first.envelope.event, frame)
        self.assertEqual(second.envelope.event, status)
        stats = inbox.try_stats(port)
        assert stats is not None
        self.assertEqual(stats.port_frame_limit_drops, 1)

    def test_nonfinite_values_render_as_missing(self):
        metric = presentation.Metric("gps_lat", "GPS", "deg", 6)
        self.assertEqual(app.format_metric(metric, float("nan")), "--")
        self.assertEqual(app.format_metric(metric, float("inf")), "--")

    def test_cli_rejects_nonfinite_replay_speed_before_gui_initialization(self):
        for value in ("nan", "inf"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    SystemExit,
                    "replay speed must be positive",
                ),
            ):
                app.main(["--replay-speed", value, "--no-auto-connect"])


class CalibrationReadTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.pacing = sources.ControlPacing(clock=lambda: self.now)
        self.requests = sources.queue.Queue()
        self.events = []
        self.bus = types.SimpleNamespace(send=mock.Mock())
        self.can = types.SimpleNamespace(
            Message=types.SimpleNamespace,
            CanError=RuntimeError,
        )

    def send(self, *, listen_only=False):
        sources._send_control_requests(
            self.bus,
            self.can,
            sources.PcanConfiguration(listen_only=listen_only),
            self.requests,
            self.events.append,
            self.pacing,
        )

    def identify(self, *, listen_only=False):
        self.requests.put(
            sources.ControlRequest(
                sources.IDENTIFY_ECU,
                0x7E0,
                sources.CALIBRATION_REQUEST,
                identity_run=2,
            )
        )
        self.send(listen_only=listen_only)

    def receive(self, payload, can_id=0x7E8, **flags):
        frame = model.FrameRecord(can_id, bytes.fromhex(payload), **flags) if payload else None
        sources._read_calibration(self.bus, self.can, frame, self.events.append, self.pacing)

    def test_the_physical_id_and_iso_tp_sequence_bind_a_complete_obd09_response(self):
        self.identify()
        # Wrong CAN ID and extended ID are ignored.
        self.receive("10 13 49 04 01 43 41 4C", can_id=0x7E9)
        self.receive("10 13 49 04 01 43 41 4C", is_extended_id=True)
        self.assertEqual(self.bus.send.call_count, 1)
        # First frame carrying "CAL01A" (length = 3 + 16 = 0x13).
        self.receive("10 13 49 04 01 43 41 4C")
        flow = self.bus.send.call_args.args[0]
        self.assertEqual(
            (flow.arbitration_id, flow.data), (0x7E0, sources.CALIBRATION_FLOW_CONTROL)
        )
        self.receive("21 30 31 41 00 00 00 00")
        self.assertEqual(self.events, [])
        self.receive("22 00 00 00 00 00 00 00")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("CAL01A",))])

    def test_uds_f189_fallback_recovers_after_obd09_nrc(self):
        self.identify()
        self.assertEqual(self.bus.send.call_count, 1)
        # OBD 09 04 rejected with NRC 0x11 -> falls back to UDS 0x22 F189.
        self.receive("03 7F 09 11 00 00 00 00")
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 2)
        req = self.bus.send.call_args.args[0]
        self.assertEqual((req.arbitration_id, req.data), (0x7E0, sources.UDS_SWVER_REQUEST))
        # Multi-frame UDS 0x62 F1 89 response carrying "SW-2026A" (3 + 8 = 11 = 0x0B).
        self.receive("10 0B 62 F1 89 53 57 2D")
        self.assertEqual(self.bus.send.call_count, 3)
        self.receive("21 32 30 32 36 41 00 00")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("SW-2026A",))])

    def test_uds_f190_fallback_recovers_after_obd09_and_f189_nrc(self):
        self.identify()
        self.receive("03 7F 09 12 00 00 00 00")
        self.assertEqual(self.bus.send.call_count, 2)
        self.receive("03 7F 22 31 00 00 00 00")
        self.assertEqual(self.bus.send.call_count, 3)
        req = self.bus.send.call_args.args[0]
        self.assertEqual((req.arbitration_id, req.data), (0x7E0, sources.UDS_VIN_REQUEST))
        # Single-frame 0x62 F1 90 response carrying "VIN1".
        self.receive("07 62 F1 90 56 49 4E 31")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("VIN1",))])

    def test_fallback_chain_advances_after_phase_timeouts(self):
        self.identify()
        self.now += sources.CALIBRATION_PHASE_TIMEOUT
        self.receive(None)
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 2)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.UDS_SWVER_REQUEST),
        )
        self.now += sources.CALIBRATION_PHASE_TIMEOUT
        self.receive(None)
        self.assertEqual(self.bus.send.call_count, 3)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.UDS_VIN_REQUEST),
        )
        self.receive("07 62 F1 90 41 42 43 31")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("ABC1",))])

    def test_timeout_negative_response_and_bad_sequence_leave_identity_unavailable(self):
        self.identify()
        self.receive("03 7F 09 11 00 00 00 00")
        self.receive("03 7F 22 11 00 00 00 00")
        self.receive("03 7F 22 11 00 00 00 00")
        self.identify()
        self.receive("10 13 49 04 01 43 41 4C")
        self.receive("22 00 00 00 00 00 00 00")
        self.identify()
        self.now += sources.CALIBRATION_TIMEOUT + 1.0
        self.receive(None)
        self.now += sources.CALIBRATION_TIMEOUT + 1.0
        self.receive(None)
        self.now += sources.CALIBRATION_TIMEOUT + 1.0
        self.receive(None)
        self.assertEqual(
            [(event.run, event.calibration_ids) for event in self.events],
            [(2, ())] * 3,
        )
        self.assertTrue(all(event.reason for event in self.events))

    def test_passive_connection_and_revoked_requests_do_not_transmit(self):
        self.identify(listen_only=True)
        active = threading.Event()
        self.requests.put(sources.ControlRequest("ctrl", 0x7E0, bytes(8), identity_valid=active))
        self.send()
        self.bus.send.assert_not_called()
        self.assertEqual([event.state for event in self.events], ["error", "error"])

    def test_calibration_followup_tx_notifies_on_tx_for_flow_control_and_fallbacks(self):
        observed: list[tuple[int, bytes, float]] = []

        def _on_tx(can_id: int, payload: bytes, sent_at: float) -> None:
            observed.append((can_id, payload, sent_at))

        # 1) NRC fallback -> UDS F189 probe -> multi-frame First Frame -> ISO-TP Flow Control.
        self.identify()
        self.now += 0.01
        sources._read_calibration(
            self.bus,
            self.can,
            model.FrameRecord(0x7E8, bytes.fromhex("03 7F 09 11 00 00 00 00")),
            self.events.append,
            self.pacing,
            on_tx=_on_tx,
        )
        self.now += 0.02
        sources._read_calibration(
            self.bus,
            self.can,
            model.FrameRecord(0x7E8, bytes.fromhex("10 0B 62 F1 89 53 57 2D")),
            self.events.append,
            self.pacing,
            on_tx=_on_tx,
        )
        self.assertEqual(
            [(cid, data) for cid, data, _ts in observed],
            [
                (0x7E0, sources.UDS_SWVER_REQUEST),
                (0x7E0, sources.CALIBRATION_FLOW_CONTROL),
            ],
        )

        # 2) Phase timeout fallback notifies on_tx; failed send does not.
        observed.clear()
        self.identify()
        self.now += sources.CALIBRATION_PHASE_TIMEOUT
        sources._read_calibration(
            self.bus,
            self.can,
            None,
            self.events.append,
            self.pacing,
            on_tx=_on_tx,
        )
        self.assertEqual(
            [(cid, data) for cid, data, _ts in observed],
            [(0x7E0, sources.UDS_SWVER_REQUEST)],
        )
        observed.clear()
        self.bus.send.side_effect = OSError("bus off")
        self.now += sources.CALIBRATION_PHASE_TIMEOUT
        sources._read_calibration(
            self.bus,
            self.can,
            None,
            self.events.append,
            self.pacing,
            on_tx=_on_tx,
        )
        self.assertEqual(observed, [])


class PcanBurstThroughputTest(unittest.TestCase):
    def test_burst_drains_nonblocking_and_yields_for_control_request(self):
        stop = threading.Event()
        inbox = dashboard_inbox.Inbox(frame_limit=100)
        port = inbox.producer(dashboard_inbox.Origin("source", 1, generation=1))
        requests = sources.ControlMailbox(capacity=8)
        timeouts = []
        sent = []

        class BurstBus:
            def __init__(self, **_kwargs):
                self.count = 0

            def recv(self, timeout):
                timeouts.append(timeout)
                self.count += 1
                if self.count == 2:
                    requests.put_nowait(sources.ControlRequest("start", 0x7E0, bytes(8)))
                if self.count <= 4:
                    return model.FrameRecord(
                        0x180, bytes([self.count]) * 8, 10.0 + self.count * 0.01
                    )
                stop.set()
                return None

            def send(self, message, timeout=None):
                sent.append((message.arbitration_id, message.data))

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=BurstBus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
            Message=types.SimpleNamespace,
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(
                sources.PcanConfiguration(),
                stop,
                cast("Any", port),
                control_requests=requests,
            )

        self.assertEqual(timeouts[0], 0.1)
        self.assertIn(0.0, timeouts)
        self.assertEqual(sent, [(0x7E0, bytes(8))])
        drained = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
            assert pulled.envelope is not None
            if isinstance(pulled.envelope.event, model.FrameRecord):
                drained.append(pulled.envelope.event.data[0])
        self.assertEqual(drained, [1, 2, 3, 4])

    def test_burst_receive_error_flushes_prior_frames_and_reports_terminal_error(self):
        inbox = dashboard_inbox.Inbox(frame_limit=100)
        port = inbox.producer(dashboard_inbox.Origin("source", 1, generation=1))

        class FailingBurstBus:
            def __init__(self, **_kwargs):
                self.calls = 0

            def recv(self, timeout):
                self.calls += 1
                if self.calls == 1:
                    return model.FrameRecord(0x180, b"\xaa" * 8, 1.0)
                raise RuntimeError("burst recv failed")

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=FailingBurstBus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(sources.PcanConfiguration(), threading.Event(), cast("Any", port))

        events = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
            assert pulled.envelope is not None
            events.append(pulled.envelope.event)
        frames = [e for e in events if isinstance(e, model.FrameRecord)]
        statuses = [e for e in events if isinstance(e, sources.SourceStatus)]
        self.assertEqual(len(frames), 1)
        self.assertEqual(statuses[-1].state, "error")
        self.assertIn("burst recv failed", statuses[-1].detail)

    def test_transient_pcan_overrun_error_does_not_disconnect(self):
        stop = threading.Event()
        inbox = dashboard_inbox.Inbox(frame_limit=100)
        port = inbox.producer(dashboard_inbox.Origin("source", 1, generation=1))

        class TransientOverrunBus:
            def __init__(self, **_kwargs):
                self.calls = 0

            def recv(self, timeout):
                self.calls += 1
                if self.calls == 1:
                    return model.FrameRecord(0x180, b"\x11" * 8, 1.0)
                if self.calls == 2:
                    raise RuntimeError("PCAN_ERROR_QOVERRUN: receive queue overrun")
                if self.calls == 3:
                    return model.FrameRecord(0x180, b"\x22" * 8, 1.01)
                stop.set()
                return None

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=TransientOverrunBus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(sources.PcanConfiguration(), stop, cast("Any", port))

        events = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
            assert pulled.envelope is not None
            events.append(pulled.envelope.event)
        frames = [e for e in events if isinstance(e, model.FrameRecord)]
        statuses = [e for e in events if isinstance(e, sources.SourceStatus)]
        self.assertEqual([f.data[0] for f in frames], [0x11, 0x22])
        self.assertEqual(statuses[-1].state, "stopped")

    def test_frame_clock_tolerates_micro_jitter_and_zero_timestamp_error_frame(self):
        clock = model.FrameClock(10.0)
        f1 = model.FrameRecord(0x280, bytes(8), timestamp=100.000, received_monotonic=10.500)
        f_err = model.FrameRecord(
            0x000, bytes(4), timestamp=0.0, received_monotonic=10.505, is_error_frame=True
        )
        f_jitter = model.FrameRecord(0x280, bytes(8), timestamp=99.999, received_monotonic=10.510)
        f2 = model.FrameRecord(0x280, bytes(8), timestamp=100.010, received_monotonic=10.520)

        t1 = clock.elapsed(f1, 10.500)
        te = clock.elapsed(f_err, 10.505)
        tj = clock.elapsed(f_jitter, 10.510)
        t2 = clock.elapsed(f2, 10.520)
        assert t1 is not None and te is not None and tj is not None and t2 is not None
        self.assertEqual([t1, te, tj, t2], sorted([t1, te, tj, t2]))
        self.assertGreaterEqual(t2, t1)


if __name__ == "__main__":
    unittest.main()
