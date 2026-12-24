"""Tests for diagnostic MCP tools and human-readable diagnostic error formatting."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.controller import DashboardController
from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticTargetSpec,
    FreezeFrameSnapshot,
    format_diagnostic_error,
    format_target_tooltip,
)
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    HeadlessWorkbenchBridge,
)
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.plugins import create_plugin_host
from nulz.plugins.api import DiagnosticsExtensionProvider, ProtocolProvider
from nulz.protocols.base import (
    DtcEntry,
    NegativeResponseError,
    ProtocolCapabilities,
    ProtocolError,
    ProtocolSample,
    ProtocolSession,
    decode_j2012_dtc,
    encode_j2012_dtc,
)
from nulz.protocols.obd2 import Obd2Session
from nulz.protocols.uds import UdsSession
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from nulz.transport.isotp import IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Sequence


def _raise_isotp_timeout() -> None:
    raise IsoTpTimeoutError("ISO-TP hardware response timeout after 1.000s on 0x7E8")


def _raise_wrapped_isotp_timeout() -> None:
    try:
        _raise_isotp_timeout()
    except IsoTpTimeoutError as inner:
        raise ProtocolError(str(inner)) from inner


class _DummyConn(TransportConnection):
    def __init__(self, cfg: TransportConfig) -> None:
        super().__init__(cfg)
        self._open = False

    def open(self) -> None:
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

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id=self.protocol_id, timestamp=0.0, values={})

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ):
        del include_pending, include_permanent, timeout_s
        if self._fail_timeout:
            raise IsoTpTimeoutError("no reply")
        return list(self._entries)

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        del timeout_s
        self._cleared_log.append(self._target_tag)
        self._entries.clear()
        return True


class _MockObd2Session(Obd2Session):
    def __init__(
        self, connection: TransportConnection, *, entries: list[DtcEntry], cleared_log: list[str]
    ) -> None:
        super().__init__(connection)
        self._entries = list(entries)
        self._cleared_log = cleared_log

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self):
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id=self.protocol_id, timestamp=0.0, values={})

    def read_dtcs(
        self,
        *,
        include_pending: bool = True,
        include_permanent: bool = False,
        timeout_s: float = 1.0,
    ):
        del include_pending, include_permanent, timeout_s
        return list(self._entries)

    def clear_dtcs(self, *, timeout_s: float = 1.0) -> bool:
        del timeout_s
        self._cleared_log.append("obd2")
        self._entries.clear()
        return True

    def read_freeze_frame(
        self,
        *,
        frame_number: int = 0,
        pids: Sequence[int] | None = None,
        timeout_s: float = 1.0,
    ) -> tuple[str | None, dict[str, tuple[float, str]]]:
        del frame_number, pids, timeout_s
        return "P0300", {"Engine Speed": (1250.0, "RPM")}


class _MockUdsFreezeSession(UdsSession):
    def __init__(self, connection: TransportConnection) -> None:
        super().__init__(connection)
        self.ff_calls: list[tuple[int, int, bool]] = []

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read_dtc_freeze_frame(
        self,
        dtc_raw: int,
        *,
        record_number: int = 0xFF,
        is_16bit_dtc: bool = False,
        timeout_s: float = 1.0,
    ) -> bytes:
        del timeout_s
        self.ff_calls.append((int(dtc_raw), int(record_number), bool(is_16bit_dtc)))
        return b"\x01\x02\x03"


class _AliveWorkerStub:
    name = "can-live-worker"

    def is_alive(self) -> bool:
        return True


class DiagnosticFormattingAndMcpTest(unittest.TestCase):
    def test_encode_j2012_dtc_and_wrapped_error_formatting(self):
        self.assertEqual(encode_j2012_dtc("P0300"), (0x0300, True))
        self.assertEqual(decode_j2012_dtc(0x0300), "P0300")
        self.assertEqual(encode_j2012_dtc("P0300-12"), (0x030012, False))
        self.assertEqual(encode_j2012_dtc("U0100"), (0xC100, True))
        self.assertEqual(decode_j2012_dtc(0xC100), "U0100")
        self.assertIsNone(encode_j2012_dtc("P0000"))
        self.assertIsNone(encode_j2012_dtc("INVALID"))
        self.assertIsNone(encode_j2012_dtc("P4300"))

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

        # Wrapped ProtocolError -> IsoTpTimeoutError (as raised by IsoTpRequestClient.request)
        try:
            _raise_wrapped_isotp_timeout()
        except ProtocolError as wrapped:
            msg_to, tech_to = format_diagnostic_error(
                wrapped,
                action="Read DTCs",
                target_name="Engine Module",
            )
            self.assertIn("no response from module", msg_to)
            self.assertNotIn("0x7E8", msg_to)
            self.assertIn("0x7E8", tech_to)

        tip = format_target_tooltip(BUILTIN_OBD2_TARGET)
        self.assertIn("0x7E0/0x7E8", tip)
        self.assertNotIn("0x", BUILTIN_OBD2_TARGET.name)

    def _build_server(self, *, confirmer=None):
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        ctrl = DashboardController(
            plugin_host=create_plugin_host(include_entry_points=False, plugin_dirs=()),
        )
        ctrl.transport_provider = "mock-can"
        ctrl.transport_interface = "can"
        ctrl.pcan_channel = "can0"
        ctrl.bitrate = 500_000
        cleared_log: list[str] = []

        class _MockTransport(TransportProvider):
            provider_id = "mock-can"
            display_name = "Mock CAN"
            kind = "can"
            capabilities = TransportCapabilities(
                can_frames=True, isotp_native=False, kline_bytes=False
            )

            def open(self, config: TransportConfig) -> TransportConnection:
                return _DummyConn(config)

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
                        entries=[
                            DtcEntry(
                                code="P1089", raw_code=0x1089, status="active", status_byte=0xE0
                            )
                        ],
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
                    entries=[
                        DtcEntry(
                            code="P0300", raw_code=0x0300, status="confirmed", status_byte=0x08
                        )
                    ],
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
        server = DashboardMcpServer(
            bridge,
            auth=AuthStore(config_dir=Path(tmp_dir.name)),
            write_runtime_file=False,
            auto_register_plugin_servers=False,
        )
        return server, bridge, ctrl, cleared_log

    def _call(
        self,
        server: DashboardMcpServer,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        read_only: bool = False,
    ):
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

    def test_mcp_diagnostics_gating_read_scan_freeze_and_confirmed_clear(self):
        seen_requests: list[CanTxConfirmationRequest] = []

        def _approve_session_or_once(req: CanTxConfirmationRequest) -> CanTxApprovalDecision:
            seen_requests.append(req)
            if req.allow_session_grant:
                return CanTxApprovalDecision(
                    "approve_session_ids", "Session grant for diagnostic reads"
                )
            return CanTxApprovalDecision("approve_once", "Operator approved once")

        server, bridge, ctrl, cleared = self._build_server(confirmer=_approve_session_or_once)

        # 1) list_diagnostic_targets is pure read_only; bus TX tools are blocked in read_only mode.
        r_list = self._call(server, "list_diagnostic_targets", read_only=True)
        data_list = json.loads(r_list["result"]["content"][0]["text"])
        tids = [t["target_id"] for t in data_list["targets"]]
        self.assertIn("core.obd2.standard", tids)
        self.assertIn("mock.ecm", tids)
        self.assertIn("mock.abs", tids)

        r_read_ro = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=True)
        self.assertTrue(r_read_ro["result"]["isError"])
        r_ff_ro = self._call(
            server, "read_freeze_frame", {"target_id": "core.obd2.standard"}, read_only=True
        )
        self.assertTrue(r_ff_ro["result"]["isError"])

        # 2) read_dtcs (single module) prompts once with session grant, then reuses 0x7E0 grant.
        r_one = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=False)
        data_one = json.loads(r_one["result"]["content"][0]["text"])
        self.assertTrue(data_one["approved"])
        self.assertEqual(data_one["count"], 1)
        self.assertEqual(data_one["dtcs"][0]["code"], "P1089")
        self.assertEqual(
            data_one["dtcs"][0]["description"],
            "Valve Lift Position Sensor Circuit Bank 1",
        )
        self.assertEqual(len(seen_requests), 1)
        self.assertTrue(seen_requests[0].allow_session_grant)
        self.assertEqual(seen_requests[0].tx_ids, (0x7E0,))

        # Second read on same 0x7E0 target reuses session TX ID grant without re-prompting.
        r_one_again = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=False)
        self.assertEqual(json.loads(r_one_again["result"]["content"][0]["text"])["count"], 1)
        self.assertEqual(len(seen_requests), 1)

        # scan_all + target_id together is rejected cleanly.
        r_both = self._call(
            server, "read_dtcs", {"scan_all": True, "target_id": "mock.ecm"}, read_only=False
        )
        self.assertTrue(r_both["result"]["isError"])

        # 3) read_dtcs (scan_all=true) prompts for 0x740 and skips duplicate OBD-II 0x7E0.
        r_all = self._call(server, "read_dtcs", {"scan_all": True}, read_only=False)
        data_all = json.loads(r_all["result"]["content"][0]["text"])
        self.assertTrue(data_all["approved"])
        self.assertEqual(data_all["modules_scanned"], ["mock.ecm", "mock.abs"])
        self.assertEqual(data_all["modules_responded"], ["mock.ecm"])
        self.assertEqual(data_all["no_response"], ["mock.abs"])
        self.assertEqual(data_all["count"], 1)
        self.assertEqual(len(seen_requests), 2)

        # 4) read_freeze_frame reuses 0x7E0 session grant; unsupported target fails preflight.
        r_ff = self._call(
            server, "read_freeze_frame", {"target_id": "core.obd2.standard"}, read_only=False
        )
        data_ff = json.loads(r_ff["result"]["content"][0]["text"])
        self.assertTrue(data_ff["approved"])
        self.assertEqual(data_ff["dtc_code"], "P0300")
        self.assertEqual(data_ff["fields"][0]["value"], 1250.0)
        self.assertEqual(len(seen_requests), 2)

        r_ff_bad = self._call(
            server, "read_freeze_frame", {"target_id": "mock.ecm"}, read_only=False
        )
        self.assertTrue(r_ff_bad["result"]["isError"])

        # Invalid dtc_code is rejected before any bus TX.
        r_ff_bad_dtc = self._call(
            server,
            "read_freeze_frame",
            {"target_id": "core.obd2.standard", "dtc_code": "BOGUS"},
            read_only=False,
        )
        self.assertTrue(r_ff_bad_dtc["result"]["isError"])

        # UDS active session receives properly encoded J2012 raw_code (not 0).
        uds_conn = _DummyConn(
            TransportConfig(
                provider_id="mock-can", interface="can", channel="can0", listen_only=False
            )
        )
        uds_conn.open()
        uds_sess = _MockUdsFreezeSession(uds_conn)
        uds_sess.open()
        ctrl._protocol_sessions["uds_live"] = (uds_sess, None)
        try:
            r_uds_ff = self._call(
                server,
                "read_freeze_frame",
                {"target_id": "uds_live", "dtc_code": "P0300", "frame_number": 2},
                read_only=False,
            )
            data_uds_ff = json.loads(r_uds_ff["result"]["content"][0]["text"])
            self.assertTrue(data_uds_ff["approved"])
            self.assertEqual(uds_sess.ff_calls, [(0x0300, 2, True)])
        finally:
            ctrl._protocol_sessions.pop("uds_live", None)
            uds_sess.close()
            uds_conn.close()

        # 5) clear_dtcs is blocked in read_only mode, ALWAYS prompts, and never auto-grants.
        r_ro = self._call(
            server,
            "clear_dtcs",
            {"target_id": "mock.ecm", "rationale": "Clear after bench check"},
            read_only=True,
        )
        self.assertTrue(r_ro["result"]["isError"])
        self.assertEqual(cleared, [])

        pre_clear_prompts = len(seen_requests)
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
        self.assertEqual(len(seen_requests), pre_clear_prompts + 1)
        self.assertFalse(seen_requests[-1].allow_session_grant)

        # 6) Fail-closed when no confirmer is attached (both read_dtcs on new grant and clear_dtcs).
        bridge.can_tx_gate().revoke_session_grants()
        bridge.set_can_tx_confirmer(None)
        r_read_deny = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=False)
        data_read_deny = json.loads(r_read_deny["result"]["content"][0]["text"])
        self.assertFalse(data_read_deny["approved"])
        self.assertEqual(data_read_deny["dtcs"], [])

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
        r_flash = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=False)
        self.assertTrue(r_flash["result"]["isError"])
        bridge.set_flashing_active(False)

        # 8) Blocked while live CAN worker is active (clear_dtcs fails preflight BEFORE prompting).
        bridge.set_can_tx_confirmer(_approve_session_or_once)
        prompts_before_busy = len(seen_requests)
        ctrl.worker = _AliveWorkerStub()
        ctrl.player = None
        ctrl.demo_source = False
        try:
            r_busy_list = self._call(server, "list_diagnostic_targets", read_only=True)
            self.assertTrue(
                json.loads(r_busy_list["result"]["content"][0]["text"])["adapter"]["live_bus_busy"]
            )
            r_busy = self._call(server, "read_dtcs", {"target_id": "mock.ecm"}, read_only=False)
            self.assertTrue(r_busy["result"]["isError"])
            r_busy_clr = self._call(
                server,
                "clear_dtcs",
                {"target_id": "mock.ecm", "rationale": "Should block before prompt"},
                read_only=False,
            )
            self.assertTrue(r_busy_clr["result"]["isError"])
            self.assertEqual(len(seen_requests), prompts_before_busy)
        finally:
            ctrl.worker = None

    def test_mcp_scan_all_dual_bus_j2534_includes_kline_and_survives_can_only_dll(self):
        from nulz.mcp.tools_diagnostics_runtime import (
            _build_target_transport_config,
            _DiagAdapterInfo,
        )
        from nulz.transport.base import TransportError
        from nulz.transport.j2534_defs import (
            J2534_ERR_DEVICE_NOT_CONNECTED,
            J2534_ERR_NOT_SUPPORTED,
            J2534Error,
        )

        # Bitrate boundary alignment: 33_333 is valid CAN (not K-Line), 57_600 is K-Line (not CAN).
        can_tgt = DiagnosticTargetSpec(
            target_id="t.can", name="CAN", protocol_id="obd2", transport_hint="can"
        )
        kline_tgt = DiagnosticTargetSpec(
            target_id="t.kline", name="K-Line", protocol_id="mock_kline", transport_hint="kline"
        )
        sw_adapter = _DiagAdapterInfo("j2534", "can", "C:\\fake.dll", 33_333, False, "", 0)
        self.assertEqual(_build_target_transport_config(can_tgt, sw_adapter).bitrate, 33_333)
        self.assertEqual(_build_target_transport_config(kline_tgt, sw_adapter).bitrate, 10_400)
        kl_adapter = _DiagAdapterInfo("j2534", "can", "C:\\fake.dll", 57_600, False, "", 0)
        self.assertEqual(_build_target_transport_config(can_tgt, kl_adapter).bitrate, 500_000)

        server, _bridge, ctrl, cleared_log = self._build_server(
            confirmer=lambda _req: CanTxApprovalDecision("approve_session_ids", "ok")
        )
        opened_protos: list[str] = []
        kline_mode = ["ok"]

        class _DualBusTransport(TransportProvider):
            provider_id = "j2534"
            display_name = "Mock J2534 Dual-Bus"
            kind = "can"
            capabilities = TransportCapabilities(
                can_frames=True, isotp_native=True, kline_bytes=True
            )

            def open(self, config: TransportConfig) -> TransportConnection:
                opened_protos.append(config.protocol)
                if config.protocol in ("iso14230", "iso9141", "kline"):
                    if kline_mode[0] == "unsupported":
                        raise J2534Error("PassThruConnect", J2534_ERR_NOT_SUPPORTED)
                    if kline_mode[0] == "disconnect":
                        raise J2534Error("PassThruOpen", J2534_ERR_DEVICE_NOT_CONNECTED)
                return _DummyConn(config)

        class _DualProto(ProtocolProvider):
            protocol_id = "mock_kline"
            display_name = "Mock K-Line"
            capabilities = ProtocolCapabilities(read_dtc=True, clear_dtc=True)

            def create_session(self, connection: TransportConnection, **kwargs):
                del kwargs
                return _MockDiagSession(
                    connection,
                    protocol_id="mock_kline",
                    entries=[
                        DtcEntry(code="P0700", raw_code=0x0700, status="active", status_byte=0x80)
                    ],
                    cleared_log=cleared_log,
                    target_tag="tcm",
                )

        class _DualDiagExt(DiagnosticsExtensionProvider):
            provider_id = "mock.diag"
            display_name = "Mock Dual Diagnostics"

            def dtc_descriptions(self):
                return {"P1089": "Valve Lift", "P0700": "TCM Request"}

            def diagnostic_targets(self):
                return (
                    DiagnosticTargetSpec(
                        target_id="mock.ecm",
                        name="Mock ECM",
                        protocol_id="mock_ncs",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                        order=20,
                    ),
                    DiagnosticTargetSpec(
                        target_id="mock.tcm_kline",
                        name="Mock TCM (K-Line)",
                        protocol_id="mock_kline",
                        transport_hint="kline",
                        order=30,
                    ),
                )

        ctrl.transport_registry.register(_DualBusTransport())
        ctrl.protocol_registry.register(_DualProto())
        ctrl.plugin_host.diagnostics.register(_DualDiagExt(), replace=True)
        ctrl.transport_provider = "j2534"
        ctrl.transport_interface = "can"
        ctrl.pcan_channel = "C:\\fake.dll"

        # Dual-bus J2534 with interface="can" scans both CAN and K-Line targets.
        r_dual = self._call(server, "read_dtcs", {"scan_all": True}, read_only=False)
        data_dual = json.loads(r_dual["result"]["content"][0]["text"])
        self.assertEqual(data_dual["modules_scanned"], ["mock.ecm", "mock.tcm_kline"])
        self.assertEqual(data_dual["modules_responded"], ["mock.ecm", "mock.tcm_kline"])
        self.assertEqual([d["code"] for d in data_dual["dtcs"]], ["P1089", "P0700"])
        self.assertIn("iso14230", opened_protos)

        # CAN-only J2534 DLL failing PassThruConnect(ISO14230) with ERR_NOT_SUPPORTED
        # preserves CAN DTCs instead of aborting scan.
        kline_mode[0] = "unsupported"
        r_can_only = self._call(server, "read_dtcs", {"scan_all": True}, read_only=False)
        data_can_only = json.loads(r_can_only["result"]["content"][0]["text"])
        self.assertEqual(data_can_only["modules_responded"], ["mock.ecm"])
        self.assertEqual(data_can_only["no_response"], ["mock.tcm_kline"])
        self.assertEqual([d["code"] for d in data_can_only["dtcs"]], ["P1089"])

        # Fatal adapter disconnect mid-scan on second bus must surface as an error, not no_response.
        kline_mode[0] = "disconnect"
        r_disc = self._call(server, "read_dtcs", {"scan_all": True}, read_only=False)
        self.assertTrue(r_disc["result"]["isError"])
        self.assertIn("ERR_DEVICE_NOT_CONNECTED", r_disc["result"]["content"][0]["text"])

        # Single-bus per-target scan (iso15765) must surface fatal open errors on 2nd target.
        open_calls = [0]

        class _SingleBusFailSecond(TransportProvider):
            provider_id = "j2534"
            display_name = "Mock J2534 Single-Bus"
            kind = "can"
            capabilities = TransportCapabilities(can_frames=True, isotp_native=True)

            def open(self, config: TransportConfig) -> TransportConnection:
                open_calls[0] += 1
                if open_calls[0] >= 2:
                    raise TransportError("adapter unplugged mid-scan")
                return _DummyConn(config)

        class _TwoCanDiagExt(DiagnosticsExtensionProvider):
            provider_id = "mock.diag"
            display_name = "Mock Two CAN Targets"

            def diagnostic_targets(self):
                return (
                    DiagnosticTargetSpec(
                        target_id="mock.ecm",
                        name="Mock ECM",
                        protocol_id="mock_ncs",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x7E0, "rx_id": 0x7E8},
                        order=20,
                    ),
                    DiagnosticTargetSpec(
                        target_id="mock.abs",
                        name="Mock ABS",
                        protocol_id="mock_ncs",
                        transport_hint="can",
                        protocol_options={"tx_id": 0x7B0, "rx_id": 0x7B8},
                        order=30,
                    ),
                )

        ctrl.transport_registry.register(_SingleBusFailSecond())
        ctrl.plugin_host.diagnostics.register(_TwoCanDiagExt(), replace=True)
        ctrl.transport_interface = "iso15765"
        r_mid = self._call(server, "read_dtcs", {"scan_all": True}, read_only=False)
        self.assertTrue(r_mid["result"]["isError"])
        self.assertIn("adapter unplugged mid-scan", r_mid["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
