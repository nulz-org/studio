"""PySide6 workbench extension plugin for local MCP server and embedded agent UI."""

from tools.can_dashboard.qt_ui.agent.can_confirm_dialog import CanTxConfirmDialog
from tools.can_dashboard.qt_ui.agent.external_dialog import ExternalAgentDialog
from tools.can_dashboard.qt_ui.agent.plugin import (
    AGENT_MENU_ID,
    AgentWorkbenchPlugin,
    install_agent_plugin,
)
from tools.can_dashboard.qt_ui.agent.qt_bridge import QtWorkbenchBridge

__all__ = [
    "AGENT_MENU_ID",
    "AgentWorkbenchPlugin",
    "CanTxConfirmDialog",
    "ExternalAgentDialog",
    "QtWorkbenchBridge",
    "install_agent_plugin",
]
