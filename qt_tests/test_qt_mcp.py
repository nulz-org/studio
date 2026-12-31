"""Offscreen PySide6 tests for AgentWorkbenchPlugin, QtWorkbenchBridge, and ExternalAgentDialog."""

from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QUrl

from nulz import cli
from nulz.agent import (
    ChatQuestion,
    ChatQuestionOption,
    CodexEngine,
    QuestionRequest,
)
from nulz.mcp.bridge import (
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    detect_dangerous_sids,
)
from nulz.mcp.connect_snippets import AGENT_CLIENTS
from nulz.qt_ui.agent import (
    AGENT_DOCK_ID,
    AGENT_MENU_ID,
    AgentSettingsDialog,
    CanTxConfirmCard,
    CanTxConfirmDialog,
    ExternalAgentDialog,
    QuestionCard,
    install_agent_plugin,
    render_markdown_html,
    resolve_widget_to_attachment,
)
from nulz.qt_ui.agent.markdown_view import (
    decode_deeplink_target,
    encode_deeplink_href,
    toggle_markdown_task,
)
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.plugin import ROM_DOCK_ID
from nulz.qt_ui.shell import DashboardMainWindow
from qt_tests._qt_mcp_helpers import (
    DynamicBenchMcpExtension,
    create_synthetic_rom_and_pack,
    ensure_qt_app,
    post_mcp,
)


@pytest.fixture(scope="module")
def qt_app():
    return ensure_qt_app("pytest-qt-mcp")


def test_agent_plugin_serves_mcp_over_qt_bridge_and_reads_rom_focus(qt_app, tmp_path):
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
    try:
        # Register a dynamic plugin MCP extension before installing the agent plugin.
        window.plugin_host.mcp_extensions.register(DynamicBenchMcpExtension())

        rom_plugin = install_rom_plugin(window)
        pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path, prefix="p1")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
        assert rom_plugin.session is not None
        first_3d = next(t for t in rom_plugin.session.definition.tables if t.type == "3D")
        rom_plugin.open_table_widget(first_3d.id)

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg",
            auto_start=False,
            write_runtime_file=True,
        )
        agent_plugin.server.preferred_port = 0
        url = agent_plugin.start_server()
        assert url is not None
        assert agent_plugin.server.running
        assert any(m.menu_id == AGENT_MENU_ID for m in window.menu_registry.menus())
        assert agent_plugin.status_pill.text() == f"MCP: {agent_plugin.server.port}"
        assert "bench_kb" in agent_plugin.server.available_extra_servers()
        assert any(
            "Bench KB plugin active" in frag
            for frag in agent_plugin.server.system_prompt_fragments()
        )
        endpoints = agent_plugin.chat_agent._build_mcp_endpoints(agent_plugin.auth.token)
        assert any(
            ep.name == "bench_kb" and ep.url.endswith("/agent-mcp/bench_kb") for ep in endpoints
        )

        conn_grant = agent_plugin.server.grants.issue_connection("test-session")
        deactivate_grant = conn_grant.activate(read_only=True)

        # Run MCP HTTP calls from a worker thread while pumping Qt events on main thread.
        results: dict[str, dict[str, Any]] = {}
        errors: list[BaseException] = []

        def _client() -> None:
            try:
                results["state"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "get_dashboard_state", "arguments": {"section": "ui"}},
                    },
                )
                results["rom"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "get_rom_info", "arguments": {}},
                    },
                )
                results["plugin_tool"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "bench_ping", "arguments": {}},
                    },
                )
                results["extra_srv"] = post_mcp(
                    url,
                    conn_grant.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "bench_lookup", "arguments": {"topic": "ignition"}},
                    },
                    endpoint="/agent-mcp/bench_kb",
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=_client, daemon=True)
        worker.start()
        try:
            while worker.is_alive():
                qt_app.processEvents()
                worker.join(timeout=0.02)
        finally:
            deactivate_grant()
            conn_grant.revoke()
        assert not errors, errors

        ui_doc = json.loads(results["state"]["result"]["content"][0]["text"])["ui"]
        assert ui_doc["active_rom_table_id"] == first_3d.id
        rom_doc = json.loads(results["rom"]["result"]["content"][0]["text"])
        assert rom_doc["loaded"] is True
        assert rom_doc["xmlid"] == "SYN01"
        plugin_tool_doc = json.loads(results["plugin_tool"]["result"]["content"][0]["text"])
        assert plugin_tool_doc == {"ok": True, "source": "bench_plugin"}
        extra_srv_doc = json.loads(results["extra_srv"]["result"]["content"][0]["text"])
        assert extra_srv_doc == {"topic": "ignition", "note": "synthetic-kb-hit"}

        # Exercise ExternalAgentDialog across all 6 clients and Claude Desktop stdio lock.
        dlg = ExternalAgentDialog(agent_plugin.server, parent=window)
        try:
            for idx, _cid in enumerate(AGENT_CLIENTS):
                dlg.client_combo.setCurrentIndex(idx)
                assert agent_plugin.auth.token in dlg.snippet_view.toPlainText()
            claude_idx = dlg.client_combo.findData("claude")
            desktop_idx = dlg.mode_combo.findData("desktop")
            dlg.client_combo.setCurrentIndex(claude_idx)
            dlg.mode_combo.setCurrentIndex(desktop_idx)
            assert not dlg.transport_combo.isEnabled()
            assert "--mcp-stdio" in dlg.snippet_view.toPlainText()
        finally:
            dlg.close()

        # Verify clean shutdown stops server and clears runtime discovery file.
        runtime_file = agent_plugin.auth.runtime_path
        assert runtime_file.exists()
        window.shutdown()
        assert not agent_plugin.server.running
        assert not runtime_file.exists()
    finally:
        if not window.closed:
            window.shutdown()


