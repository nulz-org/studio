"""Offscreen PySide6 and unit tests for multi-module Clear DTC in All Compatible Modules mode."""

from __future__ import annotations

import threading
import time
import types
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QDialog

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import BUILTIN_OBD2_TARGET, DiagnosticTargetSpec
from nulz.plugins.api import (
    DiagnosticsExtensionProvider,
    DiagnosticsRegistry,
    ProtocolProvider,
    ProtocolRegistry,
)
from nulz.protocols.base import (
    DtcEntry,
    NegativeResponseError,
    ProtocolParameter,
    ProtocolSample,
    ProtocolSession,
)
from nulz.qt_ui.dialogs._dtc_clear_all import (
    ClearAllReport,
    ModuleClearOutcome,
    clear_all_analytics_props,
    format_clear_all_status,
    format_clear_error_detail,
    format_scan_badge,
    format_target_bus_protocol,
    has_clearable_dtcs,
    is_powertrain_target,
)
from nulz.qt_ui.dialogs._dtc_clear_all_dialog import MultiModuleClearConfirmDialog
from nulz.qt_ui.dialogs._dtc_dialog_ui import TargetScanSummary
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.ui_ids import UI_ID_PROPERTY
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
)
from nulz.transport.isotp import IsoTpTimeoutError
from nulz.transport.j2534_defs import J2534_ERR_NOT_SUPPORTED, J2534Error
from qt_tests._qt_workbench_helpers import ensure_qt_app

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


class _FakeConn(TransportConnection):
    def __init__(self, cfg: TransportConfig | None = None) -> None:
        super().__init__(
            cfg
            or TransportConfig(
                provider_id="mock",
                interface="can",
                channel="ch0",
                bitrate=500_000,
                listen_only=False,
            )
        )
        self._open = True
        self.close_count = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        if self._open:
            self.close_count += 1
        self._open = False

    def send_frame(self, can_id: int, data: bytes, **kwargs: Any) -> None:
        del can_id, data, kwargs

    def recv_frame(self, timeout_s: float = 0.05) -> None:
        del timeout_s


class _ScriptedProtoSession(ProtocolSession):
    def __init__(
        self,
        connection: TransportConnection,
        *,
        protocol_id: str,
        target_key: str,
        read_handler: Callable[[str], list[DtcEntry]],
        clear_handler: Callable[[str, TransportConnection], bool],
    ) -> None:
        super().__init__(connection)
        self.protocol_id = protocol_id
        self._target_key = target_key
        self._read_handler = read_handler
        self._clear_handler = clear_handler

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id=self.protocol_id, timestamp=0.0, values={})

    def read_dtcs(self, *, timeout_s: float = 1.0) -> list[DtcEntry]:
        del timeout_s
        return list(self._read_handler(self._target_key))

    def clear_dtcs(self, *, timeout_s: float = 2.0) -> bool:
        del timeout_s
        return bool(self._clear_handler(self._target_key, self.connection))


class _ScriptedProtoProvider(ProtocolProvider):
    def __init__(
        self,
        protocol_id: str,
        *,
        read_handler: Callable[[str], list[DtcEntry]],
        clear_handler: Callable[[str, TransportConnection], bool],
    ) -> None:
        self.protocol_id = protocol_id
        self.display_name = protocol_id.upper()
        self._read_handler = read_handler
        self._clear_handler = clear_handler

    def create_session(
        self,
        connection: TransportConnection,
        **options: object,
    ) -> ProtocolSession:
        target_key = str(options.get("target_key", "") or "")
        return _ScriptedProtoSession(
            connection,
            protocol_id=self.protocol_id,
            target_key=target_key,
            read_handler=self._read_handler,
            clear_handler=self._clear_handler,
        )


class _TargetsDiagExt(DiagnosticsExtensionProvider):
    def __init__(self, targets: Sequence[DiagnosticTargetSpec]) -> None:
        self.provider_id = "test.multi_clear.diag"
        self.display_name = "Test Multi-Clear Diagnostics"
        self._targets = tuple(targets)

    def diagnostic_targets(self) -> tuple[DiagnosticTargetSpec, ...]:
        return self._targets


class _TrackingTransportProvider:
    def __init__(
        self,
        *,
        capabilities: TransportCapabilities,
        on_open: Callable[[TransportConfig], _FakeConn] | None = None,
    ) -> None:
        self.capabilities = capabilities
        self._on_open = on_open
        self.opened_configs: list[TransportConfig] = []
        self.opened_conns: list[_FakeConn] = []

    def open(self, cfg: TransportConfig) -> _FakeConn:
        self.opened_configs.append(cfg)
        conn = self._on_open(cfg) if self._on_open is not None else _FakeConn(cfg)
        self.opened_conns.append(conn)
        return conn


class _TrackingTransportRegistry:
    def __init__(self, provider: _TrackingTransportProvider) -> None:
        self._provider = provider

    def get(self, _provider_id: str) -> _TrackingTransportProvider:
        return self._provider


def _collect_ui_ids(root: QObject) -> set[str]:
    found: set[str] = set()
    root_id = root.property(UI_ID_PROPERTY)
    if isinstance(root_id, str) and root_id:
        found.add(root_id)
    for child in root.findChildren(QObject):
        val = child.property(UI_ID_PROPERTY)
        if isinstance(val, str) and val:
            found.add(val)
    return found


