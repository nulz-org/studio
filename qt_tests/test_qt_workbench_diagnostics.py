"""Offscreen PySide6 tests for DTC Manager, ECU Tools, Road Dyno, and autonomous target scans."""

from __future__ import annotations

import tempfile
import threading
import time
import types
import unittest
from collections import deque
from pathlib import Path
from typing import Any, cast
from unittest import mock

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QFileDialog

from nulz import analytics as dashboard_analytics
from nulz import events as dashboard_events
from nulz import replay as dashboard_replay
from nulz.diagnostics import DiagnosticTargetSpec, EcuToolsProvider
from nulz.extensions import default_widget_registry
from nulz.model import FrameRecord, TelemetryModel
from nulz.plugins.api import DiagnosticsExtensionProvider
from nulz.protocols import Obd2Protocol, default_protocol_registry
from nulz.protocols.base import ProtocolError
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog
from nulz.qt_ui.grid import WidgetRenderContext
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.widgets.road_dyno import RoadDynoWidgetCard
from nulz.road_dyno import VehicleDynoProfile
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
)
from nulz.transport.isotp import IsoTpReceiver, IsoTpSender
from nulz.workspace import WidgetSpec
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class QtWorkbenchDiagnosticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_step_0b3_dtc_manager_ecu_tools_and_road_dyno_widget(self) -> None:
        class _IsoTpLoopbackEcuConnection(TransportConnection):
            def __init__(self, responder: Any, *, rx_id: int = 0x7E0, tx_id: int = 0x7E8) -> None:
                super().__init__(TransportConfig(provider_id="mock", channel="loop0"))
                self._responder = responder
                self._ecu_rx_id = rx_id
                self._ecu_tx_id = tx_id
                self._rx_q: deque[FrameRecord] = deque()
                self._ecu_rx = IsoTpReceiver()
                self._active_senders: deque[IsoTpSender] = deque()
                self._pending_responses: deque[bytes] = deque()
                self._open = True

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def _enqueue_ecu_payload(self, payload: bytes) -> None:
                sender = IsoTpSender(payload, pad_byte=0x00)
                first = sender.next_frame()
                assert first is not None
                self._rx_q.append(
                    FrameRecord(self._ecu_tx_id, first, 0.0, time.monotonic(), dlc=len(first))
                )
                if not sender.complete:
                    self._active_senders.append(sender)

            def _drain_pending_responses(self) -> None:
                while self._pending_responses and not self._active_senders:
                    self._enqueue_ecu_payload(self._pending_responses.popleft())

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
                if self.config.listen_only:
                    raise ProtocolError("cannot transmit in listen-only mode")
                raw = bytes(data)
                pci = (raw[0] >> 4) & 0x0F if raw else -1
                if pci == 0x3 and self._active_senders:
                    sender = self._active_senders[0]
                    sender.feed_flow_control(raw)
                    while not sender.complete and not sender.waiting_for_fc:
                        nxt = sender.next_frame()
                        if nxt is None:
                            break
                        self._rx_q.append(
                            FrameRecord(self._ecu_tx_id, nxt, 0.0, time.monotonic(), dlc=len(nxt))
                        )
                    if sender.complete:
                        self._active_senders.popleft()
                        self._drain_pending_responses()
                    return

                res = self._ecu_rx.feed(raw, arbitration_id=can_id)
                if res.need_flow_control and res.flow_control_frame is not None:
                    self._rx_q.append(
                        FrameRecord(
                            self._ecu_tx_id,
                            res.flow_control_frame,
                            0.0,
                            time.monotonic(),
                            dlc=len(res.flow_control_frame),
                        )
                    )
                if res.complete and res.payload is not None:
                    req_payload = bytes(res.payload)
                    self._ecu_rx.reset()
                    resp = self._responder(req_payload)
                    if resp is not None:
                        self._pending_responses.append(bytes(resp))
                        self._drain_pending_responses()

            def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
                del timeout_s
                self._drain_pending_responses()
                return self._rx_q.popleft() if self._rx_q else None

        cleared = [False]
        obd_static_responses = {
            b"\x03": b"\x43\x01\x03\x00",
            b"\x07": b"\x47\x00",
            b"\x02\x02\x00": b"\x42\x02\x00\x03\x00",
            b"\x02\x05\x00": b"\x42\x05\x00\x82",
            b"\x09\x02": b"\x49\x02\x01" + b"1HGCM82633A004352",
            b"\x01\x06": b"\x41\x06\x80",
        }

        def mock_obd(req: bytes) -> bytes:
            if req == b"\x04":
                cleared[0] = True
                return b"\x44"
            return obd_static_responses.get(req, bytes([0x7F, req[0], 0x12]))

        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                # Menu actions for Step 0B-3 tools are mounted.
                self.assertIn("tools.dtc_manager", win._menu_actions)
                self.assertIn("tools.ecu_tools", win._menu_actions)
                self.assertIn("rec.csv", win._menu_actions)

                conn = _IsoTpLoopbackEcuConnection(mock_obd)
                sess = Obd2Protocol().create_session(conn)
                with sess:
                    # 1) DTC Manager: read DTCs, read Freeze Frame, cancel Clear, confirm Clear.
                    allow = [False]
                    dtc_dlg = DtcManagerDialog(
                        win.controller,
                        session=sess,
                        confirm_fn=lambda _t, _m: allow[0],
                        parent=win,
                    )
                    entries = dtc_dlg.read_dtcs()
                    self.assertEqual([e.code for e in entries], ["P0300"])
                    self.assertEqual(dtc_dlg.dtc_table.rowCount(), 1)
                    dtc_dlg.read_freeze_frame()
                    self.assertGreaterEqual(dtc_dlg.ff_table.rowCount(), 1)
                    self.assertFalse(dtc_dlg.clear_dtcs())
                    self.assertFalse(cleared[0])
                    allow[0] = True
                    self.assertTrue(dtc_dlg.clear_dtcs())
                    self.assertTrue(cleared[0])
                    dtc_dlg.deleteLater()

                    # 2) ECU Tools: ECU Info, LTV refresh (no duplicates), cancel/confirm Reset.
                    cleared[0] = False
                    allow[0] = False
                    ecu_dlg = EcuToolsDialog(
                        win.controller,
                        session=sess,
                        confirm_fn=lambda _t, _m: allow[0],
                        parent=win,
                    )
                    ecu_dlg.read_ecu_info()
                    self.assertEqual(ecu_dlg.vin_label.text(), "1HGCM82633A004352")
                    ltv = ecu_dlg.refresh_ltv()
                    self.assertIsNotNone(ltv)
                    trim_labels = []
                    for r in range(ecu_dlg.trims_table.rowCount()):
                        item = ecu_dlg.trims_table.item(r, 0)
                        assert item is not None
                        trim_labels.append(item.text())
                    self.assertEqual(len(trim_labels), len(set(trim_labels)))
                    self.assertFalse(ecu_dlg.execute_reset())
                    self.assertFalse(cleared[0])
                    allow[0] = True
                    self.assertTrue(ecu_dlg.execute_reset())
                    self.assertTrue(cleared[0])
                    ecu_dlg.deleteLater()

                # 2b) Switching session_combo updates button states and clears stale DTCs.
                lo_conn = _IsoTpLoopbackEcuConnection(mock_obd)
                lo_conn.config = TransportConfig(
                    provider_id="mock", channel="loop0", listen_only=True
                )
                lo_sess = Obd2Protocol().create_session(lo_conn)
                tx_conn = _IsoTpLoopbackEcuConnection(mock_obd)
                tx_sess = Obd2Protocol().create_session(tx_conn)
                with lo_sess, tx_sess:
                    win.controller.attach_protocol_session(
                        lo_sess, session_id="lo", start_thread=False
                    )
                    win.controller.attach_protocol_session(
                        tx_sess, session_id="tx", start_thread=False
                    )
                    sw_dlg = DtcManagerDialog(win.controller, parent=win)
                    lo_idx = sw_dlg.session_combo.findData(lo_sess)
                    tx_idx = sw_dlg.session_combo.findData(tx_sess)
                    self.assertGreaterEqual(lo_idx, 0)
                    self.assertGreaterEqual(tx_idx, 0)
                    sw_dlg.session_combo.setCurrentIndex(lo_idx)
                    self.assertFalse(sw_dlg.read_btn.isEnabled())
                    self.assertFalse(sw_dlg.clear_btn.isEnabled())
                    sw_dlg.session_combo.setCurrentIndex(tx_idx)
                    self.assertTrue(sw_dlg.read_btn.isEnabled())
                    sw_dlg.read_dtcs()
                    self.assertEqual(sw_dlg.dtc_table.rowCount(), 1)
                    sw_dlg.session_combo.setCurrentIndex(lo_idx)
                    self.assertEqual(sw_dlg.dtc_table.rowCount(), 0)
                    self.assertFalse(sw_dlg.clear_btn.isEnabled())
                    sw_dlg.deleteLater()
                    win.controller.detach_protocol_session("lo")
                    win.controller.detach_protocol_session("tx")

                # 3) Road Dyno widget computes and renders a pull using generic & plugin presets.
                win.plugin_host.dyno_presets.register(
                    "plugin_track_gt",
                    VehicleDynoProfile(
                        name="Plugin Track GT (3rd gear)",
                        mass_kg=1320.0,
                        cd=0.28,
                        frontal_area_m2=2.02,
                        gear_ratio=1.350,
                        final_drive=4.100,
                        max_rpm=8000.0,
                    ),
                )
                for i in range(15):
                    t_s = i * 0.15
                    rpm = 2500.0 + i * 300.0
                    spd = 45.0 + i * 6.5
                    win.controller.history.append(
                        t_s,
                        {"engine_rpm": rpm, "vehicle_speed_kmh": spd, "throttle_pct": 99.0},
                    )
                spec = WidgetSpec(
                    id="w-dyno",
                    type="road_dyno",
                    title="Road Dyno",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"preset": "generic_sedan"},
                )
                card = RoadDynoWidgetCard(spec, parent=win)
                emitted_opts: list[dict[str, Any]] = []
                card.options_updated.connect(lambda _wid, opts: emitted_opts.append(dict(opts)))
                card.set_theme(win._theme)
                card.resize(520, 320)
                ctx = WidgetRenderContext(
                    controller=win.controller,
                    catalog=win.controller.catalog,
                    theme=win._theme,
                    colors={},
                    replay_active=False,
                )
                card.refresh(ctx)
                self.assertIsNotNone(card.last_result)
                assert card.last_result is not None
                self.assertGreater(card.last_result.peak_hp, 50.0)
                # Both generic core presets and plugin-contributed presets appear in preset_combo.
                self.assertGreaterEqual(card.preset_combo.findData("generic_sedan"), 0)
                self.assertGreaterEqual(card.preset_combo.findData("generic_coupe"), 0)
                plugin_preset_idx = card.preset_combo.findData("plugin_track_gt")
                self.assertGreaterEqual(plugin_preset_idx, 0)
                card._on_pin_baseline()
                self.assertIs(card.baseline_result, card.last_result)
                self.assertIs(card._canvas._baseline, card.last_result)
                self.assertIn("(+0.0", card.summary_label.text())
                card.preset_combo.setCurrentIndex(plugin_preset_idx)
                self.assertTrue(
                    emitted_opts and emitted_opts[-1].get("preset") == "plugin_track_gt"
                )
                coupe_idx = card.preset_combo.findData("generic_coupe")
                card.preset_combo.setCurrentIndex(coupe_idx)
                self.assertTrue(emitted_opts and emitted_opts[-1].get("preset") == "generic_coupe")
                card._on_clear_baseline()
                self.assertIsNone(card._canvas._baseline)
                card.grab()
                card.deleteLater()

                # 4) WidgetEditorDialog preserves road_dyno options and clears ids.
                catalog = win.controller.catalog
                assert catalog is not None
                ed = WidgetEditorDialog(
                    widget=spec,
                    catalog=catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                self.assertEqual(ed.options_stack.currentIndex(), 7)
                ed._on_save()
                self.assertIsNotNone(ed.result_spec)
                assert ed.result_spec is not None
                self.assertEqual(ed.result_spec.type, "road_dyno")
                self.assertEqual(ed.result_spec.ids, ())
                self.assertEqual(ed.result_spec.options.get("preset"), "generic_sedan")
                ed.deleteLater()

                # 5) Record CSV Log dialog resolves logs dir, honors TSV, drops empty sidecar.
                csv_target = Path(tmp) / "menu_rec.csv"
                with mock.patch.object(
                    QFileDialog,
                    "getSaveFileName",
                    return_value=(str(csv_target), "CSV Logs (*.csv)"),
                ):
                    win.start_csv_recording_dialog()
                self.assertIsNotNone(win.controller.recorder)
                win.mark_now()
                win.controller.stop_recording()
                self.assertFalse(csv_target.exists())
                self.assertFalse(dashboard_events.sidecar_path(csv_target).exists())

                tsv_base = Path(tmp) / "menu_rec_tsv"
                with mock.patch.object(
                    QFileDialog,
                    "getSaveFileName",
                    return_value=(str(tsv_base), "TSV Logs (*.tsv)"),
                ):
                    win.start_csv_recording_dialog()
                self.assertEqual(win._last_recording_path, tsv_base.with_suffix(".tsv"))
                win.controller.stop_recording()

                # 6) Custom Road Dyno profile preserved in editor & card; drop guard enforced.
                custom_spec = WidgetSpec(
                    id="w-dyno-custom",
                    type="road_dyno",
                    title="My Coupe Dyno",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"name": "Custom Coupe", "mass_kg": 1480.0, "gear_ratio": 1.335},
                )
                custom_card = RoadDynoWidgetCard(custom_spec, parent=win)
                self.assertEqual(custom_card.preset_combo.currentData(), "__custom__")
                self.assertIn("Custom Coupe", custom_card.preset_combo.currentText())
                custom_card.deleteLater()

                ed_custom = WidgetEditorDialog(
                    widget=custom_spec,
                    catalog=catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                self.assertEqual(ed_custom.dyno_preset_combo.currentData(), "__custom__")
                ed_custom._on_save()
                assert ed_custom.result_spec is not None
                custom_mass = ed_custom.result_spec.options.get("mass_kg")
                assert isinstance(custom_mass, float)
                self.assertAlmostEqual(custom_mass, 1480.0, places=2)
                self.assertNotIn("preset", ed_custom.result_spec.options)
                ed_custom.deleteLater()

                rpm_widget = WidgetSpec(
                    id="w-rpm-conv",
                    type="instrument",
                    title="",
                    x=0,
                    y=0,
                    w=6,
                    h=4,
                    ids=("engine_rpm",),
                )
                ed_conv = WidgetEditorDialog(
                    widget=rpm_widget,
                    catalog=catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                dyno_tidx = ed_conv.type_combo.findData("road_dyno")
                ed_conv.type_combo.setCurrentIndex(dyno_tidx)
                ed_conv._on_save()
                assert ed_conv.result_spec is not None
                self.assertEqual(ed_conv.result_spec.title, "Road Dyno")
                self.assertEqual(ed_conv.result_spec.ids, ())
                ed_conv.deleteLater()

                # 7) Channel drop guard on channel-less Road Dyno widget.
                win._replace_active_tab_widgets((custom_spec,))
                win._on_channel_dropped_on_widget(custom_spec.id, "engine_rpm", QPoint(10, 10))
                active_tab = win._workspace.active_tab
                assert active_tab is not None
                self.assertEqual(active_tab.widgets[0].ids, ())

                # 8) Round-3 UI regressions: TSV filter override, dotted filename, overrides,
                # OBD-II reset_mode_combo filtering, and volt TPS ignored by RoadDynoWidgetCard.
                csv_to_tsv = Path(tmp) / "switch_filter.csv"
                with mock.patch.object(
                    QFileDialog,
                    "getSaveFileName",
                    return_value=(str(csv_to_tsv), "TSV Logs (*.tsv)"),
                ):
                    win.start_csv_recording_dialog()
                self.assertEqual(win._last_recording_path, csv_to_tsv.with_suffix(".tsv"))
                win.controller.stop_recording()

                dotted_base = Path(tmp) / "pull.2026.12"
                with mock.patch.object(
                    QFileDialog,
                    "getSaveFileName",
                    return_value=(str(dotted_base), "CSV Logs (*.csv)"),
                ):
                    win.start_csv_recording_dialog()
                self.assertEqual(win._last_recording_path, Path(tmp) / "pull.2026.12.csv")
                win.controller.stop_recording()

                override_spec = WidgetSpec(
                    id="w-dyno-ovr",
                    type="road_dyno",
                    title="Overridden Sedan",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"preset": "generic_sedan", "mass_kg": 1700.0},
                )
                ovr_card = RoadDynoWidgetCard(override_spec, parent=win)
                self.assertEqual(ovr_card.preset_combo.currentData(), "__custom__")
                ovr_card.deleteLater()

                ui_only_spec = WidgetSpec(
                    id="w-dyno-ui",
                    type="road_dyno",
                    title="Collapsed Dyno",
                    x=0,
                    y=0,
                    w=14,
                    h=9,
                    ids=(),
                    options={"collapsed": False, "expanded_h": 9},
                )
                ui_card = RoadDynoWidgetCard(ui_only_spec, parent=win)
                self.assertNotEqual(ui_card.preset_combo.currentData(), "__custom__")
                ui_card.deleteLater()

                ed_ovr = WidgetEditorDialog(
                    widget=override_spec,
                    catalog=catalog,
                    widget_registry=default_widget_registry(),
                    colors={},
                    theme=win._theme,
                    parent=win,
                )
                self.assertEqual(ed_ovr.dyno_preset_combo.currentData(), "__custom__")
                sedan_idx = ed_ovr.dyno_preset_combo.findData("generic_sedan")
                ed_ovr.dyno_preset_combo.setCurrentIndex(sedan_idx)
                ed_ovr._on_save()
                assert ed_ovr.result_spec is not None
                ovr_mass = ed_ovr.result_spec.options.get("mass_kg")
                assert isinstance(ovr_mass, float)
                self.assertAlmostEqual(ovr_mass, 1550.0, places=1)
                ed_ovr.deleteLater()

                # OBD-II EcuToolsDialog exposes only 'learned' reset mode (not UDS hard/soft).
                ecu_obd_dlg = EcuToolsDialog(win.controller, session=tx_sess, parent=win)
                obd_modes = [
                    ecu_obd_dlg.reset_mode_combo.itemData(i)
                    for i in range(ecu_obd_dlg.reset_mode_combo.count())
                ]
                self.assertEqual(obd_modes, ["learned"])
                ecu_obd_dlg.deleteLater()

                # Volt TPS column in CSV does not suppress RoadDynoWidgetCard WOT pull detection.
                volt_csv = Path(tmp) / "volt_tps_pull.csv"
                volt_lines = [
                    "Time (s),Engine Speed (RPM),Vehicle Speed (km/h),Throttle Position (V)",
                    *(
                        f"{idx * 0.15:.2f},{2500.0 + idx * 190.0:.1f},{45.0 + idx * 4.2:.1f},4.35"
                        for idx in range(25)
                    ),
                ]
                volt_csv.write_text("\n".join(volt_lines) + "\n", encoding="utf-8")
                volt_tl = dashboard_replay.load_timeline(
                    volt_csv, catalog=win.controller.base_catalog(include_replay=False)
                )
                win.controller.open_replay(volt_tl)
                volt_card = RoadDynoWidgetCard(spec, parent=win)
                volt_card.set_theme(win._theme)
                volt_ctx = WidgetRenderContext(
                    controller=win.controller,
                    catalog=win.controller.catalog,
                    theme=win._theme,
                    colors={},
                    replay_active=True,
                )
                volt_card.refresh(volt_ctx)
                self.assertIsNotNone(volt_card.last_result)
                volt_card.deleteLater()
                win.controller.stop_source()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_dtc_manager_autonomous_plugin_targets_scan_and_descriptions(self) -> None:
        class _MockVendorDiag(DiagnosticsExtensionProvider):
            provider_id = "mock.vendor.diag"
            display_name = "Mock Vendor Diagnostics"

            def dtc_descriptions(self) -> dict[str, str]:
                return {"P1089": "VVEL Position Sensor Circuit Bank 1"}

            def diagnostic_targets(self) -> tuple[DiagnosticTargetSpec, ...]:
                return (
                    DiagnosticTargetSpec(
                        target_id="mock.ecm",
                        name="Mock ECM (0x7E0/0x7E8)",
                        protocol_id="obd2",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                        supports_clear=True,
                        supports_freeze_frame=True,
                        order=20,
                    ),
                    DiagnosticTargetSpec(
                        target_id="mock.absent",
                        name="Mock Absent Module",
                        protocol_id="uds",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x745, "rx_id": 0x765},
                        supports_clear=True,
                        supports_freeze_frame=False,
                        order=30,
                    ),
                    DiagnosticTargetSpec(
                        target_id="mock.tcm_kline",
                        name="Mock TCM (K-Line 0x18)",
                        protocol_id="obd2",
                        transport_hint="kline",
                        supports_clear=True,
                        order=40,
                    ),
                )

        class _LoopConn(TransportConnection):
            def __init__(self, responder: Any, *, rx_id: int = 0x7E8) -> None:
                super().__init__(
                    TransportConfig(provider_id="mock", channel="loop0", listen_only=False)
                )
                self._responder = responder
                self._rx_id = rx_id
                self._open = True
                self._rx_q: deque[FrameRecord] = deque()
                self._ecu_rx = IsoTpReceiver()
                self.capabilities = TransportCapabilities(can_frames=True)

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def send_frame(self, can_id: int, data: bytes, **kwargs: Any) -> None:
                del kwargs
                res = self._ecu_rx.feed(bytes(data), arbitration_id=can_id)
                if res.complete and res.payload is not None:
                    req = bytes(res.payload)
                    self._ecu_rx.reset()
                    resp = self._responder(req)
                    if resp is not None:
                        sender = IsoTpSender(bytes(resp))
                        fr = sender.next_frame()
                        if fr is not None:
                            self._rx_q.append(
                                FrameRecord(self._rx_id, fr, 0.0, time.monotonic(), dlc=len(fr))
                            )

            def recv_frame(self, timeout_s: float = 0.05) -> FrameRecord | None:
                del timeout_s
                return self._rx_q.popleft() if self._rx_q else None

        cleared = [False]

        def _make_conn(target: DiagnosticTargetSpec) -> _LoopConn:
            if target.target_id == "mock.absent":
                return _LoopConn(lambda _req: None, rx_id=0x765)

            def _handler(req: bytes) -> bytes | None:
                if req == b"\x03":
                    return (
                        bytes([0x43, 0x01, 0x10, 0x89])
                        if target.target_id == "mock.ecm"
                        else bytes([0x43, 0x00])
                    )
                if req == b"\x07":
                    return bytes([0x47, 0x00])
                if req == b"\x04":
                    cleared[0] = True
                    return bytes([0x44])
                return None

            return _LoopConn(_handler, rx_id=int(target.protocol_options.get("rx_id", 0x7E8)))

        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                win.plugin_host.diagnostics.register(_MockVendorDiag())
                dlg = DtcManagerDialog(
                    win.controller,
                    transport_registry=win.plugin_host.transports,
                    protocol_registry=win.plugin_host.protocols,
                    diagnostics_registry=win.plugin_host.diagnostics,
                    default_transport_provider="gs_usb",
                    default_interface="can",
                    default_channel="128:3",
                    default_bitrate=500000,
                    connection_factory=_make_conn,
                    confirm_fn=lambda _t, _m: True,
                    parent=win,
                )
                try:
                    # Scan All deduplicates core.obd2.standard when a native ECM is present,
                    # while OBD-II Standard remains selectable individually in the dropdown.
                    self.assertTrue(dlg.is_scan_all_selected())
                    self.assertTrue(dlg.read_btn.isEnabled())
                    self.assertTrue(dlg.clear_btn.isEnabled())
                    self.assertTrue(
                        any(
                            isinstance(dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                            and dlg.session_combo.itemData(i).target_id == "core.obd2.standard"
                            for i in range(dlg.session_combo.count())
                        )
                    )

                    entries = dlg.read_dtcs()
                    self.assertEqual([e.code for e in entries], ["P1089"])
                    self.assertEqual(
                        entries[0].description,
                        "VVEL Position Sensor Circuit Bank 1",
                    )
                    self.assertEqual(dlg.dtc_table.rowCount(), 1)
                    mod_item = dlg.dtc_table.item(0, 0)
                    assert mod_item is not None
                    self.assertIn("Mock ECM", mod_item.text())
                    self.assertIn("1 no response", dlg.status_label.text())

                    # Interactive button click runs Scan All on background worker thread.
                    dlg.dtc_table.setRowCount(0)
                    dlg.read_btn.click()
                    deadline = time.monotonic() + 3.0
                    while dlg._worker_busy and time.monotonic() < deadline:
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.app.processEvents()
                    self.assertFalse(dlg._worker_busy)
                    self.assertEqual(dlg.dtc_table.columnCount(), 4)
                    self.assertEqual(dlg.dtc_table.rowCount(), 1)
                    code_item = dlg.dtc_table.item(0, 1)
                    assert code_item is not None
                    self.assertEqual(code_item.text(), "P1089")
                    self.assertIn("0x1089", code_item.toolTip())

                    # Select non-OBD target (mock.absent, uds): Pending/Permanent hidden,
                    # Read Freeze Frame visible but disabled with an explanatory tooltip.
                    abs_idx = next(
                        i
                        for i in range(dlg.session_combo.count())
                        if isinstance(dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                        and dlg.session_combo.itemData(i).target_id == "mock.absent"
                    )
                    dlg.session_combo.setCurrentIndex(abs_idx)
                    self.assertTrue(dlg.pending_cb.isHidden())
                    self.assertTrue(dlg.permanent_cb.isHidden())
                    self.assertFalse(dlg.freeze_btn.isHidden())
                    self.assertFalse(dlg.freeze_btn.isEnabled())
                    self.assertTrue(bool(dlg.freeze_btn.toolTip()))
                    self.assertIn("0x745/0x765", dlg.session_combo.toolTip())

                    # Stale error tooltip on status_label must clear after a successful read.
                    dlg._set_status("Clear failed", "Negative response for SID 0x14: NRC 0x22")
                    self.assertIn("0x14", dlg.status_label.toolTip())
                    dlg._apply_read_result([], "No DTCs stored.")
                    self.assertEqual(dlg.status_label.toolTip(), "")

                    # Switching to OBD-II reveals Pending/Permanent and enables Freeze Frame.
                    obd_idx = next(
                        i
                        for i in range(dlg.session_combo.count())
                        if isinstance(dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                        and dlg.session_combo.itemData(i).target_id == "core.obd2.standard"
                    )
                    dlg.session_combo.setCurrentIndex(obd_idx)
                    self.assertFalse(dlg.pending_cb.isHidden())
                    self.assertFalse(dlg.permanent_cb.isHidden())
                    self.assertTrue(dlg.freeze_btn.isEnabled())

                    # Select ECM target, verify sync_connection_settings keeps it, Clear DTCs.
                    ecm_idx = next(
                        i
                        for i in range(dlg.session_combo.count())
                        if isinstance(dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                        and dlg.session_combo.itemData(i).target_id == "mock.ecm"
                    )
                    dlg.session_combo.setCurrentIndex(ecm_idx)
                    dlg.sync_connection_settings(
                        provider_id="gs_usb",
                        interface="can",
                        channel="128:4",
                        bitrate=500000,
                    )
                    cur_target = dlg.current_target()
                    self.assertIsNotNone(cur_target)
                    assert cur_target is not None
                    self.assertEqual(cur_target.target_id, "mock.ecm")
                    self.assertTrue(dlg.clear_btn.isEnabled())
                    self.assertTrue(dlg.clear_dtcs())
                    self.assertTrue(cleared[0])

                    # J2534 hardware ISO15765 must NOT share one channel across targets
                    # and must pass the target's exact isotp_tx_id / isotp_rx_id.
                    opened_cfgs: list[TransportConfig] = []

                    class _CapturingProv:
                        def open(self, cfg: TransportConfig) -> _LoopConn:
                            opened_cfgs.append(cfg)
                            return _LoopConn(lambda _req: None, rx_id=0x765)

                    class _CapturingReg:
                        def get(self, _pid: str) -> _CapturingProv:
                            return _CapturingProv()

                    dlg_iso = DtcManagerDialog(
                        win.controller,
                        transport_registry=cast("Any", _CapturingReg()),
                        protocol_registry=win.plugin_host.protocols,
                        diagnostics_registry=win.plugin_host.diagnostics,
                        default_transport_provider="j2534",
                        default_interface="iso15765",
                        default_channel="C:\\fake.dll",
                        default_bitrate=500000,
                        parent=win,
                    )
                    try:
                        self.assertFalse(
                            dlg_iso._can_share_scan_connection(
                                dlg_iso._compatible_targets_for_scan()
                            )
                        )
                        absent_tgt = next(
                            t for t in dlg_iso._available_targets() if t.target_id == "mock.absent"
                        )
                        conn_iso, _owns = dlg_iso._open_target_connection(absent_tgt)
                        conn_iso.close()
                        self.assertEqual(opened_cfgs[-1].protocol, "iso15765")
                        self.assertEqual(opened_cfgs[-1].options.get("isotp_tx_id"), 0x745)
                        self.assertEqual(opened_cfgs[-1].options.get("isotp_rx_id"), 0x765)
                    finally:
                        dlg_iso.deleteLater()

                    # Adapter-open TransportError during Scan All surfaces as failure.
                    dlg_err = DtcManagerDialog(
                        win.controller,
                        transport_registry=win.plugin_host.transports,
                        protocol_registry=win.plugin_host.protocols,
                        diagnostics_registry=win.plugin_host.diagnostics,
                        default_transport_provider="python-can",
                        default_interface="gs_usb",
                        default_channel="128:3",
                        default_bitrate=500000,
                        connection_factory=lambda _t: (_ for _ in ()).throw(
                            TransportError("adapter unplugged")
                        ),
                        parent=win,
                    )
                    try:
                        self.assertEqual(dlg_err.read_dtcs(), [])
                        self.assertIn("adapter unplugged", dlg_err.status_label.text())
                    finally:
                        dlg_err.deleteLater()

                    # Closing dialog while worker is running defers close until worker finishes.
                    gate = threading.Event()
                    worker_closed_conn = [False]

                    def _blocking_conn(target: DiagnosticTargetSpec) -> _LoopConn:
                        conn = _make_conn(target)
                        conn._open = False
                        orig_close = conn.close

                        def _tracked_close() -> None:
                            worker_closed_conn[0] = True
                            orig_close()

                        conn.close = _tracked_close  # type: ignore[method-assign]
                        orig_send = conn.send_frame

                        def _gated_send(can_id: int, data: bytes, **kwargs: Any) -> None:
                            gate.wait(timeout=2.0)
                            orig_send(can_id, data, **kwargs)

                        conn.send_frame = _gated_send  # type: ignore[method-assign]
                        return conn

                    dlg_defer = DtcManagerDialog(
                        win.controller,
                        transport_registry=win.plugin_host.transports,
                        protocol_registry=win.plugin_host.protocols,
                        diagnostics_registry=win.plugin_host.diagnostics,
                        default_transport_provider="python-can",
                        default_interface="gs_usb",
                        default_channel="128:3",
                        default_bitrate=500000,
                        connection_factory=_blocking_conn,
                        parent=win,
                    )
                    try:
                        dlg_defer.read_btn.click()
                        self.assertTrue(dlg_defer._worker_busy)
                        dlg_defer.reject()
                        self.assertTrue(dlg_defer._close_after_worker)
                        self.assertFalse(dlg_defer._closed)
                        gate.set()
                        deadline = time.monotonic() + 3.0
                        while not dlg_defer._closed and time.monotonic() < deadline:
                            self.app.processEvents()
                            time.sleep(0.01)
                        self.assertTrue(dlg_defer._closed)
                        self.assertFalse(dlg_defer._worker_busy)
                        self.assertTrue(worker_closed_conn[0])
                    finally:
                        gate.set()
                        dlg_defer.deleteLater()

                    # With empty channel on gs_usb, CAN targets omit [requires CAN] tag.
                    dlg_empty = DtcManagerDialog(
                        win.controller,
                        transport_registry=win.plugin_host.transports,
                        protocol_registry=win.plugin_host.protocols,
                        diagnostics_registry=win.plugin_host.diagnostics,
                        default_transport_provider="gs_usb",
                        default_interface="can",
                        default_channel="",
                        default_bitrate=500000,
                        parent=win,
                    )
                    try:
                        labels = [
                            dlg_empty.session_combo.itemText(i)
                            for i in range(dlg_empty.session_combo.count())
                        ]
                        self.assertFalse(any("[requires CAN]" in lb for lb in labels))
                        self.assertTrue(
                            any("Mock TCM" in lb and "[requires K-Line]" in lb for lb in labels)
                        )
                    finally:
                        dlg_empty.deleteLater()

                    # Dual-bus J2534/SM2 with interface="can" includes K-Line targets in Scan All,
                    # survives CAN-only J2534 DLL failing PassThruConnect(iso14230) with
                    # ERR_NOT_SUPPORTED, preserves low-speed 33333 CAN bitrate (and maps it to
                    # 10400 for K-Line), and still surfaces fatal adapter disconnects mid-scan.
                    from nulz.transport.j2534_defs import (
                        J2534_ERR_DEVICE_NOT_CONNECTED,
                        J2534_ERR_NOT_SUPPORTED,
                        J2534Error,
                    )

                    dual_fail_mode = ["kline_unsupported"]
                    dual_opened: list[tuple[str, int]] = []

                    class _DualJ2534Prov:
                        capabilities = TransportCapabilities(
                            can_frames=True, isotp_native=True, kline_bytes=True
                        )

                        def open(self, cfg: TransportConfig) -> _LoopConn:
                            dual_opened.append((cfg.protocol, cfg.bitrate))
                            if dual_fail_mode[0] == "all":
                                raise TransportError("adapter disconnected")
                            if cfg.protocol in {"iso14230", "iso9141", "kline"}:
                                if dual_fail_mode[0] == "kline_unsupported":
                                    raise J2534Error("PassThruConnect", J2534_ERR_NOT_SUPPORTED)
                                if dual_fail_mode[0] == "kline_disconnect":
                                    raise J2534Error("PassThruOpen", J2534_ERR_DEVICE_NOT_CONNECTED)
                            target_stub = DiagnosticTargetSpec(
                                target_id="mock.ecm",
                                name="Mock ECM",
                                protocol_id="obd2",
                                transport_hint="can",
                                protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                            )
                            return _make_conn(target_stub)

                    class _DualReg:
                        def get(self, _pid: str) -> _DualJ2534Prov:
                            return _DualJ2534Prov()

                    dlg_dual = DtcManagerDialog(
                        win.controller,
                        transport_registry=cast("Any", _DualReg()),
                        protocol_registry=win.plugin_host.protocols,
                        diagnostics_registry=win.plugin_host.diagnostics,
                        default_transport_provider="j2534",
                        default_interface="can",
                        default_channel="C:\\fake.dll",
                        default_bitrate=33_333,
                        parent=win,
                    )
                    try:
                        self.assertIn("33.333 kbps", dlg_dual.adapter_label.text())
                        scan_ids = [t.target_id for t in dlg_dual._compatible_targets_for_scan()]
                        self.assertIn("mock.ecm", scan_ids)
                        self.assertIn("mock.tcm_kline", scan_ids)

                        entries_dual = dlg_dual.read_dtcs()
                        self.assertEqual([e.code for e in entries_dual], ["P1089"])
                        self.assertIn(("can", 33_333), dual_opened)
                        self.assertIn(("iso14230", 10_400), dual_opened)
                        self.assertIn("no response", dlg_dual.status_label.text())

                        # Fatal disconnect on 2nd bus mid-scan surfaces error, not no_response.
                        dual_fail_mode[0] = "kline_disconnect"
                        self.assertEqual(dlg_dual.read_dtcs(), [])
                        self.assertIn("ERR_DEVICE_NOT_CONNECTED", dlg_dual.status_label.text())

                        dual_fail_mode[0] = "all"
                        self.assertEqual(dlg_dual.read_dtcs(), [])
                        self.assertIn("adapter disconnected", dlg_dual.status_label.text())
                    finally:
                        dlg_dual.deleteLater()

                    # Single-bus scan-all surfaces fatal open error even after 1st target succeeds.
                    mid_calls = [0]

                    def _fail_second_open(target: DiagnosticTargetSpec) -> _LoopConn:
                        mid_calls[0] += 1
                        if mid_calls[0] >= 2:
                            raise OSError("USB adapter disconnected mid-scan")
                        return _make_conn(target)

                    dlg_mid = DtcManagerDialog(
                        win.controller,
                        transport_registry=win.plugin_host.transports,
                        protocol_registry=win.plugin_host.protocols,
                        diagnostics_registry=win.plugin_host.diagnostics,
                        default_transport_provider="gs_usb",
                        default_interface="can",
                        default_channel="128:3",
                        default_bitrate=500000,
                        connection_factory=_fail_second_open,
                        parent=win,
                    )
                    try:
                        self.assertEqual(dlg_mid.read_dtcs(), [])
                        self.assertIn(
                            "USB adapter disconnected mid-scan",
                            dlg_mid.status_label.text(),
                        )
                    finally:
                        dlg_mid.deleteLater()
                finally:
                    dlg.deleteLater()
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()

    def test_readonly_ltv_refresh_button_emits_analytics_on_success_and_failure(self) -> None:
        model = TelemetryModel()
        model.ingest_protocol_sample(
            {"stft_b1": 3.5, "ltft_b1": -1.25},
            timestamp=1.0,
            received_monotonic=1.0,
        )
        ctrl = types.SimpleNamespace(model=model)

        def _unexpected_connect(_target: DiagnosticTargetSpec) -> TransportConnection:
            raise AssertionError("read-only LTV refresh must not open a transport connection")

        dlg = EcuToolsDialog(
            ctrl,
            protocol_registry=default_protocol_registry(),
            connection_factory=_unexpected_connect,
        )
        try:
            self.assertIsNotNone(dlg.current_target())
            model_idx = next(
                (
                    i
                    for i in range(dlg.session_combo.count())
                    if dlg.session_combo.itemData(i) is None
                ),
                -1,
            )
            self.assertGreater(model_idx, 0)
            dlg.session_combo.setCurrentIndex(model_idx)
            self.assertIsNone(dlg.current_session())
            self.assertIsNone(dlg.current_target())
            self.assertTrue(dlg.ltv_btn.isEnabled())

            # 1) Clicking Refresh LTV on the read-only telemetry model emits outcome="ok".
            with mock.patch.object(dashboard_analytics, "track") as track_mock:
                dlg.ltv_btn.click()
            track_mock.assert_called_once_with(
                "ecu_tools_action", {"action": "read_ltv", "outcome": "ok"}
            )
            self.assertIsNotNone(dlg._last_ltv)
            assert dlg._last_ltv is not None
            first_snap = dlg._last_ltv
            self.assertEqual(first_snap.protocol_id, "live_model")
            self.assertGreaterEqual(dlg.trims_table.rowCount(), 2)
            self.assertEqual(
                dlg.status_label.text(), "Read from active live/replay telemetry model"
            )
            self.assertEqual(dlg.status_label.toolTip(), "")
            self.assertTrue(dlg.ltv_btn.isEnabled())

            # 2) An exception while reading model values emits outcome="failed" and sets status.
            with (
                mock.patch.object(
                    model,
                    "numeric_values",
                    side_effect=RuntimeError("telemetry model unavailable"),
                ),
                mock.patch.object(dashboard_analytics, "track") as track_mock,
            ):
                dlg.ltv_btn.click()
            track_mock.assert_called_once_with(
                "ecu_tools_action",
                {"action": "read_ltv", "outcome": "failed", "error_kind": "unexpected_error"},
            )
            self.assertIs(dlg._last_ltv, first_snap)
            self.assertEqual(
                dlg.status_label.text(), "Refresh LTV failed: telemetry model unavailable"
            )
            self.assertEqual(dlg.status_label.toolTip(), "telemetry model unavailable")
            self.assertTrue(dlg.ltv_btn.isEnabled())

            # 3) TimeoutError uses format_diagnostic_error consistently with async worker path.
            with (
                mock.patch.object(
                    EcuToolsProvider,
                    "read_learning_table_values",
                    side_effect=TimeoutError("model read timed out"),
                ),
                mock.patch.object(dashboard_analytics, "track") as track_mock,
            ):
                dlg.ltv_btn.click()
            track_mock.assert_called_once_with(
                "ecu_tools_action",
                {"action": "read_ltv", "outcome": "failed", "error_kind": "timeout"},
            )
            self.assertIn("Refresh LTV failed: no response from module", dlg.status_label.text())
            self.assertEqual(dlg.status_label.toolTip(), "model read timed out")

            # 4) Sync ECU info failure populates concise error_kind (NegativeResponseError NRC).
            from nulz.protocols.base import NegativeResponseError

            with (
                mock.patch(
                    "nulz.qt_ui.dialogs.ecu_tools_dialog._sync_exec_info",
                    side_effect=NegativeResponseError(0x27, 0x33),
                ),
                mock.patch.object(dashboard_analytics, "track") as track_mock,
            ):
                self.assertIsNone(dlg.read_ecu_info())
            track_mock.assert_called_once_with(
                "ecu_tools_action",
                {"action": "read_id", "outcome": "failed", "error_kind": "security_denied"},
            )

            # 5) Subsequent successful click clears the error tooltip and emits outcome="ok".
            with mock.patch.object(dashboard_analytics, "track") as track_mock:
                dlg.ltv_btn.click()
            track_mock.assert_called_once_with(
                "ecu_tools_action", {"action": "read_ltv", "outcome": "ok"}
            )
            self.assertEqual(
                dlg.status_label.text(), "Read from active live/replay telemetry model"
            )
            self.assertEqual(dlg.status_label.toolTip(), "")
        finally:
            dlg.close()
            dlg.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
