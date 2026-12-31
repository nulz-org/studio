"""Session selector indicators, aggregate status, event routing, and live-turn restore."""

from __future__ import annotations

import contextlib
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QRectF, QSignalBlocker, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap

from nulz.agent.session_runtime import BUSY_STATUSES, WAITING_STATUSES
from nulz.agent.types import (
    AgentEvent,
    ChatMessage,
    ContextUsage,
    SessionMetadata,
    ToolActivityRecord,
    new_agent_id,
)
from nulz.qt_ui.agent.chat_dock_ui import (
    latest_assistant_preview,
    set_compact_btn_busy,
    sync_queue_bar,
    update_agreements_bar,
    update_context_bar,
)
from nulz.qt_ui.agent.chat_feed_items import (
    _MessageBubble,
    _QuestionSummaryCard,
    _WorkGroupWidget,
)
from nulz.qt_ui.agent.chat_widgets import plain_notification_preview
from nulz.qt_ui.theme import ThemeTokens, scaled_px

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from PySide6.QtWidgets import QComboBox, QWidget

    from nulz.agent.session_runtime import SessionStatusSummary
    from nulz.qt_ui.agent.chat_dock import AgentChatDock

SELECTOR_REFRESH_EVENTS: frozenset[str] = frozenset(
    {
        "status",
        "session_updated",
        "question_asked",
        "question_resolved",
        "permission_asked",
        "permission_resolved",
        "can_tx_confirm_asked",
        "can_tx_confirm_resolved",
    }
)


@lru_cache(maxsize=32)
def session_status_dot_icon(color_hex: str, size_px: int = 10) -> QIcon:
    """Render a crisp HiDPI-friendly filled status dot icon for the session selector."""
    scale = 2
    px = max(8, int(size_px))
    pm = QPixmap(px * scale, px * scale)
    pm.setDevicePixelRatio(float(scale))
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color_hex))
    diameter = px * 0.64
    margin = (px - diameter) / 2.0
    painter.drawEllipse(QRectF(margin, margin, diameter, diameter))
    painter.end()
    return QIcon(pm)


def _status_category(summary: SessionStatusSummary | None) -> str:
    if summary is None:
        return "idle"
    if summary.waiting_for_user or summary.status in WAITING_STATUSES:
        return "waiting"
    if summary.status in {"compacting", "stopping", "running", "error"}:
        return summary.status
    return "idle"


def format_session_combo_item(
    meta: SessionMetadata,
    summary: SessionStatusSummary | None,
    theme: ThemeTokens,
) -> tuple[str, QIcon, str]:
    """Format ``(label, icon, tooltip)`` for one session selector entry."""
    cat = _status_category(summary)
    dot_sz = scaled_px(10)
    if cat == "waiting":
        return (
            f"{meta.title} · Waiting",
            session_status_dot_icon(theme.amber, dot_sz),
            f"{meta.title} - Waiting for operator input",
        )
    if cat == "compacting":
        return (
            f"{meta.title} · Compacting",
            session_status_dot_icon(theme.cyan, dot_sz),
            f"{meta.title} - Compacting conversation context",
        )
    if cat == "stopping":
        return (
            f"{meta.title} · Stopping",
            session_status_dot_icon(theme.soft, dot_sz),
            f"{meta.title} - Stopping active turn",
        )
    if cat == "running":
        return (
            f"{meta.title} · Running",
            session_status_dot_icon(theme.cyan, dot_sz),
            f"{meta.title} - Running in background",
        )
    if cat == "error":
        return (
            f"{meta.title} · Error",
            session_status_dot_icon(theme.red, dot_sz),
            f"{meta.title} - Last turn failed with an error",
        )
    return meta.title, QIcon(), meta.title


def sync_session_selector(
    session_combo: QComboBox,
    *,
    sessions: Sequence[SessionMetadata],
    active_id: str,
    statuses: Mapping[str, SessionStatusSummary],
    theme: ThemeTokens,
) -> None:
    """Sync session dropdown items with per-session status dots, suffixes, and tooltip."""
    waiting_bg: list[tuple[str, str]] = []
    running_bg: list[tuple[str, str]] = []
    combo_dot_sz = scaled_px(10)
    session_combo.setIconSize(QSize(combo_dot_sz, combo_dot_sz))
    with QSignalBlocker(session_combo):
        session_combo.clear()
        sel_idx = 0
        for idx, meta in enumerate(sessions):
            summary = statuses.get(meta.id)
            label, icon, tip = format_session_combo_item(meta, summary, theme)
            if icon.isNull():
                session_combo.addItem(label, meta.id)
            else:
                session_combo.addItem(icon, label, meta.id)
            session_combo.setItemData(idx, tip, Qt.ItemDataRole.ToolTipRole)
            if meta.id == active_id:
                sel_idx = idx
            else:
                cat = _status_category(summary)
                if cat == "waiting":
                    waiting_bg.append((meta.title, "Waiting for input"))
                elif cat in {"running", "compacting", "stopping"}:
                    running_bg.append((meta.title, cat.capitalize()))
        session_combo.setCurrentIndex(sel_idx)

    bg_list = [*waiting_bg, *running_bg]
    if not bg_list:
        session_combo.setToolTip("")
        return

    tip_lines = ["Background sessions:"]
    for title, state_lbl in bg_list:
        tip_lines.append(f"• {title} ({state_lbl})")
    session_combo.setToolTip("\n".join(tip_lines))


