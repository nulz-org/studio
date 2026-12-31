"""Pure-stdlib JSON-RPC 2.0 MCP protocol dispatcher and tool registry."""

from __future__ import annotations

from nulz_studio_sdk.mcp import (
    BUILTIN_TOOL_OWNER,
    MAX_ACTIVITY_JSON_CHARS,
    MUTATING_ANNOTATIONS,
    READ_ONLY_ANNOTATIONS,
    SUPPORTED_PROTOCOL_VERSIONS,
    ActivityListener,
    McpProtocolHandler,
    ToolActivity,
    ToolRegistry,
    ToolSpec,
    is_tool_call_payload,
)

from nulz import PRODUCT_NAME

CHAT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "ask_user_question",
        "read_chat_attachment",
        "manage_session_agreements",
        "set_session_title",
    }
)

SERVER_INSTRUCTIONS = (
    f"{PRODUCT_NAME} universal ECU workbench MCP server. Provides live and replay "
    "telemetry inspection, raw CAN bus monitoring, event/acceleration analytics, "
    "virtual channels, ROM calibration tables and live tracker state, and "
    "workbench UI state. Large responses return immutable paginated JSON "
    "snapshots with revision, nextOffset, and next continuation arguments."
)

__all__ = [
    "BUILTIN_TOOL_OWNER",
    "CHAT_TOOL_NAMES",
    "MAX_ACTIVITY_JSON_CHARS",
    "MUTATING_ANNOTATIONS",
    "READ_ONLY_ANNOTATIONS",
    "SERVER_INSTRUCTIONS",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "ActivityListener",
    "McpProtocolHandler",
    "ToolActivity",
    "ToolRegistry",
    "ToolSpec",
    "is_tool_call_payload",
]
