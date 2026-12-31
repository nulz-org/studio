"""Toolkit-free data types for the embedded chat agent, attachments, and sessions."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

EngineName = Literal["codex", "claude", "antigravity", "cursor", "opencode", "kimi"]
AttachmentKind = Literal[
    "channel",
    "widget",
    "rom_table",
    "rom_cells",
    "replay_range",
    "event",
    "screenshot",
    "file",
]
MessageRole = Literal["user", "assistant", "system"]
AgentEventKind = Literal[
    "status",
    "text_delta",
    "thinking_delta",
    "tool_activity",
    "context_usage",
    "question_asked",
    "question_resolved",
    "permission_asked",
    "permission_resolved",
    "can_tx_confirm_asked",
    "can_tx_confirm_resolved",
    "queue_changed",
    "agreements_changed",
    "session_updated",
    "compacted",
    "message_added",
    "turn_done",
    "error",
]
AgentTurnStatus = Literal[
    "idle",
    "running",
    "waiting_question",
    "waiting_can_tx",
    "compacting",
    "stopping",
    "error",
]
AgreementStatus = Literal["active", "revoked"]

_ATTACHMENT_KINDS: dict[str, AttachmentKind] = {
    "channel": "channel",
    "widget": "widget",
    "rom_table": "rom_table",
    "rom_cells": "rom_cells",
    "replay_range": "replay_range",
    "event": "event",
    "screenshot": "screenshot",
    "file": "file",
}
_MESSAGE_ROLES: dict[str, MessageRole] = {
    "user": "user",
    "assistant": "assistant",
    "system": "system",
}


def _parse_attachment_kind(raw: object) -> AttachmentKind:
    return _ATTACHMENT_KINDS.get(str(raw), "file")


def _parse_message_role(raw: object) -> MessageRole:
    return _MESSAGE_ROLES.get(str(raw), "assistant")


def new_agent_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class ModelParameterSpec:
    """Additional engine-specific model parameter (e.g. effort / thought_level)."""

    id: str
    name: str
    values: tuple[str, ...]
    default: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "values": list(self.values),
            "default": self.default,
        }


@dataclass(frozen=True)
class ModelOption:
    """One selectable model exposed by a local CLI engine."""

    id: str
    name: str
    context_window: int | None = None
    efforts: tuple[str, ...] = ()
    default_effort: str = ""
    supports_fast: bool = False
    supports_images: bool = False
    parameters: tuple[ModelParameterSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "context_window": self.context_window,
            "efforts": list(self.efforts),
            "default_effort": self.default_effort,
            "supports_fast": self.supports_fast,
            "supports_images": self.supports_images,
            "parameters": [p.to_dict() for p in self.parameters],
        }


@dataclass(frozen=True)
class ModelCatalog:
    """Discovered models and engine capabilities for one CLI backend."""

    engine: str
    models: tuple[ModelOption, ...] = ()
    default_model: str = ""
    binary_path: str = ""
    binary_source: str = ""
    fetched_at: float = field(default_factory=time.time)
    error: str | None = None

    def by_id(self, model_id: str) -> ModelOption | None:
        for item in self.models:
            if item.id == model_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "models": [m.to_dict() for m in self.models],
            "default_model": self.default_model,
            "binary_path": self.binary_path,
            "binary_source": self.binary_source,
            "fetched_at": self.fetched_at,
            "error": self.error,
        }


@dataclass(frozen=True)
class ContextUsage:
    """Context window occupancy reported by an engine."""

    used_tokens: int = 0
    window_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    source: str = ""

    @property
    def ratio(self) -> float:
        if self.window_tokens <= 0:
            return 0.0
        return max(0.0, min(1.0, self.used_tokens / float(self.window_tokens)))

    @property
    def percent(self) -> float:
        return round(self.ratio * 100.0, 1)

    @property
    def near_limit(self) -> bool:
        return self.window_tokens > 0 and self.ratio >= 0.80

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_tokens": self.used_tokens,
            "window_tokens": self.window_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "percent": self.percent,
            "near_limit": self.near_limit,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ContextUsage:
        if not isinstance(data, dict):
            return cls()
        return cls(
            used_tokens=int(data.get("used_tokens", 0) or 0),
            window_tokens=int(data.get("window_tokens", 0) or 0),
            input_tokens=int(data.get("input_tokens", 0) or 0),
            output_tokens=int(data.get("output_tokens", 0) or 0),
            cached_tokens=int(data.get("cached_tokens", 0) or 0),
            source=str(data.get("source", "")),
        )


@dataclass(frozen=True)
class UiAttachment:
    """Typed UI or file reference chip attached to a chat message."""

    id: str
    kind: AttachmentKind
    label: str
    dedupe_key: str
    comment: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    asset_id: str | None = None
    mime_type: str = ""
    size_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "dedupe_key": self.dedupe_key,
            "comment": self.comment,
            "payload": dict(self.payload),
            "asset_id": self.asset_id,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UiAttachment:
        return cls(
            id=str(data.get("id") or new_agent_id("att")),
            kind=_parse_attachment_kind(data.get("kind", "file")),
            label=str(data.get("label", "")),
            dedupe_key=str(data.get("dedupe_key", "")),
            comment=str(data.get("comment", "")),
            payload=dict(data.get("payload") or {}),
            asset_id=data.get("asset_id"),
            mime_type=str(data.get("mime_type", "")),
            size_bytes=int(data.get("size_bytes", 0) or 0),
        )


@dataclass(frozen=True)
class SessionAgreement:
    """Durable engineering decision or calibration constraint surviving /compact."""

    id: str
    title: str
    detail: str
    status: AgreementStatus = "active"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "detail": self.detail,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionAgreement:
        now = time.time()
        return cls(
            id=str(data.get("id") or new_agent_id("agr")),
            title=str(data.get("title", "")),
            detail=str(data.get("detail", "")),
            status="revoked" if data.get("status") == "revoked" else "active",
            created_at=float(data.get("created_at", now)),
            updated_at=float(data.get("updated_at", now)),
        )


@dataclass(frozen=True)
class ChatQuestionOption:
    label: str
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "description": self.description}


@dataclass(frozen=True)
class ChatQuestion:
    question: str
    header: str = ""
    options: tuple[ChatQuestionOption, ...] = ()
    multi_select: bool = False
    allow_custom: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "header": self.header,
            "options": [opt.to_dict() for opt in self.options],
            "multi_select": self.multi_select,
            "allow_custom": self.allow_custom,
        }


@dataclass(frozen=True)
class QuestionRequest:
    request_id: str
    questions: tuple[ChatQuestion, ...]
    title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "title": self.title,
            "questions": [q.to_dict() for q in self.questions],
        }


@dataclass(frozen=True)
class QuestionResponse:
    request_id: str
    answers: dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "answers": dict(self.answers),
            "cancelled": self.cancelled,
        }


@dataclass(frozen=True)
class ToolActivityRecord:
    tool: str
    label: str
    status: str  # "running" | "done" | "error"
    duration_ms: int = 0
    arguments_preview: str = ""
    result_preview: str = ""
    error: str = ""
    call_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tool": self.tool,
            "label": self.label,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "arguments_preview": self.arguments_preview,
            "result_preview": self.result_preview,
            "error": self.error,
        }
        if self.call_id:
            data["call_id"] = self.call_id
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolActivityRecord:
        return cls(
            tool=str(data.get("tool", "")),
            label=str(data.get("label", "")),
            status=str(data.get("status", "done")),
            duration_ms=int(data.get("duration_ms", 0) or 0),
            arguments_preview=str(data.get("arguments_preview", "")),
            result_preview=str(data.get("result_preview", "")),
            error=str(data.get("error", "")),
            call_id=str(data.get("call_id", "")),
        )


@dataclass(frozen=True)
class ChatMessage:
    """One persisted turn message in a chat session."""

    id: str
    role: MessageRole
    text: str
    created_at: float = field(default_factory=time.time)
    thinking: str = ""
    attachments: tuple[UiAttachment, ...] = ()
    tool_activities: tuple[ToolActivityRecord, ...] = ()
    parts: tuple[dict[str, Any], ...] = ()
    client_message_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalized_parts(self) -> tuple[dict[str, Any], ...]:
        """Return ordered turn parts, synthesizing them for legacy messages without ``parts``."""
        if self.parts:
            return self.parts
        synthesized: list[dict[str, Any]] = []
        if self.thinking.strip():
            synthesized.append({"type": "thinking", "text": self.thinking})
        synthesized.extend(
            {"type": "tool", "activity": act.to_dict()} for act in self.tool_activities
        )
        if self.text.strip():
            synthesized.append({"type": "text", "text": self.text})
        return tuple(synthesized)

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": self.id,
            "role": self.role,
            "text": self.text,
            "created_at": self.created_at,
            "thinking": self.thinking,
            "attachments": [att.to_dict() for att in self.attachments],
            "tool_activities": [ta.to_dict() for ta in self.tool_activities],
            "client_message_id": self.client_message_id,
            "metadata": dict(self.metadata),
        }
        if self.parts:
            doc["parts"] = [dict(p) for p in self.parts]
        return doc

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChatMessage:
        raw_parts = data.get("parts") or ()
        parsed_parts = tuple(dict(p) for p in raw_parts if isinstance(p, dict) and p.get("type"))
        return cls(
            id=str(data.get("id") or new_agent_id("msg")),
            role=_parse_message_role(data.get("role", "assistant")),
            text=str(data.get("text", "")),
            created_at=float(data.get("created_at", time.time())),
            thinking=str(data.get("thinking", "")),
            attachments=tuple(
                UiAttachment.from_dict(item)
                for item in (data.get("attachments") or ())
                if isinstance(item, dict)
            ),
            tool_activities=tuple(
                ToolActivityRecord.from_dict(item)
                for item in (data.get("tool_activities") or ())
                if isinstance(item, dict)
            ),
            parts=parsed_parts,
            client_message_id=data.get("client_message_id"),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class QueuedMessage:
    client_message_id: str
    text: str
    attachments: tuple[UiAttachment, ...] = ()
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_message_id": self.client_message_id,
            "text": self.text,
            "attachments": [a.to_dict() for a in self.attachments],
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class AgentEvent:
    """Streaming event emitted by ChatAgent to UI or test subscribers."""

    kind: AgentEventKind
    session_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    seq: int = 0


@dataclass
class SessionMetadata:
    """Metadata stored in ``session.json`` for one global agent chat session."""

    id: str
    title: str = "New Session"
    title_source: str = "default"
    title_turns: int = 0
    engine: str = ""
    model: str = ""
    effort: str = ""
    thread_id: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    context_usage: ContextUsage = field(default_factory=ContextUsage)
    agreements: list[SessionAgreement] = field(default_factory=list)
    compaction_count: int = 0

    def to_dict(self, *, portable: bool = False) -> dict[str, Any]:
        return {
            "version": 1,
            "id": self.id,
            "title": self.title,
            "title_source": self.title_source,
            "title_turns": int(self.title_turns),
            "engine": self.engine,
            "model": self.model,
            "effort": self.effort,
            "thread_id": None if portable else self.thread_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "context_usage": self.context_usage.to_dict(),
            "agreements": [a.to_dict() for a in self.agreements],
            "compaction_count": self.compaction_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionMetadata:
        now = time.time()
        title = str(data.get("title") or "New Session")
        raw_src = str(data.get("title_source") or "").strip()
        if not raw_src:
            raw_src = "default" if title == "New Session" else "heuristic"
        return cls(
            id=str(data.get("id") or new_agent_id("sess")),
            title=title,
            title_source=raw_src,
            title_turns=int(data.get("title_turns", 0) or 0),
            engine=str(data.get("engine") or ""),
            model=str(data.get("model") or ""),
            effort=str(data.get("effort") or ""),
            thread_id=data.get("thread_id"),
            created_at=float(data.get("created_at", now)),
            updated_at=float(data.get("updated_at", now)),
            context_usage=ContextUsage.from_dict(data.get("context_usage")),
            agreements=[
                SessionAgreement.from_dict(item)
                for item in (data.get("agreements") or ())
                if isinstance(item, dict)
            ],
            compaction_count=int(data.get("compaction_count", 0) or 0),
        )
