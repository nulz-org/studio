"""Toolkit-free local MCP server, protocol, grants, bridge, and stdio proxy."""

from tools.can_dashboard.mcp.bridge import (
    HeadlessWorkbenchBridge,
    UiFocusSnapshot,
    WorkbenchBridge,
)
from tools.can_dashboard.mcp.connect_snippets import (
    AGENT_CLIENT_LABELS,
    AGENT_CLIENTS,
    MCP_SERVER_KEY,
    build_connect_snippet,
    client_hint,
    default_stdio_command,
    effective_transport,
    snippet_filename,
    snippet_language,
)
from tools.can_dashboard.mcp.errors import (
    BridgeClosedError,
    ConflictError,
    McpToolError,
    NotFoundError,
    SafetyDeniedError,
    ValidationError,
)
from tools.can_dashboard.mcp.grants import (
    MCP_TOKEN_ENV,
    MCP_URL_ENV,
    AgentGrant,
    AgentGrants,
    AuthStore,
    ConnectionGrant,
    ToolActivity,
)
from tools.can_dashboard.mcp.protocol import McpProtocolHandler, ToolRegistry, ToolSpec
from tools.can_dashboard.mcp.read_result import ReadResults
from tools.can_dashboard.mcp.server import DashboardMcpServer
from tools.can_dashboard.mcp.stdio_proxy import (
    resolve_stdio_target,
    run_stdio_proxy,
    serve_stdio_proxy,
)

__all__ = [
    "AGENT_CLIENTS",
    "AGENT_CLIENT_LABELS",
    "AgentGrant",
    "AgentGrants",
    "AuthStore",
    "BridgeClosedError",
    "ConflictError",
    "ConnectionGrant",
    "DashboardMcpServer",
    "HeadlessWorkbenchBridge",
    "MCP_SERVER_KEY",
    "MCP_TOKEN_ENV",
    "MCP_URL_ENV",
    "McpProtocolHandler",
    "McpToolError",
    "NotFoundError",
    "ReadResults",
    "SafetyDeniedError",
    "ToolActivity",
    "ToolRegistry",
    "ToolSpec",
    "UiFocusSnapshot",
    "ValidationError",
    "WorkbenchBridge",
    "build_connect_snippet",
    "client_hint",
    "default_stdio_command",
    "effective_transport",
    "resolve_stdio_target",
    "run_stdio_proxy",
    "serve_stdio_proxy",
    "snippet_filename",
    "snippet_language",
]
