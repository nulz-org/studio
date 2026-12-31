"""Offscreen PySide6 regression tests for throttled agent chat streaming and widget reuse."""

from __future__ import annotations

import time

import pytest

from nulz import cli
from nulz.agent.types import AgentEvent, ChatMessage, ToolActivityRecord
from nulz.qt_ui.agent import chat_feed_items, install_agent_plugin
from nulz.qt_ui.agent.chat_feed_items import (
    _MessageBubble,
    _QuestionSummaryCard,
    _WorkGroupWidget,
    _WorkStepItem,
)
from nulz.qt_ui.agent.chat_widgets import _AutoHeightBrowser, _HorizontalTableBrowser
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import DARK_THEME, DAY_THEME
from qt_tests._qt_mcp_helpers import ensure_qt_app


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qt_app("pytest-qt-agent-streaming-perf")


def _wait_qt(qt_app, duration_s: float) -> None:
    deadline = time.monotonic() + duration_s
    while time.monotonic() < deadline:
        qt_app.processEvents()
        time.sleep(0.005)
    qt_app.processEvents()


def _make_wide_table_rows(row_count: int) -> str:
    header = (
        "| RPM \\ BFS% | 6.25 | 12.5 | 18.75 | 25 | 31.25 | 37.5 | 43.75 |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
    )
    rows = [
        f"| {400 + i * 200} | {i} | {-i} | {i + 1} | {-i - 1} | 0 | 1 | -1 |"
        for i in range(row_count)
    ]
    return header + "\n".join(rows)


def _bubble_plain_text(bubble: _MessageBubble) -> str:
    parts: list[str] = []
    if not bubble.browser.isHidden():
        parts.append(bubble.browser.toPlainText().strip())
    parts.extend(seg.toPlainText().strip() for seg in bubble._segment_widgets)
    return "\n".join(p for p in parts if p)


def _make_dock(qt_app, tmp_path):
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    agent_plugin = install_agent_plugin(
        window,
        config_dir=tmp_path / "mcp_cfg",
        auto_start=False,
        write_runtime_file=False,
    )
    qt_app.processEvents()
    return window, agent_plugin.chat_dock


def test_message_bubble_coalesces_bursts_and_bounds_render_rate(qt_app, monkeypatch):
    render_calls = 0
    orig_render = chat_feed_items.render_markdown_segments

    def _counting_render(*args, **kwargs):
        nonlocal render_calls
        render_calls += 1
        return orig_render(*args, **kwargs)

    monkeypatch.setattr(chat_feed_items, "render_markdown_segments", _counting_render)

    bubble = _MessageBubble("assistant", "", theme=DARK_THEME)
    try:
        assert render_calls == 0

        # Synchronous burst of 200 deltas must coalesce into a single deferred render.
        burst_tokens = [f"tok{i} " for i in range(200)]
        for tok in burst_tokens:
            bubble.append_text(tok)
        assert render_calls == 0
        assert bubble._render_timer.isActive()

        bubble.flush_pending_render()
        assert render_calls == 1
        assert not bubble._render_timer.isActive()

        # Sustained streaming over ~320 ms must stay strictly bounded at <= 20 Hz.
        render_calls = 0
        streamed_parts: list[str] = []
        t0 = time.monotonic()
        idx = 0
        while (time.monotonic() - t0) < 0.32:
            chunk = f"word{idx} "
            streamed_parts.append(chunk)
            bubble.append_text(chunk)
            idx += 1
            qt_app.processEvents()
            time.sleep(0.005)
        elapsed = time.monotonic() - t0
        assert idx >= 30
        assert render_calls >= 2, (
            f"expected progressive throttled renders during 320 ms stream, got {render_calls}"
        )
        rate_hz = render_calls / max(elapsed, 0.001)
        assert rate_hz <= 20.0, f"streaming render rate exceeded 20 Hz: {rate_hz:.1f} Hz"

        # Wait for trailing timer flush and verify full content parity with one-shot set_text.
        _wait_qt(qt_app, 0.12)
        full_text = "".join(burst_tokens) + "".join(streamed_parts)
        assert bubble.raw_text == full_text
        expected = _MessageBubble("assistant", full_text, theme=DARK_THEME)
        try:
            assert _bubble_plain_text(bubble) == _bubble_plain_text(expected)
        finally:
            expected.deleteLater()
    finally:
        bubble.cancel_pending_render()
        bubble.deleteLater()


