"""Session-scoped interactive tool permission gate for ChatAgent."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nulz.agent.engine import ToolPermissionDecision, ToolPermissionRequest
from nulz.agent.types import (
    AgentEventKind,
    AgreementStatus,
    QuestionRequest,
    QuestionResponse,
    SessionAgreement,
    new_agent_id,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.agent.session_store import SessionStore
    from nulz.agent.types import SessionMetadata


@dataclass
class _PendingPermission:
    session_id: str
    event: threading.Event
    decision_box: list[ToolPermissionDecision]
    request: ToolPermissionRequest
    resolved_emitted: bool = False


class ToolPermissionGate:
    """Evaluates session tool grants and coordinates blocking interactive UI approval."""

    def __init__(
        self,
        *,
        emit: Callable[[str, AgentEventKind, dict[str, Any] | None], None],
        begin_wait: Callable[[str, ToolPermissionRequest, Callable[[], None]], bool],
        on_wait_ended: Callable[[str], None],
    ) -> None:
        self._emit = emit
        self._begin_wait = begin_wait
        self._on_wait_ended = on_wait_ended
        self._lock = threading.Lock()
        self._session_allow_all: set[str] = set()
        self._session_allowed_scopes: dict[str, set[str]] = {}
        self._interactive_permissions: bool = False
        self._pending: dict[str, _PendingPermission] = {}

    @property
    def is_interactive(self) -> bool:
        with self._lock:
            return self._interactive_permissions

    def is_waiting(self, session_id: str | None = None) -> bool:
        with self._lock:
            if session_id is None:
                return bool(self._pending)
            return any(entry.session_id == session_id for entry in self._pending.values())

    def pending_requests(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                entry.request.to_dict()
                for entry in self._pending.values()
                if entry.session_id == session_id
            ]

    def set_interactive(self, enabled: bool) -> None:  # noqa: FBT001
        with self._lock:
            self._interactive_permissions = bool(enabled)

    def revoke_session_grants(self, session_id: str) -> None:
        with self._lock:
            self._session_allow_all.discard(session_id)
            self._session_allowed_scopes.pop(session_id, None)

    def _emit_resolved_once(self, rid: str, entry: _PendingPermission) -> None:
        with self._lock:
            if entry.resolved_emitted:
                return
            entry.resolved_emitted = True
            decision = entry.decision_box[0].decision if entry.decision_box else "deny"
        self._emit(
            entry.session_id,
            "permission_resolved",
            {
                "request_id": rid,
                "decision": decision,
                "display_label": entry.request.display_label,
            },
        )

    def submit_decision(self, request_id: str, decision: str, *, note: str = "") -> bool:
        norm = (
            decision
            if decision in {"deny", "allow_once", "allow_scope_session", "allow_all_session"}
            else "deny"
        )
        with self._lock:
            entry = self._pending.get(request_id)
            if entry is None:
                return False
            if not entry.decision_box:
                entry.decision_box.append(ToolPermissionDecision(decision=norm, note=note))
            entry.event.set()
            return True

    def cancel_session(self, session_id: str) -> None:
        with self._lock:
            entries = [
                (rid, entry)
                for rid, entry in self._pending.items()
                if entry.session_id == session_id
            ]
        for rid, entry in entries:
            with self._lock:
                if not entry.decision_box:
                    entry.decision_box.append(
                        ToolPermissionDecision(decision="deny", note="Cancelled")
                    )
            entry.event.set()
            self._emit_resolved_once(rid, entry)

    def cancel_all(self) -> None:
        with self._lock:
            entries = list(self._pending.items())
        for rid, entry in entries:
            with self._lock:
                if not entry.decision_box:
                    entry.decision_box.append(
                        ToolPermissionDecision(decision="deny", note="Cancelled")
                    )
            entry.event.set()
            self._emit_resolved_once(rid, entry)

    def request_permission(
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
                f"Tool {req.display_label!r} requires interactive approval "
                "(no interactive UI attached).",
            )

        rid = req.request_id or new_agent_id("perm")
        full_req = replace(req, request_id=rid)
        entry = _PendingPermission(
            session_id=session_id,
            event=threading.Event(),
            decision_box=[],
            request=full_req,
        )

        def _register_pending() -> None:
            with self._lock:
                self._pending[rid] = entry

        if not self._begin_wait(session_id, full_req, _register_pending):
            with self._lock:
                self._pending.pop(rid, None)
            return ToolPermissionDecision("deny", "Cancelled")
        try:
            if timeout_s is None:
                entry.event.wait()
            else:
                entry.event.wait(timeout=max(0.05, float(timeout_s)))
            dec = (
                entry.decision_box[0]
                if entry.decision_box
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
                self._pending.pop(rid, None)
            self._emit_resolved_once(rid, entry)
            self._on_wait_ended(session_id)


def build_question_resolved_part(
    req: QuestionRequest | None,
    resp: QuestionResponse,
) -> dict[str, Any]:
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
            {"header": str(k), "question": str(k), "answer": v} for k, v in resp.answers.items()
        ]
        qa_title = ""
    return {
        "type": "question_answer",
        "request_id": resp.request_id,
        "title": qa_title,
        "cancelled": bool(resp.cancelled),
        "items": items,
    }


def create_session_agreement(
    store: SessionStore,
    session_id: str,
    title: str,
    detail: str,
) -> tuple[SessionAgreement, list[SessionAgreement]]:
    now = time.time()
    agr = SessionAgreement(
        id=new_agent_id("agr"),
        title=title.strip(),
        detail=detail.strip(),
        status="active",
        created_at=now,
        updated_at=now,
    )

    def _append(meta: SessionMetadata) -> bool:
        meta.agreements.append(agr)
        return True

    meta = store.update_metadata(session_id, _append)
    return agr, list(meta.agreements)


@dataclass(frozen=True)
class AgreementPatch:
    """Partial update payload for an existing session agreement."""

    title: str | None = None
    detail: str | None = None
    status: str | None = None


def update_session_agreement(
    store: SessionStore,
    session_id: str,
    agreement_id: str,
    patch: AgreementPatch,
) -> tuple[SessionAgreement | None, list[SessionAgreement]]:
    updated_slot: list[SessionAgreement] = []

    def _apply(meta: SessionMetadata) -> bool:
        for idx, cur in enumerate(meta.agreements):
            if cur.id == agreement_id:
                new_status: AgreementStatus = cur.status
                if patch.status == "active":
                    new_status = "active"
                elif patch.status == "revoked":
                    new_status = "revoked"
                updated = replace(
                    cur,
                    title=(
                        patch.title.strip()
                        if patch.title is not None and patch.title.strip()
                        else cur.title
                    ),
                    detail=(
                        patch.detail.strip()
                        if patch.detail is not None and patch.detail.strip()
                        else cur.detail
                    ),
                    status=new_status,
                    updated_at=time.time(),
                )
                meta.agreements[idx] = updated
                updated_slot.append(updated)
                return True
        return False

    meta = store.update_metadata(session_id, _apply)
    return (updated_slot[0] if updated_slot else None), list(meta.agreements)


def delete_session_agreement(
    store: SessionStore,
    session_id: str,
    agreement_id: str,
) -> tuple[bool, list[SessionAgreement]]:
    deleted = False

    def _delete(meta: SessionMetadata) -> bool:
        nonlocal deleted
        before = len(meta.agreements)
        meta.agreements = [a for a in meta.agreements if a.id != agreement_id]
        deleted = len(meta.agreements) != before
        return deleted

    meta = store.update_metadata(session_id, _delete)
    return deleted, list(meta.agreements)
