"""Offscreen PySide6 tests for plugin toolbar/pill UI slots and scoped GUI-thread bus hooks."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    MenuContribution,
    MenuItemSpec,
    PluginContext,
    PluginManifest,
    StatusPillSpec,
)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QToolButton

from nulz.controller import DashboardController
from nulz.model import FrameRecord
from nulz.plugins import create_plugin_host
from nulz.qt_ui.shell import DashboardMainWindow
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtPluginUiHooksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = ensure_qt_app()

    def test_plugin_toolbar_pill_audio_cue_and_scoped_bus_hooks_live_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            host = create_plugin_host(include_entry_points=False, plugin_dirs=())
            rx_frames: list[int] = []
            lc_events: list[str] = []
            cues_played: list[str] = []

            class _SampleUiPlugin:
                manifest = PluginManifest(
                    plugin_id="acme.toolbar_plug",
                    name="Acme Platform",
                    version="1.0.0",
                    api_version=PLUGIN_API_VERSION,
                    capabilities=("toolbar", "status_pill", "menu"),
                )

                def register_core(self, ctx: PluginContext) -> None:
                    del ctx

                def register_ui(self, ctx: Any) -> None:
                    ctx.register_toolbar("acme", "Acme Platform")
                    ctx.register_status_pill(
                        StatusPillSpec(
                            pill_id="acme.stream",
                            label="Acme Stream",
                            factory=self._build_pill,
                        )
                    )
                    ctx.register_menu(
                        MenuContribution(
                            menu_id="acme.controls",
                            title="Acme Controls",
                            parent_menu="ecu",
                            items=(MenuItemSpec(item_id="ping", label="Ping Acme"),),
                        )
                    )
                    ctx.register_can_rx_listener(
                        0x6F8,
                        lambda arb, _data: rx_frames.append(arb),
                        live_only=True,
                    )
                    ctx.register_bus_lifecycle_listener(lc_events.append)
                    ctx.play_audio_cue("stream_start")

                @staticmethod
                def _build_pill(window: DashboardMainWindow) -> QToolButton:
                    btn = QToolButton(window)
                    btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                    btn.setText("Acme: OFF")
                    return btn

            host.register_builtin(_SampleUiPlugin())
            host.load_core(include_entry_points=False, plugin_dirs=())

            settings_path = Path(td) / "settings.json"
            ctrl = DashboardController(plugin_host=host, settings_path=settings_path)
            plan = make_plan(settings_path)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                with mock.patch.object(
                    win.audio, "play", side_effect=lambda cue, **_kw: cues_played.append(cue)
                ):
                    win.play_audio_cue("stream_stop")
                self.assertIn("stream_stop", cues_played)

                # Plugin toolbar exists separately from main top_bar and holds the pill.
                self.assertIn("acme", win.plugin_toolbars)
                pill = win._mounted_plugin_pills.get("acme.stream")
                self.assertIsInstance(pill, QToolButton)
                assert isinstance(pill, QToolButton)
                self.assertIs(win._topbar_widget_owners.get(pill), win.plugin_toolbars["acme"])

                # Switching toolbar style to icon_only preserves explicit text style on the pill.
                win._apply_toolbar_button_style("icon_only")
                self.assertEqual(
                    pill.toolButtonStyle(),
                    Qt.ToolButtonStyle.ToolButtonTextBesideIcon,
                )

                # Scoped CAN RX listener runs on pump/GUI thread & honors live_only.
                frame = FrameRecord(timestamp=1.0, arbitration_id=0x6F8, data=b"\x01")
                ctrl.demo_source = True
                ctrl._dispatch_pump_can_rx(frame)
                self.assertEqual(rx_frames, [])
                ctrl.demo_source = False
                ctrl._dispatch_pump_can_rx(frame)
                self.assertEqual(rx_frames, [0x6F8])
                ctrl.emit_bus_lifecycle("ecu_reset")
                self.assertEqual(lc_events, ["ecu_reset"])

                # Disabling/unloading plugin removes toolbar, pill, and bus listeners.
                host.unload_plugin("acme.toolbar_plug")
                win.mount_plugin_ui_contributions()
                self.assertNotIn("acme", win.plugin_toolbars)
                self.assertNotIn("acme.stream", win._mounted_plugin_pills)
                ctrl._dispatch_pump_can_rx(frame)
                ctrl.emit_bus_lifecycle("disconnected")
                self.assertEqual(rx_frames, [0x6F8])
                self.assertEqual(lc_events, ["ecu_reset"])
            finally:
                win.close()
                ctrl.close()
                QApplication.processEvents()

    def test_ui_can_rx_and_lifecycle_deliver_on_gui_thread_and_detach_before_shutdown(
        self,
    ) -> None:
        main_tid = threading.get_ident()
        ui_rx_tids: list[tuple[int, int]] = []
        cap_rx_tids: list[int] = []
        ui_lc_events: list[tuple[str, int, bool]] = []
        order_log: list[str] = []

        class _ThreadedUiPlugin:
            manifest = PluginManifest(
                plugin_id="acme.threaded_ui",
                name="Acme Threaded UI",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=(),
            )

            def register_core(self, ctx: PluginContext) -> None:
                del ctx

            def register_ui(self, ctx: Any) -> None:
                win = ctx.window
                ctx.register_can_rx_listener(
                    0x6F8,
                    lambda arb, _data: ui_rx_tids.append((arb, threading.get_ident())),
                    live_only=True,
                )
                ctx.register_bus_lifecycle_listener(
                    lambda ev: (
                        ui_lc_events.append((ev, threading.get_ident(), bool(win.closed))),
                        order_log.append(f"lifecycle:{ev}"),
                    )
                )
                ctx.register_shutdown_listener(lambda: order_log.append("shutdown"))

        with tempfile.TemporaryDirectory() as td:
            host = create_plugin_host(include_entry_points=False, plugin_dirs=())
            host.register_builtin(_ThreadedUiPlugin())
            host.load_core(include_entry_points=False, plugin_dirs=())

            settings_path = Path(td) / "settings.json"
            ctrl = DashboardController(plugin_host=host, settings_path=settings_path)
            plan = make_plan(settings_path)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                # Coexisting low-latency capture-thread listener must NOT mask GUI-thread UI RX.
                ctrl.add_can_rx_listener(
                    0x6F8,
                    lambda _arb, _data: cap_rx_tids.append(threading.get_ident()),
                    live_only=True,
                )
                port = ctrl.allocate_source_port()
                ctrl.active_source_port = port
                ctrl.source_state = "connected"
                ctrl._manual_source_active = True
                capture = ctrl.source_capture()

                frame = FrameRecord(timestamp=1.0, arbitration_id=0x6F8, data=b"\x01\x02")
                worker_tid: list[int] = []

                def _bg_worker() -> None:
                    worker_tid.append(threading.get_ident())
                    capture(frame)
                    port.post(frame)
                    ctrl.emit_bus_lifecycle("ecu_reset")

                t = threading.Thread(target=_bg_worker)
                t.start()
                t.join(timeout=2.0)

                # Pump queued frame on GUI thread and flush Qt queued lifecycle signal.
                ctrl.pump(now=ctrl.clock.monotonic())
                for _ in range(8):
                    QApplication.processEvents()
                    time.sleep(0.005)

                self.assertEqual(len(worker_tid), 1)
                self.assertNotEqual(worker_tid[0], main_tid)
                self.assertEqual(cap_rx_tids, [worker_tid[0]])
                self.assertEqual(ui_rx_tids, [(0x6F8, main_tid)])
                self.assertEqual(ui_lc_events, [("ecu_reset", main_tid, False)])

                # Shutdown detaches UI lifecycle listeners BEFORE controller.request_close(),
                # so synchronous stop_source() disconnected never fires after shutdown.
                win.shutdown()
                QApplication.processEvents()
                self.assertEqual(order_log, ["lifecycle:ecu_reset", "shutdown"])
            finally:
                if not win.closed:
                    win.close()
                ctrl.close()
                QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
