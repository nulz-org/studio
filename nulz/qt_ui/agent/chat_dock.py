"""Left-side embedded AgentChatDock with isolated multi-session views and live-turn restore."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import QFrame, QWidget

from nulz.agent.session_runtime import BUSY_STATUSES
from nulz.qt_ui.agent.agreements_dialog import AgreementsDialog
from nulz.qt_ui.agent.chat_attachments import (
    _AttachmentTray,
    attach_canvas_screenshot,
    attach_current_replay,
    attach_current_rom,
    can_accept_attachment_mime,
    focus_attachment_in_window,
    handle_attachment_mime_drop,
    make_local_file_attachment,
    make_pasted_png_attachment,
    open_chat_deeplink,
)
from nulz.qt_ui.agent.chat_cards_panel import _InlineCardsPanel
from nulz.qt_ui.agent.chat_dock_ui import (
    append_assistant_parts,
    apply_dock_theme,
    assemble_dock_layout,
    build_dock_chrome,
    build_session_menu,
    cancel_layout_renders,
    clear_feed_layout,
    dispose_feed_widget,
    latest_assistant_preview,
    prompt_export_session,
    prompt_import_session,
    prompt_rename_session,
    set_compact_btn_busy,
    sync_composer_buttons,
    sync_queue_bar,
    update_agreements_bar,
    update_context_bar,
)
from nulz.qt_ui.agent.chat_feed_items import (
    _MessageBubble,
    _QuestionSummaryCard,
    _WorkGroupWidget,
)
from nulz.qt_ui.agent.chat_sessions_ui import (
    compute_aggregate_dock_status,
    dispatch_active_agent_event,
    handle_background_agent_event,
    restore_live_turn_widgets,
    sync_session_selector,
)
from nulz.qt_ui.agent.chat_widgets import NEAR_BOTTOM_PX, plain_notification_preview
from nulz.qt_ui.theme import ThemeTokens, current_ui_scale

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QDragEnterEvent, QDropEvent

    from nulz.agent.chat_agent import ChatAgent
    from nulz.agent.types import AgentEvent, ChatMessage, UiAttachment
    from nulz.mcp.bridge import CanTxApprovalDecision, CanTxConfirmationRequest
    from nulz.qt_ui.agent.can_confirm_card import CanTxConfirmCard
    from nulz.qt_ui.agent.question_card import QuestionCard
    from nulz.qt_ui.agent.tool_permission_card import ToolPermissionCard
    from nulz.qt_ui.services import DialogService
    from nulz.qt_ui.shell import DashboardMainWindow


class AgentChatDock(QFrame):
    """Left-side AI Chat workbench dock with rounded bubbles, work groups, and smart scroll."""

    close_requested = Signal()
    settings_requested = Signal()
    external_mcp_requested = Signal()
    pick_element_requested = Signal()
    status_changed = Signal(str)
    _agent_event_signal = Signal(object)
    _plain_notification_preview = staticmethod(plain_notification_preview)

    def __init__(
        self,
        window: DashboardMainWindow,
        agent: ChatAgent,
        *,
        dialogs_provider: Callable[[], DialogService] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AgentChatDock")
        self.setAcceptDrops(True)
        self._main_window = window
        self.agent = agent
        self._dialogs_provider = dialogs_provider
        self._theme: ThemeTokens = window.theme
        self._active_turn_widgets: list[QWidget] = []
        self._active_work_group: _WorkGroupWidget | None = None
        self._active_text_bubble: _MessageBubble | None = None
        self._rendered_session_id: str = ""
        self._snapshot_event_seq: int = 0
        self._active_session_status: str = "idle"
        self._session_drafts: dict[str, tuple[str, tuple[UiAttachment, ...]]] = {}
        self._is_busy = False
        self._queued_items: list[dict[str, Any]] = []
        self._queue_paused = False
        self._follow_bottom = True
        self._programmatic_scroll = False
        self._closed = False
        self._last_theme_sig: tuple[str, float] | None = None

        self._agent_event_signal.connect(
            self._handle_agent_event,
            Qt.ConnectionType.QueuedConnection,
        )
        self._unsubscribe = self.agent.subscribe(self._on_agent_event_from_thread)
        self.agent.set_interactive_permissions(True)

        self._build_layout()
        self.refresh_sessions_combo()
        self.reload_active_session_view()
        self.refresh_engine_badge()
        self.set_theme(self._theme)

    def _build_layout(self) -> None:
        r = build_dock_chrome(self, on_configure=self.settings_requested.emit)
        self._refs = r
        self.session_combo = r.session_combo
        self.new_session_btn = r.new_session_btn
        self.session_menu_btn = r.session_menu_btn
        self.close_btn = r.close_btn
        self.engine_badge_btn = r.engine_badge_btn
        self.mcp_btn = r.mcp_btn
        self.onboarding_card = r.onboarding_card
        self._feed_frame = r.feed_frame
        self._scroll_area = r.scroll_area
        self._feed_host = r.feed_host
        self._feed_layout = r.feed_layout
        self.scroll_latest_btn = r.scroll_latest_btn
        self.activity_banner = r.activity_banner
        self.context_label = r.context_label
        self.agreements_btn = r.agreements_btn
        self.compact_btn = r.compact_btn
        self.queue_bar = r.queue_bar
        self.queue_label = r.queue_label
        self.resume_queue_btn = r.resume_queue_btn
        self.clear_queue_btn = r.clear_queue_btn
        self.pick_btn = r.pick_btn
        self.add_replay_btn = r.add_replay_btn
        self.add_rom_btn = r.add_rom_btn
        self.add_shot_btn = r.add_shot_btn
        self.add_file_btn = r.add_file_btn
        self.prompt_edit = r.prompt_edit
        self.queue_send_btn = r.queue_send_btn
        self.send_btn = r.send_btn
        # Preserve legacy attribute name ``dock.scroll`` used by existing Qt tests.
        self.__dict__["scroll"] = r.scroll_area

        self._cards_panel = _InlineCardsPanel(
            self,
            self.agent,
            self._theme,
            on_show_latest=self.show_latest,
            on_notify=self._notify_agent,
        )
        self._attachments = _AttachmentTray(
            self,
            self._theme,
            on_changed=self._sync_composer_buttons,
            on_focus=self.focus_attachment_in_ui,
        )

        assemble_dock_layout(self, r, self._cards_panel.host, self._attachments.frame)
        self._connect_chrome_signals()

    def _connect_chrome_signals(self) -> None:
        self.session_combo.currentIndexChanged.connect(self._on_session_selected)
        self.new_session_btn.clicked.connect(self._create_new_session)
        self.session_menu_btn.clicked.connect(self._open_session_menu)
        self.close_btn.clicked.connect(self.close_requested.emit)
        self.engine_badge_btn.clicked.connect(self.settings_requested.emit)
        self.mcp_btn.clicked.connect(self.external_mcp_requested.emit)

        vbar = self._scroll_area.verticalScrollBar()
        vbar.valueChanged.connect(self._on_scroll_value_changed)
        vbar.rangeChanged.connect(self._on_scroll_range_changed)
        self._scroll_area.viewport_resized.connect(self._on_feed_resized)
        self.scroll_latest_btn.clicked.connect(self.show_latest)

        self.agreements_btn.clicked.connect(self._open_agreements_dialog)
        self.compact_btn.clicked.connect(self._on_compact_clicked)
        self.resume_queue_btn.clicked.connect(self.agent.resume_queue)
        self.clear_queue_btn.clicked.connect(self.agent.clear_queue)

        self.pick_btn.clicked.connect(self.pick_element_requested.emit)
        self.add_replay_btn.clicked.connect(self.attach_current_replay)
        self.add_rom_btn.clicked.connect(self.attach_current_rom)
        self.add_shot_btn.clicked.connect(self.attach_canvas_screenshot)
        self.add_file_btn.clicked.connect(self.prompt_attach_file)

        self.prompt_edit.submit_requested.connect(self.submit_prompt)
        self.prompt_edit.image_pasted.connect(self.attach_pasted_png)
        self.prompt_edit.textChanged.connect(self._sync_composer_buttons)
        self.queue_send_btn.clicked.connect(self.submit_prompt)
        self.send_btn.clicked.connect(self._on_send_or_stop)

    # --- Compatible internal accessors used by tests ---

    @property
    def _inline_card_host(self) -> QWidget:
        return self._cards_panel.host

    @property
    def _active_question_card(self) -> QuestionCard | None:
        return self._cards_panel.active_question_card

    @property
    def _active_permission_card(self) -> ToolPermissionCard | None:
        return self._cards_panel.active_permission_card

    @property
    def _active_can_tx_card(self) -> CanTxConfirmCard | None:
        return self._cards_panel.active_can_tx_card

    # --- Theme & Chrome ---

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        scale_sig = (theme.name, round(current_ui_scale(), 2))
        if scale_sig == self._last_theme_sig:
            return
        self._last_theme_sig = scale_sig
        apply_dock_theme(self, self._refs, theme)
        self._sync_composer_buttons()
        self._cards_panel.set_theme(theme)
        self._attachments.set_theme(theme)
        self.refresh_sessions_combo()

    def _sync_composer_buttons(self) -> None:
        has_draft = bool(self.prompt_edit.toPlainText().strip() or self._attachments.has_items())
        sync_composer_buttons(self._refs, self._theme, is_busy=self._is_busy, has_draft=has_draft)

    def refresh_engine_badge(self) -> None:
        cfg = self._main_window.controller.settings.agent
        has_engine = bool(cfg.engine)
        self.onboarding_card.setVisible(not has_engine)
        if has_engine:
            model_short = cfg.model.split("/")[-1] if cfg.model else "default"
            label = f"{cfg.engine} · {model_short}"
            self.engine_badge_btn.setText(label if len(label) <= 34 else label[:31] + "...")
        else:
            self.engine_badge_btn.setText("Select CLI Engine...")

    # --- Smart Scroll ---

    def _is_near_bottom(self) -> bool:
        bar = self._scroll_area.verticalScrollBar()
        return (bar.maximum() - bar.value()) <= NEAR_BOTTOM_PX

    def _set_follow_bottom(self, value: bool) -> None:  # noqa: FBT001
        if self._follow_bottom == value:
            return
        self._follow_bottom = value
        self._update_scroll_latest_btn()

    def _position_scroll_latest_btn(self) -> None:
        fw = self._feed_frame.width()
        fh = self._feed_frame.height()
        bw = self.scroll_latest_btn.width() or 28
        bh = self.scroll_latest_btn.height() or 28
        self.scroll_latest_btn.move(max(4, fw - bw - 14), max(4, fh - bh - 10))
        self.scroll_latest_btn.raise_()

    def _update_scroll_latest_btn(self) -> None:
        bar = self._scroll_area.verticalScrollBar()
        show_btn = (not self._follow_bottom) and bar.maximum() > 0
        self.scroll_latest_btn.setVisible(show_btn)
        if show_btn:
            self._position_scroll_latest_btn()

    def _scroll_to_max(self) -> None:
        bar = self._scroll_area.verticalScrollBar()
        self._programmatic_scroll = True
        try:
            bar.setValue(bar.maximum())
        finally:
            self._programmatic_scroll = False

    def _scroll_if_following(self) -> None:
        if self._follow_bottom:
            self._scroll_to_max()

    def show_latest(self) -> None:
        """Re-engage bottom follow mode and jump to the latest message."""
        self._set_follow_bottom(value=True)
        self._scroll_to_max()
        QTimer.singleShot(0, self, self._scroll_if_following)

    def _on_scroll_value_changed(self, _value: int) -> None:
        if self._programmatic_scroll:
            return
        self._set_follow_bottom(self._is_near_bottom())

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._follow_bottom:
            self._scroll_to_max()
        elif self._is_near_bottom():
            self._set_follow_bottom(value=True)
        else:
            self._update_scroll_latest_btn()

    def _on_feed_resized(self) -> None:
        self._position_scroll_latest_btn()
        if self._follow_bottom:
            self._scroll_to_max()
        else:
            self._set_follow_bottom(self._is_near_bottom())

    # --- Sessions ---

    def _save_session_draft(self, session_id: str) -> None:
        if not session_id:
            return
        text = self.prompt_edit.toPlainText()
        atts = self._attachments.items
        if text or atts:
            self._session_drafts[session_id] = (text, atts)
        else:
            self._session_drafts.pop(session_id, None)

    def _restore_session_draft(self, session_id: str) -> None:
        text, atts = self._session_drafts.get(session_id, ("", ()))
        self.prompt_edit.setPlainText(text)
        self._attachments.clear()
        for att in atts:
            self._attachments.add(att)

    def _emit_aggregate_status(self) -> None:
        agg = compute_aggregate_dock_status(
            self.agent.session_statuses(),
            active_id=self._rendered_session_id or self.agent.active_session_id,
            active_override=self._active_session_status,
        )
        self.status_changed.emit(agg)

    def refresh_sessions_combo(self) -> None:
        sync_session_selector(
            self.session_combo,
            sessions=self.agent.list_sessions(),
            active_id=self.agent.active_session_id,
            statuses=self.agent.session_statuses(),
            theme=self._theme,
        )

    def _switch_to_session(self, session_id: str) -> None:
        if not session_id or session_id == self.agent.active_session_id:
            return
        try:
            self.agent.select_session(session_id)
        except FileNotFoundError:
            self.refresh_sessions_combo()
            return
        self.refresh_sessions_combo()
        self.reload_active_session_view()

    def _on_session_selected(self, index: int) -> None:
        sid = self.session_combo.itemData(index)
        if isinstance(sid, str) and sid and sid != self.agent.active_session_id:
            self._switch_to_session(sid)

    def _create_new_session(self) -> None:
        self.agent.create_session()
        self.refresh_sessions_combo()
        self.reload_active_session_view()

    def _open_session_menu(self) -> None:
        menu = build_session_menu(
            self,
            {
                "agreements": self._open_agreements_dialog,
                "rename": self._rename_session,
                "auto_title": self._auto_title_session,
                "export": self._export_session,
                "import": self._import_session,
                "delete": self._delete_session,
            },
        )
        menu.exec(self.session_menu_btn.mapToGlobal(self.session_menu_btn.rect().bottomLeft()))

    def _open_agreements_dialog(self) -> None:
        dlg = AgreementsDialog(self.agent, theme=self._theme, parent=self)
        dlg.exec()
        update_agreements_bar(
            self.agreements_btn,
            [a.to_dict() for a in self.agent.active_metadata().agreements],
        )

    def _rename_session(self) -> None:
        if prompt_rename_session(self, self.agent):
            self.refresh_sessions_combo()

    def _auto_title_session(self) -> None:
        if self.agent.request_auto_title():
            self._main_window.toasts.push("Refreshing session title...")
        else:
            self._main_window.toasts.push("Select a CLI engine to auto-title sessions.")

    def _resolve_dialogs(self) -> DialogService:
        provider = self._dialogs_provider
        return provider() if provider is not None else self._main_window.services.dialogs

    def _export_session(self) -> None:
        prompt_export_session(self, self._main_window, self.agent, dialogs=self._resolve_dialogs())

    def _import_session(self) -> None:
        dlgs = self._resolve_dialogs()
        if prompt_import_session(self, self._main_window, self.agent, dialogs=dlgs):
            self.refresh_sessions_combo()
            self.reload_active_session_view()

    def _delete_session(self) -> None:
        sid = self.agent.active_session_id
        self._session_drafts.pop(sid, None)
        self.agent.delete_session(sid)
        self.refresh_sessions_combo()
        self.reload_active_session_view(save_prev_draft=False)

    # --- Attachments ---

    @property
    def draft_attachments(self) -> tuple[UiAttachment, ...]:
        return self._attachments.items

    def add_attachment(self, attachment: UiAttachment) -> bool:
        """Attach a UiAttachment chip with deduplication by ``dedupe_key``."""
        return self._attachments.add(attachment)

    def set_attachment_comment(self, attachment_id: str, comment: str) -> bool:
        return self._attachments.set_comment(attachment_id, comment)

    def remove_attachment(self, attachment_id: str) -> bool:
        return self._attachments.remove(attachment_id)

    def clear_attachments(self) -> None:
        self._attachments.clear()

    def focus_attachment_in_ui(self, att: UiAttachment) -> None:
        """Jump back from a chip to its source element in the dashboard UI."""
        focus_attachment_in_window(self._main_window, self.agent, att)

    def attach_current_replay(self) -> bool:
        return attach_current_replay(self._main_window, self.add_attachment)

    def attach_current_rom(self) -> bool:
        return attach_current_rom(self._main_window, self.agent, self.add_attachment)

    def attach_canvas_screenshot(self) -> bool:
        return attach_canvas_screenshot(self._main_window, self.agent, self.add_attachment)

    def attach_pasted_png(self, png_bytes: bytes, *, label: str = "Pasted Screenshot") -> bool:
        return self.add_attachment(make_pasted_png_attachment(self.agent, png_bytes, label=label))

    def prompt_attach_file(self) -> None:
        chosen, _ = self._resolve_dialogs().open_file(self, "Attach File to AI Chat", "")
        if chosen:
            self.attach_local_file(Path(chosen))

    def attach_local_file(self, path: Path) -> bool:
        att = make_local_file_attachment(self.agent, path)
        return False if att is None else self.add_attachment(att)

    # --- Drag and Drop ---

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if can_accept_attachment_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if handle_attachment_mime_drop(
            event.mimeData(), self._main_window, self.agent, self.add_attachment
        ):
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    # --- Prompt submission & Deeplinks ---

    def _on_send_or_stop(self) -> None:
        if self.agent.is_busy:
            self.agent.stop()
        else:
            self.submit_prompt()

    def _on_compact_clicked(self) -> None:
        set_compact_btn_busy(self.compact_btn, busy=True)
        res = self.agent.send_message("/compact")
        if not res.get("accepted"):
            set_compact_btn_busy(self.compact_btn, busy=False)
            reason = str(res.get("error") or "Cannot compact session right now.")
            self._main_window.toasts.push(reason)

    def submit_prompt(self) -> None:
        text = self.prompt_edit.toPlainText().strip()
        if not text and not self._attachments.has_items():
            return
        atts = self._attachments.items
        res = self.agent.send_message(text, attachments=atts)
        if not res.get("preserve_draft"):
            self.prompt_edit.clear()
            self.clear_attachments()
            self._session_drafts.pop(self.agent.active_session_id, None)
        elif res.get("accepted"):
            self.prompt_edit.clear()

    def handle_deeplink(self, url: QUrl) -> None:
        open_chat_deeplink(self._main_window, self.agent, url)

    # --- Feed & Inline Cards ---

    def _insert_feed_widget(self, widget: QWidget, *, before_active_turn: bool = False) -> None:
        if before_active_turn and self._active_turn_widgets:
            idx = self._feed_layout.indexOf(self._active_turn_widgets[0])
            if idx >= 0:
                self._feed_layout.insertWidget(idx, widget)
                return
        self._feed_layout.insertWidget(self._feed_layout.count() - 1, widget)

    def _flush_active_turn_renders(self) -> None:
        if self._active_text_bubble is not None:
            self._active_text_bubble.flush_pending_render()
        if self._active_work_group is not None:
            self._active_work_group.flush_pending_render()

    def _reset_active_turn_refs(self) -> None:
        self._active_turn_widgets.clear()
        self._active_work_group = None
        self._active_text_bubble = None

    def _clear_active_turn_widgets(self) -> None:
        for w in self._active_turn_widgets:
            dispose_feed_widget(self._feed_layout, w)
        self._reset_active_turn_refs()

    def _insert_active_qa_card(self, card: _QuestionSummaryCard) -> None:
        if self._active_work_group is not None:
            self._active_work_group.set_working(working=False)
            self._active_work_group = None
        if self._active_text_bubble is not None:
            self._active_text_bubble.flush_pending_render()
            self._active_text_bubble = None
        self._insert_feed_widget(card)
        self._active_turn_widgets.append(card)

    def _finalize_restored_live_turn(self, still_working: bool) -> None:  # noqa: FBT001
        self._flush_active_turn_renders()
        if self._active_work_group is not None:
            self._active_work_group.set_working(working=still_working)

    def reload_active_session_view(self, *, save_prev_draft: bool = True) -> None:
        prev_sid = self._rendered_session_id
        snap = self.agent.session_view_snapshot(self.agent.active_session_id)
        if save_prev_draft and prev_sid and prev_sid != snap.session_id:
            self._save_session_draft(prev_sid)
        self._rendered_session_id = snap.session_id
        self._snapshot_event_seq = snap.event_seq
        self._active_session_status = snap.status
        self._is_busy = snap.status in BUSY_STATUSES

        self._reset_active_turn_refs()
        clear_feed_layout(self._feed_layout)
        self._cards_panel.clear_all()

        for msg in snap.messages:
            self._append_message(msg)

        restore_live_turn_widgets(
            status=snap.status,
            live_turn_active=snap.live_turn_active,
            live_parts=snap.live_parts,
            theme=self._theme,
            feed_host=self._feed_host,
            ensure_work_group=self._ensure_active_work_group,
            ensure_text_bubble=self._ensure_active_text_bubble,
            insert_qa_card=self._insert_active_qa_card,
            flush_and_finalize=self._finalize_restored_live_turn,
        )

        update_context_bar(
            self.context_label, self.compact_btn, snap.metadata.context_usage, self._theme
        )
        update_agreements_bar(self.agreements_btn, [a.to_dict() for a in snap.metadata.agreements])
        if snap.status == "compacting":
            set_compact_btn_busy(self.compact_btn, busy=True)
        elif snap.status in BUSY_STATUSES:
            set_compact_btn_busy(self.compact_btn, busy=False)
            self.compact_btn.setEnabled(False)
        else:
            set_compact_btn_busy(self.compact_btn, busy=False)

        self._queued_items = [i.to_dict() for i in snap.queued_items]
        self._queue_paused = snap.queue_paused
        sync_queue_bar(
            self._refs, self._queued_items, paused=self._queue_paused, is_busy=self._is_busy
        )
        self.activity_banner.hide()

        for q_payload in snap.pending_questions:
            self._cards_panel.show_question_card(q_payload, notify=False)
        for p_payload in snap.pending_permissions:
            self._cards_panel.show_permission_card(p_payload, notify=False)
        for tx_payload in snap.pending_can_tx:
            self._cards_panel.show_can_tx_confirm_payload(tx_payload, notify=False)

        if prev_sid and prev_sid != snap.session_id:
            self._restore_session_draft(snap.session_id)
        self._sync_composer_buttons()
        self.refresh_sessions_combo()
        self._emit_aggregate_status()
        self.show_latest()

    def _make_bubble(
        self,
        role: str,
        text: str,
        *,
        attachments: tuple[UiAttachment, ...] = (),
        is_error: bool = False,
    ) -> _MessageBubble:
        bubble = _MessageBubble(
            role,
            text,
            attachments=attachments,
            is_error=is_error,
            theme=self._theme,
            parent=self._feed_host,
        )
        bubble.link_clicked.connect(self.handle_deeplink)
        bubble.attachment_clicked.connect(self.focus_attachment_in_ui)
        return bubble

    def _append_message(self, msg: ChatMessage, *, before_active_turn: bool = False) -> None:
        if msg.role in ("user", "system"):
            is_err = bool(msg.metadata.get("error")) or msg.text.startswith("**Error:**")
            if msg.text.strip() or msg.attachments:
                bubble = self._make_bubble(
                    msg.role, msg.text, attachments=msg.attachments, is_error=is_err
                )
                self._insert_feed_widget(bubble, before_active_turn=before_active_turn)
            return
        append_assistant_parts(
            msg.normalized_parts(),
            theme=self._theme,
            feed_host=self._feed_host,
            make_bubble=lambda txt: self._make_bubble("assistant", txt),
            insert_widget=self._insert_feed_widget,
        )

    def _ensure_active_work_group(self) -> _WorkGroupWidget:
        if self._active_text_bubble is not None:
            self._active_text_bubble.flush_pending_render()
            self._active_text_bubble = None
        if self._active_work_group is None:
            wg = _WorkGroupWidget(working=True, theme=self._theme, parent=self._feed_host)
            self._insert_feed_widget(wg)
            self._active_turn_widgets.append(wg)
            self._active_work_group = wg
        return self._active_work_group

    def _ensure_active_text_bubble(self) -> _MessageBubble:
        if self._active_work_group is not None:
            self._active_work_group.set_working(working=False)
            if not self._active_work_group.has_steps:
                wg = self._active_work_group
                if wg in self._active_turn_widgets:
                    self._active_turn_widgets.remove(wg)
                dispose_feed_widget(self._feed_layout, wg)
            self._active_work_group = None
        if self._active_text_bubble is None:
            bubble = self._make_bubble("assistant", "")
            self._insert_feed_widget(bubble)
            self._active_turn_widgets.append(bubble)
            self._active_text_bubble = bubble
        return self._active_text_bubble

    def show_inline_can_tx_confirm(
        self,
        request: CanTxConfirmationRequest,
        on_decided: Callable[[CanTxApprovalDecision], None],
    ) -> CanTxConfirmCard:
        return self._cards_panel.show_can_tx_confirm(request, on_decided)

    def clear_inline_can_tx_card(self) -> None:
        self._cards_panel.clear_can_tx_card()

    def _reveal_chat_from_notification(self, target_session_id: str | None = None) -> None:
        with contextlib.suppress(RuntimeError, AttributeError):
            if not self._main_window.dock_host.is_dock_visible("agent_chat"):
                self._main_window.dock_host.set_dock_visible("agent_chat", visible=True)
                plugin = getattr(self._main_window, "agent_plugin", None)
                refresh_fn = getattr(plugin, "_refresh_chrome", None)
                if callable(refresh_fn):
                    refresh_fn()
            if (
                target_session_id is not None
                and target_session_id
                and target_session_id != self.agent.active_session_id
            ):
                self._switch_to_session(target_session_id)
            else:
                self.show_latest()

    def _latest_assistant_preview(self, *, session_id: str | None = None) -> str:
        bubble = (
            self._active_text_bubble
            if (session_id is None or session_id == self._rendered_session_id)
            else None
        )
        return latest_assistant_preview(self.agent, bubble, session_id=session_id)

    def _notify_agent(
        self,
        title: str,
        body: str,
        *,
        cue: str = "agent_wait",
        target_session_id: str | None = None,
    ) -> None:
        notify_fn = getattr(self._main_window, "notify_desktop", None)
        if callable(notify_fn):
            enabled = bool(self._main_window.controller.settings.agent.desktop_notifications)
            chat_visible = bool(self._main_window.dock_host.is_dock_visible("agent_chat"))
            is_bg = bool(target_session_id and target_session_id != self._rendered_session_id)
            notify_fn(
                title,
                body,
                enabled=enabled,
                is_surface_visible=(False if is_bg else chat_visible),
                on_click=lambda sid=target_session_id: self._reveal_chat_from_notification(sid),
            )
        play_fn = getattr(self._main_window, "play_cue", None)
        if callable(play_fn):
            play_fn(cue)

    # --- AgentEvent marshaling ---

    def _on_agent_event_from_thread(self, event: AgentEvent) -> None:
        if not self._closed:
            self._agent_event_signal.emit(event)

    def _handle_agent_event(self, event: AgentEvent) -> None:
        if self._closed:
            return
        if event.session_id != self._rendered_session_id:
            handle_background_agent_event(self, event)
            return
        if event.seq > 0 and event.seq <= self._snapshot_event_seq:
            return
        dispatch_active_agent_event(self, event)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._unsubscribe()
        with contextlib.suppress(RuntimeError, TypeError):
            self._agent_event_signal.disconnect(self._handle_agent_event)
        cancel_layout_renders(self._feed_layout)
        self._reset_active_turn_refs()
        self.agent.set_interactive_permissions(False)
        self._cards_panel.shutdown()


__all__ = ["AgentChatDock", "_MessageBubble", "_QuestionSummaryCard", "_WorkGroupWidget"]
