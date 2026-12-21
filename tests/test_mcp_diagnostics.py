"""Tests for diagnostic MCP tools and human-readable diagnostic error formatting."""

from __future__ import annotations

import json
import unittest

from nulz.controller import DashboardController
from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticTargetSpec,
    FreezeFrameField,
    FreezeFrameSnapshot,
    format_diagnostic_error,
    format_target_tooltip,
)
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    HeadlessWorkbenchBridge,
)
from nulz.mcp.server import DashboardMcpServer
from nulz.plugins.api import DiagnosticsExtensionProvider, ProtocolProvider
from nulz.protocols.base import (
    DtcEntry,
    NegativeResponseError,
    ProtocolCapabilities,
    ProtocolSession,
)
from nulz.protocols.obd2 import Obd2Session
from nulz.transport.base import TransportCapabilities, TransportConfig, TransportConnection
from nulz.transport.isotp import IsoTpTimeoutError


class _DummyConn(TransportConnection):
    def __init__(self, cfg: TransportConfig) -> None:
        super().__init__(cfg)
        self._open = False

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self):
        return ()

    def poll_once(self, keys, *, timeout_s: float = 0.5):
        del keys, timeout_s
        return None

    @property
    def is_open(self) -> bool:
        return self._open

    def send_frame(self, can_id: int, data: bytes, *, is_extended_id: bool = False) -> None:
        del can_id, data, is_extended_id

    def recv_frame(self, timeout_s: float = 0.05):
        del timeout_s
        return None


class _MockDiagSession(ProtocolSession):
    def __init__(
        self,
        connection: TransportConnection,
        *,
        protocol_id: str,
        entries: list[DtcEntry],
        cleared_log: list[str],
        target_tag: str,
        fail_timeout: bool = False,
        ff_snap: FreezeFrameSnapshot | None = None,
    ) -> None:
        super().__init__(connection)
        self.protocol_id = protocol_id
        self._entries = list(entries)
        self._cleared_log = cleared_log
        self._target_tag = target_tag
        self._fail_timeout = fail_timeout
        self._ff_snap = ff_snap

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self):
        return ()

    def poll_once(self, keys, *, timeout_s: float = 0.5):
        del keys, timeout_s
        return None

    def read_dtcs(self, *, include_pending: bool = True, include_permanent: bool = False, timeout_s: float = 1.0):
        del include_pending, include_permanent, timeout_s
        if self._fail_timeout:
            raise IsoTpTimeoutError("no reply")
        return list(self._entries)

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        del timeout_s
        self._cleared_log.append(self._target_tag)
        self._entries.clear()
        return True

    def read_dtc_freeze_frame(self, *, dtc_entry=None, frame_number: int = 0, timeout_s: float = 1.0):
        del dtc_entry, frame_number, timeout_s
        if self._ff_snap is not None:
            return self._ff_snap
        return FreezeFrameSnapshot(
            protocol_id=self.protocol_id,
            dtc_code="P0300",
            fields=(FreezeFrameField("Engine Speed", 1250.0, "RPM"),),
        )


class _MockObd2Session(Obd2Session):
    def __init__(self, connection: TransportConnection, *, entries: list[DtcEntry], cleared_log: list[str]) -> None:
        super().__init__(connection)
        self._entries = list(entries)
        self._cleared_log = cleared_log

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self):
        return ()

    def poll_once(self, keys, *, timeout_s: float = 0.5):
        del keys, timeout_s
        return None

    def read_dtcs(self, *, include_pending: bool = True, include_permanent: bool = False, timeout_s: float = 1.0):
        del include_pending, include_permanent, timeout_s
        return list(self._entries)

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        del timeout_s
        self._cleared_log.append("obd2")
        self._entries.clear()
        return True

    def read_freeze_frame(self, *, frame_number: int = 0, timeout_s: float = 1.0):
        del frame_number, timeout_s
        return "P0300", {"Engine Speed": (1250.0, "RPM")}


