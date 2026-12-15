"""ChatAgent orchestrator: sessions, queue, slash commands, grants, and streaming events."""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import replace
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Sequence

from tools.can_dashboard import MCP_DASHBOARD_SERVER_NAME
from tools.can_dashboard.agent.acp_engine import create_engine
from tools.can_dashboard.agent.engine import (
    AgentEngine,
    CompactionResult,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    ImageInput,
    McpServerEndpoint,
    ToolPermissionDecision,
    ToolPermissionRequest,
)
from tools.can_dashboard.agent.selfcheck import SelfCheckReport, run_selfcheck
from tools.can_dashboard.agent.session_store import SessionStore
from tools.can_dashboard.agent.system_prompt import (
    build_dynamic_context_snapshot,
    build_system_prompt,
)
from tools.can_dashboard.agent.types import (
    AgentEvent,
    AgentTurnStatus,
    ChatMessage,
    ContextUsage,
    ModelCatalog,
    QueuedMessage,
    QuestionRequest,
    QuestionResponse,
    SessionAgreement,
    SessionMetadata,
    ToolActivityRecord,
    UiAttachment,
    new_agent_id,
)
from tools.can_dashboard.mcp.grants import ConnectionGrant, ToolActivity
from tools.can_dashboard.mcp.server import DashboardMcpServer
from tools.can_dashboard.mcp.tools_chat import ChatToolsBroker, register_chat_tools

EventListener = Callable[[AgentEvent], None]
EngineFactory = Callable[[str], AgentEngine]

KNOWN_SLASH_COMMANDS: frozenset[str] = frozenset({"/compact", "/debug", "/selfcheck"})
_SLASH_TOKEN_RE = re.compile(r"^(/[A-Za-z][A-Za-z0-9_-]*)(?:\s+(.*))?$", re.DOTALL)
_TRIVIAL_OPENERS: frozenset[str] = frozenset({
    "hi",
    "hello",
    "hey",
    "test",
    "ok",
    "okay",
    "yes",
    "no",
    "привет",
    "здравствуй",
    "здравствуйте",
    "хай",
    "ку",
    "тест",
    "да",
    "нет",
    "ок",
})


def _clean_session_title(raw: str, *, max_len: int = 56) -> str:
    """Normalize a candidate session title to a single clean line without mid-word truncation."""
    single = " ".join((raw or "").splitlines()).strip()
    for prefix in ("title:", "session title:", "название:", "заголовок:"):
        if single.lower().startswith(prefix):
            single = single[len(prefix) :].strip()
    single = single.strip(" \"'`«»*#-_.,:;!?")
    if not single:
        return ""
    if len(single) <= max_len:
        return single
    cut = single[:max_len].rsplit(" ", 1)[0].strip()
    return (cut or single[:max_len].strip()) + "..."


def _is_substantive_prompt(text: str) -> bool:
    """Return True if a user prompt carries a real task rather than a trivial greeting/ack."""
    cleaned = " ".join((text or "").splitlines()).strip()
    if not cleaned:
        return False
    low = cleaned.strip(" !?.:;,").lower()
    if low in _TRIVIAL_OPENERS or len(low) < 8:
        return False
    return True


def _heuristic_title(text: str) -> str | None:
    """Derive a fallback word-boundary title from the first substantive user prompt."""
    if not _is_substantive_prompt(text):
        return None
    cleaned = " ".join((text or "").splitlines()).strip()
    return _clean_session_title(cleaned, max_len=44) or None