def _sample_targets() -> tuple[DiagnosticTargetSpec, ...]:
    return (
        DiagnosticTargetSpec(
            target_id="acme.ecm",
            name="ECM (Engine Control)",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8, "target_key": "acme.ecm"},
            supports_clear=True,
            supports_freeze_frame=True,
            order=10,
        ),
        DiagnosticTargetSpec(
            target_id="acme.bcm",
            name="BCM (Body Control)",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x745, "rx_id": 0x765, "target_key": "acme.bcm"},
            supports_clear=True,
            order=20,
        ),
        DiagnosticTargetSpec(
            target_id="acme.ipdm",
            name="IPDM E/R",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x74D, "rx_id": 0x76D, "target_key": "acme.ipdm"},
            supports_clear=True,
            order=30,
        ),
        DiagnosticTargetSpec(
            target_id="acme.abs",
            name="ABS / VDC",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x784, "rx_id": 0x78C, "target_key": "acme.abs"},
            supports_clear=True,
            order=40,
        ),
        DiagnosticTargetSpec(
            target_id="acme.cluster",
            name="Instrument Cluster (Read-Only)",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x743, "rx_id": 0x763, "target_key": "acme.cluster"},
            supports_clear=False,
            order=50,
        ),
    )


def _build_dialog(
    *,
    targets: Sequence[DiagnosticTargetSpec],
    read_handler: Callable[[str], list[DtcEntry]],
    clear_handler: Callable[[str, TransportConnection], bool],
    transport_provider: _TrackingTransportProvider | None = None,
    default_provider: str = "gs_usb",
    default_interface: str = "can",
    connection_factory: Callable[[DiagnosticTargetSpec], TransportConnection] | None = None,
    live_bus_conflict_provider: Callable[[], str] | None = None,
    on_disconnect_live_bus: Callable[[], None] | None = None,
    confirm_fn: Callable[[str, str], bool] | None = None,
) -> tuple[DtcManagerDialog, _TrackingTransportProvider]:
    proto_reg = ProtocolRegistry()
    proto_reg.register(
        _ScriptedProtoProvider("uds", read_handler=read_handler, clear_handler=clear_handler)
    )
    proto_reg.register(
        _ScriptedProtoProvider("kline_diag", read_handler=read_handler, clear_handler=clear_handler)
    )
    diag_reg = DiagnosticsRegistry()
    diag_reg.register(_TargetsDiagExt(targets))
    prov = transport_provider or _TrackingTransportProvider(
        capabilities=TransportCapabilities(can_frames=True)
    )
    t_reg = _TrackingTransportRegistry(prov)
    ctrl = types.SimpleNamespace(_protocol_sessions={})
    dlg = DtcManagerDialog(
        ctrl,
        transport_registry=cast("Any", t_reg),
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        default_transport_provider=default_provider,
        default_interface=default_interface,
        default_channel="ch0",
        default_bitrate=500_000,
        connection_factory=connection_factory,
        live_bus_conflict_provider=live_bus_conflict_provider,
        on_disconnect_live_bus=on_disconnect_live_bus,
        confirm_fn=confirm_fn,
    )
    return dlg, prov


def _wait_worker_idle(dlg: DtcManagerDialog, *, timeout_s: float = 4.0) -> None:
    app = ensure_qt_app()
    deadline = time.monotonic() + timeout_s
    while dlg._worker_busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert not dlg._worker_busy, "DTC worker did not finish before timeout"


def test_powertrain_classification_and_format_helpers() -> None:
    assert is_powertrain_target(BUILTIN_OBD2_TARGET)
    assert is_powertrain_target(
        DiagnosticTargetSpec(
            target_id="acme.ecu_7e0",
            name="Primary Controller",
            protocol_id="uds",
            protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
        )
    )
    assert is_powertrain_target(
        DiagnosticTargetSpec(
            target_id="acme.tcm_can",
            name="Transmission Control",
            protocol_id="uds",
            protocol_options={"tx_id": 0x7E1, "rx_id": 0x7E9},
        )
    )
    assert is_powertrain_target(
        DiagnosticTargetSpec(
            target_id="acme.kline_eng",
            name="K-Line Controller",
            protocol_id="kline_diag",
            transport_hint="kline",
            protocol_options={"target_addr": 0x10},
        )
    )
    assert not is_powertrain_target(
        DiagnosticTargetSpec(
            target_id="acme.bcm",
            name="BCM (Body Control)",
            protocol_id="uds",
            protocol_options={"tx_id": 0x745, "rx_id": 0x765},
        )
    )
    assert not is_powertrain_target(
        DiagnosticTargetSpec(
            target_id="acme.abs_ecu",
            name="ABS / VDC ECU",
            protocol_id="uds",
            protocol_options={"tx_id": 0x784, "rx_id": 0x78C},
        )
    )
    assert not is_powertrain_target(
        DiagnosticTargetSpec(
            target_id="acme.ipdm",
            name="IPDM E/R",
            description="Intelligent Power Distribution Module (Engine Room)",
            protocol_id="uds",
            protocol_options={"tx_id": 0x74D, "rx_id": 0x76D},
        )
    )

    assert not has_clearable_dtcs([])
    assert not has_clearable_dtcs([DtcEntry(code="P0420", raw_code=0x0420, status="permanent")])
    assert has_clearable_dtcs([DtcEntry(code="P0300", raw_code=0x0300, status="pending")])
    assert has_clearable_dtcs([DtcEntry(code="P0300", raw_code=0x0300, status="confirmed")])

    proto_txt = format_target_bus_protocol(_sample_targets()[0])
    assert proto_txt == "uds · CAN 0x7E0/0x7E8"

    assert format_scan_badge(None)[0] == "Not scanned"
    assert format_scan_badge(TargetScanSummary("acme.bcm", responded=False))[0] == "No response"
    assert format_scan_badge(TargetScanSummary("acme.bcm", responded=True))[0] == "No DTCs"
    badge_txt, badge_color, badge_tip = format_scan_badge(
        TargetScanSummary(
            "acme.ecm",
            responded=True,
            entries=(
                DtcEntry(code="P0300", raw_code=0x0300, status="confirmed"),
                DtcEntry(code="P0420", raw_code=0x0420, status="permanent"),
            ),
        )
    )
    assert badge_txt == "1 DTC(s) + 1 permanent"
    assert badge_color == "#ef4444"
    assert "P0300" in badge_tip

    detail, tech = format_clear_error_detail(
        NegativeResponseError(0x14, 0x12), target_name="BCM (Body Control)"
    )
    assert detail == "Option is not supported by this module."
    assert "0x12" in tech

    partial_report = ClearAllReport(
        outcomes=(
            ModuleClearOutcome("acme.ecm", "ECM", "cleared", "DTCs cleared."),
            ModuleClearOutcome("acme.bcm", "BCM", "failed", "Conditions not met.", "NRC 0x22"),
            ModuleClearOutcome("acme.abs", "ABS", "skipped", "Not selected."),
        )
    )
    status_txt, status_tip = format_clear_all_status(partial_report)
    assert "Cleared 1/2 selected module(s)" in status_txt
    assert "1 failed" in status_txt
    assert "1 skipped" in status_txt
    assert "BCM: NRC 0x22" in status_tip
    assert clear_all_analytics_props(partial_report) == {
        "scope": "all",
        "outcome": "partial",
        "cleared_count": 1,
        "failed_count": 1,
        "skipped_count": 1,
    }


