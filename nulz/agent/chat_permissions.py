"""Session-scoped interactive tool permission gate for ChatAgent."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nulz.agent.engine import ToolPermissionDecision, ToolPermissionRequest
from nulz.agent.types import (
    AgentEventKind,
    AgentTurnStatus,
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


class ToolPermissionGate:
    """Evaluates session tool grants and coordinates blocking interactive UI approval."""

    def __init__(
        self,
        *,
        emit: Callable[[AgentEventKind, dict[str, Any] | None], None],
        get_status: Callable[[], AgentTurnStatus],
        set_status: Callable[[AgentTurnStatus, str], None],
    ) -> None:
        self._emit = emit
        self._get_status = get_status
        self._set_status = set_status
        self._lock = threading.Lock()
        self._session_allow_all: set[str] = set()
        self._session_allowed_scopes: dict[str, set[str]] = {}
        self._interactive_permissions: bool = False
        self._pending: dict[
            str, tuple[threading.Event, list[ToolPermissionDecision], ToolPermissionRequest]
        ] = {}

    def is_waiting(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def set_interactive(self, enabled: bool) -> None:  # noqa: FBT001
        with self._lock:
            self._interactive_permissions = bool(enabled)

    def revoke_session_grants(self, session_id: str) -> None:
        with self._lock:
            self._session_allow_all.discard(session_id)
            self._session_allowed_scopes.pop(session_id, None)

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
            ev, box, _req = entry
            if not box:
                box.append(ToolPermissionDecision(decision=norm, note=note))
            ev.set()
            return True

    def cancel_all(self) -> None:
        with self._lock:
            entries = list(self._pending.items())
        for rid, (ev, box, _req) in entries:
            if not box:
                box.append(ToolPermissionDecision(decision="deny", note="Cancelled"))
            ev.set()
            self._emit("permission_resolved", {"request_id": rid, "decision": "deny"})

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
        ev = threading.Event()
        box: list[ToolPermissionDecision] = []
        prev_status = self._get_status()
        with self._lock:
            self._pending[rid] = (ev, box, full_req)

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
                self._pending.pop(rid, None)
            self._emit(
                "permission_resolved",
                {
                    "request_id": rid,
                    "decision": box[0].decision if box else "deny",
                    "display_label": full_req.display_label,
                },
            )
            if self._get_status() == "waiting_question":
                restore: AgentTurnStatus = (
                    prev_status if prev_status not in {"idle", "error"} else "running"
                )
                self._set_status(restore, "")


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
