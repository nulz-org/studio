"""ChatAgent orchestrator: sessions, queue, slash commands, grants, and streaming events."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

from nulz.agent.acp_engine import create_engine
from nulz.agent.chat_config import (
    build_agent_engine_config,
    build_agent_mcp_endpoints,
    resolve_attachment_images,
)
from nulz.agent.chat_permissions import (
    AgreementPatch,
    ToolPermissionGate,
    build_question_resolved_part,
    create_session_agreement,
    delete_session_agreement,
    update_session_agreement,
)
from nulz.agent.chat_queue import (
    KNOWN_SLASH_COMMANDS,
    AutoTitleScheduler,
    ChatQueue,
    EngineFactory,
    EventListener,
    _clean_session_title,
    _heuristic_title,  # noqa: F401
    _is_substantive_prompt,  # noqa: F401
    parse_slash_command,
)
from nulz.agent.chat_turn import (
    TurnOptions,
    dispatch_slash_command,
    execute_chat_turn,
    run_compact_turn,
    run_selfcheck_turn,
)
from nulz.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    ImageInput,
    McpServerEndpoint,
    ToolPermissionDecision,
    ToolPermissionRequest,
)
from nulz.agent.session_store import SessionStore
from nulz.agent.types import (
    AgentEvent,
    AgentEventKind,
    AgentTurnStatus,
    ChatMessage,
    ModelCatalog,
    QuestionRequest,
    QuestionResponse,
    QueuedMessage,
    SessionAgreement,
    SessionMetadata,
    UiAttachment,
    new_agent_id,
)
from nulz.mcp.tools_chat import ChatToolsBroker, register_chat_tools

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.agent.selfcheck import SelfCheckReport
    from nulz.mcp.grants import ConnectionGrant
    from nulz.mcp.server import DashboardMcpServer

_logger = logging.getLogger(__name__)


def _safe_call(label: str, fn: Callable[[], object]) -> None:
    try:
        fn()
    except Exception:
        _logger.debug("Ignoring %s error", label, exc_info=True)


class ChatAgent:
    """Toolkit-free coordinator for the embedded dashboard chat agent."""

    def __init__(
        self,
        server: DashboardMcpServer,
        *,
        store: SessionStore | None = None,
        engine_factory: EngineFactory | None = None,
    ) -> None:
        self.server = server
        self.bridge = server.bridge
        self.store = store or SessionStore()
        self.broker = ChatToolsBroker(self.store)
        register_chat_tools(self.server.registry, self.broker, replace_existing=True)

        self._engine_factory: EngineFactory = engine_factory or create_engine
        self._lock = threading.Lock()
        self._listeners: list[EventListener] = []
        self._active_session_id: str | None = None
        self._status: AgentTurnStatus = "idle"
        self._status_before_question: AgentTurnStatus = "idle"
        self._engine_name: str = ""
        self._engine: AgentEngine | None = None
        self._grants_by_session: dict[str, ConnectionGrant] = {}
        self._grant: ConnectionGrant | None = None
        self._worker: threading.Thread | None = None
        self._closing_threads: list[threading.Thread] = []
        self._cancel_requested = threading.Event()
        self._queue = ChatQueue()
        self._model_catalog_cache: dict[tuple[str, str], ModelCatalog] = {}
        self._auto_title = AutoTitleScheduler(
            store=self.store,
            engine_factory=self._engine_factory,
            emit=self._emit,
        )
        self._pending_question_requests: dict[str, QuestionRequest] = {}
        self._active_turn_qa_recorder: Callable[[dict[str, Any]], None] | None = None
        self._permissions = ToolPermissionGate(
            emit=self._emit,
            get_status=lambda: self.status,
            set_status=self._set_status,
        )

        existing = self.store.list_sessions()
        if existing:
            self.select_session(existing[0].id)
        else:
            agent_cfg = self.bridge.controller().settings.agent
            created = self.store.create_session(
                title="New Session",
                engine=agent_cfg.engine,
                model=agent_cfg.model,
                effort=agent_cfg.effort,
            )
            self.select_session(created.id)

    # --- Subscription & state ---

    def subscribe(self, listener: EventListener) -> Callable[[], None]:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return _unsubscribe

    def emit_event(self, kind: AgentEventKind, payload: dict[str, Any] | None = None) -> None:
        self._emit(kind, payload)

    def _emit(self, kind: AgentEventKind, payload: dict[str, Any] | None = None) -> None:
        sid = self._active_session_id or ""
        event = AgentEvent(kind=kind, session_id=sid, payload=dict(payload or {}))
        with self._lock:
            listeners = tuple(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:
                _logger.debug("Ignoring agent event listener error", exc_info=True)

    def set_status(self, status: AgentTurnStatus, detail: str = "") -> None:
        self._set_status(status, detail)

    def _set_status(self, status: AgentTurnStatus, detail: str = "") -> None:
        with self._lock:
            self._status = status
        self._emit("status", {"status": status, "detail": detail})

    @property
    def status(self) -> AgentTurnStatus:
        with self._lock:
            return self._status

    @property
    def is_busy(self) -> bool:
        return self.status not in {"idle", "error"}

    @property
    def active_session_id(self) -> str:
        sid = self._active_session_id
        if sid is None:
            raise RuntimeError("ChatAgent has no active session")
        return sid

    def active_metadata(self) -> SessionMetadata:
        return self.store.load_metadata(self.active_session_id)

    def active_messages(self) -> list[ChatMessage]:
        return self.store.load_messages(self.active_session_id)

    def queue_snapshot(self) -> tuple[list[QueuedMessage], bool]:
        return self._queue.snapshot()

    @property
    def is_cancel_requested(self) -> bool:
        return self._cancel_requested.is_set()

    def clear_cancel_flag(self) -> None:
        self._cancel_requested.clear()

    def set_status_if_not_cancelled(self, status: AgentTurnStatus, detail: str = "") -> bool:
        with self._lock:
            if self._cancel_requested.is_set():
                return False
            self._status = status
        self._emit("status", {"status": status, "detail": detail})
        return True

    def try_begin_turn(self, status: AgentTurnStatus = "running", detail: str = "") -> bool:
        with self._lock:
            if self._status not in {"idle", "error"}:
                return False
            self.clear_cancel_flag()
            self._status = status
        self._emit("status", {"status": status, "detail": detail})
        return True

    def set_active_qa_recorder(self, recorder: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._active_turn_qa_recorder = recorder

    def require_active_grant(self) -> ConnectionGrant:
        with self._lock:
            grant = self._grant
        if grant is None:
            raise EngineError("No active MCP session grant.")
        return grant

    # --- Session management ---

    def list_sessions(self) -> list[SessionMetadata]:
        return self.store.list_sessions()

    def create_session(self, *, title: str = "New Session") -> SessionMetadata:
        if self.is_busy:
            self.stop()
        agent_cfg = self.bridge.controller().settings.agent
        meta = self.store.create_session(
            title=title,
            engine=agent_cfg.engine,
            model=agent_cfg.model,
            effort=agent_cfg.effort,
        )
        self.select_session(meta.id)
        return meta

    def select_session(self, session_id: str) -> SessionMetadata:
        meta = self.store.load_metadata(session_id)
        with self._lock:
            self._active_session_id = meta.id
            grant = self._grants_by_session.get(meta.id)
            if grant is None:
                grant = self.server.grants.issue_connection(meta.id)
                self._grants_by_session[meta.id] = grant
            self._grant = grant
        self.broker.bind_session(
            meta.id,
            on_question_asked=self._on_question_asked,
            on_question_resolved=self._on_question_resolved,
            on_agreements_changed=self._on_agreements_changed,
            on_title_changed=self._on_title_changed,
        )
        self._emit("context_usage", meta.context_usage.to_dict())
        self._emit("agreements_changed", {"agreements": [a.to_dict() for a in meta.agreements]})
        return meta

    def _close_engine_background(self, engine: AgentEngine) -> None:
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

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            deleting_active = session_id == self._active_session_id
        if deleting_active and self.is_busy:
            self.stop()
        closing_engine: AgentEngine | None = None
        with self._lock:
            deleting_active = session_id == self._active_session_id
            revoked_grant = self._grants_by_session.pop(session_id, None)
            if self._grant is revoked_grant:
                self._grant = None
            if deleting_active and self._engine is not None:
                closing_engine, self._engine, self._engine_name = self._engine, None, ""
        if closing_engine is not None:
            self._close_engine_background(closing_engine)
        self._permissions.revoke_session_grants(session_id)
        if revoked_grant is not None:
            _safe_call("grant revoke", revoked_grant.revoke)
        self._auto_title.cancel_pending(session_id)
        deleted = self.store.delete_session(session_id)
        if deleting_active:
            remaining = self.store.list_sessions()
            if remaining:
                self.select_session(remaining[0].id)
            else:
                self.create_session()
        return deleted

    def _on_question_asked(self, req: QuestionRequest) -> None:
        with self._lock:
            self._status_before_question = self._status
            self._pending_question_requests[req.request_id] = req
        self._set_status("waiting_question", req.title or "Waiting for operator answer")
        self._emit("question_asked", req.to_dict())

    def _on_question_resolved(self, resp: QuestionResponse) -> None:
        with self._lock:
            req = self._pending_question_requests.pop(resp.request_id, None)
            qa_recorder = self._active_turn_qa_recorder
        qa_part = build_question_resolved_part(req, resp)
        if qa_recorder is not None:
            _safe_call("QA recorder callback", lambda: qa_recorder(qa_part))
        payload = resp.to_dict()
        payload["qa"] = qa_part
        self._emit("question_resolved", payload)
        if self.status == "waiting_question":
            with self._lock:
                prev = self._status_before_question
            self._set_status(prev, "Resumed after operator answer" if prev == "running" else "")

    def _on_agreements_changed(self, session_id: str, agreements: list[SessionAgreement]) -> None:
        if session_id == self._active_session_id:
            self._emit("agreements_changed", {"agreements": [a.to_dict() for a in agreements]})

    # --- UI Agreements CRUD ---

    def list_agreements(self, *, include_revoked: bool = True) -> list[SessionAgreement]:
        meta = self.active_metadata()
        if include_revoked:
            return list(meta.agreements)
        return [a for a in meta.agreements if a.status == "active"]

    def create_agreement(self, title: str, detail: str) -> SessionAgreement:
        sid = self.active_session_id
        agr, agreements = create_session_agreement(self.store, sid, title, detail)
        self._on_agreements_changed(sid, agreements)
        return agr

    def update_agreement(
        self,
        agreement_id: str,
        *,
        title: str | None = None,
        detail: str | None = None,
        status: str | None = None,
    ) -> SessionAgreement | None:
        sid = self.active_session_id
        updated, agreements = update_session_agreement(
            self.store,
            sid,
            agreement_id,
            AgreementPatch(title=title, detail=detail, status=status),
        )
        if updated is not None:
            self._on_agreements_changed(sid, agreements)
        return updated

    def delete_agreement(self, agreement_id: str) -> bool:
        sid = self.active_session_id
        deleted, agreements = delete_session_agreement(self.store, sid, agreement_id)
        if deleted:
            self._on_agreements_changed(sid, agreements)
        return deleted

    def _on_title_changed(self, session_id: str, title: str) -> None:
        self._emit("session_updated", {"session_id": session_id, "title": title})

    def rename_session(
        self,
        session_id: str,
        title: str,
        *,
        source: str = "user",
    ) -> SessionMetadata:
        cleaned = _clean_session_title(title, max_len=64)
        meta = self._auto_title.guard.rename(self.store, session_id, cleaned, source=source)
        if cleaned:
            self._emit("session_updated", {"session_id": session_id, "title": cleaned})
        return meta

    def schedule_auto_title(
        self,
        session_id: str,
        cfg: EngineConfig,
        *,
        allow_refine: bool = False,
        force: bool = False,
        target_turns: int = 0,
    ) -> None:
        self._schedule_auto_title(
            session_id,
            cfg,
            allow_refine=allow_refine,
            force=force,
            target_turns=target_turns,
        )

    def _schedule_auto_title(
        self,
        session_id: str,
        cfg: EngineConfig,
        *,
        allow_refine: bool = False,
        force: bool = False,
        target_turns: int = 0,
    ) -> None:
        """Ask the configured engine in an isolated one-shot worker to name/refine the title."""
        self._auto_title.schedule(
            session_id,
            cfg,
            allow_refine=allow_refine,
            force=force,
            target_turns=target_turns,
        )

    def request_auto_title(self, session_id: str | None = None) -> bool:
        """Manually trigger a model-backed auto-title refresh for a session."""
        sid = session_id or self.active_session_id
        try:
            cfg = self._build_engine_config()
        except Exception:  # noqa: BLE001
            return False
        self._schedule_auto_title(sid, cfg, allow_refine=True, force=True)
        return True

    def submit_question_answer(
        self,
        request_id: str,
        answers: dict[str, Any],
        *,
        cancelled: bool = False,
    ) -> bool:
        return self.broker.submit_question_answer(request_id, answers, cancelled=cancelled)

    # --- Interactive tool permissions ---

    def is_waiting_for_permission(self) -> bool:
        return self._permissions.is_waiting()

    def set_interactive_permissions(self, enabled: bool) -> None:  # noqa: FBT001
        self._permissions.set_interactive(enabled)

    def revoke_tool_permission_grants(self, session_id: str | None = None) -> None:
        self._permissions.revoke_session_grants(session_id or self.active_session_id)

    def submit_tool_permission(
        self,
        request_id: str,
        decision: str,
        *,
        note: str = "",
    ) -> bool:
        return self._permissions.submit_decision(request_id, decision, note=note)

    def cancel_all_permissions(self) -> None:
        self._permissions.cancel_all()

    def request_tool_permission(
        self,
        session_id: str,
        req: ToolPermissionRequest,
        *,
        timeout_s: float | None = None,
    ) -> ToolPermissionDecision:
        """Evaluate session tool grants or block for interactive UI approval."""
        return self._permissions.request_permission(session_id, req, timeout_s=timeout_s)

    # --- Engine configuration & model discovery ---

    def build_engine_config(
        self,
        engine_override: str | None = None,
        *,
        binary_override: str | None = None,
    ) -> EngineConfig:
        return self._build_engine_config(engine_override, binary_override=binary_override)

    def _build_engine_config(
        self,
        engine_override: str | None = None,
        *,
        binary_override: str | None = None,
    ) -> EngineConfig:
        return build_agent_engine_config(self, engine_override, binary_override=binary_override)

    def get_engine(self, engine_name: str) -> AgentEngine:
        return self._get_engine(engine_name)

    def _get_engine(self, engine_name: str) -> AgentEngine:
        with self._lock:
            if self._engine is not None and self._engine_name == engine_name:
                return self._engine
            if self._engine is not None:
                _safe_call("previous engine close", self._engine.close)
            self._engine = self._engine_factory(engine_name)
            self._engine_name = engine_name
            return self._engine

    def load_models(
        self,
        *,
        engine_name: str | None = None,
        binary_override: str | None = None,
        force: bool = False,
    ) -> ModelCatalog:
        cfg = self._build_engine_config(
            engine_override=engine_name,
            binary_override=binary_override,
        )
        cache_key = (cfg.engine, cfg.binary_override)
        if not force:
            with self._lock:
                cached = self._model_catalog_cache.get(cache_key)
            if cached is not None:
                return cached
        temp_eng = self._engine_factory(cfg.engine)
        try:
            catalog = temp_eng.list_models(cfg)
        finally:
            _safe_call("model probe engine close", temp_eng.close)
        with self._lock:
            self._model_catalog_cache[cache_key] = catalog
        return catalog

    def build_mcp_endpoints(
        self,
        token: str,
        *,
        read_only: bool = False,
    ) -> tuple[McpServerEndpoint, ...]:
        return self._build_mcp_endpoints(token, read_only=read_only)

    def _build_mcp_endpoints(
        self,
        token: str,
        *,
        read_only: bool = False,
    ) -> tuple[McpServerEndpoint, ...]:
        return build_agent_mcp_endpoints(self, token, read_only=read_only)

    def resolve_images(
        self,
        session_id: str,
        attachments: Sequence[UiAttachment],
    ) -> tuple[ImageInput, ...]:
        return self._resolve_images(session_id, attachments)

    def _resolve_images(
        self,
        session_id: str,
        attachments: Sequence[UiAttachment],
    ) -> tuple[ImageInput, ...]:
        return resolve_attachment_images(self, session_id, attachments)

    # --- Public actions ---

    def send_message(
        self,
        text: str,
        *,
        attachments: Sequence[UiAttachment] = (),
        client_message_id: str | None = None,
        blocking: bool = False,
    ) -> dict[str, Any]:
        """Submit a user message or slash command to the active session."""
        cleaned = text.strip()
        if not cleaned and not attachments:
            return {"accepted": False, "error": "Message is empty."}

        slash = parse_slash_command(cleaned)
        if slash is not None:
            return dispatch_slash_command(self, slash[0], slash[1], attachments, blocking=blocking)

        msg_id = client_message_id or new_agent_id("cmsg")
        item = QueuedMessage(
            client_message_id=msg_id,
            text=cleaned,
            attachments=tuple(attachments),
        )
        if not self.try_begin_turn("running", "Starting agent turn"):
            added = self._queue.enqueue(item)
            if self.status != "stopping":
                self._queue.set_paused(False)
            self._emit_queue()
            still_busy = self.status not in {"idle", "error"}
            if added and not still_busy:
                self.resume_queue(blocking=blocking)
                return {"accepted": True, "queued": False, "client_message_id": msg_id}
            return {"accepted": added, "queued": True, "client_message_id": msg_id}

        if not self._queue.mark_seen(msg_id):
            self._set_status("idle")
            return {"accepted": False, "duplicate": True, "client_message_id": msg_id}

        return self._launch_background(
            lambda: self._run_turn_and_drain(item, allow_auto_title=not blocking),
            blocking=blocking,
        )

    def resume_queue(self, *, blocking: bool = False) -> bool:
        self._queue.set_paused(False)
        self._emit_queue()
        if not self.try_begin_turn("running", "Starting agent turn"):
            return False
        nxt = self._queue.pop_next()
        if nxt is None:
            self._set_status("idle")
            return False
        self._emit_queue()
        self._launch_background(
            lambda: self._run_turn_and_drain(nxt, allow_auto_title=not blocking),
            blocking=blocking,
        )
        return True

    def remove_queued(self, client_message_id: str) -> bool:
        removed = self._queue.remove(client_message_id)
        if removed:
            self._emit_queue()
        return removed

    def clear_queue(self) -> int:
        count = self._queue.clear()
        self._emit_queue()
        return count

    def pause_queue_if_non_empty(self) -> None:
        self._queue.pause_if_non_empty()
        self._emit_queue()

    def _emit_queue(self) -> None:
        items, paused = self._queue.snapshot()
        self._emit("queue_changed", {"items": [i.to_dict() for i in items], "paused": paused})

    def launch_background(
        self,
        fn: Callable[[], None],
        *,
        blocking: bool = False,
        preserve_draft: bool = False,
    ) -> dict[str, Any]:
        return self._launch_background(fn, blocking=blocking, preserve_draft=preserve_draft)

    def _launch_background(
        self,
        fn: Callable[[], None],
        *,
        blocking: bool = False,
        preserve_draft: bool = False,
    ) -> dict[str, Any]:
        if blocking:
            fn()
            return {"accepted": True, "preserve_draft": preserve_draft}
        worker = threading.Thread(target=fn, daemon=True, name="dashboard-chat-agent")
        with self._lock:
            self._worker = worker
        worker.start()
        return {"accepted": True, "preserve_draft": preserve_draft}

    def drain_queue_from_worker(self, *, allow_auto_title: bool = True) -> None:
        self._drain_queue_from_worker(allow_auto_title=allow_auto_title)

    def _drain_queue_from_worker(self, *, allow_auto_title: bool = True) -> None:
        """Drain remaining queued messages sequentially on the active worker thread."""
        while True:
            if self.is_cancel_requested:
                self.pause_queue_if_non_empty()
                return
            nxt = self._queue.pop_next()
            if nxt is None:
                return
            self._emit_queue()
            ok = self._execute_turn(
                nxt.text,
                attachments=nxt.attachments,
                client_message_id=nxt.client_message_id,
                read_only=False,
                isolated_thread=False,
                allow_auto_title=allow_auto_title,
                emit_idle_on_finish=False,
            )
            if not ok:
                self.pause_queue_if_non_empty()
                return

    def _run_turn_and_drain(
        self,
        first: QueuedMessage,
        *,
        allow_auto_title: bool = True,
    ) -> None:
        ok = self._execute_turn(
            first.text,
            attachments=first.attachments,
            client_message_id=first.client_message_id,
            read_only=False,
            isolated_thread=False,
            allow_auto_title=allow_auto_title,
            emit_idle_on_finish=False,
        )
        if ok:
            self._drain_queue_from_worker(allow_auto_title=allow_auto_title)
        else:
            self.pause_queue_if_non_empty()
        if self.status != "error":
            self._set_status("idle")

    def _execute_turn(  # noqa: PLR0913
        self,
        text: str,
        *,
        attachments: tuple[UiAttachment, ...] = (),
        client_message_id: str | None = None,
        read_only: bool = False,
        isolated_thread: bool = False,
        allow_auto_title: bool = True,
        emit_idle_on_finish: bool = True,
    ) -> bool:
        return execute_chat_turn(
            self,
            text,
            TurnOptions(
                attachments=attachments,
                client_message_id=client_message_id,
                read_only=read_only,
                isolated_thread=isolated_thread,
                allow_auto_title=allow_auto_title,
                emit_idle_on_finish=emit_idle_on_finish,
            ),
        )

    def _run_compact(self, *, emit_idle_after: bool = True) -> CompactionResult:
        return run_compact_turn(self, emit_idle_after=emit_idle_after)

    def _run_selfcheck(
        self,
        *,
        full: bool = False,
        emit_idle_after: bool = True,
    ) -> SelfCheckReport:
        return run_selfcheck_turn(self, full=full, emit_idle_after=emit_idle_after)

    def stop(self) -> None:
        with self._lock:
            was_busy = self._status not in {"idle", "error"}
            self._cancel_requested.set()
            if was_busy:
                self._status = "stopping"
        if was_busy:
            self._emit("status", {"status": "stopping", "detail": "Stopping active turn"})
        self.broker.cancel_all_questions()
        self.cancel_all_permissions()
        self.pause_queue_if_non_empty()
        with self._lock:
            engine = self._engine
        if engine is not None:
            _safe_call("engine cancel", engine.cancel)

    def close(self) -> None:
        self._auto_title.close()
        self.stop()
        with self._lock:
            engine, self._engine, self._grant = self._engine, None, None
            grants = list(self._grants_by_session.values())
            self._grants_by_session.clear()
            closing, self._closing_threads = self._closing_threads, []
        if engine is not None:
            _safe_call("engine close", engine.close)
        for th in closing:
            th.join(timeout=3.0)
        for grant in grants:
            _safe_call("grant revoke on close", grant.revoke)


__all__ = [
    "KNOWN_SLASH_COMMANDS",
    "ChatAgent",
    "ChatQueue",
    "EngineFactory",
    "EventListener",
    "parse_slash_command",
]
