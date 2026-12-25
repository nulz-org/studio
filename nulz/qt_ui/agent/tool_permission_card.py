"""Inline ToolPermissionCard for approving external MCP or local CLI tool calls."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_ids


class ToolPermissionCard(QFrame):
    """Compact inline approval card for external MCP or local CLI tool requests."""

    decided = Signal(str, str)  # (request_id, decision)

    def __init__(
        self,
        payload: dict[str, Any],
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.request_id = str(payload.get("request_id") or "")
        self.payload = dict(payload)
        self._theme = theme
        self.setObjectName("AgentPermissionCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)

        is_mcp = bool(payload.get("is_mcp", False))
        server_name = str(payload.get("server_name") or "").strip()
        tool_name = str(payload.get("tool_name") or "").strip()
        display_label = str(payload.get("display_label") or tool_name or "tool")
        args_preview = str(payload.get("arguments_preview") or "").strip()

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        kind_prefix = "MCP Tool Permission" if is_mcp else "CLI Tool Permission"
        self.header_label = QLabel(kind_prefix, self)
        self.header_label.setWordWrap(True)
        root.addWidget(self.header_label)

        self.tool_label = QLabel(display_label, self)
        self.tool_label.setWordWrap(True)
        self.tool_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.tool_label)

        self.args_label: QLabel | None = None
        if args_preview:
            clipped = args_preview if len(args_preview) <= 260 else args_preview[:257] + "..."
            lbl = QLabel(clipped, self)
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            root.addWidget(lbl)
            self.args_label = lbl

        self._add_action_rows(root, is_mcp=is_mcp, server_name=server_name, tool_name=tool_name)
        set_ui_ids(
            (
                (self, "agent.card.tool_permission"),
                (self.deny_btn, "agent.card.tool_permission.deny_btn"),
                (self.allow_once_btn, "agent.card.tool_permission.allow_once_btn"),
                (self.allow_scope_btn, "agent.card.tool_permission.allow_scope_btn"),
                (self.allow_all_btn, "agent.card.tool_permission.allow_all_btn"),
            )
        )
        self.set_theme(theme)

    def _add_action_rows(
        self,
        root: QVBoxLayout,
        *,
        is_mcp: bool,
        server_name: str,
        tool_name: str,
    ) -> None:
        # Two tidy button rows so all 4 choices fit comfortably inside a 320px dock.
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 2, 0, 0)
        row1.setSpacing(6)

        self.deny_btn = QPushButton("Deny", self)
        self.deny_btn.setFixedHeight(26)
        self.deny_btn.clicked.connect(lambda: self._resolve("deny"))
        row1.addWidget(self.deny_btn, 1)

        self.allow_once_btn = QPushButton("Allow Once", self)
        self.allow_once_btn.setFixedHeight(26)
        self.allow_once_btn.setDefault(True)
        self.allow_once_btn.clicked.connect(lambda: self._resolve("allow_once"))
        row1.addWidget(self.allow_once_btn, 1)
        root.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(6)

        scope_text = f"Allow {server_name}" if (is_mcp and server_name) else "Allow Tool (Session)"
        if len(scope_text) > 22:
            scope_text = "Allow Server (Session)"
        self.allow_scope_btn = QPushButton(scope_text, self)
        self.allow_scope_btn.setFixedHeight(26)
        self.allow_scope_btn.setToolTip(
            f"Allow all calls from {server_name or tool_name} for this chat session"
        )
        self.allow_scope_btn.clicked.connect(lambda: self._resolve("allow_scope_session"))
        row2.addWidget(self.allow_scope_btn, 1)

        self.allow_all_btn = QPushButton("Allow All (Session)", self)
        self.allow_all_btn.setFixedHeight(26)
        self.allow_all_btn.setToolTip(
            "Auto-approve all MCP servers and CLI tools for the rest of this chat session"
        )
        self.allow_all_btn.clicked.connect(lambda: self._resolve("allow_all_session"))
        row2.addWidget(self.allow_all_btn, 1)
        root.addLayout(row2)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"QFrame#AgentPermissionCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.cyan}; border-radius: 7px; }}"
        )
        self.header_label.setStyleSheet(
            f"font-weight: 700; font-size: 11px; color: {theme.cyan}; background: transparent;"
        )
        self.tool_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; "
            f"color: {theme.text}; background: transparent;"
        )
        if self.args_label is not None:
            self.args_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.soft}; "
                f"background: {theme.cell}; border: 1px solid {theme.thin}; "
                "border-radius: 4px; padding: 4px 6px;"
            )
        accent_bg = "#1d3d5a" if theme.is_dark else "#dbeafe"
        accent_border = "#3b82f6" if theme.is_dark else "#2563eb"
        self.allow_once_btn.setStyleSheet(
            f"QPushButton {{ background: {accent_bg}; border: 1px solid {accent_border}; "
            f"border-radius: 5px; color: {theme.text}; font-weight: 600; padding: 0 8px; }}"
        )
        btn_css = (
            f"QPushButton {{ background: {theme.cell}; border: 1px solid {theme.line}; "
            f"border-radius: 5px; color: {theme.soft}; padding: 0 8px; }}"
            f"QPushButton:hover {{ border-color: {theme.muted}; color: {theme.text}; }}"
        )
        self.deny_btn.setStyleSheet(btn_css)
        self.allow_scope_btn.setStyleSheet(btn_css)
        self.allow_all_btn.setStyleSheet(btn_css)

    def _resolve(self, decision: str) -> None:
        for btn in (self.deny_btn, self.allow_once_btn, self.allow_scope_btn, self.allow_all_btn):
            btn.setEnabled(False)
        self.decided.emit(self.request_id, decision)
