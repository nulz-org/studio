"""Offscreen PySide6 tests for Phase 1 AgentWorkbenchPlugin, QtWorkbenchBridge, and ExternalAgentDialog."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import threading
from urllib.request import Request, urlopen

import pytest
from PySide6.QtWidgets import QApplication

from nulz import cli
from nulz.agent import (
    ChatQuestion,
    ChatQuestionOption,
    CodexEngine,
    QuestionRequest,
    ResolvedBinary,
)
from nulz.mcp.bridge import (
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    detect_dangerous_sids,
)
from nulz.mcp.connect_snippets import AGENT_CLIENTS
from nulz.mcp.protocol import McpProtocolHandler, ToolRegistry, ToolSpec
from nulz.plugins.api import McpExtensionProvider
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
from nulz.qt_ui.rom.plugin import ROM_DOCK_ID
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow


def _create_synthetic_rom_and_pack(tmp_path: Path, *, prefix: str = "syn") -> tuple[Path, Path]:
    """Create a compact synthetic ROM binary and nulz-json definition pack in ``tmp_path``."""
    rom_size = 0x1000
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYN01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN01",
                    "ecu_id": "SYN-ECU-01",
                    "make": "Generic",
                    "model": "BenchECU",
                    "submodel": "I4-2000",
                    "memmodel": "MCU32",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "tables": [
                    {
                        "id": "tbl-ign-3d",
                        "type": "3D",
                        "name": "Main Ignition Timing",
                        "category": "Ignition",
                        "description": "Primary ignition timing advance table.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x-20",
                            "to_raw": "x+20",
                            "format": "0.0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_load_pct",
                            "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0090,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_rpm",
                            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                        },
                    },
                    {
                        "id": "tbl-idle-2d",
                        "type": "2D",
                        "name": "Target Idle Speed",
                        "category": "Idle",
                        "description": "Target idle speed curve.",
                        "address": 0x0200,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {"units": "RPM", "expression": "x*25", "to_raw": "x/25", "format": "0"},
                        "x_axis": {
                            "kind": "rom",
                            "name": "Coolant Temp",
                            "address": 0x0210,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "coolant_temp_c",
                            "scaling": {"units": "C", "expression": "x-40", "to_raw": "x+40", "format": "0"},
                        },
                    },
                    {
                        "id": "tbl-rev-1d",
                        "type": "1D",
                        "name": "Rev Limiter",
                        "category": "Limits",
                        "address": 0x0220,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
                    },
                ],
            }
        ],
    }
    pack_path = tmp_path / f"{prefix}-rom-defs.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2) + "\n", encoding="utf-8")

    buf = bytearray(rom_size)
    buf[0x0010:0x0015] = b"SYN01"
    buf[0x0080:0x0084] = bytes([20, 45, 70, 95])
    struct.pack_into(">4H", buf, 0x0090, 1200, 2400, 4200, 6200)
    buf[0x0100:0x0110] = bytes(range(25, 41))
    buf[0x0200:0x0204] = bytes([48, 38, 32, 28])
    buf[0x0210:0x0214] = bytes([40, 70, 110, 130])
    struct.pack_into(">H", buf, 0x0220, 7000)

    rom_path = tmp_path / f"{prefix}-syn01.bin"
    rom_path.write_bytes(bytes(buf))
    return pack_path, rom_path


class _DynamicBenchMcpExtension(McpExtensionProvider):
    """Dynamic plugin MCP extension contributing a custom tool, read-only server, and prompt fragment."""

    extension_id = "test.bench_mcp"
    display_name = "Bench Knowledge MCP"

    def register_tools(self, registry: ToolRegistry, bridge) -> None:
        del bridge
        registry.register(
            ToolSpec(
                name="bench_ping",
                description="Return bench plugin status.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only=True,
                handler=lambda _args: {"ok": True, "source": "bench_plugin"},
            )
        )

    def build_readonly_servers(self, agent_settings):
        del agent_settings
        reg = ToolRegistry()
        reg.register(
            ToolSpec(
                name="bench_lookup",
                description="Lookup synthetic bench reference entry.",
                input_schema={
                    "type": "object",
                    "properties": {"topic": {"type": "string"}},
                    "additionalProperties": False,
                },
                read_only=True,
                handler=lambda args: {"topic": args.get("topic", ""), "note": "synthetic-kb-hit"},
            )
        )
        return {
            "bench_kb": McpProtocolHandler(
                reg,
                server_name="bench_kb",
                instructions="Synthetic read-only plugin knowledge server.",
            )
        }

    def system_prompt_fragment(self, agent_settings=None) -> str:
        del agent_settings
        return "Bench KB plugin active: use bench_kb/bench_lookup for synthetic references."


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest-qt-mcp"])
    return app


def _post_mcp(base_url: str, token: str, payload: dict, *, endpoint: str = "/mcp") -> dict:
    req = Request(
        f"{base_url}{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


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
        window.plugin_host.mcp_extensions.register(_DynamicBenchMcpExtension())

        rom_plugin = install_rom_plugin(window)
        pack_path, rom_path = _create_synthetic_rom_and_pack(tmp_path, prefix="p1")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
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
        assert any(ep.name == "bench_kb" and ep.url.endswith("/agent-mcp/bench_kb") for ep in endpoints)

        conn_grant = agent_plugin.server.grants.issue_connection("test-session")
        deactivate_grant = conn_grant.activate(read_only=True)

        # Run MCP HTTP calls from a worker thread while pumping Qt events on main thread.
        results: dict[str, dict] = {}
        errors: list[BaseException] = []

        def _client() -> None:
            try:
                results["state"] = _post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "get_dashboard_state", "arguments": {"section": "ui"}},
                    },
                )
                results["rom"] = _post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "get_rom_info", "arguments": {}},
                    },
                )
                results["plugin_tool"] = _post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "bench_ping", "arguments": {}},
                    },
                )
                results["extra_srv"] = _post_mcp(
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
            except BaseException as exc:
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
            for idx, cid in enumerate(AGENT_CLIENTS):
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

    # 2. Full Qt window: open_rom_table + select_cells, edit_rom_cells + Undo toast, capture_workbench_image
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
        pack_path, rom_path = _create_synthetic_rom_and_pack(tmp_path, prefix="p2")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
        first_3d = next(t for t in rom_plugin.session.definition.tables if t.type == "3D")

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg2",
            auto_start=False,
            write_runtime_file=False,
        )
        agent_plugin.server.preferred_port = 0
        url = agent_plugin.start_server()
        assert url is not None

        results: dict[str, dict] = {}
        errors: list[BaseException] = []

        def _client() -> None:
            try:
                results["open"] = _post_mcp(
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
                rev = rom_plugin.session.revision
                results["edit"] = _post_mcp(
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
                results["img"] = _post_mcp(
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
            except BaseException as exc:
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
        assert rom_plugin.session.can_undo

        import base64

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
    from PySide6.QtCore import QUrl
    import time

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
        send({"jsonrpc": "2.0", "id": mid, "result": {"data": [{"id": "gpt-5-codex", "displayName": "GPT-5 Codex", "contextWindow": 200000, "supportedReasoningEfforts": ["low", "high"], "isDefault": True}]}})
    elif m == "thread/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": "thr-ui-1"}}})
    elif m == "turn/start":
        send({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": "t-1", "status": "running"}}})
        send({"jsonrpc": "2.0", "method": "item/reasoning/delta", "params": {"delta": "inspecting map"}})
        send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"delta": "See [Timing Map](rom://test_tbl) at [12.50s](replay://12.50)."}})
        send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"modelContextWindow": 200000, "last": {"totalTokens": 170000}}}})
        send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
""",
        encoding="utf-8",
    )

    # 1. Markdown renderer: GFM tables, headings h1..h6, checklists, blockquotes, hr, strike, authority-free rom:// links
    from nulz.qt_ui.agent.markdown_view import (
        decode_deeplink_target,
        encode_deeplink_href,
        toggle_markdown_task,
    )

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
    assert decode_deeplink_target(q_rom.toString()) == ("rom", "0xD8005:Rotational Idle Enable by Map")
    assert decode_deeplink_target(QUrl(encode_deeplink_href("replay://14.82")).toString()) == ("replay", "14.82")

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
        "```json\n{\"unclosed\": true}\n"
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
    q_answers: list[tuple[str, dict]] = []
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

    # 3. Full Qt window: left AI Chat dock + right ROM dock simultaneously, settings, pointing, turn & screenshot artifact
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
        pack_path, rom_path = _create_synthetic_rom_and_pack(tmp_path, prefix="p4")
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(rom_path)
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
                not dlg.load_models_btn.isEnabled()
                or dlg.model_combo.findData("gpt-5-codex") < 0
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
        res_box: dict[str, dict] = {}
        err_box: list[BaseException] = []

        def _call_shot() -> None:
            try:
                res_box["shot"] = _post_mcp(
                    url,
                    agent_plugin.auth.token,
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {
                            "name": "capture_workbench_image",
                            "arguments": {"target": "canvas", "max_edge": 640, "save_artifact": True},
                        },
                    },
                )
            except BaseException as exc:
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


