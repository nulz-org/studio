"""Chat feed item widgets: collapsible work groups, rounded bubbles, and Q&A summaries."""

from __future__ import annotations

import html as _html
import sys
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.agent.engine import sanitize_single_line
from nulz.qt_ui.agent.chat_widgets import (
    _AutoHeightBrowser,
    _ElidedChipButton,
    _ElidedToolButton,
    _format_duration_ms,
    _HorizontalTableBrowser,
)
from nulz.qt_ui.agent.markdown_view import render_markdown_segments
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, current_ui_scale, scaled_px

if TYPE_CHECKING:
    from nulz.agent.types import ToolActivityRecord, UiAttachment

_STREAM_RENDER_INTERVAL_MS = 60


def _extract_first_thinking_line(text: str) -> tuple[str, bool]:
    """Return ``(first_nonempty_line, finalized_by_linebreak)`` without full-text splitting."""
    stripped = text.lstrip()
    if not stripped:
        return "", False
    nl = stripped.find("\n")
    cr = stripped.find("\r")
    if nl < 0 and cr < 0:
        return stripped.rstrip(), False
    cut = nl if cr < 0 else (cr if nl < 0 else min(nl, cr))
    return stripped[:cut].rstrip(), True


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
        self._header_icon_key: tuple[str, str, float, bool] | None = None
        self._header_summary: str | None = None
        self._first_thinking_line: str = ""
        self._first_thinking_line_final = False
        if kind == "thinking" and thinking_text:
            self._first_thinking_line, self._first_thinking_line_final = (
                _extract_first_thinking_line(thinking_text)
            )
        self._last_detail_html: str | None = None
        self._detail_dirty = False
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(_STREAM_RENDER_INTERVAL_MS)
        self._detail_timer.timeout.connect(self._on_detail_timer)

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
        if not delta:
            return
        self._thinking_text += delta
        if not self._first_thinking_line_final:
            self._first_thinking_line, self._first_thinking_line_final = (
                _extract_first_thinking_line(self._thinking_text)
            )
        self._refresh_header()
        if self._detail_widget is not None and self.toggle_btn.isChecked():
            self._detail_dirty = True
            if not self._detail_timer.isActive():
                self._detail_timer.start()

    def _on_detail_timer(self) -> None:
        if not self._detail_dirty:
            return
        self._detail_dirty = False
        if self._detail_widget is not None and self.toggle_btn.isChecked():
            self._render_detail()

    def flush_pending_render(self) -> None:
        if self._detail_timer.isActive():
            self._detail_timer.stop()
        if self._detail_dirty:
            self._detail_dirty = False
            if self._detail_widget is not None:
                self._render_detail()

    def cancel_pending_render(self) -> None:
        if self._detail_timer.isActive():
            self._detail_timer.stop()
        self._detail_dirty = False

    def update_activity(self, rec: ToolActivityRecord) -> None:
        self._activity = rec
        self._refresh_header()
        if self.toggle_btn.isChecked():
            self._render_detail()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._refresh_header()
        if self._detail_widget is not None:
            self.cancel_pending_render()
            self._last_detail_html = None
            self._render_detail()

    def _summary_text(self) -> str:
        if self.kind == "thinking":
            if self._first_thinking_line:
                return f"Thinking · {self._first_thinking_line}"
            return "Thinking"
        act = self._activity
        if act is None:
            return "Tool call"
        tool_text = sanitize_single_line(act.tool) or "Tool call"
        label_text = sanitize_single_line(act.label)
        err_single = sanitize_single_line(act.error) if act.error else ""
        headline = (
            label_text
            if (
                label_text
                and label_text != err_single
                and label_text.lower().startswith(tool_text.lower())
            )
            else tool_text
        )
        dur = _format_duration_ms(act.duration_ms)
        suffix = f" ({dur})" if dur else ""
        if act.status == "error":
            return f"{headline} · error{suffix}"
        if act.status == "running":
            return f"{headline}..."
        return f"{headline}{suffix}"

    def _refresh_header(self) -> None:
        t = self._theme
        checked = self.toggle_btn.isChecked()
        summary = self._summary_text()
        icon_key = (t.name, t.muted, round(current_ui_scale(), 2), checked)
        if icon_key == self._header_icon_key and summary == self._header_summary:
            return
        if icon_key != self._header_icon_key:
            self._header_icon_key = icon_key
            icon_name = "chevronDown" if checked else "chevronRight"
            self.toggle_btn.setIcon(render_icon(icon_name, t.muted, 10))
            self.toggle_btn.setStyleSheet("")
        if summary != self._header_summary:
            self._header_summary = summary
            self.toggle_btn.set_full_text(summary)

    def _apply_detail_html(self, html_doc: str) -> None:
        if self._detail_widget is None or html_doc == self._last_detail_html:
            return
        self._last_detail_html = html_doc
        self._detail_widget.setHtml(html_doc)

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
            self._apply_detail_html(html_doc)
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
        self._apply_detail_html("".join(sections))

    def _on_toggled(self, checked: bool) -> None:  # noqa: FBT001
        if checked:
            self.cancel_pending_render()
            self._render_detail()
            self._detail_host.show()
        else:
            self.flush_pending_render()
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
        self._summary_cache_key: tuple[str, str, float, bool, str] | None = None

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
        if not working:
            self.flush_pending_render()
        self._refresh_summary()

    def flush_pending_render(self) -> None:
        for w in self._step_widgets:
            w.flush_pending_render()

    def cancel_pending_render(self) -> None:
        for w in self._step_widgets:
            w.cancel_pending_render()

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

    def _find_running_step_index(self, rec: ToolActivityRecord) -> int | None:
        if rec.call_id:
            for idx in range(len(self._steps) - 1, -1, -1):
                step = self._steps[idx]
                if (
                    step["kind"] == "tool"
                    and step["activity"].status == "running"
                    and step["activity"].call_id == rec.call_id
                ):
                    return idx
        if rec.status == "running":
            return None
        match_idx: int | None = None
        for idx in range(len(self._steps) - 1, -1, -1):
            step = self._steps[idx]
            if (
                step["kind"] == "tool"
                and step["activity"].tool == rec.tool
                and step["activity"].status == "running"
            ):
                if step["activity"].label == rec.label:
                    return idx
                if match_idx is None:
                    match_idx = idx
        return match_idx

    def add_tool_activity(self, rec: ToolActivityRecord) -> None:
        if self._expanded and self._step_widgets and self._step_widgets[-1].kind == "thinking":
            self._step_widgets[-1].flush_pending_render()
        match_idx = self._find_running_step_index(rec)
        if match_idx is not None:
            self._steps[match_idx]["activity"] = rec
            if self._expanded and match_idx < len(self._step_widgets):
                self._step_widgets[match_idx].update_activity(rec)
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
                if isinstance(widget, _WorkStepItem):
                    widget.cancel_pending_render()
                widget.hide()
                widget.setParent(None)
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
            self.flush_pending_render()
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
        text = self._build_summary_text()
        key = (t.name, t.muted, round(current_ui_scale(), 2), self._expanded, text)
        if key == self._summary_cache_key:
            return
        self._summary_cache_key = key
        icon_name = "chevronDown" if self._expanded else "chevronRight"
        self.header_btn.setIcon(render_icon(icon_name, t.muted, 11))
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
        self._segment_widgets: list[_AutoHeightBrowser | _HorizontalTableBrowser] = []
        self._segment_kinds: list[str] = []
        self._segment_htmls: list[str | None] = []
        self._wide_table_widgets: list[_HorizontalTableBrowser] = []
        self._browser_html: str | None = None
        self._render_pending = False
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(_STREAM_RENDER_INTERVAL_MS)
        self._render_timer.timeout.connect(self._on_render_timer)

        self.set_theme(theme)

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
        self.cancel_pending_render()
        self._browser_html = None
        self._segment_htmls = [None] * len(self._segment_widgets)
        self._sync_html()

    def _dispose_segment_widget(self, widget: QWidget) -> None:
        self._body_layout.removeWidget(widget)
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()

    def _make_segment_widget(self, kind: str) -> _AutoHeightBrowser | _HorizontalTableBrowser:
        widget: _AutoHeightBrowser | _HorizontalTableBrowser = (
            _HorizontalTableBrowser(self._bubble)
            if kind == "wide_table"
            else _AutoHeightBrowser(self._bubble)
        )
        widget.anchorClicked.connect(self.link_clicked.emit)
        return widget

    def _clear_extra_segments(self) -> None:
        for w in self._segment_widgets:
            self._dispose_segment_widget(w)
        self._segment_widgets.clear()
        self._segment_kinds.clear()
        self._segment_htmls.clear()
        self._wide_table_widgets.clear()

    def _sync_extra_segments(self, extra_specs: list[tuple[str, str]]) -> None:
        for idx, (kind, chunk_html) in enumerate(extra_specs):
            if idx < len(self._segment_widgets):
                if self._segment_kinds[idx] == kind:
                    if self._segment_htmls[idx] != chunk_html:
                        self._segment_widgets[idx].setHtml(chunk_html)
                        self._segment_htmls[idx] = chunk_html
                    continue
                old_w = self._segment_widgets[idx]
                layout_idx = self._body_layout.indexOf(old_w)
                self._dispose_segment_widget(old_w)
                new_w = self._make_segment_widget(kind)
                new_w.setHtml(chunk_html)
                if layout_idx >= 0:
                    self._body_layout.insertWidget(layout_idx, new_w)
                else:
                    self._body_layout.addWidget(new_w)
                self._segment_widgets[idx] = new_w
                self._segment_kinds[idx] = kind
                self._segment_htmls[idx] = chunk_html
            else:
                new_w = self._make_segment_widget(kind)
                new_w.setHtml(chunk_html)
                self._body_layout.addWidget(new_w)
                self._segment_widgets.append(new_w)
                self._segment_kinds.append(kind)
                self._segment_htmls.append(chunk_html)
        while len(self._segment_widgets) > len(extra_specs):
            old_w = self._segment_widgets.pop()
            self._segment_kinds.pop()
            self._segment_htmls.pop()
            self._dispose_segment_widget(old_w)
        self._wide_table_widgets = [
            w for w in self._segment_widgets if isinstance(w, _HorizontalTableBrowser)
        ]

    def _sync_html(self) -> None:
        has_text = bool(self._text and self._text.strip())
        if not has_text:
            self._clear_extra_segments()
            if not self.browser.isHidden():
                self.browser.setVisible(False)
            self._browser_html = None
            return
        segments = render_markdown_segments(self._text, self._theme)
        if not segments:
            self._clear_extra_segments()
            if not self.browser.isHidden():
                self.browser.setVisible(False)
            self._browser_html = None
            return
        if segments[0][0] == "html":
            primary_html = segments[0][1]
            extra_specs = segments[1:]
            if self.browser.isHidden():
                self.browser.setVisible(True)
            if self._browser_html != primary_html:
                self.browser.setHtml(primary_html)
                self._browser_html = primary_html
        else:
            extra_specs = segments
            if not self.browser.isHidden():
                self.browser.setVisible(False)
            self._browser_html = None
        self._sync_extra_segments(extra_specs)

    def _on_render_timer(self) -> None:
        if not self._render_pending:
            return
        self._render_pending = False
        self._sync_html()

    def flush_pending_render(self) -> None:
        if self._render_timer.isActive():
            self._render_timer.stop()
        if self._render_pending:
            self._render_pending = False
            self._sync_html()

    def cancel_pending_render(self) -> None:
        if self._render_timer.isActive():
            self._render_timer.stop()
        self._render_pending = False

    def set_text(self, text: str) -> None:
        self.cancel_pending_render()
        self._text = text
        self._sync_html()

    def append_text(self, delta: str) -> None:
        if not delta:
            return
        self._text += delta
        self._render_pending = True
        if not self._render_timer.isActive():
            self._render_timer.start()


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
