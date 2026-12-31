"""Offscreen PySide6 regression tests for agent settings persistence, chat layout, and scaling."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QImage

from nulz import cli
from nulz.agent import ResolvedBinary
from nulz.agent.types import (
    AgentEvent,
    ChatMessage,
    ModelCatalog,
    ModelOption,
    ToolActivityRecord,
)
from nulz.qt_ui.agent import AgentSettingsDialog, chat_feed_items, install_agent_plugin
from nulz.qt_ui.agent.agreements_dialog import AgreementsDialog
from nulz.qt_ui.agent.chat_dock import (
    _MessageBubble,
    _QuestionSummaryCard,
    _WorkGroupWidget,
)
from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog
from nulz.qt_ui.icons import (
    build_icns_bytes,
    build_ico_bytes,
    render_app_icon,
    render_app_icon_png,
)
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.qt_ui.theme import DARK_THEME, current_ui_scale, scaled_px
from nulz.qt_ui.widgets.note import NoteWidgetCard, encode_qimage_to_note_entry
from nulz.settings import AgentSettings
from nulz.workspace import TabSpec, WidgetSpec, Workspace
from qt_tests._qt_mcp_helpers import create_synthetic_rom_and_pack, ensure_qt_app


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qt_app("pytest-qt-mcp-settings")


@pytest.mark.parametrize(("platform", "offset"), [("win32", 1), ("darwin", 0), ("linux", 0)])
def test_chat_bubble_vertical_padding(qt_app, monkeypatch, platform, offset):
    monkeypatch.setattr(chat_feed_items, "sys", SimpleNamespace(platform=platform))
    bubble = _MessageBubble("user", "ping")
    try:
        for text in ("ping", "First line\nSecond line"):
            bubble.set_text(text)
            bubble.set_theme(DARK_THEME)
            margins = bubble._body_layout.contentsMargins()
            assert margins.top() == scaled_px(7) - scaled_px(offset)
            assert margins.bottom() == scaled_px(6) + scaled_px(offset)
    finally:
        bubble.deleteLater()


def test_settings_persistence_provider_model_isolation_rom_autoload_and_smart_scroll(
    qt_app, tmp_path
):
    """MCP/agent settings persist cleanly, engine switch resets model, and smart scroll works."""
    settings_file = tmp_path / "persist_settings.json"
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(settings_file),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        rom_plugin = install_rom_plugin(window)
        pack_path, stock_rom = create_synthetic_rom_and_pack(tmp_path, prefix="persist")
        rom_plugin.load_definition_pack(pack_path, persist=True)
        rom_plugin.open_rom(stock_rom)
        assert rom_plugin.session is not None

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg_persist",
            auto_start=False,
            write_runtime_file=False,
        )

        # 1. Switching provider in AgentSettingsDialog must not carry previous saved model.
        def _fake_loader(eng: str, _bin: str) -> ModelCatalog:
            if eng == "antigravity":
                return ModelCatalog(
                    engine="antigravity",
                    models=(ModelOption(id="gemini-4-neon", name="Gemini 4 Neon"),),
                    default_model="gemini-4-neon",
                )
            return ModelCatalog(
                engine="codex",
                models=(ModelOption(id="gpt-5-codex", name="GPT-5 Codex", context_window=272000),),
                default_model="gpt-5-codex",
            )

        initial_cfg = AgentSettings(
            engine="antigravity",
            model="gemini-4-neon",
            effort="high",
            mcp_port=47911,
            mcp_auto_start=False,
            mcp_scope="dashboard_only",
        )
        dlg = AgentSettingsDialog(initial_cfg, on_load_models=_fake_loader, parent=window)
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and dlg.model_combo.findData("gemini-4-neon") < 0:
                qt_app.processEvents()
                time.sleep(0.01)
            dlg.engine_combo.setCurrentIndex(dlg.engine_combo.findData("codex"))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and dlg.model_combo.findData("gpt-5-codex") < 0:
                qt_app.processEvents()
                time.sleep(0.01)
            # Antigravity model must not leak into Codex model list!
            assert dlg.model_combo.findData("gemini-4-neon") == -1
            assert dlg.model_combo.currentData() == "gpt-5-codex"
            dlg._on_save()
            saved = dlg.result_settings()
            assert saved is not None
            assert saved.engine == "codex"
            assert saved.model == "gpt-5-codex"
            assert saved.mcp_port == 47911
            assert saved.mcp_auto_start is False
            assert saved.mcp_scope == "dashboard_only"
            window.controller.store_settings(agent=saved)
            window.controller.flush_settings()
        finally:
            dlg.close()

        # 2. Smart scroll & no empty text bubble during thinking
        dock = agent_plugin.chat_dock
        dock_sid = dock.agent.active_session_id
        dock._handle_agent_event(
            AgentEvent(
                kind="status",
                session_id=dock_sid,
                payload={"status": "running", "detail": "Thinking"},
            )
        )
        dock._handle_agent_event(
            AgentEvent(
                kind="thinking_delta",
                session_id=dock_sid,
                payload={"delta": "Inspecting telemetry"},
            )
        )
        assert dock._active_work_group is not None
        assert dock._active_text_bubble is None  # No empty text bubble while thinking!
        assert dock._follow_bottom is True
        dock._set_follow_bottom(False)
        assert dock._follow_bottom is False
        dock.show_latest()
        assert dock._follow_bottom is True
        # Compact control is a flat link button; Send/Stop button is compact 40x64
        assert dock.compact_btn.objectName() == "AgentLinkBtn"
        assert dock.send_btn.width() == 40 and dock.send_btn.height() == 64
        assert dock.activity_banner.isHidden()
        assert dock._active_work_group.header_btn.styleSheet() == ""
        # Native QToolBar controls share QActions with the menubar
        assert window.connect_btn is not None
        assert window.connect_btn.defaultAction() is window.act_connect
        assert window.connect_btn.height() >= 22
        # ROM dock Search & Mod filter share exact 26px height
        assert (
            rom_plugin.tree_dock.search_input.height()
            == rom_plugin.tree_dock.modified_only_btn.height()
            == 26
        )

        # Note widget card: preview GFM + embedded image + inline edit mode + WidgetEditorDialog
        test_img = QImage(32, 24, QImage.Format.Format_ARGB32)
        test_img.fill(0xFF2288CC)
        img_entry = encode_qimage_to_note_entry(test_img, name="demo.png")
        assert img_entry is not None
        note_spec = WidgetSpec(
            id="w-note-1",
            type="note",
            title="Tuning Notes",
            ids=(),
            x=0,
            y=0,
            w=8,
            h=6,
            options={
                "markdown": "# Test\n\n| K | V |\n|---|---|\n| rpm | 700 |",
                "images": [img_entry],
            },
        )
        note_card = NoteWidgetCard(note_spec, parent=window)
        try:
            assert note_card.viewer.document().indentWidth() == 16.0
            assert "<table" in note_card.viewer.toHtml()
            assert "note-img://" in note_card.viewer.toHtml()
            note_card.set_edit_mode(True)
            assert note_card.is_editing is True
            note_card.editor.setPlainText("## Updated\n- [ ] First check\n- [x] Ready")
            note_card.set_edit_mode(False)
            assert note_card.is_editing is False
            assert (
                note_card.spec.options["markdown"] == "## Updated\n- [ ] First check\n- [x] Ready"
            )
            assert 'href="note-task:0"' in note_card.viewer.toHtml()
            # Clicking interactive task checkbox toggles [ ] -> [x] and persists in spec.options
            note_card._on_link_clicked(QUrl("note-task:0"))
            assert "- [x] First check" in note_card.spec.options["markdown"]
            note_card._on_link_clicked(QUrl("note-task:0"))
            assert "- [ ] First check" in note_card.spec.options["markdown"]
        finally:
            note_card.close()

        # Regression: _WorkGroupWidget distinguishes Working vs Thinking and deduplicates tools,
        # _QuestionSummaryCard renders persisted Q&A, and AgreementsDialog updates agreements_btn.
        wg = _WorkGroupWidget(working=True, theme=window.theme, parent=window)
        try:
            wg.append_thinking("Analyzing load...")
            assert wg.header_btn.text() == "Thinking..."
            wg.add_tool_activity(
                ToolActivityRecord(tool="read_rom_table", label="read", status="running")
            )
            assert wg.header_btn.text().startswith("Working · 1 tool")
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="read_rom_table", label="read", status="done", duration_ms=15
                )
            )
            assert wg.header_btn.text() == "Working · 1 tool (15 ms)..."
            wg.append_thinking("Summarizing results...")
            assert wg.header_btn.text() == "Thinking · 1 tool (15 ms)..."
            wg.set_working(False)
            assert wg.header_btn.text() == "Worked · 1 tool (15 ms)"

            # Concise single-line ACP labels render cleanly and concurrent same-tool updates match.
            wg.header_btn.setChecked(True)
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="read_file",
                    label="read_file: a.py",
                    status="running",
                )
            )
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="read_file",
                    label="read_file: b.py",
                    status="running",
                )
            )
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="read_file",
                    label="read_file: a.py",
                    status="done",
                    duration_ms=42,
                    result_preview="contents of a",
                )
            )
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="run_command",
                    label="run_command: python3 -c 'print(1)'\nline2",
                    status="done",
                    duration_ms=130,
                    result_preview="1",
                )
            )
            # call_id matching updates a running step in place even when tool/label refine later.
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="other",
                    label="other",
                    status="running",
                    call_id="tc-refine-1",
                )
            )
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="run_command",
                    label="run_command: pytest -q",
                    status="running",
                    call_id="tc-refine-1",
                )
            )
            wg.add_tool_activity(
                ToolActivityRecord(
                    tool="run_command",
                    label="run_command: pytest -q",
                    status="done",
                    duration_ms=140,
                    result_preview="5 passed",
                    call_id="tc-refine-1",
                )
            )
            summaries = [w._summary_text() for w in wg._step_widgets]
            assert "read_file: a.py (42 ms)" in summaries
            assert "read_file: b.py..." in summaries
            assert "run_command: pytest -q (140 ms)" in summaries
            assert all(not s.startswith("other") for s in summaries)
            cmd_summary = next(s for s in summaries if "python3 -c" in s)
            assert "\n" not in cmd_summary
            assert "(130 ms)" in cmd_summary
        finally:
            wg.close()

        dock_p = agent_plugin.chat_dock
        qa_msg = ChatMessage(
            id="m-qa-1",
            role="assistant",
            text="Done.",
            parts=(
                {
                    "type": "question_answer",
                    "request_id": "q-1",
                    "title": "STFT Options",
                    "cancelled": False,
                    "items": [{"header": "Mode", "question": "Use abs?", "answer": "Yes"}],
                },
                {"type": "text", "text": "Done."},
            ),
        )
        dock_p._append_message(qa_msg)
        qt_app.processEvents()
        feed_widgets = [
            dock_p._feed_layout.itemAt(i).widget() for i in range(dock_p._feed_layout.count())
        ]
        assert any(isinstance(w, _QuestionSummaryCard) for w in feed_widgets)

        # AgreementsDialog CRUD + compact agreements_btn pill
        assert dock_p.agreements_btn.isHidden()
        agr_dlg = AgreementsDialog(agent_plugin.chat_agent, theme=window.theme, parent=window)
        try:
            agr_dlg.title_edit.setText("Lock Map 1")
            agr_dlg.detail_edit.setPlainText("Do not edit Map 1 tables.")
            agr_dlg._on_save()
            qt_app.processEvents()
            assert not dock_p.agreements_btn.isHidden()
            assert dock_p.agreements_btn.text() == "Agreements (1)"
        finally:
            agr_dlg.close()

        catalog = window.controller.catalog
        assert catalog is not None
        note_dlg = WidgetEditorDialog(
            widget=note_spec,
            catalog=catalog,
            widget_registry=window.widget_registry,
            colors={},
            theme=window.theme,
            parent=window,
        )
        try:
            assert note_dlg._current_type() == "note"
            note_dlg._on_save()
            assert note_dlg.result_spec is not None
            assert note_dlg.result_spec.type == "note"
            images_opt = note_dlg.result_spec.options["images"]
            assert isinstance(images_opt, list)
            assert len(images_opt) == 1
        finally:
            note_dlg.close()

        # Regression: 2D ROM card Fit toggle does not crash with AttributeError('with_options')
        first_2d = next(t for t in rom_plugin.session.definition.tables if t.type == "2D")
        spec_2d = rom_plugin.open_table_widget(first_2d.id)
        assert spec_2d is not None
        qt_app.processEvents()
        card_2d = next(
            (c for c in window.workspace_area.canvas.cards() if c.spec.id == spec_2d.id), None
        )
        assert card_2d is not None
        card_2d._on_fit_toggled(True)
        assert card_2d.spec.options.get("fit_to_card") is True

        # Regression (v12.9.0):
        # 1. status='running' before message_added(role='user') keeps user bubble ABOVE work group.
        dock_p.reload_active_session_view()
        qt_app.processEvents()
        dock_p_sid = dock_p.agent.active_session_id
        dock_p._handle_agent_event(
            AgentEvent(kind="status", session_id=dock_p_sid, payload={"status": "running"})
        )
        user_m = ChatMessage(id="msg-u-order", role="user", text="Какие mcp доступны?")
        dock_p._handle_agent_event(
            AgentEvent(kind="message_added", session_id=dock_p_sid, payload=user_m.to_dict())
        )
        qt_app.processEvents()
        widgets_now = [
            dock_p._feed_layout.itemAt(i).widget()
            for i in range(dock_p._feed_layout.count())
            if dock_p._feed_layout.itemAt(i).widget() is not None
        ]
        user_idx = next(
            i
            for i, w in enumerate(widgets_now)
            if isinstance(w, _MessageBubble) and w.role == "user"
        )
        wg_idx = next(i for i, w in enumerate(widgets_now) if isinstance(w, _WorkGroupWidget))
        assert user_idx < wg_idx, (
            f"user bubble ({user_idx}) must appear above work group ({wg_idx})"
        )

        # 2. Long assistant reply bubble must have zero internal vertical scroll range.
        window.dock_host.set_dock_visible("agent_chat", True)
        window.resize(1200, 760)
        window.show()
        qt_app.processEvents()
        long_md = (
            "Оценка таблицы `0x09A1A`.\n\n"
            "> **Контекст:** длинный блок цитаты с переносами строк и `inline_code`.\n\n"  # noqa: RUF001
            + "\n".join(
                f"### Раздел {i}\n"
                f"- Пункт A `{i}` с подробным описанием и формулой `x - 64`.\n"  # noqa: RUF001
                f"- Пункт B `{i}`."
                for i in range(1, 14)
            )
        )
        long_msg = ChatMessage(id="msg-a-long", role="assistant", text=long_md)
        dock_p._handle_agent_event(
            AgentEvent(kind="message_added", session_id=dock_p_sid, payload=long_msg.to_dict())
        )
        for _ in range(4):
            qt_app.processEvents()
        asst_bubbles = [
            w
            for i in range(dock_p._feed_layout.count())
            if isinstance((w := dock_p._feed_layout.itemAt(i).widget()), _MessageBubble)
            and w.role == "assistant"
        ]
        last_asst = asst_bubbles[-1]
        assert last_asst.browser.verticalScrollBar().maximum() == 0

        # 2b. Resizing chat dock across widths must not oscillate scroll range or leak scroll.
        range_events: list[tuple[int, int]] = []
        dock_p.scroll.verticalScrollBar().rangeChanged.connect(
            lambda lo, hi: range_events.append((lo, hi))
        )
        for test_w in (300, 331, 365, 416, 480):
            window.dock_host.set_dock_width("agent_chat", test_w)
            for _ in range(5):
                qt_app.processEvents()
            range_events.clear()
            vbar = dock_p.scroll.verticalScrollBar()
            if vbar.maximum() > 0:
                vbar.setValue(vbar.maximum() // 2)
            for _ in range(6):
                qt_app.processEvents()
            assert len(range_events) == 0, (
                f"scroll range oscillated at width={test_w}: {range_events}"
            )
            assert last_asst.browser.verticalScrollBar().maximum() == 0

        # 3. Inline ToolPermissionCard appears on permission_asked and clears on resolved.
        dock_p._handle_agent_event(
            AgentEvent(
                kind="permission_asked",
                session_id=dock_p_sid,
                payload={
                    "request_id": "perm-ui-1",
                    "tool_name": "ecal_bootstrap",
                    "server_name": "engine-calibration-kb",
                    "display_label": "engine-calibration-kb/ecal_bootstrap",
                    "arguments_preview": '{"mode":"compact"}',
                    "is_mcp": True,
                },
            )
        )
        qt_app.processEvents()
        assert dock_p._active_permission_card is not None
        assert not dock_p._inline_card_host.isHidden()
        assert "Allow All" in dock_p._active_permission_card.allow_all_btn.text()
        dock_p._handle_agent_event(
            AgentEvent(
                kind="permission_resolved",
                session_id=dock_p_sid,
                payload={"request_id": "perm-ui-1"},
            )
        )
        qt_app.processEvents()
        assert dock_p._active_permission_card is None

        # 4. AgentSettingsDialog exposes Allow all & Ask policies and expands status labels.
        sdlg = AgentSettingsDialog(window.controller.settings.agent, parent=window)
        try:
            assert sdlg.tool_policy_combo.findData("allow_all") >= 0
            assert sdlg.tool_policy_combo.findData("ask") >= 0
            sdlg.show()
            qt_app.processEvents()
            sdlg._apply_loaded_catalog(
                sdlg._load_seq,
                ModelCatalog(
                    engine=sdlg.selected_engine() or "codex",
                    binary_path="/Users/operator/.local/bin/agy",
                    binary_source="macos_app",
                    models=(
                        ModelOption(id="gpt-5-codex", name="GPT-5 Codex", context_window=200000),
                    ),
                    default_model="gpt-5-codex",
                ),
                "",
            )
            for _ in range(4):
                qt_app.processEvents()
            lbl = sdlg.model_status_label
            assert "macOS .app bundle" in lbl.text()
            assert "macOS .app bundle" in sdlg.binary_status_label.text()
            assert sdlg.detect_bin_btn.isEnabled()
            assert lbl.width() >= 300, f"model_status_label squeezed to width={lbl.width()}"
            assert lbl.height() >= lbl.heightForWidth(lbl.width()), (
                f"model_status_label clipped: height={lbl.height()} < "
                f"needed={lbl.heightForWidth(lbl.width())}"
            )
            sdlg._apply_binary_probe(sdlg._binary_probe_seq, "/missing/cli/codex", None)
            qt_app.processEvents()
            assert "configured binary path" in sdlg.binary_status_label.text()
            blbl = sdlg.binary_status_label
            needed_bh = blbl.heightForWidth(max(blbl.width(), 1))
            assert blbl.height() >= needed_bh, (
                f"binary_status_label clipped: height={blbl.height()} < needed={needed_bh}"
            )
            # Editing the binary path invalidates any stale in-flight catalog or probe apply.
            stale_seq = sdlg._load_seq
            stale_probe_seq = sdlg._binary_probe_seq
            sdlg._on_binary_edited("/custom/new/codex")
            sdlg._apply_binary_probe(
                stale_probe_seq,
                "",
                ResolvedBinary(path="/stale/old/codex", source="path"),
            )
            sdlg._apply_loaded_catalog(
                stale_seq,
                ModelCatalog(
                    engine=sdlg.selected_engine() or "codex",
                    binary_path="/stale/old/codex",
                    binary_source="path",
                    models=(ModelOption(id="stale-model", name="Stale"),),
                    default_model="stale-model",
                ),
                "",
            )
            assert "/stale/old/codex" not in sdlg.binary_status_label.text()
            # Unselected engine disables binary input and browse button.
            sdlg.engine_combo.setCurrentIndex(0)
            qt_app.processEvents()
            assert not sdlg.binary_edit.isEnabled()
            assert not sdlg.browse_bin_btn.isEnabled()
        finally:
            sdlg.close()

        # 5. Short user bubble stays compact, and wide GFM tables scroll horizontally.
        short_user_msg = ChatMessage(
            id="msg-u-compact",
            role="user",
            text=(
                "Проверь все еще раз, чтобы всем этим было удобно и "
                "информативно пользоваться на выезде"
            ),
        )
        dock_p._handle_agent_event(
            AgentEvent(
                kind="message_added", session_id=dock_p_sid, payload=short_user_msg.to_dict()
            )
        )
        wide_tbl_md = (
            "Таблица [Map 1](rom://0x09A1A):\n\n"
            "| RPM \\ BFS% | 6.25 | 12.5 | 18.75 | 25 | 31.25 | 37.5 | 43.75 "
            "| 50 | 56.25 | 62.5 | 68.75 | 75 | 81.25 |\n"
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: "
            "| ---: | ---: | ---: | ---: | ---: | ---: |\n"
            "| 400 | 1 | -2 | 1 | -1 | 0 | 1 | 0 | -1 | -5 | -9 | -15 | -14 | -13 |\n"
            "| 600 | 0 | -3 | -2 | -5 | -3 | -2 | -3 | -3 | -6 | -10 | -11 | -10 | -9 |\n"
            "| 800 | -1 | -3 | -2 | -4 | -4 | -4 | -4 | -2 | -3 | -3 | -2 | -1 | 0 |\n\n"
            "Комментарий после таблицы."
        )
        dock_p._handle_agent_event(
            AgentEvent(
                kind="message_added",
                session_id=dock_p_sid,
                payload=ChatMessage(
                    id="msg-a-wide-tbl", role="assistant", text=wide_tbl_md
                ).to_dict(),
            )
        )
        for _ in range(8):
            qt_app.processEvents()
        feed_bubbles = [
            w
            for i in range(dock_p._feed_layout.count())
            if isinstance((w := dock_p._feed_layout.itemAt(i).widget()), _MessageBubble)
        ]
        short_bubble = next(b for b in feed_bubbles if b.role == "user" and "выезде" in b._text)
        assert short_bubble.browser.height() < 90, (
            f"short bubble inflated: {short_bubble.browser.height()}px"
        )
        wide_bubble = next(b for b in feed_bubbles if b.role == "assistant" and "81.25" in b._text)
        assert len(wide_bubble._wide_table_widgets) == 1
        tw = wide_bubble._wide_table_widgets[0]
        assert tw.horizontalScrollBar().maximum() > 0, "wide table must scroll horizontally"
        assert tw.verticalScrollBar().maximum() == 0, "wide table must not trap vertical scroll"
        assert tw.height() < 260, f"wide table cells were squeezed vertically: {tw.height()}px"

        # 6. Workspace session unsaved-change tracking: Save / Save as New / Discard / Cancel.
        assert window.is_workspace_dirty() is True
        assert "Demo Preset*" in window.windowTitle()
        assert window.confirm_unsaved_workspace_changes("close", choice_override="cancel") is False
        assert window.is_workspace_dirty() is True
        assert (
            window.confirm_unsaved_workspace_changes(
                "close", choice_override="save_as", new_name_override="Road Session"
            )
            is True
        )
        assert window.is_workspace_dirty() is False
        assert window._active_preset_name == "Road Session"
        assert any(p.name == "Road Session" for p in window.controller.settings.presets)
        # Pure tab switching does not mark the saved session dirty.
        if len(window._workspace.tabs) >= 2:
            window.select_tab(window._workspace.tabs[1].id)
            assert window.is_workspace_dirty() is False
        # Adding a tab marks session dirty -> Save updates active user preset in place.
        tab_extra2 = TabSpec(id="tab-road-2", name="Road Check 2", widgets=())
        ws_dirty2 = Workspace(
            version=window._workspace.version,
            tabs=(*window._workspace.tabs, tab_extra2),
            active_tab_id=tab_extra2.id,
            virtuals=window._workspace.virtuals,
            colors=dict(window._workspace.colors),
            color_mode=window._workspace.color_mode,
        )
        window.commit_workspace(ws_dirty2)
        assert window.is_workspace_dirty() is True
        assert window.confirm_unsaved_workspace_changes("switch", choice_override="save") is True
        assert window.is_workspace_dirty() is False
        saved_p = next(p for p in window.controller.settings.presets if p.name == "Road Session")
        assert any(t.id == "tab-road-2" for t in saved_p.workspace.tabs)
        # Another edit -> Discard with discard_reverts_workspace=True restores baseline.
        tab_extra3 = TabSpec(id="tab-discard", name="To Discard", widgets=())
        ws_dirty3 = Workspace(
            version=window._workspace.version,
            tabs=(*window._workspace.tabs, tab_extra3),
            active_tab_id=tab_extra3.id,
            virtuals=window._workspace.virtuals,
            colors=dict(window._workspace.colors),
            color_mode=window._workspace.color_mode,
        )
        window.commit_workspace(ws_dirty3)
        assert window.is_workspace_dirty() is True
        assert (
            window.confirm_unsaved_workspace_changes(
                "close", discard_reverts_workspace=True, choice_override="discard"
            )
            is True
        )
        assert window.is_workspace_dirty() is False
        assert not any(t.id == "tab-discard" for t in window._workspace.tabs)

        # 7. v12.12.0 regressions: live UI scaling without restart or window resize,
        #    FPS HUD IDLE mode, unified app icon, notification focus/chat visibility & preview.
        assert not render_app_icon().isNull()
        png16 = render_app_icon_png(16)
        assert png16.startswith(b"\x89PNG\r\n\x1a\n")
        assert build_icns_bytes({16: png16}).startswith(b"icns")
        assert build_ico_bytes({16: png16})[:4] == b"\x00\x00\x01\x00"

        # Live UI scale adjusts chrome heights immediately without resizing window on dock toggle.
        w_before = window.width()
        window.apply_theme_name("dark", ui_scale=1.25)
        qt_app.processEvents()
        assert abs(current_ui_scale() - 1.25) < 1e-4
        assert window.top_bar.height() >= 36
        window.dock_host.set_dock_visible("agent_chat", False)
        qt_app.processEvents()
        window.dock_host.set_dock_visible("agent_chat", True)
        qt_app.processEvents()
        assert abs(window.width() - w_before) <= 2
        window.apply_theme_name("dark", ui_scale=1.0)
        qt_app.processEvents()
        assert abs(current_ui_scale() - 1.0) < 1e-4

        # FPS overlay distinguishes idle throttling from active 60 Hz frame rate.
        window.fps_overlay.record_frame(0.4, 10.0, idle=True)
        window.fps_overlay.record_frame(0.5, 10.25, idle=True)
        assert window.fps_overlay._idle is True
        window.fps_overlay.record_frame(1.2, 11.000, idle=False)
        window.fps_overlay.record_frame(1.1, 11.016, idle=False)
        assert window.fps_overlay._idle is False
        assert window.fps_overlay._fps >= 50.0

        # Notifications suppress only when window is focused AND chat dock is visible.
        preview = dock_p._plain_notification_preview(
            "### Итог\nПроверил [Map 1](rom://0x09A1A): **всё чисто** и `knock = 0`."  # noqa: RUF001
        )
        assert "Map 1" in preview and "rom://" not in preview and "**" not in preview
        orig_active = window.isActiveWindow
        try:
            window.isActiveWindow = lambda: True  # type: ignore[method-assign]
            assert (
                window.notifier.should_notify(only_when_inactive=True, is_surface_visible=True)
                is False
            )
            assert (
                window.notifier.should_notify(only_when_inactive=True, is_surface_visible=False)
                is True
            )
            window.isActiveWindow = lambda: False  # type: ignore[method-assign]
            assert (
                window.notifier.should_notify(only_when_inactive=True, is_surface_visible=True)
                is True
            )
        finally:
            window.isActiveWindow = orig_active  # type: ignore[method-assign]

        window.shutdown()
    finally:
        if not window.closed:
            window.shutdown()

    # 3. Relaunch with same settings.json: agent settings, last ROM, and session restore cleanly.
    window2 = DashboardMainWindow(plan)
    try:
        rom_plugin2 = install_rom_plugin(window2)
        agent_plugin2 = install_agent_plugin(
            window2,
            config_dir=tmp_path / "mcp_cfg_persist",
            auto_start=False,
            write_runtime_file=False,
        )
        assert window2.controller.settings.agent.engine == "codex"
        assert window2.controller.settings.agent.model == "gpt-5-codex"
        assert window2.controller.settings.agent.mcp_port == 47911
        assert window2.controller.settings.agent.mcp_auto_start is False
        assert window2.controller.settings.agent.mcp_scope == "dashboard_only"
        assert rom_plugin2.session is not None
        assert rom_plugin2.session.definition.rom_id.xmlid == "SYN01"
        assert agent_plugin2.server.preferred_port == 47911
        assert window2._active_preset_name == "Road Session"
        assert window2.is_workspace_dirty() is False
    finally:
        if not window2.closed:
            window2.shutdown()
