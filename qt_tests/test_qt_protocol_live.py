"""Offscreen PySide6 tests for PR 1 (#85): live protocol UI, footer, ECU Tools, DTC borrow."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt

from nulz.controller import DashboardController
from nulz.controller_types import HealthCounters, StatusBadge, ViewSnapshot
from nulz.diagnostics import DiagnosticTargetSpec
from nulz.plugins import create_plugin_host
from nulz.plugins.api import DiagnosticsExtensionProvider, ProtocolProvider
from nulz.protocols.base import (
    DtcEntry,
    EcuInfo,
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.qt_ui.chrome import ProtocolFooter
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from nulz.qt_ui.dialogs.protocol_params_dialog import ProtocolParametersDialog
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _isolated_host():
    return create_plugin_host(include_entry_points=False, plugin_dirs=())


class _FakeConn(TransportConnection):
    def __init__(self, cfg: TransportConfig, *, on_open: Any = None) -> None:
        super().__init__(cfg)
        self._open = False
        self._on_open = on_open

    def open(self) -> None:
        if callable(self._on_open):
            self._on_open(self)
        self._open = True

    def close(self) -> None:
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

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

    def recv_frame(self, timeout_s: float = 0.05):
        del timeout_s


class _FakeTransportProvider(TransportProvider):
    provider_id = "mock-can"
    name = "Mock CAN"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=True, kline_bytes=True)

    def __init__(self, *, on_open: Any = None) -> None:
        self._on_open = on_open

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def probe_devices(self):
        return ()

    def open(self, config: TransportConfig) -> TransportConnection:
        conn = _FakeConn(config, on_open=self._on_open)
        conn.open()
        return conn


class _QtMockSession(ProtocolSession):
    protocol_id = "qt_mock"

    def __init__(
        self,
        connection: TransportConnection,
        *,
        provide_ltv: bool = True,
        dtcs: Sequence[DtcEntry] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(connection)
        del kwargs
        self._provide_ltv = provide_ltv
        self._dtcs = list(dtcs)
        self.reset_modes_called: list[str] = []
        self._params = (
            ProtocolParameter(
                param_id="P1", key="rpm", label="Engine RPM", unit="rpm", digits=0, group="Engine"
            ),
            ProtocolParameter(
                param_id="P2", key="ect", label="Coolant Temp", unit="C", digits=1, group="Engine"
            ),
            ProtocolParameter(
                param_id="P3",
                key="vss",
                label="Vehicle Speed",
                unit="km/h",
                digits=0,
                group="Drivetrain",
            ),
        )

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return self._params

    def default_poll_keys(self) -> tuple[str, ...]:
        return ("rpm", "ect")

    def poll_once(self, *, timeout_s: float = 0.5) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(
            protocol_id=self.protocol_id,
            timestamp=time.monotonic(),
            values={"rpm": 1200.0, "ect": 85.0},
        )

    def read_ecu_info(self, *, timeout_s: float = 1.0) -> EcuInfo:
        del timeout_s
        return EcuInfo(
            protocol_id=self.protocol_id,
            vin="1HGCM82633A000002",
            cal_id="QT01",
            cvn="ABCD1234",
            ecu_id="QT-ECU",
            part_number="ECU-QT01A",
            extra={"Auth": "OK", "ROM": "mock_layout"},
        )

    def probe_capabilities(self, *, timeout_s: float = 2.0) -> Mapping[str, str]:
        del timeout_s
        return {"RID 0x31": "AE 10 00 00", "SID 0x3B": "C0 00 00 00"}

    def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
        return (("learned", "Clear Self-Learn"), ("hard", "Hard ECU Reset"))

    def perform_ecu_reset(self, *, mode: str = "learned", timeout_s: float = 2.0) -> str | None:
        del timeout_s
        self.reset_modes_called.append(mode)
        return f"Reset completed ({mode})"

    def read_learning_table_values(self, *, timeout_s: float = 1.0) -> Any | None:
        del timeout_s
        if not self._provide_ltv:
            return None
        return {
            "protocol_id": self.protocol_id,
            "note": "Qt Mock LTV",
            "af_bands": [
                {"band_label": "Idle", "range_label": "0-4 g/s", "value": -0.8, "unit": "%"},
            ],
            "summary_fields": [],
        }

    def read_dtcs(self, *, timeout_s: float = 1.5, **kwargs: Any) -> list[DtcEntry]:
        del timeout_s, kwargs
        return list(self._dtcs)


class _QtMockProtocolProvider(ProtocolProvider):
    protocol_id = "qt_mock"
    name = "Qt Mock Protocol"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        read_dtc=True,
        clear_dtc=True,
        read_ecu_info=True,
    )

    def __init__(self, *, provide_ltv: bool = True, dtcs: Sequence[DtcEntry] = ()) -> None:
        self._provide_ltv = provide_ltv
        self._dtcs = tuple(dtcs)

    def create_session(self, connection: TransportConnection, **options: Any) -> ProtocolSession:
        return _QtMockSession(
            connection,
            provide_ltv=self._provide_ltv,
            dtcs=self._dtcs,
            **options,
        )


class _QtMockDiagProvider(DiagnosticsExtensionProvider):
    provider_id = "qt.mock.diag"

    def __init__(
        self,
        targets: Sequence[DiagnosticTargetSpec],
        target_descs: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self._targets = tuple(targets)
        self._target_descs = {k.lower(): dict(v) for k, v in (target_descs or {}).items()}

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return self._targets

    def dtc_descriptions_for_target(self, target_id: str) -> Mapping[str, str]:
        return self._target_descs.get(target_id.strip().lower(), {})


def _make_view_snapshot(rate_text: str = "Samples:  12.5 Hz | Frames:    0.0 Hz") -> ViewSnapshot:
    return ViewSnapshot(
        generated_at=10.0,
        source_active=True,
        source_state="connected",
        source_detail="Protocol polling: Mock ECM",
        status=StatusBadge("LIVE", "green"),
        schema_text="ok",
        rate_text=rate_text,
        loss_text="Errors: 0 | Source drops: 0",
        raw_record_text="off",
        new_group=False,
        completed_groups=5,
        health=HealthCounters(
            tick=0, groups=5, mismatch=0, errors=0, overrun=0, tx_abort=0, flags="0"
        ),
        runs=(),
        hero_series=(),
    )


class QtProtocolLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def test_connect_button_menu_popup_and_diag_polling_submenu(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _QtMockProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        live_tgt = DiagnosticTargetSpec(
            target_id="qt.mock.ecm",
            name="Qt Mock ECM",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_live_polling=True,
        )
        dtc_only_tgt = DiagnosticTargetSpec(
            target_id="qt.mock.abs",
            name="Qt Mock ABS (DTC Only)",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_live_polling=False,
        )
        host.diagnostics.register(_QtMockDiagProvider((live_tgt, dtc_only_tgt)))

        with tempfile.TemporaryDirectory() as td:
            plan = make_plan(Path(td) / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                assert win.connect_btn is not None
                self.assertIsNone(win.act_connect.menu())
                self.assertIs(win.connect_btn.defaultAction(), win.act_connect)
                self.assertIsNone(win.connect_btn.menu())

                assert win._diag_polling_menu is not None
                win._rebuild_diag_polling_menu()
                menu_texts = [
                    a.text() for a in win._diag_polling_menu.actions() if not a.isSeparator()
                ]
                self.assertTrue(any("CAN Bus Stream" in t for t in menu_texts))
                self.assertTrue(any("Qt Mock ECM" in t for t in menu_texts))
                self.assertFalse(any("Qt Mock ABS" in t for t in menu_texts))

                # Select Poll Parameters is disabled and Channels dock button hidden in idle.
                win._sync_menu_states(force=True)
                self.assertFalse(win._menu_actions["conn.poll_params"].isEnabled())
                self.assertTrue(win.channel_dock.poll_params_btn.isHidden())
                self.assertIn("CAN Bus Stream", win.act_connect.toolTip())

                # Start protocol polling and verify menu sync, Channels dock button & conn.ack.
                win._transport_provider = "mock-can"
                win._transport_interface = "can"
                win._channel = "mock0"
                self.assertTrue(win.connect_protocol_target("qt.mock.ecm"))
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and ctrl.primary_protocol_session() is None:
                    ctrl.pump()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertIsNotNone(ctrl.primary_protocol_session())
                self.assertEqual(ctrl.connection_mode(), "protocol")

                win._sync_menu_states(force=True)
                self.assertTrue(win._menu_actions["conn.poll_params"].isEnabled())
                self.assertFalse(win.channel_dock.poll_params_btn.isHidden())
                self.assertIn("2 / 3", win.channel_dock.poll_params_btn.text())
                self.assertFalse(win._menu_actions["conn.ack"].isEnabled())
                # toggle_ack must be a no-op while in protocol mode.
                prev_ack = win._ack
                win.toggle_ack()
                self.assertEqual(win._ack, prev_ack)

                # Stopping source hides Channels dock Poll Parameters button and updates tooltip.
                ctrl.stop_source()
                win._sync_menu_states(force=True)
                self.assertTrue(win.channel_dock.poll_params_btn.isHidden())
                self.assertIn("Qt Mock ECM", win.act_connect.toolTip())
            finally:
                win.close()
                ctrl.close(timeout=2.0)

    def test_protocol_parameters_dialog_selects_and_applies_live(self) -> None:
        conn = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
        conn.open()
        sess = _QtMockSession(conn)
        sess.open()
        sess.select_parameters(("rpm",))

        dlg = ProtocolParametersDialog(sess, session_label="Qt Mock ECM")
        try:
            self.assertEqual(dlg.table.rowCount(), 3)
            # Filter down to Vehicle Speed and check it.
            dlg.search_edit.setText("speed")
            self.assertEqual(dlg.table.rowCount(), 1)
            item = dlg.table.item(0, 0)
            assert item is not None
            item.setCheckState(Qt.CheckState.Checked)
            dlg._apply_selection()
            self.assertEqual(set(sess.selected_parameters()), {"rpm", "vss"})

            # Default button restores default_poll_keys().
            dlg.search_edit.clear()
            dlg._select_defaults()
            dlg._apply_selection()
            self.assertEqual(set(sess.selected_parameters()), {"rpm", "ect"})
        finally:
            dlg.close()

    def test_footer_and_protocol_info_dialog_render_protocol_mode_and_hide_kline_bitrate(
        self,
    ) -> None:
        footer = ProtocolFooter()
        try:
            view = _make_view_snapshot("Samples:  14.2 Hz | Frames:    0.0 Hz")
            footer.update_from_snapshot(
                view,
                record_status="idle",
                raw_record_status="off",
                control_status="idle",
                source_short="mock-can",
                bitrate=500_000,
                protocol_mode=True,
                is_kline=False,
            )
            self.assertIn("POLL", footer.status_badge.text())
            self.assertIn("14.2 Hz", footer.meta_label.text())
            self.assertNotIn("0.0 Hz", footer.meta_label.text())
            self.assertIn("500k", footer.meta_label.text())

            # K-Line hides CAN bitrate in footer.
            footer.update_from_snapshot(
                view,
                record_status="idle",
                raw_record_status="off",
                control_status="idle",
                source_short="/dev/cu.usbserial",
                bitrate=500_000,
                protocol_mode=True,
                is_kline=True,
            )
            self.assertNotIn("500k", footer.meta_label.text())
        finally:
            footer.close()

        host = _isolated_host()
        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.transport_provider = "serial-kline"
            conn = _FakeConn(
                TransportConfig(provider_id="serial-kline", channel="/dev/cu.usbserial")
            )
            conn.open()
            sess = _QtMockSession(conn)
            sess.open()
            sid = ctrl.attach_protocol_session(sess, start_thread=False)
            ctrl._primary_protocol_session_id = sid
            ctrl._primary_protocol_target_name = "K-Line ECU"
            try:
                dlg = ProtocolInfoDialog(
                    ctrl, channel="/dev/cu.usbserial", ack=True, bitrate=500_000
                )
                try:
                    rows: dict[str, str] = {}
                    for r in range(dlg.table.rowCount()):
                        k_item = dlg.table.item(r, 0)
                        v_item = dlg.table.item(r, 1)
                        if k_item is not None and v_item is not None:
                            rows[k_item.text()] = v_item.text()
                    self.assertIn("Sample rate", rows)
                    self.assertIn("Protocol Polling (Active TX)", rows["Transport mode"])
                    self.assertEqual(rows["Transport adapter"], "/dev/cu.usbserial")
                finally:
                    dlg.close()
            finally:
                ctrl.close(timeout=2.0)

    def test_ecu_tools_3_tabs_on_demand_probe_copy_reset_lifecycle_and_refresh(self) -> None:
        host = _isolated_host()
        pp = _QtMockProtocolProvider(provide_ltv=False)
        host.protocols.register(pp)
        tgt = DiagnosticTargetSpec(
            target_id="qt.mock.ecu",
            name="Qt Mock ECU",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_clear=True,
            supports_live_polling=True,
        )
        host.diagnostics.register(_QtMockDiagProvider((tgt,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            lifecycle_events: list[str] = []
            ctrl.add_bus_lifecycle_listener(lifecycle_events.append)

            # Seed model with a value to verify allow_model_fallback=False on explicit target.
            ctrl.model.ingest_protocol_sample(
                {"stft_b1": 2.5}, timestamp=1.0, received_monotonic=1.0
            )

            disconnected = [False]
            active_conn = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
            active_conn.open()
            active_sess = _QtMockSession(active_conn)
            active_sess.open()
            active_sid = ctrl.attach_protocol_session(active_sess, start_thread=False)

            def _disconnect_live() -> None:
                disconnected[0] = True
                ctrl.detach_protocol_session(active_sid)

            dlg = EcuToolsDialog(
                ctrl,
                protocol_registry=host.protocols,
                diagnostics_registry=host.diagnostics,
                connection_factory=lambda _t: _FakeConn(
                    TransportConfig(provider_id="mock-can", channel="m0")
                ),
                live_bus_conflict_provider=lambda: "" if disconnected[0] else "Live bus active",
                on_disconnect_live_bus=_disconnect_live,
                confirm_fn=lambda _title, _msg: True,
            )
            try:
                self.assertEqual(dlg.tabs.count(), 3)
                # Select the explicit on-demand target (index 1 after active session).
                tgt_idx = next(
                    i
                    for i in range(dlg.session_combo.count())
                    if isinstance(dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                    and dlg.session_combo.itemData(i).target_id == "qt.mock.ecu"
                )
                dlg.session_combo.setCurrentIndex(tgt_idx)

                # Read ECU info calls _ensure_bus_available -> disconnects live bus & refreshes!
                info = dlg.read_ecu_info()
                self.assertIsNotNone(info)
                assert info is not None
                self.assertTrue(disconnected[0])
                self.assertEqual(dlg.vin_label.text(), "1HGCM82633A000002")
                self.assertIn("ABCD1234", dlg.cal_label.text())
                self.assertEqual(dlg.extra_table.rowCount(), 2)
                # Stale active session entry removed after _ensure_bus_available refreshed combo.
                self.assertFalse(
                    any(
                        isinstance(dlg.session_combo.itemData(i), ProtocolSession)
                        for i in range(dlg.session_combo.count())
                    )
                )

                # Probe capabilities merges rows into extra_table and Copy Info includes them.
                caps = dlg.probe_capabilities()
                self.assertIn("RID 0x31", caps)
                self.assertEqual(dlg.extra_table.rowCount(), 4)
                copied = dlg.copy_ecu_info()
                self.assertIn("1HGCM82633A000002", copied)
                self.assertIn("RID 0x31: AE 10 00 00", copied)

                # LTV on explicit target with provide_ltv=False MUST NOT fall back to model!
                ltv = dlg.refresh_ltv()
                self.assertIsNotNone(ltv)
                assert ltv is not None
                self.assertEqual(ltv.summary_fields, ())
                self.assertEqual(ltv.af_bands, ())
                self.assertIn("not supported", ltv.note.lower())

                # Execute reset emits "ecu_reset" bus lifecycle event.
                ok = dlg.execute_reset()
                self.assertTrue(ok)
                self.assertIn("ecu_reset", lifecycle_events)

                # sync_connection_settings updates adapter state and preserves target selection.
                dlg._transport_registry = host.transports
                dlg.sync_connection_settings(
                    provider_id="serial-kline",
                    interface="kline",
                    channel="/dev/cu.usbserial",
                    bitrate=10_400,
                )
                self.assertIn("/dev/cu.usbserial", dlg.adapter_label.text())
                self.assertNotIn("kbps", dlg.adapter_label.text())
                cur_t = dlg.current_target()
                self.assertIsNotNone(cur_t)
                assert cur_t is not None
                self.assertEqual(cur_t.target_id, "qt.mock.ecu")
            finally:
                dlg.close()
                ctrl.close(timeout=2.0)

    def test_dtc_dialog_uses_meta_target_id_borrows_and_refreshes_combo(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _QtMockProtocolProvider(
            dtcs=[DtcEntry(code="P0420", raw_code=0x0420, status="confirmed")]
        )
        host.transports.register(tp)
        host.protocols.register(pp)
        ecm_tgt = DiagnosticTargetSpec(
            target_id="qt.mock.ecm",
            name="Qt Mock ECM",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_clear=True,
            supports_live_polling=True,
        )
        host.diagnostics.register(
            _QtMockDiagProvider(
                (ecm_tgt,),
                target_descs={"qt.mock.ecm": {"P0420": "Per-Target ECM Catalyst Desc"}},
            )
        )

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            try:
                self.assertTrue(
                    ctrl.start_protocol_target(
                        ecm_tgt,
                        channel="mock0",
                        provider_id="mock-can",
                        interface="can",
                        poll_interval_s=0.02,
                    )
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and ctrl.primary_protocol_session() is None:
                    ctrl.pump()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertIsNotNone(ctrl.primary_protocol_session())

                dlg = DtcManagerDialog(
                    ctrl,
                    transport_registry=host.transports,
                    protocol_registry=host.protocols,
                    diagnostics_registry=host.diagnostics,
                    default_transport_provider="mock-can",
                    default_interface="can",
                    default_channel="mock0",
                )
                try:
                    # Active session entry is selected and resolves target_id from meta.
                    cur_sess = dlg.current_session()
                    assert cur_sess is not None
                    self.assertEqual(dlg._active_session_target_id(cur_sess), "qt.mock.ecm")
                    entries = dlg.read_dtcs()
                    self.assertEqual(len(entries), 1)
                    self.assertEqual(entries[0].description, "Per-Target ECM Catalyst Desc")
                finally:
                    dlg.close()
            finally:
                ctrl.close(timeout=2.0)

    def test_bus_exclusive_delegation_and_inflight_proto_connect_safety_guards(self) -> None:
        open_entered = threading.Event()
        allow_open = threading.Event()

        def _on_open(_conn: _FakeConn) -> None:
            open_entered.set()
            allow_open.wait(timeout=3.0)

        host = _isolated_host()
        tp = _FakeTransportProvider(on_open=_on_open)
        pp = _QtMockProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        tgt = DiagnosticTargetSpec(
            target_id="qt.mock.slow",
            name="Slow ECM",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_live_polling=True,
        )
        host.diagnostics.register(_QtMockDiagProvider((tgt,)))

        with tempfile.TemporaryDirectory() as td:
            plan = make_plan(Path(td) / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                # Controller bus_exclusive_active flows through shell.bus_exclusive_active.
                self.assertFalse(win.bus_exclusive_active)
                ctrl.acquire_bus_exclusive("test_owner")
                self.assertTrue(win.bus_exclusive_active)
                ctrl.release_bus_exclusive("test_owner")
                self.assertFalse(win.bus_exclusive_active)

                # Start in-flight protocol connect and verify update & flash safety guards catch it.
                win._transport_provider = "mock-can"
                win._transport_interface = "can"
                win._channel = "mock0"
                self.assertTrue(win.connect_protocol_target("qt.mock.slow"))
                self.assertTrue(open_entered.wait(timeout=2.0))
                self.assertTrue(ctrl.is_primary_protocol_connecting())

                safety = win.install_safety_state()
                self.assertTrue(safety.live_connected)
                flash_conflict = win._flash_bus_conflict_reason()
                self.assertTrue(flash_conflict)
            finally:
                allow_open.set()
                win.close()
                ctrl.close(timeout=2.0)

    def test_flash_disconnect_mcp_sync_and_incompatible_connect_reset(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _QtMockProtocolProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        tgt = DiagnosticTargetSpec(
            target_id="qt.mock.ecm",
            name="Qt Mock ECM",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_live_polling=True,
        )
        kline_tgt = DiagnosticTargetSpec(
            target_id="qt.mock.kline",
            name="Qt Mock K-Line",
            protocol_id="qt_mock",
            transport_hint="kline",
            supports_live_polling=True,
        )
        host.diagnostics.register(_QtMockDiagProvider((tgt, kline_tgt)))

        with tempfile.TemporaryDirectory() as td:
            plan = make_plan(Path(td) / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                win._transport_provider = "mock-can"
                win._transport_interface = "can"
                win._channel = "mock0"
                self.assertTrue(win.connect_protocol_target("qt.mock.ecm"))
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and ctrl.primary_protocol_session() is None:
                    ctrl.pump()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertEqual(ctrl.connection_mode(), "protocol")

                # 1. _stop_live_activities_for_flashing stops primary protocol cleanly to idle.
                win._stop_live_activities_for_flashing()
                self.assertTrue(ctrl.drain_until_idle(timeout=2.0))
                self.assertEqual(ctrl.source_state, "stopped")
                self.assertEqual(ctrl.connection_mode(), "idle")
                self.assertEqual(ctrl._primary_protocol_target_name, "")

                # 2. Failed start_protocol_target_checked must NOT clobber _connect_mode/target.
                win._connect_mode = "can"
                win._connect_target_id = ""
                win._transport_provider = "python-can"
                win._transport_interface = "pcan"
                self.assertFalse(win.connect_protocol_target("qt.mock.kline"))
                self.assertEqual(win._connect_mode, "can")
                self.assertEqual(win._connect_target_id, "")

                # 3. QtWorkbenchBridge.sync_source_mode updates _connect_mode and menu checkmarks.
                from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge

                win._connect_mode = "protocol"
                win._connect_target_id = "qt.mock.ecm"
                qt_bridge = QtWorkbenchBridge(win)
                qt_bridge.sync_source_mode(
                    provider_id="python-can",
                    interface="pcan",
                    channel="PCAN_USBBUS1",
                    connect_mode="can",
                    connect_target_id="",
                )
                self.assertEqual(win._connect_mode, "can")
                self.assertEqual(win._connect_target_id, "")

                # Even if _connect_mode somehow remained protocol while live CAN is active,
                # menu reflects active_mode == "live".
                win._connect_mode = "protocol"
                win._connect_target_id = "qt.mock.ecm"
                ctrl.source_state = "connected"
                ctrl.demo_source = False
                assert win._diag_polling_menu is not None
                win._rebuild_diag_polling_menu()
                raw_actions = [
                    a for a in win._diag_polling_menu.actions() if "CAN Bus Stream" in a.text()
                ]
                proto_actions = [
                    a for a in win._diag_polling_menu.actions() if a.text() == "Qt Mock ECM"
                ]
                self.assertTrue(raw_actions and raw_actions[0].isChecked())
                self.assertTrue(proto_actions and not proto_actions[0].isChecked())
                ctrl.source_state = "stopped"

                # 4. _start_live_transport resets incompatible stored protocol target.
                win._transport_provider = "python-can"
                win._transport_interface = "pcan"
                win._channel = ""
                win._connect_mode = "protocol"
                win._connect_target_id = "qt.mock.kline"
                win._start_live_transport()
                self.assertEqual(win._connect_mode, "can")
                self.assertEqual(win._connect_target_id, "")

                # 5. Settings -> Telemetry exposes CAN Bus Stream / ECU Diagnostic Polling / Demo.
                from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog

                sdlg = SettingsDialog(
                    theme="dark",
                    channel="mock0",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="mock-can",
                    interface="can",
                    connect_mode="can",
                    connect_target_id="",
                    live_polling_targets=ctrl.live_polling_targets(),
                    validate_protocol_target=ctrl.validate_protocol_target_transport,
                    transport_registry=host.transports,
                    initial_section="telemetry",
                )
                try:
                    self.assertTrue(sdlg.source_can_radio.isChecked())
                    self.assertFalse(sdlg.protocol_target_combo.isEnabled())
                    self.assertFalse(sdlg.demo_source_combo.isEnabled())
                    sdlg.source_protocol_radio.setChecked(True)
                    self.assertTrue(sdlg.protocol_target_combo.isEnabled())
                    self.assertFalse(sdlg.demo_source_combo.isEnabled())
                    sdlg._on_apply()
                    assert sdlg.result_value is not None
                    self.assertEqual(sdlg.result_value.connect_mode, "protocol")
                    self.assertTrue(sdlg.result_value.connect_target_id)
                finally:
                    sdlg.close()
            finally:
                win.close()
                ctrl.close(timeout=2.0)

    def test_ecu_tools_active_session_no_model_fallback_and_readonly_ltv_available(self) -> None:
        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _QtMockProtocolProvider(provide_ltv=False)
        host.transports.register(tp)
        host.protocols.register(pp)
        tgt = DiagnosticTargetSpec(
            target_id="qt.mock.ecu",
            name="Qt Mock ECU",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_clear=True,
            supports_live_polling=True,
        )
        host.diagnostics.register(_QtMockDiagProvider((tgt,)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            ctrl.model.ingest_protocol_sample(
                {"stft_b1": 3.5}, timestamp=1.0, received_monotonic=1.0
            )
            try:
                # 1. Active TX session with provide_ltv=False does NOT fall back to model.
                tx_conn = _FakeConn(
                    TransportConfig(provider_id="mock-can", channel="m0", listen_only=False)
                )
                tx_conn.open()
                tx_sess = _QtMockSession(tx_conn, provide_ltv=False)
                tx_sess.open()
                dlg = EcuToolsDialog(
                    ctrl,
                    session=tx_sess,
                    transport_registry=host.transports,
                    protocol_registry=host.protocols,
                    diagnostics_registry=host.diagnostics,
                )
                try:
                    snap = dlg.refresh_ltv()
                    self.assertIsNotNone(snap)
                    assert snap is not None
                    self.assertEqual(snap.summary_fields, ())
                    self.assertIn("not supported", snap.note.lower())

                    # Read-only model LTV item is still present in combo alongside targets.
                    model_idx = next(
                        (
                            i
                            for i in range(dlg.session_combo.count())
                            if dlg.session_combo.itemData(i) is None
                        ),
                        -1,
                    )
                    self.assertGreaterEqual(model_idx, 0)
                    dlg.session_combo.setCurrentIndex(model_idx)
                    self.assertTrue(dlg.ltv_btn.isEnabled())
                    self.assertFalse(dlg.info_btn.isEnabled())
                    model_snap = dlg.refresh_ltv()
                    self.assertIsNotNone(model_snap)
                    assert model_snap is not None
                    self.assertEqual(model_snap.protocol_id, "live_model")
                    self.assertTrue(model_snap.summary_fields)
                finally:
                    dlg.close()

                # 2. Listen-only active session disables ltv_btn.
                lo_conn = _FakeConn(
                    TransportConfig(provider_id="mock-can", channel="m0", listen_only=True)
                )
                lo_conn.open()
                lo_sess = _QtMockSession(lo_conn, provide_ltv=True)
                lo_sess.open()
                lo_dlg = EcuToolsDialog(ctrl, session=lo_sess)
                try:
                    self.assertFalse(lo_dlg.ltv_btn.isEnabled())
                finally:
                    lo_dlg.close()
            finally:
                ctrl.close(timeout=2.0)

    def test_review_fixes_reset_modes_borrow_detach_lease_telemetry_and_deferred_record(
        self,
    ) -> None:
        from nulz import recording as dashboard_recording
        from nulz import replay as dashboard_replay
        from nulz import settings as dashboard_settings
        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.model import TelemetryModel
        from nulz.protocols.base import ProtocolError
        from nulz.qt_ui.dialogs._ecu_tools_ops import (
            capture_session_id,
            run_ecu_tools_on_target,
            run_with_borrowed_session,
            start_reset_worker,
        )
        from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog

        class _CustomModesProvider(_QtMockProtocolProvider):
            capabilities = ProtocolCapabilities(
                live_polling=True,
                read_dtc=True,
                clear_dtc=True,
                read_ecu_info=True,
                supported_transports=("can", "iso15765", "kline"),
            )

            def supported_reset_modes(self) -> tuple[tuple[str, str], ...]:
                return (
                    ("learned", "Clear Self-Learn"),
                    ("custom_reset", "Custom Calibration Reset"),
                )

        host = _isolated_host()
        tp = _FakeTransportProvider()
        pp = _CustomModesProvider()
        host.transports.register(tp)
        host.protocols.register(pp)
        tgt = DiagnosticTargetSpec(
            target_id="qt.mock.custom",
            name="Qt Custom ECU",
            protocol_id="qt_mock",
            transport_hint="can",
            supports_clear=True,
            supports_live_polling=True,
        )
        kline_tgt = DiagnosticTargetSpec(
            target_id="qt.mock.kline",
            name="Qt K-Line ECU",
            protocol_id="qt_mock",
            transport_hint="kline",
            supports_clear=True,
            supports_live_polling=True,
        )
        host.diagnostics.register(_QtMockDiagProvider((tgt, kline_tgt)))

        with tempfile.TemporaryDirectory() as td:
            ctrl = DashboardController(settings_path=Path(td) / "s.json", plugin_host=host)
            lifecycle_events: list[str] = []
            ctrl.add_bus_lifecycle_listener(lifecycle_events.append)
            try:
                # 1. On-demand EcuToolsDialog loads custom reset modes from ProtocolProvider.
                lease_observed: list[bool] = []
                dlg = EcuToolsDialog(
                    ctrl,
                    protocol_registry=host.protocols,
                    diagnostics_registry=host.diagnostics,
                    connection_factory=lambda _t: _FakeConn(
                        TransportConfig(provider_id="mock-can", channel="m0")
                    ),
                    confirm_fn=lambda _t, _m: True,
                )
                try:
                    tgt_idx = next(
                        i
                        for i in range(dlg.session_combo.count())
                        if isinstance(dlg.session_combo.itemData(i), DiagnosticTargetSpec)
                        and dlg.session_combo.itemData(i).target_id == "qt.mock.custom"
                    )
                    dlg.session_combo.setCurrentIndex(tgt_idx)
                    modes = [
                        (dlg.reset_mode_combo.itemText(i), dlg.reset_mode_combo.itemData(i))
                        for i in range(dlg.reset_mode_combo.count())
                    ]
                    self.assertEqual(
                        modes,
                        [
                            ("Clear Self-Learn", "learned"),
                            ("Custom Calibration Reset", "custom_reset"),
                        ],
                    )
                    # 2. run_ecu_tools_on_target holds bus_exclusive lease and releases in finally.
                    self.assertFalse(ctrl.bus_exclusive_active)
                    run_ecu_tools_on_target(
                        dlg,
                        tgt,
                        dlg._adapter_snapshot(),
                        lambda _p: lease_observed.append(ctrl.bus_exclusive_active),
                    )
                    self.assertEqual(lease_observed, [True])
                    self.assertFalse(ctrl.bus_exclusive_active)

                    # 3. Reset worker still emits ecu_reset even if dialog closes mid-flight.
                    reset_done = threading.Event()
                    orig_start = dlg._start_worker

                    def _wrap_start(fn, *, initial_status: str = "") -> None:
                        def _wrapped(op_id: int) -> None:
                            try:
                                fn(op_id)
                            finally:
                                reset_done.set()

                        orig_start(_wrapped, initial_status=initial_status)

                    dlg._start_worker = _wrap_start  # type: ignore[method-assign]
                    start_reset_worker(dlg)
                    dlg._teardown_on_close()
                    self.assertTrue(reset_done.wait(timeout=2.0))
                    self.assertIn("ecu_reset", lifecycle_events)
                finally:
                    dlg.close()

                # 4. Captured session_id raises ProtocolError after detach instead of bypassing.
                c_det = _FakeConn(TransportConfig(provider_id="mock-can", channel="m0"))
                c_det.open()
                s_det = _QtMockSession(c_det)
                s_det.open()
                sid = ctrl.attach_protocol_session(s_det, start_thread=False)
                captured = capture_session_id(ctrl, s_det)
                self.assertEqual(captured, sid)
                ctrl.detach_protocol_session(sid)
                with self.assertRaises(ProtocolError):
                    run_with_borrowed_session(
                        ctrl, s_det, lambda _s: "should_not_run", session_id=captured
                    )

                # 5. SettingsDialog restores preferred CAN radio after K-Line -> CAN round-trip.
                sdlg = SettingsDialog(
                    theme="dark",
                    channel="mock0",
                    ack=True,
                    demo=False,
                    record_trc=False,
                    provider_id="mock-can",
                    interface="can",
                    connect_mode="can",
                    connect_target_id="",
                    live_polling_targets=ctrl.live_polling_targets(),
                    validate_protocol_target=ctrl.validate_protocol_target_transport,
                    transport_registry=host.transports,
                )
                try:
                    self.assertTrue(sdlg.source_can_radio.isChecked())
                    kl_idx = sdlg.provider_combo.findData("serial-kline")
                    can_idx = sdlg.provider_combo.findData("mock-can")
                    self.assertGreaterEqual(kl_idx, 0)
                    self.assertGreaterEqual(can_idx, 0)
                    sdlg.provider_combo.setCurrentIndex(kl_idx)
                    self.assertTrue(sdlg.source_protocol_radio.isChecked())
                    sdlg.provider_combo.setCurrentIndex(can_idx)
                    self.assertTrue(sdlg.source_can_radio.isChecked())
                finally:
                    sdlg.close()
            finally:
                ctrl.close(timeout=2.0)

            # 6. Persisted connect_mode/target restores on startup + deferred --record + Save As.
            settings_path = Path(td) / "persisted.json"
            dashboard_settings.save(
                settings_path,
                dashboard_settings.Settings(
                    auto_connect=True,
                    connection=dashboard_settings.ConnectionSettings(
                        provider_id="mock-can",
                        interface="can",
                        channel="mock0",
                        connect_mode="protocol",
                        connect_target_id="qt.mock.custom",
                    ),
                ),
            )
            from nulz import cli
            from nulz.qt_ui.services import QtDialogService

            class _SaveOnlyDialogs(QtDialogService):
                def save_file(
                    self,
                    parent: Any,
                    caption: str,
                    start_dir: str = "",
                    name_filter: str = "",
                ) -> tuple[str, str]:
                    del parent, caption, start_dir, name_filter
                    return str(dst_mlg), ""

            rec_out = Path(td) / "deferred.mlg"
            plan = cli.parse_cli(
                ["--no-log-file", "--settings", str(settings_path), "--record", str(rec_out)]
            )
            assert isinstance(plan, cli.LaunchDashboard)
            ctrl2 = DashboardController(settings_path=settings_path, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl2, plugin_host=host)
            try:
                self.assertEqual(win._connect_mode, "protocol")
                self.assertEqual(win._connect_target_id, "qt.mock.custom")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and (
                    ctrl2.primary_protocol_session() is None or ctrl2.recorder is None
                ):
                    win._pump_tick()
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertIsNotNone(ctrl2.primary_protocol_session())
                self.assertIsNotNone(ctrl2.recorder)
                binding_keys = {b.key for b in ctrl2._mlg_bindings}
                self.assertIn("ect", binding_keys)
                self.assertIn("vss", binding_keys)
                ctrl2.stop_recording()
                ctrl2.stop_source()

                # Save Recording As copies <stem>.channels.json alongside the .mlg copy.
                long_key = "watch:very_long_canonical_channel_name_for_save_as_test"
                src_mlg = Path(td) / "orig.mlg"
                dst_mlg = Path(td) / "copied.mlg"
                cat = ChannelCatalog(
                    (ChannelSpec(key=long_key, label="Long", unit="V", group="Watch", digits=2),)
                )
                model = TelemetryModel()
                model.ingest_protocol_sample({long_key: 4.2}, timestamp=0.0, received_monotonic=0.0)
                rec = dashboard_recording.TelemetryMlgRecorder(
                    src_mlg,
                    start_epoch=time.time(),
                    bindings=dashboard_recording.build_bindings(cat),
                )
                rec.append(model, 0.0)
                rec.close()
                win._last_recording_path = src_mlg
                undo = win.override_services(dialogs=_SaveOnlyDialogs())
                try:
                    win.save_recording_as()
                finally:
                    undo()
                self.assertTrue(dashboard_recording.channels_sidecar_path(dst_mlg).is_file())
                loaded = dashboard_replay.load_mlg(dst_mlg)
                self.assertIn(long_key, loaded.columns)
            finally:
                win.close()
                ctrl2.close(timeout=2.0)

    def test_protocol_notices_deduplicate_in_toast_stack_by_origin_key(self) -> None:
        from nulz.inbox import Origin

        host = _isolated_host()
        with tempfile.TemporaryDirectory() as td:
            plan = make_plan(Path(td) / "settings.json")
            ctrl = DashboardController(settings_path=plan.settings, plugin_host=host)
            win = DashboardMainWindow(plan, controller=ctrl, plugin_host=host)
            try:
                origin = Origin("protocol", 7, 1)
                ctrl._emit_notice(
                    origin=origin,
                    kind="protocol",
                    severity="warning",
                    detail="Protocol polling (ssm) transient error: timeout; retrying...",
                )
                win._pump_tick()
                self.app.processEvents()
                self.assertEqual(len(win.toasts._entries), 1)

                ctrl._emit_notice(
                    origin=origin,
                    kind="protocol",
                    severity="info",
                    detail="Protocol polling (ssm) recovered after 1 transient error.",
                )
                win._pump_tick()
                self.app.processEvents()
                self.assertEqual(len(win.toasts._entries), 1)
                self.assertIn("recovered", win.toasts._entries[0][1].text().lower())

                ctrl._emit_notice(
                    origin=origin,
                    kind="protocol",
                    severity="error",
                    detail="Protocol polling failed: SSM2 timeout",
                )
                win._pump_tick()
                self.app.processEvents()
                self.assertEqual(len(win.toasts._entries), 1)
                self.assertEqual(
                    win.toasts._entries[0][0].property("toast_key"),
                    "protocol:protocol:7:1",
                )
                self.assertIn("failed", win.toasts._entries[0][1].text().lower())
            finally:
                win.close()
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