def test_confirm_dialog_defaults_selection_buttons_warning_and_ui_ids() -> None:
    ensure_qt_app()
    targets = _sample_targets()
    clearable = [t for t in targets if t.supports_clear]
    unsupported = [t for t in targets if not t.supports_clear]

    # 1) Without prior scan: all clearable modules checked, unsupported excluded, powertrain warned.
    dlg_no_scan = MultiModuleClearConfirmDialog(
        clearable,
        scan_summaries={},
        unsupported_targets=unsupported,
    )
    try:
        assert [t.target_id for t in dlg_no_scan.selected_targets()] == [
            "acme.ecm",
            "acme.bcm",
            "acme.ipdm",
            "acme.abs",
        ]
        assert dlg_no_scan.confirm_btn.isEnabled()
        assert dlg_no_scan.confirm_btn.text() == "Clear Selected (4)"
        assert dlg_no_scan.powertrain_warning_label.isHidden() is False
        assert "ECM (Engine Control)" in dlg_no_scan.powertrain_warning_label.text()
        assert dlg_no_scan.excluded_label.isHidden() is False
        assert "Instrument Cluster (Read-Only)" in dlg_no_scan.excluded_label.text()
        assert dlg_no_scan.select_with_dtcs_btn.isHidden() is True
        ids = _collect_ui_ids(dlg_no_scan)
        assert {
            "dialog.dtc_clear_all",
            "dialog.dtc_clear_all.targets",
            "dialog.dtc_clear_all.select_all_btn",
            "dialog.dtc_clear_all.select_none_btn",
            "dialog.dtc_clear_all.powertrain_warning",
            "dialog.dtc_clear_all.cancel_btn",
            "dialog.dtc_clear_all.confirm_btn",
        } <= ids

        # Unchecking ECM hides the powertrain warning immediately.
        ecm_item = dlg_no_scan.targets_table.item(0, 0)
        assert ecm_item is not None
        ecm_item.setCheckState(Qt.CheckState.Unchecked)
        assert dlg_no_scan.powertrain_warning_label.isHidden() is True
        assert dlg_no_scan.confirm_btn.text() == "Clear Selected (3)"

        # Select None disables Confirm; Select All restores all 4 and warning.
        dlg_no_scan.select_none_btn.click()
        assert dlg_no_scan.selected_targets() == []
        assert not dlg_no_scan.confirm_btn.isEnabled()
        dlg_no_scan.select_all_btn.click()
        assert len(dlg_no_scan.selected_targets()) == 4
        assert dlg_no_scan.powertrain_warning_label.isHidden() is False
    finally:
        dlg_no_scan.close()
        dlg_no_scan.deleteLater()

    # 2) With prior scan results: defaults ONLY to modules with active/pending DTCs.
    summaries = {
        "acme.ecm": TargetScanSummary(
            "acme.ecm",
            responded=True,
            entries=(DtcEntry(code="P0300", raw_code=0x0300, status="confirmed"),),
        ),
        "acme.bcm": TargetScanSummary(
            "acme.bcm",
            responded=True,
            entries=(DtcEntry(code="B2604", raw_code=0xA604, status="pending"),),
        ),
        "acme.ipdm": TargetScanSummary(
            "acme.ipdm",
            responded=True,
            entries=(DtcEntry(code="P0420", raw_code=0x0420, status="permanent"),),
        ),
        "acme.abs": TargetScanSummary("acme.abs", responded=False),
    }
    dlg_scanned = MultiModuleClearConfirmDialog(clearable, scan_summaries=summaries)
    try:
        assert [t.target_id for t in dlg_scanned.selected_targets()] == ["acme.ecm", "acme.bcm"]
        assert dlg_scanned.select_with_dtcs_btn.isHidden() is False
        assert dlg_scanned.no_dtcs_hint_label.isHidden() is True

        # Double-clicking a non-checkbox cell toggles the row's checkbox; "With DTCs" restores.
        dlg_scanned._on_cell_double_clicked(3, 1)
        assert [t.target_id for t in dlg_scanned.selected_targets()] == [
            "acme.ecm",
            "acme.bcm",
            "acme.abs",
        ]
        dlg_scanned.select_with_dtcs_btn.click()
        assert [t.target_id for t in dlg_scanned.selected_targets()] == ["acme.ecm", "acme.bcm"]
    finally:
        dlg_scanned.close()
        dlg_scanned.deleteLater()

    # 3) With prior scan that found 0 clearable DTCs: defaults to none checked + hint shown.
    empty_summaries = {
        t.target_id: TargetScanSummary(t.target_id, responded=True) for t in clearable
    }
    dlg_empty = MultiModuleClearConfirmDialog(clearable, scan_summaries=empty_summaries)
    try:
        assert dlg_empty.selected_targets() == []
        assert not dlg_empty.confirm_btn.isEnabled()
        assert dlg_empty.no_dtcs_hint_label.isHidden() is False
        assert dlg_empty.powertrain_warning_label.isHidden() is True
    finally:
        dlg_empty.close()
        dlg_empty.deleteLater()


