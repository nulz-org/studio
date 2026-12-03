"""Offscreen PySide6 tests for Phase 1 AgentWorkbenchPlugin, QtWorkbenchBridge, and ExternalAgentDialog."""

from __future__ import annotations

import csv
import json
from pathlib import Path
import threading
from urllib.request import Request, urlopen

import pytest
from PySide6.QtWidgets import QApplication

from tools.can_dashboard import cli
from tools.can_dashboard.mcp.bridge import (
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    detect_dangerous_sids,
)
from tools.can_dashboard.mcp.connect_snippets import AGENT_CLIENTS
from tools.can_dashboard.qt_ui.agent import (
    AGENT_MENU_ID,
    CanTxConfirmDialog,
    ExternalAgentDialog,
    install_agent_plugin,
)
from tools.can_dashboard.qt_ui.rom import install_rom_plugin
from tools.can_dashboard.qt_ui.shell import DashboardMainWindow
from tools.can_dashboard.rom import default_definition_pack_path

ROOT = Path(__file__).resolve().parents[3]


def _stock_rom_path(rom_label: str) -> Path:
    registry = ROOT / "rom-images/roms.csv"
    with registry.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("rom") == rom_label:
                return registry.parent / row["path"]
    raise KeyError(rom_label)


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest-qt-mcp"])
    return app


def _post_mcp(base_url: str, token: str, payload: dict) -> dict:
    req = Request(
        f"{base_url}/mcp",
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
        rom_plugin = install_rom_plugin(window)
        pack_path = default_definition_pack_path()
        assert pack_path is not None
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(_stock_rom_path("JK08A"))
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
        assert f":{agent_plugin.server.port}" in agent_plugin.status_pill.text()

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
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=_client, daemon=True)
        worker.start()
        while worker.is_alive():
            qt_app.processEvents()
            worker.join(timeout=0.02)
        assert not errors, errors

        ui_doc = json.loads(results["state"]["result"]["content"][0]["text"])["ui"]
        assert ui_doc["active_rom_table_id"] == first_3d.id
        rom_doc = json.loads(results["rom"]["result"]["content"][0]["text"])
        assert rom_doc["loaded"] is True
        assert rom_doc["xmlid"] == rom_plugin.session.definition.rom_id.xmlid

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
        pack_path = default_definition_pack_path()
        assert pack_path is not None
        rom_plugin.load_definition_pack(pack_path, persist=False)
        rom_plugin.open_rom(_stock_rom_path("JK08A"))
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
