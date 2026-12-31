"""Per-session runtime state, live-turn buffer, and SessionRuntimeHub for ChatAgent."""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz.agent.chat_permissions import build_question_resolved_part
from nulz.agent.chat_queue import ChatQueue, EngineFactory, EventListener
from nulz.agent.live_turn_buffer import LiveTurnBuffer
from nulz.agent.types import (
    AgentEvent,
    AgentEventKind,
    AgentTurnStatus,
    ChatMessage,
    QuestionRequest,
    QuestionResponse,
    QueuedMessage,
    SessionMetadata,
    ToolActivityRecord,
    new_agent_id,
)
from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.agent.engine import AgentEngine, ToolPermissionRequest
    from nulz.agent.session_store import SessionStore
    from nulz.mcp.grants import AgentGrants, ConnectionGrant

_logger = logging.getLogger(__name__)

WAITING_STATUSES: frozenset[AgentTurnStatus] = frozenset({"waiting_question", "waiting_can_tx"})
BUSY_STATUSES: frozenset[AgentTurnStatus] = frozenset(
    {"running", "waiting_question", "waiting_can_tx", "compacting", "stopping"}
)


def _safe_call(label: str, fn: Callable[[], object]) -> None:
    try:
        fn()
    except Exception:
        _logger.debug("Ignoring %s error", label, exc_info=True)


@dataclass
class PendingCanTxRequest:
    """In-flight operator CAN TX confirmation owned by a specific agent session."""

    request_id: str
    session_id: str
    request: CanTxConfirmationRequest
    event: threading.Event = field(default_factory=threading.Event)
    decision_box: list[CanTxApprovalDecision] = field(default_factory=list)

    def to_event_payload(self) -> dict[str, Any]:
        payload = self.request.to_dict()
        payload["request_id"] = self.request_id
        return payload


@dataclass
class SessionRuntime:
    """Isolated runtime state for a single embedded agent chat session."""

    session_id: str
    grant: ConnectionGrant
    lock: threading.Lock = field(default_factory=threading.Lock)
    status: AgentTurnStatus = "idle"
    status_detail: str = ""
    status_before_wait: AgentTurnStatus = "idle"
    engine_name: str = ""
    engine: AgentEngine | None = None
    worker: threading.Thread | None = None
    cancel_requested: threading.Event = field(default_factory=threading.Event)
    queue: ChatQueue = field(default_factory=ChatQueue)
    live_turn: LiveTurnBuffer = field(default_factory=LiveTurnBuffer)
    pending_questions: dict[str, QuestionRequest] = field(default_factory=dict)
    pending_can_tx: dict[str, PendingCanTxRequest] = field(default_factory=dict)
    qa_recorder: Callable[[dict[str, Any]], None] | None = None
    event_seq: int = 0
    pending_dispatch: deque[AgentEvent] = field(default_factory=deque)
    dispatch_lock: threading.RLock = field(default_factory=threading.RLock)
    dispatch_owner_tid: int = 0
    deleted: bool = False

    def make_event_unlocked(
        self,
        kind: AgentEventKind,
        payload: dict[str, Any] | None = None,
    ) -> AgentEvent:
        """Advance monotonic sequence, enqueue for FIFO dispatch, and return AgentEvent."""
        self.event_seq += 1
        event = AgentEvent(
            kind=kind,
            session_id=self.session_id,
            payload=dict(payload or {}),
            seq=self.event_seq,
        )
        self.pending_dispatch.append(event)
        return event


@dataclass(frozen=True)
class SessionStatusSummary:
    """Lightweight status snapshot for one session (used by UI selector & chrome)."""

    session_id: str
    status: AgentTurnStatus
    detail: str = ""
    queued_count: int = 0
    waiting_for_user: bool = False


@dataclass(frozen=True)
class SessionViewSnapshot:
    """Atomic per-session state snapshot used to render/restore AgentChatDock cleanly."""

    session_id: str
    metadata: SessionMetadata
    messages: tuple[ChatMessage, ...]
    status: AgentTurnStatus
    status_detail: str
    live_turn_active: bool
    live_parts: tuple[dict[str, Any], ...]
    queued_items: tuple[QueuedMessage, ...]
    queue_paused: bool
    pending_questions: tuple[dict[str, Any], ...]
    pending_permissions: tuple[dict[str, Any], ...]
    pending_can_tx: tuple[dict[str, Any], ...]
    event_seq: int


