"""Workbench extension plugin hosting the local MCP server and External Agent UI."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QPushButton

from tools.can_dashboard.extensions import MenuContribution, MenuItemSpec
from tools.can_dashboard.mcp.grants import AuthStore
from tools.can_dashboard.mcp.server import DashboardMcpServer
from tools.can_dashboard.qt_ui.agent.external_dialog import ExternalAgentDialog
from tools.can_dashboard.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from tools.can_dashboard.qt_ui.theme import ThemeTokens

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow

AGENT_MENU_ID = "agent"


class AgentWorkbenchPlugin:
    """Self-contained MCP and Agent plugin attached via workbench extension registries."""

    def __init__(
        self,
        window: DashboardMainWindow,
        *,
        config_dir: Path | None = None,
        auto_start: bool | None = None,
        write_runtime_file: bool | None = None,
    ) -> None:
        self.window = window
        smoke = bool(getattr(window.plan, "smoke_test", False))
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if config_dir is not None:
            resolved_dir = Path(config_dir)
        elif smoke:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="vq-mcp-smoke-")
            resolved_dir = Path(self._temp_dir.name)
        elif window.plan.settings is not None:
            resolved_dir = Path(window.plan.settings).parent
        else:
            resolved_dir = None

        self.auth = AuthStore(config_dir=resolved_dir)
        artifacts_dir = (
            (resolved_dir / "mcp_artifacts")
            if resolved_dir is not None
            else (self.auth.config_dir / "mcp_artifacts")
        )
        self.bridge = QtWorkbenchBridge(window, artifacts_dir=artifacts_dir)
        agent_cfg = window.controller.settings.agent
        preferred_port = 0 if smoke else int(agent_cfg.mcp_port)
        should_write_runtime = (not smoke) if write_runtime_file is None else bool(write_runtime_file)

        self.server = DashboardMcpServer(
            self.bridge,
            auth=self.auth,
            port=preferred_port,
            write_runtime_file=should_write_runtime,
        )

        # Compact MCP status pill in the top bar
        self.status_pill = QPushButton("MCP: off", window)
        self.status_pill.setObjectName("McpPillBtn")
        self.status_pill.setFixedHeight(20)
        self.status_pill.setToolTip("Local MCP server status (click to configure External Agent)")
        self.status_pill.clicked.connect(self.open_external_agent_dialog)
        window.add_topbar_extension_widget(self.status_pill)

        # Register top-level &Agent menu contribution
        window.menu_registry.register(self._build_menu_contribution())
        window.register_menu_state_listener(self._sync_menu_states)
        window.rebuild_menubar()

        # Subscribe to theme and shutdown lifecycle
        window.register_theme_listener(self._on_theme_changed)
        window.register_shutdown_listener(self.shutdown)

        should_start = (
            (not smoke and agent_cfg.mcp_auto_start)
            if auto_start is None
            else bool(auto_start)
        )
        if should_start:
            self.start_server()
        else:
            self._refresh_chrome()

    def _build_menu_contribution(self) -> MenuContribution:
        return MenuContribution(
            menu_id=AGENT_MENU_ID,
            title="&Agent",
            order=60,
            items=(
                MenuItemSpec(
                    item_id="agent.external",
                    label="External Agent (MCP)...",
                    order=10,
                    handler=self.open_external_agent_dialog,
                ),
                MenuItemSpec(
                    item_id="agent.mcp_running",
                    label="MCP Server Running",
                    checkable=True,
                    separator_before=True,
                    order=20,
                    handler=self.toggle_server,
                ),
                MenuItemSpec(
                    item_id="agent.mcp_auto_start",
                    label="Auto-Start MCP Server",
                    checkable=True,
                    order=25,
                    handler=self.toggle_auto_start,
                ),
                MenuItemSpec(
                    item_id="agent.revoke_can_grants",
                    label="Revoke CAN TX Session Grants",
                    separator_before=True,
                    order=35,
                    handler=self.revoke_can_tx_grants,
                ),
            ),
        )

    def start_server(self) -> str | None:
        try:
            url = self.server.start()
        except OSError as error:
            self.window.toasts.push(f"MCP server failed to start: {error}")
            self._refresh_chrome()
            return None
        self._refresh_chrome()
        return url

    def stop_server(self) -> None:
        self.server.stop()
        self._refresh_chrome()

    def toggle_server(self) -> None:
        if self.server.running:
            self.stop_server()
            self.window.toasts.push("Local MCP server stopped")
        else:
            url = self.start_server()
            if url:
                self.window.toasts.push(f"Local MCP server listening on {url}")

    def toggle_auto_start(self) -> None:
        ctrl = self.window.controller
        agent_cfg = ctrl.settings.agent
        updated_agent = replace(agent_cfg, mcp_auto_start=not agent_cfg.mcp_auto_start)
        ctrl.store_settings(agent=updated_agent)
        self._refresh_chrome()

    def rotate_token(self) -> str:
        new_token = self.auth.rotate_token()
        self.window.toasts.push("Rotated MCP bearer token")
        self._refresh_chrome()
        return new_token

    def revoke_can_tx_grants(self) -> None:
        revoked = self.bridge.can_tx_gate().revoke_session_grants()
        if revoked:
            ids = ", ".join(f"0x{cid:X}" for cid in revoked)
            self.window.toasts.push(f"Revoked CAN TX session grants ({ids})")
        else:
            self.window.toasts.push("No active CAN TX session grants")
        self._refresh_chrome()

    def open_external_agent_dialog(self) -> None:
        dlg = ExternalAgentDialog(
            self.server,
            on_toggle_server=self.toggle_server,
            on_rotate_token=self.rotate_token,
            parent=self.window,
        )
        dlg.exec()
        self._refresh_chrome()

    def _sync_menu_states(self, actions=None) -> None:
        menu_actions = self.window._menu_actions if actions is None else actions
        running_act = menu_actions.get("agent.mcp_running")
        if running_act is not None:
            running_act.setChecked(self.server.running)
        auto_act = menu_actions.get("agent.mcp_auto_start")
        if auto_act is not None:
            auto_act.setChecked(bool(self.window.controller.settings.agent.mcp_auto_start))
        revoke_act = menu_actions.get("agent.revoke_can_grants")
        if revoke_act is not None:
            grants = self.bridge.can_tx_gate().granted_tx_ids()
            revoke_act.setEnabled(bool(grants))
            revoke_act.setText(
                f"Revoke CAN TX Session Grants ({len(grants)})"
                if grants
                else "Revoke CAN TX Session Grants"
            )

    def _on_theme_changed(self, _theme: ThemeTokens) -> None:
        self._refresh_chrome()

    def _refresh_chrome(self) -> None:
        t = self.window.theme
        if self.server.running and self.server.port is not None:
            self.status_pill.setText(f"MCP :{self.server.port}")
            self.status_pill.setStyleSheet(
                f"color: {t.cyan}; border: 1px solid {t.line}; border-radius: 2px; padding: 0 7px;"
            )
        else:
            self.status_pill.setText("MCP: off")
            self.status_pill.setStyleSheet(
                f"color: {t.muted}; border: 1px solid {t.line}; border-radius: 2px; padding: 0 7px;"
            )
        self.window._sync_menu_states(force=True)

    def shutdown(self) -> None:
        self.bridge.close()
        self.server.stop()
        if self._temp_dir is not None:
            try:
                self._temp_dir.cleanup()
            except OSError:
                pass
            self._temp_dir = None


def install_agent_plugin(
    window: DashboardMainWindow,
    *,
    config_dir: Path | None = None,
    auto_start: bool | None = None,
    write_runtime_file: bool | None = None,
) -> AgentWorkbenchPlugin:
    """Attach the local MCP & Agent workbench plugin to ``window``."""
    plugin = AgentWorkbenchPlugin(
        window,
        config_dir=config_dir,
        auto_start=auto_start,
        write_runtime_file=write_runtime_file,
    )
    window.agent_plugin = plugin  # type: ignore[attr-defined]
    return plugin