def test_message_bubble_reuses_segment_widgets_skips_unchanged_sethtml_and_refreshes_theme(
    qt_app, monkeypatch
):
    intro = "### Diagnostic summary\n\nInspecting **Map 1** table:"
    table_v1 = _make_wide_table_rows(2)
    table_v2 = _make_wide_table_rows(4)
    tail_v1 = "Initial finding: idle trim stable."
    tail_v2 = "Initial finding: idle trim stable.\n\nFollow-up: check 800 RPM cell."

    bubble = _MessageBubble("assistant", f"{intro}\n\n{table_v1}\n\n{tail_v1}", theme=DARK_THEME)
    try:
        assert not bubble.browser.isHidden()
        assert len(bubble._segment_widgets) == 2
        assert len(bubble._wide_table_widgets) == 1
        primary_browser = bubble.browser
        table_widget = bubble._segment_widgets[0]
        tail_widget = bubble._segment_widgets[1]
        assert isinstance(table_widget, _HorizontalTableBrowser)
        assert isinstance(tail_widget, _AutoHeightBrowser)

        counts = {"primary": 0, "table": 0, "tail": 0}
        orig_primary = primary_browser.setHtml
        orig_table = table_widget.setHtml
        orig_tail = tail_widget.setHtml

        def _spy_primary(text: str) -> None:
            counts["primary"] += 1
            orig_primary(text)

        def _spy_table(text: str) -> None:
            counts["table"] += 1
            orig_table(text)

        def _spy_tail(text: str) -> None:
            counts["tail"] += 1
            orig_tail(text)

        monkeypatch.setattr(primary_browser, "setHtml", _spy_primary)
        monkeypatch.setattr(table_widget, "setHtml", _spy_table)
        monkeypatch.setattr(tail_widget, "setHtml", _spy_tail)

        # 1. Updating only the trailing paragraph skips setHtml on intro & table and reuses widgets.
        bubble.append_text("\n\nFollow-up: check 800 RPM cell.")
        bubble.flush_pending_render()
        assert bubble.browser is primary_browser
        assert bubble._segment_widgets[0] is table_widget
        assert bubble._segment_widgets[1] is tail_widget
        assert counts == {"primary": 0, "table": 0, "tail": 1}

        # 2. Growing the table keeps the same table widget and skips unchanged intro & tail.
        bubble.set_text(f"{intro}\n\n{table_v2}\n\n{tail_v2}")
        assert bubble.browser is primary_browser
        assert bubble._segment_widgets[0] is table_widget
        assert bubble._segment_widgets[1] is tail_widget
        assert counts == {"primary": 0, "table": 1, "tail": 1}

        # 3. Switching theme invalidates HTML caches and refreshes every segment in place.
        bubble.set_theme(DAY_THEME)
        assert bubble.browser is primary_browser
        assert bubble._segment_widgets[0] is table_widget
        assert bubble._segment_widgets[1] is tail_widget
        assert counts == {"primary": 1, "table": 2, "tail": 2}
        assert DAY_THEME.text in (bubble._browser_html or "")
        assert DAY_THEME.text in (bubble._segment_htmls[0] or "")
        assert DAY_THEME.text in (bubble._segment_htmls[1] or "")

        # 4. Leading wide_table hides primary slot without destroying it;
        # restoring leading text reuses both widgets.
        bubble.set_text(table_v2)
        assert bubble.browser.isHidden()
        assert bubble._segment_widgets == [table_widget]
        bubble.set_text(f"{intro}\n\n{table_v2}\n\n{tail_v2}")
        assert not bubble.browser.isHidden()
        assert bubble.browser is primary_browser
        assert bubble._segment_widgets[0] is table_widget
        assert len(bubble._wide_table_widgets) == 1

        # 5. In-place segment kind replacement (html -> wide_table -> html) preserves layout order.
        second_table_hdr = "| C1 | C2 | C3 | C4 | C5 |"
        second_table_body = (
            "\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |\n\nOutro note."
        )
        bubble.set_text(f"{intro}\n\n{table_v2}\n\n{second_table_hdr}")
        assert bubble.browser is primary_browser
        assert bubble._segment_widgets[0] is table_widget
        assert isinstance(bubble._segment_widgets[1], _AutoHeightBrowser)
        bubble.append_text(second_table_body)
        bubble.flush_pending_render()
        assert bubble.browser is primary_browser
        assert bubble._segment_widgets[0] is table_widget
        assert isinstance(bubble._segment_widgets[1], _HorizontalTableBrowser)
        assert isinstance(bubble._segment_widgets[2], _AutoHeightBrowser)
        assert bubble._wide_table_widgets == [table_widget, bubble._segment_widgets[1]]
        layout_widgets = [
            w
            for i in range(bubble._body_layout.count())
            if (item := bubble._body_layout.itemAt(i)) is not None
            and (w := item.widget()) is not None
        ]
        assert layout_widgets == [
            bubble.browser,
            bubble._segment_widgets[0],
            bubble._segment_widgets[1],
            bubble._segment_widgets[2],
        ]

        # 6. Final content matches a fresh bubble constructed in one shot.
        fresh = _MessageBubble("assistant", bubble.raw_text, theme=DAY_THEME)
        try:
            assert _bubble_plain_text(bubble) == _bubble_plain_text(fresh)
        finally:
            fresh.deleteLater()
    finally:
        bubble.cancel_pending_render()
        bubble.deleteLater()