class SessionRuntimeHub:
    """Thread-safe registry and state coordinator for all per-session ``SessionRuntime``s.

    Lock hierarchy (strictly acyclic):
    ``self._lock`` (released before acquiring) -> ``rt.lock`` -> leaf locks
    (``SessionStore._lock``, ``ChatQueue._lock``, ``ToolPermissionGate._lock``).
    Event listeners are always invoked with zero locks held.
    """

    def __init__(
        self,
        *,
        store: SessionStore,
        grants: AgentGrants,
        engine_factory: EngineFactory,
        is_waiting_permission: Callable[[str], bool],
        pending_permissions: Callable[[str], list[dict[str, Any]]],
    ) -> None:
        self._store = store
        self._grants = grants
        self._engine_factory = engine_factory
        self._is_waiting_permission = is_waiting_permission
        self._pending_permissions = pending_permissions
        self._lock = threading.Lock()
        self._runtimes: dict[str, SessionRuntime] = {}
        self._deleted_sessions: set[str] = set()
        self._listeners: list[EventListener] = []
        self._closing_threads: list[threading.Thread] = []

    def get(self, session_id: str) -> SessionRuntime | None:
        with self._lock:
            if session_id in self._deleted_sessions:
                return None
            return self._runtimes.get(session_id)

    def ensure(self, session_id: str) -> SessionRuntime:
        with self._lock:
            if session_id in self._deleted_sessions:
                raise FileNotFoundError(f"Session {session_id!r} has been deleted.")
            rt = self._runtimes.get(session_id)
            if rt is None:
                rt = SessionRuntime(
                    session_id=session_id,
                    grant=self._grants.issue_connection(session_id),
                )
                self._runtimes[session_id] = rt
            return rt

    def all_session_ids(self) -> list[str]:
        with self._lock:
            return list(self._runtimes.keys())

    def all_runtimes(self) -> list[SessionRuntime]:
        with self._lock:
            return list(self._runtimes.values())

    def is_deleted(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._deleted_sessions:
                return True
            rt = self._runtimes.get(session_id)
        if rt is None:
            return True
        with rt.lock:
            return rt.deleted

    def subscribe(self, listener: EventListener) -> Callable[[], None]:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return _unsubscribe

    def _deliver_one(self, event: AgentEvent) -> None:
        with self._lock:
            listeners = tuple(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:
                _logger.debug("Ignoring agent event listener error", exc_info=True)

    def drain_runtime(self, rt: SessionRuntime | None) -> None:
        """Deliver queued events for ``rt`` in monotonic ``seq`` order without ``rt.lock``."""
        if rt is None:
            return
        tid = threading.get_ident()
        with rt.dispatch_lock:
            if rt.dispatch_owner_tid == tid:
                return
            rt.dispatch_owner_tid = tid
            try:
                while True:
                    with rt.lock:
                        if not rt.pending_dispatch:
                            return
                        event = rt.pending_dispatch.popleft()
                    self._deliver_one(event)
            finally:
                rt.dispatch_owner_tid = 0

    def emit(
        self,
        session_id: str,
        kind: AgentEventKind,
        payload: dict[str, Any] | None = None,
    ) -> None:
        rt = self.get(session_id) if session_id else None
        if rt is not None:
            with rt.lock:
                rt.make_event_unlocked(kind, payload)
            self.drain_runtime(rt)
        else:
            self._deliver_one(
                AgentEvent(kind=kind, session_id=session_id, payload=dict(payload or {}))
            )

    @staticmethod
    def _set_status_unlocked(
        rt: SessionRuntime,
        status: AgentTurnStatus,
        detail: str = "",
    ) -> AgentEvent:
        rt.status = status
        rt.status_detail = detail
        return rt.make_event_unlocked("status", {"status": status, "detail": detail})

    def _recompute_wait_status_unlocked(
        self,
        rt: SessionRuntime,
        *,
        resume_detail: str = "",
    ) -> AgentEvent | None:
        if rt.deleted or rt.cancel_requested.is_set() or rt.status == "stopping":
            return None
        target: tuple[AgentTurnStatus, str] | None = None
        if rt.pending_can_tx:
            if rt.status != "waiting_can_tx":
                target = ("waiting_can_tx", "CAN TX approval required")
        elif rt.pending_questions or self._is_waiting_permission(rt.session_id):
            if rt.status != "waiting_question":
                target = ("waiting_question", "Waiting for operator input")
        elif rt.status in WAITING_STATUSES:
            restore: AgentTurnStatus = rt.status_before_wait
            target = (restore, resume_detail if restore == "running" else "")
        if target is None:
            return None
        if target[0] in WAITING_STATUSES and rt.status not in WAITING_STATUSES:
            rt.status_before_wait = rt.status
        return self._set_status_unlocked(rt, target[0], target[1])

    def set_status(self, session_id: str, status: AgentTurnStatus, detail: str = "") -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        with rt.lock:
            if rt.deleted:
                return
            self._set_status_unlocked(rt, status, detail)
        self.drain_runtime(rt)

    def set_status_if_not_cancelled(
        self, session_id: str, status: AgentTurnStatus, detail: str = ""
    ) -> bool:
        rt = self.get(session_id)
        if rt is None:
            return False
        with rt.lock:
            if rt.cancel_requested.is_set() or rt.deleted:
                return False
            self._set_status_unlocked(rt, status, detail)
        self.drain_runtime(rt)
        return True

    def try_begin_turn(
        self, session_id: str, status: AgentTurnStatus = "running", detail: str = ""
    ) -> bool:
        with self._lock:
            if session_id in self._deleted_sessions:
                return False
        rt = self.ensure(session_id)
        with rt.lock:
            if rt.deleted or rt.status in BUSY_STATUSES:
                return False
            rt.cancel_requested.clear()
            self._set_status_unlocked(rt, status, detail)
        self.drain_runtime(rt)
        return True

    def mark_stopping(self, session_id: str) -> tuple[SessionRuntime | None, AgentEngine | None]:
        rt = self.get(session_id)
        if rt is None:
            return None, None
        with rt.lock:
            was_busy = rt.status in BUSY_STATUSES
            rt.cancel_requested.set()
            if was_busy:
                self._set_status_unlocked(rt, "stopping", "Stopping active turn")
            engine = rt.engine
            for pending in rt.pending_can_tx.values():
                if not pending.decision_box:
                    pending.decision_box.append(CanTxApprovalDecision("deny", "Cancelled"))
                pending.event.set()
        self.drain_runtime(rt)
        return rt, engine

    def session_status(self, session_id: str) -> AgentTurnStatus:
        rt = self.get(session_id)
        if rt is None:
            return "idle"
        with rt.lock:
            return rt.status

    def session_statuses(self) -> dict[str, SessionStatusSummary]:
        out: dict[str, SessionStatusSummary] = {}
        for rt in self.all_runtimes():
            with rt.lock:
                if rt.deleted:
                    continue
                status = rt.status
                detail = rt.status_detail
                has_wait = bool(
                    status in WAITING_STATUSES
                    or rt.pending_can_tx
                    or rt.pending_questions
                    or self._is_waiting_permission(rt.session_id)
                )
            items, _paused = rt.queue.snapshot()
            out[rt.session_id] = SessionStatusSummary(
                session_id=rt.session_id,
                status=status,
                detail=detail,
                queued_count=len(items),
                waiting_for_user=has_wait,
            )
        return out

    def view_snapshot(self, session_id: str) -> SessionViewSnapshot:
        rt = self.ensure(session_id)
        with rt.lock:
            meta = self._store.load_metadata(session_id)
            messages = tuple(self._store.load_messages(session_id))
            status = rt.status
            status_detail = rt.status_detail
            live_active, live_parts = rt.live_turn.snapshot()
            queued_items, queue_paused = rt.queue.snapshot()
            pending_q = tuple(req.to_dict() for req in rt.pending_questions.values())
            pending_p = tuple(self._pending_permissions(session_id))
            pending_tx = tuple(p.to_event_payload() for p in rt.pending_can_tx.values())
            event_seq = rt.event_seq
        return SessionViewSnapshot(
            session_id=session_id,
            metadata=meta,
            messages=messages,
            status=status,
            status_detail=status_detail,
            live_turn_active=live_active,
            live_parts=live_parts,
            queued_items=tuple(queued_items),
            queue_paused=queue_paused,
            pending_questions=pending_q,
            pending_permissions=pending_p,
            pending_can_tx=pending_tx,
            event_seq=event_seq,
        )

    # --- Live turn buffer & atomic persistence ---

    def persist_user_message_and_begin_turn(self, session_id: str, user_msg: ChatMessage) -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        with rt.lock:
            if rt.deleted:
                return
            self._store.append_message(session_id, user_msg)
            rt.live_turn.begin()
            rt.make_event_unlocked("message_added", user_msg.to_dict())
        self.drain_runtime(rt)

    def stage_live_text(self, session_id: str, delta: str) -> SessionRuntime | None:
        if not delta or (rt := self.get(session_id)) is None:
            return None
        with rt.lock:
            if rt.deleted:
                return None
            rt.live_turn.append_text(delta)
            rt.make_event_unlocked("text_delta", {"delta": delta})
        return rt

    def stage_live_thinking(self, session_id: str, delta: str) -> SessionRuntime | None:
        if not delta or (rt := self.get(session_id)) is None:
            return None
        with rt.lock:
            if rt.deleted:
                return None
            rt.live_turn.append_thinking(delta)
            rt.make_event_unlocked("thinking_delta", {"delta": delta})
        return rt

    def stage_live_tool_activity(
        self, session_id: str, rec: ToolActivityRecord
    ) -> SessionRuntime | None:
        rt = self.get(session_id)
        if rt is None:
            return None
        with rt.lock:
            if rt.deleted:
                return None
            rt.live_turn.upsert_tool_activity(rec)
            rt.make_event_unlocked("tool_activity", rec.to_dict())
        return rt

    def record_live_text(self, session_id: str, delta: str) -> None:
        self.drain_runtime(self.stage_live_text(session_id, delta))

    def record_live_thinking(self, session_id: str, delta: str) -> None:
        self.drain_runtime(self.stage_live_thinking(session_id, delta))

    def record_live_tool_activity(self, session_id: str, rec: ToolActivityRecord) -> None:
        self.drain_runtime(self.stage_live_tool_activity(session_id, rec))

    def reset_live_turn(self, session_id: str) -> None:
        rt = self.get(session_id)
        if rt is not None:
            with rt.lock:
                rt.live_turn.begin()

    def persist_assistant_message_and_finish_turn(
        self,
        session_id: str,
        assistant_msg: ChatMessage,
        *,
        stopped: bool,
        context_usage: dict[str, Any],
    ) -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        with rt.lock:
            if rt.deleted:
                return
            self._store.append_message(session_id, assistant_msg)
            rt.live_turn.clear()
            rt.make_event_unlocked("message_added", assistant_msg.to_dict())
            rt.make_event_unlocked(
                "turn_done",
                {
                    "message_id": assistant_msg.id,
                    "stopped": stopped,
                    "context_usage": context_usage,
                },
            )
        self.drain_runtime(rt)

    def persist_system_message(self, session_id: str, msg: ChatMessage) -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        with rt.lock:
            if rt.deleted:
                return
            self._store.append_message(session_id, msg)
            rt.make_event_unlocked("message_added", msg.to_dict())
        self.drain_runtime(rt)

    def report_turn_error(self, session_id: str, err_text: str) -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        err_msg = ChatMessage(
            id=new_agent_id("err"),
            role="system",
            text=f"**Error:** {err_text}",
            metadata={"error": True},
        )
        with rt.lock:
            if rt.deleted:
                return
            try:
                self._store.append_message(session_id, err_msg)
            except FileNotFoundError:
                rt.deleted = True
                return
            rt.live_turn.clear()
            rt.make_event_unlocked("error", {"error": err_text, "persisted": True})
            rt.make_event_unlocked("message_added", err_msg.to_dict())
            self._set_status_unlocked(rt, "error", err_text)
        self.drain_runtime(rt)

    # --- Interactive questions, permissions, CAN TX ---

    def on_question_asked(
        self,
        session_id: str,
        req: QuestionRequest,
        register_pending: Callable[[], None] | None = None,
    ) -> bool:
        rt = self.get(session_id)
        if rt is None:
            return False
        with rt.lock:
            if rt.deleted or rt.cancel_requested.is_set() or rt.status == "stopping":
                return False
            if register_pending is not None:
                register_pending()
            if rt.status not in WAITING_STATUSES:
                rt.status_before_wait = rt.status
            rt.pending_questions[req.request_id] = req
            self._set_status_unlocked(
                rt, "waiting_question", req.title or "Waiting for operator answer"
            )
            rt.make_event_unlocked("question_asked", req.to_dict())
        self.drain_runtime(rt)
        return True

    def on_question_resolved(self, session_id: str, resp: QuestionResponse) -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        with rt.lock:
            req = rt.pending_questions.pop(resp.request_id, None)
            qa_recorder = rt.qa_recorder
            qa_part = build_question_resolved_part(req, resp)
            if rt.live_turn.active:
                rt.live_turn.append_qa(qa_part)
            payload = resp.to_dict()
            payload["qa"] = qa_part
            rt.make_event_unlocked("question_resolved", payload)
            self._recompute_wait_status_unlocked(rt, resume_detail="Resumed after operator answer")
        if qa_recorder is not None:
            _safe_call("QA recorder callback", lambda: qa_recorder(qa_part))
        self.drain_runtime(rt)

    def begin_permission_wait(
        self,
        session_id: str,
        req: ToolPermissionRequest,
        register_pending: Callable[[], None],
    ) -> bool:
        rt = self.get(session_id)
        if rt is None:
            return False
        with rt.lock:
            if rt.deleted or rt.cancel_requested.is_set() or rt.status == "stopping":
                return False
            register_pending()
            if rt.status not in WAITING_STATUSES:
                rt.status_before_wait = rt.status
            self._set_status_unlocked(rt, "waiting_question", f"Approve tool: {req.display_label}")
            rt.make_event_unlocked("permission_asked", req.to_dict())
        self.drain_runtime(rt)
        return True

    def on_permission_wait_ended(self, session_id: str) -> None:
        rt = self.get(session_id)
        if rt is None:
            return
        with rt.lock:
            self._recompute_wait_status_unlocked(rt)
        self.drain_runtime(rt)

    def await_can_tx_confirmation(
        self,
        session_id: str,
        request: CanTxConfirmationRequest,
        *,
        timeout_s: float | None = 300.0,
    ) -> CanTxApprovalDecision:
        rt = self.get(session_id)
        if rt is None:
            return CanTxApprovalDecision("deny", "Cancelled")
        rid = new_agent_id("cantx")
        pending = PendingCanTxRequest(request_id=rid, session_id=session_id, request=request)
        with rt.lock:
            if rt.deleted or rt.cancel_requested.is_set() or rt.status == "stopping":
                return CanTxApprovalDecision("deny", "Cancelled")
            if rt.status not in WAITING_STATUSES:
                rt.status_before_wait = rt.status
            rt.pending_can_tx[rid] = pending
            self._set_status_unlocked(rt, "waiting_can_tx", f"Approve CAN TX: {request.action}")
            rt.make_event_unlocked("can_tx_confirm_asked", pending.to_event_payload())
        self.drain_runtime(rt)
        try:
            if timeout_s is None:
                pending.event.wait()
            else:
                pending.event.wait(timeout=max(0.05, float(timeout_s)))
            return (
                pending.decision_box[0]
                if pending.decision_box
                else CanTxApprovalDecision("deny", "CAN TX confirmation timed out.")
            )
        finally:
            with rt.lock:
                rt.pending_can_tx.pop(rid, None)
                decision_val = pending.decision_box[0].decision if pending.decision_box else "deny"
                rt.make_event_unlocked(
                    "can_tx_confirm_resolved",
                    {"request_id": rid, "decision": decision_val},
                )
                self._recompute_wait_status_unlocked(
                    rt, resume_detail="Resumed after CAN TX decision"
                )
            self.drain_runtime(rt)

    def submit_can_tx_decision(self, request_id: str, decision: CanTxApprovalDecision) -> bool:
        for rt in self.all_runtimes():
            with rt.lock:
                pending = rt.pending_can_tx.get(request_id)
                if pending is None:
                    continue
                if not pending.decision_box:
                    pending.decision_box.append(decision)
                pending.event.set()
                return True
        return False

    # --- Per-session engine lifecycle ---

    def _is_engine_shared(self, engine: AgentEngine, *, excluding_session_id: str) -> bool:
        with self._lock:
            others = [rt for sid, rt in self._runtimes.items() if sid != excluding_session_id]
        for other in others:
            with other.lock:
                if other.engine is engine:
                    return True
        return False

    def get_engine(self, session_id: str, engine_name: str) -> AgentEngine:
        rt = self.get(session_id)
        if rt is None:
            raise FileNotFoundError(f"Session {session_id!r} is not active or has been deleted.")
        old_engine: AgentEngine | None = None
        with rt.lock:
            if rt.deleted:
                raise FileNotFoundError(f"Session {session_id!r} has been deleted.")
            if rt.engine is not None and rt.engine_name == engine_name:
                return rt.engine
            old_engine = rt.engine
            new_engine = self._engine_factory(engine_name)
            rt.engine, rt.engine_name = new_engine, engine_name
        if old_engine is not None and not self._is_engine_shared(
            old_engine, excluding_session_id=session_id
        ):
            _safe_call("previous engine close", old_engine.close)
        return new_engine

    def remove_session(self, session_id: str) -> tuple[ConnectionGrant | None, AgentEngine | None]:
        with self._lock:
            self._deleted_sessions.add(session_id)
            removed_rt = self._runtimes.pop(session_id, None)
        if removed_rt is None:
            return None, None
        with removed_rt.lock:
            removed_rt.deleted = True
            eng, removed_rt.engine, removed_rt.engine_name = removed_rt.engine, None, ""
        is_shared = eng is not None and self._is_engine_shared(eng, excluding_session_id=session_id)
        closing = None if is_shared else eng
        return removed_rt.grant, closing

    def close_engine_background(self, engine: AgentEngine) -> None:
        t = threading.Thread(
            target=_safe_call,
            args=("engine close on session delete", engine.close),
            daemon=True,
            name="agent-engine-close",
        )
        with self._lock:
            self._closing_threads = [th for th in self._closing_threads if th.is_alive()]
            self._closing_threads.append(t)
        t.start()

    def close_all(self) -> None:
        with self._lock:
            runtimes = list(self._runtimes.values())
            self._runtimes.clear()
            closing, self._closing_threads = self._closing_threads, []
        seen_engines: set[int] = set()
        engines_to_close: list[AgentEngine] = []
        grants: list[ConnectionGrant] = []
        for rt in runtimes:
            grants.append(rt.grant)
            with rt.lock:
                eng, rt.engine, rt.engine_name = rt.engine, None, ""
            if eng is not None and id(eng) not in seen_engines:
                seen_engines.add(id(eng))
                engines_to_close.append(eng)
        for eng in engines_to_close:
            _safe_call("engine close", eng.close)
        for th in closing:
            th.join(timeout=3.0)
        for grant in grants:
            _safe_call("grant revoke on close", grant.revoke)


__all__ = [
    "BUSY_STATUSES",
    "WAITING_STATUSES",
    "LiveTurnBuffer",
    "PendingCanTxRequest",
    "SessionRuntime",
    "SessionRuntimeHub",
    "SessionStatusSummary",
    "SessionViewSnapshot",
]
