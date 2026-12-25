"""External Agent (MCP) connection configuration dialog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz.mcp.connect_snippets import (
    AGENT_CLIENT_LABELS,
    AGENT_CLIENTS,
    AgentClient,
    ClientMode,
    McpTransport,
    build_connect_snippet,
    client_hint,
    effective_transport,
    snippet_filename,
)
from nulz.qt_ui.agent._helpers import opt_clipboard
from nulz.qt_ui.theme import MONO_CSS
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.mcp.server import DashboardMcpServer


class ExternalAgentDialog(QDialog):
    """Display local MCP server status, token controls, and client config snippets."""

    def __init__(
        self,
        server: DashboardMcpServer,
        *,
        on_toggle_server: Callable[[], None] | None = None,
        on_rotate_token: Callable[[], str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.server = server
        self._on_toggle_server = on_toggle_server
        self._on_rotate_token = on_rotate_token
        self.setWindowTitle("External Agent (MCP)")
        self.setMinimumSize(640, 480)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(
            "Connect an external CLI or desktop AI agent to this running dashboard over "
            "the loopback MCP server. Changes and queries apply to this live session."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self._build_status_and_pickers(root)
        self._build_snippet_and_footer(root)
        set_ui_ids(
            (
                (self, "dialog.external_agent"),
                (self.status_label, "dialog.external_agent.status"),
                (self.toggle_btn, "dialog.external_agent.toggle_btn"),
                (self.client_combo, "dialog.external_agent.client"),
                (self.mode_combo, "dialog.external_agent.mode"),
                (self.transport_combo, "dialog.external_agent.transport"),
                (self.copy_snippet_btn, "dialog.external_agent.copy_snippet_btn"),
                (self.snippet_view, "dialog.external_agent.snippet"),
                (self.copy_token_btn, "dialog.external_agent.copy_token_btn"),
                (self.rotate_btn, "dialog.external_agent.rotate_btn"),
            )
        )
        self.refresh()

    def _build_status_and_pickers(self, root: QVBoxLayout) -> None:
        status_row = QHBoxLayout()
        self.status_label = QLabel()
        self.status_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        status_row.addWidget(self.status_label, 1)

        self.toggle_btn = QPushButton("Stop Server")
        self.toggle_btn.clicked.connect(self._handle_toggle_server)
        status_row.addWidget(self.toggle_btn)
        root.addLayout(status_row)

        picker_row = QHBoxLayout()
        picker_row.setSpacing(8)

        picker_row.addWidget(QLabel("Client:"))
        self.client_combo = QComboBox(self)
        for cid in AGENT_CLIENTS:
            self.client_combo.addItem(AGENT_CLIENT_LABELS[cid], cid)
        self.client_combo.currentIndexChanged.connect(self.refresh)
        picker_row.addWidget(self.client_combo, 1)

        picker_row.addWidget(QLabel("Mode:"))
        self.mode_combo = QComboBox(self)
        self.mode_combo.addItem("CLI", "cli")
        self.mode_combo.addItem("Desktop App", "desktop")
        self.mode_combo.currentIndexChanged.connect(self.refresh)
        picker_row.addWidget(self.mode_combo)

        picker_row.addWidget(QLabel("Transport:"))
        self.transport_combo = QComboBox(self)
        self.transport_combo.addItem("HTTP", "http")
        self.transport_combo.addItem("Local process (stdio)", "stdio")
        self.transport_combo.currentIndexChanged.connect(self.refresh)
        picker_row.addWidget(self.transport_combo)
        root.addLayout(picker_row)

    def _build_snippet_and_footer(self, root: QVBoxLayout) -> None:
        snippet_head = QHBoxLayout()
        self.filename_label = QLabel()
        self.filename_label.setStyleSheet(f"font-family: {MONO_CSS};")
        self.filename_label.setProperty("role", "muted")
        snippet_head.addWidget(self.filename_label, 1)

        self.copy_snippet_btn = QPushButton("Copy Configuration")
        self.copy_snippet_btn.setDefault(True)
        self.copy_snippet_btn.clicked.connect(self._copy_snippet)
        snippet_head.addWidget(self.copy_snippet_btn)
        root.addLayout(snippet_head)

        self.snippet_view = QPlainTextEdit(self)
        self.snippet_view.setReadOnly(True)
        self.snippet_view.setTabChangesFocus(True)
        self.snippet_view.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 12px;")
        root.addWidget(self.snippet_view, 1)

        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)
        self.hint_label.setProperty("role", "muted")
        root.addWidget(self.hint_label)

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.copy_token_btn = box.addButton("Copy Token", QDialogButtonBox.ButtonRole.ActionRole)
        self.copy_token_btn.clicked.connect(self._copy_token)
        self.rotate_btn = box.addButton("Rotate Token...", QDialogButtonBox.ButtonRole.ResetRole)
        self.rotate_btn.clicked.connect(self._handle_rotate_token)
        box.rejected.connect(self.accept)
        root.addWidget(box)

    def selected_client(self) -> AgentClient:
        raw = str(self.client_combo.currentData() or "")
        for cid in AGENT_CLIENTS:
            if cid == raw:
                return cid
        return AGENT_CLIENTS[0]

    def selected_mode(self) -> ClientMode:
        return "desktop" if self.mode_combo.currentData() == "desktop" else "cli"

    def selected_transport(self) -> McpTransport:
        return "stdio" if self.transport_combo.currentData() == "stdio" else "http"

    def refresh(self) -> None:
        running = self.server.running
        base_url = self.server.base_url or f"http://127.0.0.1:{self.server.preferred_port}"
        if running:
            self.status_label.setText(f"MCP Running · {base_url}/mcp")
            self.toggle_btn.setText("Stop Server")
        else:
            self.status_label.setText("MCP Stopped (start server to accept connections)")
            self.toggle_btn.setText("Start Server")

        client = self.selected_client()
        mode = self.selected_mode()
        is_claude_desktop = client == "claude" and mode == "desktop"
        self.transport_combo.setEnabled(not is_claude_desktop)
        transport = effective_transport(client, mode, self.selected_transport())
        if is_claude_desktop:
            stdio_idx = self.transport_combo.findData("stdio")
            if stdio_idx >= 0 and self.transport_combo.currentIndex() != stdio_idx:
                with QSignalBlocker(self.transport_combo):
                    self.transport_combo.setCurrentIndex(stdio_idx)

        self.filename_label.setText(f"Target: {snippet_filename(client, mode)}")
        snippet = build_connect_snippet(
            client,
            base_url=base_url,
            token=self.server.auth.token,
            mode=mode,
            transport=transport,
        )
        self.snippet_view.setPlainText(snippet)
        self.hint_label.setText(client_hint(client, mode, transport))

    def _copy_snippet(self) -> None:
        clipboard = opt_clipboard()
        if clipboard is not None:
            clipboard.setText(self.snippet_view.toPlainText())
        self.copy_snippet_btn.setText("Copied")

    def _copy_token(self) -> None:
        clipboard = opt_clipboard()
        if clipboard is not None:
            clipboard.setText(self.server.auth.token)
        self.copy_token_btn.setText("Token Copied")

    def _handle_toggle_server(self) -> None:
        if self._on_toggle_server is not None:
            self._on_toggle_server()
        elif self.server.running:
            self.server.stop()
        else:
            self.server.start()
        self.refresh()

    def _handle_rotate_token(self) -> None:
        reply = QMessageBox.question(
            self,
            "Rotate MCP Bearer Token",
            "Generate a new MCP bearer token? Existing external agent configurations "
            "will need the updated token.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._on_rotate_token is not None:
            self._on_rotate_token()
        else:
            self.server.auth.rotate_token()
        self.copy_snippet_btn.setText("Copy Configuration")
        self.copy_token_btn.setText("Copy Token")
        self.refresh()