def test_all_compatible_modules_clear_btn_disabled_when_none_support_clear() -> None:
    ensure_qt_app()
    ro_targets = (
        DiagnosticTargetSpec(
            target_id="acme.ro1",
            name="Read-Only Module 1",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x741, "rx_id": 0x761, "target_key": "acme.ro1"},
            supports_clear=False,
        ),
        DiagnosticTargetSpec(
            target_id="acme.ro2",
            name="Read-Only Module 2",
            protocol_id="uds",
            transport_hint="can",
            protocol_options={"tx_id": 0x742, "rx_id": 0x762, "target_key": "acme.ro2"},
            supports_clear=False,
        ),
    )
    dlg, _prov = _build_dialog(
        targets=ro_targets,
        read_handler=lambda _k: [],
        clear_handler=lambda _k, _c: True,
    )
    try:
        assert dlg.is_scan_all_selected()
        assert dlg.read_btn.isEnabled()
        assert not dlg.clear_btn.isEnabled()
        assert "support clearing" in dlg.clear_btn.toolTip().lower()
        assert dlg.session_combo.currentText() == "All Compatible Modules (2 modules)"
        ids = _collect_ui_ids(dlg)
        assert {
            "dialog.dtc.clear_summary",
            "dialog.dtc.clear_summary_table",
            "dialog.dtc.clear_summary_hide_btn",
        } <= ids
    finally:
        dlg.close()
        dlg.deleteLater()


def test_multi_module_clear_success_reuses_shared_can_connection_and_updates_table() -> None:
    ensure_qt_app()
    dtcs_by_target: dict[str, list[DtcEntry]] = {
        "acme.ecm": [
            DtcEntry(code="P0300", raw_code=0x0300, status="confirmed"),
            DtcEntry(code="P0420", raw_code=0x0420, status="permanent"),
        ],
        "acme.bcm": [DtcEntry(code="B2604", raw_code=0xA604, status="pending")],
        "acme.ipdm": [],
        "acme.abs": [DtcEntry(code="C1109", raw_code=0x5109, status="confirmed")],
        "acme.cluster": [],
    }
    cleared_order: list[str] = []

    def _clear(key: str, _conn: TransportConnection) -> bool:
        cleared_order.append(key)
        return True

    dlg, prov = _build_dialog(
        targets=_sample_targets(),
        read_handler=lambda k: dtcs_by_target.get(k, []),
        clear_handler=_clear,
    )
    try:
        assert dlg.is_scan_all_selected()
        assert dlg.clear_btn.isEnabled()

        # Scan all first so scan summaries populate.
        found = dlg.read_dtcs()
        assert len(found) == 4
        assert dlg.dtc_table.rowCount() == 4
        prov.opened_configs.clear()
        prov.opened_conns.clear()

        # Confirm dialog defaults to modules with clearable DTCs (ECM, BCM, ABS); uncheck ABS.
        captured_defaults: list[list[str]] = []

        def _fake_exec(confirm_dlg: MultiModuleClearConfirmDialog) -> int:
            captured_defaults.append([t.target_id for t in confirm_dlg.selected_targets()])
            abs_item = confirm_dlg.targets_table.item(3, 0)
            assert abs_item is not None
            abs_item.setCheckState(Qt.CheckState.Unchecked)
            return int(QDialog.DialogCode.Accepted)

        with (
            mock.patch.object(MultiModuleClearConfirmDialog, "exec", _fake_exec),
            mock.patch.object(dashboard_analytics, "track") as track_mock,
        ):
            dlg.clear_btn.click()
            _wait_worker_idle(dlg)

        assert captured_defaults == [["acme.ecm", "acme.bcm", "acme.abs"]]
        assert cleared_order == ["acme.ecm", "acme.bcm"]
        # Shared raw CAN connection opened ONCE and closed ONCE.
        assert len(prov.opened_configs) == 1
        assert len(prov.opened_conns) == 1
        assert prov.opened_conns[0].close_count == 1
        assert not prov.opened_conns[0].is_open

        report = dlg.last_clear_report
        assert report is not None
        assert report.succeeded_fully
        assert [o.target_id for o in report.cleared] == ["acme.ecm", "acme.bcm"]
        assert report.failed == ()
        assert [(o.target_id, o.detail) for o in report.skipped] == [
            ("acme.ipdm", "Not selected."),
            ("acme.abs", "Not selected."),
            ("acme.cluster", "Clearing DTCs not supported by module."),
        ]

        # ECM confirmed & BCM pending removed; ECM permanent & unselected ABS preserved.
        remaining_codes = [entry.code for _mod, entry in dlg._entries]
        assert remaining_codes == ["P0420", "C1109"]
        assert dlg.clear_summary_box.isHidden() is False
        assert dlg.ff_box.isHidden() is True
        assert dlg.clear_summary_table.rowCount() == 5
        assert "Cleared DTCs on 2/2 selected module(s)" in dlg.status_label.text()
        track_mock.assert_called_once_with(
            "dtc_cleared",
            {
                "scope": "all",
                "outcome": "ok",
                "cleared_count": 2,
                "failed_count": 0,
                "skipped_count": 3,
            },
        )

        # Re-opening confirm dialog now pre-checks ONLY ABS (ECM & BCM cleared).
        recheck_dlg = dlg._build_clear_all_dialog(
            [t for t in _sample_targets() if t.supports_clear],
            [t for t in _sample_targets() if not t.supports_clear],
        )
        try:
            assert [t.target_id for t in recheck_dlg.selected_targets()] == ["acme.abs"]
        finally:
            recheck_dlg.close()
            recheck_dlg.deleteLater()

        # Hide button dismisses summary panel cleanly and restores Freeze Frame panel.
        dlg.clear_summary_dismiss_btn.click()
        assert dlg.clear_summary_box.isHidden() is True
        assert dlg.ff_box.isHidden() is False
    finally:
        dlg.close()
        dlg.deleteLater()


