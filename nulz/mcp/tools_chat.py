"""Chat MCP tools: ask_user_question, read_chat_attachment, manage_session_agreements."""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nulz.agent.types import (
    ChatQuestion,
    ChatQuestionOption,
    QuestionRequest,
    QuestionResponse,
    SessionAgreement,
    new_agent_id,
)
from nulz.mcp.bus_arbiter import current_mcp_session_id
from nulz.mcp.errors import McpToolError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.agent.session_store import SessionStore
    from nulz.agent.types import SessionMetadata

_LOGGER = logging.getLogger(__name__)

MAX_ATTACHMENT_CHUNK_CHARS = 16_000


class ChatToolsBroker:
    """Thread-safe broker connecting chat-interaction MCP tools to ChatAgent sessions."""

    def __init__(self, store: SessionStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._active_session_id: str | None = None
        self._on_question_asked: (
            Callable[[str, QuestionRequest, Callable[[], None]], bool] | None
        ) = None
        self._on_question_resolved: Callable[[str, QuestionResponse], None] | None = None
        self._on_agreements_changed: Callable[[str, list[SessionAgreement]], None] | None = None
        self._on_title_changed: Callable[[str, str], None] | None = None
        self._pending_questions: dict[
            str, tuple[str, threading.Event, list[QuestionResponse], QuestionRequest]
        ] = {}

    def bind_session(
        self,
        session_id: str | None,
        *,
        on_question_asked: (
            Callable[[str, QuestionRequest, Callable[[], None]], bool] | None
        ) = None,
        on_question_resolved: Callable[[str, QuestionResponse], None] | None = None,
        on_agreements_changed: Callable[[str, list[SessionAgreement]], None] | None = None,
        on_title_changed: Callable[[str, str], None] | None = None,
    ) -> None:
        with self._lock:
            self._active_session_id = session_id
            if on_question_asked is not None:
                self._on_question_asked = on_question_asked
            if on_question_resolved is not None:
                self._on_question_resolved = on_question_resolved
            if on_agreements_changed is not None:
                self._on_agreements_changed = on_agreements_changed
            if on_title_changed is not None:
                self._on_title_changed = on_title_changed

    def is_waiting_for_question(self, session_id: str | None = None) -> bool:
        with self._lock:
            if session_id is None:
                return bool(self._pending_questions)
            return any(
                sid == session_id for sid, _ev, _box, _req in self._pending_questions.values()
            )

    def pending_questions(self, session_id: str) -> list[QuestionRequest]:
        with self._lock:
            return [
                req for sid, _ev, _box, req in self._pending_questions.values() if sid == session_id
            ]

    def submit_question_answer(
        self,
        request_id: str,
        answers: dict[str, Any],
        *,
        cancelled: bool = False,
    ) -> bool:
        with self._lock:
            entry = self._pending_questions.get(request_id)
            if entry is None:
                return False
            sid, ev, box, _req = entry
            if box:
                return False
            resp = QuestionResponse(
                request_id=request_id,
                answers=dict(answers),
                cancelled=bool(cancelled),
            )
            box.append(resp)
            ev.set()
            cb = self._on_question_resolved
        if cb is not None:
            try:
                cb(sid, resp)
            except Exception:
                _LOGGER.debug("Question resolved callback failed", exc_info=True)
        return True

    def cancel_questions_for_session(self, session_id: str) -> int:
        with self._lock:
            ids = [
                rid
                for rid, (sid, _ev, _box, _req) in self._pending_questions.items()
                if sid == session_id
            ]
        count = 0
        for rid in ids:
            if self.submit_question_answer(rid, {}, cancelled=True):
                count += 1
        return count

    def cancel_all_questions(self) -> int:
        with self._lock:
            ids = list(self._pending_questions.keys())
        count = 0
        for rid in ids:
            if self.submit_question_answer(rid, {}, cancelled=True):
                count += 1
        return count

    def ask_user_question(
        self,
        request: QuestionRequest,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
    ) -> QuestionResponse:
        ev = threading.Event()
        box: list[QuestionResponse] = []
        resolved_sid = self.resolve_session_id(session_id or "")
        with self._lock:
            cb = self._on_question_asked
        if cb is None:
            return QuestionResponse(
                request_id=request.request_id,
                answers={},
                cancelled=True,
            )

        def _register_pending() -> None:
            with self._lock:
                self._pending_questions[request.request_id] = (resolved_sid, ev, box, request)

        try:
            accepted = cb(resolved_sid, request, _register_pending)
            if not accepted:
                with self._lock:
                    self._pending_questions.pop(request.request_id, None)
                return QuestionResponse(
                    request_id=request.request_id,
                    answers={},
                    cancelled=True,
                )
            waited = ev.wait() if timeout_s is None else ev.wait(timeout=timeout_s)
            if waited and box:
                return box[0]
            timeout_resp = QuestionResponse(
                request_id=request.request_id,
                answers={},
                cancelled=True,
            )
            resolved_cb: Callable[[str, QuestionResponse], None] | None = None
            with self._lock:
                self._pending_questions.pop(request.request_id, None)
                if not box:
                    box.append(timeout_resp)
                    resolved_cb = self._on_question_resolved
                else:
                    return box[0]
            if resolved_cb is not None:
                try:
                    resolved_cb(resolved_sid, timeout_resp)
                except Exception:
                    _LOGGER.debug("Question timeout resolved callback failed", exc_info=True)
            return timeout_resp
        finally:
            with self._lock:
                self._pending_questions.pop(request.request_id, None)

    def resolve_session_id(self, explicit_session_id: str = "") -> str:
        explicit = explicit_session_id.strip()
        ctx_sid = current_mcp_session_id()
        if ctx_sid is not None and ctx_sid:
            if explicit and explicit != ctx_sid:
                raise ValidationError(
                    f"session_id {explicit!r} does not match the authenticated agent session."
                )
            return ctx_sid
        if explicit:
            return explicit
        return self.active_session_id()

    def active_session_id(self) -> str:
        with self._lock:
            sid = self._active_session_id
        if sid is None or not sid:
            raise McpToolError("No active chat session is bound.")
        return sid

    def notify_agreements(self, session_id: str, agreements: list[SessionAgreement]) -> None:
        with self._lock:
            cb = self._on_agreements_changed
        if cb is not None:
            try:
                cb(session_id, agreements)
            except Exception:
                _LOGGER.debug("Agreements changed callback failed", exc_info=True)

    def notify_title(self, session_id: str, title: str) -> None:
        with self._lock:
            cb = self._on_title_changed
        if cb is not None:
            try:
                cb(session_id, title)
            except Exception:
                _LOGGER.debug("Title changed callback failed", exc_info=True)


def _parse_question_options(raw_options: object) -> tuple[ChatQuestionOption, ...]:
    opts: list[ChatQuestionOption] = []
    if not isinstance(raw_options, (list, tuple)):
        return ()
    for raw_opt in raw_options:
        if isinstance(raw_opt, str) and raw_opt.strip():
            opts.append(ChatQuestionOption(label=raw_opt.strip()))
        elif isinstance(raw_opt, dict) and str(raw_opt.get("label", "")).strip():
            opts.append(
                ChatQuestionOption(
                    label=str(raw_opt["label"]).strip(),
                    description=str(raw_opt.get("description", "")).strip(),
                )
            )
    return tuple(opts)


def _handle_ask_user_question(broker: ChatToolsBroker, args: dict[str, Any]) -> dict[str, Any]:
    raw_qs = args.get("questions")
    if not isinstance(raw_qs, list) or not (1 <= len(raw_qs) <= 4):
        raise ValidationError("questions must be a list of 1..4 question objects.")
    parsed_qs: list[ChatQuestion] = []
    for idx, item in enumerate(raw_qs):
        if not isinstance(item, dict) or not str(item.get("question", "")).strip():
            raise ValidationError(f"questions[{idx}].question must be a non-empty string.")
        multi = bool(item.get("multi_select", item.get("is_multi_select", False)))
        parsed_qs.append(
            ChatQuestion(
                question=str(item["question"]).strip(),
                header=str(item.get("header", "")).strip(),
                options=_parse_question_options(item.get("options")),
                multi_select=multi,
                allow_custom=bool(item.get("allow_custom", True)),
            )
        )
    req = QuestionRequest(
        request_id=new_agent_id("q"),
        title=str(args.get("title", "")).strip(),
        questions=tuple(parsed_qs),
    )
    explicit_sid = str(args.get("session_id", "")).strip()
    return broker.ask_user_question(req, session_id=explicit_sid).to_dict()


def _handle_read_chat_attachment(broker: ChatToolsBroker, args: dict[str, Any]) -> dict[str, Any]:
    att_id = str(args.get("attachment_id", "")).strip()
    if not att_id:
        raise ValidationError("attachment_id is required.")
    session_id = broker.resolve_session_id(str(args.get("session_id", "")))
    offset = max(0, int(args.get("offset", 0)))
    raw_limit = int(args.get("limit", MAX_ATTACHMENT_CHUNK_CHARS))
    limit = max(256, min(MAX_ATTACHMENT_CHUNK_CHARS, raw_limit))

    att = broker.store.find_attachment(session_id, att_id)
    asset_path = (
        broker.store.resolve_asset_path(session_id, att.asset_id)
        if (att is not None and att.asset_id is not None and bool(att.asset_id))
        else broker.store.resolve_asset_path(session_id, att_id)
    )
    if att is None and asset_path is None:
        raise McpToolError(f"Attachment not found in session: {att_id!r}")

    if asset_path is not None:
        mime = (att.mime_type if att is not None else "") or ""
        raw = asset_path.read_bytes()
        suffix = asset_path.suffix.lower()
        if mime.startswith("image/") or suffix in {".png", ".jpg", ".jpeg", ".webp"}:
            resolved_mime = mime or ("image/jpeg" if suffix in {".jpg", ".jpeg"} else "image/png")
            meta = {
                "attachment_id": att.id if att is not None else att_id,
                "asset_id": asset_path.name,
                "mime_type": resolved_mime,
                "size_bytes": len(raw),
                "comment": att.comment if att is not None else "",
            }
            return {
                "content": [
                    {
                        "type": "image",
                        "data": base64.b64encode(raw).decode("ascii"),
                        "mimeType": resolved_mime,
                    },
                    {
                        "type": "text",
                        "text": json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                    },
                ],
                "isError": False,
            }
        text = raw.decode("utf-8", errors="replace")
        chunk = text[offset : offset + limit]
        next_offset = offset + len(chunk) if (offset + len(chunk)) < len(text) else None
        return {
            "attachment_id": att.id if att is not None else att_id,
            "asset_id": asset_path.name,
            "label": att.label if att is not None else asset_path.name,
            "comment": att.comment if att is not None else "",
            "total_chars": len(text),
            "offset": offset,
            "next_offset": next_offset,
            "text": chunk,
        }

    if att is None:
        raise McpToolError(f"Attachment not found in session: {att_id!r}")
    return {
        "attachment_id": att.id,
        "kind": att.kind,
        "label": att.label,
        "comment": att.comment,
        "payload": att.payload,
    }


def _handle_manage_session_agreements(
    broker: ChatToolsBroker, args: dict[str, Any]
) -> dict[str, Any]:
    action = str(args.get("action", "list")).strip()
    if action not in {"list", "create", "update", "revoke"}:
        raise ValidationError("action must be 'list', 'create', 'update', or 'revoke'.")
    session_id = broker.resolve_session_id(str(args.get("session_id", "")))

    if action == "list":
        meta = broker.store.load_metadata(session_id)
        include_revoked = bool(args.get("include_revoked", False))
        items = [a.to_dict() for a in meta.agreements if include_revoked or a.status == "active"]
        return {"session_id": session_id, "agreements": items}

    now = time.time()
    if action == "create":
        title = str(args.get("title", "")).strip()
        detail = str(args.get("detail", "")).strip()
        if not title or not detail:
            raise ValidationError("title and detail are required for action='create'.")
        agr = SessionAgreement(
            id=new_agent_id("agr"),
            title=title,
            detail=detail,
            status="active",
            created_at=now,
            updated_at=now,
        )

        def _append_agreement(meta: SessionMetadata) -> bool:
            meta.agreements.append(agr)
            return True

        meta = broker.store.update_metadata(session_id, _append_agreement)
        broker.notify_agreements(session_id, list(meta.agreements))
        return {"action": "create", "agreement": agr.to_dict()}

    agr_id = str(args.get("id", "")).strip()
    if not agr_id:
        raise ValidationError(f"id is required for action={action!r}.")
    raw_title = args.get("title")
    raw_detail = args.get("detail")
    updated_slot: list[SessionAgreement] = []

    def _mutate_agreement(meta: SessionMetadata) -> bool:
        idx = next((i for i, a in enumerate(meta.agreements) if a.id == agr_id), -1)
        if idx < 0:
            raise McpToolError(f"Agreement not found: {agr_id!r}")
        cur = meta.agreements[idx]
        if action == "revoke":
            updated = replace(cur, status="revoked", updated_at=now)
        else:
            title = (str(raw_title).strip() if raw_title is not None else cur.title) or cur.title
            detail = (
                str(raw_detail).strip() if raw_detail is not None else cur.detail
            ) or cur.detail
            updated = replace(cur, title=title, detail=detail, updated_at=now)
        meta.agreements[idx] = updated
        updated_slot.append(updated)
        return True

    meta = broker.store.update_metadata(session_id, _mutate_agreement)
    broker.notify_agreements(session_id, list(meta.agreements))
    return {"action": action, "agreement": updated_slot[0].to_dict()}


def _handle_set_session_title(broker: ChatToolsBroker, args: dict[str, Any]) -> dict[str, Any]:
    raw = str(args.get("title", "")).strip()
    cleaned = " ".join(raw.splitlines()).strip(" \"'`«».,:;!?-")
    if not cleaned:
        raise ValidationError("title must be a non-empty string.")
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rsplit(" ", 1)[0].strip() or cleaned[:64].strip()
    session_id = broker.resolve_session_id(str(args.get("session_id", "")))
    msgs = broker.store.load_messages(session_id)
    substantive_count = sum(
        1
        for m in msgs
        if m.role == "user" and len(" ".join((m.text or "").split()).strip(" !?.:;,")) >= 8
    )
    updated = False

    def _apply_title(meta: SessionMetadata) -> bool:
        nonlocal updated
        if meta.title_source == "user":
            return False
        meta.title = cleaned
        meta.title_source = "auto_model"
        meta.title_turns = max(int(meta.title_turns), substantive_count)
        updated = True
        return True

    meta = broker.store.update_metadata(session_id, _apply_title)
    if not updated:
        return {
            "session_id": session_id,
            "updated": False,
            "reason": "user_locked",
            "title": meta.title,
        }
    broker.notify_title(session_id, cleaned)
    return {
        "session_id": session_id,
        "updated": True,
        "title": cleaned,
    }


def register_chat_tools(
    registry: ToolRegistry,
    broker: ChatToolsBroker,
    *,
    replace_existing: bool = True,
) -> None:
    """Register ask_user_question, read_chat_attachment, and manage_session_agreements."""
    registry.register(
        ToolSpec(
            name="ask_user_question",
            description=(
                "Ask the operator 1..4 structured multiple-choice or free-text questions "
                "inside the chat card and wait for their answer."
            ),
            input_schema={
                "type": "object",
                "required": ["questions"],
                "properties": {
                    "title": {"type": "string"},
                    "questions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 4,
                        "items": {
                            "type": "object",
                            "required": ["question"],
                            "properties": {
                                "question": {"type": "string"},
                                "header": {"type": "string"},
                                "multi_select": {"type": "boolean"},
                                "allow_custom": {"type": "boolean"},
                                "options": {
                                    "type": "array",
                                    "items": {
                                        "type": ["string", "object"],
                                        "properties": {
                                            "label": {"type": "string"},
                                            "description": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
            handler=lambda args: _handle_ask_user_question(broker, args),
            read_only=True,
        ),
        replace=replace_existing,
        owner_id="chat",
    )

    registry.register(
        ToolSpec(
            name="read_chat_attachment",
            description=(
                "Read a user-attached file, screenshot, or UI element payload from the current "
                "chat session by attachment_id (paginated for text, image block for PNG/JPEG)."
            ),
            input_schema={
                "type": "object",
                "required": ["attachment_id"],
                "properties": {
                    "attachment_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
            },
            handler=lambda args: _handle_read_chat_attachment(broker, args),
            read_only=True,
        ),
        replace=replace_existing,
        owner_id="chat",
    )

    registry.register(
        ToolSpec(
            name="manage_session_agreements",
            description=(
                "List, create, update, or revoke durable tuning session agreements "
                "that survive /compact."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["list", "create", "update", "revoke"]},
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "include_revoked": {"type": "boolean"},
                    "session_id": {"type": "string"},
                },
            },
            handler=lambda args: _handle_manage_session_agreements(broker, args),
            read_only=False,
        ),
        replace=replace_existing,
        owner_id="chat",
    )

    registry.register(
        ToolSpec(
            name="set_session_title",
            description=(
                "Set or update a concise 2-5 word noun-phrase topic title for the current chat "
                "session in the user's language (e.g. 'Fuel map review', not an imperative prompt "
                "copy). Also call this to refine an auto-generated title when the chat moves past "
                "an initial check (like available MCP servers) to a concrete main task."
            ),
            input_schema={
                "type": "object",
                "required": ["title"],
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Concise 2-5 word noun-phrase topic title without quotes.",
                    },
                    "session_id": {"type": "string"},
                },
            },
            handler=lambda args: _handle_set_session_title(broker, args),
            read_only=True,
        ),
        replace=replace_existing,
        owner_id="chat",
    )