def compute_aggregate_dock_status(
    statuses: Mapping[str, SessionStatusSummary],
    *,
    active_id: str,
    active_override: str,
) -> str:
    """Compute workbench-level AI Agent badge status across active and background sessions."""
    if active_override in WAITING_STATUSES:
        return "waiting_question"
    for summary in statuses.values():
        if summary.waiting_for_user or summary.status in WAITING_STATUSES:
            return "waiting_question"
    if active_override in BUSY_STATUSES:
        return active_override
    for sid, summary in statuses.items():
        if sid != active_id and summary.status in BUSY_STATUSES:
            return summary.status
    return "idle"


def _restore_live_part(  # noqa: PLR0913
    part: dict[str, Any],
    *,
    theme: ThemeTokens,
    feed_host: QWidget,
    ensure_work_group: Callable[[], _WorkGroupWidget],
    ensure_text_bubble: Callable[[], _MessageBubble],
    insert_qa_card: Callable[[_QuestionSummaryCard], None],
) -> None:
    ptype = part.get("type")
    if ptype == "thinking":
        txt = str(part.get("text") or "")
        if txt:
            ensure_work_group().append_thinking(txt)
    elif ptype == "tool":
        act_data = part.get("activity")
        if isinstance(act_data, dict):
            ensure_work_group().add_tool_activity(ToolActivityRecord.from_dict(act_data))
    elif ptype == "question_answer":
        insert_qa_card(_QuestionSummaryCard(part, theme=theme, parent=feed_host))
    elif ptype == "text":
        txt = str(part.get("text") or "")
        if txt:
            ensure_text_bubble().append_text(txt)


def restore_live_turn_widgets(  # noqa: PLR0913
    *,
    status: str,
    live_turn_active: bool,
    live_parts: Sequence[dict[str, Any]],
    theme: ThemeTokens,
    feed_host: QWidget,
    ensure_work_group: Callable[[], _WorkGroupWidget],
    ensure_text_bubble: Callable[[], _MessageBubble],
    insert_qa_card: Callable[[_QuestionSummaryCard], None],
    flush_and_finalize: Callable[[bool], None],
) -> None:
    """Recreate exact in-flight turn widgets when switching back to a running session."""
    if not live_turn_active and not live_parts:
        if status == "running":
            ensure_work_group()
        return

    for part in live_parts:
        _restore_live_part(
            part,
            theme=theme,
            feed_host=feed_host,
            ensure_work_group=ensure_work_group,
            ensure_text_bubble=ensure_text_bubble,
            insert_qa_card=insert_qa_card,
        )

    if not live_parts and status == "running":
        ensure_work_group()
    flush_and_finalize(status in {"running", "compacting"})


def _session_title_for(dock: AgentChatDock, session_id: str) -> str:
    with contextlib.suppress(Exception):
        return dock.agent.store.load_metadata(session_id).title
    return "Session"


