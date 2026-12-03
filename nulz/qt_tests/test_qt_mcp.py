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
from tools.can_dashboard.mcp.connect_snippets import AGENT_CLIENTS
from tools.can_dashboard.qt_ui.agent import (
    AGENT_MENU_ID,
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