def test_qt_bridge_exposes_live_tuning_manager_to_mcp(qt_app, tmp_path):
    from qt_tests._rom_live_tuning_helpers import MockLiveTuningManager

    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings_lt.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        rom_plugin = install_rom_plugin(window)
        pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path, prefix="lt")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
        assert rom_plugin.session is not None
        mgr = MockLiveTuningManager(rom_plugin.session, window.controller)
        mgr.arm()
        rom_plugin.set_live_tuning_manager(mgr)

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg_lt",
            auto_start=False,
            write_runtime_file=False,
        )
        assert agent_plugin.bridge.live_tuning_manager() is mgr
        agent_plugin.server.preferred_port = 0
        url = agent_plugin.start_server()
        assert url is not None

        box: dict[str, dict[str, Any]] = {}
        errors: list[BaseException] = []

        def _client() -> None:
            try:
                box["info"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "get_rom_info", "arguments": {}},
                    },
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=_client, daemon=True)
        worker.start()
        while worker.is_alive():
            qt_app.processEvents()
            worker.join(timeout=0.02)
        assert not errors, errors

        info_doc = json.loads(box["info"]["result"]["content"][0]["text"])
        assert info_doc["live_tuning"]["armed"] is True
        assert info_doc["live_tuning"]["active"] is True
        assert info_doc["live_tuning"]["fingerprint_hex"] == "A1B2C3D4"
    finally:
        if not window.closed:
            window.shutdown()


