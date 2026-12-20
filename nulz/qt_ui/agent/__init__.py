"""PySide6 workbench extension plugin for local MCP server and embedded AI Chat UI."""

from nulz.qt_ui.agent.can_confirm_card import CanTxConfirmCard
from nulz.qt_ui.agent.can_confirm_dialog import CanTxConfirmDialog
from nulz.qt_ui.agent.chat_dock import AgentChatDock
from nulz.qt_ui.agent.element_picker import (
    ElementPickerController,
    build_channel_attachment,
    build_replay_attachment,
    build_rom_attachment,
    build_widget_attachment,
    resolve_widget_to_attachment,
)
from nulz.qt_ui.agent.external_dialog import ExternalAgentDialog
from nulz.qt_ui.agent.markdown_view import render_markdown_html
from nulz.qt_ui.agent.plugin import (
    AGENT_DOCK_ID,
    AGENT_MENU_ID,
    AgentWorkbenchPlugin,
    install_agent_plugin,
)
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.agent.question_card import QuestionCard
from nulz.qt_ui.agent.settings_dialog import AgentSettingsDialog

__all__ = [
    "AGENT_DOCK_ID",
    "AGENT_MENU_ID",
    "AgentChatDock",
    "AgentSettingsDialog",
    "AgentWorkbenchPlugin",
    "CanTxConfirmCard",
    "CanTxConfirmDialog",
    "ElementPickerController",
    "ExternalAgentDialog",
    "QtWorkbenchBridge",
    "QuestionCard",
    "build_channel_attachment",
    "build_replay_attachment",
    "build_rom_attachment",
    "build_widget_attachment",
    "install_agent_plugin",
    "render_markdown_html",
    "resolve_widget_to_attachment",
]
