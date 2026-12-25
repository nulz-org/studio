"""Chat feed item widgets: collapsible work groups, rounded bubbles, and Q&A summaries."""

from __future__ import annotations

import html as _html
import sys
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSize, Qt, QUrl, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.agent.chat_widgets import (
    _AutoHeightBrowser,
    _ElidedChipButton,
    _ElidedToolButton,
    _format_duration_ms,
    _HorizontalTableBrowser,
)
from nulz.qt_ui.agent.markdown_view import render_markdown_segments
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px

if TYPE_CHECKING:
    from nulz.agent.types import ToolActivityRecord, UiAttachment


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

    def update_activity(self, rec: ToolActivityRecord) -> None:
        self._activity = rec
        self._refresh_header()
        if self.toggle_btn.isChecked():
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
                f"{_html.escape(act.arguments_preview[:1200])}</div>"
            )
        if act.result_preview:
            sections.append(
                f'<div style="color:{t.soft};font-family:{MONO_CSS};font-size:10px;'
                f'white-space:pre-wrap;"><b>Result:</b> '
                f"{_html.escape(act.result_preview[:1600])}</div>"
            )
        if not sections:
            sections.append(
                f'<div style="color:{t.muted};font-family:{MONO_CSS};font-size:10px;">'
                f"{_html.escape(act.label or act.tool)}</div>"
            )
        self._detail_widget.setHtml("".join(sections))

    def _on_toggled(self, checked: bool) -> None:  # noqa: FBT001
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

    def set_working(self, working: bool) -> None:  # noqa: FBT001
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
                        self._step_widgets[idx].update_activity(rec)
                    self._refresh_summary()
                    return
        step = {"kind": "tool", "activity": rec}
        self._steps.append(step)
        if self._expanded:
            self._mount_step_widget(step)
        self._refresh_summary()

    def _mount_step_widget(self, step: dict[str, Any]) -> None:
        if step["kind"] == "thinking":
            w = _WorkStepItem(
                "thinking",
                thinking_text=step["text"],
                theme=self._theme,
                parent=self._body,
            )
        else:
            w = _WorkStepItem(
                "tool",
                activity=step["activity"],
                theme=self._theme,
                parent=self._body,
            )
        self._step_widgets.append(w)
        self._body_layout.addWidget(w)

    def _rebuild_steps_ui(self) -> None:
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            if item is None:
                break
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._step_widgets.clear()
        for step in self._steps:
            self._mount_step_widget(step)

    def _on_toggled(self, checked: bool) -> None:  # noqa: FBT001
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
    """Rounded chat message bubble with auto-height Markdown and optional attachment chips."""

    link_clicked = Signal(QUrl)
    attachment_clicked = Signal(object)

    def __init__(  # noqa: PLR0913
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

    @property
    def raw_text(self) -> str:
        return self._text

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        # Offset the Windows baseline without changing the total padding at fractional scales.
        shift = scaled_px(1) if sys.platform == "win32" else 0
        self._body_layout.setContentsMargins(
            scaled_px(10), scaled_px(7) - shift, scaled_px(10), scaled_px(6) + shift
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
        if len(segments) == 1 and segments[0][0] == "html":
            self._clear_extra_segments()
            self.browser.setVisible(True)
            self.browser.setHtml(segments[0][1])
            return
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
        cancel_tag = (
            f' <span style="color:{t.muted};font-weight:400;">(cancelled)</span>'
            if cancelled
            else ""
        )
        parts: list[str] = [
            (
                f'<div style="font-size:11px;font-weight:700;color:{t.soft};margin-bottom:3px;">'
                f"{_html.escape(title)}{cancel_tag}</div>"
            )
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
                    ans_str = (str(ans).strip() if ans is not None else "") or "--"
                row_html = (
                    '<div style="font-size:11px;margin-top:2px;">'
                    f'<span style="color:{t.muted};">{_html.escape(label)}:</span> '
                    f'<span style="color:{t.text};font-weight:600;">'
                    f"{_html.escape(ans_str)}</span></div>"
                )
                parts.append(row_html)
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
