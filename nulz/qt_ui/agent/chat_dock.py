"""Left-side embedded AgentChatDock with rounded bubbles, collapsible work groups, and smart scroll."""

from __future__ import annotations

from dataclasses import replace
import html as _html
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import unquote

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QTimer, QUrl, Signal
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
from tools.can_dashboard.qt_ui.agent.agreements_dialog import AgreementsDialog
from tools.can_dashboard.qt_ui.agent.can_confirm_card import CanTxConfirmCard
from tools.can_dashboard.qt_ui.agent.element_picker import (
    build_channel_attachment,
    build_replay_attachment,
    build_rom_attachment,
)
from tools.can_dashboard.qt_ui.agent.markdown_view import (
    decode_deeplink_target,
    render_markdown_html,
    render_markdown_segments,
)
from tools.can_dashboard.qt_ui.agent.question_card import QuestionCard
from tools.can_dashboard.qt_ui.agent.tool_permission_card import ToolPermissionCard
from tools.can_dashboard.qt_ui.docks import CHANNEL_MIME_TYPE
from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.rom.tree_dock import ROM_TABLE_MIME_TYPE
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    ThemeTokens,
    current_ui_scale,
    scaled_px,
)

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow

NEAR_BOTTOM_PX = 48


def _format_duration_ms(ms: int) -> str:
    if ms <= 0:
        return ""
    if ms < 1000:
        return f"{ms} ms"
    return f"{ms / 1000.0:.1f}s"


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

    viewport_resized = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _sync_widget_width(self) -> None:
        w = self.widget()
        if w is not None:
            vw = max(120, self.viewport().width())
            if w.minimumWidth() != vw or w.maximumWidth() != vw:
                w.setFixedWidth(vw)

    def setWidget(self, widget: QWidget) -> None:
        super().setWidget(widget)
        self._sync_widget_width()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_widget_width()
        self.viewport_resized.emit()


