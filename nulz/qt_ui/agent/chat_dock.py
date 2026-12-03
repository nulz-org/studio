"""Left-side embedded AgentChatDock with Markdown, deeplinks, chips, D&D, and inline cards."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QKeyEvent, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.agent.chat_agent import ChatAgent
from tools.can_dashboard.agent.types import (
    AgentEvent,
    ChatMessage,
    ChatQuestion,
    ChatQuestionOption,
    ContextUsage,
    QuestionRequest,
    ToolActivityRecord,
    UiAttachment,
    new_agent_id,
)
from tools.can_dashboard.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
)
from tools.can_dashboard.qt_ui.agent.can_confirm_card import CanTxConfirmCard
from tools.can_dashboard.qt_ui.agent.element_picker import (
    build_channel_attachment,
    build_replay_attachment,
    build_rom_attachment,
)
from tools.can_dashboard.qt_ui.agent.markdown_view import render_markdown_html
from tools.can_dashboard.qt_ui.agent.question_card import QuestionCard
from tools.can_dashboard.qt_ui.docks import CHANNEL_MIME_TYPE
from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.rom.tree_dock import ROM_TABLE_MIME_TYPE
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow


class _PromptInput(QPlainTextEdit):
    """Multi-line prompt editor: Enter sends, Shift+Enter inserts newline, Ctrl+V pastes images."""

    submit_requested = Signal()
    image_pasted = Signal(bytes)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        ):
            self.submit_requested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_V and (
            event.modifiers()
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        ):
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                mime = clipboard.mimeData()
                if mime is not None and mime.hasImage():
                    img = clipboard.image()
                    if not img.isNull():
                        ba = QByteArray()
                        buf = QBuffer(ba)
                        buf.open(QIODevice.OpenModeFlag.WriteOnly)
                        if img.save(buf, "PNG"):
                            buf.close()
                            self.image_pasted.emit(bytes(ba.data()))
                            event.accept()
                            return
                        buf.close()
        super().keyPressEvent(event)


class _ElidedChipButton(QPushButton):
    """PushButton that elides overflow text to fit narrow chat dock width without expanding."""

    def __init__(self, full_text: str, parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._full_text = full_text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self.setToolTip(full_text)
        self._apply_elide()

    def set_full_text(self, full_text: str) -> None:
        self._full_text = full_text
        self.setToolTip(full_text)
        self._apply_elide()

    def _apply_elide(self) -> None:
        avail = max(32, self.width() - 16)
        super().setText(
            self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elide()


class _FitWidthScrollArea(QScrollArea):
    """QScrollArea that strictly locks its inner feed widget width to the viewport."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _sync_widget_width(self) -> None:
        w = self.widget()
        if w is not None:
            vw = max(120, self.viewport().width())
            w.setFixedWidth(vw)

    def setWidget(self, widget: QWidget) -> None:
        super().setWidget(widget)
        self._sync_widget_width()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_widget_width()