def test_thinking_delta_caches_icons_and_throttles_expanded_detail(qt_app, monkeypatch):
    icon_calls: list[tuple[str, str, int]] = []
    orig_render_icon = chat_feed_items.render_icon

    def _spy_render_icon(name: str, color: str, size: int = 16):
        icon_calls.append((name, color, size))
        return orig_render_icon(name, color, size)

    monkeypatch.setattr(chat_feed_items, "render_icon", _spy_render_icon)

    wg = _WorkGroupWidget(working=True, theme=DARK_THEME)
    try:
        header_qss_calls = 0
        orig_wg_qss = wg.header_btn.setStyleSheet

        def _spy_wg_qss(css: str) -> None:
            nonlocal header_qss_calls
            header_qss_calls += 1
            orig_wg_qss(css)

        monkeypatch.setattr(wg.header_btn, "setStyleSheet", _spy_wg_qss)

        # First thinking token transitions summary to "Thinking...".
        wg.append_thinking("Inspecting fuel trim")
        icon_calls.clear()
        header_qss_calls = 0

        # Subsequent thinking tokens with unchanged summary/theme must not re-render icons or QSS.
        for i in range(50):
            wg.append_thinking(f"\nline {i}")
        assert icon_calls == []
        assert header_qss_calls == 0

        # Expand group and step to inspect live expanded thinking throttling.
        wg.header_btn.setChecked(True)
        assert len(wg._step_widgets) == 1
        step = wg._step_widgets[0]
        assert isinstance(step, _WorkStepItem)
        step.toggle_btn.setChecked(True)
        assert step._detail_widget is not None

        step_qss_calls = 0
        orig_step_qss = step.toggle_btn.setStyleSheet

        def _spy_step_qss(css: str) -> None:
            nonlocal step_qss_calls
            step_qss_calls += 1
            orig_step_qss(css)

        monkeypatch.setattr(step.toggle_btn, "setStyleSheet", _spy_step_qss)

        detail_html_calls = 0
        orig_detail_html = step._detail_widget.setHtml

        def _spy_detail_html(text: str) -> None:
            nonlocal detail_html_calls
            detail_html_calls += 1
            orig_detail_html(text)

        monkeypatch.setattr(step._detail_widget, "setHtml", _spy_detail_html)

        icon_calls.clear()
        header_qss_calls = 0
        for i in range(40):
            wg.append_thinking(f"\nexpanded detail {i}")

        # No icon/QSS churn and no synchronous detail rebuild during burst.
        assert icon_calls == []
        assert header_qss_calls == 0
        assert step_qss_calls == 0
        assert detail_html_calls == 0
        assert step._detail_timer.isActive()

        # Collapsing step flushes the deferred detail cleanly.
        step.toggle_btn.setChecked(False)
        assert not step._detail_timer.isActive()
        assert detail_html_calls == 1
        assert "expanded detail 39" in step._detail_widget.toPlainText()

        # Re-expand and stream over ~320 ms: detail timer fires progressively and stays <= 20 Hz.
        step.toggle_btn.setChecked(True)
        detail_html_calls = 0
        t0 = time.monotonic()
        chunk_idx = 0
        while (time.monotonic() - t0) < 0.32:
            wg.append_thinking(f"\nstreamed thought {chunk_idx}")
            chunk_idx += 1
            qt_app.processEvents()
            time.sleep(0.005)
        elapsed = time.monotonic() - t0
        assert chunk_idx >= 30
        assert detail_html_calls >= 2, (
            f"expected progressive expanded thinking renders, got {detail_html_calls}"
        )
        detail_rate_hz = detail_html_calls / max(elapsed, 0.001)
        assert detail_rate_hz <= 20.0, (
            f"expanded thinking render rate exceeded 20 Hz: {detail_rate_hz:.1f} Hz"
        )
        _wait_qt(qt_app, 0.12)
        assert f"streamed thought {chunk_idx - 1}" in step._detail_widget.toPlainText()

        # Turn completion (set_working(False)) flushes any remaining deferred thinking detail.
        detail_html_calls = 0
        wg.append_thinking("\nfinal thought before answer")
        assert detail_html_calls == 0
        assert step._detail_timer.isActive()
        wg.set_working(False)
        assert not step._detail_timer.isActive()
        assert detail_html_calls == 1
        assert "final thought before answer" in step._detail_widget.toPlainText()

        # Theme switch must bypass cache and refresh both group and step icons/styles and detail.
        icon_calls.clear()
        header_qss_calls = 0
        step_qss_calls = 0
        detail_html_calls = 0
        wg.set_theme(DAY_THEME)
        assert any(color == DAY_THEME.muted for _name, color, _sz in icon_calls)
        assert header_qss_calls == 1
        assert step_qss_calls == 1
        assert detail_html_calls == 1
        assert DAY_THEME.muted in (step._last_detail_html or "")
    finally:
        wg.cancel_pending_render()
        wg.deleteLater()


