"""Unit tests for plugin-scoped CAN RX live_only filtering, CAN batch TX, and unload cleanup."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
)

from nulz.controller import DashboardController
from nulz.inbox import Envelope, Origin
from nulz.model import FrameRecord, TelemetryModel
from nulz.plugins import create_plugin_host
from nulz.sources import ControlMailbox, ControlStatus


class _DummyAliveWorker:
    def is_alive(self) -> bool:
        return True


def _make_controller(td: str) -> DashboardController:
    host = create_plugin_host(include_entry_points=False, plugin_dirs=())
    return DashboardController(plugin_host=host, settings_path=Path(td) / "settings.json")


class PluginUiBusHooksTest(unittest.TestCase):
    def test_can_rx_listener_live_only_excludes_demo_and_replay_frames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = _make_controller(td)
            try:
                live_frames: list[tuple[int, bytes]] = []
                all_frames: list[tuple[int, bytes]] = []

                ctrl.add_can_rx_listener(
                    0x6F8,
                    lambda arb, data: live_frames.append((arb, data)),
                    live_only=True,
                )
                ctrl.add_can_rx_listener(
                    0x6F8,
                    lambda arb, data: all_frames.append((arb, data)),
                    live_only=False,
                )

                frame = FrameRecord(timestamp=1.0, arbitration_id=0x6F8, data=b"\x01\x02")

                # 1. Live CAN bus (not demo, not replay) -> both listeners fire.
                ctrl.demo_source = False
                ctrl.player = None
                ctrl._dispatch_can_rx(frame, from_capture=False)
                self.assertEqual(len(live_frames), 1)
                self.assertEqual(len(all_frames), 1)

                # 2. Demo mode -> live_only listener skips; default listener still fires.
                ctrl.demo_source = True
                ctrl._dispatch_can_rx(frame, from_capture=False)
                self.assertEqual(len(live_frames), 1)
                self.assertEqual(len(all_frames), 2)

                # 3. Replay mode -> live_only listener skips; default listener still fires.
                ctrl.demo_source = False
                ctrl.player = cast("Any", object())
                ctrl._dispatch_can_rx(frame, from_capture=False)
                self.assertEqual(len(live_frames), 1)
                self.assertEqual(len(all_frames), 3)

                # 4. Re-registering same callback updates live_only cleanly without duplicates.
                def _cb(arb: int, data: bytes) -> None:
                    live_frames.append((arb, data))

                ctrl.add_can_rx_listener(0x6F0, _cb, live_only=False)
                ctrl.add_can_rx_listener(0x6F0, _cb, live_only=True)
                ctrl.demo_source = True
                ctrl.player = None
                f6f0 = FrameRecord(timestamp=2.0, arbitration_id=0x6F0, data=b"\xaa")
                ctrl._dispatch_can_rx(f6f0, from_capture=False)
                self.assertEqual(len(live_frames), 1)
                ctrl.demo_source = False
                ctrl._dispatch_can_rx(f6f0, from_capture=False)
                self.assertEqual(len(live_frames), 2)
            finally:
                ctrl.close()

    def test_send_can_batch_pacing_bus_exclusive_and_quiet_plugin_can_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = _make_controller(td)
            try:
                mb = ControlMailbox(capacity=32)
                ctrl.control_requests = mb
                ctrl.control_active = True
                ctrl.pcan_listen_only = False
                ctrl.source_state = "connected"
                ctrl.worker = cast("Any", _DummyAliveWorker())

                ok = ctrl.send_can_batch(
                    0x6FF,
                    (b"\x01\x00", b"\x03\x01"),
                    spacing_s=0.025,
                    command="plugin_can",
                )
                self.assertTrue(ok)
                first = mb.get_nowait()
                second = mb.get_nowait()
                assert first is not None and second is not None
                self.assertEqual(first.can_id, 0x6FF)
                self.assertEqual(first.payload, b"\x01\x00")
                self.assertAlmostEqual(first.spacing, 0.025, places=6)
                self.assertFalse(first.final)
                self.assertEqual(second.payload, b"\x03\x01")
                self.assertTrue(second.final)
                self.assertEqual(first.request_id, second.request_id)

                # Bus-exclusive lease blocks plugin CAN TX fail-closed.
                ctrl.acquire_bus_exclusive("service_action")
                self.assertFalse(
                    ctrl.send_can_frame(0x6FF, b"\x02", spacing_s=0.025, command="plugin_can")
                )
                self.assertFalse(
                    ctrl.send_can_batch(0x6FF, (b"\x02",), spacing_s=0.025, command="plugin_can")
                )
                ctrl.release_bus_exclusive("service_action")
                self.assertTrue(
                    ctrl.send_can_frame(0x6FF, b"\x02", spacing_s=0.025, command="plugin_can")
                )

                # Quiet ControlStatus(sent, command='plugin_can') does not clobber control_status;
                # errors still surface.
                ctrl.set_control_status("idle")
                orig = Origin(resource="source", generation=ctrl.generation, instance_id=1)
                env_ok = Envelope(
                    origin=orig,
                    sequence=1,
                    event=ControlStatus(state="sent", detail="ok", command="plugin_can"),
                    accepted_at=1.0,
                )
                ctrl._pump_source_control_event(env_ok, 1.0, cast("Any", object()))
                self.assertEqual(ctrl.control_status, "idle")

                env_err = Envelope(
                    origin=orig,
                    sequence=2,
                    event=ControlStatus(state="error", detail="tx failed", command="plugin_can"),
                    accepted_at=1.1,
                )
                ctrl._pump_source_control_event(env_err, 1.1, cast("Any", object()))
                self.assertIn("tx failed", ctrl.control_status)
            finally:
                ctrl.close()

    def test_ui_plugin_context_uses_pump_rx_and_window_lifecycle_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctrl = _make_controller(td)
            try:
                rx_seen: list[int] = []
                lifecycle_seen: list[str] = []
                bridged_lc_callbacks: list[Any] = []

                class _HeadlessWindow:
                    def __init__(self, controller: DashboardController) -> None:
                        self.controller = controller
                        self.cues: list[str] = []

                    def play_audio_cue(self, cue_id: str) -> None:
                        self.cues.append(cue_id)

                class _BridgedWindow(_HeadlessWindow):
                    def register_bus_lifecycle_listener(self, fn: Any) -> None:
                        bridged_lc_callbacks.append(fn)

                    def unregister_bus_lifecycle_listener(self, fn: Any) -> None:
                        if fn in bridged_lc_callbacks:
                            bridged_lc_callbacks.remove(fn)

                class _Plugin:
                    manifest = PluginManifest(
                        plugin_id="acme.live_ui",
                        name="Acme Live UI",
                        version="1.0.0",
                        api_version=PLUGIN_API_VERSION,
                        capabilities=(),
                    )

                    def register_core(self, ctx: PluginContext) -> None:
                        del ctx

                    def register_ui(self, ctx: Any) -> None:
                        self.ctx = ctx
                        ctx.register_can_rx_listener(
                            0x6F8,
                            lambda arb, _data: rx_seen.append(arb),
                            live_only=True,
                        )
                        ctx.register_bus_lifecycle_listener(lifecycle_seen.append)
                        ctx.play_audio_cue("stream_start")

                # 1. Without a window lifecycle bridge, CAN RX uses pump-thread dispatch
                #    (never capture-thread _dispatch_can_rx) and bus lifecycle stays unhooked.
                plug = _Plugin()
                host = ctrl.plugin_host
                host.register_builtin(plug)
                host.load_core(include_entry_points=False, plugin_dirs=())
                headless_win = _HeadlessWindow(ctrl)
                host.load_ui(headless_win)

                self.assertEqual(headless_win.cues, ["stream_start"])
                frame = FrameRecord(timestamp=1.0, arbitration_id=0x6F8, data=b"\x01")
                ctrl.model = TelemetryModel()
                ctrl._dispatch_can_rx(frame, from_capture=True)
                self.assertEqual(rx_seen, [])
                ctrl._dispatch_pump_can_rx(frame)
                self.assertEqual(rx_seen, [0x6F8])
                ctrl.emit_bus_lifecycle("ecu_reset")
                self.assertEqual(lifecycle_seen, [])

                # Unload cleanly unsubscribes pump CAN RX listener.
                host.unload_plugin("acme.live_ui")
                ctrl._dispatch_pump_can_rx(frame)
                self.assertEqual(rx_seen, [0x6F8])

                # 2. With a window lifecycle bridge, lifecycle listeners register and clean up.
                host.register_builtin(_Plugin())
                host.load_core(include_entry_points=False, plugin_dirs=())
                bridged_win = _BridgedWindow(ctrl)
                host.load_ui(bridged_win)
                self.assertEqual(len(bridged_lc_callbacks), 1)
                bridged_lc_callbacks[0]("ecu_reset")
                self.assertEqual(lifecycle_seen, ["ecu_reset"])

                host.unload_plugin("acme.live_ui")
                self.assertEqual(bridged_lc_callbacks, [])
            finally:
                ctrl.close()


if __name__ == "__main__":
    unittest.main()
