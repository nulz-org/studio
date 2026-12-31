"""Offscreen Qt tests for protocol-agnostic Bus TX confirmation UI and bridge teardown (#171)."""

from __future__ import annotations

import pytest

from nulz import cli
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    CanTxFrameSpec,
)
from nulz.mcp.bus_arbiter import can_tx_request_from_dict
from nulz.mcp.bus_sessions import KlineBusSession, get_bus_session_manager
from nulz.protocols.kline import detect_dangerous_kline_sids
from nulz.qt_ui.agent.can_confirm_card import CanTxConfirmCard
from nulz.qt_ui.agent.can_confirm_dialog import CanTxConfirmDialog
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.transport.base import TransportConfig, TransportConnection
from qt_tests._qt_mcp_helpers import ensure_qt_app


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qt_app("pytest-qt-bus-confirm")


class _DummyKlineConn(TransportConnection):
    def __init__(self) -> None:
        super().__init__(
            TransportConfig(
                provider_id="serial-kline",
                interface="kwp2000",
                channel="/dev/mock0",
                bitrate=10400,
                listen_only=False,
                protocol="iso14230",
            )
        )
        self._open = True
        self.closed_count = 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self.closed_count += 1
        self._open = False


def test_kline_confirm_dialog_and_card_rendering(qt_app):
    del qt_app
    safe_frame = CanTxFrameSpec(
        can_id=0x28,
        data=bytes.fromhex("21 01"),
        target_label="0xF1->0x28",
        meta_label="ISO14230",
    )
    safe_req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_kline_request",
        rationale="Read K-Line ECU status block 0x01",
        interface="sm2 (ch 0, pins 7/15)",
        bitrate=10400,
        ack_mode=True,
        frames=(safe_frame,),
        tx_ids=(0x28,),
        dangerous_sids=(),
        allow_session_grant=True,
        source_generation=1,
        bus_type="kline",
        protocol="iso14230",
        bus_details=(
            ("Protocol", "iso14230"),
            ("Target", "0x28"),
            ("Source", "0xF1"),
            ("Framing", "iso14230"),
        ),
    )

    # Round-trip through serialized dict payload (as delivered via AgentEvent).
    rt_safe = can_tx_request_from_dict(safe_req.to_dict())
    assert rt_safe.bus_type == "kline"
    assert rt_safe.protocol == "iso14230"
    assert rt_safe.frames[0].id_hex() == "0xF1->0x28"

    dlg_safe = CanTxConfirmDialog(rt_safe)
    try:
        assert "Bus Transmit" in dlg_safe.windowTitle()
        assert "CAN" not in dlg_safe.windowTitle()
        assert dlg_safe.warning_banner is None
        assert dlg_safe.approve_session_btn.isEnabled()
        assert "Target" in dlg_safe.approve_session_btn.text()
        hdr_item = dlg_safe.table.horizontalHeaderItem(1)
        assert hdr_item is not None
        assert hdr_item.text() == "Target"
        target_cell = dlg_safe.table.item(0, 1)
        framing_cell = dlg_safe.table.item(0, 2)
        payload_cell = dlg_safe.table.item(0, 4)
        assert target_cell is not None
        assert framing_cell is not None
        assert payload_cell is not None
        assert target_cell.text() == "0xF1->0x28"
        assert framing_cell.text() == "ISO14230"
        assert payload_cell.text() == "21 01"
        dlg_safe.approve_session_btn.click()
        assert dlg_safe.decision().decision == "approve_session_ids"
    finally:
        dlg_safe.close()

    # Sensitive K-Line service disables session grant and shows warning banner.
    danger_payload = bytes.fromhex("27 01")
    danger_sids = detect_dangerous_kline_sids([(0x28, danger_payload, False)])
    danger_req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_kline_request",
        rationale="Request SecurityAccess seed",
        interface="kline:sm2:iso14230:0 (pins=7/15, dst=0x28, src=0xF1)",
        bitrate=10400,
        ack_mode=True,
        frames=(
            CanTxFrameSpec(
                can_id=0x28,
                data=danger_payload,
                target_label="0xF1->0x28",
                meta_label="ISO14230",
            ),
        ),
        tx_ids=(0x28,),
        dangerous_sids=danger_sids,
        allow_session_grant=False,
        source_generation=1,
        bus_type="kline",
        protocol="iso14230",
    )

    dlg_danger = CanTxConfirmDialog(danger_req)
    try:
        assert dlg_danger.warning_banner is not None
        assert not dlg_danger.approve_session_btn.isEnabled()
        dlg_danger.deny_btn.click()
        assert dlg_danger.decision().decision == "deny"
    finally:
        dlg_danger.close()

    # Inline CanTxConfirmCard renders K-Line request with protocol-agnostic wording & framing.
    decisions: list[CanTxApprovalDecision] = []
    card_safe = CanTxConfirmCard(rt_safe)
    try:
        card_safe.decided.connect(decisions.append)
        assert "Confirm Bus Transmit" in card_safe._header_label.text()
        assert "CAN" not in card_safe._header_label.text()
        assert "10400 baud" in card_safe._meta_label.text()
        assert "bit/s" not in card_safe._meta_label.text()
        assert "active/ACK" not in card_safe._meta_label.text()
        assert card_safe._frames_label is not None
        assert "ISO14230" in card_safe._frames_label.text()
        assert "STD DLC=" not in card_safe._frames_label.text()
        assert "Targets" in card_safe.approve_session_btn.text()
        assert card_safe.warning_label is None
        assert card_safe.approve_session_btn.isEnabled()
        card_safe.approve_session_btn.click()
        assert len(decisions) == 1
        assert decisions[0].decision == "approve_session_ids"
    finally:
        card_safe.close()

    card_danger = CanTxConfirmCard(danger_req)
    try:
        assert card_danger.warning_label is not None
        assert "0x28 SID 0x27 (SecurityAccess)" in card_danger.warning_label.text().replace(
            "\u200b", ""
        )
        assert not card_danger.approve_session_btn.isEnabled()
    finally:
        card_danger.close()