def test_phase2_can_confirm_dialog_and_qt_rom_edit_and_screenshot(qt_app, tmp_path):
    # 1. CanTxConfirmDialog: normal vs dangerous UDS SIDs
    safe_frames = (CanTxFrameSpec(0x7E0, bytes.fromhex("02 22 01 00 00 00 00 00")),)
    safe_req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_can_frames",
        rationale="Read standard diagnostic DID",
        interface="PCAN_USBBUS1",
        bitrate=500_000,
        ack_mode=True,
        frames=safe_frames,
        tx_ids=(0x7E0,),
        dangerous_sids=detect_dangerous_sids(safe_frames),
        allow_session_grant=True,
    )
    dlg_safe = CanTxConfirmDialog(safe_req)
    try:
        assert dlg_safe.warning_banner is None
        assert dlg_safe.approve_session_btn.isEnabled()
        dlg_safe.approve_session_btn.click()
        assert dlg_safe.decision().decision == "approve_session_ids"
    finally:
        dlg_safe.close()

    danger_frames = (CanTxFrameSpec(0x7E0, bytes.fromhex("02 27 01 00 00 00 00 00")),)
    danger_sids = detect_dangerous_sids(danger_frames)
    danger_req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_can_frames",
        rationale="SecurityAccess seed",
        interface="PCAN_USBBUS1",
        bitrate=500_000,
        ack_mode=True,
        frames=danger_frames,
        tx_ids=(0x7E0,),
        dangerous_sids=danger_sids,
        allow_session_grant=False,
    )
    dlg_danger = CanTxConfirmDialog(danger_req)
    try:
        assert dlg_danger.warning_banner is not None
        assert not dlg_danger.approve_session_btn.isEnabled()
        dlg_danger.deny_btn.click()
        assert dlg_danger.decision().decision == "deny"
    finally:
        dlg_danger.close()

    # 2. Full Qt window: open_rom_table + select_cells, edit_rom_cells + capture_workbench_image
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings2.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.resize(1100, 720)
        window.show()
        qt_app.processEvents()

        rom_plugin = install_rom_plugin(window)
        pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path, prefix="p2")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
        assert rom_plugin.session is not None
        session = rom_plugin.session
        first_3d = next(t for t in session.definition.tables if t.type == "3D")

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg2",
            auto_start=False,
            write_runtime_file=False,
        )
        agent_plugin.server.preferred_port = 0
        url = agent_plugin.start_server()
        assert url is not None

        results: dict[str, dict[str, Any]] = {}
        errors: list[BaseException] = []

        def _client() -> None:
            try:
                results["open"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "manage_widgets",
                            "arguments": {
                                "action": "open_rom_table",
                                "table_id": first_3d.id,
                                "select_cells": [[1, 1], [1, 2]],
                            },
                        },
                    },
                )
                rev = session.revision
                results["edit"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "edit_rom_cells",
                            "arguments": {
                                "table_id": first_3d.id,
                                "op": "nudge",
                                "expected_revision": rev,
                                "rationale": "Test nudge in Qt",
                                "cells": [[1, 1]],
                                "steps": 1,
                            },
                        },
                    },
                )
                results["img"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "capture_workbench_image",
                            "arguments": {"target": "window", "max_edge": 800},
                        },
                    },
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=_client, daemon=True)
        worker.start()
        while worker.is_alive():
            qt_app.processEvents()
            worker.join(timeout=0.02)
        assert not errors, errors

        open_doc = json.loads(results["open"]["result"]["content"][0]["text"])
        assert open_doc["table_id"] == first_3d.id
        edit_doc = json.loads(results["edit"]["result"]["content"][0]["text"])
        assert edit_doc["applied"] is True
        assert session.can_undo

        img_content = results["img"]["result"]["content"]
        assert img_content[0]["type"] == "image"
        assert img_content[0]["mimeType"] == "image/png"
        png_bytes = base64.b64decode(img_content[0]["data"])
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        img_meta = json.loads(img_content[1]["text"])
        assert max(img_meta["width"], img_meta["height"]) <= 800
    finally:
        if not window.closed:
            window.shutdown()