class _AutoHeightBrowser(QTextBrowser):
    """QTextBrowser that expands cleanly to fit its rendered Markdown document."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        opt = self.document().defaultTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultTextOption(opt)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)

    def _fit_height(self) -> None:
        doc_h = int(self.document().size().height()) + 8
        self.setFixedHeight(max(24, doc_h))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.document().setTextWidth(max(60, self.viewport().width()))
        self._fit_height()


class _MessageBubble(QFrame):
    """Rendered chat message card with lazy collapsible Thinking and Tool Activity sections."""

    link_clicked = Signal(QUrl)
    attachment_clicked = Signal(object)

    def __init__(
        self,
        role: str,
        text: str,
        *,
        thinking: str = "",
        attachments: tuple[UiAttachment, ...] = (),
        tool_activities: tuple[ToolActivityRecord, ...] = (),
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.role = role
        self._text = text
        self._thinking = thinking
        self._activities = list(tool_activities)
        self._theme = theme
        self.setObjectName(f"AgentMsg_{role}")

        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.setMinimumWidth(40)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        role_lbl = QLabel(
            "You" if role == "user" else ("System" if role == "system" else "Agent"),
            self,
        )
        role_color = theme.cyan if role == "user" else (theme.amber if role == "system" else theme.green)
        role_lbl.setStyleSheet(f"font-size: 10px; font-weight: 700; color: {role_color};")
        root.addWidget(role_lbl)

        if attachments:
            att_col = QVBoxLayout()
            att_col.setContentsMargins(0, 0, 0, 0)
            att_col.setSpacing(3)
            for att in attachments:
                label = f"{att.label} ({att.comment})" if att.comment else att.label
                btn = _ElidedChipButton(label, self)
                btn.setObjectName("AgentMiniBtn")
                btn.setStyleSheet("text-align: left;")
                btn.clicked.connect(lambda _c=False, a=att: self.attachment_clicked.emit(a))
                att_col.addWidget(btn)
            root.addLayout(att_col)

        # Collapsible Thinking section (lazy populated on expand)
        self._thinking_btn = QToolButton(self)
        self._thinking_btn.setObjectName("AgentMiniBtn")
        self._thinking_btn.setCheckable(True)
        self._thinking_btn.setText("Thinking")
        self._thinking_btn.toggled.connect(self._toggle_thinking)
        self._thinking_view = QLabel("", self)
        self._thinking_view.setWordWrap(True)
        self._thinking_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._thinking_view.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.muted}; padding: 4px;"
        )
        self._thinking_view.hide()
        root.addWidget(self._thinking_btn)
        root.addWidget(self._thinking_view)
        self._thinking_btn.setVisible(bool(thinking))

        # Collapsible Tool Activity section
        self._tools_btn = QToolButton(self)
        self._tools_btn.setObjectName("AgentMiniBtn")
        self._tools_btn.setCheckable(True)
        self._tools_btn.toggled.connect(self._toggle_tools)
        self._tools_view = QLabel("", self)
        self._tools_view.setWordWrap(True)
        self._tools_view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._tools_view.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.soft}; padding: 4px;"
        )
        self._tools_view.hide()
        root.addWidget(self._tools_btn)
        root.addWidget(self._tools_view)
        self._refresh_tools_btn()

        self.browser = _AutoHeightBrowser(self)
        self.browser.anchorClicked.connect(self.link_clicked.emit)
        self.browser.setStyleSheet("background: transparent;")
        root.addWidget(self.browser)

        self.set_theme(theme)
        self.set_text(text)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        bg = theme.raised if self.role == "user" else theme.cell
        self.setStyleSheet(
            f"QFrame#{self.objectName()} {{ background: {bg}; "
            f"border: 1px solid {theme.line}; border-radius: 5px; }}"
        )
        self.browser.setHtml(render_markdown_html(self._text, theme))

    def set_text(self, text: str) -> None:
        self._text = text
        self.browser.setHtml(render_markdown_html(text, self._theme))

    def append_text(self, delta: str) -> None:
        self._text += delta
        self.browser.setHtml(render_markdown_html(self._text, self._theme))

    def append_thinking(self, delta: str) -> None:
        self._thinking += delta
        self._thinking_btn.setVisible(True)
        if self._thinking_btn.isChecked():
            self._thinking_view.setText(self._thinking)

    def add_tool_activity(self, rec: ToolActivityRecord) -> None:
        self._activities.append(rec)
        self._refresh_tools_btn()
        if self._tools_btn.isChecked():
            self._render_tools_text()

    def _refresh_tools_btn(self) -> None:
        if not self._activities:
            self._tools_btn.hide()
            return
        self._tools_btn.show()
        self._tools_btn.setText(f"Tools ({len(self._activities)})")

    def _toggle_thinking(self, checked: bool) -> None:
        if checked:
            self._thinking_view.setText(self._thinking)
            self._thinking_view.show()
        else:
            self._thinking_view.hide()

    def _render_tools_text(self) -> None:
        lines = [
            f"- [{a.status}] {a.tool} ({a.duration_ms} ms)"
            + (f": {a.error}" if a.error else "")
            for a in self._activities
        ]
        self._tools_view.setText("\n".join(lines))

    def _toggle_tools(self, checked: bool) -> None:
        if checked:
            self._render_tools_text()
            self._tools_view.show()
        else:
            self._tools_view.hide()


class AgentChatDock(QFrame):
    """Left-side AI Chat workbench dock with UiAttachment chips, Markdown, and inline cards."""

    close_requested = Signal()
    settings_requested = Signal()
    external_mcp_requested = Signal()
    pick_element_requested = Signal()
    status_changed = Signal(str)
    _agent_event_signal = Signal(object)

    def __init__(
        self,
        window: DashboardMainWindow,
        agent: ChatAgent,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AgentChatDock")
        self.setAcceptDrops(True)
        self.window = window
        self.agent = agent
        self._theme: ThemeTokens = window.theme
        self._draft_attachments: list[UiAttachment] = []
        self._streaming_bubble: _MessageBubble | None = None
        self._active_question_card: QuestionCard | None = None
        self._active_can_tx_card: CanTxConfirmCard | None = None

        self._agent_event_signal.connect(
            self._handle_agent_event,
            Qt.ConnectionType.QueuedConnection,
        )
        self._unsubscribe = self.agent.subscribe(self._on_agent_event_from_thread)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- Header (session bar: uniform 22px controls, aligned) ---
        head_bar = QWidget(self)
        head_bar.setObjectName("WidgetHead")
        head_bar.setFixedHeight(32)
        head = QHBoxLayout(head_bar)
        head.setContentsMargins(8, 0, 6, 0)
        head.setSpacing(4)

        title_lbl = QLabel("AI", head_bar)
        title_lbl.setStyleSheet("font-weight: 700; font-size: 11px;")
        head.addWidget(title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.session_combo = QComboBox(head_bar)
        self.session_combo.setObjectName("AgentSessionCombo")
        self.session_combo.setMinimumWidth(80)
        self.session_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.session_combo.currentIndexChanged.connect(self._on_session_selected)
        head.addWidget(self.session_combo, 1, Qt.AlignmentFlag.AlignVCenter)

        self.new_session_btn = QToolButton(head_bar)
        self.new_session_btn.setObjectName("AgentHeadBtn")
        self.new_session_btn.setIconSize(QSize(12, 12))
        self.new_session_btn.setToolTip("New Chat Session")
        self.new_session_btn.clicked.connect(self._create_new_session)
        head.addWidget(self.new_session_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.session_menu_btn = QToolButton(head_bar)
        self.session_menu_btn.setObjectName("AgentHeadBtn")
        self.session_menu_btn.setIconSize(QSize(12, 12))
        self.session_menu_btn.setToolTip("Session Export / Import / Delete")
        self.session_menu_btn.clicked.connect(self._open_session_menu)
        head.addWidget(self.session_menu_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.close_btn = QToolButton(head_bar)
        self.close_btn.setObjectName("DockCloseBtn")
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.setIconSize(QSize(11, 11))
        self.close_btn.setToolTip("Hide AI Chat (Alt+I)")
        self.close_btn.clicked.connect(self.close_requested.emit)
        head.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(head_bar)

        # --- Sub-header: CLI engine selector + external MCP status (uniform 22px controls) ---
        sub_bar = QWidget(self)
        sub_bar.setObjectName("AgentSubBar")
        sub_bar.setFixedHeight(30)
        sub_row = QHBoxLayout(sub_bar)
        sub_row.setContentsMargins(8, 0, 6, 0)
        sub_row.setSpacing(6)

        self.engine_badge_btn = QPushButton("Select CLI Engine...", sub_bar)
        self.engine_badge_btn.setObjectName("AgentSubBtn")
        self.engine_badge_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.engine_badge_btn.setToolTip("Configure CLI Engine, Model & Policies")
        self.engine_badge_btn.clicked.connect(self.settings_requested.emit)
        sub_row.addWidget(self.engine_badge_btn, 1, Qt.AlignmentFlag.AlignVCenter)

        self.mcp_btn = QPushButton("MCP", sub_bar)
        self.mcp_btn.setObjectName("AgentSubBtn")
        self.mcp_btn.setIconSize(QSize(11, 11))
        self.mcp_btn.setToolTip("External Agent (MCP) Connection")
        self.mcp_btn.clicked.connect(self.external_mcp_requested.emit)
        sub_row.addWidget(self.mcp_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(sub_bar)

        # --- Onboarding banner (shown when no CLI engine is selected yet) ---
        self.onboarding_card = QFrame(self)
        self.onboarding_card.setObjectName("AgentOnboardingCard")
        ob_layout = QVBoxLayout(self.onboarding_card)
        ob_layout.setContentsMargins(10, 8, 10, 8)
        ob_layout.setSpacing(6)
        ob_lbl = QLabel(
            "Select a local CLI engine (Codex, Claude Code, Antigravity, Cursor, OpenCode, or Kimi) "
            "to enable the embedded dashboard assistant.",
            self.onboarding_card,
        )
        ob_lbl.setWordWrap(True)
        ob_layout.addWidget(ob_lbl)
        ob_btn = QPushButton("Configure CLI Engine...", self.onboarding_card)
        ob_btn.clicked.connect(self.settings_requested.emit)
        ob_layout.addWidget(ob_btn)
        root.addWidget(self.onboarding_card)

        # --- Agreements strip ---
        self.agreements_label = QLabel("", self)
        self.agreements_label.setWordWrap(True)
        self.agreements_label.setContentsMargins(8, 3, 8, 3)
        self.agreements_label.hide()
        root.addWidget(self.agreements_label)

        # --- Scrollable message feed (width locked to viewport so content never overflows) ---
        self.scroll = _FitWidthScrollArea(self)
        self._feed_host = QWidget(self.scroll)
        self._feed_layout = QVBoxLayout(self._feed_host)
        self._feed_layout.setContentsMargins(8, 8, 8, 8)
        self._feed_layout.setSpacing(8)
        self._feed_layout.addStretch(1)
        self.scroll.setWidget(self._feed_host)
        root.addWidget(self.scroll, 1)

        # --- Inline interactive card host (QuestionCard / CanTxConfirmCard) ---
        self._inline_card_host = QWidget(self)
        self._inline_card_layout = QVBoxLayout(self._inline_card_host)
        self._inline_card_layout.setContentsMargins(8, 2, 8, 4)
        self._inline_card_layout.setSpacing(6)
        self._inline_card_host.hide()
        root.addWidget(self._inline_card_host)

        # --- Live activity banner (visible during running / compacting) ---
        self.activity_banner = QLabel("", self)
        self.activity_banner.setContentsMargins(8, 3, 8, 3)
        self.activity_banner.hide()
        root.addWidget(self.activity_banner)

        # --- Context occupancy + queue bar ---
        ctx_bar = QFrame(self)
        ctx_row = QHBoxLayout(ctx_bar)
        ctx_row.setContentsMargins(8, 3, 8, 3)
        ctx_row.setSpacing(6)
        self.context_label = QLabel("Context: --", ctx_bar)
        self.context_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 10px;")
        ctx_row.addWidget(self.context_label, 1)
        self.compact_btn = QPushButton("Compact", ctx_bar)
        self.compact_btn.setObjectName("AgentMiniBtn")
        self.compact_btn.setIconSize(QSize(11, 11))
        self.compact_btn.setToolTip("Compact conversation context (/compact)")
        self.compact_btn.clicked.connect(self._on_compact_clicked)
        ctx_row.addWidget(self.compact_btn)
        root.addWidget(ctx_bar)

        self.queue_bar = QFrame(self)
        q_row = QHBoxLayout(self.queue_bar)
        q_row.setContentsMargins(8, 2, 8, 2)
        q_row.setSpacing(6)
        self.queue_label = QLabel("", self.queue_bar)
        q_row.addWidget(self.queue_label, 1)
        self.resume_queue_btn = QPushButton("Resume", self.queue_bar)
        self.resume_queue_btn.setObjectName("AgentMiniBtn")
        self.resume_queue_btn.clicked.connect(lambda: self.agent.resume_queue())
        q_row.addWidget(self.resume_queue_btn)
        self.clear_queue_btn = QPushButton("Clear", self.queue_bar)
        self.clear_queue_btn.setObjectName("AgentMiniBtn")
        self.clear_queue_btn.clicked.connect(lambda: self.agent.clear_queue())
        q_row.addWidget(self.clear_queue_btn)
        self.queue_bar.hide()
        root.addWidget(self.queue_bar)

        # --- Draft UiAttachment chips tray ---
        self._chips_frame = QFrame(self)
        self._chips_layout = QVBoxLayout(self._chips_frame)
        self._chips_layout.setContentsMargins(8, 2, 8, 2)
        self._chips_layout.setSpacing(3)
        self._chips_frame.hide()
        root.addWidget(self._chips_frame)

        # --- Quick-attach toolbar (compact 20px buttons with SVG icons) ---
        quick_bar = QWidget(self)
        quick_row = QHBoxLayout(quick_bar)
        quick_row.setContentsMargins(8, 3, 8, 3)
        quick_row.setSpacing(4)

        self.pick_btn = QPushButton("Pick", quick_bar)
        self.pick_btn.setObjectName("AgentMiniBtn")
        self.pick_btn.setIconSize(QSize(11, 11))
        self.pick_btn.setToolTip("Pick any dashboard UI element (Alt+Shift+P)")
        self.pick_btn.clicked.connect(self.pick_element_requested.emit)
        quick_row.addWidget(self.pick_btn)

        self.add_replay_btn = QPushButton("Replay", quick_bar)
        self.add_replay_btn.setObjectName("AgentMiniBtn")
        self.add_replay_btn.setIconSize(QSize(11, 11))
        self.add_replay_btn.setToolTip("Attach current replay cursor / IN..OUT loop")
        self.add_replay_btn.clicked.connect(self.attach_current_replay)
        quick_row.addWidget(self.add_replay_btn)

        self.add_rom_btn = QPushButton("ROM", quick_bar)
        self.add_rom_btn.setObjectName("AgentMiniBtn")
        self.add_rom_btn.setIconSize(QSize(11, 11))
        self.add_rom_btn.setToolTip("Attach active ROM table / selected cells")
        self.add_rom_btn.clicked.connect(self.attach_current_rom)
        quick_row.addWidget(self.add_rom_btn)

        self.add_shot_btn = QPushButton("Shot", quick_bar)
        self.add_shot_btn.setObjectName("AgentMiniBtn")
        self.add_shot_btn.setIconSize(QSize(11, 11))
        self.add_shot_btn.setToolTip("Capture current dashboard canvas screenshot and attach")
        self.add_shot_btn.clicked.connect(self.attach_canvas_screenshot)
        quick_row.addWidget(self.add_shot_btn)

        self.add_file_btn = QPushButton("File", quick_bar)
        self.add_file_btn.setObjectName("AgentMiniBtn")
        self.add_file_btn.setIconSize(QSize(11, 11))
        self.add_file_btn.setToolTip("Attach local file or image")
        self.add_file_btn.clicked.connect(self.prompt_attach_file)
        quick_row.addWidget(self.add_file_btn)
        quick_row.addStretch(1)
        root.addWidget(quick_bar)

        # --- Composer ---
        comp = QWidget(self)
        comp_row = QHBoxLayout(comp)
        comp_row.setContentsMargins(8, 2, 8, 8)
        comp_row.setSpacing(6)

        self.prompt_edit = _PromptInput(comp)
        self.prompt_edit.setPlaceholderText("Ask about telemetry, CAN frames, or ROM... (/compact, /debug, /selfcheck)")
        self.prompt_edit.setFixedHeight(64)
        self.prompt_edit.submit_requested.connect(self.submit_prompt)
        self.prompt_edit.image_pasted.connect(self.attach_pasted_png)
        comp_row.addWidget(self.prompt_edit, 1)

        self.send_btn = QPushButton("Send", comp)
        self.send_btn.setFixedSize(62, 64)
        self.send_btn.clicked.connect(self._on_send_or_stop)
        comp_row.addWidget(self.send_btn)
        root.addWidget(comp)

        self.refresh_sessions_combo()
        self.reload_active_session_view()
        self.refresh_engine_badge()
        self.set_theme(self._theme)

    # --- Theme & Chrome ---

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"#AgentChatDock {{ background: {theme.surface}; border-right: 1px solid {theme.line}; }}"
            f"#AgentSubBar {{ background: {theme.panel_head}; border-bottom: 1px solid {theme.line}; }}"
        )
        self.onboarding_card.setStyleSheet(
            f"#AgentOnboardingCard {{ background: {theme.raised}; border: 1px solid {theme.amber}; "
            f"border-radius: 4px; margin: 6px; }}"
        )
        self.activity_banner.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.cyan}; "
            f"background: {theme.raised}; border-top: 1px solid {theme.thin};"
        )
        self.new_session_btn.setIcon(render_icon("plus", theme.soft, 12))
        self.session_menu_btn.setIcon(render_icon("ellipsis", theme.soft, 12))
        self.close_btn.setIcon(render_icon("close", theme.muted, 11))
        self.mcp_btn.setIcon(render_icon("plug", theme.cyan, 11))
        self.compact_btn.setIcon(render_icon("compact", theme.soft, 11))
        self.pick_btn.setIcon(render_icon("crosshair", theme.soft, 11))
        self.add_replay_btn.setIcon(render_icon("replay", theme.soft, 11))
        self.add_rom_btn.setIcon(render_icon("chip", theme.soft, 11))
        self.add_shot_btn.setIcon(render_icon("camera", theme.soft, 11))
        self.add_file_btn.setIcon(render_icon("paperclip", theme.soft, 11))
        for idx in range(self._feed_layout.count()):
            w = self._feed_layout.itemAt(idx).widget()
            if isinstance(w, _MessageBubble):
                w.set_theme(theme)

    def refresh_engine_badge(self) -> None:
        cfg = self.window.controller.settings.agent
        has_engine = bool(cfg.engine)
        self.onboarding_card.setVisible(not has_engine)
        if has_engine:
            model_short = cfg.model.split("/")[-1] if cfg.model else "default"
            label = f"{cfg.engine} · {model_short}"
            self.engine_badge_btn.setText(label if len(label) <= 34 else label[:31] + "...")
        else:
            self.engine_badge_btn.setText("Select CLI Engine...")

    # --- Sessions ---

    def refresh_sessions_combo(self) -> None:
        sessions = self.agent.list_sessions()
        active_id = self.agent.active_session_id
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        sel_idx = 0
        for idx, meta in enumerate(sessions):
            self.session_combo.addItem(meta.title, meta.id)
            if meta.id == active_id:
                sel_idx = idx
        self.session_combo.setCurrentIndex(sel_idx)
        self.session_combo.blockSignals(False)

    def _on_session_selected(self, index: int) -> None:
        sid = self.session_combo.itemData(index)
        if isinstance(sid, str) and sid and sid != self.agent.active_session_id:
            self.agent.select_session(sid)
            self.reload_active_session_view()

    def _create_new_session(self) -> None:
        self.agent.create_session()
        self.refresh_sessions_combo()
        self.reload_active_session_view()

    def _open_session_menu(self) -> None:
        menu = QMenu(self)
        menu.addAction("Export Session (.tar.gz)...", self._export_session)
        menu.addAction("Import Session (.tar.gz)...", self._import_session)
        menu.addSeparator()
        menu.addAction("Delete Current Session", self._delete_session)
        menu.exec(self.session_menu_btn.mapToGlobal(self.session_menu_btn.rect().bottomLeft()))

    def _export_session(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Export Chat Session", f"{self.agent.active_session_id}.tar.gz", "Archives (*.tar.gz)"
        )
        if chosen:
            out = self.agent.store.export_session_archive(self.agent.active_session_id, Path(chosen))
            self.window.toasts.push(f"Exported chat session · {out.name}")

    def _import_session(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Import Chat Session", "", "Archives (*.tar.gz)"
        )
        if chosen:
            try:
                meta = self.agent.store.import_session_archive(Path(chosen))
                self.agent.select_session(meta.id)
                self.refresh_sessions_combo()
                self.reload_active_session_view()
                self.window.toasts.push(f"Imported chat session · {meta.title}")
            except Exception as error:
                self.window.toasts.push(f"Import failed: {error}")

    def _delete_session(self) -> None:
        self.agent.delete_session(self.agent.active_session_id)
        self.refresh_sessions_combo()
        self.reload_active_session_view()

    # --- Attachments (UiAttachment chips) ---

    @property
    def draft_attachments(self) -> tuple[UiAttachment, ...]:
        return tuple(self._draft_attachments)

    def add_attachment(self, attachment: UiAttachment) -> bool:
        """Attach a UiAttachment chip with deduplication by ``dedupe_key``."""
        for existing in self._draft_attachments:
            if existing.dedupe_key and existing.dedupe_key == attachment.dedupe_key:
                return False
        self._draft_attachments.append(attachment)
        self._rebuild_chips_ui()
        return True

    def set_attachment_comment(self, attachment_id: str, comment: str) -> bool:
        for idx, att in enumerate(self._draft_attachments):
            if att.id == attachment_id:
                self._draft_attachments[idx] = replace(att, comment=comment.strip())
                self._rebuild_chips_ui()
                return True
        return False

    def remove_attachment(self, attachment_id: str) -> bool:
        before = len(self._draft_attachments)
        self._draft_attachments = [a for a in self._draft_attachments if a.id != attachment_id]
        if len(self._draft_attachments) != before:
            self._rebuild_chips_ui()
            return True
        return False

    def clear_attachments(self) -> None:
        self._draft_attachments.clear()
        self._rebuild_chips_ui()

    def _rebuild_chips_ui(self) -> None:
        while self._chips_layout.count():
            item = self._chips_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        if not self._draft_attachments:
            self._chips_frame.hide()
            return
        self._chips_frame.show()
        for att in self._draft_attachments:
            row_frame = QFrame(self._chips_frame)
            row_frame.setStyleSheet(
                f"background: {self._theme.raised}; border: 1px solid {self._theme.line}; border-radius: 3px;"
            )
            row = QHBoxLayout(row_frame)
            row.setContentsMargins(6, 2, 4, 2)
            row.setSpacing(4)

            text = f"{att.label}  -  {att.comment}" if att.comment else att.label
            lbl_btn = _ElidedChipButton(text, row_frame)
            lbl_btn.setFlat(True)
            lbl_btn.setStyleSheet("text-align: left; font-size: 11px; border: none; padding: 0 2px;")
            lbl_btn.setToolTip(f"{text}\n(Click to focus this element in the dashboard)")
            lbl_btn.clicked.connect(lambda _c=False, a=att: self.focus_attachment_in_ui(a))
            row.addWidget(lbl_btn, 1)

            note_btn = QToolButton(row_frame)
            note_btn.setObjectName("AgentMiniBtn")
            note_btn.setText("Note*" if att.comment else "Note")
            note_btn.setToolTip("Add or edit optional short comment for this attachment")
            note_btn.clicked.connect(lambda _c=False, a=att: self._edit_chip_comment(a))
            row.addWidget(note_btn)

            rm_btn = QToolButton(row_frame)
            rm_btn.setObjectName("DockCloseBtn")
            rm_btn.setFixedSize(20, 20)
            rm_btn.setIcon(render_icon("close", self._theme.muted, 10))
            rm_btn.setToolTip("Remove attachment")
            rm_btn.clicked.connect(lambda _c=False, aid=att.id: self.remove_attachment(aid))
            row.addWidget(rm_btn)

            self._chips_layout.addWidget(row_frame)

    def _edit_chip_comment(self, att: UiAttachment) -> None:
        text, ok = QInputDialog.getText(
            self,
            "Attachment Comment",
            f"Optional note for {att.label}:",
            text=att.comment,
        )
        if ok:
            self.set_attachment_comment(att.id, text)

    def focus_attachment_in_ui(self, att: UiAttachment) -> None:
        """Jump back from a chip to its source element in the dashboard UI."""
        payload = att.payload or {}
        if att.kind in {"rom_table", "rom_cells"} and payload.get("table_id"):
            cells = [
                (int(c[0]), int(c[1]))
                for c in (payload.get("cells") or ())
                if isinstance(c, (list, tuple)) and len(c) == 2
            ]
            self.agent.bridge.open_rom_table_widget(str(payload["table_id"]), select_cells=cells)
        elif att.kind == "widget" and payload.get("widget_id"):
            self.agent.bridge.focus_widget(str(payload["widget_id"]))
        elif att.kind == "replay_range" and payload.get("position_s") is not None:
            if self.window.controller.player is not None:
                self.window.controller.replay_seek(float(payload["position_s"]), keep_recording=True)
        elif att.kind == "channel" and payload.get("channel_key"):
            self.window.dock_host.set_dock_visible("channels", True)

    def attach_current_replay(self) -> bool:
        att = build_replay_attachment(self.window)
        if att is None:
            self.window.toasts.push("No replay is currently loaded")
            return False
        return self.add_attachment(att)

    def attach_current_rom(self) -> bool:
        focus = self.agent.bridge.ui_focus()
        tid = focus.active_rom_table_id
        if not tid:
            self.window.toasts.push("No active ROM table is focused")
            return False
        att = build_rom_attachment(
            self.window,
            tid,
            cells=list(focus.selected_rom_cells) if focus.selected_rom_cells else None,
        )
        if att is None:
            return False
        return self.add_attachment(att)

    def attach_canvas_screenshot(self) -> bool:
        try:
            png_bytes, w, h = self.agent.bridge.capture_image("canvas", max_edge=1600)
        except Exception as error:
            self.window.toasts.push(f"Screenshot failed: {error}")
            return False
        return self.attach_pasted_png(png_bytes, label=f"Screenshot ({w}x{h})")

    def attach_pasted_png(self, png_bytes: bytes, *, label: str = "Pasted Screenshot") -> bool:
        aid, _path, mime, size = self.agent.store.store_asset_bytes(
            self.agent.active_session_id, png_bytes, filename="screenshot.png", mime_type="image/png"
        )
        att = UiAttachment(
            id=new_agent_id("att"),
            kind="screenshot",
            label=label,
            dedupe_key=f"asset:{aid}",
            asset_id=aid,
            mime_type=mime,
            size_bytes=size,
        )
        return self.add_attachment(att)

    def prompt_attach_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(self, "Attach File to AI Chat", "")
        if chosen:
            self.attach_local_file(Path(chosen))

    def attach_local_file(self, path: Path) -> bool:
        if not path.is_file():
            return False
        aid, _dst, mime, size = self.agent.store.store_asset_file(
            self.agent.active_session_id, path
        )
        kind = "screenshot" if mime.startswith("image/") else "file"
        att = UiAttachment(
            id=new_agent_id("att"),
            kind=kind,  # type: ignore[arg-type]
            label=path.name,
            dedupe_key=f"file:{path.resolve()}",
            payload={"path": str(path)},
            asset_id=aid,
            mime_type=mime,
            size_bytes=size,
        )
        return self.add_attachment(att)

    # --- Drag and Drop ---

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        md = event.mimeData()
        if (
            md.hasFormat(CHANNEL_MIME_TYPE)
            or md.hasFormat(ROM_TABLE_MIME_TYPE)
            or md.hasUrls()
        ):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        md = event.mimeData()
        if md.hasFormat(CHANNEL_MIME_TYPE):
            key = bytes(md.data(CHANNEL_MIME_TYPE)).decode("utf-8", "ignore").strip()
            if key:
                self.add_attachment(build_channel_attachment(self.window, key))
                event.acceptProposedAction()
                return
        if md.hasFormat(ROM_TABLE_MIME_TYPE):
            tid = bytes(md.data(ROM_TABLE_MIME_TYPE)).decode("utf-8", "ignore").strip()
            if tid:
                att = build_rom_attachment(self.window, tid)
                if att is not None:
                    self.add_attachment(att)
                event.acceptProposedAction()
                return
        if md.hasUrls():
            attached = False
            for url in md.urls():
                if url.isLocalFile():
                    if self.attach_local_file(Path(url.toLocalFile())):
                        attached = True
            if attached:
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
        self.compact_btn.setEnabled(False)
        self.compact_btn.setText("Compacting...")
        self.compact_btn.setProperty("busy", "true")
        self.compact_btn.style().unpolish(self.compact_btn)
        self.compact_btn.style().polish(self.compact_btn)
        self.activity_banner.setText("Compacting conversation context...")
        self.activity_banner.show()
        res = self.agent.send_message("/compact")
        if not res.get("accepted"):
            self._reset_compact_btn()
            self.activity_banner.hide()
            reason = str(res.get("error") or "Cannot compact session right now.")
            self.window.toasts.push(reason)

    def _reset_compact_btn(self) -> None:
        self.compact_btn.setEnabled(True)
        self.compact_btn.setText("Compact")
        self.compact_btn.setProperty("busy", "false")
        self.compact_btn.style().unpolish(self.compact_btn)
        self.compact_btn.style().polish(self.compact_btn)

    def submit_prompt(self) -> None:
        text = self.prompt_edit.toPlainText().strip()
        if not text and not self._draft_attachments:
            return
        atts = tuple(self._draft_attachments)
        res = self.agent.send_message(text, attachments=atts)
        if not res.get("preserve_draft"):
            self.prompt_edit.clear()
            self.clear_attachments()
        elif res.get("accepted"):
            self.prompt_edit.clear()

    def handle_deeplink(self, url: QUrl) -> None:
        scheme = url.scheme().lower()
        target = (url.host() + url.path()).strip("/")
        if scheme == "rom" and target:
            try:
                self.agent.bridge.open_rom_table_widget(target)
            except Exception as error:
                self.window.toasts.push(f"Cannot open ROM table {target}: {error}")
        elif scheme == "replay" and target:
            try:
                sec = float(target)
                if self.window.controller.player is not None:
                    self.window.controller.replay_seek(sec, keep_recording=True)
                    self.window.toasts.push(f"Seeked replay to {sec:.2f}s")
            except ValueError:
                pass

    # --- Feed & Inline Cards ---

    def reload_active_session_view(self) -> None:
        self._streaming_bubble = None
        while self._feed_layout.count() > 1:
            item = self._feed_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        meta = self.agent.active_metadata()
        for msg in self.agent.active_messages():
            self._append_message_bubble(msg)
        self._update_context_bar(meta.context_usage)
        self._update_agreements_bar([a.to_dict() for a in meta.agreements])
        self._scroll_to_bottom()

    def _append_message_bubble(self, msg: ChatMessage) -> _MessageBubble:
        bubble = _MessageBubble(
            msg.role,
            msg.text,
            thinking=msg.thinking,
            attachments=msg.attachments,
            tool_activities=msg.tool_activities,
            theme=self._theme,
            parent=self._feed_host,
        )
        bubble.link_clicked.connect(self.handle_deeplink)
        bubble.attachment_clicked.connect(self.focus_attachment_in_ui)
        self._feed_layout.insertWidget(self._feed_layout.count() - 1, bubble)
        return bubble

    def _ensure_streaming_bubble(self) -> _MessageBubble:
        if self._streaming_bubble is None:
            self._streaming_bubble = _MessageBubble(
                "assistant",
                "",
                theme=self._theme,
                parent=self._feed_host,
            )
            self._streaming_bubble.link_clicked.connect(self.handle_deeplink)
            self._feed_layout.insertWidget(self._feed_layout.count() - 1, self._streaming_bubble)
        return self._streaming_bubble

    def _scroll_to_bottom(self) -> None:
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def show_inline_can_tx_confirm(
        self,
        request: CanTxConfirmationRequest,
        on_decided: Callable[[CanTxApprovalDecision], None],
    ) -> CanTxConfirmCard:
        self.clear_inline_can_tx_card()
        card = CanTxConfirmCard(request, theme=self._theme, parent=self._inline_card_host)

        def _done(decision: CanTxApprovalDecision) -> None:
            self.clear_inline_can_tx_card()
            on_decided(decision)

        card.decided.connect(_done)
        self._active_can_tx_card = card
        self._inline_card_layout.addWidget(card)
        self._inline_card_host.show()
        self._scroll_to_bottom()
        return card

    def clear_inline_can_tx_card(self) -> None:
        if self._active_can_tx_card is not None:
            self._active_can_tx_card.hide()
            self._active_can_tx_card.setParent(None)
            self._active_can_tx_card.deleteLater()
            self._active_can_tx_card = None
        if self._active_question_card is None:
            self._inline_card_host.hide()

    def _show_question_card(self, payload: dict[str, Any]) -> None:
        self._clear_question_card()
        qs = []
        for q in payload.get("questions") or ():
            opts = tuple(
                ChatQuestionOption(label=str(o.get("label", "")), description=str(o.get("description", "")))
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
            request_id=str(payload.get("request_id", "")),
            title=str(payload.get("title", "")),
            questions=tuple(qs),
        )
        card = QuestionCard(req, theme=self._theme, parent=self._inline_card_host)
        card.answered.connect(
            lambda rid, ans: self.agent.submit_question_answer(rid, ans, cancelled=False)
        )
        card.cancelled.connect(
            lambda rid: self.agent.submit_question_answer(rid, {}, cancelled=True)
        )
        self._active_question_card = card
        self._inline_card_layout.addWidget(card)
        self._inline_card_host.show()

    def _clear_question_card(self) -> None:
        if self._active_question_card is not None:
            self._active_question_card.hide()
            self._active_question_card.setParent(None)
            self._active_question_card.deleteLater()
            self._active_question_card = None
        if self._active_can_tx_card is None:
            self._inline_card_host.hide()

    def _update_context_bar(self, usage: ContextUsage) -> None:
        if usage.window_tokens > 0:
            used_k = usage.used_tokens / 1000.0
            win_k = usage.window_tokens / 1000.0
            self.context_label.setText(
                f"Context: {used_k:.1f}k / {win_k:.0f}k ({usage.percent:.0f}%)"
            )
            if usage.near_limit:
                self.context_label.setStyleSheet(
                    f"font-family: {MONO_CSS}; font-size: 10px; font-weight: 700; color: {self._theme.amber};"
                )
                self.compact_btn.setProperty("warn", "true")
            else:
                self.context_label.setStyleSheet(
                    f"font-family: {MONO_CSS}; font-size: 10px; color: {self._theme.soft};"
                )
                self.compact_btn.setProperty("warn", "false")
            self.compact_btn.style().unpolish(self.compact_btn)
            self.compact_btn.style().polish(self.compact_btn)
        else:
            self.context_label.setText("Context: --")

    def _update_agreements_bar(self, agreements: list[dict[str, Any]]) -> None:
        active = [a for a in agreements if a.get("status", "active") == "active"]
        if not active:
            self.agreements_label.hide()
            return
        titles = " · ".join(str(a.get("title", "")) for a in active[:3])
        extra = f" (+{len(active) - 3})" if len(active) > 3 else ""
        self.agreements_label.setText(f"Agreements ({len(active)}): {titles}{extra}")
        self.agreements_label.setStyleSheet(
            f"font-size: 10px; color: {self._theme.cyan}; background: {self._theme.raised};"
        )
        self.agreements_label.show()

    # --- AgentEvent marshaling ---

    def _on_agent_event_from_thread(self, event: AgentEvent) -> None:
        self._agent_event_signal.emit(event)

    def _handle_agent_event(self, event: AgentEvent) -> None:
        kind = event.kind
        payload = event.payload
        if kind == "status":
            st = str(payload.get("status", "idle"))
            detail = str(payload.get("detail") or "")
            busy = st not in {"idle", "error"}
            self.send_btn.setText("Stop" if busy else "Send")
            if st == "compacting":
                self.compact_btn.setEnabled(False)
                self.compact_btn.setText("Compacting...")
                self.compact_btn.setProperty("busy", "true")
                self.compact_btn.style().unpolish(self.compact_btn)
                self.compact_btn.style().polish(self.compact_btn)
                self.activity_banner.setText(detail or "Compacting conversation context...")
                self.activity_banner.show()
            elif st == "running":
                self.compact_btn.setEnabled(False)
                self.activity_banner.setText(detail or "Agent is working...")
                self.activity_banner.show()
            elif st == "waiting_question":
                self.compact_btn.setEnabled(False)
                self.activity_banner.setText("Waiting for your answer...")
                self.activity_banner.show()
            else:
                self._reset_compact_btn()
                self.activity_banner.hide()
            self.status_changed.emit(st)
        elif kind == "text_delta":
            self._ensure_streaming_bubble().append_text(str(payload.get("delta", "")))
            self._scroll_to_bottom()
        elif kind == "thinking_delta":
            self._ensure_streaming_bubble().append_thinking(str(payload.get("delta", "")))
        elif kind == "tool_activity":
            rec = ToolActivityRecord.from_dict(payload)
            self._ensure_streaming_bubble().add_tool_activity(rec)
        elif kind == "message_added":
            msg = ChatMessage.from_dict(payload)
            if msg.role == "assistant" and self._streaming_bubble is not None:
                self._streaming_bubble.set_text(msg.text)
                self._streaming_bubble = None
            else:
                self._append_message_bubble(msg)
            self.refresh_sessions_combo()
            self._scroll_to_bottom()
        elif kind == "context_usage":
            self._update_context_bar(ContextUsage.from_dict(payload))
        elif kind == "question_asked":
            self._show_question_card(payload)
        elif kind == "question_resolved":
            self._clear_question_card()
        elif kind == "queue_changed":
            items = payload.get("items") or []
            paused = bool(payload.get("paused", False))
            if items:
                self.queue_label.setText(
                    f"Queued: {len(items)}" + (" (paused)" if paused else "")
                )
                self.resume_queue_btn.setVisible(paused)
                self.queue_bar.show()
            else:
                self.queue_bar.hide()
        elif kind == "agreements_changed":
            self._update_agreements_bar(list(payload.get("agreements") or ()))
        elif kind == "compacted":
            if isinstance(payload.get("context_usage"), dict):
                self._update_context_bar(ContextUsage.from_dict(payload["context_usage"]))
            ok = bool(payload.get("ok", True))
            detail = str(payload.get("detail") or ("Context compacted." if ok else "Compaction failed."))
            self.window.toasts.push(detail)
        elif kind == "error":
            self._streaming_bubble = None
            err_msg = ChatMessage(
                id=new_agent_id("err"),
                role="system",
                text=f"**Error:** {payload.get('error', 'Unknown agent error')}",
            )
            self._append_message_bubble(err_msg)
            self._scroll_to_bottom()

    def shutdown(self) -> None:
        self._unsubscribe()
        self._clear_question_card()
        self.clear_inline_can_tx_card()
