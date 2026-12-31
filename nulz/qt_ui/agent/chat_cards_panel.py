"""Inline interactive approval & question card host for AgentChatDock."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt
from PySide6.QtWidgets import (
    QFrame,
    QLayout,
    QLayoutItem,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from nulz.agent.types import (
    ChatQuestion,
    ChatQuestionOption,
    QuestionRequest,
)
from nulz.mcp.bus_arbiter import can_tx_request_from_dict
from nulz.qt_ui.agent._card_layout import (
    body_height_for_width,
    card_minimum_usable_height,
)
from nulz.qt_ui.agent.can_confirm_card import CanTxConfirmCard
from nulz.qt_ui.agent.chat_widgets import plain_notification_preview
from nulz.qt_ui.agent.question_card import QuestionCard
from nulz.qt_ui.agent.tool_permission_card import ToolPermissionCard

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QResizeEvent

    from nulz.agent.chat_agent import ChatAgent
    from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest
    from nulz.qt_ui.theme import ThemeTokens


def _allocate_card_heights(
    entries: list[tuple[QLayoutItem, int, int]],
    avail_cards_h: int,
) -> list[int]:
    """Allocate heights keeping each card within ``[min_h, pref]`` when compressing."""
    total_pref = sum(pref for _, pref, _ in entries)
    if avail_cards_h >= total_pref:
        return [pref for _, pref, _ in entries]
    reducible = [max(0, pref - min_h) for _, pref, min_h in entries]
    total_red = sum(reducible)
    deficit = min(total_pref - avail_cards_h, total_red)
    if deficit <= 0 or total_red <= 0:
        return [pref for _, pref, _ in entries]
    trims = [min((deficit * red) // total_red, red) for red in reducible]
    rem = deficit - sum(trims)
    if rem > 0:
        order = sorted(
            range(len(entries)),
            key=lambda idx: reducible[idx] - trims[idx],
            reverse=True,
        )
        for idx in order:
            if rem <= 0:
                break
            slack = reducible[idx] - trims[idx]
            if slack > 0:
                add = min(rem, slack)
                trims[idx] += add
                rem -= add
    return [pref - trim for (_, pref, _), trim in zip(entries, trims, strict=True)]


class _AdaptiveCardStackLayout(QLayout):
    """Vertical card stack layout compressing cards strictly within each card's reducible body."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = 6
        self.setContentsMargins(8, 2, 8, 4)

    def setSpacing(self, arg__1: int) -> None:
        self._spacing = max(0, arg__1)
        self.invalidate()

    def spacing(self) -> int:
        return self._spacing

    def addItem(self, arg__1: QLayoutItem) -> None:
        self._items.append(arg__1)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def _visible_entries(self, width: int) -> tuple[list[tuple[QLayoutItem, int, int]], int]:
        m = self.contentsMargins()
        card_w = max(120, width - m.left() - m.right())
        entries: list[tuple[QLayoutItem, int, int]] = []
        for item in self._items:
            w = item.widget()
            if w is not None and not w.isHidden():
                pref = body_height_for_width(w, card_w)
                min_h = min(pref, card_minimum_usable_height(w, card_w))
                entries.append((item, pref, min_h))
        overhead = m.top() + m.bottom() + self._spacing * max(0, len(entries) - 1)
        return entries, overhead

    def heightForWidth(self, arg__1: int) -> int:
        entries, overhead = self._visible_entries(max(120, arg__1))
        if not entries:
            return 0
        return overhead + sum(pref for _, pref, _ in entries)

    def sizeHint(self) -> QSize:
        parent = self.parentWidget()
        w = parent.width() if parent is not None and parent.width() >= 120 else 300
        return QSize(w, self.heightForWidth(w))

    def minimumSize(self) -> QSize:
        m = self.contentsMargins()
        return QSize(0, m.top() + m.bottom())

    def setGeometry(self, arg__1: QRect) -> None:
        super().setGeometry(arg__1)
        m = self.contentsMargins()
        eff = arg__1.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        if eff.width() < 1:
            return
        entries, _overhead = self._visible_entries(arg__1.width())
        if not entries:
            return
        sp = self._spacing
        avail_cards_h = max(0, eff.height() - sp * max(0, len(entries) - 1))
        heights = _allocate_card_heights(entries, avail_cards_h)
        y = eff.y()
        for idx, ((item, _pref, _min_h), h) in enumerate(zip(entries, heights, strict=True)):
            if idx > 0:
                y += sp
            item.setGeometry(QRect(eff.x(), y, eff.width(), max(1, h)))
            y += max(1, h)


