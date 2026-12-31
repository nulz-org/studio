"""Unit tests for isolated per-session runtime state, parallel turns, and bus arbitration."""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.request import Request, urlopen

import pytest

from nulz.agent import (
    ChatAgent,
    EngineConfig,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    SessionStore,
    UiAttachment,
)
from nulz.agent.engine import ToolPermissionRequest
from nulz.agent.live_turn_buffer import LiveTurnBuffer
from nulz.agent.types import (
    AgentEvent,
    ModelCatalog,
    ModelOption,
    QuestionRequest,
    ToolActivityRecord,
)
from nulz.controller import DashboardController
from nulz.diagnostics import BUILTIN_OBD2_TARGET
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    HeadlessWorkbenchBridge,
)
from nulz.mcp.bus_arbiter import CanTxGate, acquire_bus_access, get_bus_arbiter
from nulz.mcp.errors import McpToolError
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.mcp.tools_diagnostics_runtime import (
    _recheck_bus_ready_after_acquire,
    _snapshot_diagnostics_context,
)
from nulz.protocols.base import (
    DtcEntry,
    ProtocolProvider,
    ProtocolRegistry,
    ProtocolSample,
    ProtocolSession,
)
from nulz.settings import AgentSettings
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
    TransportRegistry,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _post_agent_mcp(url: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    req = Request(  # noqa: S310
        url,
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        ).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urlopen(req, timeout=10.0) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


class _GatedParallelEngine:
    """Engine double that exposes per-instance synchronization gates for concurrency tests."""

    engine_name = "codex"

    def __init__(
        self,
        instance_id: int,
        behavior: Callable[
            [_GatedParallelEngine, EngineConfig, EngineTurnRequest, EngineTurnCallbacks],
            EngineTurnResult,
        ],
    ) -> None:
        self.instance_id = instance_id
        self._behavior = behavior
        self.cancel_count = 0
        self.closed = False
        self.cancel_event = threading.Event()

    def list_models(self, config: EngineConfig) -> ModelCatalog:
        del config
        return ModelCatalog(
            engine="codex", models=(ModelOption(id="m1", name="M1"),), default_model="m1"
        )

    def run_turn(
        self,
        config: EngineConfig,
        request: EngineTurnRequest,
        callbacks: EngineTurnCallbacks | None = None,
    ) -> EngineTurnResult:
        self.cancel_event.clear()
        return self._behavior(self, config, request, callbacks or EngineTurnCallbacks())

    def compact(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def cancel(self) -> None:
        self.cancel_count += 1
        self.cancel_event.set()

    def close(self) -> None:
        self.closed = True


def _make_agent_harness(
    tmp_path: Path,
    engine_factory: Any,
    *,
    bridge_kwargs: dict[str, Any] | None = None,
) -> tuple[
    DashboardController, HeadlessWorkbenchBridge, DashboardMcpServer, SessionStore, ChatAgent
]:
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex", model="gpt-5-codex"))
    bridge = HeadlessWorkbenchBridge(ctrl, **(bridge_kwargs or {}))
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start(port=0)
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(server, store=store, engine_factory=engine_factory)
    return ctrl, bridge, server, store, agent


def _wait_until(predicate: Any, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "Timed out waiting for condition"


def test_parallel_sessions_execute_concurrently_with_strict_event_isolation(tmp_path: Path) -> None:
    """Two sessions execute truly in parallel with separate engines, snapshots, and event IDs."""
    a_entered = threading.Event()
    b_entered = threading.Event()
    release_a = threading.Event()
    release_b = threading.Event()
    created_engines: list[_GatedParallelEngine] = []
    engine_ids_by_tag: dict[str, int] = {}

    def _behavior(
        eng: _GatedParallelEngine,
        _cfg: EngineConfig,
        req: EngineTurnRequest,
        cb: EngineTurnCallbacks,
    ) -> EngineTurnResult:
        if "TASK_ALPHA" in req.prompt:
            engine_ids_by_tag["A"] = eng.instance_id
            cb.on_thinking_delta("Alpha thinking step 1")
            cb.on_text_delta("Alpha partial ")
            a_entered.set()
            assert release_a.wait(timeout=5.0)
            cb.on_text_delta("reply done")
            return EngineTurnResult(
                text="Alpha partial reply done",
                thinking="Alpha thinking step 1",
                thread_id="thr-A",
            )
        engine_ids_by_tag["B"] = eng.instance_id
        cb.on_thinking_delta("Beta thinking step 1")
        cb.on_text_delta("Beta partial ")
        b_entered.set()
        assert release_b.wait(timeout=5.0)
        cb.on_text_delta("reply done")
        return EngineTurnResult(
            text="Beta partial reply done",
            thinking="Beta thinking step 1",
            thread_id="thr-B",
        )

    def _factory(_name: str) -> _GatedParallelEngine:
        eng = _GatedParallelEngine(len(created_engines) + 1, _behavior)
        created_engines.append(eng)
        return eng

    ctrl, _bridge, server, store, agent = _make_agent_harness(tmp_path, _factory)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    try:
        sid_a = agent.active_session_id
        agent.rename_session(sid_a, "Alpha")

        res_a = agent.send_message("TASK_ALPHA inspect knock")
        assert res_a["accepted"] is True
        assert a_entered.wait(timeout=5.0)

        # Creating Session B must NOT stop Session A!
        sid_b = agent.create_session(title="Beta").id
        assert agent.active_session_id == sid_b
        assert agent.session_status(sid_a) == "running"
        assert agent.session_status(sid_b) == "idle"
        assert agent.is_busy is False

        # Start Session B concurrently while Session A is still in flight.
        res_b = agent.send_message("TASK_BETA inspect fuel")
        assert res_b["accepted"] is True
        assert b_entered.wait(timeout=5.0)

        # Both sessions run simultaneously on distinct engine instances.
        assert engine_ids_by_tag["A"] != engine_ids_by_tag["B"]
        statuses = agent.session_statuses()
        assert statuses[sid_a].status == "running"
        assert statuses[sid_b].status == "running"

        # Atomic view snapshots isolate in-flight buffers per session.
        snap_a = agent.session_view_snapshot(sid_a)
        snap_b = agent.session_view_snapshot(sid_b)
        assert snap_a.live_turn_active is True
        assert snap_b.live_turn_active is True
        assert snap_a.live_parts == (
            {"type": "thinking", "text": "Alpha thinking step 1"},
            {"type": "text", "text": "Alpha partial "},
        )
        assert snap_b.live_parts == (
            {"type": "thinking", "text": "Beta thinking step 1"},
            {"type": "text", "text": "Beta partial "},
        )

        # Switch active session back to A while both finish.
        agent.select_session(sid_a)
        release_b.set()
        release_a.set()
        _wait_until(
            lambda: agent.session_status(sid_a) == "idle" and agent.session_status(sid_b) == "idle"
        )

        # Every emitted delta/thinking/message event is strictly stamped with its originating ID.
        a_deltas = "".join(
            e.payload["delta"] for e in events if e.session_id == sid_a and e.kind == "text_delta"
        )
        b_deltas = "".join(
            e.payload["delta"] for e in events if e.session_id == sid_b and e.kind == "text_delta"
        )
        assert a_deltas == "Alpha partial reply done"
        assert b_deltas == "Beta partial reply done"

        # Sequence numbers are strictly monotonic per session.
        for sid in (sid_a, sid_b):
            seqs = [e.seq for e in events if e.session_id == sid and e.seq > 0]
            assert seqs == sorted(seqs)
            assert len(seqs) == len(set(seqs))

        # Persisted messages are completely isolated.
        a_asst = [m for m in store.load_messages(sid_a) if m.role == "assistant"]
        b_asst = [m for m in store.load_messages(sid_b) if m.role == "assistant"]
        assert a_asst[-1].text == "Alpha partial reply done"
        assert b_asst[-1].text == "Beta partial reply done"
    finally:
        release_a.set()
        release_b.set()
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)


def test_stop_and_delete_isolate_target_session_without_disrupting_peer(tmp_path: Path) -> None:
    """Stopping or deleting one running session never cancels or corrupts a parallel session."""
    a_entered = threading.Event()
    b_entered = threading.Event()
    release_b = threading.Event()
    engines: list[_GatedParallelEngine] = []

    def _behavior(
        eng: _GatedParallelEngine,
        _cfg: EngineConfig,
        req: EngineTurnRequest,
        cb: EngineTurnCallbacks,
    ) -> EngineTurnResult:
        if "HOLD_A" in req.prompt:
            a_entered.set()
            while not eng.cancel_event.is_set() and not (
                req.is_cancelled is not None and req.is_cancelled()
            ):
                time.sleep(0.01)
            return EngineTurnResult(text="", stopped=True)
        b_entered.set()
        assert release_b.wait(timeout=5.0)
        cb.on_text_delta("B survived")
        return EngineTurnResult(text="B survived", thread_id="thr-B")

    def _factory(_name: str) -> _GatedParallelEngine:
        eng = _GatedParallelEngine(len(engines) + 1, _behavior)
        engines.append(eng)
        return eng

    ctrl, _bridge, server, store, agent = _make_agent_harness(tmp_path, _factory)
    try:
        sid_a = agent.active_session_id
        agent.send_message("HOLD_A first")
        assert a_entered.wait(timeout=5.0)
        # Queue a follow-up in Session A.
        queued_a = agent.send_message("HOLD_A queued", session_id=sid_a)
        assert queued_a["queued"] is True

        sid_b = agent.create_session(title="Session B").id
        agent.send_message("RUN_B parallel")
        assert b_entered.wait(timeout=5.0)

        # Stop ONLY Session A.
        agent.stop(session_id=sid_a)
        _wait_until(lambda: agent.session_status(sid_a) == "idle")
        assert agent.session_status(sid_b) == "running"
        items_a, paused_a = agent.queue_snapshot(session_id=sid_a)
        assert len(items_a) == 1 and paused_a is True
        assert engines[0].cancel_count == 1
        assert engines[1].cancel_count == 0

        # Start Session A again, then DELETE Session A while running in background.
        a_entered.clear()
        agent.send_message("HOLD_A second", session_id=sid_a)
        assert a_entered.wait(timeout=5.0)
        assert agent.delete_session(sid_a) is True
        assert not store.session_dir(sid_a).exists()

        # Session B finishes cleanly and Session A's deleted directory stays deleted.
        release_b.set()
        _wait_until(lambda: agent.session_status(sid_b) == "idle")
        time.sleep(0.05)
        assert not store.session_dir(sid_a).exists()
        b_msgs = [m for m in store.load_messages(sid_b) if m.role == "assistant"]
        assert b_msgs and b_msgs[-1].text == "B survived"
    finally:
        release_b.set()
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)


def test_mcp_chat_tools_route_by_grant_session_id_while_viewing_other_session(
    tmp_path: Path,
) -> None:
    """Background session MCP calls (attachments, agreements, title, question) target itself."""
    a_ready = threading.Event()
    a_continue = threading.Event()
    tool_outputs: dict[str, Any] = {}

    def _behavior(
        _eng: _GatedParallelEngine,
        _cfg: EngineConfig,
        req: EngineTurnRequest,
        cb: EngineTurnCallbacks,
    ) -> EngineTurnResult:
        ep = req.mcp_servers[0]
        a_ready.set()
        assert a_continue.wait(timeout=5.0)
        tool_outputs["att"] = _post_agent_mcp(
            ep.url, ep.bearer_token, "read_chat_attachment", {"attachment_id": "att-a"}
        )
        tool_outputs["agr"] = _post_agent_mcp(
            ep.url,
            ep.bearer_token,
            "manage_session_agreements",
            {"action": "create", "title": "Session A Rule", "detail": "Stay under 12.0 AFR"},
        )
        tool_outputs["title"] = _post_agent_mcp(
            ep.url, ep.bearer_token, "set_session_title", {"title": "Knock Audit A"}
        )
        tool_outputs["question"] = _post_agent_mcp(
            ep.url,
            ep.bearer_token,
            "ask_user_question",
            {
                "title": "Confirm step",
                "questions": [{"question": "Retard step?", "header": "step", "options": ["-1"]}],
            },
        )
        cb.on_text_delta("Session A complete")
        return EngineTurnResult(text="Session A complete", thread_id="thr-A")

    ctrl, _bridge, server, store, agent = _make_agent_harness(
        tmp_path, lambda _n: _GatedParallelEngine(1, _behavior)
    )
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    try:
        sid_a = agent.active_session_id
        aid, _path, mime, sz = store.store_asset_bytes(
            sid_a, b"ALPHA_CSV_DATA\n", filename="alpha.csv", mime_type="text/csv"
        )
        att_a = UiAttachment(
            id="att-a",
            kind="file",
            label="alpha.csv",
            dedupe_key="file:alpha.csv",
            asset_id=aid,
            mime_type=mime,
            size_bytes=sz,
        )

        # Start Session A with attachment, then immediately switch UI active session to Session B.
        agent.send_message("Inspect alpha.csv", attachments=(att_a,))
        assert a_ready.wait(timeout=5.0)
        sid_b = agent.create_session(title="Session B").id
        assert agent.active_session_id == sid_b

        # Let Session A execute all 4 chat MCP tools while Session B is active!
        a_continue.set()
        _wait_until(lambda: any(e.kind == "question_asked" for e in events))

        q_event = next(e for e in events if e.kind == "question_asked")
        assert q_event.session_id == sid_a
        assert agent.session_status(sid_a) == "waiting_question"
        assert agent.session_status(sid_b) == "idle"
        assert agent.is_waiting_for_user(sid_a) is True
        assert agent.is_waiting_for_user(sid_b) is False

        # Snapshot of A has pending question; snapshot of B has none.
        assert len(agent.session_view_snapshot(sid_a).pending_questions) == 1
        assert agent.session_view_snapshot(sid_b).pending_questions == ()

        # Resolve question while still viewing Session B.
        req_id = q_event.payload["request_id"]
        assert agent.submit_question_answer(req_id, {"step": "-1"}) is True
        _wait_until(lambda: agent.session_status(sid_a) == "idle")

        # Verify Session A's attachment, agreement, title, and Q&A all landed on Session A ONLY.
        att_doc = json.loads(tool_outputs["att"]["result"]["content"][0]["text"])
        assert "ALPHA_CSV_DATA" in att_doc["text"]
        meta_a = store.load_metadata(sid_a)
        meta_b = store.load_metadata(sid_b)
        assert meta_a.title == "Knock Audit A"
        assert meta_b.title == "Session B"
        assert [a.title for a in meta_a.agreements] == ["Session A Rule"]
        assert meta_b.agreements == []
        a_asst = [m for m in store.load_messages(sid_a) if m.role == "assistant"][-1]
        assert any(p.get("type") == "question_answer" for p in a_asst.parts)
        assert store.load_messages(sid_b) == []
    finally:
        a_continue.set()
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)