class _AutoHeightBrowser(QTextBrowser):
    """Frameless QTextBrowser that fits its rendered document height cleanly with zero extra bottom gap."""

    def __init__(self, parent: QWidget | None = None, *, max_height: int | None = None) -> None:
        super().__init__(parent)
        self._max_height = max_height
        self._fitting = False
        self._last_width: int = -1
        self._overflow_pad: int = 0
        self._overflow_scheduled = False
        self.setObjectName("AgentMarkdownView")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if max_height is not None
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(36)
        self.document().setDocumentMargin(0.0)
        self.document().setIndentWidth(16.0)
        opt = self.document().defaultTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultTextOption(opt)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)

    def wheelEvent(self, event) -> None:
        if self._max_height is None:
            event.ignore()
            return
        super().wheelEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._fit_height)

    def setHtml(self, text: str) -> None:  # type: ignore[override]
        self._overflow_pad = 0
        super().setHtml(text)
        self._fit_height()
        QTimer.singleShot(0, self._fit_height)

    def _vertical_chrome(self) -> int:
        margins = self.contentsMargins()
        extra = self.frameWidth() * 2 + margins.top() + margins.bottom()
        if self.isVisible() and self.viewport().height() > 0 and self.height() >= self.viewport().height():
            delta = self.height() - self.viewport().height()
            if 0 <= delta <= 32:
                extra = max(extra, delta)
        return extra

    def _fit_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            vw = self.viewport().width()
            if vw > 20:
                if vw != self._last_width:
                    self._last_width = vw
                    self._overflow_pad = 0
                if abs(self.document().textWidth() - float(vw)) > 0.5:
                    self.document().setTextWidth(float(vw))
            extra = self._vertical_chrome()
            doc_h = math.ceil(self.document().size().height())
            base_target = max(14, doc_h + extra)
            if self._max_height is not None:
                target = min(base_target, self._max_height)
                if self.minimumHeight() != target or self.maximumHeight() != target:
                    self.setFixedHeight(target)
                    self.updateGeometry()
                return

            target = base_target + self._overflow_pad
            changed = False
            if self.minimumHeight() != target or self.maximumHeight() != target:
                self.setFixedHeight(target)
                changed = True
            vbar = self.verticalScrollBar()
            if vbar.value() != 0:
                vbar.setValue(0)
            if changed:
                self.updateGeometry()
            if self.isVisible() and not self._overflow_scheduled:
                self._overflow_scheduled = True
                QTimer.singleShot(0, self._absorb_residual_overflow)
        finally:
            self._fitting = False

    def _absorb_residual_overflow(self) -> None:
        self._overflow_scheduled = False
        if self._fitting or self._max_height is not None or not self.isVisible():
            return
        vw = self.viewport().width()
        if vw <= 20 or (self._last_width > 0 and vw != self._last_width):
            return
        extra = self._vertical_chrome()
        doc_h = math.ceil(self.document().size().height())
        base_target = max(14, doc_h + extra)
        expected_vp = base_target + self._overflow_pad - extra
        # Only inspect verticalScrollBar().maximum() once viewport actually applied the target height.
        if self.viewport().height() < expected_vp - 4:
            return
        vbar = self.verticalScrollBar()
        overflow = vbar.maximum()
        if 0 < overflow <= 28 and self._overflow_pad + overflow <= 32:
            self._fitting = True
            try:
                self._overflow_pad = min(32, self._overflow_pad + overflow)
                target = base_target + self._overflow_pad
                self.setFixedHeight(target)
                if vbar.value() != 0:
                    vbar.setValue(0)
                self.updateGeometry()
            finally:
                self._fitting = False
        elif vbar.value() != 0:
            vbar.setValue(0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        vw = max(40, self.viewport().width())
        if vw != self._last_width:
            self._last_width = vw
            self._overflow_pad = 0
            self.document().setTextWidth(float(vw))
            self._fit_height()


class _HorizontalTableBrowser(QTextBrowser):
    """Wide GFM table viewer with horizontal scrolling and no vertical scroll lock."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._fitting = False
        self._last_width: int = -1
        self.setObjectName("AgentMarkdownView")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setLineWrapMode(QTextBrowser.LineWrapMode.NoWrap)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self.document().setDocumentMargin(0.0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)

    def wheelEvent(self, event) -> None:
        hbar = self.horizontalScrollBar()
        if hbar.maximum() > 0:
            px = event.pixelDelta()
            ang = event.angleDelta()
            dx = px.x() if not px.isNull() else ang.x()
            dy = px.y() if not px.isNull() else ang.y()
            shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if shift and dy != 0:
                step = -dy if not px.isNull() else -int(dy / 2)
                hbar.setValue(max(0, min(hbar.maximum(), hbar.value() + step)))
                event.accept()
                return
            if abs(dx) > abs(dy) and dx != 0:
                super().wheelEvent(event)
                return
        event.ignore()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._fit_height)

    def setHtml(self, text: str) -> None:  # type: ignore[override]
        super().setHtml(text)
        self._fit_height()
        QTimer.singleShot(0, self._fit_height)

    def _fit_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            self.document().setTextWidth(-1.0)
            ideal_w = self.document().idealWidth()
            vw = max(40, self.viewport().width())
            needs_hbar = ideal_w > float(vw) + 1.0
            doc_h = math.ceil(self.document().size().height())
            margins = self.contentsMargins()
            extra = self.frameWidth() * 2 + margins.top() + margins.bottom()
            hbar_h = (max(12, self.horizontalScrollBar().sizeHint().height()) + 2) if needs_hbar else 0
            target = max(24, doc_h + extra + hbar_h + 2)
            if self.minimumHeight() != target or self.maximumHeight() != target:
                self.setFixedHeight(target)
                self.updateGeometry()
            vbar = self.verticalScrollBar()
            if vbar.value() != 0:
                vbar.setValue(0)
        finally:
            self._fitting = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        vw = max(40, self.viewport().width())
        if vw != self._last_width:
            self._last_width = vw
            self._fit_height()


class _ElidedToolButton(QToolButton):
    """QToolButton that elides its label cleanly on the right to fit narrow containers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(36)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._apply_elide()

    def _apply_elide(self) -> None:
        avail = max(40, self.width() - self.iconSize().width() - 22)
        super().setText(
            self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elide()


class _WorkStepItem(QWidget):
    """One collapsible thinking or tool-call step inside a _WorkGroupWidget."""

    def __init__(
        self,
        kind: str,
        *,
        thinking_text: str = "",
        activity: ToolActivityRecord | None = None,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.kind = kind
        self._thinking_text = thinking_text
        self._activity = activity
        self._theme = theme
        self._detail_widget: _AutoHeightBrowser | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        self.toggle_btn = _ElidedToolButton(self)
        self.toggle_btn.setObjectName("AgentStepToggleBtn")
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle_btn.setIconSize(QSize(10, 10))
        self.toggle_btn.toggled.connect(self._on_toggled)
        lay.addWidget(self.toggle_btn)

        self._detail_host = QWidget(self)
        self._detail_layout = QVBoxLayout(self._detail_host)
        self._detail_layout.setContentsMargins(14, 1, 2, 3)
        self._detail_layout.setSpacing(2)
        self._detail_host.hide()
        lay.addWidget(self._detail_host)

        self._refresh_header()

    def append_thinking(self, delta: str) -> None:
        self._thinking_text += delta
        self._refresh_header()
        if self._detail_widget is not None and self.toggle_btn.isChecked():
            self._render_detail()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._refresh_header()
        if self._detail_widget is not None:
            self._render_detail()

    def _summary_text(self) -> str:
        if self.kind == "thinking":
            first_line = next(
                (ln.strip() for ln in self._thinking_text.splitlines() if ln.strip()),
                "",
            )
            if first_line:
                return f"Thinking · {first_line}"
            return "Thinking"
        act = self._activity
        if act is None:
            return "Tool call"
        dur = _format_duration_ms(act.duration_ms)
        suffix = f" ({dur})" if dur else ""
        if act.status == "error":
            return f"{act.tool} · error{suffix}"
        if act.status == "running":
            return f"{act.tool}..."
        return f"{act.tool}{suffix}"

    def _refresh_header(self) -> None:
        t = self._theme
        icon_name = "chevronDown" if self.toggle_btn.isChecked() else "chevronRight"
        self.toggle_btn.setIcon(render_icon(icon_name, t.muted, 10))
        self.toggle_btn.set_full_text(self._summary_text())
        self.toggle_btn.setStyleSheet("")

    def _render_detail(self) -> None:
        if self._detail_widget is None:
            self._detail_widget = _AutoHeightBrowser(self._detail_host, max_height=220)
            self._detail_layout.addWidget(self._detail_widget)
        t = self._theme
        if self.kind == "thinking":
            escaped = _html.escape(self._thinking_text.strip())
            html_doc = (
                f'<div style="font-family:{MONO_CSS};font-size:10px;color:{t.muted};'
                f'white-space:pre-wrap;line-height:124%;">{escaped}</div>'
            )
            self._detail_widget.setHtml(html_doc)
            return
        act = self._activity
        if act is None:
            return
        sections: list[str] = []
        if act.error:
            sections.append(
                f'<div style="color:{t.red};font-family:{MONO_CSS};font-size:10px;'
                f'margin-bottom:3px;white-space:pre-wrap;">{_html.escape(act.error)}</div>'
            )
        if act.arguments_preview:
            sections.append(
                f'<div style="color:{t.muted};font-family:{MONO_CSS};font-size:10px;'
                f'margin-bottom:3px;white-space:pre-wrap;"><b>Args:</b> '
                f'{_html.escape(act.arguments_preview[:1200])}</div>'
            )
        if act.result_preview:
            sections.append(
                f'<div style="color:{t.soft};font-family:{MONO_CSS};font-size:10px;'
                f'white-space:pre-wrap;"><b>Result:</b> '
                f'{_html.escape(act.result_preview[:1600])}</div>'
            )
        if not sections:
            sections.append(
                f'<div style="color:{t.muted};font-family:{MONO_CSS};font-size:10px;">'
                f'{_html.escape(act.label or act.tool)}</div>'
            )
        self._detail_widget.setHtml("".join(sections))

    def _on_toggled(self, checked: bool) -> None:
        if checked:
            self._render_detail()
            self._detail_host.show()
        else:
            self._detail_host.hide()
        self._refresh_header()


class _WorkGroupWidget(QFrame):
    """Compact collapsible thinking & tool-use timeline block placed between message bubbles."""

    def __init__(
        self,
        *,
        working: bool = False,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AgentWorkGroup")
        self._theme = theme
        self._working = working
        self._steps: list[dict[str, Any]] = []
        self._step_widgets: list[_WorkStepItem] = []
        self._expanded = False

        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.setMinimumWidth(40)

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 1, 4, 1)
        root.setSpacing(2)

        self.header_btn = QToolButton(self)
        self.header_btn.setObjectName("AgentWorkToggleBtn")
        self.header_btn.setCheckable(True)
        self.header_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.header_btn.setIconSize(QSize(11, 11))
        self.header_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.header_btn.toggled.connect(self._on_toggled)
        root.addWidget(self.header_btn)

        self._body = QFrame(self)
        self._body.setObjectName("AgentWorkBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(10, 2, 2, 2)
        self._body_layout.setSpacing(2)
        self._body.hide()
        root.addWidget(self._body)

        self.set_theme(theme)

    @property
    def has_steps(self) -> bool:
        return bool(self._steps)

    def set_working(self, working: bool) -> None:
        self._working = working
        self._refresh_summary()

    def append_thinking(self, delta: str) -> None:
        if not delta:
            return
        if self._steps and self._steps[-1]["kind"] == "thinking":
            self._steps[-1]["text"] += delta
            if self._expanded and self._step_widgets:
                self._step_widgets[-1].append_thinking(delta)
        else:
            step = {"kind": "thinking", "text": delta}
            self._steps.append(step)
            if self._expanded:
                self._mount_step_widget(step)
        self._refresh_summary()

    def add_tool_activity(self, rec: ToolActivityRecord) -> None:
        if rec.status != "running":
            for idx in range(len(self._steps) - 1, -1, -1):
                step = self._steps[idx]
                if (
                    step["kind"] == "tool"
                    and step["activity"].tool == rec.tool
                    and step["activity"].status == "running"
                ):
                    step["activity"] = rec
                    if self._expanded and idx < len(self._step_widgets):
                        w = self._step_widgets[idx]
                        w._activity = rec
                        w._refresh_header()
                        if w.toggle_btn.isChecked():
                            w._render_detail()
                    self._refresh_summary()
                    return
        step = {"kind": "tool", "activity": rec}
        self._steps.append(step)
        if self._expanded:
            self._mount_step_widget(step)
        self._refresh_summary()

    def _mount_step_widget(self, step: dict[str, Any]) -> None:
        if step["kind"] == "thinking":
            w = _WorkStepItem("thinking", thinking_text=step["text"], theme=self._theme, parent=self._body)
        else:
            w = _WorkStepItem("tool", activity=step["activity"], theme=self._theme, parent=self._body)
        self._step_widgets.append(w)
        self._body_layout.addWidget(w)

    def _rebuild_steps_ui(self) -> None:
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._step_widgets.clear()
        for step in self._steps:
            self._mount_step_widget(step)

    def _on_toggled(self, checked: bool) -> None:
        self._expanded = checked
        if checked and self._steps:
            self._rebuild_steps_ui()
            self._body.show()
        else:
            self._body.hide()
        self._refresh_summary()

    def _build_summary_text(self) -> str:
        has_thinking = any(s["kind"] == "thinking" for s in self._steps)
        tools: list[ToolActivityRecord] = [
            s["activity"] for s in self._steps if s["kind"] == "tool"
        ]
        running_tools = [a for a in tools if a.status == "running"]
        errors = sum(1 for a in tools if a.status == "error")
        total_ms = sum(max(0, a.duration_ms) for a in tools)
        last_kind = self._steps[-1]["kind"] if self._steps else ""

        t_str = ""
        if tools:
            noun = "tool" if len(tools) == 1 else "tools"
            dur = _format_duration_ms(total_ms)
            t_str = f"{len(tools)} {noun}" + (f" ({dur})" if dur else "")
            if errors:
                t_str += f", {errors} error" + ("" if errors == 1 else "s")

        if self._working:
            if running_tools or last_kind == "tool":
                return f"Working · {t_str}..." if t_str else "Working..."
            if last_kind == "thinking":
                return f"Thinking · {t_str}..." if t_str else "Thinking..."
            return "Thinking..."

        if tools:
            return f"Worked · {t_str}"
        if has_thinking:
            return "Thinking"
        return "Process"

    def _refresh_summary(self) -> None:
        t = self._theme
        icon_name = "chevronDown" if self._expanded else "chevronRight"
        self.header_btn.setIcon(render_icon(icon_name, t.muted, 11))
        text = self._build_summary_text()
        self.header_btn.setText(text)
        self.header_btn.setToolTip(text)
        self.header_btn.setStyleSheet("")

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._body.setStyleSheet(
            f"#AgentWorkBody {{ border-left: 2px solid {theme.line}; margin-left: 6px; }}"
        )
        self._refresh_summary()
        for w in self._step_widgets:
            w.set_theme(theme)


class _MessageBubble(QWidget):
    """Rounded chat message bubble with frameless auto-height Markdown and optional attachment chips."""

    link_clicked = Signal(QUrl)
    attachment_clicked = Signal(object)

    def __init__(
        self,
        role: str,
        text: str,
        *,
        attachments: tuple[UiAttachment, ...] = (),
        is_error: bool = False,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.role = role
        self._text = text
        self._is_error = is_error
        self._theme = theme

        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.setMinimumWidth(40)

        outer = QHBoxLayout(self)
        outer.setSpacing(0)
        if role == "user":
            outer.setContentsMargins(24, 0, 0, 0)
        elif role == "assistant":
            outer.setContentsMargins(0, 0, 10, 0)
        else:
            outer.setContentsMargins(4, 0, 4, 0)

        self._bubble = QFrame(self)
        self._bubble.setObjectName(f"AgentBubble_{role}")
        self._bubble.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        outer.addWidget(self._bubble, 1)

        root = QVBoxLayout(self._bubble)
        root.setContentsMargins(scaled_px(10), scaled_px(7), scaled_px(10), scaled_px(6))
        root.setSpacing(4)

        self._att_buttons: list[_ElidedChipButton] = []
        if attachments:
            att_col = QVBoxLayout()
            att_col.setContentsMargins(0, 0, 0, 0)
            att_col.setSpacing(3)
            for att in attachments:
                label = f"{att.label} ({att.comment})" if att.comment else att.label
                btn = _ElidedChipButton(label, self._bubble)
                btn.setObjectName("AgentMiniBtn")
                btn.clicked.connect(lambda _c=False, a=att: self.attachment_clicked.emit(a))
                att_col.addWidget(btn)
                self._att_buttons.append(btn)
            root.addLayout(att_col)

        self.browser = _AutoHeightBrowser(self._bubble)
        self.browser.anchorClicked.connect(self.link_clicked.emit)
        root.addWidget(self.browser)

        self._body_layout = root
        self._segment_widgets: list[QWidget] = []
        self._wide_table_widgets: list[_HorizontalTableBrowser] = []

        self.set_theme(theme)
        self.set_text(text)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._body_layout.setContentsMargins(
            scaled_px(10), scaled_px(7), scaled_px(10), scaled_px(6)
        )
        if self.role == "user":
            bg = "#162638" if theme.is_dark else "#e6f0fb"
            border = "#284669" if theme.is_dark else "#b6d0ec"
            radius = f"{scaled_px(12)}px"
        elif self.role == "system":
            if self._is_error:
                bg = "#1e1515" if theme.is_dark else "#fdeeee"
                border = theme.red
            else:
                bg = "#111317" if theme.is_dark else "#f1f2f5"
                border = theme.line
            radius = f"{scaled_px(10)}px"
        else:
            bg = "#14161a" if theme.is_dark else "#f4f5f8"
            border = "#2a2e36" if theme.is_dark else "#d6dae2"
            radius = f"{scaled_px(12)}px"
        self._bubble.setStyleSheet(
            f"QFrame#{self._bubble.objectName()} {{ background: {bg}; "
            f"border: 1px solid {border}; border-radius: {radius}; }}"
        )
        chip_bg = "rgba(255, 255, 255, 0.07)" if theme.is_dark else "rgba(0, 0, 0, 0.06)"
        chip_border = "rgba(255, 255, 255, 0.14)" if theme.is_dark else "rgba(0, 0, 0, 0.14)"
        for btn in self._att_buttons:
            btn.setStyleSheet(
                f"text-align: left; background: {chip_bg}; border: 1px solid {chip_border}; "
                f"border-radius: 6px; color: {theme.text}; padding: 1px 7px;"
            )
        self._sync_html()

    def _clear_extra_segments(self) -> None:
        for w in self._segment_widgets:
            self._body_layout.removeWidget(w)
            w.hide()
            w.setParent(None)
            w.deleteLater()
        self._segment_widgets.clear()
        self._wide_table_widgets.clear()

    def _sync_html(self) -> None:
        has_text = bool(self._text and self._text.strip())
        if not has_text:
            self._clear_extra_segments()
            self.browser.setVisible(False)
            return
        segments = render_markdown_segments(self._text, self._theme)
        if not segments:
            self._clear_extra_segments()
            self.browser.setVisible(False)
            return
        # Fast path: single wrapped HTML segment (no wide tables) reuses self.browser directly.
        if len(segments) == 1 and segments[0][0] == "html":
            self._clear_extra_segments()
            self.browser.setVisible(True)
            self.browser.setHtml(segments[0][1])
            return
        # Multi-segment layout: interleave wrapped markdown and horizontally scrollable wide tables.
        self._clear_extra_segments()
        first_html_used = False
        for idx, (kind, chunk_html) in enumerate(segments):
            if kind == "html" and not first_html_used and idx == 0:
                first_html_used = True
                self.browser.setVisible(True)
                self.browser.setHtml(chunk_html)
                continue
            if kind == "wide_table":
                tw = _HorizontalTableBrowser(self._bubble)
                tw.anchorClicked.connect(self.link_clicked.emit)
                tw.setHtml(chunk_html)
                self._body_layout.addWidget(tw)
                self._segment_widgets.append(tw)
                self._wide_table_widgets.append(tw)
            else:
                bw = _AutoHeightBrowser(self._bubble)
                bw.anchorClicked.connect(self.link_clicked.emit)
                bw.setHtml(chunk_html)
                self._body_layout.addWidget(bw)
                self._segment_widgets.append(bw)
        if not first_html_used:
            self.browser.setVisible(False)

    def set_text(self, text: str) -> None:
        self._text = text
        self._sync_html()

    def append_text(self, delta: str) -> None:
        self._text += delta
        self._sync_html()


class _QuestionSummaryCard(QWidget):
    """Compact read-only Q&A card persisted in chat history after ask_user_question resolves."""

    def __init__(
        self,
        qa: dict[str, Any],
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._qa = dict(qa)
        self._theme = theme
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.setMinimumWidth(40)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 10, 0)
        outer.setSpacing(0)

        self._card = QFrame(self)
        self._card.setObjectName("AgentQuestionSummaryCard")
        self._card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        outer.addWidget(self._card, 1)

        root = QVBoxLayout(self._card)
        root.setContentsMargins(10, 6, 10, 7)
        root.setSpacing(4)

        self.browser = _AutoHeightBrowser(self._card)
        root.addWidget(self.browser)

        self.set_theme(theme)

    def _build_html(self) -> str:
        t = self._theme
        title = str(self._qa.get("title") or "Question")
        cancelled = bool(self._qa.get("cancelled", False))
        items = self._qa.get("items") or []
        parts: list[str] = [
            f'<div style="font-size:11px;font-weight:700;color:{t.soft};margin-bottom:3px;">'
            f'{_html.escape(title)}'
            + (f' <span style="color:{t.muted};font-weight:400;">(cancelled)</span>' if cancelled else "")
            + "</div>"
        ]
        if not cancelled:
            for item in items:
                if not isinstance(item, dict):
                    continue
                hdr = str(item.get("header") or "").strip()
                q_txt = str(item.get("question") or "").strip()
                label = hdr or q_txt
                ans = item.get("answer")
                if isinstance(ans, list):
                    ans_str = ", ".join(str(x) for x in ans if str(x).strip()) or "--"
                else:
                    ans_str = str(ans).strip() if ans is not None else ""
                    ans_str = ans_str or "--"
                parts.append(
                    f'<div style="font-size:11px;margin-top:2px;">'
                    f'<span style="color:{t.muted};">{_html.escape(label)}:</span> '
                    f'<span style="color:{t.text};font-weight:600;">{_html.escape(ans_str)}</span>'
                    f"</div>"
                )
        return f'<div style="word-wrap:break-word;overflow-wrap:anywhere;">{"".join(parts)}</div>'

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        bg = "#13171e" if theme.is_dark else "#f0f3f7"
        border = "#283242" if theme.is_dark else "#cfd7e3"
        self._card.setStyleSheet(
            f"QFrame#AgentQuestionSummaryCard {{ background: {bg}; "
            f"border: 1px solid {border}; border-radius: 10px; }}"
        )
        self.browser.setHtml(self._build_html())


class AgentChatDock(QFrame):
    """Left-side AI Chat workbench dock with rounded bubbles, collapsible work groups, and smart scroll."""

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
        self._active_turn_widgets: list[QWidget] = []
        self._active_work_group: _WorkGroupWidget | None = None
        self._active_text_bubble: _MessageBubble | None = None
        self._active_question_card: QuestionCard | None = None
        self._active_question_id: str | None = None
        self._question_queue: list[dict[str, Any]] = []
        self._active_permission_card: ToolPermissionCard | None = None
        self._active_permission_id: str | None = None
        self._permission_queue: list[dict[str, Any]] = []
        self._active_can_tx_card: CanTxConfirmCard | None = None
        self._is_busy = False
        self._queued_items: list[dict[str, Any]] = []
        self._queue_paused = False
        self._follow_bottom = True
        self._programmatic_scroll = False

        self._agent_event_signal.connect(
            self._handle_agent_event,
            Qt.ConnectionType.QueuedConnection,
        )
        self._unsubscribe = self.agent.subscribe(self._on_agent_event_from_thread)
        self.agent.set_interactive_permissions(True)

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
        title_lbl.hide()
        head.addWidget(title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.session_combo = QComboBox(head_bar)
        self.session_combo.setObjectName("AgentSessionCombo")
        self.session_combo.setMinimumWidth(80)
        self.session_combo.setFixedHeight(24)
        self.session_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.session_combo.currentIndexChanged.connect(self._on_session_selected)
        head.addWidget(self.session_combo, 1, Qt.AlignmentFlag.AlignVCenter)

        self.new_session_btn = QToolButton(head_bar)
        self.new_session_btn.setObjectName("AgentHeadBtn")
        self.new_session_btn.setAutoRaise(False)
        self.new_session_btn.setFixedSize(24, 24)
        self.new_session_btn.setIconSize(QSize(12, 12))
        self.new_session_btn.setToolTip("New Chat Session")
        self.new_session_btn.clicked.connect(self._create_new_session)
        head.addWidget(self.new_session_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.session_menu_btn = QToolButton(head_bar)
        self.session_menu_btn.setObjectName("AgentHeadBtn")
        self.session_menu_btn.setAutoRaise(False)
        self.session_menu_btn.setFixedSize(24, 24)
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
        self.close_btn.hide()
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

        # --- Scrollable message feed with floating scroll-to-latest overlay button ---
        self._feed_frame = QWidget(self)
        feed_frame_lay = QVBoxLayout(self._feed_frame)
        feed_frame_lay.setContentsMargins(0, 0, 0, 0)
        feed_frame_lay.setSpacing(0)

        self.scroll = _FitWidthScrollArea(self._feed_frame)
        self.scroll.setObjectName("AgentFeedScroll")
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._feed_host = QWidget(self.scroll)
        self._feed_host.setObjectName("AgentFeedHost")
        self._feed_layout = QVBoxLayout(self._feed_host)
        self._feed_layout.setContentsMargins(8, 8, 8, 8)
        self._feed_layout.setSpacing(6)
        self._feed_layout.addStretch(1)
        self.scroll.setWidget(self._feed_host)
        feed_frame_lay.addWidget(self.scroll, 1)

        vbar = self.scroll.verticalScrollBar()
        vbar.valueChanged.connect(self._on_scroll_value_changed)
        vbar.rangeChanged.connect(self._on_scroll_range_changed)
        self.scroll.viewport_resized.connect(self._on_feed_resized)

        self.scroll_latest_btn = QToolButton(self._feed_frame)
        self.scroll_latest_btn.setObjectName("AgentScrollLatestBtn")
        self.scroll_latest_btn.setIconSize(QSize(14, 14))
        self.scroll_latest_btn.setToolTip("Jump to latest message")
        self.scroll_latest_btn.clicked.connect(self.show_latest)
        self.scroll_latest_btn.hide()
        root.addWidget(self._feed_frame, 1)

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
        self.context_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.context_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 10px;")
        ctx_row.addWidget(self.context_label, 1)

        self.agreements_btn = QPushButton("Agreements (0)", ctx_bar)
        self.agreements_btn.setObjectName("AgentLinkBtn")
        self.agreements_btn.setFlat(True)
        self.agreements_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.agreements_btn.setToolTip("View and edit session agreements")
        self.agreements_btn.clicked.connect(self._open_agreements_dialog)
        self.agreements_btn.hide()
        ctx_row.addWidget(self.agreements_btn)

        self.compact_btn = QPushButton("Compact", ctx_bar)
        self.compact_btn.setObjectName("AgentLinkBtn")
        self.compact_btn.setFlat(True)
        self.compact_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compact_btn.setToolTip("Compact conversation context (/compact)")
        self.compact_btn.clicked.connect(self._on_compact_clicked)
        ctx_row.addWidget(self.compact_btn)
        root.addWidget(ctx_bar)

        self.queue_bar = QFrame(self)
        q_row = QHBoxLayout(self.queue_bar)
        q_row.setContentsMargins(8, 2, 8, 2)
        q_row.setSpacing(6)
        self.queue_label = QLabel("", self.queue_bar)
        self.queue_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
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
        quick_row.setContentsMargins(6, 3, 6, 3)
        quick_row.setSpacing(3)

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
        self.prompt_edit.setObjectName("AgentPromptEdit")
        self.prompt_edit.setPlaceholderText("Ask about telemetry, CAN frames, or ROM... (/compact, /debug, /selfcheck)")
        self.prompt_edit.setFixedHeight(64)
        self.prompt_edit.submit_requested.connect(self.submit_prompt)
        self.prompt_edit.image_pasted.connect(self.attach_pasted_png)
        self.prompt_edit.textChanged.connect(self._sync_composer_buttons)
        comp_row.addWidget(self.prompt_edit, 1)

        btn_col = QVBoxLayout()
        btn_col.setContentsMargins(0, 0, 0, 0)
        btn_col.setSpacing(4)

        self.queue_send_btn = QPushButton("", comp)
        self.queue_send_btn.setObjectName("AgentQueueBtn")
        self.queue_send_btn.setFixedSize(40, 30)
        self.queue_send_btn.setIconSize(QSize(13, 13))
        self.queue_send_btn.setToolTip("Queue message for next turn (Enter)")
        self.queue_send_btn.clicked.connect(self.submit_prompt)
        self.queue_send_btn.hide()
        btn_col.addWidget(self.queue_send_btn)

        self.send_btn = QPushButton("", comp)
        self.send_btn.setObjectName("AgentSendBtn")
        self.send_btn.setFixedSize(40, 64)
        self.send_btn.setIconSize(QSize(15, 15))
        self.send_btn.setToolTip("Send message (Enter)")
        self.send_btn.clicked.connect(self._on_send_or_stop)
        btn_col.addWidget(self.send_btn)
        comp_row.addLayout(btn_col)
        root.addWidget(comp)

        self.refresh_sessions_combo()
        self.reload_active_session_view()
        self.refresh_engine_badge()
        self.set_theme(self._theme)

    # --- Theme & Chrome ---

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        scale_sig = (theme.name, round(current_ui_scale(), 2))
        if scale_sig == getattr(self, "_last_theme_sig", None):
            return
        self._last_theme_sig = scale_sig
        dock_bg = "#161616" if theme.is_dark else "#f2f2f2"
        sub_bg = "#1a1a1a" if theme.is_dark else "#eaeaea"
        border = "#282828" if theme.is_dark else "#d0d0d0"
        card_bg = "#1f1f1f" if theme.is_dark else "#ffffff"
        card_border = "#333333" if theme.is_dark else "#cccccc"
        self.setStyleSheet(
            f"#AgentChatDock, QScrollArea#AgentFeedScroll, #AgentFeedHost {{ background: {dock_bg}; border: none; }}"
            f"#AgentChatDock {{ border-right: 1px solid {border}; }}"
            f"#AgentSubBar {{ background: {sub_bg}; border-bottom: 1px solid {border}; }}"
        )
        self.onboarding_card.setStyleSheet(
            f"#AgentOnboardingCard {{ background: {card_bg}; border: 1px solid {card_border}; "
            f"border-radius: 4px; margin: 6px; }}"
        )
        self.activity_banner.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; color: {theme.cyan}; "
            f"background: {theme.raised}; border-top: 1px solid {theme.thin};"
        )
        i11 = scaled_px(11)
        i12 = scaled_px(12)
        i14 = scaled_px(14)
        self.new_session_btn.setIcon(render_icon("plus", theme.soft, i12))
        self.session_menu_btn.setIcon(render_icon("ellipsis", theme.soft, i12))
        self.close_btn.setIcon(render_icon("close", theme.muted, i11))
        self.mcp_btn.setIcon(render_icon("plug", theme.cyan, i11))
        self.pick_btn.setIcon(render_icon("crosshair", theme.soft, i11))
        self.add_replay_btn.setIcon(render_icon("replay", theme.soft, i11))
        self.add_rom_btn.setIcon(render_icon("chip", theme.soft, i11))
        self.add_shot_btn.setIcon(render_icon("camera", theme.soft, i11))
        self.add_file_btn.setIcon(render_icon("paperclip", theme.soft, i11))
        self.scroll_latest_btn.setIcon(render_icon("arrowDown", theme.text, i14))
        self.queue_send_btn.setIcon(render_icon("send", theme.soft, i12))
        self._sync_composer_buttons()
        for idx in range(self._feed_layout.count()):
            w = self._feed_layout.itemAt(idx).widget()
            if isinstance(w, (_MessageBubble, _WorkGroupWidget, _QuestionSummaryCard)):
                w.set_theme(theme)
        if self._active_question_card is not None:
            self._active_question_card.set_theme(theme)
        if self._active_permission_card is not None:
            self._active_permission_card.set_theme(theme)
        if self._active_can_tx_card is not None:
            self._active_can_tx_card.set_theme(theme)

    def _sync_composer_buttons(self) -> None:
        t = self._theme
        if self._is_busy:
            has_draft = bool(self.prompt_edit.toPlainText().strip() or self._draft_attachments)
            self.queue_send_btn.setVisible(has_draft)
            self.send_btn.setProperty("split", "true" if has_draft else "false")
            self.send_btn.setFixedSize(40, 30 if has_draft else 64)
            icon_sz = 12 if has_draft else 14
            self.send_btn.setIconSize(QSize(icon_sz, icon_sz))
            self.send_btn.setIcon(render_icon("streamStop", t.text, icon_sz))
            self.send_btn.setToolTip("Stop generation")
            self.send_btn.setProperty("busy", "true")
        else:
            self.queue_send_btn.hide()
            self.send_btn.setProperty("split", "false")
            self.send_btn.setFixedSize(40, 64)
            self.send_btn.setIconSize(QSize(15, 15))
            self.send_btn.setIcon(render_icon("send", t.text, 15))
            self.send_btn.setToolTip("Send message (Enter)")
            self.send_btn.setProperty("busy", "false")
        self.send_btn.style().unpolish(self.send_btn)
        self.send_btn.style().polish(self.send_btn)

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

    # --- Smart Scroll (follow-bottom + jump-to-latest button) ---

    def _is_near_bottom(self) -> bool:
        bar = self.scroll.verticalScrollBar()
        return (bar.maximum() - bar.value()) <= NEAR_BOTTOM_PX

    def _set_follow_bottom(self, value: bool) -> None:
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
        bar = self.scroll.verticalScrollBar()
        show_btn = (not self._follow_bottom) and bar.maximum() > 0
        self.scroll_latest_btn.setVisible(show_btn)
        if show_btn:
            self._position_scroll_latest_btn()

    def _scroll_to_max(self) -> None:
        bar = self.scroll.verticalScrollBar()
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
        self._set_follow_bottom(True)
        self._scroll_to_max()
        QTimer.singleShot(0, self._scroll_if_following)

    def _on_scroll_value_changed(self, _value: int) -> None:
        if self._programmatic_scroll:
            return
        self._set_follow_bottom(self._is_near_bottom())

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._follow_bottom:
            self._scroll_to_max()
        else:
            if self._is_near_bottom():
                self._set_follow_bottom(True)
            else:
                self._update_scroll_latest_btn()

    def _on_feed_resized(self) -> None:
        self._position_scroll_latest_btn()
        if self._follow_bottom:
            self._scroll_to_max()
        else:
            self._set_follow_bottom(self._is_near_bottom())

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
        menu.addAction("Session Agreements...", self._open_agreements_dialog)
        menu.addAction("Rename Session...", self._rename_session)
        menu.addAction("Auto-Title Session", self._auto_title_session)
        menu.addSeparator()
        menu.addAction("Export Session (.tar.gz)...", self._export_session)
        menu.addAction("Import Session (.tar.gz)...", self._import_session)
        menu.addSeparator()
        menu.addAction("Delete Current Session", self._delete_session)
        menu.exec(self.session_menu_btn.mapToGlobal(self.session_menu_btn.rect().bottomLeft()))

    def _open_agreements_dialog(self) -> None:
        dlg = AgreementsDialog(self.agent, theme=self._theme, parent=self)
        dlg.exec()
        self._update_agreements_bar([a.to_dict() for a in self.agent.active_metadata().agreements])

    def _rename_session(self) -> None:
        meta = self.agent.active_metadata()
        text, ok = QInputDialog.getText(
            self,
            "Rename Chat Session",
            "Session title:",
            text=meta.title,
        )
        if ok and text.strip():
            self.agent.rename_session(meta.id, text.strip(), source="user")
            self.refresh_sessions_combo()

    def _auto_title_session(self) -> None:
        if self.agent.request_auto_title():
            self.window.toasts.push("Refreshing session title...")
        else:
            self.window.toasts.push("Select a CLI engine to auto-title sessions.")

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
        self._sync_composer_buttons()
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
            self._sync_composer_buttons()
            return True
        return False

    def clear_attachments(self) -> None:
        self._draft_attachments.clear()
        self._rebuild_chips_ui()
        self._sync_composer_buttons()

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
                f"background: {self._theme.raised}; border: 1px solid {self._theme.line}; border-radius: 5px;"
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
        res = self.agent.send_message("/compact")
        if not res.get("accepted"):
            self._reset_compact_btn()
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
        scheme, target = decode_deeplink_target(url.toString())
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

    def _insert_feed_widget(self, widget: QWidget, *, before_active_turn: bool = False) -> None:
        if before_active_turn and self._active_turn_widgets:
            idx = self._feed_layout.indexOf(self._active_turn_widgets[0])
            if idx >= 0:
                self._feed_layout.insertWidget(idx, widget)
                return
        self._feed_layout.insertWidget(self._feed_layout.count() - 1, widget)

    def _clear_active_turn_widgets(self) -> None:
        for w in self._active_turn_widgets:
            self._feed_layout.removeWidget(w)
            w.hide()
            w.setParent(None)
            w.deleteLater()
        self._active_turn_widgets.clear()
        self._active_work_group = None
        self._active_text_bubble = None

    def reload_active_session_view(self) -> None:
        self._active_turn_widgets.clear()
        self._active_work_group = None
        self._active_text_bubble = None
        while self._feed_layout.count() > 1:
            item = self._feed_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        meta = self.agent.active_metadata()
        for msg in self.agent.active_messages():
            self._append_message(msg)
        self._update_context_bar(meta.context_usage)
        self._update_agreements_bar([a.to_dict() for a in meta.agreements])
        q_items, q_paused = self.agent.queue_snapshot()
        self._queued_items = [i.to_dict() for i in q_items]
        self._queue_paused = q_paused
        self._sync_queue_bar()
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
                    msg.role,
                    msg.text,
                    attachments=msg.attachments,
                    is_error=is_err,
                )
                self._insert_feed_widget(bubble, before_active_turn=before_active_turn)
            return

        # Assistant message: interleave collapsible work groups and rounded text bubbles chronologically.
        parts = msg.normalized_parts()
        cur_work: _WorkGroupWidget | None = None
        for part in parts:
            ptype = part.get("type")
            if ptype == "thinking":
                t_text = str(part.get("text") or "")
                if not t_text.strip():
                    continue
                if cur_work is None:
                    cur_work = _WorkGroupWidget(working=False, theme=self._theme, parent=self._feed_host)
                    self._insert_feed_widget(cur_work)
                cur_work.append_thinking(t_text)
            elif ptype == "tool":
                act_data = part.get("activity")
                if not isinstance(act_data, dict):
                    continue
                rec = ToolActivityRecord.from_dict(act_data)
                if cur_work is None:
                    cur_work = _WorkGroupWidget(working=False, theme=self._theme, parent=self._feed_host)
                    self._insert_feed_widget(cur_work)
                cur_work.add_tool_activity(rec)
            elif ptype == "question_answer":
                cur_work = None
                qa_card = _QuestionSummaryCard(part, theme=self._theme, parent=self._feed_host)
                self._insert_feed_widget(qa_card)
            elif ptype == "text":
                txt = str(part.get("text") or "")
                if not txt.strip():
                    continue
                cur_work = None
                bubble = self._make_bubble("assistant", txt)
                self._insert_feed_widget(bubble)

    def _ensure_active_work_group(self) -> _WorkGroupWidget:
        if self._active_text_bubble is not None:
            self._active_text_bubble = None
        if self._active_work_group is None:
            wg = _WorkGroupWidget(working=True, theme=self._theme, parent=self._feed_host)
            self._insert_feed_widget(wg)
            self._active_turn_widgets.append(wg)
            self._active_work_group = wg
        return self._active_work_group

    def _ensure_active_text_bubble(self) -> _MessageBubble:
        if self._active_work_group is not None:
            self._active_work_group.set_working(False)
            if not self._active_work_group.has_steps:
                wg = self._active_work_group
                self._feed_layout.removeWidget(wg)
                if wg in self._active_turn_widgets:
                    self._active_turn_widgets.remove(wg)
                wg.hide()
                wg.setParent(None)
                wg.deleteLater()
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
        self.clear_inline_can_tx_card()
        card = CanTxConfirmCard(request, theme=self._theme, parent=self._inline_card_host)

        def _done(decision: CanTxApprovalDecision) -> None:
            self.clear_inline_can_tx_card()
            on_decided(decision)

        card.decided.connect(_done)
        self._active_can_tx_card = card
        self._inline_card_layout.addWidget(card)
        self._inline_card_host.show()
        self.show_latest()
        self._notify_agent("AI Agent: CAN TX approval required", f"CAN TX confirmation requested.")
        return card

    def _sync_inline_card_host_visibility(self) -> None:
        has_any = (
            self._active_question_card is not None
            or self._active_permission_card is not None
            or self._active_can_tx_card is not None
        )
        self._inline_card_host.setVisible(has_any)

    def clear_inline_can_tx_card(self) -> None:
        if self._active_can_tx_card is not None:
            self._active_can_tx_card.hide()
            self._active_can_tx_card.setParent(None)
            self._active_can_tx_card.deleteLater()
            self._active_can_tx_card = None
        self._sync_inline_card_host_visibility()

    def _reveal_chat_from_notification(self) -> None:
        try:
            if not self.window.dock_host.is_dock_visible("agent_chat"):
                self.window.dock_host.set_dock_visible("agent_chat", True)
                plugin = getattr(self.window, "agent_plugin", None)
                if plugin is not None and hasattr(plugin, "_refresh_chrome"):
                    plugin._refresh_chrome()
            self.show_latest()
        except Exception:
            pass

    @staticmethod
    def _plain_notification_preview(text: str, max_len: int = 160) -> str:
        raw = (text or "").strip()
        if not raw:
            return ""
        # Collapse fenced code blocks, strip links/markdown syntax to clean plain text.
        cleaned = re.sub(r"```[\s\S]*?```", " [code] ", raw)
        cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
        cleaned = re.sub(r"^\s{0,3}#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
        cleaned = re.sub(r"^\s*[-*+]\s+", "", cleaned, flags=re.MULTILINE)
        cleaned = re.sub(r"[`*_~]+", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if len(cleaned) <= max_len:
            return cleaned
        clipped = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(clipped) < max_len // 2:
            clipped = cleaned[: max_len - 1].rstrip()
        return f"{clipped}\u2026"

    def _latest_assistant_preview(self) -> str:
        try:
            msgs = self.agent.active_messages()
        except Exception:
            msgs = ()
        for msg in reversed(msgs):
            if msg.role == "assistant":
                preview = self._plain_notification_preview(msg.text)
                if preview:
                    return preview
                for part in reversed(msg.normalized_parts()):
                    if part.get("type") == "text":
                        preview = self._plain_notification_preview(str(part.get("text") or ""))
                        if preview:
                            return preview
                break
        if self._active_text_bubble is not None:
            return self._plain_notification_preview(self._active_text_bubble._text)
        return ""

    def _notify_agent(self, title: str, body: str, *, cue: str = "agent_wait") -> None:
        notify_fn = getattr(self.window, "notify_desktop", None)
        if callable(notify_fn):
            enabled = bool(self.window.controller.settings.agent.desktop_notifications)
            chat_visible = bool(self.window.dock_host.is_dock_visible("agent_chat"))
            notify_fn(
                title,
                body,
                enabled=enabled,
                is_surface_visible=chat_visible,
                on_click=self._reveal_chat_from_notification,
            )
        play_fn = getattr(self.window, "play_cue", None)
        if callable(play_fn):
            play_fn(cue)

    def _show_question_card(self, payload: dict[str, Any]) -> None:
        rid = str(payload.get("request_id", ""))
        if self._active_question_card is not None and self._active_question_id != rid:
            self._question_queue.append(dict(payload))
            self._notify_agent("AI Agent needs your input", str(payload.get("title") or "Question waiting"))
            return
        self._clear_question_card(advance_queue=False)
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
            request_id=rid,
            title=str(payload.get("title", "")),
            questions=tuple(qs),
        )
        card = QuestionCard(req, theme=self._theme, parent=self._inline_card_host)
        card.answered.connect(
            lambda q_rid, ans: self.agent.submit_question_answer(q_rid, ans, cancelled=False)
        )
        card.cancelled.connect(
            lambda q_rid: self.agent.submit_question_answer(q_rid, {}, cancelled=True)
        )
        self._active_question_card = card
        self._active_question_id = rid
        self._inline_card_layout.addWidget(card)
        self._inline_card_host.show()
        self.show_latest()
        q_preview = req.title or (req.questions[0].question if req.questions else "") or "Question waiting"
        self._notify_agent("AI Agent needs your input", self._plain_notification_preview(q_preview, 150))

    def _clear_question_card(
        self, *, request_id: str | None = None, advance_queue: bool = True
    ) -> None:
        if request_id:
            self._question_queue = [
                item for item in self._question_queue if str(item.get("request_id", "")) != request_id
            ]
            if self._active_question_id is not None and self._active_question_id != request_id:
                return
        if self._active_question_card is not None:
            self._active_question_card.hide()
            self._active_question_card.setParent(None)
            self._active_question_card.deleteLater()
            self._active_question_card = None
            self._active_question_id = None
        if advance_queue and self._question_queue:
            next_payload = self._question_queue.pop(0)
            self._show_question_card(next_payload)
            return
        self._sync_inline_card_host_visibility()

    def _show_permission_card(self, payload: dict[str, Any]) -> None:
        rid = str(payload.get("request_id", ""))
        label = str(payload.get("display_label") or payload.get("tool_name") or "Tool")
        if self._active_permission_card is not None and self._active_permission_id != rid:
            self._permission_queue.append(dict(payload))
            self._notify_agent("AI Agent: Tool approval needed", f"Approve {label}")
            return
        self._clear_permission_card(advance_queue=False)
        card = ToolPermissionCard(payload, theme=self._theme, parent=self._inline_card_host)
        card.decided.connect(
            lambda p_rid, dec: self.agent.submit_tool_permission(p_rid, dec)
        )
        self._active_permission_card = card
        self._active_permission_id = rid
        self._inline_card_layout.addWidget(card)
        self._inline_card_host.show()
        self.show_latest()
        self._notify_agent("AI Agent: Tool approval needed", f"Approve {label}")

    def _clear_permission_card(
        self, *, request_id: str | None = None, advance_queue: bool = True
    ) -> None:
        if request_id:
            self._permission_queue = [
                item for item in self._permission_queue if str(item.get("request_id", "")) != request_id
            ]
            if self._active_permission_id is not None and self._active_permission_id != request_id:
                return
        if self._active_permission_card is not None:
            self._active_permission_card.hide()
            self._active_permission_card.setParent(None)
            self._active_permission_card.deleteLater()
            self._active_permission_card = None
            self._active_permission_id = None
        if advance_queue and self._permission_queue:
            next_payload = self._permission_queue.pop(0)
            self._show_permission_card(next_payload)
            return
        self._sync_inline_card_host_visibility()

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
        total = len(agreements)
        if total == 0:
            self.agreements_btn.hide()
            return
        label = f"Agreements ({len(active)})" if active else f"Agreements (0/{total})"
        self.agreements_btn.setText(label)
        if active:
            lines = [
                f"• {str(a.get('title', '')).strip()}: {str(a.get('detail', '')).strip()}"
                for a in active
            ]
            self.agreements_btn.setToolTip(
                "Active session agreements (click to view/edit):\n" + "\n".join(lines)
            )
        else:
            self.agreements_btn.setToolTip(
                f"{total} revoked agreement(s) (click to view/edit)"
            )
        self.agreements_btn.show()

    def _sync_queue_bar(self) -> None:
        if not self._queued_items:
            self.queue_bar.hide()
            return
        previews: list[str] = []
        tooltip_lines: list[str] = []
        for idx, item in enumerate(self._queued_items, start=1):
            raw_txt = " ".join(str(item.get("text") or "").split())
            short = raw_txt if len(raw_txt) <= 24 else raw_txt[:21] + "..."
            if short:
                previews.append(f'"{short}"')
            tooltip_lines.append(f"{idx}. {raw_txt or '(attachment)'}")
        preview_suffix = f": {' · '.join(previews[:2])}" if previews else ""
        if len(previews) > 2:
            preview_suffix += f" (+{len(previews) - 2})"
        state_suffix = " (paused)" if self._queue_paused else ""
        self.queue_label.setText(
            f"Queued ({len(self._queued_items)}){state_suffix}{preview_suffix}"
        )
        self.queue_label.setToolTip("Queued messages:\n" + "\n".join(tooltip_lines))
        can_send_now = self._queue_paused or (not self._is_busy)
        self.resume_queue_btn.setText("Resume" if self._queue_paused else "Send")
        self.resume_queue_btn.setToolTip("Send next queued message now")
        self.resume_queue_btn.setVisible(can_send_now)
        self.queue_bar.show()

    # --- AgentEvent marshaling ---

    def _on_agent_event_from_thread(self, event: AgentEvent) -> None:
        self._agent_event_signal.emit(event)

    def _handle_agent_event(self, event: AgentEvent) -> None:
        kind = event.kind
        payload = event.payload
        if kind == "status":
            st = str(payload.get("status", "idle"))
            detail = str(payload.get("detail") or "")
            self._is_busy = st not in {"idle", "error"}
            self._sync_composer_buttons()
            if st == "compacting":
                self.compact_btn.setEnabled(False)
                self.compact_btn.setText("Compacting...")
                self.compact_btn.setProperty("busy", "true")
                self.compact_btn.style().unpolish(self.compact_btn)
                self.compact_btn.style().polish(self.compact_btn)
            elif st == "running":
                self.compact_btn.setEnabled(False)
                if not self._active_turn_widgets:
                    self._ensure_active_work_group()
                    self._scroll_if_following()
            elif st == "waiting_question":
                self.compact_btn.setEnabled(False)
            else:
                self._reset_compact_btn()
                if self._active_work_group is not None:
                    self._active_work_group.set_working(False)
            self.activity_banner.hide()
            self._sync_queue_bar()
            self.status_changed.emit(st)
        elif kind == "text_delta":
            delta = str(payload.get("delta", ""))
            if delta and (self._active_text_bubble is not None or delta.strip()):
                self._ensure_active_text_bubble().append_text(delta)
                self._scroll_if_following()
        elif kind == "thinking_delta":
            delta = str(payload.get("delta", ""))
            if delta:
                self._ensure_active_work_group().append_thinking(delta)
                self._scroll_if_following()
        elif kind == "tool_activity":
            rec = ToolActivityRecord.from_dict(payload)
            self._ensure_active_work_group().add_tool_activity(rec)
            self._scroll_if_following()
        elif kind == "message_added":
            msg = ChatMessage.from_dict(payload)
            if msg.role == "assistant":
                self._clear_active_turn_widgets()
                self._append_message(msg)
                self.refresh_sessions_combo()
                self._scroll_if_following()
            elif msg.role == "user":
                self._append_message(msg, before_active_turn=True)
                self.refresh_sessions_combo()
                self.show_latest()
            else:
                self._append_message(msg)
                self.refresh_sessions_combo()
                self._scroll_if_following()
        elif kind == "context_usage":
            self._update_context_bar(ContextUsage.from_dict(payload))
        elif kind == "question_asked":
            self._show_question_card(payload)
        elif kind == "permission_asked":
            self._show_permission_card(payload)
        elif kind == "permission_resolved":
            self._clear_permission_card(request_id=str(payload.get("request_id") or "") or None)
        elif kind == "question_resolved":
            self._clear_question_card(request_id=str(payload.get("request_id") or "") or None)
            qa = payload.get("qa")
            if isinstance(qa, dict):
                if self._active_work_group is not None:
                    self._active_work_group.set_working(False)
                    self._active_work_group = None
                self._active_text_bubble = None
                qa_card = _QuestionSummaryCard(qa, theme=self._theme, parent=self._feed_host)
                self._insert_feed_widget(qa_card)
                self._active_turn_widgets.append(qa_card)
                self._scroll_if_following()
        elif kind == "turn_done":
            if not payload.get("stopped"):
                preview = self._latest_assistant_preview() or "Response is ready."
                self._notify_agent("AI Agent", preview, cue="agent_done")
        elif kind == "queue_changed":
            self._queued_items = list(payload.get("items") or ())
            self._queue_paused = bool(payload.get("paused", False))
            self._sync_queue_bar()
        elif kind == "agreements_changed":
            self._update_agreements_bar(list(payload.get("agreements") or ()))
        elif kind == "session_updated":
            self.refresh_sessions_combo()
        elif kind == "compacted":
            if isinstance(payload.get("context_usage"), dict):
                self._update_context_bar(ContextUsage.from_dict(payload["context_usage"]))
            ok = bool(payload.get("ok", True))
            detail = str(payload.get("detail") or ("Context compacted." if ok else "Compaction failed."))
            self.window.toasts.push(detail)
        elif kind == "error":
            self._clear_active_turn_widgets()
            err_text = str(payload.get("error", "Unknown agent error"))
            err_msg = ChatMessage(
                id=new_agent_id("err"),
                role="system",
                text=f"**Error:** {err_text}",
                metadata={"error": True},
            )
            self._append_message(err_msg)
            self._scroll_if_following()
            self._notify_agent("AI Agent error", err_text[:160], cue="error")

    def shutdown(self) -> None:
        self.agent.set_interactive_permissions(False)
        self._unsubscribe()
        self._question_queue.clear()
        self._permission_queue.clear()
        self._clear_question_card(advance_queue=False)
        self._clear_permission_card(advance_queue=False)
        self.clear_inline_can_tx_card()