def test_phase4_chat_dock_settings_pointing_cards_and_visual_artifact(qt_app, tmp_path):
    # Minimal local fake Codex script for live AgentSettingsDialog + AgentChatDock turn
    fake_codex = tmp_path / "fake_codex_ui.py"
    fake_codex.write_text(
        """import json, sys
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid, m = msg.get("id"), msg.get("method")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"serverInfo": {"name": "fake"}}})
    elif m == "model/list":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "data": [{
                    "id": "gpt-5-codex",
                    "displayName": "GPT-5 Codex",
                    "contextWindow": 200000,
                    "supportedReasoningEfforts": ["low", "high"],
                    "isDefault": True,
                }]
            },
        })
    elif m == "thread/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": "thr-ui-1"}}})
    elif m == "turn/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": "t-1", "status": "running"}}})
        send({
            "jsonrpc": "2.0",
            "method": "item/reasoning/delta",
            "params": {"delta": "inspecting map"},
        })
        send({
            "jsonrpc": "2.0",
            "method": "item/agentMessage/delta",
            "params": {
                "delta": "See [Timing Map](rom://test_tbl) at [12.50s](replay://12.50)."
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "thread/tokenUsage/updated",
            "params": {
                "tokenUsage": {
                    "modelContextWindow": 200000,
                    "last": {"totalTokens": 170000},
                }
            },
        })
        send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
""",
        encoding="utf-8",
    )

    # 1. Markdown renderer: GFM tables, headings, checklists, blockquotes, hr, strike, rom:// links
    html_out = render_markdown_html(
        "Check **[Map](rom://0xD8005:Rotational Idle Enable)**, "
        "[Angle](<rom://0xD8016:Rotational Idle Map 2 Target RPM>), "
        "[Paren](rom://0xD8006:Max Cut (Engineering)) & [5.2s](replay://5.2) <script>x</script>"
    )
    assert "0xD8005%3ARotational%20Idle%20Enable" in html_out
    assert "0xD8016%3ARotational%20Idle%20Map%202%20Target%20RPM" in html_out
    assert "0xD8006%3AMax%20Cut%20%28Engineering%29" in html_out
    assert 'href="replay:?t=5.2"' in html_out
    assert "<script>" not in html_out

    # Regression: QUrl must never convert hex ROM prefix 0xD8005 into IPv4 0.13.128.5!
    encoded_rom = encode_deeplink_href("rom://0xD8005:Rotational%20Idle%20Enable%20by%20Map")
    q_rom = QUrl(encoded_rom)
    assert decode_deeplink_target(q_rom.toString()) == (
        "rom",
        "0xD8005:Rotational Idle Enable by Map",
    )
    assert decode_deeplink_target(QUrl(encode_deeplink_href("replay://14.82")).toString()) == (
        "replay",
        "14.82",
    )

    # Task toggle helper flips checkboxes outside code fences only
    toggled = toggle_markdown_task("```\n- [ ] fenced\n```\n- [ ] first\n- [x] second\n", 0)
    assert "- [ ] fenced" in toggled
    assert "- [x] first" in toggled
    assert "- [x] second" in toggled

    rich_md = (
        "#### Subheading\n\n"
        "| Zone | Channel | Threshold |\n"
        "|---|:---:|---:|\n"
        "| **Idle** | `rpm` | `< 550` |\n"
        "| Cut | `apc_command` | `> 18` |\n\n"
        "> Safety note with ~~old~~ and _italic_ text\n\n"
        "---\n\n"
        "- [x] Warmup complete\n"
        "- [ ] Check STFT\n\n"
        "- Parent item\n"
        "  - Nested item\n\n"
        '```json\n{"unclosed": true}\n'
    )
    rich_html = render_markdown_html(rich_md)
    assert "<table" in rich_html and "<th" in rich_html and "<td" in rich_html
    assert "Subheading" in rich_html
    assert "<s>old</s>" in rich_html and "<i>italic</i>" in rich_html
    assert "<hr" in rich_html
    assert "&#9745;" in rich_html and "&#9744;" in rich_html
    assert "-qt-list-indent:2" in rich_html
    assert '"unclosed": true' in rich_html

    # 2. Inline QuestionCard & CanTxConfirmCard
    q_req = QuestionRequest(
        request_id="q-ui-1",
        title="Retard step",
        questions=(
            ChatQuestion(
                question="Choose ignition retard",
                header="step",
                options=(ChatQuestionOption("-1 deg"), ChatQuestionOption("-2 deg")),
            ),
        ),
    )
    q_answers: list[tuple[str, dict[str, Any]]] = []
    q_card = QuestionCard(q_req)
    q_card.answered.connect(lambda rid, ans: q_answers.append((rid, ans)))
    q_card.submit_btn.click()
    assert q_answers == [("q-ui-1", {"step": "-1 deg"})]

    danger_frames = (CanTxFrameSpec(0x7E0, bytes.fromhex("02 2E F1 90 00 00 00 00")),)
    can_decisions = []
    tx_card = CanTxConfirmCard(
        CanTxConfirmationRequest(
            kind="send_frames",
            action="send_can_frames",
            rationale="Write DID",
            interface="PCAN_USBBUS1",
            bitrate=500_000,
            ack_mode=True,
            frames=danger_frames,
            tx_ids=(0x7E0,),
            dangerous_sids=detect_dangerous_sids(danger_frames),
            allow_session_grant=False,
        )
    )
    assert tx_card.warning_label is not None
    assert not tx_card.approve_session_btn.isEnabled()
    tx_card.decided.connect(can_decisions.append)
    tx_card.approve_once_btn.click()
    assert can_decisions and can_decisions[0].decision == "approve_once"

    # 3. Full Qt window: left AI Chat dock + right ROM dock, settings, pointing, turn & artifact
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings4.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    try:
        window.resize(1200, 760)
        window.show()
        qt_app.processEvents()

        rom_plugin = install_rom_plugin(window)
        pack_path, rom_path = create_synthetic_rom_and_pack(tmp_path, prefix="p4")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
        assert rom_plugin.session is not None
        first_3d = next(t for t in rom_plugin.session.definition.tables if t.type == "3D")
        rom_plugin.open_table_widget(first_3d.id)

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg4",
            auto_start=False,
            write_runtime_file=False,
            engine_factory=lambda _name: CodexEngine(user_codex_home=tmp_path / "no_codex"),
        )
        agent_plugin.server.preferred_port = 0
        url = agent_plugin.start_server()
        assert url is not None

        # Both ROM and AI Agent share the default left sidebar: pinning pins the
        # entire left sidebar so tabs switch cleanly without overlapping, while
        # moving AI Agent to the right sidebar lets both stay visible together.
        agent_plugin.toggle_chat_dock()
        qt_app.processEvents()
        assert window.dock_host.is_dock_visible(AGENT_DOCK_ID)
        assert not window.dock_host.is_dock_visible(ROM_DOCK_ID)
        window.dock_host.set_dock_pinned(ROM_DOCK_ID, True)
        qt_app.processEvents()
        assert window.dock_host.is_side_pinned("left")
        assert window.dock_host.is_dock_visible(ROM_DOCK_ID)
        assert not window.dock_host.is_dock_visible(AGENT_DOCK_ID)
        window.dock_host.set_dock_side(AGENT_DOCK_ID, "right")
        window.dock_host.set_dock_visible(AGENT_DOCK_ID, True)
        qt_app.processEvents()
        assert window.dock_host.is_dock_visible(AGENT_DOCK_ID)
        assert window.dock_host.is_dock_visible(ROM_DOCK_ID)
        assert not agent_plugin.chat_dock.onboarding_card.isHidden()

        # Configure engine via AgentSettingsDialog + Load Models
        dlg = AgentSettingsDialog(
            window.controller.settings.agent,
            on_load_models=agent_plugin._load_models_for_dialog,
            parent=window,
        )
        try:
            dlg.engine_combo.setCurrentIndex(dlg.engine_combo.findData("codex"))
            dlg.binary_edit.setText(str(fake_codex))
            dlg._on_binary_edited(str(fake_codex))
            dlg.trigger_load_models()
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and (
                not dlg.load_models_btn.isEnabled() or dlg.model_combo.findData("gpt-5-codex") < 0
            ):
                qt_app.processEvents()
                time.sleep(0.02)
            assert dlg.model_combo.findData("gpt-5-codex") >= 0
            dlg._on_save()
            saved = dlg.result_settings()
            assert saved is not None and saved.engine == "codex"
            window.controller.store_settings(agent=saved)
            agent_plugin.chat_dock.refresh_engine_badge()
            assert agent_plugin.chat_dock.onboarding_card.isHidden()
        finally:
            dlg.close()

        # Pointing: +ROM, deduplication, optional per-chip comment, +Shot, Pick-Element resolver
        dock = agent_plugin.chat_dock
        assert dock.attach_current_rom() is True
        assert dock.attach_current_rom() is False  # deduplicated
        att_id = dock.draft_attachments[0].id
        assert dock.set_attachment_comment(att_id, "Check high-load knock") is True
        assert dock.draft_attachments[0].comment == "Check high-load knock"
        assert dock.attach_canvas_screenshot() is True
        assert any(a.kind == "screenshot" for a in dock.draft_attachments)

        any_card = next(iter(window.workspace_area.canvas.all_cards()))
        _resolved_w, picked_att = resolve_widget_to_attachment(any_card, window)
        assert picked_att is not None

        # Send a live prompt turn and wait for assistant reply & >= 80% context highlight
        dock.prompt_edit.setPlainText("Inspect map and screenshot")
        dock.submit_prompt()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            qt_app.processEvents()
            if (
                any(m.role == "assistant" for m in agent_plugin.chat_agent.active_messages())
                and "85%" in dock.context_label.text()
            ):
                break
            time.sleep(0.02)
        assert any(m.role == "assistant" for m in agent_plugin.chat_agent.active_messages())
        assert "85%" in dock.context_label.text()

        # Clickable rom:// deeplink focuses target ROM table
        dock.handle_deeplink(QUrl(f"rom://{first_3d.id}"))
        assert agent_plugin.bridge.ui_focus().active_rom_table_id == first_3d.id

        # Visual dashboard inspection tool with save_artifact=True saves PNG on disk
        res_box: dict[str, dict[str, Any]] = {}
        err_box: list[BaseException] = []

        def _call_shot() -> None:
            try:
                res_box["shot"] = post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {
                            "name": "capture_workbench_image",
                            "arguments": {
                                "target": "canvas",
                                "max_edge": 640,
                                "save_artifact": True,
                            },
                        },
                    },
                )
            except BaseException as exc:  # noqa: BLE001
                err_box.append(exc)

        t = threading.Thread(target=_call_shot, daemon=True)
        t.start()
        while t.is_alive():
            qt_app.processEvents()
            t.join(timeout=0.02)
        assert not err_box, err_box
        meta_doc = json.loads(res_box["shot"]["result"]["content"][1]["text"])
        assert meta_doc["artifact_path"] is not None
        assert Path(meta_doc["artifact_path"]).is_file()
    finally:
        if not window.closed:
            window.shutdown()