def test_per_session_permissions_and_can_tx_confirmations_and_grants_isolated(
    tmp_path: Path,
) -> None:
    """Tool permissions and CAN TX confirmations/grants are isolated per session."""
    ctrl, bridge, server, _store, agent = _make_agent_harness(
        tmp_path, lambda _n: _GatedParallelEngine(1, lambda *a: EngineTurnResult(text="ok"))
    )
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    agent.set_interactive_permissions(True)
    try:
        sid_a = agent.active_session_id
        sid_b = agent.create_session(title="Session B").id

        # 1. Tool permission in Session A while viewing Session B.
        perm_result: list[Any] = []
        perm_req = ToolPermissionRequest(
            tool_name="run_shell", server_name="", kind="execute", title="run_shell"
        )
        t_perm = threading.Thread(
            target=lambda: perm_result.append(
                agent.request_tool_permission(sid_a, perm_req, timeout_s=5.0)
            ),
            daemon=True,
        )
        t_perm.start()
        _wait_until(lambda: any(e.kind == "permission_asked" for e in events))
        p_ev = next(e for e in events if e.kind == "permission_asked")
        assert p_ev.session_id == sid_a
        assert agent.session_status(sid_a) == "waiting_question"
        assert agent.session_status(sid_b) == "idle"
        assert len(agent.session_view_snapshot(sid_a).pending_permissions) == 1
        assert agent.session_view_snapshot(sid_b).pending_permissions == ()

        # 2. Inline CAN TX confirmation in Session B concurrently with Session A's permission.
        tx_req = CanTxConfirmationRequest(
            kind="send_frames",
            action="send_can_frames",
            rationale="UDS VIN probe",
            interface="virtual:vcan0",
            bitrate=500_000,
            ack_mode=True,
            frames=(CanTxFrameSpec(0x7E0, bytes.fromhex("03 22 F1 90 00 00 00 00")),),
            tx_ids=(0x7E0,),
            allow_session_grant=True,
            source_generation=1,
        )
        tx_result: list[Any] = []
        t_tx = threading.Thread(
            target=lambda: tx_result.append(
                bridge.can_tx_gate().evaluate(
                    tx_req,
                    confirmer=lambda r: agent.request_can_tx_confirmation(sid_b, r, timeout_s=5.0),
                    session_id=sid_b,
                )
            ),
            daemon=True,
        )
        t_tx.start()
        _wait_until(lambda: any(e.kind == "can_tx_confirm_asked" for e in events))
        tx_ev = next(e for e in events if e.kind == "can_tx_confirm_asked")
        assert tx_ev.session_id == sid_b
        assert agent.session_status(sid_b) == "waiting_can_tx"
        assert agent.is_waiting_for_user(sid_b) is True
        assert len(agent.session_view_snapshot(sid_b).pending_can_tx) == 1
        assert agent.session_view_snapshot(sid_a).pending_can_tx == ()

        # Approve both in their respective sessions.
        assert agent.submit_tool_permission(p_ev.payload["request_id"], "allow_once") is True
        assert (
            agent.submit_can_tx_decision(
                tx_ev.payload["request_id"], CanTxApprovalDecision("approve_session_ids")
            )
            is True
        )
        t_perm.join(timeout=5.0)
        t_tx.join(timeout=5.0)
        assert perm_result[0].allowed is True
        assert tx_result[0][0] is True

        # Session B's 0x7E0 grant auto-approves Session B, but NOT Session A!
        ok_b, _d_b, used_b = bridge.can_tx_gate().evaluate(tx_req, confirmer=None, session_id=sid_b)
        ok_a, _d_a, used_a = bridge.can_tx_gate().evaluate(tx_req, confirmer=None, session_id=sid_a)
        assert ok_b is True and used_b is True
        assert ok_a is False and used_a is False

        # Deleting Session B revokes Session B's CAN TX grants cleanly.
        agent.delete_session(sid_b)
        assert bridge.can_tx_gate().granted_tx_ids(session_id=sid_b) == ()
    finally:
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)