def parse_slash_command(text: str) -> tuple[str, str] | None:
    """Parse a leading slash command while treating filesystem paths as plain text.

    Returns ``(command, arg_text)`` where ``command`` is one of ``'/compact'``,
    ``'/debug'``, ``'/selfcheck'``, or ``'unknown:<token>'``, or ``None`` for
    normal user messages (including Unix file paths like ``/Users/...``).
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    first_token = stripped.split(None, 1)[0]
    # A path contains a second slash (e.g. /Users/me/file) or a file extension (.mlg/.bin).
    if "/" in first_token[1:] or "." in first_token[1:]:
        return None
    match = _SLASH_TOKEN_RE.match(stripped)
    if match is None:
        return None
    cmd = match.group(1).lower()
    arg = (match.group(2) or "").strip()
    if cmd in KNOWN_SLASH_COMMANDS:
        return cmd, arg
    return f"unknown:{cmd}", arg


class ChatQueue:
    """Thread-safe idempotent message queue with auto-drain and pause-on-error semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[QueuedMessage] = deque()
        self._seen_ids: set[str] = set()
        self._paused: bool = False

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused) and bool(self._items)

    def has_items(self) -> bool:
        with self._lock:
            return bool(self._items)

    def pause_if_non_empty(self) -> bool:
        with self._lock:
            if self._items:
                self._paused = True
                return True
            self._paused = False
            return False

    def enqueue(self, item: QueuedMessage) -> bool:
        with self._lock:
            if item.client_message_id in self._seen_ids:
                return False
            self._seen_ids.add(item.client_message_id)
            self._items.append(item)
            return True

    def mark_seen(self, client_message_id: str) -> bool:
        """Record a client_message_id as seen; returns False if already processed."""
        with self._lock:
            if client_message_id in self._seen_ids:
                return False
            self._seen_ids.add(client_message_id)
            return True

    def pop_next(self) -> QueuedMessage | None:
        with self._lock:
            if self._paused or not self._items:
                return None
            nxt = self._items.popleft()
            if not self._items:
                self._paused = False
            return nxt

    def remove(self, client_message_id: str) -> bool:
        with self._lock:
            kept = deque(m for m in self._items if m.client_message_id != client_message_id)
            removed = len(kept) != len(self._items)
            self._items = kept
            if not self._items:
                self._paused = False
            return removed

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            self._paused = False
            return count

    def snapshot(self) -> tuple[list[QueuedMessage], bool]:
        with self._lock:
            return list(self._items), self._paused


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
        self._cancel_requested = threading.Event()
        self._queue = ChatQueue()
        self._model_catalog_cache: dict[tuple[str, str], ModelCatalog] = {}
        self._auto_title_inflight: set[str] = set()
        self._pending_question_requests: dict[str, QuestionRequest] = {}
        self._active_turn_qa_recorder: Callable[[dict[str, Any]], None] | None = None
        self._session_allow_all: set[str] = set()
        self._session_allowed_scopes: dict[str, set[str]] = {}
        self._interactive_permissions: bool = False
        self._pending_permissions: dict[
            str, tuple[threading.Event, list[ToolPermissionDecision], ToolPermissionRequest]
        ] = {}

        # Load most recent session or create an initial empty session.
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

    def _emit(self, kind: AgentEvent.__annotations__["kind"], payload: dict[str, Any] | None = None) -> None:  # type: ignore[valid-type]
        sid = self._active_session_id or ""
        event = AgentEvent(kind=kind, session_id=sid, payload=dict(payload or {}))
        with self._lock:
            listeners = tuple(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:
                pass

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
        assert self._active_session_id is not None
        return self._active_session_id

    def active_metadata(self) -> SessionMetadata:
        return self.store.load_metadata(self.active_session_id)

    def active_messages(self) -> list[ChatMessage]:
        return self.store.load_messages(self.active_session_id)

    def queue_snapshot(self) -> tuple[list[QueuedMessage], bool]:
        return self._queue.snapshot()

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

    def delete_session(self, session_id: str) -> bool:
        if session_id == self._active_session_id and self.is_busy:
            self.stop()
        with self._lock:
            revoked_grant = self._grants_by_session.pop(session_id, None)
            if self._grant is revoked_grant:
                self._grant = None
            self._session_allow_all.discard(session_id)
            self._session_allowed_scopes.pop(session_id, None)
        if revoked_grant is not None:
            try:
                revoked_grant.revoke()
            except Exception:
                pass
        deleted = self.store.delete_session(session_id)
        if session_id == self._active_session_id:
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
        if req is not None:
            items = [
                {
                    "header": q.header,
                    "question": q.question,
                    "answer": resp.answers.get(q.header or f"q{idx}", ""),
                }
                for idx, q in enumerate(req.questions)
            ]
            qa_title = req.title
        else:
            items = [
                {"header": str(k), "question": str(k), "answer": v}
                for k, v in resp.answers.items()
            ]
            qa_title = ""
        qa_part: dict[str, Any] = {
            "type": "question_answer",
            "request_id": resp.request_id,
            "title": qa_title,
            "cancelled": bool(resp.cancelled),
            "items": items,
        }
        if qa_recorder is not None:
            try:
                qa_recorder(qa_part)
            except Exception:
                pass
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
        meta = self.store.load_metadata(sid)
        now = time.time()
        agr = SessionAgreement(
            id=new_agent_id("agr"),
            title=title.strip(),
            detail=detail.strip(),
            status="active",
            created_at=now,
            updated_at=now,
        )
        meta.agreements.append(agr)
        self.store.save_metadata(meta)
        self._on_agreements_changed(sid, list(meta.agreements))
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
        meta = self.store.load_metadata(sid)
        for idx, cur in enumerate(meta.agreements):
            if cur.id == agreement_id:
                new_status = cur.status
                if status in ("active", "revoked"):
                    new_status = status  # type: ignore[assignment]
                updated = replace(
                    cur,
                    title=(title.strip() if title is not None and title.strip() else cur.title),
                    detail=(detail.strip() if detail is not None and detail.strip() else cur.detail),
                    status=new_status,
                    updated_at=time.time(),
                )
                meta.agreements[idx] = updated
                self.store.save_metadata(meta)
                self._on_agreements_changed(sid, list(meta.agreements))
                return updated
        return None

    def delete_agreement(self, agreement_id: str) -> bool:
        sid = self.active_session_id
        meta = self.store.load_metadata(sid)
        before = len(meta.agreements)
        meta.agreements = [a for a in meta.agreements if a.id != agreement_id]
        if len(meta.agreements) == before:
            return False
        self.store.save_metadata(meta)
        self._on_agreements_changed(sid, list(meta.agreements))
        return True

    def _on_title_changed(self, session_id: str, title: str) -> None:
        self._emit("session_updated", {"session_id": session_id, "title": title})

    def rename_session(
        self, session_id: str, title: str, *, source: str = "user"
    ) -> SessionMetadata:
        cleaned = _clean_session_title(title, max_len=64)
        meta = self.store.load_metadata(session_id)
        if cleaned:
            meta.title = cleaned
            meta.title_source = source
            self.store.save_metadata(meta)
            self._emit("session_updated", {"session_id": session_id, "title": cleaned})
        return meta

    def _schedule_auto_title(
        self,
        session_id: str,
        cfg: EngineConfig,
        *,
        allow_refine: bool = False,
        force: bool = False,
        target_turns: int = 0,
    ) -> None:
        """Ask the configured engine in an isolated one-shot worker to name or refine the session title."""
        with self._lock:
            if session_id in self._auto_title_inflight:
                return
            self._auto_title_inflight.add(session_id)

        def _worker() -> None:
            temp_engine: AgentEngine | None = None
            candidate = ""
            first_substantive = ""
            try:
                meta = self.store.load_metadata(session_id)
                if not force:
                    if meta.title_source == "user":
                        return
                    if not allow_refine and meta.title_source == "auto_model":
                        return
                msgs = self.store.load_messages(session_id)
                dialog_msgs = [m for m in msgs if m.role in {"user", "assistant"}]
                substantive_count = sum(
                    1 for m in dialog_msgs if m.role == "user" and _is_substantive_prompt(m.text)
                )
                effective_turns = max(int(target_turns), substantive_count)
                for m in dialog_msgs:
                    if m.role == "user" and _is_substantive_prompt(m.text):
                        first_substantive = " ".join((m.text or "").split())[:240]
                        break
                selected_msgs = (
                    dialog_msgs
                    if len(dialog_msgs) <= 10
                    else [*dialog_msgs[:2], *dialog_msgs[-8:]]
                )
                excerpt_lines: list[str] = []
                for msg in selected_msgs:
                    snippet = " ".join((msg.text or "").split())[:240]
                    if snippet:
                        excerpt_lines.append(f"{msg.role}: {snippet}")
                if not excerpt_lines:
                    return
                is_refine = (
                    allow_refine
                    and not force
                    and bool(meta.title)
                    and meta.title != "New Session"
                )
                if is_refine:
                    title_prompt = (
                        f"Current session title: {meta.title}\n\n"
                        "Review the conversation below. If the current title already accurately "
                        "summarizes the main engineering task of this conversation, return ONLY "
                        "the single word KEEP. Otherwise (especially if the current title only "
                        "reflects an introductory check such as available MCP servers, ping, or "
                        "connection check, or an earlier subtopic and the user moved on to a "
                        "concrete main task), return ONLY a concise 2-5 word noun-phrase topic "
                        "title in the user's language (like 'Настройка карты 1', 'Детонация на "
                        "высоких оборотах', or 'Виртуальный канал STFT'). Do NOT copy imperative "
                        "prompt phrasing, quotes, markdown, or a trailing period.\n\n"
                        + "\n".join(excerpt_lines)
                    )
                else:
                    title_prompt = (
                        "Generate a concise 2-5 word noun-phrase topic title summarizing the MAIN "
                        "engineering goal of this conversation in the user's language. Ignore "
                        "initial warm-up/capability checks (like 'ping' or 'Какие mcp доступны?') "
                        "if later messages establish a concrete task. Use a crisp topic name like "
                        "'Настройка карты 1', 'Виртуальный канал STFT', or 'Проверка UDS-запроса' "
                        "(do NOT copy the user's imperative prompt phrasing like 'Настрой мне...' "
                        "or 'Создай...'). Return ONLY the plain title text with no quotes, "
                        "no markdown, and no trailing period.\n\n"
                        + "\n".join(excerpt_lines)
                    )
                temp_engine = self._engine_factory(cfg.engine)
                res = temp_engine.run_turn(
                    cfg,
                    EngineTurnRequest(
                        prompt=title_prompt,
                        system_prompt=(
                            "You produce short 2-5 word noun-phrase topic titles only (or KEEP "
                            "when asked to review an already accurate title). Do not call tools."
                        ),
                        thread_id=None,
                        mcp_servers=(),
                        read_only=True,
                        idle_timeout_s=25.0,
                    ),
                )
                candidate = _clean_session_title(res.text, max_len=56)
                if is_refine and candidate.lower() == "keep":
                    latest = self.store.load_metadata(session_id)
                    if latest.title_source != "user":
                        latest.title_turns = max(int(latest.title_turns), effective_turns)
                        self.store.save_metadata(latest)
                elif candidate and candidate.lower() != "keep":
                    latest = self.store.load_metadata(session_id)
                    if force or (
                        latest.title_source != "user"
                        and (allow_refine or latest.title_source != "auto_model")
                    ):
                        latest.title = candidate
                        latest.title_source = "auto_model"
                        latest.title_turns = max(int(latest.title_turns), effective_turns)
                        self.store.save_metadata(latest)
                        self._emit("session_updated", {"session_id": session_id, "title": candidate})
            except Exception:
                pass
            finally:
                if not candidate and first_substantive and not allow_refine and not force:
                    try:
                        latest = self.store.load_metadata(session_id)
                        if latest.title_source == "default":
                            fallback = _heuristic_title(first_substantive)
                            if fallback:
                                latest.title = fallback
                                latest.title_source = "heuristic"
                                self.store.save_metadata(latest)
                                self._emit(
                                    "session_updated",
                                    {"session_id": session_id, "title": fallback},
                                )
                    except Exception:
                        pass
                if temp_engine is not None:
                    try:
                        temp_engine.close()
                    except Exception:
                        pass
                with self._lock:
                    self._auto_title_inflight.discard(session_id)

        threading.Thread(target=_worker, daemon=True, name="dashboard-auto-title").start()

    def request_auto_title(self, session_id: str | None = None) -> bool:
        """Manually trigger a model-backed auto-title refresh for a session."""
        sid = session_id or self.active_session_id
        try:
            cfg = self._build_engine_config()
        except Exception:
            return False
        self._schedule_auto_title(sid, cfg, allow_refine=True, force=True)
        return True

    def submit_question_answer(
        self, request_id: str, answers: dict[str, Any], *, cancelled: bool = False
    ) -> bool:
        return self.broker.submit_question_answer(request_id, answers, cancelled=cancelled)

    def is_waiting_for_permission(self) -> bool:
        with self._lock:
            return bool(self._pending_permissions)

    def set_interactive_permissions(self, enabled: bool) -> None:
        with self._lock:
            self._interactive_permissions = bool(enabled)

    def revoke_tool_permission_grants(self, session_id: str | None = None) -> None:
        sid = session_id or self.active_session_id
        with self._lock:
            self._session_allow_all.discard(sid)
            self._session_allowed_scopes.pop(sid, None)

    def submit_tool_permission(
        self,
        request_id: str,
        decision: str,
        *,
        note: str = "",
    ) -> bool:
        norm = decision if decision in {
            "deny",
            "allow_once",
            "allow_scope_session",
            "allow_all_session",
        } else "deny"
        with self._lock:
            entry = self._pending_permissions.get(request_id)
            if entry is None:
                return False
            ev, box, _req = entry
            if not box:
                box.append(ToolPermissionDecision(decision=norm, note=note))
            ev.set()
            return True

    def cancel_all_permissions(self) -> None:
        with self._lock:
            entries = list(self._pending_permissions.items())
        for rid, (ev, box, _req) in entries:
            if not box:
                box.append(ToolPermissionDecision(decision="deny", note="Cancelled"))
            ev.set()
            self._emit("permission_resolved", {"request_id": rid, "decision": "deny"})

    def request_tool_permission(
        self,
        session_id: str,
        req: ToolPermissionRequest,
        *,
        timeout_s: float | None = None,
    ) -> ToolPermissionDecision:
        """Evaluate session tool grants or block for interactive UI approval."""
        with self._lock:
            if session_id in self._session_allow_all:
                return ToolPermissionDecision("allow_all_session", "Approved via session Allow All")
            if req.scope_key in self._session_allowed_scopes.get(session_id, set()):
                return ToolPermissionDecision(
                    "allow_scope_session",
                    f"Approved via session grant ({req.scope_key})",
                )
            interactive = self._interactive_permissions

        if not interactive:
            return ToolPermissionDecision(
                "deny",
                f"Tool {req.display_label!r} requires interactive approval (no interactive UI attached).",
            )

        rid = req.request_id or new_agent_id("perm")
        full_req = replace(req, request_id=rid)
        ev = threading.Event()
        box: list[ToolPermissionDecision] = []
        with self._lock:
            prev_status = self._status
            self._pending_permissions[rid] = (ev, box, full_req)

        self._set_status("waiting_question", f"Approve tool: {full_req.display_label}")
        self._emit("permission_asked", full_req.to_dict())
        try:
            if timeout_s is None:
                ev.wait()
            else:
                ev.wait(timeout=max(0.05, float(timeout_s)))
            dec = (
                box[0]
                if box
                else ToolPermissionDecision("deny", "Tool permission request timed out.")
            )
            if dec.decision == "allow_scope_session":
                with self._lock:
                    self._session_allowed_scopes.setdefault(session_id, set()).add(
                        full_req.scope_key
                    )
            elif dec.decision == "allow_all_session":
                with self._lock:
                    self._session_allow_all.add(session_id)
            return dec
        finally:
            with self._lock:
                self._pending_permissions.pop(rid, None)
                cur_status = self._status
            self._emit(
                "permission_resolved",
                {
                    "request_id": rid,
                    "decision": box[0].decision if box else "deny",
                    "display_label": full_req.display_label,
                },
            )
            if cur_status == "waiting_question":
                restore = prev_status if prev_status not in {"idle", "error"} else "running"
                self._set_status(restore)

    # --- Engine configuration & model discovery ---

    def _build_engine_config(
        self,
        engine_override: str | None = None,
        *,
        binary_override: str | None = None,
    ) -> EngineConfig:
        agent_cfg = self.bridge.controller().settings.agent
        eng_name = (engine_override or agent_cfg.engine).strip().lower()
        if not eng_name:
            raise EngineError(
                "No CLI agent engine selected. Open Agent Settings to choose one of the 6 local CLIs."
            )
        repo_root = Path(agent_cfg.repo_root).expanduser().resolve() if agent_cfg.repo_root.strip() else None
        if repo_root is not None and not repo_root.is_dir():
            repo_root = None
        sdir = self.store.session_dir(self.active_session_id)
        resolved_binary = (
            binary_override.strip()
            if binary_override is not None
            else agent_cfg.cli_paths.get(eng_name, "").strip()
        )
        return EngineConfig(
            engine=eng_name,
            binary_override=resolved_binary,
            model=agent_cfg.model,
            effort=agent_cfg.effort,
            fast=bool(agent_cfg.fast),
            model_parameters=dict(agent_cfg.model_parameters),
            mcp_scope=agent_cfg.mcp_scope,
            cli_tool_policy=agent_cfg.cli_tool_policy,
            cwd=repo_root or sdir,
            session_dir=sdir,
        )

    def _get_engine(self, engine_name: str) -> AgentEngine:
        with self._lock:
            if self._engine is not None and self._engine_name == engine_name:
                return self._engine
            if self._engine is not None:
                try:
                    self._engine.close()
                except Exception:
                    pass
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
        # Always query models via an isolated engine instance so overlapping
        # settings probes or cancelled previews never disturb a live session.
        temp_eng = self._engine_factory(cfg.engine)
        try:
            catalog = temp_eng.list_models(cfg)
        finally:
            try:
                temp_eng.close()
            except Exception:
                pass
        with self._lock:
            self._model_catalog_cache[cache_key] = catalog
        return catalog

    def _build_mcp_endpoints(
        self, token: str, *, read_only: bool = False
    ) -> tuple[McpServerEndpoint, ...]:
        base = self.server.base_url
        if not base:
            raise EngineError("Local MCP server must be running to launch an agent turn.")
        endpoints = [
            McpServerEndpoint(
                name=MCP_DASHBOARD_SERVER_NAME,
                url=f"{base}/agent-mcp/dashboard",
                bearer_token=token,
                read_only=read_only,
            )
        ]
        agent_cfg = self.bridge.controller().settings.agent
        avail = set(self.server.available_extra_servers())
        if agent_cfg.expose_vq_kb and "vq_kb" in avail:
            endpoints.append(
                McpServerEndpoint(
                    name="vq_kb",
                    url=f"{base}/agent-mcp/vq_kb",
                    bearer_token=token,
                    read_only=True,
                )
            )
        if agent_cfg.expose_vq_consult and "vq_consult" in avail:
            endpoints.append(
                McpServerEndpoint(
                    name="vq_consult",
                    url=f"{base}/agent-mcp/vq_consult",
                    bearer_token=token,
                    read_only=True,
                )
            )
        return tuple(endpoints)

    def _resolve_images(
        self, session_id: str, attachments: Sequence[UiAttachment]
    ) -> tuple[ImageInput, ...]:
        images: list[ImageInput] = []
        for att in attachments:
            if not att.asset_id:
                continue
            path = self.store.resolve_asset_path(session_id, att.asset_id)
            if path is None:
                continue
            mime = att.mime_type or ""
            if mime.startswith("image/") or path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                raw = path.read_bytes()
                images.append(
                    ImageInput(
                        path=path,
                        mime_type=mime or "image/png",
                        base64_data=base64.b64encode(raw).decode("ascii"),
                        label=att.label,
                    )
                )
        return tuple(images)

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
            cmd, arg = slash
            if cmd.startswith("unknown:"):
                bad = cmd.split(":", 1)[1]
                err = f"Unknown slash command {bad!r}. Supported commands: /compact, /debug, /selfcheck."
                self._emit("error", {"error": err})
                return {"accepted": False, "error": err, "preserve_draft": True}
            if cmd == "/compact":
                if not blocking:
                    self._set_status("compacting", "Compacting conversation context")

                def _compact_and_drain() -> None:
                    res = self._run_compact(emit_idle_after=False)
                    if res.ok:
                        self._drain_queue_from_worker(allow_auto_title=not blocking)
                        if self.status != "error":
                            self._set_status("idle")
                    else:
                        self._queue.pause_if_non_empty()
                        self._emit_queue()

                return self._launch_background(
                    _compact_and_drain, blocking=blocking, preserve_draft=True
                )
            if cmd == "/selfcheck":
                full = arg.lower() == "full"
                if not blocking:
                    self._set_status("running", "Running /selfcheck")

                def _selfcheck_and_drain() -> None:
                    self._run_selfcheck(full=full, emit_idle_after=False)
                    self._drain_queue_from_worker(allow_auto_title=not blocking)
                    if self.status != "error":
                        self._set_status("idle")

                return self._launch_background(
                    _selfcheck_and_drain, blocking=blocking, preserve_draft=True
                )
            if cmd == "/debug":
                question = arg or "Inspect current dashboard state, protocol health, and any errors."
                if not blocking:
                    self._set_status("running", "Starting agent turn")

                def _debug_and_drain() -> None:
                    ok = self._execute_turn(
                        question,
                        attachments=tuple(attachments),
                        read_only=True,
                        isolated_thread=True,
                        allow_auto_title=not blocking,
                        emit_idle_on_finish=False,
                    )
                    if ok:
                        self._drain_queue_from_worker(allow_auto_title=not blocking)
                        if self.status != "error":
                            self._set_status("idle")
                    else:
                        self._queue.pause_if_non_empty()
                        self._emit_queue()
                        if self.status != "error":
                            self._set_status("idle")

                return self._launch_background(
                    _debug_and_drain,
                    blocking=blocking,
                )

        msg_id = client_message_id or new_agent_id("cmsg")
        item = QueuedMessage(
            client_message_id=msg_id,
            text=cleaned,
            attachments=tuple(attachments),
        )
        if self.is_busy:
            added = self._queue.enqueue(item)
            if self.status != "stopping":
                self._queue.set_paused(False)
            self._emit_queue()
            # Guard against the narrow race where the active worker went idle right as we enqueued.
            if added and not self.is_busy:
                self.resume_queue(blocking=blocking)
                return {"accepted": True, "queued": False, "client_message_id": msg_id}
            return {"accepted": added, "queued": True, "client_message_id": msg_id}

        if not self._queue.mark_seen(msg_id):
            return {"accepted": False, "duplicate": True, "client_message_id": msg_id}

        if not blocking:
            self._set_status("running", "Starting agent turn")
        return self._launch_background(
            lambda: self._run_turn_and_drain(item, allow_auto_title=not blocking),
            blocking=blocking,
        )

    def resume_queue(self, *, blocking: bool = False) -> bool:
        self._queue.set_paused(False)
        self._emit_queue()
        if self.is_busy:
            return False
        nxt = self._queue.pop_next()
        if nxt is None:
            return False
        self._emit_queue()
        if not blocking:
            self._set_status("running", "Starting agent turn")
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

    def _emit_queue(self) -> None:
        items, paused = self._queue.snapshot()
        self._emit(
            "queue_changed",
            {"items": [i.to_dict() for i in items], "paused": paused},
        )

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

    def _drain_queue_from_worker(self, *, allow_auto_title: bool = True) -> None:
        """Drain remaining queued messages sequentially on the active worker thread."""
        while True:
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
                self._queue.pause_if_non_empty()
                self._emit_queue()
                return

    def _run_turn_and_drain(
        self, first: QueuedMessage, *, allow_auto_title: bool = True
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
        if not ok:
            self._queue.pause_if_non_empty()
            self._emit_queue()
            if self.status != "error":
                self._set_status("idle")
            return
        self._drain_queue_from_worker(allow_auto_title=allow_auto_title)
        if self.status != "error":
            self._set_status("idle")

    def _execute_turn(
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
        self._cancel_requested.clear()
        sid = self.active_session_id
        meta = self.store.load_metadata(sid)

        # Auto-compact before the next user turn when enabled and context >= 80%.
        agent_cfg = self.bridge.controller().settings.agent
        if (
            not read_only
            and not isolated_thread
            and agent_cfg.auto_compact
            and meta.thread_id
            and meta.context_usage.near_limit
        ):
            self._run_compact(emit_idle_after=False)
            meta = self.store.load_metadata(sid)

        user_msg = ChatMessage(
            id=new_agent_id("msg"),
            role="user",
            text=text if not read_only else f"/debug {text}",
            attachments=attachments,
            client_message_id=client_message_id,
            metadata={"read_only": read_only},
        )
        self.store.append_message(sid, user_msg)
        all_user_msgs = [m for m in self.store.load_messages(sid) if m.role == "user"]
        user_turns = len(all_user_msgs)
        substantive_turns = sum(1 for m in all_user_msgs if _is_substantive_prompt(m.text))
        has_substantive_prompt = substantive_turns > 0
        title_needed = (
            has_substantive_prompt
            and meta.title_source not in {"auto_model", "user"}
        )
        title_review_needed = (
            meta.title_source == "auto_model"
            and substantive_turns >= 2
            and (meta.title_turns <= 1 or (substantive_turns - meta.title_turns) >= 3)
        )
        ctx_session_title = (
            meta.title
            if meta.title_source != "user" and meta.title and meta.title != "New Session"
            else ""
        )
        self._emit("message_added", user_msg.to_dict())
        self._set_status("running", "Starting agent turn")

        activities: list[ToolActivityRecord] = []
        turn_parts: list[dict[str, Any]] = []
        parts_lock = threading.Lock()

        def _record_qa_part(qa_part: dict[str, Any]) -> None:
            with parts_lock:
                turn_parts.append(dict(qa_part))

        with self._lock:
            self._active_turn_qa_recorder = _record_qa_part
        deactivate_grant: Callable[[], None] = lambda: None
        try:
            cfg = self._build_engine_config()
            engine = self._get_engine(cfg.engine)
            with self._lock:
                grant = self._grant
            if grant is None:
                raise EngineError("No active MCP session grant.")

            def _record_text_part(delta: str) -> None:
                if not delta:
                    return
                with parts_lock:
                    if turn_parts and turn_parts[-1].get("type") == "text":
                        turn_parts[-1]["text"] += delta
                    else:
                        turn_parts.append({"type": "text", "text": delta})
                self._emit("text_delta", {"delta": delta})

            def _record_thinking_part(delta: str) -> None:
                if not delta:
                    return
                with parts_lock:
                    if turn_parts and turn_parts[-1].get("type") == "thinking":
                        turn_parts[-1]["text"] += delta
                    else:
                        turn_parts.append({"type": "thinking", "text": delta})
                self._emit("thinking_delta", {"delta": delta})

            def _on_tool_activity(act: ToolActivity) -> None:
                status_norm = "done" if act.status == "ok" else str(act.status)
                err_detail = act.text if act.status == "error" else ""
                rec = ToolActivityRecord(
                    tool=act.tool,
                    label=act.text or act.tool,
                    status=status_norm,
                    duration_ms=int(round(act.duration_ms)),
                    arguments_preview=act.input_json or "",
                    result_preview=act.output_json or "",
                    error=err_detail,
                )
                with parts_lock:
                    if status_norm != "running":
                        activities.append(rec)
                        turn_parts.append({"type": "tool", "activity": rec.to_dict()})
                self._emit("tool_activity", rec.to_dict())

            deactivate_grant = grant.activate(
                on_activity=_on_tool_activity,
                read_only=read_only,
            )
            endpoints = self._build_mcp_endpoints(grant.token, read_only=read_only)
            known_tools = self.server.all_tool_names()
            extra_names = [
                ep.name for ep in endpoints if ep.name != MCP_DASHBOARD_SERVER_NAME
            ]
            sys_prompt = build_system_prompt(
                extra_servers=extra_names,
                prompt_fragments=self.server.system_prompt_fragments(),
            )
            ctx_block = build_dynamic_context_snapshot(
                self.bridge,
                attachments=attachments,
                agreements=meta.agreements,
                extra_servers=extra_names,
                read_only_turn=read_only,
                session_title_needed=title_needed,
                session_title=ctx_session_title,
                session_title_review=title_review_needed,
            )
            prompt_payload = f"{ctx_block}\n\n{text}"
            images = self._resolve_images(sid, attachments)

            callbacks = EngineTurnCallbacks(
                on_text_delta=_record_text_part,
                on_thinking_delta=_record_thinking_part,
                on_context_usage=lambda usage: self._emit("context_usage", usage.to_dict()),
            )

            def _on_permission_request(preq: ToolPermissionRequest) -> ToolPermissionDecision:
                dec = self.request_tool_permission(sid, preq)
                rec = ToolActivityRecord(
                    tool=preq.display_label,
                    label=preq.display_label if dec.allowed else f"{preq.display_label} (denied)",
                    status="done" if dec.allowed else "error",
                    duration_ms=0,
                    arguments_preview=preq.arguments_preview,
                    result_preview=dec.note if dec.allowed else "",
                    error="" if dec.allowed else (dec.note or "Denied by operator"),
                )
                with parts_lock:
                    activities.append(rec)
                    turn_parts.append({"type": "tool", "activity": rec.to_dict()})
                self._emit("tool_activity", rec.to_dict())
                return dec

            def _is_waiting_user() -> bool:
                return self.broker.is_waiting_for_question() or self.is_waiting_for_permission()

            thread_id = None if isolated_thread else meta.thread_id
            req = EngineTurnRequest(
                prompt=prompt_payload,
                system_prompt=sys_prompt,
                thread_id=thread_id,
                mcp_servers=endpoints,
                known_mcp_tools=known_tools,
                images=images,
                read_only=read_only,
                is_waiting_for_user=_is_waiting_user,
                on_permission_request=_on_permission_request,
            )

            try:
                result = engine.run_turn(cfg, req, callbacks=callbacks)
            except EngineError as err:
                if err.recoverable_thread and thread_id is not None and not isolated_thread:
                    # Automatic thread recovery with current workbench context and surviving agreements.
                    meta.thread_id = None
                    self.store.save_metadata(meta)
                    with parts_lock:
                        activities.clear()
                        turn_parts.clear()
                    retry_req = EngineTurnRequest(
                        prompt=prompt_payload,
                        system_prompt=sys_prompt,
                        thread_id=None,
                        mcp_servers=endpoints,
                        known_mcp_tools=known_tools,
                        images=images,
                        read_only=read_only,
                        is_waiting_for_user=_is_waiting_user,
                        on_permission_request=_on_permission_request,
                    )
                    result = engine.run_turn(cfg, retry_req, callbacks=callbacks)
                else:
                    raise

            # Reload metadata in case manage_session_agreements updated it during the turn.
            meta = self.store.load_metadata(sid)
            meta.engine = cfg.engine
            meta.model = cfg.model
            meta.effort = cfg.effort
            if not isolated_thread and result.thread_id:
                meta.thread_id = result.thread_id
            if result.context_usage is not None and not isolated_thread:
                meta.context_usage = result.context_usage
            self.store.save_metadata(meta)

            with parts_lock:
                final_parts = tuple(dict(p) for p in turn_parts)
                final_activities = tuple(activities)
            final_text = result.text
            if not final_text.strip() and not result.stopped and final_activities:
                final_text = (
                    "_(Turn ended without a final reply after tool calls. "
                    "Send a follow-up message if you want me to continue.)_"
                )
                final_parts = (*final_parts, {"type": "text", "text": final_text})
            assistant_msg = ChatMessage(
                id=new_agent_id("msg"),
                role="assistant",
                text=final_text,
                thinking=result.thinking,
                tool_activities=final_activities,
                parts=final_parts,
                metadata={
                    "stopped": result.stopped,
                    "read_only": read_only,
                    "engine": cfg.engine,
                    "model": cfg.model,
                },
            )
            self.store.append_message(sid, assistant_msg)
            self._emit("message_added", assistant_msg.to_dict())
            self._emit(
                "turn_done",
                {
                    "message_id": assistant_msg.id,
                    "stopped": result.stopped,
                    "context_usage": meta.context_usage.to_dict(),
                },
            )
            if emit_idle_on_finish:
                self._set_status("idle")
            if (
                allow_auto_title
                and not result.stopped
                and has_substantive_prompt
                and meta.title_source != "user"
            ):
                if user_turns <= 3 and meta.title_source not in {"auto_model", "user"}:
                    self._schedule_auto_title(
                        sid, cfg, allow_refine=False, target_turns=substantive_turns
                    )
                elif (
                    meta.title_source == "auto_model"
                    and substantive_turns >= 2
                    and (meta.title_turns <= 1 or (substantive_turns - meta.title_turns) >= 3)
                ):
                    self._schedule_auto_title(
                        sid, cfg, allow_refine=True, target_turns=substantive_turns
                    )
            return not result.stopped
        except Exception as error:
            err_text = str(error) or type(error).__name__
            self._emit("error", {"error": err_text})
            self._set_status("error", err_text)
            return False
        finally:
            with self._lock:
                self._active_turn_qa_recorder = None
            try:
                deactivate_grant()
            except Exception:
                pass

    def _run_compact(self, *, emit_idle_after: bool = True) -> CompactionResult:
        sid = self.active_session_id
        meta = self.store.load_metadata(sid)
        self._set_status("compacting", "Compacting conversation context")
        deactivate: Callable[[], None] = lambda: None
        try:
            cfg = self._build_engine_config()
            engine = self._get_engine(cfg.engine)
            with self._lock:
                grant = self._grant
            if grant is None:
                raise EngineError("No active MCP session grant.")
            deactivate = grant.activate(read_only=True)
            endpoints = self._build_mcp_endpoints(grant.token, read_only=True)
            extra_names = [
                ep.name for ep in endpoints if ep.name != MCP_DASHBOARD_SERVER_NAME
            ]
            sys_prompt = build_system_prompt(
                extra_servers=extra_names,
                prompt_fragments=self.server.system_prompt_fragments(),
            )
            res = engine.compact(
                cfg,
                thread_id=meta.thread_id,
                mcp_servers=endpoints,
                system_prompt=sys_prompt,
                current_usage=meta.context_usage,
            )
            meta = self.store.load_metadata(sid)
            if res.thread_id:
                meta.thread_id = res.thread_id
            if res.after_usage is not None:
                meta.context_usage = res.after_usage
            if res.ok:
                meta.compaction_count += 1
            self.store.save_metadata(meta)

            sys_msg = ChatMessage(
                id=new_agent_id("msg"),
                role="system",
                text=res.detail or ("Context compacted." if res.ok else "Compaction failed."),
                metadata={"compacted": res.ok},
            )
            self.store.append_message(sid, sys_msg)
            self._emit("message_added", sys_msg.to_dict())
            self._emit(
                "compacted",
                {
                    "ok": res.ok,
                    "detail": res.detail,
                    "context_usage": meta.context_usage.to_dict(),
                    "compaction_count": meta.compaction_count,
                },
            )
            if emit_idle_after:
                self._set_status("idle")
            return res
        except Exception as error:
            err_text = str(error) or type(error).__name__
            self._emit("error", {"error": err_text})
            self._set_status("error", err_text)
            return CompactionResult(ok=False, detail=err_text)
        finally:
            try:
                deactivate()
            except Exception:
                pass

    def _run_selfcheck(self, *, full: bool = False, emit_idle_after: bool = True) -> SelfCheckReport:
        sid = self.active_session_id
        self._set_status("running", "Running /selfcheck")
        try:
            agent_cfg = self.bridge.controller().settings.agent
            eng = None
            cfg = None
            if agent_cfg.engine:
                cfg = self._build_engine_config()
                eng = self._get_engine(cfg.engine)
            report = run_selfcheck(
                self.server,
                engine=eng,
                engine_config=cfg,
                full=full,
                mcp_endpoints_factory=lambda tok: self._build_mcp_endpoints(tok, read_only=True),
            )
            msg = ChatMessage(
                id=new_agent_id("msg"),
                role="system",
                text=report.to_markdown(),
                metadata={"selfcheck": report.to_dict()},
            )
            self.store.append_message(sid, msg)
            self._emit("message_added", msg.to_dict())
            if emit_idle_after:
                self._set_status("idle")
            return report
        except Exception as error:
            err_text = str(error) or type(error).__name__
            self._emit("error", {"error": err_text})
            self._set_status("error", err_text)
            return SelfCheckReport(ok=False, full=full, steps=())

    def stop(self) -> None:
        was_busy = self.is_busy
        self._cancel_requested.set()
        if was_busy:
            self._set_status("stopping", "Stopping active turn")
        self.broker.cancel_all_questions()
        self.cancel_all_permissions()
        self._queue.pause_if_non_empty()
        self._emit_queue()
        with self._lock:
            engine = self._engine
        if engine is not None:
            try:
                engine.cancel()
            except Exception:
                pass

    def close(self) -> None:
        self.stop()
        with self._lock:
            engine = self._engine
            self._engine = None
            grants = list(self._grants_by_session.values())
            self._grants_by_session.clear()
            self._grant = None
        if engine is not None:
            try:
                engine.close()
            except Exception:
                pass
        for grant in grants:
            try:
                grant.revoke()
            except Exception:
                pass