def test_multi_module_clear_partial_failure_does_not_abort_remaining_modules() -> None:
    ensure_qt_app()
    dtcs_by_target: dict[str, list[DtcEntry]] = {
        "acme.ecm": [DtcEntry(code="P0300", raw_code=0x0300, status="confirmed")],
        "acme.bcm": [DtcEntry(code="B2604", raw_code=0xA604, status="confirmed")],
        "acme.ipdm": [DtcEntry(code="U1000", raw_code=0xD000, status="confirmed")],
        "acme.abs": [DtcEntry(code="C1109", raw_code=0x5109, status="confirmed")],
    }
    attempted: list[str] = []

    def _clear(key: str, _conn: TransportConnection) -> bool:
        attempted.append(key)
        if key == "acme.bcm":
            raise NegativeResponseError(0x14, 0x12)
        if key == "acme.ipdm":
            raise IsoTpTimeoutError("timeout waiting for 0x54")
        return key != "acme.abs"

    dlg, prov = _build_dialog(
        targets=_sample_targets()[:4],
        read_handler=lambda k: dtcs_by_target.get(k, []),
        clear_handler=_clear,
    )
    try:
        dlg.read_dtcs()
        prov.opened_configs.clear()

        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Accepted),
        ):
            ok = dlg.clear_dtcs()

        assert ok is False
        assert attempted == ["acme.ecm", "acme.bcm", "acme.ipdm", "acme.abs"]
        assert len(prov.opened_configs) == 1
        report = dlg.last_clear_report
        assert report is not None
        assert [o.target_id for o in report.cleared] == ["acme.ecm"]
        assert [o.target_id for o in report.failed] == ["acme.bcm", "acme.ipdm", "acme.abs"]

        # Summary table orders FAILED rows before CLEARED rows with error details and tooltips.
        assert dlg.clear_summary_box.isHidden() is False
        row0_res = dlg.clear_summary_table.item(0, 1)
        row0_det = dlg.clear_summary_table.item(0, 2)
        row3_res = dlg.clear_summary_table.item(3, 1)
        assert row0_res is not None
        assert row0_det is not None
        assert row3_res is not None
        assert row0_res.text() == "FAILED"
        assert "not supported" in row0_det.text().lower()
        assert "0x12" in row0_det.toolTip()
        assert row3_res.text() == "CLEARED"

        # ECM row removed; failed BCM, IPDM, ABS DTCs remain in dtc_table.
        assert [e.code for _m, e in dlg._entries] == ["B2604", "U1000", "C1109"]
        assert "Cleared 1/4 selected module(s)" in dlg.status_label.text()
        assert "3 failed" in dlg.status_label.text()
        assert "0x12" in dlg.status_label.toolTip()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_multi_module_clear_shared_bus_drop_preserves_prior_cleared_outcomes() -> None:
    ensure_qt_app()
    targets = _sample_targets()[:3]

    def _clear(key: str, conn: TransportConnection) -> bool:
        if key == "acme.bcm":
            conn.close()
            raise TransportError("USB adapter disconnected")
        return True

    dlg, _prov = _build_dialog(
        targets=targets,
        read_handler=lambda _k: [],
        clear_handler=_clear,
    )
    try:
        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Accepted),
        ):
            ok = dlg.clear_dtcs()

        assert ok is False
        report = dlg.last_clear_report
        assert report is not None
        assert [(o.target_id, o.status) for o in report.outcomes] == [
            ("acme.ecm", "cleared"),
            ("acme.bcm", "failed"),
            ("acme.ipdm", "failed"),
        ]
        assert "lost" in report.outcomes[2].detail.lower()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_multi_module_clear_cancellation_stops_remaining_modules_and_closes_bus() -> None:
    ensure_qt_app()
    started_first = threading.Event()
    release_first = threading.Event()
    attempted: list[str] = []

    def _clear(key: str, _conn: TransportConnection) -> bool:
        attempted.append(key)
        if key == "acme.ecm":
            started_first.set()
            release_first.wait(timeout=3.0)
        return True

    dlg, prov = _build_dialog(
        targets=_sample_targets()[:3],
        read_handler=lambda _k: [],
        clear_handler=_clear,
    )
    try:
        with (
            mock.patch.object(
                MultiModuleClearConfirmDialog,
                "exec",
                return_value=int(QDialog.DialogCode.Accepted),
            ),
            mock.patch.object(dashboard_analytics, "track") as track_mock,
        ):
            dlg.clear_btn.click()
            assert started_first.wait(timeout=2.0)
            assert dlg._worker_busy
            assert dlg.clear_btn.text() == "Cancel Clear"
            assert dlg.clear_btn.isEnabled()
            assert not dlg.read_btn.isEnabled()

            # Click Cancel Clear while ECM is in flight.
            dlg.clear_btn.click()
            assert not dlg.clear_btn.isEnabled()
            assert "Cancelling clear" in dlg.status_label.text()

            release_first.set()
            _wait_worker_idle(dlg)

        assert attempted == ["acme.ecm"]
        assert dlg.clear_btn.text() == "Clear DTCs..."
        assert dlg.clear_btn.isEnabled()
        assert len(prov.opened_conns) == 1
        assert prov.opened_conns[0].close_count == 1

        report = dlg.last_clear_report
        assert report is not None
        assert report.cancelled is True
        assert [o.target_id for o in report.cleared] == ["acme.ecm"]
        assert [(o.target_id, o.cancelled, o.detail) for o in report.skipped] == [
            ("acme.bcm", True, "Cancelled before clearing."),
            ("acme.ipdm", True, "Cancelled before clearing."),
        ]
        assert "Clear cancelled" in dlg.status_label.text()
        track_mock.assert_called_once_with(
            "dtc_cleared",
            {
                "scope": "all",
                "outcome": "cancelled",
                "cleared_count": 1,
                "failed_count": 0,
                "skipped_count": 2,
            },
        )
    finally:
        release_first.set()
        dlg.close()
        dlg.deleteLater()