class _RaceDetectingCanConn(TransportConnection):
    """Fake transport that raises RuntimeError if opened concurrently by two threads."""

    def __init__(self, tracker: dict[str, Any]) -> None:
        super().__init__(TransportConfig(provider_id="mock", interface="can", channel="0"))
        self._tracker = tracker
        self._opened = False

    @property
    def is_open(self) -> bool:
        return self._opened

    def open(self) -> None:
        with self._tracker["lock"]:
            self._tracker["in_use"] += 1
            self._tracker["max_concurrent"] = max(
                self._tracker["max_concurrent"], self._tracker["in_use"]
            )
            if self._tracker["in_use"] > 1:
                self._tracker["race_errors"].append("concurrent adapter open")
                raise RuntimeError("Adapter already open by another caller!")
        self._opened = True

    def close(self) -> None:
        if self._opened:
            self._opened = False
            with self._tracker["lock"]:
                self._tracker["in_use"] -= 1


class _RaceDetectingProvider(TransportProvider):
    provider_id = "mock"
    display_name = "Mock Race-Detecting Adapter"
    capabilities = TransportCapabilities(can_frames=True, isotp_native=False)

    def __init__(self, tracker: dict[str, Any]) -> None:
        self._tracker = tracker

    def discover(self) -> list[Any]:
        return []

    def open(self, config: TransportConfig) -> TransportConnection:
        del config
        conn = _RaceDetectingCanConn(self._tracker)
        conn.open()
        return conn


