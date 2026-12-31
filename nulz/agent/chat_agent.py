"""ChatAgent orchestrator: per-session runtimes, parallel turns, queues, grants, and events."""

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
from nulz.agent.session_runtime import (
    BUSY_STATUSES,
    SessionRuntime,
    SessionRuntimeHub,
    SessionStatusSummary,
    SessionViewSnapshot,
)
from nulz.agent.session_store import SessionStore
from nulz.agent.types import (
    AgentEventKind,
    AgentTurnStatus,
    ChatMessage,
    ModelCatalog,
    QueuedMessage,
    SessionAgreement,
    SessionMetadata,
    UiAttachment,
    new_agent_id,
)
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    bus_exclusive_block_reason,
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
    """Toolkit-free coordinator supporting concurrent isolated agent chat sessions."""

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
        self._active_session_id: str | None = None
        self._model_catalog_cache: dict[tuple[str, str], ModelCatalog] = {}
        self._hub = SessionRuntimeHub(
            store=self.store,
            grants=self.server.grants,
            engine_factory=self._engine_factory,
            is_waiting_permission=self.is_waiting_for_permission,
            pending_permissions=self._pending_permission_requests,
        )
        self._permissions = ToolPermissionGate(
            emit=self._hub.emit,
            begin_wait=self._hub.begin_permission_wait,
            on_wait_ended=self._hub.on_permission_wait_ended,
        )
        self._auto_title = AutoTitleScheduler(
            store=self.store,
            engine_factory=self._engine_factory,
            emit=self._hub.emit,
        )
        set_session_can_tx = getattr(self.bridge, "set_session_can_tx_confirmer", None)
        if callable(set_session_can_tx):
            set_session_can_tx(self._confirm_can_tx_if_interactive)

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

    # --- Runtime lookup, subscription & state ---

    def _resolve_session_id(self, session_id: str | None = None) -> str:
        return session_id if (session_id is not None and session_id) else self.active_session_id

    def is_session_deleted(self, session_id: str) -> bool:
        return self._hub.is_deleted(session_id)

    def subscribe(self, listener: EventListener) -> Callable[[], None]:
        return self._hub.subscribe(listener)

    def emit_event(
        self,
        kind: AgentEventKind,
        payload: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        sid = session_id if session_id is not None else (self._active_session_id or "")
        self._hub.emit(sid, kind, payload)

    def set_status(
        self,
        status: AgentTurnStatus,
        detail: str = "",
        *,
        session_id: str | None = None,
    ) -> None:
        self._hub.set_status(self._resolve_session_id(session_id), status, detail)

    def session_status(self, session_id: str) -> AgentTurnStatus:
        return self._hub.session_status(session_id)

    def is_session_busy(self, session_id: str) -> bool:
        return self._hub.session_status(session_id) in BUSY_STATUSES

    def is_cancel_requested_for(self, session_id: str) -> bool:
        rt = self._hub.get(session_id)
        return True if rt is None else rt.cancel_requested.is_set()

    def is_waiting_for_user(self, session_id: str | None = None) -> bool:
        sid = self._resolve_session_id(session_id)
        rt = self._hub.get(sid)
        has_can_tx = False
        if rt is not None:
            with rt.lock:
                has_can_tx = bool(rt.pending_can_tx)
        return bool(
            has_can_tx
            or self.broker.is_waiting_for_question(sid)
            or self._permissions.is_waiting(sid)
        )

    def session_statuses(self) -> dict[str, SessionStatusSummary]:
        return self._hub.session_statuses()

    def session_view_snapshot(self, session_id: str | None = None) -> SessionViewSnapshot:
        return self._hub.view_snapshot(self._resolve_session_id(session_id))

    @property
    def status(self) -> AgentTurnStatus:
        return self.session_status(self.active_session_id)

    @property
    def is_busy(self) -> bool:
        return self.status in BUSY_STATUSES

    @property
    def active_session_id(self) -> str:
        with self._lock:
            sid = self._active_session_id
        if sid is None:
            raise RuntimeError("ChatAgent has no active session")
        return sid

    @property
    def _grant(self) -> ConnectionGrant | None:
        with self._lock:
            sid = self._active_session_id
        rt = self._hub.get(sid) if sid is not None else None
        return None if rt is None else rt.grant

    @property
    def _engine(self) -> AgentEngine | None:
        with self._lock:
            sid = self._active_session_id
        rt = self._hub.get(sid) if sid is not None else None
        if rt is None:
            return None
        with rt.lock:
            return rt.engine

    @property
    def _queue(self) -> ChatQueue:
        return self._hub.ensure(self.active_session_id).queue

    @property
    def _cancel_requested(self) -> threading.Event:
        return self._hub.ensure(self.active_session_id).cancel_requested

    def active_metadata(self) -> SessionMetadata:
        return self.store.load_metadata(self.active_session_id)

    def active_messages(self) -> list[ChatMessage]:
        return self.store.load_messages(self.active_session_id)

    def queue_snapshot(self, *, session_id: str | None = None) -> tuple[list[QueuedMessage], bool]:
        return self._hub.ensure(self._resolve_session_id(session_id)).queue.snapshot()

    @property
    def is_cancel_requested(self) -> bool:
        return self.is_cancel_requested_for(self.active_session_id)

    def clear_cancel_flag(self, *, session_id: str | None = None) -> None:
        self._hub.ensure(self._resolve_session_id(session_id)).cancel_requested.clear()

    def set_status_if_not_cancelled(
        self, status: AgentTurnStatus, detail: str = "", *, session_id: str | None = None
    ) -> bool:
        return self._hub.set_status_if_not_cancelled(
            self._resolve_session_id(session_id), status, detail
        )

    def try_begin_turn(
        self,
        status: AgentTurnStatus = "running",
        detail: str = "",
        *,
        session_id: str | None = None,
    ) -> bool:
        return self._hub.try_begin_turn(self._resolve_session_id(session_id), status, detail)

    def set_active_qa_recorder(
        self,
        recorder: Callable[[dict[str, Any]], None] | None,
        *,
        session_id: str | None = None,
    ) -> None:
        rt = self._hub.get(self._resolve_session_id(session_id))
        if rt is not None:
            with rt.lock:
                rt.qa_recorder = recorder

    def require_session_grant(self, session_id: str) -> ConnectionGrant:
        rt = self._hub.get(session_id)
        if rt is None:
            raise EngineError(f"No active MCP grant for session {session_id!r}.")
        return rt.grant

    def require_active_grant(self) -> ConnectionGrant:
        return self.require_session_grant(self.active_session_id)

    # --- Live-turn & persistence hub access for chat_turn.py ---

    @property
    def runtime_hub(self) -> SessionRuntimeHub:
        return self._hub

    # --- Session management ---

    def list_sessions(self) -> list[SessionMetadata]:
        return self.store.list_sessions()

    def create_session(self, *, title: str = "New Session") -> SessionMetadata:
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
        self._hub.ensure(meta.id)
        with self._lock:
            self._active_session_id = meta.id
        self.broker.bind_session(
            meta.id,
            on_question_asked=self._hub.on_question_asked,
            on_question_resolved=self._hub.on_question_resolved,
            on_agreements_changed=self._on_agreements_changed,
            on_title_changed=self._on_title_changed,
        )
        self._hub.emit(meta.id, "context_usage", meta.context_usage.to_dict())
        self._hub.emit(
            meta.id,
            "agreements_changed",
            {"agreements": [a.to_dict() for a in meta.agreements]},
        )
        return meta

    def delete_session(self, session_id: str) -> bool:
        rt = self._hub.get(session_id)
        if rt is not None:
            with rt.lock:
                rt.deleted = True
            self.stop(session_id=session_id)
        with self._lock:
            deleting_active = session_id == self._active_session_id
        revoked_grant, closing_engine = self._hub.remove_session(session_id)
        if closing_engine is not None:
            self._hub.close_engine_background(closing_engine)
        self._permissions.revoke_session_grants(session_id)
        self.bridge.can_tx_gate().revoke_session_grants(session_id=session_id)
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

    # --- Interactive approvals, agreements, titling ---

    def _confirm_can_tx_if_interactive(
        self, session_id: str, request: CanTxConfirmationRequest
    ) -> CanTxApprovalDecision | None:
        if not self._permissions.is_interactive:
            return None
        block_reason = self.bridge.invoke(lambda: bus_exclusive_block_reason(self.bridge))
        if block_reason is not None:
            return CanTxApprovalDecision("deny", block_reason)
        return self.request_can_tx_confirmation(session_id, request, timeout_s=300.0)

    def request_can_tx_confirmation(
        self,
        session_id: str,
        request: CanTxConfirmationRequest,
        *,
        timeout_s: float | None = 300.0,
    ) -> CanTxApprovalDecision:
        """Block the calling MCP thread for an inline per-session CAN TX approval card."""
        return self._hub.await_can_tx_confirmation(session_id, request, timeout_s=timeout_s)

    def submit_can_tx_decision(self, request_id: str, decision: CanTxApprovalDecision) -> bool:
        return self._hub.submit_can_tx_decision(request_id, decision)

    def _on_agreements_changed(self, session_id: str, agreements: list[SessionAgreement]) -> None:
        self._hub.emit(
            session_id, "agreements_changed", {"agreements": [a.to_dict() for a in agreements]}
        )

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
            self.store, sid, agreement_id, AgreementPatch(title=title, detail=detail, status=status)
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
        self._hub.emit(session_id, "session_updated", {"session_id": session_id, "title": title})

    def rename_session(
        self, session_id: str, title: str, *, source: str = "user"
    ) -> SessionMetadata:
        cleaned = _clean_session_title(title, max_len=64)
        meta = self._auto_title.guard.rename(self.store, session_id, cleaned, source=source)
        if cleaned:
            self._hub.emit(
                session_id, "session_updated", {"session_id": session_id, "title": cleaned}
            )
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
        self._auto_title.schedule(
            session_id, cfg, allow_refine=allow_refine, force=force, target_turns=target_turns
        )

    def request_auto_title(self, session_id: str | None = None) -> bool:
        sid = self._resolve_session_id(session_id)
        try:
            cfg = self.build_engine_config(session_id=sid)
        except Exception:  # noqa: BLE001
            return False
        self.schedule_auto_title(sid, cfg, allow_refine=True, force=True)
        return True

    def submit_question_answer(
        self, request_id: str, answers: dict[str, Any], *, cancelled: bool = False
    ) -> bool:
        return self.broker.submit_question_answer(request_id, answers, cancelled=cancelled)

    def is_waiting_for_permission(self, session_id: str | None = None) -> bool:
        return self._permissions.is_waiting(session_id)

    def _pending_permission_requests(self, session_id: str) -> list[dict[str, Any]]:
        return self._permissions.pending_requests(session_id)

    def set_interactive_permissions(self, enabled: bool) -> None:  # noqa: FBT001
        self._permissions.set_interactive(enabled)

    def revoke_tool_permission_grants(self, session_id: str | None = None) -> None:
        self._permissions.revoke_session_grants(self._resolve_session_id(session_id))

    def submit_tool_permission(self, request_id: str, decision: str, *, note: str = "") -> bool:
        return self._permissions.submit_decision(request_id, decision, note=note)

    def cancel_all_permissions(self) -> None:
        self._permissions.cancel_all()

    def request_tool_permission(
        self, session_id: str, req: ToolPermissionRequest, *, timeout_s: float | None = None
    ) -> ToolPermissionDecision:
        return self._permissions.request_permission(session_id, req, timeout_s=timeout_s)

    # --- Engine configuration & model discovery ---

    def build_engine_config(
        self,
        engine_override: str | None = None,
        *,
        binary_override: str | None = None,
        session_id: str | None = None,
    ) -> EngineConfig:
        return build_agent_engine_config(
            self, engine_override, binary_override=binary_override, session_id=session_id
        )

    _build_engine_config = build_engine_config

    def get_engine(self, engine_name: str, *, session_id: str | None = None) -> AgentEngine:
        return self._hub.get_engine(self._resolve_session_id(session_id), engine_name)

    def load_models(
        self,
        *,
        engine_name: str | None = None,
        binary_override: str | None = None,
        force: bool = False,
    ) -> ModelCatalog:
        cfg = self.build_engine_config(engine_override=engine_name, binary_override=binary_override)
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
        self, token: str, *, read_only: bool = False
    ) -> tuple[McpServerEndpoint, ...]:
        return build_agent_mcp_endpoints(self, token, read_only=read_only)

    _build_mcp_endpoints = build_mcp_endpoints

    def resolve_images(
        self, session_id: str, attachments: Sequence[UiAttachment]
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
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a user message or slash command to the target session."""
        cleaned = text.strip()
        if not cleaned and not attachments:
            return {"accepted": False, "error": "Message is empty."}

        sid = self._resolve_session_id(session_id)
        slash = parse_slash_command(cleaned)
        if slash is not None:
            return dispatch_slash_command(
                self, slash[0], slash[1], attachments, blocking=blocking, session_id=sid
            )

        rt = self._hub.ensure(sid)
        msg_id = client_message_id or new_agent_id("cmsg")
        item = QueuedMessage(client_message_id=msg_id, text=cleaned, attachments=tuple(attachments))
        if not self.try_begin_turn("running", "Starting agent turn", session_id=sid):
            added = rt.queue.enqueue(item)
            if self.session_status(sid) != "stopping":
                rt.queue.set_paused(False)
            self._emit_queue(sid)
            if added and not self.is_session_busy(sid):
                self.resume_queue(blocking=blocking, session_id=sid)
                return {"accepted": True, "queued": False, "client_message_id": msg_id}
            return {"accepted": added, "queued": True, "client_message_id": msg_id}

        if not rt.queue.mark_seen(msg_id):
            self.set_status("idle", session_id=sid)
            return {"accepted": False, "duplicate": True, "client_message_id": msg_id}

        return self.launch_background(
            lambda: self._run_turn_and_drain(sid, item, allow_auto_title=not blocking),
            blocking=blocking,
            session_id=sid,
        )

    def resume_queue(self, *, blocking: bool = False, session_id: str | None = None) -> bool:
        sid = self._resolve_session_id(session_id)
        rt = self._hub.ensure(sid)
        rt.queue.set_paused(False)
        self._emit_queue(sid)
        if not self.try_begin_turn("running", "Starting agent turn", session_id=sid):
            return False
        nxt = rt.queue.pop_next()
        if nxt is None:
            self.set_status("idle", session_id=sid)
            return False
        self._emit_queue(sid)
        self.launch_background(
            lambda: self._run_turn_and_drain(sid, nxt, allow_auto_title=not blocking),
            blocking=blocking,
            session_id=sid,
        )
        return True

    def remove_queued(self, client_message_id: str, *, session_id: str | None = None) -> bool:
        sid = self._resolve_session_id(session_id)
        removed = self._hub.ensure(sid).queue.remove(client_message_id)
        if removed:
            self._emit_queue(sid)
        return removed

    def clear_queue(self, *, session_id: str | None = None) -> int:
        sid = self._resolve_session_id(session_id)
        count = self._hub.ensure(sid).queue.clear()
        self._emit_queue(sid)
        return count

    def pause_queue_if_non_empty(self, *, session_id: str | None = None) -> None:
        sid = self._resolve_session_id(session_id)
        rt = self._hub.get(sid)
        if rt is None:
            return
        rt.queue.pause_if_non_empty()
        self._emit_queue(sid)

    def _emit_queue(self, session_id: str) -> None:
        rt = self._hub.get(session_id)
        if rt is None:
            return
        items, paused = rt.queue.snapshot()
        self._hub.emit(
            session_id,
            "queue_changed",
            {"items": [i.to_dict() for i in items], "paused": paused},
        )

    def launch_background(
        self,
        fn: Callable[[], None],
        *,
        blocking: bool = False,
        preserve_draft: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if blocking:
            fn()
            return {"accepted": True, "preserve_draft": preserve_draft}
        sid = self._resolve_session_id(session_id)
        rt = self._hub.ensure(sid)
        worker = threading.Thread(target=fn, daemon=True, name=f"dashboard-chat-agent-{sid[-6:]}")
        with rt.lock:
            rt.worker = worker
        worker.start()
        return {"accepted": True, "preserve_draft": preserve_draft}

    def drain_queue_from_worker(
        self, *, allow_auto_title: bool = True, session_id: str | None = None
    ) -> None:
        sid = self._resolve_session_id(session_id)
        rt = self._hub.get(sid)
        if rt is None:
            return
        while True:
            if self.is_cancel_requested_for(sid) or self.is_session_deleted(sid):
                self.pause_queue_if_non_empty(session_id=sid)
                return
            nxt = rt.queue.pop_next()
            if nxt is None:
                return
            self._emit_queue(sid)
            ok = self._execute_turn(
                sid,
                nxt.text,
                attachments=nxt.attachments,
                client_message_id=nxt.client_message_id,
                allow_auto_title=allow_auto_title,
                emit_idle_on_finish=False,
            )
            if not ok:
                self.pause_queue_if_non_empty(session_id=sid)
                return

    def _run_turn_and_drain(
        self, session_id: str, first: QueuedMessage, *, allow_auto_title: bool = True
    ) -> None:
        ok = self._execute_turn(
            session_id,
            first.text,
            attachments=first.attachments,
            client_message_id=first.client_message_id,
            allow_auto_title=allow_auto_title,
            emit_idle_on_finish=False,
        )
        if ok:
            self.drain_queue_from_worker(allow_auto_title=allow_auto_title, session_id=session_id)
        else:
            self.pause_queue_if_non_empty(session_id=session_id)
        if not self.is_session_deleted(session_id) and self.session_status(session_id) != "error":
            self.set_status("idle", session_id=session_id)

    def _execute_turn(  # noqa: PLR0913
        self,
        session_id: str,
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
                session_id=session_id,
                attachments=attachments,
                client_message_id=client_message_id,
                read_only=read_only,
                isolated_thread=isolated_thread,
                allow_auto_title=allow_auto_title,
                emit_idle_on_finish=emit_idle_on_finish,
            ),
        )

    def _run_compact(
        self, *, emit_idle_after: bool = True, session_id: str | None = None
    ) -> CompactionResult:
        return run_compact_turn(self, emit_idle_after=emit_idle_after, session_id=session_id)

    def _run_selfcheck(
        self, *, full: bool = False, emit_idle_after: bool = True, session_id: str | None = None
    ) -> SelfCheckReport:
        return run_selfcheck_turn(
            self, full=full, emit_idle_after=emit_idle_after, session_id=session_id
        )

    def stop(self, session_id: str | None = None) -> None:
        sid = self._resolve_session_id(session_id)
        rt, engine = self._hub.mark_stopping(sid)
        if rt is None:
            return
        self.broker.cancel_questions_for_session(sid)
        self._permissions.cancel_session(sid)
        self.pause_queue_if_non_empty(session_id=sid)
        if engine is not None:
            _safe_call("engine cancel", engine.cancel)

    def close(self) -> None:
        self._auto_title.close()
        set_session_can_tx = getattr(self.bridge, "set_session_can_tx_confirmer", None)
        if callable(set_session_can_tx):
            set_session_can_tx(None)
        for sid in self._hub.all_session_ids():
            self.stop(session_id=sid)
        self.broker.cancel_all_questions()
        self.cancel_all_permissions()
        self._hub.close_all()


__all__ = [
    "KNOWN_SLASH_COMMANDS",
    "ChatAgent",
    "ChatQueue",
    "EngineFactory",
    "EventListener",
    "SessionRuntime",
    "SessionStatusSummary",
    "SessionViewSnapshot",
    "parse_slash_command",
]