def test_settings_persistence_provider_model_isolation_rom_autoload_and_smart_scroll(qt_app, tmp_path):
    """Regression: MCP/agent settings persist without race, switching engine resets model, ROM auto-loads, smart scroll works."""
    import time
    from nulz.agent.types import ModelCatalog, ModelOption
    from nulz.settings import AgentSettings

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
        pack_path, stock_rom = _create_synthetic_rom_and_pack(tmp_path, prefix="persist")
        rom_plugin.load_definition_pack(pack_path, persist=True)
        rom_plugin.open_rom(stock_rom)

        agent_plugin = install_agent_plugin(
            window,
            config_dir=tmp_path / "mcp_cfg_persist",
            auto_start=False,
            write_runtime_file=False,
        )

        # 1. Switching provider in AgentSettingsDialog must not carry previous provider's saved model.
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
        dock._handle_agent_event(
            type("Ev", (), {"kind": "status", "payload": {"status": "running", "detail": "Thinking"}})()
        )
        dock._handle_agent_event(
            type("Ev", (), {"kind": "thinking_delta", "payload": {"delta": "Inspecting telemetry"}})()
        )
        assert dock._active_work_group is not None
        assert dock._active_text_bubble is None  # No empty text bubble while thinking!
        assert dock._follow_bottom is True
        dock._set_follow_bottom(False)
        assert dock._follow_bottom is False
        dock.show_latest()
        assert dock._follow_bottom is True
        # Compact control is a flat link button; Send/Stop button is compact 40x64, neutral (not red/blue)
        assert dock.compact_btn.objectName() == "AgentLinkBtn"
        assert dock.send_btn.width() == 40 and dock.send_btn.height() == 64
        assert dock.activity_banner.isHidden()
        assert dock._active_work_group.header_btn.styleSheet() == ""
        # Native QToolBar controls share QActions with the menubar and adapt width to button style
        assert window.connect_btn is not None
        assert window.connect_btn.defaultAction() is window.act_connect
        assert window.connect_btn.height() >= 22
        # ROM dock Search & Mod filter share exact 26px height
        assert rom_plugin.tree_dock.search_input.height() == rom_plugin.tree_dock.modified_only_btn.height() == 26

        # Note widget card: preview GFM + embedded image + inline edit mode + WidgetEditorDialog
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QImage
        from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog
        from nulz.qt_ui.widgets.note import NoteWidgetCard, encode_qimage_to_note_entry
        from nulz.workspace import WidgetSpec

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
            options={"markdown": "# Test\n\n| K | V |\n|---|---|\n| rpm | 700 |", "images": [img_entry]},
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
            assert note_card.spec.options["markdown"] == "## Updated\n- [ ] First check\n- [x] Ready"
            assert 'href="note-task:0"' in note_card.viewer.toHtml()
            # Clicking interactive task checkbox toggles [ ] -> [x] and persists in spec.options
            note_card._on_link_clicked(QUrl("note-task:0"))
            assert "- [x] First check" in note_card.spec.options["markdown"]
            note_card._on_link_clicked(QUrl("note-task:0"))
            assert "- [ ] First check" in note_card.spec.options["markdown"]
        finally:
            note_card.close()

        # Regression: _WorkGroupWidget distinguishes Working vs Thinking and deduplicates running->done tools,
        # _QuestionSummaryCard renders persisted Q&A, and AgreementsDialog updates compact agreements_btn.
        from nulz.agent.types import ChatMessage, ToolActivityRecord
        from nulz.qt_ui.agent.agreements_dialog import AgreementsDialog
        from nulz.qt_ui.agent.chat_dock import _QuestionSummaryCard, _WorkGroupWidget

        wg = _WorkGroupWidget(working=True, theme=window.theme, parent=window)
        try:
            wg.append_thinking("Analyzing load...")
            assert wg.header_btn.text() == "Thinking..."
            wg.add_tool_activity(ToolActivityRecord(tool="read_rom_table", label="read", status="running"))
            assert wg.header_btn.text().startswith("Working · 1 tool")
            wg.add_tool_activity(ToolActivityRecord(tool="read_rom_table", label="read", status="done", duration_ms=15))
            assert wg.header_btn.text() == "Working · 1 tool (15 ms)..."
            wg.append_thinking("Summarizing results...")
            assert wg.header_btn.text() == "Thinking · 1 tool (15 ms)..."
            wg.set_working(False)
            assert wg.header_btn.text() == "Worked · 1 tool (15 ms)"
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
            dock_p._feed_layout.itemAt(i).widget()
            for i in range(dock_p._feed_layout.count())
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

        note_dlg = WidgetEditorDialog(
            widget=note_spec,
            catalog=window.controller.catalog,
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
            assert len(note_dlg.result_spec.options["images"]) == 1
        finally:
            note_dlg.close()

        # Regression: 2D ROM card Fit toggle does not crash with AttributeError('with_options')
        first_2d = next(t for t in rom_plugin.session.definition.tables if t.type == "2D")
        spec_2d = rom_plugin.open_table_widget(first_2d.id)
        assert spec_2d is not None
        qt_app.processEvents()
        card_2d = next((c for c in window.workspace_area.canvas.cards() if c.spec.id == spec_2d.id), None)
        assert card_2d is not None
        card_2d._on_fit_toggled(True)
        assert card_2d.spec.options.get("fit_to_card") is True

        # Regression (v12.9.0):
        # 1. status='running' arriving before message_added(role='user') keeps user bubble ABOVE _WorkGroupWidget.
        from nulz.agent.types import AgentEvent
        from nulz.qt_ui.agent.chat_dock import _MessageBubble, _WorkGroupWidget

        dock_p.reload_active_session_view()
        qt_app.processEvents()
        dock_p._handle_agent_event(AgentEvent(kind="status", session_id="s1", payload={"status": "running"}))
        user_m = ChatMessage(id="msg-u-order", role="user", text="Какие mcp доступны?")
        dock_p._handle_agent_event(AgentEvent(kind="message_added", session_id="s1", payload=user_m.to_dict()))
        qt_app.processEvents()
        widgets_now = [
            dock_p._feed_layout.itemAt(i).widget()
            for i in range(dock_p._feed_layout.count())
            if dock_p._feed_layout.itemAt(i).widget() is not None
        ]
        user_idx = next(i for i, w in enumerate(widgets_now) if isinstance(w, _MessageBubble) and w.role == "user")
        wg_idx = next(i for i, w in enumerate(widgets_now) if isinstance(w, _WorkGroupWidget))
        assert user_idx < wg_idx, f"user bubble ({user_idx}) must appear above work group ({wg_idx})"

        # 2. Long assistant reply bubble must have zero internal vertical scroll range.
        window.dock_host.set_dock_visible("agent_chat", True)
        window.resize(1200, 760)
        window.show()
        qt_app.processEvents()
        long_md = (
            "Оценка таблицы `0x09A1A`.\n\n"
            "> **Контекст:** длинный блок цитаты с переносами строк и `inline_code`.\n\n"
            + "\n".join(
                f"### Раздел {i}\n- Пункт A `{i}` с подробным описанием и формулой `x - 64`.\n- Пункт B `{i}`."
                for i in range(1, 14)
            )
        )
        long_msg = ChatMessage(id="msg-a-long", role="assistant", text=long_md)
        dock_p._handle_agent_event(AgentEvent(kind="message_added", session_id="s1", payload=long_msg.to_dict()))
        for _ in range(4):
            qt_app.processEvents()
        last_asst = [
            dock_p._feed_layout.itemAt(i).widget()
            for i in range(dock_p._feed_layout.count())
            if isinstance(dock_p._feed_layout.itemAt(i).widget(), _MessageBubble)
            and dock_p._feed_layout.itemAt(i).widget().role == "assistant"
        ][-1]
        assert last_asst.browser.verticalScrollBar().maximum() == 0

        # 2b. Resizing chat dock across widths must not oscillate scroll range or leak internal scroll.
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
            assert len(range_events) == 0, f"scroll range oscillated at width={test_w}: {range_events}"
            assert last_asst.browser.verticalScrollBar().maximum() == 0

        # 3. Inline ToolPermissionCard appears on permission_asked and clears on permission_resolved.
        dock_p._handle_agent_event(
            AgentEvent(
                kind="permission_asked",
                session_id="s1",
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
            AgentEvent(kind="permission_resolved", session_id="s1", payload={"request_id": "perm-ui-1"})
        )
        qt_app.processEvents()
        assert dock_p._active_permission_card is None

        # 4. AgentSettingsDialog exposes Allow all & Ask policies and expands model_status_label without clipping.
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
                    models=(ModelOption(id="gpt-5-codex", name="GPT-5 Codex", context_window=200000),),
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
                f"model_status_label clipped: height={lbl.height()} < needed={lbl.heightForWidth(lbl.width())}"
            )
            sdlg._apply_binary_probe(sdlg._binary_probe_seq, "/missing/cli/codex", None)
            qt_app.processEvents()
            assert "configured binary path" in sdlg.binary_status_label.text()
            blbl = sdlg.binary_status_label
            assert blbl.height() >= blbl.heightForWidth(max(blbl.width(), 1)), (
                f"binary_status_label clipped: height={blbl.height()} < needed={blbl.heightForWidth(max(blbl.width(), 1))}"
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

        # 5. Short user bubble must stay compact (no +160px inflation), and wide GFM tables scroll horizontally.
        short_user_msg = ChatMessage(
            id="msg-u-compact",
            role="user",
            text="Проверь все еще раз, чтобы всем этим было удобно и информативно пользоваться на выезде",
        )
        dock_p._handle_agent_event(
            AgentEvent(kind="message_added", session_id="s1", payload=short_user_msg.to_dict())
        )
        wide_tbl_md = (
            "Таблица [Map 1](rom://0x09A1A):\n\n"
            "| RPM \\ BFS% | 6.25 | 12.5 | 18.75 | 25 | 31.25 | 37.5 | 43.75 | 50 | 56.25 | 62.5 | 68.75 | 75 | 81.25 |\n"
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
            "| 400 | 1 | -2 | 1 | -1 | 0 | 1 | 0 | -1 | -5 | -9 | -15 | -14 | -13 |\n"
            "| 600 | 0 | -3 | -2 | -5 | -3 | -2 | -3 | -3 | -6 | -10 | -11 | -10 | -9 |\n"
            "| 800 | -1 | -3 | -2 | -4 | -4 | -4 | -4 | -2 | -3 | -3 | -2 | -1 | 0 |\n\n"
            "Комментарий после таблицы."
        )
        dock_p._handle_agent_event(
            AgentEvent(
                kind="message_added",
                session_id="s1",
                payload=ChatMessage(id="msg-a-wide-tbl", role="assistant", text=wide_tbl_md).to_dict(),
            )
        )
        for _ in range(8):
            qt_app.processEvents()
        feed_bubbles = [
            dock_p._feed_layout.itemAt(i).widget()
            for i in range(dock_p._feed_layout.count())
            if isinstance(dock_p._feed_layout.itemAt(i).widget(), _MessageBubble)
        ]
        short_bubble = next(b for b in feed_bubbles if b.role == "user" and "выезде" in b._text)
        assert short_bubble.browser.height() < 90, f"short bubble inflated: {short_bubble.browser.height()}px"
        wide_bubble = next(b for b in feed_bubbles if b.role == "assistant" and "81.25" in b._text)
        assert len(wide_bubble._wide_table_widgets) == 1
        tw = wide_bubble._wide_table_widgets[0]
        assert tw.horizontalScrollBar().maximum() > 0, "wide table must scroll horizontally"
        assert tw.verticalScrollBar().maximum() == 0, "wide table must not trap vertical scroll"
        assert tw.height() < 260, f"wide table cells were squeezed vertically: {tw.height()}px"

        # 6. Workspace session unsaved-change tracking: Save / Save as New / Discard / Cancel.
        from nulz.workspace import TabSpec, Workspace

        # Earlier open_table_widget + fit toggle modified the workspace -> dirty and '*' in title.
        assert window.is_workspace_dirty() is True
        assert window.windowTitle().endswith(" *")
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
        # Another edit -> Discard with discard_reverts_workspace=True restores saved preset baseline.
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
        from nulz.qt_ui.icons import (
            build_icns_bytes,
            build_ico_bytes,
            render_app_icon,
            render_app_icon_png,
        )
        from nulz.qt_ui.theme import current_ui_scale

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

        # Notifications suppress only when window is focused AND chat dock is visible; preview strips markdown.
        preview = dock_p._plain_notification_preview(
            "### Итог\nПроверил [Map 1](rom://0x09A1A): **всё чисто** и `knock = 0`."
        )
        assert "Map 1" in preview and "rom://" not in preview and "**" not in preview
        orig_active = window.isActiveWindow
        try:
            window.isActiveWindow = lambda: True  # type: ignore[method-assign]
            assert window.notifier.should_notify(only_when_inactive=True, is_surface_visible=True) is False
            assert window.notifier.should_notify(only_when_inactive=True, is_surface_visible=False) is True
            window.isActiveWindow = lambda: False  # type: ignore[method-assign]
            assert window.notifier.should_notify(only_when_inactive=True, is_surface_visible=True) is True
        finally:
            window.isActiveWindow = orig_active  # type: ignore[method-assign]

        window.shutdown()
    finally:
        if not window.closed:
            window.shutdown()

    # 3. Relaunch with same settings.json: MCP/agent settings, last ROM, and active session baseline must restore cleanly.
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