def handle_background_agent_event(dock: AgentChatDock, event: AgentEvent) -> None:
    """Handle an AgentEvent emitted by a non-selected background session without UI leak."""
    kind = event.kind
    payload = event.payload
    sid = event.session_id
    if kind in SELECTOR_REFRESH_EVENTS:
        dock.refresh_sessions_combo()
        dock._emit_aggregate_status()  # noqa: SLF001
    if kind == "question_asked":
        title = _session_title_for(dock, sid)
        body = plain_notification_preview(str(payload.get("title") or "Question waiting"), 150)
        dock._notify_agent(  # noqa: SLF001
            f"AI Agent ({title}) needs input", body, cue="agent_wait", target_session_id=sid
        )
    elif kind == "permission_asked":
        title = _session_title_for(dock, sid)
        label = str(payload.get("display_label") or payload.get("tool_name") or "Tool")
        dock._notify_agent(  # noqa: SLF001
            f"AI Agent ({title}): Approval needed",
            f"Approve {label}",
            cue="agent_wait",
            target_session_id=sid,
        )
    elif kind == "can_tx_confirm_asked":
        title = _session_title_for(dock, sid)
        body = plain_notification_preview(
            str(payload.get("rationale") or payload.get("action") or "CAN TX approval"), 150
        )
        dock._notify_agent(  # noqa: SLF001
            f"AI Agent ({title}): CAN TX approval", body, cue="agent_wait", target_session_id=sid
        )
    elif kind == "turn_done" and not payload.get("stopped"):
        title = _session_title_for(dock, sid)
        preview = latest_assistant_preview(dock.agent, None, session_id=sid) or "Response is ready."
        dock._notify_agent(  # noqa: SLF001
            f"AI Agent ({title})", preview, cue="agent_done", target_session_id=sid
        )
    elif kind == "error":
        title = _session_title_for(dock, sid)
        err_text = str(payload.get("error", "Unknown agent error"))
        dock._notify_agent(  # noqa: SLF001
            f"AI Agent error ({title})",
            plain_notification_preview(err_text, 160),
            cue="error",
            target_session_id=sid,
        )


def _apply_status_event(dock: AgentChatDock, payload: dict[str, Any]) -> None:
    st = str(payload.get("status", "idle"))
    dock._active_session_status = st  # noqa: SLF001
    dock._is_busy = st in BUSY_STATUSES  # noqa: SLF001
    dock._sync_composer_buttons()  # noqa: SLF001
    if st == "compacting":
        set_compact_btn_busy(dock.compact_btn, busy=True)
    elif st == "running":
        dock.compact_btn.setEnabled(False)
        if not dock._active_turn_widgets:  # noqa: SLF001
            dock._ensure_active_work_group()  # noqa: SLF001
            dock._scroll_if_following()  # noqa: SLF001
    elif st in WAITING_STATUSES:
        dock.compact_btn.setEnabled(False)
        dock._flush_active_turn_renders()  # noqa: SLF001
        if dock._active_work_group is not None:  # noqa: SLF001
            dock._active_work_group.set_working(working=False)  # noqa: SLF001
    else:
        set_compact_btn_busy(dock.compact_btn, busy=False)
        dock._flush_active_turn_renders()  # noqa: SLF001
        if dock._active_work_group is not None:  # noqa: SLF001
            dock._active_work_group.set_working(working=False)  # noqa: SLF001
    dock.activity_banner.hide()
    sync_queue_bar(
        dock._refs,  # noqa: SLF001
        dock._queued_items,  # noqa: SLF001
        paused=dock._queue_paused,  # noqa: SLF001
        is_busy=dock._is_busy,  # noqa: SLF001
    )
    dock.refresh_sessions_combo()
    dock._emit_aggregate_status()  # noqa: SLF001


def _apply_message_added(dock: AgentChatDock, payload: dict[str, Any]) -> None:
    msg = ChatMessage.from_dict(payload)
    if msg.role == "assistant":
        dock._clear_active_turn_widgets()  # noqa: SLF001
        dock._append_message(msg)  # noqa: SLF001
        dock.refresh_sessions_combo()
        dock._scroll_if_following()  # noqa: SLF001
    elif msg.role == "user":
        dock._append_message(msg, before_active_turn=True)  # noqa: SLF001
        dock.refresh_sessions_combo()
        dock.show_latest()
    else:
        dock._append_message(msg)  # noqa: SLF001
        dock.refresh_sessions_combo()
        dock._scroll_if_following()  # noqa: SLF001


def _apply_streaming_event(dock: AgentChatDock, kind: str, payload: dict[str, Any]) -> bool:
    if kind == "status":
        _apply_status_event(dock, payload)
    elif kind == "text_delta":
        delta = str(payload.get("delta", ""))
        if delta and (dock._active_text_bubble is not None or delta.strip()):  # noqa: SLF001
            dock._ensure_active_text_bubble().append_text(delta)  # noqa: SLF001
            dock._scroll_if_following()  # noqa: SLF001
    elif kind == "thinking_delta":
        delta = str(payload.get("delta", ""))
        if delta:
            dock._ensure_active_work_group().append_thinking(delta)  # noqa: SLF001
            dock._scroll_if_following()  # noqa: SLF001
    elif kind == "tool_activity":
        rec = ToolActivityRecord.from_dict(payload)
        dock._ensure_active_work_group().add_tool_activity(rec)  # noqa: SLF001
        dock._scroll_if_following()  # noqa: SLF001
    elif kind == "message_added":
        _apply_message_added(dock, payload)
    else:
        return False
    return True