def test_can_tx_confirm_card_separates_deny_and_approvals_across_widths_and_themes(
    qt_app,
) -> None:
    from nulz.qt_ui.theme import DARK_THEME, DAY_THEME, apply_theme

    probe_frames = (
        CanTxFrameSpec(0x7E0, bytes.fromhex("03 22 F1 90 00 00 00 00")),
        CanTxFrameSpec(0x7E0, bytes.fromhex("03 22 F1 87 00 00 00 00")),
    )
    req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_can_frames",
        rationale="Read ECU VIN and part number (UDS 0x22)",
        interface="PCAN_USBBUS1",
        bitrate=500_000,
        ack_mode=True,
        frames=probe_frames,
        tx_ids=(0x7E0,),
        dangerous_sids=(),
        allow_session_grant=True,
    )
    card = CanTxConfirmCard(req, theme=DARK_THEME)
    try:
        card.show()
        assert card.objectName() == "AgentCanTxCard"
        assert card.property("ui_id") == "agent.card.can_confirm"
        assert card.deny_btn.property("ui_id") == "agent.card.can_confirm.deny_btn"
        assert card.approve_once_btn.property("ui_id") == "agent.card.can_confirm.approve_once_btn"
        assert (
            card.approve_session_btn.property("ui_id")
            == "agent.card.can_confirm.approve_session_btn"
        )
        assert card.approve_session_btn.isEnabled()

        # Global semantic QSS flags from _theme_qss.py (no per-button custom stylesheets).
        assert card.deny_btn.property("danger") == "true"
        assert card.approve_once_btn.property("accent") == "true"
        assert card.deny_btn.styleSheet() == ""
        assert card.approve_once_btn.styleSheet() == ""
        assert card.approve_session_btn.styleSheet() == ""

        for theme in (DARK_THEME, DAY_THEME):
            apply_theme(qt_app, theme.name, ui_scale=1.0)
            card.set_theme(theme)
            for width in (380, 520):
                card.resize(width, card.heightForWidth(width))
                qt_app.processEvents()
                deny_geo = card.deny_btn.geometry()
                once_geo = card.approve_once_btn.geometry()
                sess_geo = card.approve_session_btn.geometry()

                # Unified full-width paired grid: Deny + Approve Once on row 1, session on row 2.
                assert once_geo.left() > deny_geo.right()
                assert abs(deny_geo.center().y() - once_geo.center().y()) <= 1
                assert sess_geo.top() > deny_geo.bottom()
                assert sess_geo.left() == deny_geo.left()
                assert sess_geo.right() == once_geo.right()

        apply_theme(qt_app, "dark", ui_scale=1.0)
        card.set_theme(DARK_THEME)
        decisions: list[str] = []
        card.decided.connect(lambda d: decisions.append(d.decision))
        card.deny_btn.click()
        assert decisions == ["deny"]
        assert not card.deny_btn.isEnabled()
        assert not card.approve_once_btn.isEnabled()
        assert not card.approve_session_btn.isEnabled()
    finally:
        apply_theme(qt_app, "dark", ui_scale=1.0)
        card.close()
        qt_app.processEvents()
