"""Workbench extension plugin hosting the local MCP server, ChatAgent, and AI Chat dock."""

from __future__ import annotations

import contextlib
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QEventLoop, QSize
from PySide6.QtWidgets import QPushButton, QToolButton

from nulz.agent.chat_agent import ChatAgent, EngineFactory
from nulz.agent.session_store import SessionStore
from nulz.extensions import DockSpec, MenuContribution, MenuItemSpec
from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
)
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.qt_ui.agent.can_confirm_dialog import CanTxConfirmDialog
from nulz.qt_ui.agent.chat_dock import AgentChatDock
from nulz.qt_ui.agent.element_picker import ElementPickerController
from nulz.qt_ui.agent.external_dialog import ExternalAgentDialog
from nulz.qt_ui.agent.qt_bridge import QtWorkbenchBridge
from nulz.qt_ui.agent.settings_dialog import AgentSettingsDialog
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from PySide6.QtGui import QAction

    from nulz.agent.types import ModelCatalog, UiAttachment
    from nulz.qt_ui.shell import DashboardMainWindow

AGENT_MENU_ID = "agent"
AGENT_DOCK_ID = "agent_chat"

AGENT_DOCK_SPEC = DockSpec(
    dock_id=AGENT_DOCK_ID,
    title="AI Agent",
    side="left",
    default_width=380,
    min_width=300,
    max_width=640,
    shortcut="Alt+I",
    order=30,
)