def _apply_card_event(dock: AgentChatDock, kind: str, payload: dict[str, Any]) -> bool:
    cards = dock._cards_panel  # noqa: SLF001
    rid = str(payload.get("request_id") or "") or None
    if kind == "question_asked":
        cards.show_question_card(payload)
    elif kind == "permission_asked":
        cards.show_permission_card(payload)
    elif kind == "permission_resolved":
        cards.clear_permission_card(request_id=rid)
    elif kind == "can_tx_confirm_asked":
        cards.show_can_tx_confirm_payload(payload)
    elif kind == "can_tx_confirm_resolved":
        cards.clear_can_tx_card(request_id=rid)
    elif kind == "question_resolved":
        cards.clear_question_card(request_id=rid)
        qa = payload.get("qa")
        if isinstance(qa, dict):
            qa_card = _QuestionSummaryCard(
                qa,
                theme=dock._theme,  # noqa: SLF001
                parent=dock._feed_host,  # noqa: SLF001
            )
            dock._insert_active_qa_card(qa_card)  # noqa: SLF001
            dock._scroll_if_following()  # noqa: SLF001
    else:
        return False
    return True


def _apply_card_and_meta_event(dock: AgentChatDock, kind: str, payload: dict[str, Any]) -> bool:
    handled = _apply_card_event(dock, kind, payload)
    if not handled:
        if kind == "context_usage":
            update_context_bar(
                dock.context_label,
                dock.compact_btn,
                ContextUsage.from_dict(payload),
                dock._theme,  # noqa: SLF001
            )
        elif kind == "queue_changed":
            dock._queued_items = list(payload.get("items") or ())  # noqa: SLF001
            dock._queue_paused = bool(payload.get("paused", False))  # noqa: SLF001
            sync_queue_bar(
                dock._refs,  # noqa: SLF001
                dock._queued_items,  # noqa: SLF001
                paused=dock._queue_paused,  # noqa: SLF001
                is_busy=dock._is_busy,  # noqa: SLF001
            )
        elif kind == "agreements_changed":
            update_agreements_bar(dock.agreements_btn, list(payload.get("agreements") or ()))
        elif kind == "session_updated":
            dock.refresh_sessions_combo()
        else:
            return False
    if kind in SELECTOR_REFRESH_EVENTS:
        dock.refresh_sessions_combo()
        dock._emit_aggregate_status()  # noqa: SLF001
    return True


def dispatch_active_agent_event(dock: AgentChatDock, event: AgentEvent) -> None:
    """Apply an AgentEvent belonging to the currently displayed session."""
    kind = event.kind
    payload = event.payload
    if _apply_streaming_event(dock, kind, payload) or _apply_card_and_meta_event(
        dock, kind, payload
    ):
        return
    if kind == "turn_done":
        dock._flush_active_turn_renders()  # noqa: SLF001
        if not payload.get("stopped"):
            preview = dock._latest_assistant_preview() or "Response is ready."  # noqa: SLF001
            dock._notify_agent("AI Agent", preview, cue="agent_done")  # noqa: SLF001
    elif kind == "compacted":
        if isinstance(payload.get("context_usage"), dict):
            update_context_bar(
                dock.context_label,
                dock.compact_btn,
                ContextUsage.from_dict(payload["context_usage"]),
                dock._theme,  # noqa: SLF001
            )
        ok = bool(payload.get("ok", True))
        detail = str(
            payload.get("detail") or ("Context compacted." if ok else "Compaction failed.")
        )
        dock._main_window.toasts.push(detail)  # noqa: SLF001
    elif kind == "error":
        dock._clear_active_turn_widgets()  # noqa: SLF001
        err_text = str(payload.get("error", "Unknown agent error"))
        if not payload.get("persisted"):
            err_msg = ChatMessage(
                id=new_agent_id("err"),
                role="system",
                text=f"**Error:** {err_text}",
                metadata={"error": True},
            )
            dock._append_message(err_msg)  # noqa: SLF001
            dock._scroll_if_following()  # noqa: SLF001
        dock._notify_agent(  # noqa: SLF001
            "AI Agent error",
            plain_notification_preview(err_text, 160),
            cue="error",
        )


__all__ = [
    "SELECTOR_REFRESH_EVENTS",
    "compute_aggregate_dock_status",
    "dispatch_active_agent_event",
    "format_session_combo_item",
    "handle_background_agent_event",
    "restore_live_turn_widgets",
    "session_status_dot_icon",
    "sync_session_selector",
]