class CardsHostScrollArea(QScrollArea):
    """Transparent host keeping single cards compression-friendly and stacked cards scrollable."""

    def __init__(self, parent: QWidget | None = None) -> None:
        self._last_hint_h = -1
        self._ready = False
        self._laying_out = False
        super().__init__(parent)
        self.setObjectName("AgentInlineCardsHost")
        self.setWidgetResizable(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.container = QWidget(self)
        self.container.setObjectName("AgentInlineCardsContainer")
        self.container.setStyleSheet(
            "QWidget#AgentInlineCardsContainer { background: transparent; }"
        )
        self.container.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.cards_layout = _AdaptiveCardStackLayout(self.container)
        self.setWidget(self.container)
        self._ready = True
        self.setStyleSheet(
            "QScrollArea#AgentInlineCardsHost { background: transparent; border: none; }"
        )
        self.viewport().setObjectName("AgentInlineCardsViewport")
        self.viewport().setStyleSheet(
            "QWidget#AgentInlineCardsViewport { background: transparent; }"
        )
        self.container.installEventFilter(self)

    def _visible_cards(self) -> list[QWidget]:
        if not self._ready:
            return []
        cards: list[QWidget] = []
        for idx in range(self.cards_layout.count()):
            item = self.cards_layout.itemAt(idx)
            w = item.widget() if item is not None else None
            if w is not None and not w.isHidden():
                cards.append(w)
        return cards

    def _effective_width(self) -> int:
        w = self.contentsRect().width()
        if w >= 120:
            return w
        parent = self.parentWidget()
        if parent is not None and parent.width() >= 120:
            return parent.width()
        return 300

    def _sum_heights(self, cards: list[QWidget], outer_w: int, *, minimum: bool) -> int:
        m = self.cards_layout.contentsMargins()
        sp = self.cards_layout.spacing()
        card_w = max(120, outer_w - m.left() - m.right())
        total = m.top() + m.bottom() + sp * max(0, len(cards) - 1)
        for card in cards:
            pref = body_height_for_width(card, card_w)
            total += min(pref, card_minimum_usable_height(card, card_w)) if minimum else pref
        return total

    def _layout_container(self) -> None:
        if not self._ready or self._laying_out:
            return
        self._laying_out = True
        try:
            cards = self._visible_cards()
            if not cards:
                self.container.resize(0, 0)
                return

            full_w = max(120, self._effective_width())
            pref_full = self._sum_heights(cards, full_w, minimum=False)
            min_full = self._sum_heights(cards, full_w, minimum=True)
            vp_h = self.viewport().height()
            avail_h = vp_h if (self.isVisible() and vp_h > 0) else pref_full

            if min_full <= avail_h:
                target_w = full_w
                target_h = min(avail_h, pref_full)
                self.container.resize(target_w, max(1, target_h))
                self.cards_layout.invalidate()
                self.cards_layout.activate()
                return

            sb = self.verticalScrollBar()
            sb_w = (
                sb.width() if sb.isVisible() and sb.width() > 0 else max(12, sb.sizeHint().width())
            )
            vp_w = self.viewport().width()
            target_w = max(120, vp_w if (vp_w >= 120 and sb.isVisible()) else full_w - sb_w)
            pref_vp = self._sum_heights(cards, target_w, minimum=False)
            self.container.resize(target_w, max(avail_h, pref_vp))
            self.cards_layout.invalidate()
            self.cards_layout.activate()
        finally:
            self._laying_out = False

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, arg__1: int) -> int:
        cards = self._visible_cards()
        if not cards:
            return 0
        return max(0, self._sum_heights(cards, max(120, arg__1), minimum=False))

    def sizeHint(self) -> QSize:
        cards = self._visible_cards()
        if not cards:
            return QSize(0, 0)
        return QSize(0, self.heightForWidth(self._effective_width()))

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    def sync_layout(self) -> None:
        if not self._ready:
            return
        self.cards_layout.invalidate()
        self._layout_container()
        hint_h = self.sizeHint().height()
        self._last_hint_h = hint_h
        self.updateGeometry()

    def resizeEvent(self, arg__1: QResizeEvent) -> None:
        super().resizeEvent(arg__1)
        self._layout_container()

    def viewportEvent(self, arg__1: QEvent) -> bool:
        handled = super().viewportEvent(arg__1)
        if arg__1.type() == QEvent.Type.Resize:
            self._layout_container()
        return handled

    def eventFilter(self, arg__1: QObject, arg__2: QEvent) -> bool:
        if (
            self._ready
            and not self._laying_out
            and arg__1 is self.container
            and arg__2.type() == QEvent.Type.LayoutRequest
        ):
            hint_h = self.sizeHint().height()
            if hint_h != self._last_hint_h:
                self._last_hint_h = hint_h
                self.updateGeometry()
            self._layout_container()
        return super().eventFilter(arg__1, arg__2)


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

        self.host = CardsHostScrollArea(parent)
        self._container = self.host.container
        self._layout = self.host.cards_layout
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
        self.host.sync_layout()

    def _sync_visibility(self) -> None:
        has_any = (
            self.active_question_card is not None
            or self.active_permission_card is not None
            or self.active_can_tx_card is not None
        )
        self.host.setVisible(has_any)
        self.host.sync_layout()

    def show_can_tx_confirm(
        self,
        request: CanTxConfirmationRequest,
        on_decided: Callable[[CanTxApprovalDecision], None],
        *,
        request_id: str | None = None,
        notify: bool = True,
    ) -> CanTxConfirmCard:
        self.clear_can_tx_card(advance_queue=False)
        card = CanTxConfirmCard(request, theme=self._theme, parent=self._container)

        def _done(decision: CanTxApprovalDecision) -> None:
            self.clear_can_tx_card(request_id=request_id)
            on_decided(decision)

        card.decided.connect(_done)
        self.active_can_tx_card = card
        self._active_can_tx_id = request_id
        self._layout.addWidget(card)
        self.host.show()
        self.host.sync_layout()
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
            self._layout.removeWidget(self.active_can_tx_card)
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
        card = QuestionCard(req, theme=self._theme, parent=self._container)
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
        self.host.sync_layout()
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
            self._layout.removeWidget(self.active_question_card)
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
        card = ToolPermissionCard(payload, theme=self._theme, parent=self._container)
        card.decided.connect(self._agent.submit_tool_permission)
        self.active_permission_card = card
        self._active_permission_id = rid
        self._layout.addWidget(card)
        self.host.show()
        self.host.sync_layout()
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
            self._layout.removeWidget(self.active_permission_card)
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