def test_multi_module_clear_j2534_iso15765_and_multibus_error_isolation() -> None:
    ensure_qt_app()
    targets = _sample_targets()[:2]

    # 1) J2534 ISO15765 must NOT share one connection and must pass per-target TX/RX IDs.
    iso_prov = _TrackingTransportProvider(
        capabilities=TransportCapabilities(can_frames=True, isotp_native=True)
    )
    dlg_iso, _ = _build_dialog(
        targets=targets,
        read_handler=lambda _k: [],
        clear_handler=lambda _k, _c: True,
        transport_provider=iso_prov,
        default_provider="j2534",
        default_interface="iso15765",
    )
    try:
        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Accepted),
        ):
            assert dlg_iso.clear_dtcs() is True
        assert len(iso_prov.opened_configs) == 2
        assert iso_prov.opened_configs[0].options.get("isotp_tx_id") == 0x7E0
        assert iso_prov.opened_configs[0].options.get("isotp_rx_id") == 0x7E8
        assert iso_prov.opened_configs[1].options.get("isotp_tx_id") == 0x745
        assert iso_prov.opened_configs[1].options.get("isotp_rx_id") == 0x765
    finally:
        dlg_iso.close()
        dlg_iso.deleteLater()

    # 2) Multi-bus (CAN + K-Line): K-Line open failure does not prevent CAN target from clearing.
    multibus_targets = (
        targets[0],
        DiagnosticTargetSpec(
            target_id="acme.tcm_kline",
            name="TCM (K-Line)",
            protocol_id="kline_diag",
            transport_hint="kline",
            protocol_options={"target_addr": 0x18, "target_key": "acme.tcm_kline"},
            supports_clear=True,
            order=60,
        ),
    )

    def _dual_open(cfg: TransportConfig) -> _FakeConn:
        if cfg.protocol in {"iso14230", "iso9141", "kline"}:
            raise J2534Error("PassThruConnect", J2534_ERR_NOT_SUPPORTED)
        return _FakeConn(cfg)

    dual_prov = _TrackingTransportProvider(
        capabilities=TransportCapabilities(can_frames=True, isotp_native=True, kline_bytes=True),
        on_open=_dual_open,
    )
    dlg_dual, _ = _build_dialog(
        targets=multibus_targets,
        read_handler=lambda _k: [],
        clear_handler=lambda _k, _c: True,
        transport_provider=dual_prov,
        default_provider="j2534",
        default_interface="can",
    )
    try:
        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Accepted),
        ):
            assert dlg_dual.clear_dtcs() is False
        report = dlg_dual.last_clear_report
        assert report is not None
        assert [(o.target_id, o.status) for o in report.outcomes] == [
            ("acme.ecm", "cleared"),
            ("acme.tcm_kline", "failed"),
        ]
    finally:
        dlg_dual.close()
        dlg_dual.deleteLater()


def test_multi_module_clear_cancel_confirm_and_live_bus_conflict() -> None:
    ensure_qt_app()
    cleared: list[str] = []
    disconnected = [False]

    dlg, prov = _build_dialog(
        targets=_sample_targets()[:2],
        read_handler=lambda _k: [],
        clear_handler=lambda k, _c: cleared.append(k) or True,
        live_bus_conflict_provider=lambda: "" if disconnected[0] else "live telemetry active",
        on_disconnect_live_bus=lambda: disconnected.__setitem__(0, True),
        confirm_fn=lambda _t, _m: False,
    )
    try:
        # 1) Rejecting confirmation dialog opens no connections and never checks live bus.
        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Rejected),
        ):
            assert dlg.clear_dtcs() is False
        assert cleared == []
        assert prov.opened_configs == []
        assert "cancelled by operator" in dlg.status_label.text().lower()

        # 2) Accepting confirmation dialog but declining live-bus disconnect aborts safely.
        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Accepted),
        ):
            assert dlg.clear_dtcs() is False
        assert cleared == []
        assert prov.opened_configs == []
        assert "live telemetry stream" in dlg.status_label.text().lower()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_async_scan_all_feeds_clear_defaults_and_deferred_close_during_clear() -> None:
    app = ensure_qt_app()
    started = threading.Event()
    release = threading.Event()
    dtcs_by_target: dict[str, list[DtcEntry]] = {
        "acme.ecm": [],
        "acme.bcm": [DtcEntry(code="B2604", raw_code=0xA604, status="active")],
        "acme.ipdm": [],
    }
    attempted: list[str] = []

    def _clear(key: str, _conn: TransportConnection) -> bool:
        attempted.append(key)
        started.set()
        release.wait(timeout=3.0)
        return True

    dlg, prov = _build_dialog(
        targets=_sample_targets()[:3],
        read_handler=lambda k: dtcs_by_target.get(k, []),
        clear_handler=_clear,
    )
    try:
        # 1) Async Read DTCs (Scan All) populates scan summaries for Confirm Clear defaults.
        with mock.patch.object(dashboard_analytics, "track") as scan_track:
            dlg.read_btn.click()
            _wait_worker_idle(dlg)
        scan_track.assert_called_once_with(
            "dtc_scan_completed",
            {"scope": "all", "dtcs_found_count": 1, "outcome": "ok"},
        )

        captured_checked: list[list[str]] = []

        def _accept_defaults(confirm_dlg: MultiModuleClearConfirmDialog) -> int:
            captured_checked.append([t.target_id for t in confirm_dlg.selected_targets()])
            return int(QDialog.DialogCode.Accepted)

        # 2) Deferred close while async Clear All is running cancels and closes cleanly.
        prov.opened_conns.clear()
        with mock.patch.object(MultiModuleClearConfirmDialog, "exec", _accept_defaults):
            dlg.clear_btn.click()
            assert started.wait(timeout=2.0)
            assert dlg._worker_busy
            dlg.reject()
            assert dlg._close_after_worker is True
            assert not bool(getattr(dlg, "_closed", False))
            assert not dlg.clear_btn.isEnabled()
            release.set()
            deadline = time.monotonic() + 3.0
            while not bool(getattr(dlg, "_closed", False)) and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)

        assert captured_checked == [["acme.bcm"]]
        assert attempted == ["acme.bcm"]
        assert bool(getattr(dlg, "_closed", False)) is True
        assert not dlg._worker_busy
        assert len(prov.opened_conns) == 1
        assert prov.opened_conns[0].close_count == 1
    finally:
        release.set()
        dlg.deleteLater()


