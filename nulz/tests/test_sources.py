import sys
import threading
import time
import types
import unittest
from unittest import mock

from tools.can_dashboard import app, cli, controller as dashboard_controller, inbox as dashboard_inbox, model, presentation, settings as dashboard_settings, sources
from tools.logs import can_telemetry, can_telemetry_schema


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
                return None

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
            if isinstance(event, sources.SourceStatus) and event.state in {"connecting", "connected"}:
                new_decision.set()

        config = sources.PcanConfiguration(reset_channel=True)
        old = threading.Thread(target=sources.run_pcan, args=(config, old_stop, emit_old), name="old")
        new = threading.Thread(target=sources.run_pcan, args=(config, new_stop, emit_new), name="new")
        fake_can = types.SimpleNamespace(
            Bus=open_bus, BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}), \
                mock.patch.object(sources, "_reset_pcan_channel", side_effect=reset):
            try:
                old.start()
                self.assertTrue(old_connected.wait(1))
                old_stop.set()
                self.assertTrue(shutdown_entered.wait(1))
                if stop_through_app:
                    ctrl = app.DashboardController(
                        inbox=dashboard_inbox.Inbox(),
                        configurations=None,
                        on_source_status=lambda _s, _d: None,
                        on_stream_command=lambda _c: None,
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
            last_old_reset = max(index for index, action in enumerate(actions) if action == ("reset", "old"))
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
            Bus=mock.Mock(), BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        events = []
        with mock.patch.dict(sys.modules, {"can": fake_can}), \
                mock.patch.object(sources, "_reset_pcan_channel") as reset:
            sources.run_pcan(sources.PcanConfiguration(reset_channel=True), stopped, events.append)
        fake_can.Bus.assert_not_called()
        reset.assert_not_called()
        self.assertEqual(events[-1].state, "stopped")

    def test_connected_status_error_still_closes_bus_and_allows_retry(self):
        stop = threading.Event()
        shutdown = mock.Mock()
        bus = types.SimpleNamespace(shutdown=shutdown)

        def emit(event):
            if event.state == "connected":
                raise ValueError("status consumer failed")

        def retry_open(**_options):
            stop.set()
            return bus

        fake_can = types.SimpleNamespace(
            Bus=mock.Mock(return_value=bus),
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            with self.assertRaisesRegex(ValueError, "status consumer failed"):
                sources.run_pcan(sources.PcanConfiguration(), stop, emit)
            shutdown.assert_called_once_with()
            fake_can.Bus.side_effect = retry_open
            sources.run_pcan(sources.PcanConfiguration(), stop, lambda _event: None)
        self.assertEqual(shutdown.call_count, 2)


class PcanFrameSelectionTest(unittest.TestCase):
    def receive(self, records, *, can_id=model.DEFAULT_CAN_ID, listen_only=False, capture=None):
        stop = threading.Event()
        events = []

        class SoftwareFilteredBus:
            def __init__(self, **options):
                self.filters = options["can_filters"]
                self.records = iter(records)

            def recv(self, timeout):
                for record in self.records:
                    if self.filters is None or any(
                        row["extended"] == record.is_extended_id
                        and (row["can_id"] ^ record.arbitration_id) & row["can_mask"] == 0
                        for row in self.filters
                    ):
                        return record
                stop.set()
                return None

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=SoftwareFilteredBus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(
                sources.PcanConfiguration(can_id=can_id, listen_only=listen_only), stop, events.append,
                capture=capture,
            )
        return [event for event in events if isinstance(event, model.FrameRecord)]

    def test_raw_capture_precedes_display_selection_and_preserves_rtr_dlc(self):
        frames = [
            model.FrameRecord(0x123, b"\x01", 1),
            model.FrameRecord(0x1234, b"\x02", 2, is_extended_id=True),
            model.FrameRecord(0x456, b"", 3, is_remote_frame=True, dlc=8),
            model.FrameRecord(0x180, bytes(8), 4),
        ]
        captured = []

        def capture(frame):
            captured.append(frame)
            return frame

        displayed = self.receive(frames, capture=capture)
        self.assertEqual([f.arbitration_id for f in captured], [f.arbitration_id for f in frames])
        self.assertEqual(captured[2].dlc, 8)
        self.assertEqual([f.arbitration_id for f in displayed], [0x180])

    def test_live_errors_reach_the_model_and_visible_health_counter(self):
        generator = model.DemoGenerator()
        records = [
            model.FrameRecord(0, b"", 0.0, is_error_frame=True),
            *generator.group(1, 0.0),
            model.FrameRecord(0x1FFFFFFF, b"", 0.1, is_extended_id=True, is_error_frame=True),
        ]
        ctrl = app.DashboardController(
            model=model.DashboardModel("tuning", model.DEFAULT_CAN_ID, 1),
            inbox=dashboard_inbox.Inbox(),
            configurations=None,
        )
        for record in self.receive(records):
            ctrl.model.process_frame(record)
        self.assertEqual(ctrl.model.stats().error_frames, 2)
        self.assertEqual(ctrl.model.stats().completed_groups, 1)

        ctrl.source_state = "connected"
        view = ctrl.snapshot(time.monotonic())
        self.assertEqual(view.health.errors, 2)

    def test_needed_standard_data_arrive_and_unrelated_data_stay_excluded(self):
        for can_id in (model.DEFAULT_CAN_ID, 0x6E0):
            for listen_only in (False, True):
                with self.subTest(can_id=can_id, listen_only=listen_only):
                    generator = model.DemoGenerator(can_id)
                    expected = [*generator.group(1, 0.0), *generator.stock_context(1, 0.0, bus_detail=True)]
                    unrelated = model.FrameRecord(0x123, bytes(8), 0.0)
                    extended = model.FrameRecord(can_id, bytes(8), 0.0, is_extended_id=True)
                    records = self.receive(
                        [unrelated, *expected, extended], can_id=can_id, listen_only=listen_only,
                    )
                    self.assertEqual(
                        [(frame.arbitration_id, frame.data) for frame in records],
                        [(frame.arbitration_id, frame.data) for frame in expected],
                    )
                    delivered = {frame.arbitration_id for frame in records}
                    self.assertTrue({can_id, *model.OBSERVED_IDS} <= delivered)


class ReplayOptionTest(unittest.TestCase):
    def test_invalid_replay_speed_is_rejected_before_the_window_opens(self):
        for speed in ("0", "-1", "nan", "inf"):
            with self.subTest(speed=speed), mock.patch.object(
                app, "_launch_qt"
            ) as window:
                with self.assertRaises(SystemExit) as caught:
                    app.main(["--replay-speed", speed, "--no-log-file"])
                self.assertEqual(
                    str(caught.exception),
                    "replay speed must be positive",
                )
                window.assert_not_called()

    def test_replay_loop_is_a_command_line_option(self):
        self.assertFalse(app.build_parser().parse_args([]).replay_loop)
        self.assertTrue(
            app.build_parser().parse_args(["--replay-loop"]).replay_loop
        )


class PcanSourceTest(unittest.TestCase):
    def test_active_connection_sends_queued_stream_control(self):
        sent = []
        events = []
        requests = sources.queue.Queue()
        requests.put(sources.ControlRequest(
            "start",
            0x6F1,
            bytes.fromhex("54454C320201B632"),
        ))

        class FakeMessage:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        bus = types.SimpleNamespace(
            send=lambda message, timeout: sent.append((message, timeout))
        )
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
        self.assertEqual(sent[0][0].arbitration_id, 0x6F1)
        self.assertEqual(
            sent[0][0].data,
            bytes.fromhex("54454C320201B632"),
        )
        self.assertEqual(sent[0][1], 0.1)
        self.assertEqual(events[0].state, "sent")

    def test_listen_only_connection_rejects_stream_control(self):
        events = []
        requests = sources.queue.Queue()
        requests.put(sources.ControlRequest("stop", 0x6F1, bytes(8)))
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

        with mock.patch.dict(sys.modules, {"can": fake_can}), mock.patch.object(
            sources,
            "_reset_pcan_channel",
            side_effect=reset,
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

        with mock.patch.dict(sys.modules, {"can": fake_can}), mock.patch.object(
            sources,
            "_reset_pcan_channel",
            side_effect=reset,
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
        modules["can.interfaces.pcan.basic"].PCANBasic = FakePCANBasic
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
        self.assertTrue(
            app.build_parser().parse_args(["--listen-only"]).listen_only
        )
        with self.assertRaises(SystemExit), mock.patch.object(
            sys, "stderr"
        ):
            app.build_parser().parse_args(["--active"])


class DemoPageTest(unittest.TestCase):
    """The demo source applies the page commands of the PAGE menu."""

    FRAMES = app.load_configuration_frames(
        can_telemetry.DEFAULT_CONFIGURATION_FRAMES
    )["targets"]["JK08A"]

    def commands(self, generator, configuration_id):
        can_id, frames = can_telemetry_schema.configuration_commands(
            self.FRAMES, generator.profile, generator.can_id, configuration_id
        )
        return [
            sources.ControlRequest(command, can_id, payload, app.PAGE_FRAME_SPACING)
            for command, payload in frames
        ]

    @staticmethod
    def run_ticks(generator, requests, ticks, start=1):
        """Step the demo source tick by tick and return (control events,
        decoded snapshots)."""
        dashboard = model.DashboardModel("tuning", generator.can_id, 1)
        events = []
        snapshots = []
        for tick in range(start, start + ticks):
            elapsed = tick * model.BASE_TICK_SECONDS
            sources._demo_control(generator, requests, events.append)
            for frame in generator.group(tick, elapsed):
                snapshot = dashboard.process_frame(frame, now=elapsed)
                if snapshot is not None:
                    snapshots.append((
                        dashboard.raw["telemetry_page_configuration"],
                        dashboard.raw.get("rolling_launch_phase"),
                        dict(snapshot.fields),
                    ))
        return events, snapshots

    def queue(self, *requests):
        pending = sources.queue.Queue()
        for request in requests:
            pending.put(request)
        return pending

    def test_a_committed_configuration_is_echoed_with_alternating_groups(self):
        for configuration_id in (3, 4, 5, 6):
            with self.subTest(configuration=configuration_id):
                generator = model.DemoGenerator()
                requests = self.commands(generator, configuration_id)
                events, snapshots = self.run_ticks(
                    generator, self.queue(*requests), len(requests) + 4
                )
                self.assertEqual(
                    [(event.state, event.command) for event in events],
                    [("sent", request.command) for request in requests],
                )
                # One frame per tick; the COMMIT applies to its own tick.
                selectors = [selector for selector, _phase, _fields in snapshots]
                groups = generator.dynamic.configurations[configuration_id]
                self.assertEqual(selectors[: len(requests) - 1], [0] * (len(requests) - 1))
                self.assertEqual(
                    selectors[len(requests) - 1 :],
                    [configuration_id | (index % len(groups)) << 7 for index in range(5)],
                )
                for selector, _phase, fields in snapshots[len(requests) - 1 :]:
                    names = {field["name"] for field, _offset in groups[selector >> 7]}
                    self.assertLessEqual(names, set(fields))

    def test_default_reinstalls_configuration_zero(self):
        generator = model.DemoGenerator()
        requests = [*self.commands(generator, 4), *self.commands(generator, 0)]
        _events, snapshots = self.run_ticks(generator, self.queue(*requests), len(requests) + 1)
        self.assertEqual([selector for selector, *_rest in snapshots[-2:]], [0, 0])
        self.assertEqual(generator.page_configuration, 0)

    def test_a_rejected_frame_keeps_the_active_configuration(self):
        generator = model.DemoGenerator()
        for request in self.commands(generator, 3):
            self.assertTrue(generator.control(request.payload))
        set_frame, *_rest, commit = self.commands(generator, 4)
        corrupt = bytearray(set_frame.payload)
        corrupt[7] ^= 1
        cases = {
            "wrong CRC": [bytes(corrupt)],
            "COMMIT without SET": [commit.payload],
            "COMMIT of a partial staging": [set_frame.payload, commit.payload],
        }
        for name, payloads in cases.items():
            with self.subTest(name):
                accepted = [generator.control(payload) for payload in payloads]
                self.assertFalse(accepted[-1])
                self.assertEqual(generator.page_configuration, 3)

    def test_a_set_of_another_id_restarts_the_staging(self):
        generator = model.DemoGenerator()
        *sets_3, commit_3 = self.commands(generator, 3)
        *sets_4, commit_4 = self.commands(generator, 4)
        for request in (*sets_3, *sets_4):
            self.assertTrue(generator.control(request.payload))
        self.assertFalse(generator.control(commit_3.payload))
        self.assertEqual(generator.page_configuration, 0)
        for request in (*sets_3, *sets_4):
            generator.control(request.payload)
        self.assertTrue(generator.control(commit_4.payload))
        self.assertEqual(generator.page_configuration, 4)

    def test_active_snapshots_carry_the_hold_fields(self):
        generator = model.DemoGenerator()
        requests = self.commands(generator, 5)
        _events, snapshots = self.run_ticks(generator, self.queue(*requests), 215)
        active = [
            (selector, fields) for selector, phase, fields in snapshots if phase == 1
        ]
        self.assertGreater(len(active), 50)
        for selector, fields in active:
            if selector >> 7:
                self.assertEqual(fields["rolling_launch_accepted_button_raw"], 0x02)
                self.assertGreater(fields["rolling_launch_rpm_sample_raw"], 0)
            else:
                # RPM regulator, inputs valid, CANCEL, and actuation ready.
                self.assertEqual(fields["rolling_launch_status"], 0xBD)
                self.assertEqual(
                    fields["rolling_launch_selected_target_raw"],
                    model.DEMO_LAUNCH_TARGET,
                )

    def test_stream_commands_have_no_demo_counterpart(self):
        generator = model.DemoGenerator()
        events = []
        requests = self.queue(sources.ControlRequest("stop", 0x6F1, bytes(8)))
        sources._demo_control(generator, requests, events.append)
        self.assertEqual(
            events,
            [sources.ControlStatus(
                "error", "telemetry STOP has no demo counterpart", "stop"
            )],
        )

    def test_the_demo_takes_page_control(self):
        thread = mock.Mock()
        controller = app.DashboardController(
            profile="tuning",
            schema=None,
            configurations=None,
            model=object(),
            thread_factory=thread,
        )
        controller.start_demo(0x6F0, capture="capture", on_new_model=lambda _id: None)
        args = thread.call_args.kwargs["args"]
        self.assertIs(thread.call_args.kwargs["target"], sources.run_demo)
        self.assertIs(args[-1], controller.control_requests)
        self.assertTrue(controller.control_active)


class PageResendTest(unittest.TestCase):
    """The dashboard sends the confirmed configuration of the dynamic page
    again after an ECU restart of the demo source."""

    def setUp(self):
        self.values = []
        controller = app.DashboardController(
            model=model.DashboardModel("tuning", 0x6F0, 1),
            configurations=can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
            settings=dashboard_settings.Settings(),
            settings_path=None,
            on_control_status=self.values.append,
        )
        controller.control_requests = sources.queue.Queue(
            maxsize=app.CONTROL_QUEUE_SIZE
        )
        controller.worker = types.SimpleNamespace(is_alive=lambda: True)
        controller.control_active = True
        controller.demo_source = True
        self.controller = controller
        self.generator = model.DemoGenerator()
        self.tick = 0
        self.now = 0.0
        self.commands = []

    def run_ticks(self, ticks):
        """Step the demo source and the controller handling of its control
        reports and snapshots."""
        controller = self.controller
        for _index in range(ticks):
            self.tick += 1
            self.now += model.BASE_TICK_SECONDS
            events = []
            sources._demo_control(
                self.generator, controller.control_requests, events.append
            )
            for event in events:
                self.commands.append(event.command)
                controller.note_page_frame(event.command, event.state == "sent")
            for frame in self.generator.group(self.tick, self.now):
                snapshot = controller.model.process_frame(frame, now=self.now)
                if snapshot is not None:
                    controller.note_page_restart(snapshot)
                    controller.note_page_snapshot()

    def restart(self):
        """Restart the ECU: Default on the page and a tick from the start."""
        self.generator = model.DemoGenerator()
        self.tick = 0

    def select(self, configuration_id):
        self.controller.send_page_configuration(configuration_id)
        self.run_ticks(20)

    def test_an_ecu_restart_sends_the_confirmed_configuration_once(self):
        controller = self.controller
        self.select(5)
        self.assertEqual(controller.page_memory, 5)
        self.assertEqual(controller.page_metric("page_resend"), "on: Rolling Launch inputs")

        self.restart()
        self.run_ticks(40)

        self.assertIn(
            "Control: an ECU restart reset the page to Default;"
            " page configuration Rolling Launch inputs resent",
            self.values,
        )
        self.assertEqual(self.commands.count("page-commit"), 2)
        self.assertEqual(controller.model.page_configuration_id, 5)
        self.assertEqual(controller.page_echo(time.monotonic()), "confirmed")
        self.assertEqual(
            controller.page_metric("page_request"),
            "Rolling Launch inputs, resent after restart",
        )
        controller.report_page_echo(time.monotonic())
        self.assertEqual(
            self.values[-1],
            "Control: page configuration Rolling Launch inputs (resent) echoed",
        )

    def test_a_default_selection_sends_nothing_after_a_restart(self):
        self.select(4)
        self.select(0)
        self.assertIsNone(self.controller.page_memory)
        self.restart()
        self.run_ticks(40)
        self.assertEqual(self.commands.count("page-commit"), 1)
        self.assertEqual(self.commands.count("page-default"), 1)
        self.assertEqual(self.controller.model.page_configuration_id, 0)
        self.assertEqual(self.controller.page_metric("page_resend"), "on")

    def test_a_disabled_resend_reports_the_reset(self):
        self.controller.set_page_resend(False)
        self.assertEqual(self.values[-1], "Control: restart resend off")
        self.select(4)
        self.restart()
        self.run_ticks(40)
        self.assertEqual(self.commands.count("page-commit"), 1)
        self.assertEqual(
            self.values[-1],
            "Control: an ECU restart reset the page to Default;"
            " restart resend is off",
        )
        self.assertEqual(self.controller.page_metric("page_resend"), "off")

    def test_default_without_a_restart_is_reported_and_not_resent(self):
        self.select(3)
        # A failing slot clears the configuration within the run, as a
        # DEFAULT that the host did not send does.
        _can_id, ((_command, default),) = (
            can_telemetry_schema.configuration_commands(
                self.controller.matching_page_frames(),
                self.generator.profile, 0x6F0, 0,
            )
        )
        self.generator.control(default)
        self.run_ticks(20)
        self.assertEqual(self.controller.model.page_configuration_id, 0)
        self.assertEqual(self.commands.count("page-commit"), 1)
        self.assertIn(
            "Control error: the ECU reset the page to Default without a"
            " restart; Rolling Launch regulator is not resent",
            self.values,
        )

    def test_the_page_menu_toggles_the_resend(self):
        self.controller.set_page_resend(False)
        self.assertFalse(self.controller.settings.page_resend)
        self.assertEqual(self.controller.page_metric("page_resend"), "off")

    def test_an_unechoed_request_keeps_the_confirmed_configuration(self):
        self.select(3)
        self.controller.send_page_configuration(4)
        # The frames never reach the ECU, so the page keeps configuration 3.
        while not self.controller.control_requests.empty():
            self.controller.control_requests.get_nowait()
        self.run_ticks(20)
        self.assertEqual(self.controller.page_memory, 3)
        self.restart()
        self.run_ticks(40)
        self.assertEqual(self.controller.model.page_configuration_id, 3)


class ControlPacingTest(unittest.TestCase):
    def test_spaced_frames_wait_for_their_spacing(self):
        now = [10.0]
        pacing = sources.ControlPacing(clock=lambda: now[0])
        sent = []
        events = []
        requests = sources.queue.Queue()
        for index in range(3):
            requests.put(sources.ControlRequest(
                "page-set", 0x6F1, bytes((0xC1, index, 0, 0, 0, 0, 0, 0)), 0.02
            ))

        class FakeMessage:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        bus = types.SimpleNamespace(
            send=lambda message, timeout: sent.append(message.data[1])
        )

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
        requests.put(sources.ControlRequest("stop", 0x6F1, bytes(8)))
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


class DashboardPresentationTest(unittest.TestCase):
    @staticmethod
    def control_controller(*, active):
        values = []
        controller = app.DashboardController(
            model=types.SimpleNamespace(
                can_id=0x6F0,
                decoder=types.SimpleNamespace(
                    schema=can_telemetry.load_schema()[0]
                ),
            ),
            configurations=None,
            on_control_status=values.append,
        )
        controller.control_requests = sources.queue.Queue(maxsize=8)
        controller.worker = types.SimpleNamespace(is_alive=lambda: True)
        controller.control_active = active
        return controller, values

    @staticmethod
    def page_controller(*, queued=0):
        values = []
        controller = app.DashboardController(
            model=model.DashboardModel("tuning", 0x6F0, 1),
            configurations=can_telemetry.DEFAULT_CONFIGURATION_FRAMES,
            on_control_status=values.append,
        )
        controller.control_requests = sources.queue.Queue(
            maxsize=app.CONTROL_QUEUE_SIZE
        )
        for _index in range(queued):
            controller.control_requests.put_nowait(None)
        controller.worker = types.SimpleNamespace(is_alive=lambda: True)
        controller.control_active = True
        controller.demo_source = True
        return controller, values

    def test_the_menu_offers_the_configurations_with_frames(self):
        controller, _values = self.page_controller()
        labels = controller.model.configuration_labels
        self.assertEqual(sorted(labels), [0, 1, 2, 3, 4, 5, 6])
        self.assertEqual(
            sorted(app.offered_configurations(labels, controller.matching_page_frames())),
            [0, 3, 4, 5, 6],
        )
        self.assertEqual(app.offered_configurations(labels, None), {})

    def test_a_page_configuration_queues_its_spaced_frames(self):
        controller, values = self.page_controller()

        controller.send_page_configuration(3)

        requests = []
        while not controller.control_requests.empty():
            requests.append(controller.control_requests.get_nowait())
        self.assertEqual(
            [request.command for request in requests],
            ["page-set"] * 4 + ["page-commit"],
        )
        self.assertTrue(all(request.can_id == 0x6F1 for request in requests))
        self.assertTrue(
            all(request.spacing == app.PAGE_FRAME_SPACING for request in requests)
        )
        self.assertGreaterEqual(app.PAGE_FRAME_SPACING, 0.02)
        self.assertEqual(
            values[-1], "Control: page configuration Rolling Launch regulator queued"
        )
        self.assertEqual(controller.page_request.configuration_id, 3)

    def test_single_active_page_transaction_and_frame_failure_handling(self):
        controller, values = self.page_controller()
        self.assertTrue(controller.send_page_configuration(3))
        first_tx = controller.page_request
        # A second overlapping request is rejected while the first is active.
        self.assertFalse(controller.send_page_configuration(4))
        self.assertIn("already in progress", values[-1])
        self.assertEqual(controller.page_request.request_id, first_tx.request_id)

        controller.model.schema_verified = True
        controller.model.page_configuration = 0x03
        # A frame status for a wrong request_id commits nothing.
        controller.note_page_frame("page-commit", True, request_id=first_tx.request_id + 99)
        controller.note_page_snapshot()
        self.assertEqual(controller.page_echo(0.0), "waiting")
        # Any frame failure ends the transaction and blocks later commit.
        controller.note_page_frame("page-set", False, request_id=first_tx.request_id)
        self.assertEqual(controller.page_request.phase, "failed")
        controller.note_page_frame("page-commit", True, request_id=first_tx.request_id)
        controller.note_page_snapshot()
        self.assertEqual(controller.page_echo(0.0), "not echoed")

        # After failure, a new request is admitted and confirmed by final commit + echo.
        self.assertTrue(controller.send_page_configuration(4))
        second_tx = controller.page_request
        controller.model.page_configuration = 0x04
        controller.note_page_frame("page-commit", True, request_id=second_tx.request_id)
        controller.note_page_snapshot()
        self.assertEqual(controller.page_echo(0.0), "confirmed")

    def test_a_page_configuration_is_confirmed_by_its_echo(self):
        controller, values = self.page_controller()
        self.assertTrue(controller.send_page_configuration(4))
        tx = controller.page_request
        deadline = tx.deadline
        self.assertEqual(controller.page_echo(deadline - 0.5), "waiting")
        # A snapshot before the final frame leaves confirms nothing.
        controller.model.schema_verified = True
        controller.model.page_configuration = 0x84
        controller.note_page_snapshot()
        self.assertEqual(controller.page_echo(deadline - 0.1), "waiting")
        for _index in range(6):
            controller.note_page_frame("page-set", True, request_id=tx.request_id)
        controller.note_page_frame("page-commit", True, request_id=tx.request_id)
        controller.note_page_snapshot()
        self.assertEqual(controller.page_echo(deadline), "confirmed")
        controller.report_page_echo(deadline)
        self.assertEqual(
            values[-1],
            "Control: page configuration Rolling Launch actuation echoed",
        )
        self.assertEqual(controller.page_metric("page_group"), 1)
        self.assertEqual(
            controller.page_metric("page_configuration"),
            "Rolling Launch actuation",
        )

        # A timed-out request reports not echoed and cannot be unlocked late.
        controller2, values2 = self.page_controller()
        self.assertTrue(controller2.send_page_configuration(4))
        deadline2 = controller2.page_request.deadline
        controller2.evaluate_page_timeouts(deadline2 + 0.1)
        self.assertEqual(controller2.page_echo(deadline2 + 0.1), "not echoed")
        controller2.report_page_echo(deadline2 + 0.1)
        self.assertEqual(
            values2[-1],
            "Control error: page configuration Rolling Launch actuation not echoed",
        )
        controller2.model.schema_verified = True
        controller2.model.page_configuration = 0x84
        controller2.note_page_snapshot()
        self.assertEqual(controller2.page_echo(deadline2 + 0.2), "not echoed")

    def test_a_page_configuration_needs_room_frames_and_a_defined_id(self):
        controller, values = self.page_controller(queued=app.CONTROL_QUEUE_SIZE - 4)
        controller.send_page_configuration(3)
        self.assertEqual(values[-1], "Control error: command queue is full")
        self.assertIsNone(controller.page_request)

        controller, values = self.page_controller()
        controller.send_page_configuration(9)
        self.assertEqual(values[-1], "Control error: configuration 9 is undefined")
        # A historical configuration decodes but has no frames to install.
        controller.send_page_configuration(1)
        self.assertEqual(values[-1], "Control error: configuration 1 is undefined")

        controller.configuration_frames = None
        controller.send_page_configuration(3)
        self.assertEqual(
            values[-1], "Control error: the configuration frames are not loaded"
        )
        self.assertTrue(controller.control_requests.empty())

    def test_stream_start_queues_schema_declared_control_frame(self):
        controller, values = self.control_controller(active=True)

        controller.send_stream_command("start")

        queued = controller.control_requests.get_nowait()
        self.assertEqual(
            (queued.command, queued.can_id, queued.payload),
            ("start", 0x6F1, bytes.fromhex("54454C320201B632")),
        )
        self.assertEqual(queued.request_id, 1)
        self.assertEqual(values[-1], "Control: START queued")

    def test_stream_toggle_sends_the_pending_command(self):
        controller, _values = self.control_controller(active=True)
        controller.stream_command = "stop"

        controller.toggle_stream()

        self.assertEqual(
            controller.control_requests.get_nowait().command,
            "stop",
        )

    def test_confirmed_stream_command_flips_the_stream_state(self):
        commands = []
        ctrl = app.DashboardController(
            inbox=dashboard_inbox.Inbox(),
            model=object(),
            configurations=None,
            on_stream_command=commands.append,
        )
        ctrl.generation = 3
        port = ctrl.allocate_source_port()
        port.post(
            sources.ControlStatus(
                "sent",
                "telemetry START sent on 0x6F1",
                "start",
            )
        )

        ctrl.pump()

        self.assertEqual(ctrl.stream_command, "stop")
        self.assertEqual(commands, ["stop"])

    def test_stream_control_requires_active_connection(self):
        controller, values = self.control_controller(active=False)

        controller.send_stream_command("stop")

        self.assertTrue(controller.control_requests.empty())
        self.assertIn("ACK enabled", values[-1])

    def test_cvtc_target_labels_match_recovered_roles(self):
        metrics = {
            metric.key: metric.label
            for _tab, panels in presentation.default().tabs
            for _title, panel_metrics in panels
            for metric in panel_metrics
        }
        self.assertEqual(
            metrics["intake_cvtc_target"],
            "Intake CVTC target",
        )
        self.assertEqual(
            metrics["exhaust_cvtc_target"],
            "Exhaust CVTC target",
        )

    def test_default_recording_name_is_generic_and_has_no_extension(self):
        with mock.patch.object(
            dashboard_controller.time,
            "strftime",
            return_value="2026-08-20_01-21-52",
        ):
            name = app.default_recording_name()

        self.assertEqual(
            name,
            f"2026-08-20_01-21-52_vq-can-telemetry-v{app.__version__}",
        )
        self.assertFalse(name.endswith(".mlg"))

    def test_standard_can_id_parser_rejects_invalid_ui_values(self):
        self.assertEqual(cli.parse_standard_can_id("0x6f0"), 0x6F0)
        for value in ("", "invalid", "0", "0x7ff", "0x800"):
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError,
                "0x001..0x7FE",
            ):
                cli.parse_standard_can_id(value)

    def test_invalid_reconnect_stops_existing_source_before_error(self):
        statuses = []
        controller = app.DashboardController(
            model=object(),
            configurations=None,
            on_source_status=lambda state, detail: statuses.append((state, detail)),
        )
        stop_recording = mock.Mock()
        controller.start_pcan(
            "PCAN_USBBUS1",
            "invalid",
            listen_only=False,
            on_stop_recording=stop_recording,
        )

        stop_recording.assert_called_once_with()
        self.assertEqual(
            statuses[-1],
            ("error", "data CAN ID must be in 0x001..0x7FE"),
        )

    def test_recording_ignores_frames_received_before_start(self):
        clock = model.FrameClock(10.0)
        before = model.FrameRecord(
            0x6F0,
            bytes(8),
            received_monotonic=9.9,
        )
        after = model.FrameRecord(
            0x6F0,
            bytes(8),
            received_monotonic=10.25,
        )
        later = model.FrameRecord(
            0x6F0,
            bytes(8),
            received_monotonic=10.40,
        )
        self.assertIsNone(clock.elapsed(before, 11.0))
        self.assertAlmostEqual(clock.elapsed(after, 11.0), 0.25)
        self.assertAlmostEqual(clock.elapsed(later, 11.0), 0.40)

    def test_recording_separates_frames_dequeued_in_one_burst(self):
        clock = model.FrameClock(10.0)
        burst = [
            model.FrameRecord(
                0x6F0,
                bytes(8),
                timestamp=1787740137.000000,
                received_monotonic=10.5,
            ),
            model.FrameRecord(
                0x6F0,
                bytes(8),
                timestamp=1787740137.000216,
                received_monotonic=10.5,
            ),
            model.FrameRecord(
                0x6F0,
                bytes(8),
                timestamp=1787740137.015000,
                received_monotonic=10.5,
            ),
        ]
        elapsed = [clock.elapsed(frame, 11.0) for frame in burst]

        self.assertTrue(clock.source_clock)
        self.assertAlmostEqual(elapsed[0], 0.5)
        self.assertAlmostEqual(elapsed[1], 0.500216, places=6)
        self.assertAlmostEqual(elapsed[2], 0.515, places=6)
        ticks = [round(value * 100_000) for value in elapsed]
        self.assertEqual(len(set(ticks)), len(ticks))

    def test_recording_uses_the_host_clock_without_interface_time(self):
        clock = model.FrameClock(10.0)
        first = model.FrameRecord(0x6F0, bytes(8), received_monotonic=10.5)
        second = model.FrameRecord(0x6F0, bytes(8), received_monotonic=10.53)

        self.assertAlmostEqual(clock.elapsed(first, 11.0), 0.5)
        self.assertAlmostEqual(clock.elapsed(second, 11.0), 0.53)
        self.assertFalse(clock.source_clock)

    def test_recording_abandons_a_stepping_interface_clock(self):
        clock = model.FrameClock(10.0)
        first = model.FrameRecord(
            0x6F0,
            bytes(8),
            timestamp=0.0,
            received_monotonic=10.5,
        )
        stepped = model.FrameRecord(
            0x6F0,
            bytes(8),
            timestamp=1787740137.0,
            received_monotonic=10.515,
        )
        after = model.FrameRecord(
            0x6F0,
            bytes(8),
            timestamp=1787740137.015,
            received_monotonic=10.53,
        )

        self.assertAlmostEqual(clock.elapsed(first, 11.0), 0.5)
        self.assertAlmostEqual(clock.elapsed(stepped, 11.0), 0.515)
        self.assertFalse(clock.source_clock)
        self.assertAlmostEqual(clock.elapsed(after, 11.0), 0.53)

    def test_recording_elapsed_never_decreases(self):
        clock = model.FrameClock(10.0)
        frames = [
            model.FrameRecord(
                0x6F0,
                bytes(8),
                timestamp=100.0,
                received_monotonic=10.5,
            ),
            model.FrameRecord(
                0x6F0,
                bytes(8),
                timestamp=99.5,
                received_monotonic=10.52,
            ),
            model.FrameRecord(
                0x6F0,
                bytes(8),
                timestamp=99.6,
                received_monotonic=10.54,
            ),
        ]
        elapsed = [clock.elapsed(frame, 11.0) for frame in frames]

        self.assertEqual(elapsed, sorted(elapsed))
        self.assertFalse(clock.source_clock)
        self.assertAlmostEqual(elapsed[1], 0.52)
        self.assertAlmostEqual(elapsed[2], 0.54)

    def test_retired_source_events_stay_ordered_without_mutating_active_state(self):
        statuses = []
        controller = app.DashboardController(
            inbox=dashboard_inbox.Inbox(frame_limit=1),
            configurations=None,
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
        self.assertEqual(old_port.post(model.FrameRecord(0x6F0, bytes(8))), "sealed")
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
        frame = model.FrameRecord(0x6F0, bytes(8))
        status = sources.SourceStatus("error", "receive failed")
        self.assertEqual(port.post(frame), "accepted")
        self.assertEqual(port.post(model.FrameRecord(0x6F0, b"\x01" * 8)), "frame_limit")
        self.assertEqual(port.post(status), "accepted")

        first = inbox.try_pop()
        second = inbox.try_pop()
        self.assertEqual(first.envelope.event, frame)
        self.assertEqual(second.envelope.event, status)
        self.assertEqual(inbox.try_stats(port).port_frame_limit_drops, 1)

    def test_nonfinite_values_render_as_missing(self):
        metric = presentation.Metric("gps_lat", "GPS", "deg", 6)
        self.assertEqual(app.format_metric(metric, float("nan")), "--")
        self.assertEqual(app.format_metric(metric, float("inf")), "--")

    def test_cli_rejects_nonfinite_replay_speed_before_tk_initialization(self):
        for value in ("nan", "inf"):
            with self.subTest(value=value), self.assertRaisesRegex(
                SystemExit,
                "replay speed must be positive",
            ):
                app.main(["--replay-speed", value, "--no-auto-connect"])


class PageIdentityTest(unittest.TestCase):
    def setUp(self):
        self.controller, self.status = DashboardPresentationTest.page_controller()
        self.controller.demo_source = False
        self.controller.page_run = 1
        current_model = self.controller.model
        current_model.last_snapshot_monotonic = time.monotonic()
        current_model.decoder._schema_verified = True
        current_model.decoder.reported_identity = current_model.decoder.expected_identity

    def verify(self, *calibration_ids):
        controller = self.controller
        self.assertTrue(controller.verify_page_identity())
        request = controller.control_requests.get_nowait()
        self.assertEqual(request.command, sources.IDENTIFY_ECU)
        self.assertEqual(request.can_id, 0x7E0)
        self.assertEqual(request.payload, bytes.fromhex("02 09 04 00 00 00 00 00"))
        controller.note_ecu_identity(
            sources.EcuIdentity(request.identity_run, calibration_ids)
        )

    def test_only_the_reported_rom_supplies_frames(self):
        controller = self.controller
        controller.send_page_configuration(0)
        controller.send_page_configuration(3)
        self.assertTrue(controller.control_requests.empty())
        self.verify("1JK00D")
        self.assertEqual(controller.matching_page_frames()["rom"], "JK00D")
        self.assertEqual(app.offered_configurations(
            controller.model.configuration_labels, controller.matching_page_frames(),
        ), {0: "Default"})
        controller.send_page_configuration(3)
        self.assertTrue(controller.control_requests.empty())
        controller.send_page_configuration(0)
        req0 = controller.control_requests.get_nowait()
        self.assertEqual(req0.command, "page-default")
        controller.model.schema_verified = True
        controller.model.page_configuration = 0
        controller.note_page_frame("page-default", True, request_id=req0.request_id)
        controller.note_page_snapshot()

        self.verify("1JK08A")
        controller.send_page_configuration(3)
        frames = controller.matching_page_frames()["configurations"][0]["frames"]
        self.assertEqual(
            [controller.control_requests.get_nowait().payload for _ in frames],
            [bytes.fromhex(frame) for frame in frames],
        )

    def test_unknown_ambiguous_or_missing_documents_refuse_even_default(self):
        controller = self.controller
        for ids in ((), ("UNKNOWN",), ("prefix-JK08A",), ("JK08A", "JK00D")):
            with self.subTest(ids=ids):
                self.verify(*ids)
                controller.send_page_configuration(0)
                self.assertTrue(controller.control_requests.empty())
        controller.configuration_frames = controller.configuration_frames["targets"]["JK08A"]
        self.verify("JK00D")
        controller.send_page_configuration(0)
        self.assertTrue(controller.control_requests.empty())
        self.verify("JK08A")
        self.assertEqual(controller.matching_page_frames()["rom"], "JK08A")

    def test_wire_mismatch_and_a_stale_snapshot_block_transmission(self):
        self.verify("JK08A")
        controller = self.controller
        decoder = controller.model.decoder
        decoder.reported_identity = (0, 0, 0)
        controller.send_page_configuration(3)
        self.assertTrue(controller.control_requests.empty())
        decoder.reported_identity = decoder.expected_identity
        controller.model.last_snapshot_monotonic -= 2
        controller.send_page_configuration(3)
        self.assertTrue(controller.control_requests.empty())

    def test_restart_revokes_pending_frames_and_resends_only_to_the_same_rom(self):
        controller = self.controller
        controller.settings = dashboard_settings.Settings()
        self.verify("JK08A")
        controller.send_page_configuration(3)
        queued = controller.control_requests.get_nowait()
        while not controller.control_requests.empty():
            controller.control_requests.get_nowait()
        controller.page_memory, controller.page_memory_rom = 3, "JK08A"
        controller.model.schema_verified = True
        controller.model.page_configuration = 0
        controller.note_page_restart(types.SimpleNamespace(run=2))
        self.assertFalse(queued.identity_valid.is_set())
        self.assertIsNone(controller.page_request)
        self.assertEqual(controller.control_requests.get_nowait().identity_run, 2)
        controller.note_ecu_identity(sources.EcuIdentity(1, ("JK08A",)))
        self.assertIsNone(controller.page_rom)
        controller.note_ecu_identity(sources.EcuIdentity(2, ("JK00D",)))
        self.assertTrue(controller.control_requests.empty())

        controller.note_page_restart(types.SimpleNamespace(run=3))
        self.assertEqual(controller.control_requests.get_nowait().identity_run, 3)
        controller.note_ecu_identity(sources.EcuIdentity(3, ("JK08A",)))
        self.assertTrue(controller.page_request.resent)
        self.assertGreater(controller.control_requests.qsize(), 1)


class CalibrationReadTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.pacing = sources.ControlPacing(clock=lambda: self.now)
        self.bus = mock.Mock()
        self.can = types.SimpleNamespace(Message=types.SimpleNamespace, CanError=OSError)
        self.events = []
        self.requests = sources.queue.Queue()

    def send(self, *, listen_only=False):
        sources._send_control_requests(
            self.bus, self.can, sources.PcanConfiguration(listen_only=listen_only),
            self.requests, self.events.append, self.pacing,
        )

    def identify(self, *, listen_only=False):
        self.requests.put(sources.ControlRequest(
            sources.IDENTIFY_ECU, 0x7E0, sources.CALIBRATION_REQUEST, identity_run=2,
        ))
        self.send(listen_only=listen_only)

    def receive(self, payload, can_id=0x7E8, **flags):
        frame = model.FrameRecord(can_id, bytes.fromhex(payload), **flags) if payload else None
        sources._read_calibration(self.bus, self.can, frame, self.events.append, self.pacing)

    def test_the_physical_id_and_iso_tp_sequence_bind_a_complete_response(self):
        self.identify()
        self.receive("10 13 49 04 01 31 4A 4B", can_id=0x7E9)
        self.receive("10 13 49 04 01 31 4A 4B", is_extended_id=True)
        self.assertEqual(self.bus.send.call_count, 1)
        self.receive("10 13 49 04 01 31 4A 4B")
        flow = self.bus.send.call_args.args[0]
        self.assertEqual((flow.arbitration_id, flow.data), (0x7E0, sources.CALIBRATION_FLOW_CONTROL))
        self.receive("21 30 38 41 00 00 00 00")
        self.assertEqual(self.events, [])
        self.receive("22 00 00 00 00 00 00 00")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("1JK08A",))])

    def test_nissan_21_10_opens_10_c0_session_after_nrc_80_and_restores_default_session(self):
        self.identify()
        self.assertEqual(self.bus.send.call_count, 1)
        # Real JDM JK08A: OBD 09 04 -> NRC 0x11, 21 10 in default session -> NRC 0x80.
        self.receive("03 7F 09 11 00 00 00 00")
        self.assertEqual(self.bus.send.call_count, 2)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.NISSAN_CAN_ECUID_REQUEST),
        )
        self.receive("03 7F 21 80 00 00 00 00")
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 3)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.NISSAN_DIAG_SESSION_REQUEST),
        )
        # JK08A 0x000C76BE replies 02 50 C0.
        self.receive("02 50 C0 00 00 00 00 00")
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 4)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.NISSAN_CAN_ECUID_REQUEST),
        )
        # Exact JK08A 0x000C7B98 multi-frame 0x61 0x10 response carrying "1JK08A00000".
        self.receive("10 0D 61 10 31 4A 4B 30")
        self.assertEqual(self.bus.send.call_count, 5)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.CALIBRATION_FLOW_CONTROL),
        )
        self.receive("21 38 41 30 30 30 30 30")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("1JK08A", "1JK08A00000"))])
        # Restores default session 0x10 0x81 cleanly after reading identity.
        self.assertEqual(self.bus.send.call_count, 6)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.NISSAN_DEFAULT_SESSION_REQUEST),
        )

    def test_nissan_21_10_fallback_recovers_after_obd09_nrc(self):
        self.identify()
        self.assertEqual(self.bus.send.call_count, 1)
        # JDM JK08A rejects OBD 09 04 with NRC 0x11 and serves 0x21 0x10 via handler 0x000C7B98.
        self.receive("03 7F 09 11 00 00 00 00")
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 2)
        fallback = self.bus.send.call_args.args[0]
        self.assertEqual((fallback.arbitration_id, fallback.data), (0x7E0, sources.NISSAN_CAN_ECUID_REQUEST))
        # Exact JK08A multi-frame 0x61 0x10 response carrying "1JK08A00000" (13 bytes).
        self.receive("10 0D 61 10 31 4A 4B 30")
        self.assertEqual(self.bus.send.call_count, 3)
        flow = self.bus.send.call_args.args[0]
        self.assertEqual((flow.arbitration_id, flow.data), (0x7E0, sources.CALIBRATION_FLOW_CONTROL))
        self.receive("21 38 41 30 30 30 30 30")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("1JK08A", "1JK08A00000"))])

    def test_nissan_1a_81_fallback_recovers_after_obd09_and_21_10_nrc(self):
        self.identify()
        self.assertEqual(self.bus.send.call_count, 1)
        self.receive("03 7F 09 12 00 00 00 00")
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 2)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.NISSAN_CAN_ECUID_REQUEST),
        )
        self.receive("03 7F 21 11 00 00 00 00")
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 3)
        fallback = self.bus.send.call_args.args[0]
        self.assertEqual((fallback.arbitration_id, fallback.data), (0x7E0, sources.NISSAN_ECUID_REQUEST))
        # Single-frame Nissan 0x1A 0x81 response carrying "1JK08A".
        self.receive("07 5A 31 4A 4B 30 38 41")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("1JK08A",))])

    def test_nissan_fallback_chain_runs_after_phase_timeouts(self):
        self.identify()
        self.now += sources.CALIBRATION_OBD_PHASE_TIMEOUT
        self.receive(None)
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 2)
        self.assertEqual(
            (self.bus.send.call_args.args[0].arbitration_id, self.bus.send.call_args.args[0].data),
            (0x7E0, sources.NISSAN_CAN_ECUID_REQUEST),
        )
        self.now += sources.CALIBRATION_OBD_PHASE_TIMEOUT
        self.receive(None)
        self.assertEqual(self.events, [])
        self.assertEqual(self.bus.send.call_count, 3)
        fallback = self.bus.send.call_args.args[0]
        self.assertEqual((fallback.arbitration_id, fallback.data), (0x7E0, sources.NISSAN_ECUID_REQUEST))
        # Multi-frame Nissan 0x1A 0x81 response with echoed LID 0x81 ("1ND0A").
        self.receive("10 08 5A 81 31 4E 44 30")
        self.assertEqual(self.bus.send.call_count, 4)
        self.receive("21 41 00 00 00 00 00 00")
        self.assertEqual(self.events, [sources.EcuIdentity(2, ("1ND0A",))])

    def test_timeout_negative_response_and_bad_sequence_leave_identity_unavailable(self):
        self.identify()
        self.receive("03 7F 09 11 00 00 00 00")
        self.receive("03 7F 21 11 00 00 00 00")
        self.receive("03 7F 1A 11 00 00 00 00")
        self.identify()
        self.receive("10 13 49 04 01 31 4A 4B")
        self.receive("22 00 00 00 00 00 00 00")
        self.identify()
        self.now += sources.CALIBRATION_TIMEOUT
        self.receive(None)
        self.assertEqual(
            [(event.run, event.calibration_ids) for event in self.events],
            [(2, ())] * 3,
        )
        self.assertTrue(all(event.reason for event in self.events))

    def test_passive_connection_and_revoked_page_frames_do_not_transmit(self):
        self.identify(listen_only=True)
        active = threading.Event()
        self.requests.put(sources.ControlRequest("page-default", 0x6F1, bytes(8), identity_valid=active))
        self.send()
        self.bus.send.assert_not_called()
        self.assertEqual([event.state for event in self.events], ["error", "error"])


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
                    requests.put_nowait(
                        sources.ControlRequest("start", 0x6F1, bytes(8))
                    )
                if self.count <= 4:
                    return model.FrameRecord(0x180, bytes([self.count]) * 8, 10.0 + self.count * 0.01)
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
                port,
                control_requests=requests,
            )

        self.assertEqual(timeouts[0], 0.1)
        self.assertIn(0.0, timeouts)
        self.assertEqual(sent, [(0x6F1, bytes(8))])
        drained = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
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
                    return model.FrameRecord(0x180, b"\xAA" * 8, 1.0)
                raise RuntimeError("burst recv failed")

            def shutdown(self):
                pass

        fake_can = types.SimpleNamespace(
            Bus=FailingBurstBus,
            BusState=types.SimpleNamespace(PASSIVE="passive", ACTIVE="active"),
        )
        with mock.patch.dict(sys.modules, {"can": fake_can}):
            sources.run_pcan(sources.PcanConfiguration(), threading.Event(), port)

        events = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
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
            sources.run_pcan(sources.PcanConfiguration(), stop, port)

        events = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
            events.append(pulled.envelope.event)
        frames = [e for e in events if isinstance(e, model.FrameRecord)]
        statuses = [e for e in events if isinstance(e, sources.SourceStatus)]
        self.assertEqual([f.data[0] for f in frames], [0x11, 0x22])
        self.assertEqual(statuses[-1].state, "stopped")

    def test_frame_clock_tolerates_micro_jitter_and_zero_timestamp_error_frame(self):
        clock = model.FrameClock(10.0)
        f1 = model.FrameRecord(0x6F0, bytes(8), timestamp=100.000, received_monotonic=10.500)
        f_err = model.FrameRecord(
            0x000, bytes(4), timestamp=0.0, received_monotonic=10.505, is_error_frame=True
        )
        f_jitter = model.FrameRecord(0x6F0, bytes(8), timestamp=99.999, received_monotonic=10.510)
        f2 = model.FrameRecord(0x6F0, bytes(8), timestamp=100.010, received_monotonic=10.520)

        t1 = clock.elapsed(f1, 10.500)
        te = clock.elapsed(f_err, 10.505)
        tj = clock.elapsed(f_jitter, 10.510)
        t2 = clock.elapsed(f2, 10.520)
        self.assertTrue(clock.source_clock)
        self.assertEqual([t1, te, tj, t2], sorted([t1, te, tj, t2]))
        self.assertAlmostEqual(t2 - tj, 0.010)


if __name__ == "__main__":
    unittest.main()
