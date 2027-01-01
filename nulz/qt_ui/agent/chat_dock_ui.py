"""UI builders and chrome formatting helpers for AgentChatDock."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.agent.types import ChatMessage, ContextUsage, ToolActivityRecord
from nulz.qt_ui.agent._card_layout import ElidedPushButton
from nulz.qt_ui.agent.chat_feed_items import (
    _MessageBubble,
    _QuestionSummaryCard,
    _WorkGroupWidget,
)
from nulz.qt_ui.agent.chat_widgets import (
    _FitWidthScrollArea,
    _PromptInput,
    plain_notification_preview,
)
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.agent.chat_agent import ChatAgent
    from nulz.qt_ui.services import DialogService
    from nulz.qt_ui.shell import DashboardMainWindow


@dataclass
class _DockChromeRefs:
    head_bar: QWidget
    sub_bar: QWidget
    ctx_bar: QFrame
    quick_bar: QWidget
    composer: QWidget
    session_combo: QComboBox
    new_session_btn: QToolButton
    session_menu_btn: QToolButton
    close_btn: QToolButton
    engine_badge_btn: QPushButton
    mcp_btn: QPushButton
    onboarding_card: QFrame
    feed_frame: QWidget
    scroll_area: _FitWidthScrollArea
    feed_host: QWidget
    feed_layout: QVBoxLayout
    scroll_latest_btn: QToolButton
    activity_banner: QLabel
    context_label: QLabel
    agreements_btn: QPushButton
    compact_btn: QPushButton
    queue_bar: QFrame
    queue_label: QLabel
    resume_queue_btn: QPushButton
    clear_queue_btn: QPushButton
    pick_btn: QPushButton
    add_replay_btn: QPushButton
    add_rom_btn: QPushButton
    add_shot_btn: QPushButton
    add_file_btn: QPushButton
    prompt_edit: _PromptInput
    queue_send_btn: QPushButton
    send_btn: QPushButton


def build_dock_chrome(parent: QWidget, *, on_configure: Callable[[], None]) -> _DockChromeRefs:
    """Build all static chrome widgets for AgentChatDock and return structured references."""
    (
        head_bar,
        session_combo,
        new_session_btn,
        session_menu_btn,
        close_btn,
    ) = build_header_bar(parent)
    sub_bar, engine_badge_btn, mcp_btn = build_sub_bar(parent)
    onboarding_card = build_onboarding_card(parent, on_configure)
    feed_frame, scroll_area, feed_host, feed_layout, scroll_latest_btn = build_feed_frame(parent)
    activity_banner = QLabel("", parent)
    activity_banner.setContentsMargins(8, 3, 8, 3)
    activity_banner.hide()
    ctx_bar, context_label, agreements_btn, compact_btn = build_context_bar(parent)
    queue_bar, queue_label, resume_queue_btn, clear_queue_btn = build_queue_bar(parent)
    quick_bar, pick_btn, add_replay_btn, add_rom_btn, add_shot_btn, add_file_btn = (
        build_quick_attach_bar(parent)
    )
    composer, prompt_edit, queue_send_btn, send_btn = build_composer(parent)
    set_ui_ids(
        (
            (parent, "dock.agent_chat"),
            (session_combo, "dock.agent_chat.session_combo"),
            (new_session_btn, "dock.agent_chat.new_session_btn"),
            (session_menu_btn, "dock.agent_chat.session_menu_btn"),
            (close_btn, "dock.agent_chat.close_btn"),
            (engine_badge_btn, "dock.agent_chat.engine_badge_btn"),
            (mcp_btn, "dock.agent_chat.mcp_btn"),
            (onboarding_card, "dock.agent_chat.onboarding_card"),
            (scroll_area, "dock.agent_chat.feed_scroll"),
            (scroll_latest_btn, "dock.agent_chat.scroll_latest_btn"),
            (activity_banner, "dock.agent_chat.activity_banner"),
            (context_label, "dock.agent_chat.context_label"),
            (agreements_btn, "dock.agent_chat.agreements_btn"),
            (compact_btn, "dock.agent_chat.compact_btn"),
            (queue_bar, "dock.agent_chat.queue_bar"),
            (pick_btn, "dock.agent_chat.pick_btn"),
            (add_replay_btn, "dock.agent_chat.add_replay_btn"),
            (add_rom_btn, "dock.agent_chat.add_rom_btn"),
            (add_shot_btn, "dock.agent_chat.add_shot_btn"),
            (add_file_btn, "dock.agent_chat.add_file_btn"),
            (prompt_edit, "dock.agent_chat.prompt_edit"),
            (queue_send_btn, "dock.agent_chat.queue_send_btn"),
            (send_btn, "dock.agent_chat.send_btn"),
        )
    )
    return _DockChromeRefs(
        head_bar=head_bar,
        sub_bar=sub_bar,
        ctx_bar=ctx_bar,
        quick_bar=quick_bar,
        composer=composer,
        session_combo=session_combo,
        new_session_btn=new_session_btn,
        session_menu_btn=session_menu_btn,
        close_btn=close_btn,
        engine_badge_btn=engine_badge_btn,
        mcp_btn=mcp_btn,
        onboarding_card=onboarding_card,
        feed_frame=feed_frame,
        scroll_area=scroll_area,
        feed_host=feed_host,
        feed_layout=feed_layout,
        scroll_latest_btn=scroll_latest_btn,
        activity_banner=activity_banner,
        context_label=context_label,
        agreements_btn=agreements_btn,
        compact_btn=compact_btn,
        queue_bar=queue_bar,
        queue_label=queue_label,
        resume_queue_btn=resume_queue_btn,
        clear_queue_btn=clear_queue_btn,
        pick_btn=pick_btn,
        add_replay_btn=add_replay_btn,
        add_rom_btn=add_rom_btn,
        add_shot_btn=add_shot_btn,
        add_file_btn=add_file_btn,
        prompt_edit=prompt_edit,
        queue_send_btn=queue_send_btn,
        send_btn=send_btn,
    )


def build_header_bar(
    parent: QWidget,
) -> tuple[QWidget, QComboBox, QToolButton, QToolButton, QToolButton]:
    head_bar = QWidget(parent)
    head_bar.setObjectName("WidgetHead")
    head_bar.setFixedHeight(32)
    head = QHBoxLayout(head_bar)
    head.setContentsMargins(8, 0, 6, 0)
    head.setSpacing(4)

    title_lbl = QLabel("AI", head_bar)
    title_lbl.setStyleSheet("font-weight: 700; font-size: 11px;")
    title_lbl.hide()
    head.addWidget(title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

    session_combo = QComboBox(head_bar)
    session_combo.setObjectName("AgentSessionCombo")
    session_combo.setMinimumWidth(80)
    session_combo.setFixedHeight(24)
    session_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    head.addWidget(session_combo, 1, Qt.AlignmentFlag.AlignVCenter)

    new_session_btn = QToolButton(head_bar)
    new_session_btn.setObjectName("AgentHeadBtn")
    new_session_btn.setAutoRaise(False)
    new_session_btn.setFixedSize(24, 24)
    new_session_btn.setIconSize(QSize(12, 12))
    new_session_btn.setToolTip("New Chat Session")
    head.addWidget(new_session_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    session_menu_btn = QToolButton(head_bar)
    session_menu_btn.setObjectName("AgentHeadBtn")
    session_menu_btn.setAutoRaise(False)
    session_menu_btn.setFixedSize(24, 24)
    session_menu_btn.setIconSize(QSize(12, 12))
    session_menu_btn.setToolTip("Session Export / Import / Delete")
    head.addWidget(session_menu_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    close_btn = QToolButton(head_bar)
    close_btn.setObjectName("DockCloseBtn")
    close_btn.setFixedSize(22, 22)
    close_btn.setIconSize(QSize(11, 11))
    close_btn.setToolTip("Hide AI Chat (Alt+I)")
    close_btn.hide()
    head.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
    return head_bar, session_combo, new_session_btn, session_menu_btn, close_btn


def build_sub_bar(parent: QWidget) -> tuple[QWidget, QPushButton, QPushButton]:
    sub_bar = QWidget(parent)
    sub_bar.setObjectName("AgentSubBar")
    sub_bar.setFixedHeight(30)
    sub_row = QHBoxLayout(sub_bar)
    sub_row.setContentsMargins(8, 0, 6, 0)
    sub_row.setSpacing(6)

    engine_badge_btn = QPushButton("Select CLI Engine...", sub_bar)
    engine_badge_btn.setObjectName("AgentSubBtn")
    engine_badge_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    engine_badge_btn.setToolTip("Configure CLI Engine, Model & Policies")
    sub_row.addWidget(engine_badge_btn, 1, Qt.AlignmentFlag.AlignVCenter)

    mcp_btn = QPushButton("MCP", sub_bar)
    mcp_btn.setObjectName("AgentSubBtn")
    mcp_btn.setIconSize(QSize(11, 11))
    mcp_btn.setToolTip("External Agent (MCP) Connection")
    sub_row.addWidget(mcp_btn, 0, Qt.AlignmentFlag.AlignVCenter)
    return sub_bar, engine_badge_btn, mcp_btn


def build_onboarding_card(parent: QWidget, on_configure: Callable[[], None]) -> QFrame:
    card = QFrame(parent)
    card.setObjectName("AgentOnboardingCard")
    ob_layout = QVBoxLayout(card)
    ob_layout.setContentsMargins(10, 8, 10, 8)
    ob_layout.setSpacing(6)
    ob_lbl = QLabel(
        "Select a local CLI engine (Codex, Claude Code, Antigravity, Cursor, OpenCode, "
        "or Kimi) to enable the embedded dashboard assistant.",
        card,
    )
    ob_lbl.setWordWrap(True)
    ob_layout.addWidget(ob_lbl)
    ob_btn = QPushButton("Configure CLI Engine...", card)
    ob_btn.clicked.connect(on_configure)
    ob_layout.addWidget(ob_btn)
    return card


def build_feed_frame(
    parent: QWidget,
) -> tuple[QWidget, _FitWidthScrollArea, QWidget, QVBoxLayout, QToolButton]:
    feed_frame = QWidget(parent)
    feed_frame_lay = QVBoxLayout(feed_frame)
    feed_frame_lay.setContentsMargins(0, 0, 0, 0)
    feed_frame_lay.setSpacing(0)

    scroll_area = _FitWidthScrollArea(feed_frame)
    scroll_area.setObjectName("AgentFeedScroll")
    scroll_area.setFrameShape(QFrame.Shape.NoFrame)
    feed_host = QWidget(scroll_area)
    feed_host.setObjectName("AgentFeedHost")
    feed_layout = QVBoxLayout(feed_host)
    feed_layout.setContentsMargins(8, 8, 8, 8)
    feed_layout.setSpacing(6)
    feed_layout.addStretch(1)
    scroll_area.setWidget(feed_host)
    feed_frame_lay.addWidget(scroll_area, 1)

    scroll_latest_btn = QToolButton(feed_frame)
    scroll_latest_btn.setObjectName("AgentScrollLatestBtn")
    scroll_latest_btn.setIconSize(QSize(14, 14))
    scroll_latest_btn.setToolTip("Jump to latest message")
    scroll_latest_btn.hide()
    return feed_frame, scroll_area, feed_host, feed_layout, scroll_latest_btn


def build_context_bar(parent: QWidget) -> tuple[QFrame, QLabel, QPushButton, QPushButton]:
    ctx_bar = QFrame(parent)
    ctx_row = QHBoxLayout(ctx_bar)
    ctx_row.setContentsMargins(8, 3, 8, 3)
    ctx_row.setSpacing(6)
    context_label = QLabel("Context: --", ctx_bar)
    context_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    context_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 10px;")
    ctx_row.addWidget(context_label, 1)

    agreements_btn = QPushButton("Agreements (0)", ctx_bar)
    agreements_btn.setObjectName("AgentLinkBtn")
    agreements_btn.setFlat(True)
    agreements_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    agreements_btn.setToolTip("View and edit session agreements")
    agreements_btn.hide()
    ctx_row.addWidget(agreements_btn)

    compact_btn = QPushButton("Compact", ctx_bar)
    compact_btn.setObjectName("AgentLinkBtn")
    compact_btn.setFlat(True)
    compact_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    compact_btn.setToolTip("Compact conversation context (/compact)")
    ctx_row.addWidget(compact_btn)
    return ctx_bar, context_label, agreements_btn, compact_btn


def build_queue_bar(parent: QWidget) -> tuple[QFrame, QLabel, QPushButton, QPushButton]:
    queue_bar = QFrame(parent)
    q_row = QHBoxLayout(queue_bar)
    q_row.setContentsMargins(8, 2, 8, 2)
    q_row.setSpacing(6)
    queue_label = QLabel("", queue_bar)
    queue_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    q_row.addWidget(queue_label, 1)
    resume_queue_btn = QPushButton("Resume", queue_bar)
    resume_queue_btn.setObjectName("AgentMiniBtn")
    q_row.addWidget(resume_queue_btn)
    clear_queue_btn = QPushButton("Clear", queue_bar)
    clear_queue_btn.setObjectName("AgentMiniBtn")
    q_row.addWidget(clear_queue_btn)
    queue_bar.hide()
    return queue_bar, queue_label, resume_queue_btn, clear_queue_btn


def build_quick_attach_bar(
    parent: QWidget,
) -> tuple[QWidget, QPushButton, QPushButton, QPushButton, QPushButton, QPushButton]:
    quick_bar = QWidget(parent)
    quick_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    quick_row = QHBoxLayout(quick_bar)
    quick_row.setContentsMargins(6, 3, 6, 3)
    quick_row.setSpacing(3)

    specs = (
        ("Pick", "Pick any dashboard UI element (Alt+Shift+P)"),
        ("Replay", "Attach current replay cursor / IN..OUT loop"),
        ("ROM", "Attach active ROM table / selected cells"),
        ("Shot", "Capture current dashboard canvas screenshot and attach"),
        ("File", "Attach local file or image"),
    )
    buttons: list[QPushButton] = []
    for label, tooltip in specs:
        btn = ElidedPushButton(label, quick_bar)
        btn.setObjectName("AgentMiniBtn")
        # Keep stock QPushButton Minimum horizontal policy so QHBoxLayout matches
        # native Fusion widths at standard dock width, fills wide docks evenly,
        # and elides labels cleanly on narrow docks.
        btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        btn.setIconSize(QSize(11, 11))
        btn.setToolTip(tooltip)
        quick_row.addWidget(btn, 1)
        buttons.append(btn)
    return quick_bar, buttons[0], buttons[1], buttons[2], buttons[3], buttons[4]


def build_composer(parent: QWidget) -> tuple[QWidget, _PromptInput, QPushButton, QPushButton]:
    comp = QWidget(parent)
    comp_row = QHBoxLayout(comp)
    comp_row.setContentsMargins(8, 2, 8, 8)
    comp_row.setSpacing(6)

    prompt_edit = _PromptInput(comp)
    prompt_edit.setObjectName("AgentPromptEdit")
    prompt_edit.setPlaceholderText(
        "Ask about telemetry, CAN frames, or ROM... (/compact, /debug, /selfcheck)"
    )
    prompt_edit.setFixedHeight(64)
    comp_row.addWidget(prompt_edit, 1)

    btn_col = QVBoxLayout()
    btn_col.setContentsMargins(0, 0, 0, 0)
    btn_col.setSpacing(4)

    queue_send_btn = QPushButton("", comp)
    queue_send_btn.setObjectName("AgentQueueBtn")
    queue_send_btn.setFixedSize(40, 30)
    queue_send_btn.setIconSize(QSize(13, 13))
    queue_send_btn.setToolTip("Queue message for next turn (Enter)")
    queue_send_btn.hide()
    btn_col.addWidget(queue_send_btn)

    send_btn = QPushButton("", comp)
    send_btn.setObjectName("AgentSendBtn")
    send_btn.setFixedSize(40, 64)
    send_btn.setIconSize(QSize(15, 15))
    send_btn.setToolTip("Send message (Enter)")
    btn_col.addWidget(send_btn)
    comp_row.addLayout(btn_col)
    return comp, prompt_edit, queue_send_btn, send_btn


def assemble_dock_layout(
    parent: QWidget,
    refs: _DockChromeRefs,
    cards_host: QWidget,
    attachments_frame: QWidget,
) -> None:
    """Mount all chat dock sections vertically on ``parent``."""
    root = QVBoxLayout(parent)
    root.setContentsMargins(0, 0, 0, 0)
    root.setSpacing(0)
    root.addWidget(refs.head_bar)
    root.addWidget(refs.sub_bar)
    root.addWidget(refs.onboarding_card)
    root.addWidget(refs.feed_frame, 1)
    root.addWidget(cards_host)
    root.addWidget(refs.activity_banner)
    root.addWidget(refs.ctx_bar)
    root.addWidget(refs.queue_bar)
    root.addWidget(attachments_frame)
    root.addWidget(refs.quick_bar)
    root.addWidget(refs.composer)


def apply_dock_theme(dock: QFrame, refs: _DockChromeRefs, theme: ThemeTokens) -> None:
    dock_bg = "#161616" if theme.is_dark else "#f2f2f2"
    sub_bg = "#1a1a1a" if theme.is_dark else "#eaeaea"
    border = "#282828" if theme.is_dark else "#d0d0d0"
    card_bg = "#1f1f1f" if theme.is_dark else "#ffffff"
    card_border = "#333333" if theme.is_dark else "#cccccc"
    dock.setStyleSheet(
        f"#AgentChatDock, QScrollArea#AgentFeedScroll, #AgentFeedHost "
        f"{{ background: {dock_bg}; border: none; }}"
        f"#AgentChatDock {{ border-right: 1px solid {border}; }}"
        f"#AgentSubBar {{ background: {sub_bg}; border-bottom: 1px solid {border}; }}"
    )
    refs.onboarding_card.setStyleSheet(
        f"#AgentOnboardingCard {{ background: {card_bg}; border: 1px solid {card_border}; "
        "border-radius: 4px; margin: 6px; }"
    )
    refs.activity_banner.setStyleSheet(
        f"font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; color: {theme.cyan}; "
        f"background: {theme.raised}; border-top: 1px solid {theme.thin};"
    )
    i11, i12, i14 = scaled_px(11), scaled_px(12), scaled_px(14)
    refs.new_session_btn.setIcon(render_icon("plus", theme.soft, i12))
    refs.session_menu_btn.setIcon(render_icon("ellipsis", theme.soft, i12))
    refs.close_btn.setIcon(render_icon("close", theme.muted, i11))
    refs.mcp_btn.setIcon(render_icon("plug", theme.cyan, i11))
    refs.pick_btn.setIcon(render_icon("crosshair", theme.soft, i11))
    refs.add_replay_btn.setIcon(render_icon("replay", theme.soft, i11))
    refs.add_rom_btn.setIcon(render_icon("chip", theme.soft, i11))
    refs.add_shot_btn.setIcon(render_icon("camera", theme.soft, i11))
    refs.add_file_btn.setIcon(render_icon("paperclip", theme.soft, i11))
    refs.scroll_latest_btn.setIcon(render_icon("arrowDown", theme.text, i14))
    refs.queue_send_btn.setIcon(render_icon("send", theme.soft, i12))
    for idx in range(refs.feed_layout.count()):
        item = refs.feed_layout.itemAt(idx)
        w = item.widget() if item is not None else None
        if isinstance(w, (_MessageBubble, _WorkGroupWidget, _QuestionSummaryCard)):
            w.set_theme(theme)


def cancel_feed_widget_render(widget: QWidget) -> None:
    """Stop any pending streaming render timer on a feed widget before disposal."""
    if isinstance(widget, (_MessageBubble, _WorkGroupWidget)):
        widget.cancel_pending_render()


def dispose_feed_widget(layout: QVBoxLayout, widget: QWidget) -> None:
    """Cancel pending streaming renders and detach a widget from the chat feed layout."""
    cancel_feed_widget_render(widget)
    layout.removeWidget(widget)
    widget.hide()
    widget.setParent(None)
    widget.deleteLater()


def clear_feed_layout(layout: QVBoxLayout) -> None:
    """Cancel pending renders and dispose every feed item above the trailing stretch."""
    while layout.count() > 1:
        item = layout.takeAt(0)
        if item is None:
            break
        widget = item.widget()
        if widget is not None:
            cancel_feed_widget_render(widget)
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()


def cancel_layout_renders(layout: QVBoxLayout) -> None:
    """Cancel pending streaming render timers on every widget currently in the feed."""
    for idx in range(layout.count()):
        item = layout.itemAt(idx)
        widget = item.widget() if item is not None else None
        if widget is not None:
            cancel_feed_widget_render(widget)


def set_compact_btn_busy(compact_btn: QPushButton, *, busy: bool) -> None:
    """Toggle the Compact link button between idle and busy styling."""
    compact_btn.setEnabled(not busy)
    compact_btn.setText("Compacting..." if busy else "Compact")
    compact_btn.setProperty("busy", "true" if busy else "false")
    compact_btn.style().unpolish(compact_btn)
    compact_btn.style().polish(compact_btn)


def sync_composer_buttons(
    refs: _DockChromeRefs,
    theme: ThemeTokens,
    *,
    is_busy: bool,
    has_draft: bool,
) -> None:
    if is_busy:
        refs.queue_send_btn.setVisible(has_draft)
        refs.send_btn.setProperty("split", "true" if has_draft else "false")
        refs.send_btn.setFixedSize(40, 30 if has_draft else 64)
        icon_sz = 12 if has_draft else 14
        refs.send_btn.setIconSize(QSize(icon_sz, icon_sz))
        refs.send_btn.setIcon(render_icon("streamStop", theme.text, icon_sz))
        refs.send_btn.setToolTip("Stop generation")
        refs.send_btn.setProperty("busy", "true")
    else:
        refs.queue_send_btn.hide()
        refs.send_btn.setProperty("split", "false")
        refs.send_btn.setFixedSize(40, 64)
        refs.send_btn.setIconSize(QSize(15, 15))
        refs.send_btn.setIcon(render_icon("send", theme.text, 15))
        refs.send_btn.setToolTip("Send message (Enter)")
        refs.send_btn.setProperty("busy", "false")
    refs.send_btn.style().unpolish(refs.send_btn)
    refs.send_btn.style().polish(refs.send_btn)


def update_context_bar(
    context_label: QLabel,
    compact_btn: QPushButton,
    usage: ContextUsage,
    theme: ThemeTokens,
) -> None:
    if usage.window_tokens > 0:
        used_k = usage.used_tokens / 1000.0
        win_k = usage.window_tokens / 1000.0
        context_label.setText(f"Context: {used_k:.1f}k / {win_k:.0f}k ({usage.percent:.0f}%)")
        if usage.near_limit:
            context_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 10px; font-weight: 700; color: {theme.amber};"
            )
            compact_btn.setProperty("warn", "true")
        else:
            context_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.soft};"
            )
            compact_btn.setProperty("warn", "false")
        compact_btn.style().unpolish(compact_btn)
        compact_btn.style().polish(compact_btn)
    else:
        context_label.setText("Context: --")


def update_agreements_bar(agreements_btn: QPushButton, agreements: list[dict[str, Any]]) -> None:
    active = [a for a in agreements if a.get("status", "active") == "active"]
    total = len(agreements)
    if total == 0:
        agreements_btn.hide()
        return
    label = f"Agreements ({len(active)})" if active else f"Agreements (0/{total})"
    agreements_btn.setText(label)
    if active:
        lines = [
            f"• {str(a.get('title', '')).strip()}: {str(a.get('detail', '')).strip()}"
            for a in active
        ]
        agreements_btn.setToolTip(
            "Active session agreements (click to view/edit):\n" + "\n".join(lines)
        )
    else:
        agreements_btn.setToolTip(f"{total} revoked agreement(s) (click to view/edit)")
    agreements_btn.show()


def sync_queue_bar(
    refs: _DockChromeRefs,
    queued_items: Sequence[dict[str, Any]],
    *,
    paused: bool,
    is_busy: bool,
) -> None:
    if not queued_items:
        refs.queue_bar.hide()
        return
    previews: list[str] = []
    tooltip_lines: list[str] = []
    for idx, item in enumerate(queued_items, start=1):
        raw_txt = " ".join(str(item.get("text") or "").split())
        short = raw_txt if len(raw_txt) <= 24 else raw_txt[:21] + "..."
        if short:
            previews.append(f'"{short}"')
        tooltip_lines.append(f"{idx}. {raw_txt or '(attachment)'}")
    preview_suffix = f": {' · '.join(previews[:2])}" if previews else ""
    if len(previews) > 2:
        preview_suffix += f" (+{len(previews) - 2})"
    state_suffix = " (paused)" if paused else ""
    refs.queue_label.setText(f"Queued ({len(queued_items)}){state_suffix}{preview_suffix}")
    refs.queue_label.setToolTip("Queued messages:\n" + "\n".join(tooltip_lines))
    can_send_now = paused or (not is_busy)
    refs.resume_queue_btn.setText("Resume" if paused else "Send")
    refs.resume_queue_btn.setToolTip("Send next queued message now")
    refs.resume_queue_btn.setVisible(can_send_now)
    refs.queue_bar.show()


def _append_work_part(
    part: dict[str, Any],
    cur_work: _WorkGroupWidget | None,
    *,
    theme: ThemeTokens,
    feed_host: QWidget,
    insert_widget: Callable[[QWidget], None],
) -> _WorkGroupWidget | None:
    ptype = part.get("type")
    if ptype == "thinking":
        t_text = str(part.get("text") or "")
        if not t_text.strip():
            return cur_work
        if cur_work is None:
            cur_work = _WorkGroupWidget(working=False, theme=theme, parent=feed_host)
            insert_widget(cur_work)
        cur_work.append_thinking(t_text)
        return cur_work
    act_data = part.get("activity")
    if not isinstance(act_data, dict):
        return cur_work
    if cur_work is None:
        cur_work = _WorkGroupWidget(working=False, theme=theme, parent=feed_host)
        insert_widget(cur_work)
    cur_work.add_tool_activity(ToolActivityRecord.from_dict(act_data))
    return cur_work


def append_assistant_parts(
    parts: Sequence[dict[str, Any]],
    *,
    theme: ThemeTokens,
    feed_host: QWidget,
    make_bubble: Callable[[str], _MessageBubble],
    insert_widget: Callable[[QWidget], None],
) -> None:
    cur_work: _WorkGroupWidget | None = None
    for part in parts:
        ptype = part.get("type")
        if ptype in ("thinking", "tool"):
            cur_work = _append_work_part(
                part,
                cur_work,
                theme=theme,
                feed_host=feed_host,
                insert_widget=insert_widget,
            )
        elif ptype == "question_answer":
            cur_work = None
            insert_widget(_QuestionSummaryCard(part, theme=theme, parent=feed_host))
        elif ptype == "text":
            txt = str(part.get("text") or "")
            if txt.strip():
                cur_work = None
                insert_widget(make_bubble(txt))


def latest_assistant_preview(
    agent: ChatAgent,
    active_bubble: _MessageBubble | None,
    *,
    session_id: str | None = None,
) -> str:
    msgs: tuple[ChatMessage, ...] | list[ChatMessage]
    try:
        msgs = (
            agent.store.load_messages(session_id)
            if (session_id is not None and session_id)
            else agent.active_messages()
        )
    except Exception:  # noqa: BLE001
        msgs = ()
    for msg in reversed(msgs):
        if msg.role == "assistant":
            preview = plain_notification_preview(msg.text)
            if preview:
                return preview
            for part in reversed(msg.normalized_parts()):
                if part.get("type") == "text":
                    preview = plain_notification_preview(str(part.get("text") or ""))
                    if preview:
                        return preview
            break
    if active_bubble is not None:
        return plain_notification_preview(active_bubble.raw_text)
    return ""


def prompt_rename_session(parent: QWidget, agent: ChatAgent) -> bool:
    meta = agent.active_metadata()
    text, ok = QInputDialog.getText(
        parent, "Rename Chat Session", "Session title:", text=meta.title
    )
    if ok and text.strip():
        agent.rename_session(meta.id, text.strip(), source="user")
        return True
    return False


def prompt_export_session(
    parent: QWidget,
    window: DashboardMainWindow,
    agent: ChatAgent,
    *,
    dialogs: DialogService | None = None,
) -> None:
    active_dialogs = dialogs if dialogs is not None else window.services.dialogs
    chosen, _ = active_dialogs.save_file(
        parent,
        "Export Chat Session",
        f"{agent.active_session_id}.tar.gz",
        "Archives (*.tar.gz)",
    )
    if chosen:
        out = agent.store.export_session_archive(agent.active_session_id, Path(chosen))
        window.toasts.push(f"Exported chat session · {out.name}")


def prompt_import_session(
    parent: QWidget,
    window: DashboardMainWindow,
    agent: ChatAgent,
    *,
    dialogs: DialogService | None = None,
) -> bool:
    active_dialogs = dialogs if dialogs is not None else window.services.dialogs
    chosen, _ = active_dialogs.open_file(parent, "Import Chat Session", "", "Archives (*.tar.gz)")
    if not chosen:
        return False
    try:
        meta = agent.store.import_session_archive(Path(chosen))
        agent.select_session(meta.id)
        window.toasts.push(f"Imported chat session · {meta.title}")
    except Exception as error:  # noqa: BLE001
        window.toasts.push(f"Import failed: {error}")
        return False
    return True


def build_session_menu(parent: QWidget, handlers: dict[str, Callable[[], None]]) -> QMenu:
    menu = QMenu(parent)
    menu.addAction("Session Agreements...", handlers["agreements"])
    menu.addAction("Rename Session...", handlers["rename"])
    menu.addAction("Auto-Title Session", handlers["auto_title"])
    menu.addSeparator()
    menu.addAction("Export Session (.tar.gz)...", handlers["export"])
    menu.addAction("Import Session (.tar.gz)...", handlers["import"])
    menu.addSeparator()
    menu.addAction("Delete Current Session", handlers["delete"])
    return menu