def test_sync_connection_settings_resets_dtc_table_and_cached_scan_state() -> None:
    ensure_qt_app()
    kline_target = DiagnosticTargetSpec(
        target_id="acme.tcm_kline",
        name="TCM (K-Line)",
        protocol_id="kline_diag",
        transport_hint="kline",
        protocol_options={"target_addr": 0x18, "target_key": "acme.tcm_kline"},
        supports_clear=True,
        order=60,
    )
    dtcs_by_target = {
        "acme.ecm": [DtcEntry(code="P0300", raw_code=0x0300, status="confirmed")],
        "acme.bcm": [DtcEntry(code="B2604", raw_code=0xA604, status="pending")],
    }
    dlg, _prov = _build_dialog(
        targets=(*_sample_targets()[:2], kline_target),
        read_handler=lambda k: dtcs_by_target.get(k, []),
        clear_handler=lambda _k, _c: True,
    )
    try:
        assert dlg.is_scan_all_selected()
        assert len(dlg.read_dtcs()) == 2
        assert dlg.dtc_table.rowCount() == 2
        assert len(dlg._table_rows) == 2
        assert len(dlg._table_row_target_ids) == 2
        assert dlg._scan_summaries

        # 1) Updating connection settings while staying in All Compatible Modules clears cached UI.
        dlg.sync_connection_settings(
            provider_id="gs_usb",
            interface="can",
            channel="ch1",
            bitrate=500_000,
        )
        assert dlg.is_scan_all_selected()
        assert dlg.dtc_table.rowCount() == 0
        assert dlg._entries == []
        assert dlg._table_rows == []
        assert dlg._table_row_target_ids == []
        assert dlg._scan_summaries == {}
        assert dlg.last_clear_report is None
        assert dlg.clear_summary_box.isHidden() is True
        assert dlg.ff_box.isHidden() is False

        # 2) Re-scan + show clear summary, then switch to K-Line so All Compatible Modules hides.
        assert len(dlg.read_dtcs()) == 2
        with mock.patch.object(
            MultiModuleClearConfirmDialog,
            "exec",
            return_value=int(QDialog.DialogCode.Accepted),
        ):
            assert dlg.clear_dtcs() is True
        assert dlg.clear_summary_box.isHidden() is False
        assert dlg.ff_box.isHidden() is True

        dlg._transport_registry = cast(
            "Any",
            _TrackingTransportRegistry(
                _TrackingTransportProvider(capabilities=TransportCapabilities(kline_bytes=True))
            ),
        )
        dlg.sync_connection_settings(
            provider_id="ftdi_kline",
            interface="kline",
            channel="COM4",
            bitrate=10_400,
        )
        assert not dlg.is_scan_all_selected()
        assert dlg.dtc_table.rowCount() == 0
        assert dlg._entries == []
        assert dlg._table_rows == []
        assert dlg._table_row_target_ids == []
        assert dlg._scan_summaries == {}
        assert dlg.last_clear_report is None
        assert dlg.clear_summary_box.isHidden() is True
        assert dlg.ff_box.isHidden() is False
    finally:
        dlg.close()
        dlg.deleteLater()