class _SlowObdSession(ProtocolSession):
    protocol_id = "obd2"

    def __init__(self, conn: TransportConnection) -> None:
        self.connection = conn
        self._open = True

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def available_parameters(self) -> tuple[Any, ...]:
        return ()

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id="obd2", timestamp=0.0, values={})

    def read_dtcs(self, **_kwargs: Any) -> list[DtcEntry]:
        time.sleep(0.08)
        return [DtcEntry(code="P0300", raw_code=0x0300, status="confirmed")]


class _SlowObdProvider(ProtocolProvider):
    protocol_id = "obd2"
    display_name = "Slow OBD2"

    def create_session(self, connection: TransportConnection, **options: Any) -> ProtocolSession:
        del options
        return _SlowObdSession(connection)


def test_concurrent_bus_tools_serialize_safely_while_read_tools_run_in_parallel(
    tmp_path: Path,
) -> None:
    """Concurrent read_dtcs serialize with zero adapter races while read tools overlap."""
    tracker: dict[str, Any] = {
        "lock": threading.Lock(),
        "in_use": 0,
        "max_concurrent": 0,
        "race_errors": [],
    }
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    treg = TransportRegistry()
    treg.register(_RaceDetectingProvider(tracker))
    preg = ProtocolRegistry()
    preg.register(_SlowObdProvider())
    ctrl.transport_registry = treg
    ctrl.protocol_registry = preg
    ctrl.transport_provider = "mock"
    ctrl.transport_interface = "can"
    ctrl.pcan_channel = "0"
    ctrl.bitrate = 500_000

    bridge = HeadlessWorkbenchBridge(
        ctrl,
        can_tx_confirmer=lambda _req: CanTxApprovalDecision("approve_once"),
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    url = server.start(port=0)
    grant_a = server.grants.issue_connection("sess-bus-a")
    grant_b = server.grants.issue_connection("sess-bus-b")
    deact_a = grant_a.activate()
    deact_b = grant_b.activate()
    try:
        # 1. Two concurrent read_dtcs calls from two sessions serialize cleanly (zero adapter race).
        results: dict[str, dict[str, Any]] = {}
        errors: list[BaseException] = []
        start_barrier = threading.Barrier(2)

        def _call_read_dtcs(label: str, token: str) -> None:
            try:
                start_barrier.wait(timeout=5.0)
                results[label] = _post_agent_mcp(
                    f"{url}/agent-mcp/dashboard",
                    token,
                    "read_dtcs",
                    {"target_id": BUILTIN_OBD2_TARGET.target_id, "rationale": f"scan {label}"},
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_call_read_dtcs, args=("A", grant_a.token), daemon=True)
        t2 = threading.Thread(target=_call_read_dtcs, args=("B", grant_b.token), daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors, errors
        assert tracker["race_errors"] == []
        assert tracker["max_concurrent"] == 1
        for key in ("A", "B"):
            assert results[key]["result"]["isError"] is False, results[key]
            doc = json.loads(results[key]["result"]["content"][0]["text"])
            assert doc["approved"] is True
            assert doc["count"] == 1
            assert doc["dtcs"][0]["code"] == "P0300"

        # 2. Bounded timeout yields clean conflict error rather than hanging or crashing.
        arbiter = get_bus_arbiter(bridge)
        held = threading.Event()
        release = threading.Event()

        def _hold_bus() -> None:
            with acquire_bus_access(bridge, "send_can_frames", session_id="sess-bus-a"):
                held.set()
                release.wait(timeout=5.0)

        holder_t = threading.Thread(target=_hold_bus, daemon=True)
        holder_t.start()
        assert held.wait(timeout=5.0)
        try:
            with (
                pytest.raises(McpToolError, match="Vehicle bus/adapter is busy"),
                arbiter.acquire("read_dtcs", session_id="sess-bus-b", timeout_s=0.05),
            ):
                pass
            # Non-bus MCP calls (workspace / channels) STILL proceed immediately while bus is held!
            ws_res = _post_agent_mcp(
                f"{url}/agent-mcp/dashboard", grant_b.token, "get_workspace", {}
            )
            assert ws_res["result"]["isError"] is False
        finally:
            release.set()
            holder_t.join(timeout=5.0)
    finally:
        deact_a()
        deact_b()
        server.stop()
        ctrl.close(timeout=5.0)


def test_review_hardening_tombstones_cross_session_mcp_guard_epochs_and_buffer(
    tmp_path: Path,
) -> None:
    """Verify deleted-session tombstones, MCP session spoofing guard, epochs, and buffer upsert."""
    ctrl, bridge, server, store, agent = _make_agent_harness(
        tmp_path, lambda _n: _GatedParallelEngine(1, lambda *a: EngineTurnResult(text="ok"))
    )
    agent.set_interactive_permissions(True)
    try:
        sid_a = agent.active_session_id
        sid_b = agent.create_session(title="Session B").id

        # 1. Cross-session session_id spoofing over /agent-mcp/* is rejected.
        url = server.base_url
        assert url is not None
        grant_a = agent.require_session_grant(sid_a)
        deact_a = grant_a.activate()
        try:
            spoof = _post_agent_mcp(
                f"{url}/agent-mcp/dashboard",
                grant_a.token,
                "set_session_title",
                {"session_id": sid_b, "title": "Hijacked"},
            )
            assert spoof["result"]["isError"] is True
            assert store.load_metadata(sid_b).title == "Session B"

            # 2. control_can_connection(action="status") returns ONLY caller session's TX IDs.
            tx_req_a = CanTxConfirmationRequest(
                kind="send_frames",
                action="send_can_frames",
                rationale="A",
                interface="virtual:vcan0",
                bitrate=500_000,
                ack_mode=True,
                frames=(CanTxFrameSpec(0x7E0, bytes(8)),),
                tx_ids=(0x7E0,),
                allow_session_grant=True,
                source_generation=1,
            )
            tx_req_b = CanTxConfirmationRequest(
                kind="send_frames",
                action="send_can_frames",
                rationale="B",
                interface="virtual:vcan0",
                bitrate=500_000,
                ack_mode=True,
                frames=(CanTxFrameSpec(0x7E1, bytes(8)),),
                tx_ids=(0x7E1,),
                allow_session_grant=True,
                source_generation=1,
            )
            gate = bridge.can_tx_gate()
            gate.evaluate(
                tx_req_a,
                lambda _r: CanTxApprovalDecision("approve_session_ids"),
                session_id=sid_a,
            )
            gate.evaluate(
                tx_req_b,
                lambda _r: CanTxApprovalDecision("approve_session_ids"),
                session_id=sid_b,
            )
            st_res = _post_agent_mcp(
                f"{url}/agent-mcp/dashboard",
                grant_a.token,
                "control_can_connection",
                {"action": "status"},
            )
            assert st_res["result"]["isError"] is False
            st_doc = json.loads(st_res["result"]["content"][0]["text"])
            assert st_doc["granted_tx_ids"] == ["0x7E0"]
        finally:
            deact_a()

        # 3. CanTxGate isolates per-session revocation epochs during concurrent confirmation.
        iso_gate = CanTxGate()
        confirm_entered = threading.Event()
        confirm_release = threading.Event()

        def _slow_confirm(_r: CanTxConfirmationRequest) -> CanTxApprovalDecision:
            confirm_entered.set()
            assert confirm_release.wait(timeout=5.0)
            return CanTxApprovalDecision("approve_session_ids")

        eval_box: list[tuple[bool, str, bool]] = []
        t_eval = threading.Thread(
            target=lambda: eval_box.append(
                iso_gate.evaluate(tx_req_a, _slow_confirm, session_id=sid_a)
            ),
            daemon=True,
        )
        t_eval.start()
        assert confirm_entered.wait(timeout=5.0)
        # Revoking Session B must NOT cancel Session A's pending session grant!
        iso_gate.revoke_session_grants(session_id=sid_b)
        confirm_release.set()
        t_eval.join(timeout=5.0)
        assert eval_box and eval_box[0][0] is True
        assert iso_gate.granted_tx_ids(session_id=sid_a) == (0x7E0,)

        # 4. Deleted session tombstone prevents resurrection & immediately rejects wait gates.
        agent.delete_session(sid_a)
        assert agent.is_session_deleted(sid_a) is True
        with pytest.raises(FileNotFoundError):
            agent.runtime_hub.ensure(sid_a)
        assert (
            agent.runtime_hub.on_question_asked(
                sid_a, QuestionRequest(request_id="q-del", questions=())
            )
            is False
        )
        perm_dec = agent.request_tool_permission(
            sid_a, ToolPermissionRequest(tool_name="run_shell", kind="execute", title="run_shell")
        )
        assert perm_dec.allowed is False
        tx_dec = agent.request_can_tx_confirmation(sid_a, tx_req_a, timeout_s=1.0)
        assert tx_dec.decision == "deny"
        assert agent.runtime_hub.get(sid_a) is None

        # 5. LiveTurnBuffer matches call_id across text and ignores late running after terminal.
        buf = LiveTurnBuffer()
        buf.begin()
        buf.upsert_tool_activity(
            ToolActivityRecord(tool="t", label="t", status="running", call_id="c1")
        )
        buf.append_text("partial text")
        buf.upsert_tool_activity(
            ToolActivityRecord(tool="t", label="t", status="done", call_id="c1")
        )
        buf.upsert_tool_activity(
            ToolActivityRecord(tool="t", label="t", status="running", call_id="c1")
        )
        _active, parts = buf.snapshot()
        tool_parts = [p for p in parts if p.get("type") == "tool"]
        assert len(tool_parts) == 1
        assert tool_parts[0]["activity"]["status"] == "done"

        # 6. Diagnostics recheck detects adapter source_generation drift via bridge.invoke().
        snap = _snapshot_diagnostics_context(bridge)
        ctrl.generation += 1
        with pytest.raises(McpToolError, match="adapter state changed"):
            _recheck_bus_ready_after_acquire(snap)
    finally:
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)