def test_chat_dock_streaming_lifecycle_interleaved_tools_questions_errors_and_reload(
    qt_app, tmp_path, monkeypatch
):
    window, dock = _make_dock(qt_app, tmp_path)
    try:
        sid = dock.agent.active_session_id
        # 1. Interleaved: text_delta -> tool_activity -> text_delta -> message_added.
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "running"})
        )
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "Checking "})
        )
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "ROM map..."})
        )
        first_bubble = dock._active_text_bubble
        assert first_bubble is not None
        assert first_bubble._render_timer.isActive()

        # tool_activity detaches first_bubble -> must flush its pending text immediately.
        dock._handle_agent_event(
            AgentEvent(
                kind="tool_activity",
                session_id=sid,
                payload=ToolActivityRecord(
                    tool="read_rom_table", label="read", status="running"
                ).to_dict(),
            )
        )
        assert not first_bubble._render_timer.isActive()
        assert _bubble_plain_text(first_bubble) == "Checking ROM map..."

        dock._handle_agent_event(
            AgentEvent(
                kind="tool_activity",
                session_id=sid,
                payload=ToolActivityRecord(
                    tool="read_rom_table", label="read", status="done", duration_ms=12
                ).to_dict(),
            )
        )
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "Table looks clean."})
        )
        second_bubble = dock._active_text_bubble
        assert second_bubble is not None and second_bubble is not first_bubble
        assert second_bubble._render_timer.isActive()

        # Verify _clear_active_turn_widgets cancels the timer without an extra render.
        stale_syncs = 0
        orig_sync = second_bubble._sync_html

        def _spy_sync() -> None:
            nonlocal stale_syncs
            stale_syncs += 1
            orig_sync()

        monkeypatch.setattr(second_bubble, "_sync_html", _spy_sync)

        final_msg = ChatMessage(
            id="m-interleaved",
            role="assistant",
            text="Checking ROM map...\n\nTable looks clean.",
            parts=(
                {"type": "text", "text": "Checking ROM map..."},
                {
                    "type": "tool",
                    "activity": ToolActivityRecord(
                        tool="read_rom_table", label="read", status="done", duration_ms=12
                    ).to_dict(),
                },
                {"type": "text", "text": "Table looks clean."},
            ),
        )
        dock._handle_agent_event(
            AgentEvent(kind="message_added", session_id=sid, payload=final_msg.to_dict())
        )
        assert not second_bubble._render_timer.isActive()
        assert stale_syncs == 0
        _wait_qt(qt_app, 0.1)
        assert stale_syncs == 0

        feed_widgets = [
            dock._feed_layout.itemAt(i).widget()
            for i in range(dock._feed_layout.count())
            if dock._feed_layout.itemAt(i).widget() is not None
        ]
        bubbles = [w for w in feed_widgets if isinstance(w, _MessageBubble)]
        assert [_bubble_plain_text(b) for b in bubbles] == [
            "Checking ROM map...",
            "Table looks clean.",
        ]
        assert any(isinstance(w, _WorkGroupWidget) for w in feed_widgets)

        # 2. Question prompt flow: waiting_question & question_resolved flush pending text.
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "running"})
        )
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "Choose step size."})
        )
        q_bubble = dock._active_text_bubble
        assert q_bubble is not None and q_bubble._render_timer.isActive()
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "waiting_question"})
        )
        assert not q_bubble._render_timer.isActive()
        assert _bubble_plain_text(q_bubble) == "Choose step size."

        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": " Waiting..."})
        )
        assert q_bubble._render_timer.isActive()
        dock._handle_agent_event(
            AgentEvent(
                kind="question_resolved",
                session_id=sid,
                payload={
                    "request_id": "q-1",
                    "qa": {
                        "title": "Step",
                        "cancelled": False,
                        "items": [{"header": "Step", "question": "Size?", "answer": "-1 deg"}],
                    },
                },
            )
        )
        assert not q_bubble._render_timer.isActive()
        assert _bubble_plain_text(q_bubble) == "Choose step size. Waiting..."
        assert dock._active_text_bubble is None
        assert any(
            isinstance(dock._feed_layout.itemAt(i).widget(), _QuestionSummaryCard)
            for i in range(dock._feed_layout.count())
        )

        # 3. Turn ending without message_added flushes on status -> idle and status -> error.
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "Stopped mid-turn."})
        )
        idle_bubble = dock._active_text_bubble
        assert idle_bubble is not None and idle_bubble._render_timer.isActive()
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "idle"})
        )
        assert not idle_bubble._render_timer.isActive()
        assert _bubble_plain_text(idle_bubble) == "Stopped mid-turn."

        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": " Before error."})
        )
        assert idle_bubble._render_timer.isActive()
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "error"})
        )
        assert not idle_bubble._render_timer.isActive()
        assert _bubble_plain_text(idle_bubble) == "Stopped mid-turn. Before error."

        # 4. Error event cancels pending timers before deleteLater without an extra render.
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": " Aborted text"})
        )
        aborted_bubble = dock._active_text_bubble
        assert aborted_bubble is not None and aborted_bubble._render_timer.isActive()
        aborted_syncs = 0
        orig_aborted_sync = aborted_bubble._sync_html

        def _spy_aborted_sync() -> None:
            nonlocal aborted_syncs
            aborted_syncs += 1
            orig_aborted_sync()

        monkeypatch.setattr(aborted_bubble, "_sync_html", _spy_aborted_sync)
        dock._handle_agent_event(
            AgentEvent(kind="error", session_id=sid, payload={"error": "Engine disconnected"})
        )
        assert not aborted_bubble._render_timer.isActive()
        assert aborted_syncs == 0
        _wait_qt(qt_app, 0.1)
        assert aborted_syncs == 0

        # 5. reload_active_session_view cancels pending timers before deleteLater.
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "running"})
        )
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "Transient draft"})
        )
        reload_bubble = dock._active_text_bubble
        assert reload_bubble is not None and reload_bubble._render_timer.isActive()
        reload_syncs = 0
        orig_reload_sync = reload_bubble._sync_html

        def _spy_reload_sync() -> None:
            nonlocal reload_syncs
            reload_syncs += 1
            orig_reload_sync()

        monkeypatch.setattr(reload_bubble, "_sync_html", _spy_reload_sync)
        dock.reload_active_session_view()
        assert not reload_bubble._render_timer.isActive()
        assert reload_bubble.isHidden()
        assert reload_bubble.parent() is None
        assert reload_syncs == 0
        _wait_qt(qt_app, 0.1)
        assert reload_syncs == 0

        # 6. Theme switch mid-stream refreshes both pending bubble text and expanded thinking.
        dock._handle_agent_event(
            AgentEvent(kind="status", session_id=sid, payload={"status": "running"})
        )
        dock._handle_agent_event(
            AgentEvent(kind="thinking_delta", session_id=sid, payload={"delta": "Checking boost"})
        )
        wg = dock._active_work_group
        assert wg is not None
        wg.header_btn.setChecked(True)
        step = wg._step_widgets[0]
        step.toggle_btn.setChecked(True)
        dock._handle_agent_event(
            AgentEvent(kind="thinking_delta", session_id=sid, payload={"delta": "\nmore detail"})
        )
        assert step._detail_timer.isActive()
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": "Live reply text."})
        )
        # Transitioning to text_delta marks work group idle and flushes expanded thinking detail.
        assert not step._detail_timer.isActive()
        assert step._detail_widget is not None
        assert "more detail" in step._detail_widget.toPlainText()
        live_bubble = dock._active_text_bubble
        assert live_bubble is not None and live_bubble._render_timer.isActive()
        dock.set_theme(DAY_THEME)
        assert not live_bubble._render_timer.isActive()
        assert _bubble_plain_text(live_bubble) == "Live reply text."
        assert DAY_THEME.text in (live_bubble._browser_html or "")
        assert DAY_THEME.muted in (step._last_detail_html or "")

        # 7. Live ui_scale change with unchanged theme.name invalidates bubble & thinking caches.
        window.apply_theme_name("dark", ui_scale=1.0)
        qt_app.processEvents()
        icon_renders = 0
        orig_icon = chat_feed_items.render_icon

        def _count_icons(name: str, color: str, size: int = 16):
            nonlocal icon_renders
            icon_renders += 1
            return orig_icon(name, color, size)

        monkeypatch.setattr(chat_feed_items, "render_icon", _count_icons)
        try:
            assert "font-size:12px" in (live_bubble._browser_html or "")
            window.apply_theme_name("dark", ui_scale=1.25)
            qt_app.processEvents()
            assert "font-size:15px" in (live_bubble._browser_html or "")
            assert icon_renders >= 2
        finally:
            window.apply_theme_name("dark", ui_scale=1.0)
            qt_app.processEvents()
        assert "font-size:12px" in (live_bubble._browser_html or "")

        # 8. shutdown() suppresses already-queued QueuedConnection events and stops timers.
        dock._handle_agent_event(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": " before"})
        )
        assert live_bubble._render_timer.isActive()
        text_before_shutdown = live_bubble.raw_text
        dock._on_agent_event_from_thread(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": " AFTER_SHUTDOWN"})
        )
        dock.shutdown()
        dock._on_agent_event_from_thread(
            AgentEvent(kind="text_delta", session_id=sid, payload={"delta": " LATE_EVENT"})
        )
        _wait_qt(qt_app, 0.12)
        assert not live_bubble._render_timer.isActive()
        assert live_bubble.raw_text == text_before_shutdown
        assert dock._active_text_bubble is None
        assert dock._active_work_group is None
    finally:
        if not window.closed:
            window.shutdown()