def test_clear_all_worker_and_sync_handle_unexpected_exceptions_cleanly() -> None:
    ensure_qt_app()
    dlg, _prov = _build_dialog(
        targets=_sample_targets()[:2],
        read_handler=lambda _k: [],
        clear_handler=lambda _k, _c: True,
    )
    try:
        assert dlg.is_scan_all_selected()
        with (
            mock.patch.object(
                MultiModuleClearConfirmDialog,
                "exec",
                return_value=int(QDialog.DialogCode.Accepted),
            ),
            mock.patch(
                "nulz.qt_ui.dialogs._dtc_dialog_ops.run_clear_all_targets",
                side_effect=RuntimeError("unexpected clear boom"),
            ),
            mock.patch.object(dashboard_analytics, "track") as track_mock,
        ):
            dlg.clear_btn.click()
            _wait_worker_idle(dlg)

        assert not dlg._worker_busy
        assert dlg.clear_btn.isEnabled()
        assert dlg.read_btn.isEnabled()
        assert dlg.clear_btn.text() == "Clear DTCs..."
        assert "unexpected clear boom" in dlg.status_label.toolTip()
        assert "clear dtcs" in dlg.status_label.text().lower()
        track_mock.assert_called_once_with(
            "dtc_cleared",
            {
                "scope": "all",
                "outcome": "failed",
                "error_kind": "unexpected_error",
                "cleared_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
            },
        )

        # Synchronous path also reports error cleanly instead of raising unhandled.
        with (
            mock.patch.object(
                MultiModuleClearConfirmDialog,
                "exec",
                return_value=int(QDialog.DialogCode.Accepted),
            ),
            mock.patch(
                "nulz.qt_ui.dialogs._dtc_dialog_ops.run_clear_all_targets",
                side_effect=RuntimeError("sync clear boom"),
            ),
        ):
            assert dlg.clear_dtcs() is False
        assert not dlg._worker_busy
        assert "sync clear boom" in dlg.status_label.toolTip()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_dtc_scan_all_zero_response_cancelled_and_single_scope_analytics() -> None:
    """Verify scan-all 0-response/cancelled classification, single-DTC scope, and error_kind."""
    ensure_qt_app()
    targets = _sample_targets()[:2]

    # 1) Scan All where 0 modules respond must NOT emit outcome="ok".
    dlg_nr, _ = _build_dialog(
        targets=targets,
        read_handler=lambda _k: (_ for _ in ()).throw(TimeoutError("no response")),
        clear_handler=lambda _k, _c: True,
    )
    try:
        assert dlg_nr.is_scan_all_selected()
        with mock.patch.object(dashboard_analytics, "track") as track_mock:
            dlg_nr.read_btn.click()
            _wait_worker_idle(dlg_nr)
        track_mock.assert_called_once_with(
            "dtc_scan_completed",
            {
                "scope": "all",
                "dtcs_found_count": 0,
                "outcome": "failed",
                "error_kind": "timeout",
            },
        )
    finally:
        dlg_nr.close()
        dlg_nr.deleteLater()

    # 2) Scan All cancelled emits outcome="cancelled" (without error_kind, not "ok").
    dlg_cancel, _ = _build_dialog(
        targets=targets,
        read_handler=lambda _k: [],
        clear_handler=lambda _k, _c: True,
    )
    try:
        from nulz.qt_ui.dialogs._dtc_dialog_ui import _ScanAllPayload

        cancelled_payload = _ScanAllPayload(
            rows=[],
            row_target_ids=[],
            summaries={},
            status="Scan cancelled (0/2 module(s) checked).",
            responded_count=0,
            cancelled=True,
            error_kind="",
        )
        with (
            mock.patch(
                "nulz.qt_ui.dialogs._dtc_dialog_ops.run_scan_all_targets_detailed",
                return_value=cancelled_payload,
            ),
            mock.patch.object(dashboard_analytics, "track") as track_mock,
        ):
            dlg_cancel.read_btn.click()
            _wait_worker_idle(dlg_cancel)
        track_mock.assert_called_once_with(
            "dtc_scan_completed",
            {"scope": "all", "dtcs_found_count": 0, "outcome": "cancelled"},
        )
    finally:
        dlg_cancel.close()
        dlg_cancel.deleteLater()

    # 3) Single-target DTC clear (ok + failed) emits scope="single" and error_kind on failure.
    clear_should_fail = {"flag": False}

    def _clear_toggle(_k: str, _c: TransportConnection) -> bool:
        if clear_should_fail["flag"]:
            raise NegativeResponseError(0x14, 0x22)
        return True

    dlg_single, _ = _build_dialog(
        targets=targets,
        read_handler=lambda _k: (_ for _ in ()).throw(NegativeResponseError(0x19, 0x33)),
        clear_handler=_clear_toggle,
    )
    try:
        # Select first concrete target (index 1, after All Compatible Modules).
        dlg_single.session_combo.setCurrentIndex(1)
        assert not dlg_single.is_scan_all_selected()

        with mock.patch.object(dashboard_analytics, "track") as track_mock:
            dlg_single.read_btn.click()
            _wait_worker_idle(dlg_single)
        track_mock.assert_called_once_with(
            "dtc_scan_completed",
            {
                "scope": "single",
                "dtcs_found_count": 0,
                "outcome": "failed",
                "error_kind": "security_denied",
            },
        )

        with (
            mock.patch.object(dlg_single, "_confirm_clear_prompt", return_value=True),
            mock.patch.object(dashboard_analytics, "track") as track_mock,
        ):
            dlg_single.clear_btn.click()
            _wait_worker_idle(dlg_single)
        track_mock.assert_called_once_with("dtc_cleared", {"scope": "single", "outcome": "ok"})

        clear_should_fail["flag"] = True
        with (
            mock.patch.object(dlg_single, "_confirm_clear_prompt", return_value=True),
            mock.patch.object(dashboard_analytics, "track") as track_mock,
        ):
            dlg_single.clear_btn.click()
            _wait_worker_idle(dlg_single)
        track_mock.assert_called_once_with(
            "dtc_cleared",
            {"scope": "single", "outcome": "failed", "error_kind": "conditions_not_met"},
        )
    finally:
        dlg_single.close()
        dlg_single.deleteLater()

    # 4) Multi-module clear partial/failed aggregates error_kind (single kind and mixed).
    mixed_report = ClearAllReport(
        outcomes=(
            ModuleClearOutcome("ecm", "ECM", "failed", error_kind="timeout"),
            ModuleClearOutcome("tcm", "TCM", "failed", error_kind="conditions_not_met"),
        )
    )
    assert clear_all_analytics_props(mixed_report)["error_kind"] == "mixed"
    single_kind_report = ClearAllReport(
        outcomes=(
            ModuleClearOutcome("ecm", "ECM", "cleared"),
            ModuleClearOutcome("tcm", "TCM", "failed", error_kind="timeout"),
        )
    )
    props_partial = clear_all_analytics_props(single_kind_report)
    assert props_partial["outcome"] == "partial"
    assert props_partial["error_kind"] == "timeout"
