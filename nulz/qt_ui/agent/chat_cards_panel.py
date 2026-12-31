"""Inline interactive approval & question card host for AgentChatDock."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtWidgets import QVBoxLayout, QWidget

from nulz.agent.types import (
    ChatQuestion,
    ChatQuestionOption,
    QuestionRequest,
)
from nulz.mcp.bus_arbiter import can_tx_request_from_dict
from nulz.qt_ui.agent.can_confirm_card import CanTxConfirmCard
from nulz.qt_ui.agent.chat_widgets import plain_notification_preview
from nulz.qt_ui.agent.question_card import QuestionCard
from nulz.qt_ui.agent.tool_permission_card import ToolPermissionCard

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.agent.chat_agent import ChatAgent
    from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest
    from nulz.qt_ui.theme import ThemeTokens


class _InlineCardsPanel:
    """Manages inline QuestionCard, ToolPermissionCard, and CanTxConfirmCard queues."""

    def __init__(
        self,
        parent: QWidget,
        agent: ChatAgent,
        theme: ThemeTokens,
        *,
        on_show_latest: Callable[[], None],
        on_notify: Callable[[str, str], None],
    ) -> None:
        self._agent = agent
        self._theme = theme
        self._on_show_latest = on_show_latest
        self._on_notify = on_notify

        self.host = QWidget(parent)
        self._layout = QVBoxLayout(self.host)
        self._layout.setContentsMargins(8, 2, 8, 4)
        self._layout.setSpacing(6)
        self.host.hide()

        self.active_question_card: QuestionCard | None = None
        self._active_question_id: str | None = None
        self._question_queue: list[dict[str, Any]] = []

        self.active_permission_card: ToolPermissionCard | None = None
        self._active_permission_id: str | None = None
        self._permission_queue: list[dict[str, Any]] = []

        self.active_can_tx_card: CanTxConfirmCard | None = None
        self._active_can_tx_id: str | None = None
        self._can_tx_queue: list[dict[str, Any]] = []

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        if self.active_question_card is not None:
            self.active_question_card.set_theme(theme)
        if self.active_permission_card is not None:
            self.active_permission_card.set_theme(theme)
        if self.active_can_tx_card is not None:
            self.active_can_tx_card.set_theme(theme)

    def _sync_visibility(self) -> None:
        has_any = (
            self.active_question_card is not None
            or self.active_permission_card is not None
            or self.active_can_tx_card is not None
        )
        self.host.setVisible(has_any)

    def show_can_tx_confirm(
        self,
        request: CanTxConfirmationRequest,
        on_decided: Callable[[CanTxApprovalDecision], None],
        *,
        request_id: str | None = None,
        notify: bool = True,
    ) -> CanTxConfirmCard:
        self.clear_can_tx_card(advance_queue=False)
        card = CanTxConfirmCard(request, theme=self._theme, parent=self.host)

        def _done(decision: CanTxApprovalDecision) -> None:
            self.clear_can_tx_card(request_id=request_id)
            on_decided(decision)

        card.decided.connect(_done)
        self.active_can_tx_card = card
        self._active_can_tx_id = request_id
        self._layout.addWidget(card)
        self.host.show()
        self._on_show_latest()
        if notify:
            self._on_notify(
                "AI Agent: CAN TX approval required",
                plain_notification_preview(request.rationale or request.action, 150)
                or "CAN TX confirmation requested.",
            )
        return card

    def show_can_tx_confirm_payload(
        self,
        payload: dict[str, Any],
        *,
        notify: bool = True,
    ) -> CanTxConfirmCard | None:
        rid = str(payload.get("request_id", ""))
        if self.active_can_tx_card is not None and self._active_can_tx_id != rid:
            if not any(str(item.get("request_id", "")) == rid for item in self._can_tx_queue):
                self._can_tx_queue.append(dict(payload))
            if notify:
                self._on_notify(
                    "AI Agent: CAN TX approval required",
                    str(payload.get("rationale") or payload.get("action") or "CAN TX waiting"),
                )
            return None
        req = can_tx_request_from_dict(payload)

        def _submit(decision: CanTxApprovalDecision, req_id: str = rid) -> None:
            self._agent.submit_can_tx_decision(req_id, decision)

        return self.show_can_tx_confirm(
            req,
            _submit,
            request_id=rid or None,
            notify=notify,
        )

    def clear_can_tx_card(
        self,
        *,
        request_id: str | None = None,
        advance_queue: bool = True,
    ) -> None:
        if request_id is not None and request_id != "":
            self._can_tx_queue = [
                item for item in self._can_tx_queue if str(item.get("request_id", "")) != request_id
            ]
            if self._active_can_tx_id is not None and self._active_can_tx_id != request_id:
                return
        if self.active_can_tx_card is not None:
            self.active_can_tx_card.hide()
            self.active_can_tx_card.setParent(None)
            self.active_can_tx_card.deleteLater()
            self.active_can_tx_card = None
            self._active_can_tx_id = None
        if advance_queue and self._can_tx_queue:
            next_payload = self._can_tx_queue.pop(0)
            self.show_can_tx_confirm_payload(next_payload, notify=False)
            return
        self._sync_visibility()

    def show_question_card(self, payload: dict[str, Any], *, notify: bool = True) -> None:
        rid = str(payload.get("request_id", ""))
        if self.active_question_card is not None and self._active_question_id != rid:
            if not any(str(item.get("request_id", "")) == rid for item in self._question_queue):
                self._question_queue.append(dict(payload))
            if notify:
                self._on_notify(
                    "AI Agent needs your input",
                    str(payload.get("title") or "Question waiting"),
                )
            return
        self.clear_question_card(advance_queue=False)
        qs = []
        for q in payload.get("questions") or ():
            opts = tuple(
                ChatQuestionOption(
                    label=str(o.get("label", "")),
                    description=str(o.get("description", "")),
                )
                for o in (q.get("options") or ())
            )
            qs.append(
                ChatQuestion(
                    question=str(q.get("question", "")),
                    header=str(q.get("header", "")),
                    options=opts,
                    multi_select=bool(q.get("multi_select", False)),
                    allow_custom=bool(q.get("allow_custom", True)),
                )
            )
        req = QuestionRequest(
            request_id=rid,
            title=str(payload.get("title", "")),
            questions=tuple(qs),
        )
        card = QuestionCard(req, theme=self._theme, parent=self.host)
        card.answered.connect(
            lambda q_rid, ans: self._agent.submit_question_answer(q_rid, ans, cancelled=False)
        )
        card.cancelled.connect(
            lambda q_rid: self._agent.submit_question_answer(q_rid, {}, cancelled=True)
        )
        self.active_question_card = card
        self._active_question_id = rid
        self._layout.addWidget(card)
        self.host.show()
        self._on_show_latest()
        if notify:
            q_preview = (
                req.title
                or (req.questions[0].question if req.questions else "")
                or "Question waiting"
            )
            self._on_notify("AI Agent needs your input", plain_notification_preview(q_preview, 150))

    def clear_question_card(
        self, *, request_id: str | None = None, advance_queue: bool = True
    ) -> None:
        if request_id is not None and request_id != "":
            self._question_queue = [
                item
                for item in self._question_queue
                if str(item.get("request_id", "")) != request_id
            ]
            if self._active_question_id is not None and self._active_question_id != request_id:
                return
        if self.active_question_card is not None:
            self.active_question_card.hide()
            self.active_question_card.setParent(None)
            self.active_question_card.deleteLater()
            self.active_question_card = None
            self._active_question_id = None
        if advance_queue and self._question_queue:
            next_payload = self._question_queue.pop(0)
            self.show_question_card(next_payload, notify=False)
            return
        self._sync_visibility()

    def show_permission_card(self, payload: dict[str, Any], *, notify: bool = True) -> None:
        rid = str(payload.get("request_id", ""))
        label = str(payload.get("display_label") or payload.get("tool_name") or "Tool")
        if self.active_permission_card is not None and self._active_permission_id != rid:
            if not any(str(item.get("request_id", "")) == rid for item in self._permission_queue):
                self._permission_queue.append(dict(payload))
            if notify:
                self._on_notify("AI Agent: Tool approval needed", f"Approve {label}")
            return
        self.clear_permission_card(advance_queue=False)
        card = ToolPermissionCard(payload, theme=self._theme, parent=self.host)
        card.decided.connect(self._agent.submit_tool_permission)
        self.active_permission_card = card
        self._active_permission_id = rid
        self._layout.addWidget(card)
        self.host.show()
        self._on_show_latest()
        if notify:
            self._on_notify("AI Agent: Tool approval needed", f"Approve {label}")

    def clear_permission_card(
        self, *, request_id: str | None = None, advance_queue: bool = True
    ) -> None:
        if request_id is not None and request_id != "":
            self._permission_queue = [
                item
                for item in self._permission_queue
                if str(item.get("request_id", "")) != request_id
            ]
            if self._active_permission_id is not None and self._active_permission_id != request_id:
                return
        if self.active_permission_card is not None:
            self.active_permission_card.hide()
            self.active_permission_card.setParent(None)
            self.active_permission_card.deleteLater()
            self.active_permission_card = None
            self._active_permission_id = None
        if advance_queue and self._permission_queue:
            next_payload = self._permission_queue.pop(0)
            self.show_permission_card(next_payload, notify=False)
            return
        self._sync_visibility()

    def clear_all(self) -> None:
        """Clear displayed inline cards and UI queues without cancelling backend requests."""
        self._question_queue.clear()
        self._permission_queue.clear()
        self._can_tx_queue.clear()
        self.clear_question_card(advance_queue=False)
        self.clear_permission_card(advance_queue=False)
        self.clear_can_tx_card(advance_queue=False)

    def shutdown(self) -> None:
        self.clear_all()