class DiagnosticFormattingAndMcpTest(unittest.TestCase):
    def test_format_diagnostic_error_and_target_tooltip(self):
        msg, tech = format_diagnostic_error(
            NegativeResponseError(0x14, 0x22),
            action="Clear DTCs",
            target_name="Engine Module",
        )
        self.assertIn("conditions not met", msg)
        self.assertNotIn("0x14", msg)
        self.assertNotIn("0x22", msg)
        self.assertIn("0x14", tech)
        self.assertIn("0x22", tech)

        msg_to, _ = format_diagnostic_error(
            IsoTpTimeoutError("timeout"),
            action="Read DTCs",
            target_name="Engine Module",
        )
        self.assertIn("no response", msg_to)

        tip = format_target_tooltip(BUILTIN_OBD2_TARGET)
        self.assertIn("0x7E0/0x7E8", tip)
        self.assertNotIn("0x", BUILTIN_OBD2_TARGET.name)

    def _build_server(self, *, confirmer=None):
        ctrl = DashboardController()
        ctrl.transport_provider = "mock-can"
        ctrl.transport_interface = "can"
        ctrl.pcan_channel = "can0"
        ctrl.bitrate = 500_000
        cleared_log: list[str] = []

        class _MockTransport:
            provider_id = "mock-can"
            display_name = "Mock CAN"
            capabilities = TransportCapabilities(can_frames=True, isotp_native=False, kline_bytes=False)

            def open(self, cfg: TransportConfig) -> TransportConnection:
                return _DummyConn(cfg)

            def supports_hardware_listen_only(self, interface: str = "") -> bool:
                del interface
                return False

        class _MockProto(ProtocolProvider):
            protocol_id = "mock_ncs"
            display_name = "Mock NCS"
            capabilities = ProtocolCapabilities(read_dtc=True, clear_dtc=True)

            def create_session(self, connection: TransportConnection, **kwargs):
                tx_id = int(kwargs.get("tx_id", 0x7E0))
                if tx_id == 0x7E0:
                    return _MockDiagSession(
                        connection,
                        protocol_id="mock_ncs",
                        entries=[DtcEntry(code="P1089", raw_code=0x1089, status="active", status_byte=0xE0)],
                        cleared_log=cleared_log,
                        target_tag="ecm",
                    )
                return _MockDiagSession(
                    connection,
                    protocol_id="mock_ncs",
                    entries=[],
                    cleared_log=cleared_log,
                    target_tag="abs",
                    fail_timeout=True,
                )

        class _MockObdProto(ProtocolProvider):
            protocol_id = "obd2"
            display_name = "OBD-II"
            capabilities = ProtocolCapabilities(read_dtc=True, clear_dtc=True)

            def create_session(self, connection: TransportConnection, **kwargs):
                del kwargs
                return _MockObd2Session(
                    connection,
                    entries=[DtcEntry(code="P0300", raw_code=0x0300, status="confirmed", status_byte=0x08)],
                    cleared_log=cleared_log,
                )

        class _MockDiagExt(DiagnosticsExtensionProvider):
            provider_id = "mock.diag"
            display_name = "Mock Diagnostics"

            def dtc_descriptions(self):
                return {"P1089": "Valve Lift Position Sensor Circuit Bank 1"}

            def diagnostic_targets(self):
                return (
                    DiagnosticTargetSpec(
                        target_id="mock.ecm",
                        name="Mock ECM (Engine)",
                        protocol_id="mock_ncs",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                        supports_clear=True,
                        supports_freeze_frame=False,
                        order=20,
                    ),
                    DiagnosticTargetSpec(
                        target_id="mock.abs",
                        name="Mock ABS",
                        protocol_id="mock_ncs",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x740, "rx_id": 0x760},
                        supports_clear=True,
                        supports_freeze_frame=False,
                        order=30,
                    ),
                )

        ctrl.transport_registry.register(_MockTransport())
        ctrl.protocol_registry.register(_MockProto())
        ctrl.protocol_registry.register(_MockObdProto())
        ctrl.plugin_host.diagnostics.register(_MockDiagExt(), replace=True)

        bridge = HeadlessWorkbenchBridge(ctrl, can_tx_confirmer=confirmer)
        server = DashboardMcpServer(bridge, write_runtime_file=False, auto_register_plugin_servers=False)
        return server, bridge, ctrl, cleared_log

    def _call(self, server: DashboardMcpServer, name: str, args: dict | None = None, *, read_only: bool = False):
        resp = server.protocol.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args or {}},
            },
            read_only=read_only,
        )
        assert resp is not None
        return resp

    def test_mcp_diagnostics_list_read_scan_freeze_and_confirmed_clear(self):
        seen_requests: list[CanTxConfirmationRequest] = []

        def _approve_once(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
            seen_requests.append(req)
            return CanTxApprovalDecision("approve_once", "Operator approved")

        server, bridge, ctrl, cleared = self._build_server(confirmer=_approve_once)

        # 1) list_diagnostic_targets
        r_list = self._call(server, "list_diagnostic_targets", read_only=True)
        data_list = json.loads(r_list["result"]["content"][0]["text"])
        tids = [t["target_id"] for t in data_list["targets"]]
        self.assertIn("core.obd2.standard", tids)
        self.assertIn("mock.ecm", tids)
        self.assertIn("mock.abs", tids)

        # 2) read_dtcs (single module with plugin description lookup)
        r_one = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=True)
        data_one = json.loads(r_one["result"]["content"][0]["text"])
        self.assertEqual(data_one["count"], 1)
        self.assertEqual(data_one["dtcs"][0]["code"], "P1089")
        self.assertEqual(
            data_one["dtcs"][0]["description"],
            "Valve Lift Position Sensor Circuit Bank 1",
        )

        # 3) read_dtcs (scan_all=true skips duplicate OBD-II 0x7E0 when native ECM exists)
        r_all = self._call(server, "read_dtcs", {"scan_all": True}, read_only=True)
        data_all = json.loads(r_all["result"]["content"][0]["text"])
        self.assertEqual(data_all["modules_scanned"], ["mock.ecm", "mock.abs"])
        self.assertEqual(data_all["modules_responded"], ["mock.ecm"])
        self.assertEqual(data_all["no_response"], ["mock.abs"])
        self.assertEqual(data_all["count"], 1)

        # 4) read_freeze_frame on OBD-II succeeds; on mock.ecm (unsupported) fails cleanly
        r_ff = self._call(server, "read_freeze_frame", {"target_id": "core.obd2.standard"}, read_only=True)
        data_ff = json.loads(r_ff["result"]["content"][0]["text"])
        self.assertEqual(data_ff["dtc_code"], "P0300")
        self.assertEqual(data_ff["fields"][0]["value"], 1250.0)

        r_ff_bad = self._call(server, "read_freeze_frame", {"target_id": "mock.ecm"}, read_only=True)
        self.assertTrue(r_ff_bad["result"]["isError"])

        # 5) clear_dtcs is blocked in read_only mode, requires operator confirmation, and never auto-grants
        r_ro = self._call(
            server,
            "clear_dtcs",
            {"target_id": "mock.ecm", "rationale": "Clear after bench check"},
            read_only=True,
        )
        self.assertTrue(r_ro["result"]["isError"])
        self.assertEqual(cleared, [])

        r_clr = self._call(
            server,
            "clear_dtcs",
            {"target_id": "mock.ecm", "rationale": "Clear after bench check"},
            read_only=False,
        )
        data_clr = json.loads(r_clr["result"]["content"][0]["text"])
        self.assertTrue(data_clr["approved"])
        self.assertTrue(data_clr["cleared"])
        self.assertEqual(cleared, ["ecm"])
        self.assertEqual(len(seen_requests), 1)
        self.assertFalse(seen_requests[0].allow_session_grant)

        # 6) Fail-closed when no confirmer is attached
        bridge.set_can_tx_confirmer(None)
        r_deny = self._call(
            server,
            "clear_dtcs",
            {"target_id": "mock.ecm", "rationale": "Retry without confirmer"},
            read_only=False,
        )
        data_deny = json.loads(r_deny["result"]["content"][0]["text"])
        self.assertFalse(data_deny["approved"])
        self.assertFalse(data_deny["cleared"])
        self.assertEqual(cleared, ["ecm"])

        # 7) Blocked while flashing is active
        bridge.set_flashing_active(True)
        r_flash = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=True)
        self.assertTrue(r_flash["result"]["isError"])
        bridge.set_flashing_active(False)

        # 8) Blocked while live CAN stream is active
        ctrl.source_mode = "pcan"
        ctrl.source_state = "LIVE"
        r_busy = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=True)
        self.assertTrue(r_busy["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
