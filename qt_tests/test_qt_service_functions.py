"""Offscreen Qt UI tests for ServiceFunctionsDialog, target DTCs, and BitwiseSwitch search."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    DiagnosticsExtensionProvider,
    DiagnosticsRegistry,
    DiagnosticTargetSpec,
    DtcEntry,
    ServiceActionParamSpec,
    ServiceActionPrecondition,
    ServiceActionProvider,
    ServiceActionRegistry,
    ServiceActionResult,
    ServiceActionSpec,
)
from PySide6.QtWidgets import QApplication

from nulz.controller import DashboardController
from nulz.protocols.base import (
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolRegistry,
    ProtocolSample,
    ProtocolSession,
)
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.service_functions_dialog import ServiceFunctionsDialog
from nulz.qt_ui.rom.card_params import RomParamsWidgetCard
from nulz.qt_ui.rom.tree_dock import RomCalibrationTreeDock
from nulz.rom.engine import RomSession
from nulz.rom.models import BitDef, RomDefinition, RomIdDef, TableDef
from nulz.transport.base import TransportConfig, TransportConnection
from nulz.workspace import WidgetSpec

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def _pump_until(pred: Any, *, timeout_s: float = 2.0) -> None:
    app = _ensure_app()
    deadline = time.monotonic() + timeout_s
    while not pred() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()


class _FakeConn(TransportConnection):
    def __init__(self) -> None:
        super().__init__(
            TransportConfig(
                provider_id="mock",
                interface="virtual",
                channel="vcan0",
                bitrate=500_000,
                listen_only=False,
            )
        )
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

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

    def recv_frame(self, timeout_s: float = 0.05) -> None:
        del timeout_s


class _FakeSession(ProtocolSession):
    protocol_id = "mock.diag"

    def __init__(self, conn: TransportConnection, dtcs: Sequence[DtcEntry] = ()) -> None:
        super().__init__(conn)
        self._open = True
        self._dtcs = list(dtcs)

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(timestamp=0.0, protocol_id=self.protocol_id, values={})

    def read_dtcs(self, *, timeout_s: float = 1.0) -> list[DtcEntry]:
        del timeout_s
        return list(self._dtcs)


class _FakeProtoProvider(ProtocolProvider):
    protocol_id = "mock.diag"
    display_name = "Mock Diag"
    capabilities = ProtocolCapabilities(read_dtc=True, active_tests=True, work_support=True)

    def __init__(self, dtcs: Sequence[DtcEntry] = ()) -> None:
        self._dtcs = list(dtcs)

    def create_session(self, connection: TransportConnection, **options: Any) -> ProtocolSession:
        del options
        return _FakeSession(connection, self._dtcs)


class _FakeDiagExt(DiagnosticsExtensionProvider):
    provider_id = "acme.diag"
    display_name = "Acme Diagnostics"

    def diagnostic_targets(self) -> Sequence[DiagnosticTargetSpec]:
        return (
            DiagnosticTargetSpec(
                target_id="acme.ecm",
                name="Acme ECM",
                protocol_id="mock.diag",
            ),
            DiagnosticTargetSpec(
                target_id="acme.tcm",
                name="Acme TCM",
                protocol_id="mock.diag",
            ),
        )

    def dtc_descriptions_for_target(self, target_id: str) -> Mapping[str, str]:
        return {
            "acme.ecm": {"P1815": "ECM Manual Mode Switch Circuit"},
            "acme.tcm": {"P1815": "TCM Manual Mode Switch Open"},
        }.get(target_id.lower(), {})


class _FakeServiceProvider(ServiceActionProvider):
    provider_id = "acme.services"
    display_name = "Acme Services"

    def __init__(self) -> None:
        self.started: list[tuple[str, dict[str, Any]]] = []
        self.updated: list[tuple[str, dict[str, Any]]] = []
        self.stopped: list[str] = []

    def actions(self) -> Sequence[ServiceActionSpec]:
        return (
            ServiceActionSpec(
                action_id="acme.fan_override",
                name="Cooling Fan Override",
                category="active_test",
                target_id="acme.ecm",
                parameters=(
                    ServiceActionParamSpec(
                        name="duty",
                        label="Duty",
                        kind="int",
                        default=65,
                        min_value=0,
                        max_value=100,
                        unit="%",
                    ),
                ),
                preconditions=(
                    ServiceActionPrecondition(
                        precondition_id="manual_hood",
                        label="Keep hands clear of fan",
                    ),
                ),
                safety_warning="Fan will spin at commanded duty.",
                supports_update=True,
                requires_confirmation=True,
            ),
        )

    def start_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        confirmed: bool = False,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, confirmed, timeout_s
        self.started.append((action_id, dict(params)))
        return ServiceActionResult(
            action_id=action_id,
            status="running",
            message="fan active",
            values=dict(params),
            completed=False,
        )

    def update_action(
        self,
        session: ProtocolSession,
        action_id: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, timeout_s
        self.updated.append((action_id, dict(params)))
        return ServiceActionResult(
            action_id=action_id,
            status="running",
            message="fan updated",
            values=dict(params),
            completed=False,
        )

    def stop_action(
        self,
        session: ProtocolSession,
        action_id: str,
        *,
        timeout_s: float | None = None,
    ) -> ServiceActionResult:
        del session, timeout_s
        self.stopped.append(action_id)
        return ServiceActionResult(
            action_id=action_id,
            status="stopped",
            message="control returned",
            completed=True,
        )


def test_qt_service_functions_dialog_lifecycle_and_close_cleanup() -> None:
    _ensure_app()
    ctrl = DashboardController()
    svc_prov = _FakeServiceProvider()
    svc_reg = ServiceActionRegistry([svc_prov])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())
    active_flags: list[bool] = []

    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _tgt: _FakeConn(),
        confirm_fn=lambda _title, _msg: True,
        on_active_changed=active_flags.append,
    )
    assert dlg.action_list.count() == 1

    dlg.on_start_action()
    _pump_until(lambda: not dlg._busy and dlg.runner.has_active_actions())
    assert svc_prov.started == [("acme.fan_override", {"duty": 65})]
    assert active_flags[-1] is True
    assert dlg.update_btn.isEnabled() is True
    assert dlg.stop_btn.isEnabled() is True

    dlg.on_update_action()
    _pump_until(lambda: not dlg._busy and len(svc_prov.updated) == 1)
    assert svc_prov.updated == [("acme.fan_override", {"duty": 65})]

    # Closing dialog while active must return control to ECU automatically.
    dlg.close()
    _pump_until(lambda: not dlg.runner.has_active_actions() and not dlg._busy)
    assert svc_prov.stopped == ["acme.fan_override"]
    assert active_flags[-1] is False
    dlg.deleteLater()


def test_qt_dtc_manager_target_scoped_descriptions() -> None:
    _ensure_app()
    ctrl = DashboardController()
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(
        _FakeProtoProvider([DtcEntry(code="P1815", raw_code=0x1815, status="confirmed")])
    )
    dlg = DtcManagerDialog(
        ctrl,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _tgt: _FakeConn(),
    )
    # Select TCM target and read DTCs -> must display TCM-specific P1815 description.
    tcm_idx = -1
    for i in range(dlg.session_combo.count()):
        data = dlg.session_combo.itemData(i)
        if isinstance(data, DiagnosticTargetSpec) and data.target_id == "acme.tcm":
            tcm_idx = i
            break
    assert tcm_idx >= 0
    dlg.session_combo.setCurrentIndex(tcm_idx)
    dlg.read_btn.click()
    _pump_until(lambda: not dlg._worker_busy and dlg.dtc_table.rowCount() == 1)
    desc_item = dlg.dtc_table.item(0, 3)
    assert desc_item is not None
    assert desc_item.text() == "TCM Manual Mode Switch Open"
    dlg.deleteLater()


def test_qt_bitwise_switch_bit_level_search_in_params_and_tree() -> None:
    _ensure_app()
    bw_table = TableDef(
        id="dtc_grp_06",
        name="DTC Monitor Enable +0x06",
        category="Diagnostics / DTC",
        type="BitwiseSwitch",
        address=0x10,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        description="DTC group 0x06",
        bits=(
            BitDef(name="P0420 - Catalyst System Efficiency Bank 1", position=6),
            BitDef(name="P0300 - Random Misfire Detected", position=7),
        ),
    )
    other_table = TableDef(
        id="rev_lim",
        name="Rev Limit",
        category="Limits",
        type="1D",
        address=0x20,
        storage_type="uint16",
        endian="big",
        size_x=1,
        size_y=1,
        description="Rev limit",
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(xmlid="MOCKROM", internal_id_address=0, internal_id_string="MOCK"),
        tables=(bw_table, other_table),
        checksum_layout=None,
    )
    session = RomSession(rom_def, bytes(64))

    card = RomParamsWidgetCard(
        WidgetSpec(id="p1", type="rom_params", title="Params", ids=(), x=0, y=0, w=8, h=8),
        get_session=lambda: session,
        on_rom_edited=lambda: None,
    )
    card.search_input.setText("catalyst")
    card.rebuild_list()
    assert "dtc_grp_06" in card._row_refs
    assert "rev_lim" not in card._row_refs
    checks = card._row_refs["dtc_grp_06"]["checks"]
    check_labels = card._row_refs["dtc_grp_06"]["check_labels"]
    cat_name = next(name for name, _chk in checks if "P0420" in name)
    assert "font-weight: 700" in check_labels[cat_name].styleSheet()
    card.deleteLater()

    dock = RomCalibrationTreeDock()
    dock.set_session(session)
    dock.search_input.setText("P0300")
    dock.rebuild_tree()
    assert "dtc_grp_06" in dock._table_items
    assert "rev_lim" not in dock._table_items
    tip = dock._table_items["dtc_grp_06"].toolTip(0)
    assert "Bits:" in tip and "P0300" in tip
    dock.deleteLater()


def test_qt_service_functions_validates_before_confirm_and_supports_poll() -> None:
    _ensure_app()
    ctrl = DashboardController()
    confirm_calls: list[str] = []
    disconnect_calls: list[bool] = []
    poll_calls = 0

    class _PollAndVinProvider(ServiceActionProvider):
        provider_id = "acme.poll"
        display_name = "Acme Poll"

        def actions(self) -> Sequence[ServiceActionSpec]:
            return (
                ServiceActionSpec(
                    action_id="acme.vin_write",
                    name="VIN Write",
                    category="work_support",
                    target_id="acme.ecm",
                    parameters=(
                        ServiceActionParamSpec(
                            name="vin",
                            label="VIN",
                            kind="string",
                            min_length=17,
                            max_length=17,
                        ),
                    ),
                    commits_nvm=True,
                ),
                ServiceActionSpec(
                    action_id="acme.learn_routine",
                    name="Idle Learn Routine",
                    category="routine",
                    target_id="acme.ecm",
                    supports_poll=True,
                    poll_interval_s=5.0,
                    requires_confirmation=False,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, confirmed, timeout_s
            return ServiceActionResult(
                action_id=action_id, status="running", message="in progress", completed=False
            )

        def poll_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            nonlocal poll_calls
            del session, timeout_s
            poll_calls += 1
            return ServiceActionResult(
                action_id=action_id, status="completed", message="done", completed=True
            )

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    svc_reg = ServiceActionRegistry([_PollAndVinProvider()])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())

    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _t: _FakeConn(),
        confirm_fn=lambda title, _msg: (confirm_calls.append(title), True)[1],
        live_bus_conflict_provider=lambda: "live stream active",
        on_disconnect_live_bus=lambda: disconnect_calls.append(True),
    )

    # Select VIN Write with empty VIN -> validation must fail BEFORE confirmation or bus disconnect.
    vin_row = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.vin_write")
    dlg.action_list.setCurrentRow(vin_row)
    assert dlg.action_list.minimumWidth() >= 340
    assert dlg.preconditions_table.isHidden() is True
    assert dlg.preconditions_label.isHidden() is True
    assert dlg.params_scroll.isHidden() is False
    dlg.on_start_action()
    assert confirm_calls == []
    assert disconnect_calls == []
    assert "Invalid parameter" in dlg.status_label.text()

    # Select pollable routine -> start -> poll_btn enabled -> poll completes action cleanly.
    dlg._live_bus_conflict_provider = None
    rt_row = next(
        i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.learn_routine"
    )
    dlg.action_list.setCurrentRow(rt_row)
    assert dlg.params_scroll.isHidden() is True
    dlg.on_start_action()
    _pump_until(lambda: not dlg._busy and dlg.runner.has_active_actions())
    assert dlg.poll_btn.isEnabled()

    dlg.on_poll_action()
    _pump_until(lambda: not dlg._busy and not dlg.runner.has_active_actions())
    assert poll_calls == 1
    assert not dlg.poll_btn.isEnabled()
    dlg.reject()
    dlg.deleteLater()


def test_qt_service_functions_review_hardening_and_bitwise_sync_highlight() -> None:
    _ensure_app()
    ctrl = DashboardController()
    poll_fail_calls = 0

    class _TwoActionProvider(ServiceActionProvider):
        provider_id = "acme.two"
        display_name = "Two"

        def actions(self) -> Sequence[ServiceActionSpec]:
            return (
                ServiceActionSpec(
                    action_id="acme.a",
                    name="Action A",
                    category="routine",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                    supports_poll=True,
                    poll_interval_s=0.2,
                ),
                ServiceActionSpec(
                    action_id="acme.b",
                    name="Action B",
                    category="active_test",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, confirmed, timeout_s
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                values={"tag": action_id},
                completed=False,
            )

        def poll_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            nonlocal poll_fail_calls
            del session, action_id, timeout_s
            poll_fail_calls += 1
            raise RuntimeError("poll timeout")

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    svc_reg = ServiceActionRegistry([_TwoActionProvider()])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())

    def _failing_disconnect() -> None:
        raise RuntimeError("adapter wedged")

    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _t: _FakeConn(),
        confirm_fn=lambda _t, _m: True,
        live_bus_conflict_provider=lambda: "live stream active",
        on_disconnect_live_bus=_failing_disconnect,
    )
    # 1. _ensure_bus_available catches RuntimeError cleanly instead of raising.
    assert dlg._ensure_bus_available() is False
    assert "adapter wedged" in dlg.status_label.text()

    # 2. Start action A -> connection_btn disabled; switch to B -> values_table cleared.
    dlg._live_bus_conflict_provider = None
    row_a = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.a")
    row_b = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.b")
    dlg.action_list.setCurrentRow(row_a)
    dlg.on_start_action()
    _pump_until(lambda: not dlg._busy and dlg.runner.has_active_actions())
    assert dlg.connection_btn.isEnabled() is False
    assert dlg.values_table.rowCount() == 1
    assert dlg._poll_timer.isSingleShot() is True

    # Failed poll pauses auto-poll and keeps error message + Stop/Poll buttons usable.
    dlg.on_poll_action(from_timer=True)
    _pump_until(lambda: not dlg._busy and poll_fail_calls == 1)
    assert poll_fail_calls == 1
    assert "acme.a" in dlg._poll_paused_actions
    assert not dlg._poll_timer.isActive()
    assert dlg.poll_btn.isEnabled() is True
    assert dlg.stop_btn.isEnabled() is True

    # Switching selection to Action B clears Action A's values from values_table.
    dlg.action_list.setCurrentRow(row_b)
    assert dlg.values_table.rowCount() == 0
    dlg.action_list.setCurrentRow(row_a)
    assert dlg.values_table.rowCount() == 1

    dlg.close()
    _pump_until(lambda: not dlg._busy and not dlg.runner.has_active_actions())
    dlg.deleteLater()

    # 3. BitwiseSwitch search highlight survives sync_values_in_place() after toggling a bit.
    bw_table = TableDef(
        id="dtc_grp_06",
        name="DTC Monitor Enable +0x06",
        category="Diagnostics / DTC",
        type="BitwiseSwitch",
        address=0x10,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        description="DTC group 0x06",
        bits=(
            BitDef(name="P0420 - Catalyst System Efficiency Bank 1", position=6),
            BitDef(name="P0300 - Random Misfire Detected", position=7),
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(xmlid="MOCKROM", internal_id_address=0, internal_id_string="MOCK"),
        tables=(bw_table,),
        checksum_layout=None,
    )
    rom_sess = RomSession(rom_def, bytes(64))
    card = RomParamsWidgetCard(
        WidgetSpec(id="p2", type="rom_params", title="Params", ids=(), x=0, y=0, w=8, h=8),
        get_session=lambda: rom_sess,
        on_rom_edited=lambda: None,
    )
    card.search_input.setText("P0420")
    card.sync_values_in_place()
    checks = card._row_refs["dtc_grp_06"]["checks"]
    check_labels = card._row_refs["dtc_grp_06"]["check_labels"]
    p0420_name = next(name for name, _chk in checks if "P0420" in name)
    assert "font-weight: 700" in check_labels[p0420_name].styleSheet()
    card.deleteLater()


def test_qt_service_functions_oneshot_active_cancel_before_connect_nvm_update_and_shell_lock() -> (
    None
):
    import tempfile
    import threading

    from nulz.qt_ui.shell import DashboardMainWindow
    from qt_tests.test_qt_workbench_settings import make_plan

    _ensure_app()
    ctrl = DashboardController()
    active_transitions: list[bool] = []
    start_calls = 0
    update_calls = 0
    confirm_titles: list[str] = []
    conn_entered = threading.Event()
    release_conn = threading.Event()
    allow_oneshot = threading.Event()

    class _EdgeProvider(ServiceActionProvider):
        provider_id = "acme.edge"
        display_name = "Edge"

        def actions(self) -> Sequence[ServiceActionSpec]:
            return (
                ServiceActionSpec(
                    action_id="acme.oneshot",
                    name="One-Shot NVM",
                    category="work_support",
                    target_id="acme.ecm",
                    commits_nvm=True,
                    requires_confirmation=False,
                ),
                ServiceActionSpec(
                    action_id="acme.nvm_upd",
                    name="NVM Updateable",
                    category="work_support",
                    target_id="acme.ecm",
                    commits_nvm=True,
                    supports_update=True,
                    requires_confirmation=False,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            nonlocal start_calls
            del session, params, confirmed, timeout_s
            start_calls += 1
            if action_id == "acme.oneshot":
                allow_oneshot.wait(1.0)
                return ServiceActionResult(action_id=action_id, status="completed", completed=True)
            return ServiceActionResult(action_id=action_id, status="running", completed=False)

        def update_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            nonlocal update_calls
            del session, params, timeout_s
            update_calls += 1
            return ServiceActionResult(action_id=action_id, status="running", completed=False)

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    svc_reg = ServiceActionRegistry([_EdgeProvider()])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())

    # 1. One-shot (completed=True) notifies active=True while worker runs, then False.
    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _t: _FakeConn(),
        confirm_fn=lambda title, _m: (confirm_titles.append(title), True)[1],
        on_active_changed=active_transitions.append,
    )
    row_one = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.oneshot")
    dlg.action_list.setCurrentRow(row_one)
    dlg.on_start_action()
    assert active_transitions == [True]
    allow_oneshot.set()
    _pump_until(lambda: not dlg._busy)
    assert active_transitions == [True, False]

    # 2. Updating a commits_nvm action requires operator confirmation (cancelled -> no update).
    confirm_responses = [True, False]
    dlg._confirm_fn = lambda title, _m: (confirm_titles.append(title), confirm_responses.pop(0))[1]
    row_upd = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.nvm_upd")
    dlg.action_list.setCurrentRow(row_upd)
    dlg.on_start_action()
    _pump_until(lambda: not dlg._busy and dlg.runner.has_active_actions())
    dlg.on_update_action()
    assert update_calls == 0
    assert any("Confirm Update" in t for t in confirm_titles)
    dlg.close()
    _pump_until(lambda: not dlg._busy and not dlg.runner.has_active_actions())
    dlg.deleteLater()

    # 3. Closing while connection_factory is opening cancels start before provider.start_action().
    starts_before = start_calls

    def _slow_conn(_t: DiagnosticTargetSpec) -> TransportConnection:
        conn_entered.set()
        release_conn.wait(2.0)
        return _FakeConn()

    dlg2 = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=_slow_conn,
        confirm_fn=lambda _t, _m: True,
    )
    dlg2.action_list.setCurrentRow(row_upd)
    dlg2.on_start_action()
    assert conn_entered.wait(1.0)
    dlg2.close()
    release_conn.set()
    _pump_until(lambda: dlg2._closed)
    assert start_calls == starts_before
    dlg2.deleteLater()

    # 4. Qt shell bus_exclusive_active gates topbar, menus, and conflict reason on service action.
    with tempfile.TemporaryDirectory() as tmp:
        win = DashboardMainWindow(make_plan(Path(tmp) / "settings.json"))
        try:
            win._set_service_action_active(True)
            assert win.flashing_active is False
            assert win.bus_exclusive_active is True
            assert win.act_connect.isEnabled() is False
            assert win.act_flasher.isEnabled() is False
            assert win.act_settings.isEnabled() is False
            assert win.menu_actions["conn.connect"].isEnabled() is False
            assert "service function" in win._flash_bus_conflict_reason()
            win._set_service_action_active(False)
            assert win.bus_exclusive_active is False
            assert win.act_flasher.isEnabled() is True
        finally:
            win.close()
            win.deleteLater()


@pytest.mark.parametrize(
    ("import_sequence", "expect_mcp_absent_after_first"),
    [
        (("nulz.qt_ui.dialogs", "nulz.mcp"), False),
        (("nulz.mcp", "nulz.qt_ui.dialogs"), False),
        (("nulz.qt_ui.dialogs.service_functions_dialog", "nulz.mcp"), False),
        (("nulz.mcp", "nulz.qt_ui.dialogs.service_functions_dialog"), False),
        (("nulz.service_actions", "nulz.qt_ui.dialogs", "nulz.mcp"), True),
        (("nulz.mcp", "nulz.service_actions", "nulz.qt_ui.dialogs"), False),
    ],
)
def test_fresh_subprocess_import_order_qt_dialogs_service_actions_and_mcp(
    import_sequence: tuple[str, ...],
    expect_mcp_absent_after_first: bool,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{repo_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(repo_root)
    )
    lines = ["import importlib, sys"]
    for idx, mod_name in enumerate(import_sequence):
        lines.append(f"importlib.import_module({mod_name!r})")
        if idx == 0 and expect_mcp_absent_after_first:
            lines.append(
                f"assert 'nulz.mcp' not in sys.modules, {mod_name!r} + ' eagerly imported nulz.mcp'"
            )
    lines.extend(
        [
            "import nulz.mcp, nulz.qt_ui.dialogs, nulz.service_actions",
            "assert hasattr(nulz.qt_ui.dialogs, 'ServiceFunctionsDialog')",
            "assert hasattr(nulz.mcp, 'DashboardMcpServer')",
            "assert callable(nulz.service_actions.collect_live_channel_values)",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", "\n".join(lines)],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (
        f"Fresh import failed for {' -> '.join(import_sequence)}:\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_qt_service_functions_keepalive_preserves_rejection_and_other_action_status() -> None:
    _ensure_app()
    ctrl = DashboardController()
    ka_calls = 0
    fail_keepalive = False
    fail_poll = False

    class _KeepaliveProvider(ServiceActionProvider):
        provider_id = "acme.ka"
        display_name = "Acme Keepalive"

        def actions(self) -> Sequence[ServiceActionSpec]:
            return (
                ServiceActionSpec(
                    action_id="acme.ka_a",
                    name="Active Keepalive Action",
                    category="active_test",
                    target_id="acme.ecm",
                    parameters=(
                        ServiceActionParamSpec(
                            name="duty",
                            label="Duty",
                            kind="int",
                            default=50,
                            min_value=0,
                            max_value=100,
                        ),
                    ),
                    requires_confirmation=False,
                    requires_keepalive=True,
                    keepalive_interval_s=0.04,
                    supports_update=True,
                    supports_poll=True,
                    poll_interval_s=60.0,
                ),
                ServiceActionSpec(
                    action_id="acme.ka_b",
                    name="Other Action",
                    category="work_support",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, confirmed, timeout_s
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message="active",
                values=dict(params),
                completed=False,
            )

        def update_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message="updated",
                values=dict(params),
                completed=False,
            )

        def poll_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            if fail_poll:
                raise RuntimeError("poll timeout while running")
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message="polled",
                completed=False,
            )

        def keepalive(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float = 0.5,
        ) -> None:
            nonlocal ka_calls
            del session, action_id, timeout_s
            if fail_keepalive:
                raise RuntimeError("ecu link lost")
            ka_calls += 1

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(
                action_id=action_id,
                status="stopped",
                message="control returned",
                completed=True,
            )

    def _on_active_changed(active: bool) -> None:
        if active:
            ctrl.acquire_bus_exclusive("service_action")
        else:
            ctrl.release_bus_exclusive("service_action")

    svc_reg = ServiceActionRegistry([_KeepaliveProvider()])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())

    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _t: _FakeConn(),
        confirm_fn=lambda _t, _m: True,
        live_bus_conflict_provider=lambda: (
            "active service function" if ctrl.bus_exclusive_active else ""
        ),
        on_active_changed=_on_active_changed,
    )
    try:
        row_a = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.ka_a")
        row_b = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.ka_b")

        # 1. Start Action A while viewing it -> periodic keepalive updates status_label cleanly.
        dlg.action_list.setCurrentRow(row_a)
        dlg.on_start_action()
        _pump_until(lambda: not dlg._busy and dlg.runner.has_active_actions())
        assert ctrl.bus_exclusive_active is True
        _pump_until(lambda: "keepalive #" in dlg.status_label.text())
        first_ka_status = dlg.status_label.text()
        assert first_ka_status.startswith("acme.ka_a: running · keepalive #")
        assert first_ka_status.count("keepalive #") == 1

        # 2. Browsing Action B without an error pauses status updates while B is selected,
        #    and returning to Action A resumes keepalive status updates.
        dlg.action_list.setCurrentRow(row_b)
        status_when_switched_to_b = dlg.status_label.text()
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 3)
        assert dlg.status_label.text() == status_when_switched_to_b

        dlg.action_list.setCurrentRow(row_a)
        ka_before = ka_calls
        _pump_until(
            lambda: ka_calls >= ka_before + 2 and dlg.status_label.text() != first_ka_status
        )
        assert "keepalive #" in dlg.status_label.text()

        # 3. Selecting Action B and triggering Start receives exclusive-bus rejection;
        #    subsequent background keepalive ticks from Action A must NOT erase it.
        dlg.action_list.setCurrentRow(row_b)
        dlg.on_start_action()
        expected_rejection = (
            "Adapter is busy with an exclusive bus operation (active service function). "
            "Wait for it to finish first."
        )
        assert dlg.status_label.text() == expected_rejection
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 4)
        assert dlg.status_label.text() == expected_rejection

        # Check Preconditions rejection on Action B also survives keepalive ticks.
        dlg.on_check_preconditions()
        assert dlg.status_label.text() == expected_rejection
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 3)
        assert dlg.status_label.text() == expected_rejection

        # 4. Switching back to Action A still preserves the fresher rejection until an explicit
        #    operation succeeds on Action A.
        dlg.action_list.setCurrentRow(row_a)
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 3)
        assert dlg.status_label.text() == expected_rejection

        # Successful update on Action A restores normal keepalive status updates.
        dlg.on_update_action()
        _pump_until(lambda: not dlg._busy and "updated" in dlg.status_label.text())
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 2 and "keepalive #" in dlg.status_label.text())
        assert dlg.status_label.text().startswith("acme.ka_a: running · keepalive #")

        # 5. Rejection/error while viewing Action A itself (precondition check, invalid param,
        #    failed poll with tooltip) must also survive subsequent keepalive ticks.
        dlg.on_check_preconditions()
        assert dlg.status_label.text() == expected_rejection
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 3)
        assert dlg.status_label.text() == expected_rejection

        orig_duty_getter = dlg._param_getters["duty"]
        dlg._param_getters["duty"] = lambda: 999
        try:
            dlg.on_update_action()
        finally:
            dlg._param_getters["duty"] = orig_duty_getter
        assert "Invalid parameter:" in dlg.status_label.text()
        invalid_msg = dlg.status_label.text()
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 3)
        assert dlg.status_label.text() == invalid_msg

        fail_poll = True
        dlg.on_poll_action()
        _pump_until(
            lambda: not dlg._busy and "poll timeout while running" in dlg.status_label.toolTip()
        )
        poll_err_text = dlg.status_label.text()
        poll_err_tip = dlg.status_label.toolTip()
        assert poll_err_text != ""
        assert "poll timeout while running" in poll_err_tip
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 3)
        assert dlg.status_label.text() == poll_err_text
        assert dlg.status_label.toolTip() == poll_err_tip

        # 6. Terminal disconnect/failure event from background keepalive still updates status,
        #    clears stale error tooltip, and releases exclusive bus state.
        dlg.action_list.setCurrentRow(row_b)
        fail_keepalive = True
        _pump_until(lambda: not dlg.runner.has_active_actions())
        assert "acme.ka_a:" in dlg.status_label.text()
        assert dlg.status_label.toolTip() == ""
        assert ctrl.bus_exclusive_active is False
    finally:
        if not dlg._closed:
            dlg.close()
            _pump_until(
                lambda: dlg._closed or (not dlg._busy and not dlg.runner.has_active_actions())
            )
        dlg.deleteLater()


def test_qt_service_functions_keepalive_preserves_other_action_failure_and_preconditions() -> None:
    _ensure_app()
    ctrl = DashboardController()
    ka_calls = 0

    class _ConflictKeepaliveProvider(ServiceActionProvider):
        provider_id = "acme.conflict_ka"
        display_name = "Conflict Keepalive"

        def actions(self) -> Sequence[ServiceActionSpec]:
            return (
                ServiceActionSpec(
                    action_id="acme.excl_a",
                    name="Exclusive Active",
                    category="active_test",
                    target_id="acme.ecm",
                    exclusive_target=True,
                    requires_confirmation=False,
                    requires_keepalive=True,
                    keepalive_interval_s=0.04,
                ),
                ServiceActionSpec(
                    action_id="acme.other_b",
                    name="Other Target Action",
                    category="work_support",
                    target_id="acme.ecm",
                    preconditions=(
                        ServiceActionPrecondition(
                            precondition_id="rpm_zero",
                            label="Engine stopped",
                            channel_key="rpm",
                            max_value=0.0,
                            blocking=True,
                        ),
                    ),
                    requires_confirmation=False,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, confirmed, timeout_s
            return ServiceActionResult(
                action_id=action_id, status="running", message="active", completed=False
            )

        def keepalive(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float = 0.5,
        ) -> None:
            nonlocal ka_calls
            del session, action_id, timeout_s
            ka_calls += 1

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    svc_reg = ServiceActionRegistry([_ConflictKeepaliveProvider()])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())

    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _t: _FakeConn(),
        confirm_fn=lambda _t, _m: True,
    )
    try:
        row_a = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.excl_a")
        row_b = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.other_b")

        dlg.action_list.setCurrentRow(row_a)
        dlg.on_start_action()
        _pump_until(lambda: not dlg._busy and dlg.runner.has_active_actions())
        _pump_until(lambda: "keepalive #" in dlg.status_label.text())

        # Start Action B -> fails via runner mutex conflict (_on_op_failed with tooltip).
        dlg.action_list.setCurrentRow(row_b)
        dlg.on_start_action()
        _pump_until(
            lambda: (
                not dlg._busy
                and "conflicts with active exclusive action" in dlg.status_label.toolTip()
            )
        )
        conflict_text = dlg.status_label.text()
        conflict_tip = dlg.status_label.toolTip()
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 4)
        assert dlg.status_label.text() == conflict_text
        assert dlg.status_label.toolTip() == conflict_tip

        # Check preconditions on Action B -> blocked result survives keepalives and clears tooltip.
        dlg.on_check_preconditions()
        _pump_until(
            lambda: not dlg._busy and dlg.status_label.text() == "Preconditions blocked (1 failed)"
        )
        assert dlg.status_label.toolTip() == ""
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 4)
        assert dlg.status_label.text() == "Preconditions blocked (1 failed)"
    finally:
        if not dlg._closed:
            dlg.close()
            _pump_until(
                lambda: dlg._closed or (not dlg._busy and not dlg.runner.has_active_actions())
            )
        dlg.deleteLater()


def test_qt_service_functions_auto_poll_timer_preserves_rejection_and_updates_values() -> None:
    _ensure_app()
    ctrl = DashboardController()
    ka_calls = 0
    poll_calls = 0
    complete_next_poll = False

    class _PollKeepaliveProvider(ServiceActionProvider):
        provider_id = "acme.poll_ka"
        display_name = "Poll Keepalive"

        def actions(self) -> Sequence[ServiceActionSpec]:
            return (
                ServiceActionSpec(
                    action_id="acme.rt_a",
                    name="Auto-Polled Routine",
                    category="routine",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                    requires_keepalive=True,
                    keepalive_interval_s=0.04,
                    supports_poll=True,
                    poll_interval_s=0.2,
                ),
                ServiceActionSpec(
                    action_id="acme.rt_b",
                    name="Other Routine",
                    category="routine",
                    target_id="acme.ecm",
                    requires_confirmation=False,
                ),
            )

        def start_action(
            self,
            session: ProtocolSession,
            action_id: str,
            params: Mapping[str, Any],
            *,
            confirmed: bool = False,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, params, confirmed, timeout_s
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message="started",
                values={"step": "0"},
                completed=False,
            )

        def poll_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            nonlocal poll_calls
            del session, timeout_s
            poll_calls += 1
            if complete_next_poll:
                return ServiceActionResult(
                    action_id=action_id,
                    status="completed",
                    message="routine finished",
                    values={"step": str(poll_calls)},
                    completed=True,
                )
            return ServiceActionResult(
                action_id=action_id,
                status="running",
                message=f"polled #{poll_calls}",
                values={"step": str(poll_calls)},
                completed=False,
            )

        def keepalive(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float = 0.5,
        ) -> None:
            nonlocal ka_calls
            del session, action_id, timeout_s
            ka_calls += 1

        def stop_action(
            self,
            session: ProtocolSession,
            action_id: str,
            *,
            timeout_s: float | None = None,
        ) -> ServiceActionResult:
            del session, timeout_s
            return ServiceActionResult(action_id=action_id, status="stopped", completed=True)

    def _on_active_changed(active: bool) -> None:
        if active:
            ctrl.acquire_bus_exclusive("service_action")
        else:
            ctrl.release_bus_exclusive("service_action")

    svc_reg = ServiceActionRegistry([_PollKeepaliveProvider()])
    diag_reg = DiagnosticsRegistry([_FakeDiagExt()])
    proto_reg = ProtocolRegistry()
    proto_reg.register(_FakeProtoProvider())

    dlg = ServiceFunctionsDialog(
        ctrl,
        service_action_registry=svc_reg,
        protocol_registry=proto_reg,
        diagnostics_registry=diag_reg,
        connection_factory=lambda _t: _FakeConn(),
        confirm_fn=lambda _t, _m: True,
        live_bus_conflict_provider=lambda: (
            "active service function" if ctrl.bus_exclusive_active else ""
        ),
        on_active_changed=_on_active_changed,
    )
    try:
        row_a = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.rt_a")
        row_b = next(i for i, s in enumerate(dlg._visible_specs) if s.action_id == "acme.rt_b")

        # 1. Start auto-polled routine -> _poll_timer updates both status_label and values_table.
        dlg.action_list.setCurrentRow(row_a)
        dlg.on_start_action()
        _pump_until(lambda: not dlg._busy and poll_calls >= 1)
        assert dlg.values_table.rowCount() >= 1
        val_item = dlg.values_table.item(0, 1)
        assert val_item is not None and int(val_item.text()) >= 1
        assert "acme.rt_a: running" in dlg.status_label.text()

        # 2. Trigger exclusive-bus rejection via Check Preconditions while viewing Action A ->
        #    subsequent _poll_timer ticks MUST update values_table without clobbering rejection
        #    or re-arming keepalive status overwrites.
        dlg.on_check_preconditions()
        expected_rejection = (
            "Adapter is busy with an exclusive bus operation (active service function). "
            "Wait for it to finish first."
        )
        assert dlg.status_label.text() == expected_rejection
        polls_before = poll_calls
        ka_before = ka_calls
        _pump_until(
            lambda: not dlg._busy and poll_calls >= polls_before + 2 and ka_calls >= ka_before + 4
        )
        assert dlg.status_label.text() == expected_rejection
        val_item = dlg.values_table.item(0, 1)
        assert val_item is not None and int(val_item.text()) >= polls_before + 2

        # 3. Same guarantee after rejection on Action B and returning to Action A.
        dlg.action_list.setCurrentRow(row_b)
        dlg.on_start_action()
        assert dlg.status_label.text() == expected_rejection
        dlg.action_list.setCurrentRow(row_a)
        polls_before = poll_calls
        ka_before = ka_calls
        _pump_until(
            lambda: not dlg._busy and poll_calls >= polls_before + 1 and ka_calls >= ka_before + 3
        )
        assert dlg.status_label.text() == expected_rejection
        val_item = dlg.values_table.item(0, 1)
        assert val_item is not None and int(val_item.text()) >= polls_before + 1

        # 4. Manual Poll Status explicitly re-claims status_label and resumes keepalive updates.
        dlg.on_poll_action(from_timer=False)
        _pump_until(lambda: not dlg._busy and "acme.rt_a: running" in dlg.status_label.text())
        ka_before = ka_calls
        _pump_until(lambda: ka_calls >= ka_before + 2 and "keepalive #" in dlg.status_label.text())

        # 5. Terminal completion delivered by _poll_timer still updates status_label even when a
        #    rejection is currently displayed.
        dlg.on_check_preconditions()
        assert dlg.status_label.text() == expected_rejection
        complete_next_poll = True
        _pump_until(lambda: not dlg._busy and not dlg.runner.has_active_actions())
        assert dlg.status_label.text() == "acme.rt_a: completed - routine finished"
        assert ctrl.bus_exclusive_active is False
    finally:
        if not dlg._closed:
            dlg.close()
            _pump_until(
                lambda: dlg._closed or (not dlg._busy and not dlg.runner.has_active_actions())
            )
        dlg.deleteLater()
