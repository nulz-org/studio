"""Chat-interaction MCP tools: ask_user_question, read_chat_attachment, manage_session_agreements."""

from __future__ import annotations

import base64
from dataclasses import replace
import json
import threading
import time
from typing import Any, Callable

from tools.can_dashboard.agent.session_store import SessionStore
from tools.can_dashboard.agent.types import (
    ChatQuestion,
    ChatQuestionOption,
    QuestionRequest,
    QuestionResponse,
    SessionAgreement,
    new_agent_id,
)
from tools.can_dashboard.mcp.errors import McpToolError, ValidationError
from tools.can_dashboard.mcp.protocol import ToolRegistry, ToolSpec

MAX_ATTACHMENT_CHUNK_CHARS = 16_000


class ChatToolsBroker:
    """Thread-safe broker connecting chat-interaction MCP tools to the active ChatAgent session."""

    def __init__(self, store: SessionStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._active_session_id: str | None = None
        self._on_question_asked: Callable[[QuestionRequest], None] | None = None
        self._on_question_resolved: Callable[[QuestionResponse], None] | None = None
        self._on_agreements_changed: Callable[[str, list[SessionAgreement]], None] | None = None
        self._on_title_changed: Callable[[str, str], None] | None = None
        self._pending_questions: dict[str, tuple[threading.Event, list[QuestionResponse]]] = {}

    def bind_session(
        self,
        session_id: str | None,
        *,
        on_question_asked: Callable[[QuestionRequest], None] | None = None,
        on_question_resolved: Callable[[QuestionResponse], None] | None = None,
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

    def is_waiting_for_question(self) -> bool:
        with self._lock:
            return bool(self._pending_questions)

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
            ev, box = entry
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
                cb(resp)
            except Exception:
                pass
        return True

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
        timeout_s: float | None = None,
    ) -> QuestionResponse:
        ev = threading.Event()
        box: list[QuestionResponse] = []
        with self._lock:
            cb = self._on_question_asked
            if cb is None:
                return QuestionResponse(
                    request_id=request.request_id,
                    answers={},
                    cancelled=True,
                )
            self._pending_questions[request.request_id] = (ev, box)
        try:
            cb(request)
            waited = ev.wait() if timeout_s is None else ev.wait(timeout=timeout_s)
            if not waited:
                return QuestionResponse(
                    request_id=request.request_id,
                    answers={},
                    cancelled=True,
                )
            return box[0] if box else QuestionResponse(
                request_id=request.request_id,
                answers={},
                cancelled=True,
            )
        finally:
            with self._lock:
                self._pending_questions.pop(request.request_id, None)

    def active_session_id(self) -> str:
        with self._lock:
            sid = self._active_session_id
        if not sid:
            raise McpToolError("No active chat session is bound.")
        return sid

    def notify_agreements(self, session_id: str, agreements: list[SessionAgreement]) -> None:
        with self._lock:
            cb = self._on_agreements_changed
        if cb is not None:
            try:
                cb(session_id, agreements)
            except Exception:
                pass

    def notify_title(self, session_id: str, title: str) -> None:
        with self._lock:
            cb = self._on_title_changed
        if cb is not None:
            try:
                cb(session_id, title)
            except Exception:
                pass


def register_chat_tools(
    registry: ToolRegistry,
    broker: ChatToolsBroker,
    *,
    replace_existing: bool = True,
) -> None:
    """Register ``ask_user_question``, ``read_chat_attachment``, and ``manage_session_agreements``."""

    def _ask_user_question(args: dict[str, Any]) -> dict[str, Any]:
        raw_qs = args.get("questions")
        if not isinstance(raw_qs, list) or not (1 <= len(raw_qs) <= 4):
            raise ValidationError("questions must be a list of 1..4 question objects.")
        parsed_qs: list[ChatQuestion] = []
        for idx, item in enumerate(raw_qs):
            if not isinstance(item, dict) or not str(item.get("question", "")).strip():
                raise ValidationError(f"questions[{idx}].question must be a non-empty string.")
            opts: list[ChatQuestionOption] = []
            for raw_opt in item.get("options") or ():
                if isinstance(raw_opt, str) and raw_opt.strip():
                    opts.append(ChatQuestionOption(label=raw_opt.strip()))
                elif isinstance(raw_opt, dict) and str(raw_opt.get("label", "")).strip():
                    opts.append(
                        ChatQuestionOption(
                            label=str(raw_opt["label"]).strip(),
                            description=str(raw_opt.get("description", "")).strip(),
                        )
                    )
            parsed_qs.append(
                ChatQuestion(
                    question=str(item["question"]).strip(),
                    header=str(item.get("header", "")).strip(),
                    options=tuple(opts),
                    multi_select=bool(item.get("multi_select", item.get("is_multi_select", False))),
                    allow_custom=bool(item.get("allow_custom", True)),
                )
            )
        req = QuestionRequest(
            request_id=new_agent_id("q"),
            title=str(args.get("title", "")).strip(),
            questions=tuple(parsed_qs),
        )
        resp = broker.ask_user_question(req)
        return resp.to_dict()

    def _read_chat_attachment(args: dict[str, Any]) -> dict[str, Any]:
        att_id = str(args.get("attachment_id", "")).strip()
        if not att_id:
            raise ValidationError("attachment_id is required.")
        session_id = str(args.get("session_id", "")).strip() or broker.active_session_id()
        offset = max(0, int(args.get("offset", 0)))
        limit = max(256, min(MAX_ATTACHMENT_CHUNK_CHARS, int(args.get("limit", MAX_ATTACHMENT_CHUNK_CHARS))))

        att = broker.store.find_attachment(session_id, att_id)
        asset_path = (
            broker.store.resolve_asset_path(session_id, att.asset_id)
            if (att is not None and att.asset_id)
            else broker.store.resolve_asset_path(session_id, att_id)
        )
        if att is None and asset_path is None:
            raise McpToolError(f"Attachment not found in session: {att_id!r}")

        if asset_path is not None:
            mime = (att.mime_type if att is not None else "") or ""
            raw = asset_path.read_bytes()
            if mime.startswith("image/") or asset_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                resolved_mime = mime or (
                    "image/jpeg" if asset_path.suffix.lower() in {".jpg", ".jpeg"} else "image/png"
                )
                meta = {
                    "attachment_id": att.id if att else att_id,
                    "asset_id": asset_path.name,
                    "mime_type": resolved_mime,
                    "size_bytes": len(raw),
                    "comment": att.comment if att else "",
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
                "attachment_id": att.id if att else att_id,
                "asset_id": asset_path.name,
                "label": att.label if att else asset_path.name,
                "comment": att.comment if att else "",
                "total_chars": len(text),
                "offset": offset,
                "next_offset": next_offset,
                "text": chunk,
            }

        assert att is not None
        return {
            "attachment_id": att.id,
            "kind": att.kind,
            "label": att.label,
            "comment": att.comment,
            "payload": att.payload,
        }

    def _manage_session_agreements(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).strip()
        if action not in {"list", "create", "update", "revoke"}:
            raise ValidationError("action must be 'list', 'create', 'update', or 'revoke'.")
        session_id = str(args.get("session_id", "")).strip() or broker.active_session_id()
        meta = broker.store.load_metadata(session_id)

        if action == "list":
            include_revoked = bool(args.get("include_revoked", False))
            items = [
                a.to_dict()
                for a in meta.agreements
                if include_revoked or a.status == "active"
            ]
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
            meta.agreements.append(agr)
            broker.store.save_metadata(meta)
            broker.notify_agreements(session_id, list(meta.agreements))
            return {"action": "create", "agreement": agr.to_dict()}

        agr_id = str(args.get("id", "")).strip()
        if not agr_id:
            raise ValidationError(f"id is required for action={action!r}.")
        idx = next((i for i, a in enumerate(meta.agreements) if a.id == agr_id), -1)
        if idx < 0:
            raise McpToolError(f"Agreement not found: {agr_id!r}")
        cur = meta.agreements[idx]
        if action == "revoke":
            updated = replace(cur, status="revoked", updated_at=now)
        else:
            title = str(args.get("title", cur.title)).strip() or cur.title
            detail = str(args.get("detail", cur.detail)).strip() or cur.detail
            updated = replace(cur, title=title, detail=detail, updated_at=now)
        meta.agreements[idx] = updated
        broker.store.save_metadata(meta)
        broker.notify_agreements(session_id, list(meta.agreements))
        return {"action": action, "agreement": updated.to_dict()}

    def _set_session_title(args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("title", "")).strip()
        cleaned = " ".join(raw.splitlines()).strip(" \"'`«».,:;!?-")
        if not cleaned:
            raise ValidationError("title must be a non-empty string.")
        if len(cleaned) > 64:
            cleaned = cleaned[:64].rsplit(" ", 1)[0].strip() or cleaned[:64].strip()
        session_id = str(args.get("session_id", "")).strip() or broker.active_session_id()
        meta = broker.store.load_metadata(session_id)
        if meta.title_source == "user":
            return {
                "session_id": session_id,
                "updated": False,
                "reason": "user_locked",
                "title": meta.title,
            }
        meta.title = cleaned
        meta.title_source = "auto_model"
        msgs = broker.store.load_messages(session_id)
        substantive_count = sum(
            1
            for m in msgs
            if m.role == "user" and len(" ".join((m.text or "").split()).strip(" !?.:;,")) >= 8
        )
        meta.title_turns = max(int(meta.title_turns), substantive_count)
        broker.store.save_metadata(meta)
        broker.notify_title(session_id, cleaned)
        return {
            "session_id": session_id,
            "updated": True,
            "title": cleaned,
        }

    registry.register(
        ToolSpec(
            name="ask_user_question",
            description="Ask the operator 1..4 structured multiple-choice or free-text questions inside the chat card and wait for their answer.",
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
            handler=_ask_user_question,
            read_only=True,
        ),
        replace=replace_existing,
    )

    registry.register(
        ToolSpec(
            name="read_chat_attachment",
            description="Read a user-attached file, screenshot, or UI element payload from the current chat session by attachment_id (paginated for text, image block for PNG/JPEG).",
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
            handler=_read_chat_attachment,
            read_only=True,
        ),
        replace=replace_existing,
    )

    registry.register(
        ToolSpec(
            name="manage_session_agreements",
            description="List, create, update, or revoke durable tuning session agreements that survive /compact.",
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
            handler=_manage_session_agreements,
            read_only=False,
        ),
        replace=replace_existing,
    )

    registry.register(
        ToolSpec(
            name="set_session_title",
            description=(
                "Set or update a concise 2-5 word noun-phrase topic title for the current chat session "
                "in the user's language (e.g. 'Настройка карты 1', not an imperative prompt copy). "
                "Also call this to refine an auto-generated title when the chat moves past an initial "
                "check (like available MCP servers) to a concrete main task."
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
            handler=_set_session_title,
            read_only=True,
        ),
        replace=replace_existing,
    )