def test_qt_bridge_closes_kline_sessions_on_teardown_and_flash(qt_app, tmp_path):
    del qt_app
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        bridge = QtWorkbenchBridge(window, artifacts_dir=tmp_path / "artifacts")
        mgr = get_bus_session_manager(bridge)

        # 1. Flash preflight detects active K-Line session, and flashing start tears it down.
        conn1 = _DummyKlineConn()
        mgr.add_session(
            KlineBusSession(
                session_id="kline-1",
                provider_id="serial-kline",
                interface="kwp2000",
                channel="/dev/mock0",
                protocol="iso14230",
                baudrate=10400,
                listen_only=False,
                generation=mgr.next_generation(),
                conn=conn1,
            )
        )
        conflict_reason = window._flash_bus_conflict_reason()
        assert "kline-1" in conflict_reason
        window._set_flashing_active(True)
        assert conn1.closed_count == 1
        assert mgr.list_sessions() == ()
        assert "kline-1" not in window._flash_bus_conflict_reason()
        window._set_flashing_active(False)
        assert window._flash_bus_conflict_reason() == ""

        # 2. _disconnect_live_bus_for_flashing closes and drains an active K-Line session.
        conn_disc = _DummyKlineConn()
        mgr.add_session(
            KlineBusSession(
                session_id="kline-disc",
                provider_id="serial-kline",
                interface="kwp2000",
                channel="/dev/mock0",
                protocol="iso14230",
                baudrate=10400,
                listen_only=False,
                generation=mgr.next_generation(),
                conn=conn_disc,
            )
        )
        window._disconnect_live_bus_for_flashing()
        assert conn_disc.closed_count == 1
        assert mgr.list_sessions() == ()

        # 3. bridge.close() tears down open K-Line sessions.
        conn2 = _DummyKlineConn()
        mgr.add_session(
            KlineBusSession(
                session_id="kline-2",
                provider_id="serial-kline",
                interface="kwp2000",
                channel="/dev/mock0",
                protocol="iso14230",
                baudrate=10400,
                listen_only=False,
                generation=mgr.next_generation(),
                conn=conn2,
            )
        )
        bridge.close()
        assert conn2.closed_count == 1
        assert mgr.list_sessions() == ()
    finally:
        if not window.closed:
            window.shutdown()
