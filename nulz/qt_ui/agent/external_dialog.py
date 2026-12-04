"""External Agent (MCP) connection configuration dialog."""

from __future__ import annotations

from typing import Callable

from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.mcp.connect_snippets import (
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
from tools.can_dashboard.mcp.server import DashboardMcpServer
from tools.can_dashboard.qt_ui.theme import MONO_CSS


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

        # Server status row
        status_row = QHBoxLayout()
        self.status_label = QLabel()
        self.status_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        status_row.addWidget(self.status_label, 1)

        self.toggle_btn = QPushButton("Stop Server")
        self.toggle_btn.clicked.connect(self._handle_toggle_server)
        status_row.addWidget(self.toggle_btn)
        root.addLayout(status_row)

        # Client / mode / transport selectors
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

        # Target file / command caption + copy button
        snippet_head = QHBoxLayout()
        self.filename_label = QLabel()
        self.filename_label.setStyleSheet(f"font-family: {MONO_CSS};")
        self.filename_label.setProperty("role", "muted")
        snippet_head.addWidget(self.filename_label, 1)

        self.copy_snippet_btn = QPushButton("Copy Configuration")
        self.copy_snippet_btn.setProperty("accent", "true")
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

        # Token & footer row
        footer = QHBoxLayout()
        self.copy_token_btn = QPushButton("Copy Token")
        self.copy_token_btn.clicked.connect(self._copy_token)
        footer.addWidget(self.copy_token_btn)

        self.rotate_btn = QPushButton("Rotate Token...")
        self.rotate_btn.clicked.connect(self._handle_rotate_token)
        footer.addWidget(self.rotate_btn)

        footer.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        self.refresh()

    def selected_client(self) -> AgentClient:
        return self.client_combo.currentData()

    def selected_mode(self) -> ClientMode:
        return self.mode_combo.currentData()

    def selected_transport(self) -> McpTransport:
        return self.transport_combo.currentData()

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
                self.transport_combo.blockSignals(True)
                self.transport_combo.setCurrentIndex(stdio_idx)
                self.transport_combo.blockSignals(False)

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
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.snippet_view.toPlainText())
        self.copy_snippet_btn.setText("Copied")

    def _copy_token(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.server.auth.token)
        self.copy_token_btn.setText("Token Copied")

    def _handle_toggle_server(self) -> None:
        if self._on_toggle_server is not None:
            self._on_toggle_server()
        else:
            if self.server.running:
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