class AgentWorkbenchPlugin:
    """Self-contained MCP and embedded AI Chat plugin attached via workbench registries."""

    def __init__(
        self,
        window: DashboardMainWindow,
        *,
        config_dir: Path | None = None,
        auto_start: bool | None = None,
        write_runtime_file: bool | None = None,
        engine_factory: EngineFactory | None = None,
    ) -> None:
        self.window = window
        smoke = bool(getattr(window.plan, "smoke_test", False))
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        resolved_dir = self._resolve_config_dir(window, config_dir, smoke=smoke)

        self.auth = AuthStore(config_dir=resolved_dir)
        base_dir = resolved_dir if resolved_dir is not None else self.auth.config_dir
        self.bridge = QtWorkbenchBridge(window, artifacts_dir=base_dir / "mcp_artifacts")
        agent_cfg = window.controller.settings.agent
        preferred_port = 0 if smoke else int(agent_cfg.mcp_port)
        should_write_runtime = (
            (not smoke) if write_runtime_file is None else bool(write_runtime_file)
        )

        self.server = DashboardMcpServer(
            self.bridge,
            auth=self.auth,
            port=preferred_port,
            write_runtime_file=should_write_runtime,
        )
        self.session_store = SessionStore(base_dir / "agent_sessions")
        self.chat_agent = ChatAgent(
            self.server,
            store=self.session_store,
            engine_factory=engine_factory,
        )

        self._setup_ui_components(window)
        self._chat_status = "idle"
        window.register_theme_listener(self._on_theme_changed)
        window.register_shutdown_listener(self.shutdown)

        should_start = (
            (not smoke and agent_cfg.mcp_auto_start) if auto_start is None else bool(auto_start)
        )
        if should_start:
            self.start_server()
        else:
            self._refresh_chrome()

    def _resolve_config_dir(
        self,
        window: DashboardMainWindow,
        config_dir: Path | None,
        *,
        smoke: bool,
    ) -> Path | None:
        if config_dir is not None:
            return Path(config_dir)
        if smoke:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="nulz-mcp-smoke-")
            return Path(self._temp_dir.name)
        if window.plan.settings is not None:
            return Path(window.plan.settings).parent
        return None

    def _setup_ui_components(self, window: DashboardMainWindow) -> None:
        window.dock_registry.register(AGENT_DOCK_SPEC, replace=True)
        self.chat_dock = AgentChatDock(
            window,
            self.chat_agent,
            dialogs_provider=lambda: window.services.dialogs,
            parent=window,
        )
        self.chat_dock.close_requested.connect(self._hide_chat_dock)
        self.chat_dock.settings_requested.connect(self.open_agent_settings_dialog)
        self.chat_dock.external_mcp_requested.connect(self.open_external_agent_dialog)
        self.chat_dock.pick_element_requested.connect(self.toggle_element_picker)
        self.chat_dock.status_changed.connect(self._on_chat_status_changed)
        window.dock_host.register_dock_widget(AGENT_DOCK_ID, self.chat_dock, visible=False)

        self.element_picker = ElementPickerController(window)
        self.element_picker.attachment_picked.connect(self._on_element_picked)
        self.element_picker.cancelled.connect(self._on_picker_cancelled)

        # Route CAN TX confirmation inline into AgentChatDock during active embedded turns,
        # falling back to modal CanTxConfirmDialog for external MCP agents.
        self.bridge.set_can_tx_confirmer(self._confirm_can_tx_adaptive)

        self.status_pill = QToolButton(window)
        self.status_pill.setObjectName("McpPillBtn")
        set_ui_id(self.status_pill, "agent.pill.mcp")
        self.status_pill.setText("MCP: off")
        self.status_pill.setToolTip("Local MCP server status (click to configure External Agent)")
        self.status_pill.clicked.connect(self.open_external_agent_dialog)
        self.status_pill.hide()

        self.chat_toggle_btn = QPushButton("AI Agent", window.tab_bar)
        self.chat_toggle_btn.setObjectName("DockToolBtn")
        set_ui_id(self.chat_toggle_btn, "agent.btn.toggle")
        self.chat_toggle_btn.setIconSize(QSize(14, 14))
        self.chat_toggle_btn.setFixedHeight(24)
        self.chat_toggle_btn.setToolTip("AI Chat Assistant (Alt+I)")
        self.chat_toggle_btn.clicked.connect(self.toggle_chat_dock)
        self.chat_toggle_btn.hide()

        window.menu_registry.register(self._build_menu_contribution())
        window.register_menu_state_listener(self._sync_menu_states)
        window.rebuild_menubar()

    def _build_menu_contribution(self) -> MenuContribution:
        return MenuContribution(
            menu_id=AGENT_MENU_ID,
            title="AI Agent",
            parent_menu="tools",
            order=60,
            items=(
                MenuItemSpec(
                    item_id="agent.chat_dock",
                    label="AI Chat Dock",
                    shortcut="Alt+I",
                    checkable=True,
                    order=5,
                    handler=self.toggle_chat_dock,
                ),
                MenuItemSpec(
                    item_id="agent.pick_element",
                    label="Pick UI Element for Chat",
                    shortcut="Alt+Shift+P",
                    checkable=True,
                    order=8,
                    handler=self.toggle_element_picker,
                ),
                MenuItemSpec(
                    item_id="agent.settings",
                    label="Agent && MCP Settings...",
                    separator_before=True,
                    order=10,
                    handler=self.open_agent_settings_dialog,
                ),
                MenuItemSpec(
                    item_id="agent.external",
                    label="External Agent (MCP)...",
                    order=15,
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

    def _confirm_can_tx_adaptive(self, request: CanTxConfirmationRequest) -> CanTxApprovalDecision:
        if self.chat_agent.is_busy and self.window.dock_host.is_dock_visible(AGENT_DOCK_ID):
            loop = QEventLoop(self.chat_dock)
            result_box: list[CanTxApprovalDecision] = []

            def _on_decided(dec: CanTxApprovalDecision) -> None:
                result_box.append(dec)
                loop.quit()

            self.chat_dock.show_inline_can_tx_confirm(request, _on_decided)
            loop.exec()
            return result_box[0] if result_box else CanTxApprovalDecision("deny", "Cancelled")
        dlg = CanTxConfirmDialog(request, parent=self.window)
        dlg.exec()
        return dlg.decision()

    def attach_to_chat(self, attachment: UiAttachment, *, show_dock: bool = True) -> bool:
        """Attach a UiAttachment chip to the AI Chat composer and reveal the dock."""
        if show_dock and not self.window.dock_host.is_dock_visible(AGENT_DOCK_ID):
            self.window.dock_host.set_dock_visible(AGENT_DOCK_ID, visible=True)
            self._refresh_chrome()
        added = self.chat_dock.add_attachment(attachment)
        if added:
            self.window.toasts.push(f"Attached to AI Chat · {attachment.label}")
        return added

    def toggle_chat_dock(self) -> None:
        visible = self.window.dock_host.is_dock_visible(AGENT_DOCK_ID)
        self.window.dock_host.set_dock_visible(AGENT_DOCK_ID, visible=not visible)
        self._refresh_chrome()

    def _hide_chat_dock(self) -> None:
        self.window.dock_host.set_dock_visible(AGENT_DOCK_ID, visible=False)
        self._refresh_chrome()

    def toggle_element_picker(self) -> None:
        if self.element_picker.active:
            self.element_picker.stop(emit_cancel=True)
        else:
            self.element_picker.start()
            self.window.toasts.push(
                "Pick Element active: click any dashboard element (Esc to cancel)"
            )
        self._refresh_chrome()

    def _on_element_picked(self, att: UiAttachment) -> None:
        self.attach_to_chat(att, show_dock=True)
        self._refresh_chrome()

    def _on_picker_cancelled(self) -> None:
        self._refresh_chrome()

    def _on_chat_status_changed(self, status: str) -> None:
        self._chat_status = status
        self._refresh_chrome()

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
            if url is not None and url != "":
                self.window.toasts.push(f"Local MCP server listening on {url}")

    def toggle_auto_start(self) -> None:
        ctrl = self.window.controller
        agent_cfg = ctrl.settings.agent
        updated_agent = replace(agent_cfg, mcp_auto_start=not agent_cfg.mcp_auto_start)
        ctrl.store_settings(agent=updated_agent)
        ctrl.flush_settings()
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

    def _load_models_for_dialog(self, engine_name: str, binary_override: str) -> ModelCatalog:
        return self.chat_agent.load_models(
            engine_name=engine_name,
            binary_override=binary_override,
            force=True,
        )

    def open_agent_settings_dialog(self) -> None:
        ctrl = self.window.controller
        prev = ctrl.settings.agent
        dlg = AgentSettingsDialog(
            prev,
            on_load_models=self._load_models_for_dialog,
            dialogs=self.window.services.dialogs,
            parent=self.window,
        )
        if dlg.exec() == dlg.DialogCode.Accepted:
            updated = dlg.result_settings()
            if updated is not None:
                ctrl.store_settings(agent=updated)
                ctrl.flush_settings()
                self.server.preferred_port = int(updated.mcp_port)
                if updated.repo_root != prev.repo_root:
                    reload_fn = getattr(self.server, "reload_repo_proxies", None)
                    if callable(reload_fn):
                        reload_fn(updated)
                if self.server.running and updated.mcp_port != prev.mcp_port:
                    self.server.stop()
                    self.start_server()
                self.chat_dock.refresh_engine_badge()
                self.window.toasts.push(
                    f"Agent settings saved ({updated.engine or 'unconfigured'})"
                )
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

    def _sync_menu_states(self, actions: Mapping[str, QAction] | None = None) -> None:
        menu_actions: Mapping[str, QAction] = (
            cast("Mapping[str, QAction]", getattr(self.window, "_menu_actions", {}))
            if actions is None
            else actions
        )
        chat_act = menu_actions.get("agent.chat_dock")
        if chat_act is not None:
            chat_act.setChecked(self.window.dock_host.is_dock_visible(AGENT_DOCK_ID))
        pick_act = menu_actions.get("agent.pick_element")
        if pick_act is not None:
            pick_act.setChecked(self.element_picker.active)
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

    def _on_theme_changed(self, theme: ThemeTokens) -> None:
        self.chat_dock.set_theme(theme)
        self._refresh_chrome()

    def _refresh_chrome(self) -> None:
        t = self.window.theme
        if self.server.running and self.server.port is not None:
            self.status_pill.setText(f"MCP: {self.server.port}")
            self.status_pill.setProperty("active", "true")
        else:
            self.status_pill.setText("MCP: off")
            self.status_pill.setProperty("active", "false")
        self.status_pill.setStyleSheet("")
        self.status_pill.style().unpolish(self.status_pill)
        self.status_pill.style().polish(self.status_pill)

        chat_open = self.window.dock_host.is_dock_visible(AGENT_DOCK_ID)
        icon_color = t.text if chat_open else t.soft
        if self._chat_status == "waiting_question":
            dock_label = "AI Agent ?"
            icon_color = t.amber
            self.chat_toggle_btn.setStyleSheet(f"color: {t.amber}; font-weight: 700;")
        elif self._chat_status in {"running", "compacting"}:
            dock_label = "AI Agent *"
            icon_color = t.cyan
            self.chat_toggle_btn.setStyleSheet(f"color: {t.cyan}; font-weight: 700;")
        else:
            dock_label = "AI Agent"
            self.chat_toggle_btn.setStyleSheet("")
        self.chat_toggle_btn.setText(dock_label)
        self.window.dock_host.set_dock_title(AGENT_DOCK_ID, dock_label)
        ico_s = scaled_px(14)
        self.chat_toggle_btn.setFixedHeight(scaled_px(24))
        self.chat_toggle_btn.setIconSize(QSize(ico_s, ico_s))
        chat_icon = render_icon("sparkle", icon_color, ico_s)
        self.chat_toggle_btn.setIcon(chat_icon)
        self.window.dock_host.set_dock_icon(AGENT_DOCK_ID, chat_icon)
        self.chat_toggle_btn.setProperty("active", "true" if chat_open else "false")
        self.chat_toggle_btn.style().unpolish(self.chat_toggle_btn)
        self.chat_toggle_btn.style().polish(self.chat_toggle_btn)
        self.chat_dock.refresh_engine_badge()
        sync_fn = getattr(self.window, "_sync_menu_states", None)
        if callable(sync_fn):
            sync_fn(force=True)

    def on_plugins_reloaded(self) -> None:
        """Refresh plugin-contributed MCP tools and read-only servers after live plugin reload."""
        self.server.reload_plugin_tools()
        self.server.reload_plugin_servers()

    def shutdown(self) -> None:
        self.element_picker.stop(emit_cancel=False)
        self.chat_dock.shutdown()
        self.chat_agent.close()
        self.bridge.close()
        self.server.stop()
        if self._temp_dir is not None:
            with contextlib.suppress(OSError):
                self._temp_dir.cleanup()
            self._temp_dir = None


def install_agent_plugin(
    window: DashboardMainWindow,
    *,
    config_dir: Path | None = None,
    auto_start: bool | None = None,
    write_runtime_file: bool | None = None,
    engine_factory: EngineFactory | None = None,
) -> AgentWorkbenchPlugin:
    """Attach the local MCP & embedded AI Chat workbench plugin to ``window``."""
    plugin = AgentWorkbenchPlugin(
        window,
        config_dir=config_dir,
        auto_start=auto_start,
        write_runtime_file=write_runtime_file,
        engine_factory=engine_factory,
    )
    window.__dict__["agent_plugin"] = plugin
    return plugin
