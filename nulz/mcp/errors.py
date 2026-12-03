"""Typed error hierarchy for dashboard MCP tools and bridges."""

from __future__ import annotations


class McpToolError(Exception):
    """Base error mapped to an MCP tool error response."""

    code: str = "tool_error"


class ValidationError(McpToolError):
    """Invalid or out-of-range tool arguments."""

    code = "validation_error"


class NotFoundError(McpToolError):
    """Requested resource (table, channel, widget, tab, session) does not exist."""

    code = "not_found"


class ConflictError(McpToolError):
    """Optimistic concurrency mismatch, stale snapshot revision, or state conflict."""

    code = "conflict"


class SafetyDeniedError(McpToolError):
    """Operation blocked by safety policy or missing user confirmation."""

    code = "safety_denied"


class BridgeClosedError(McpToolError):
    """Dashboard window or controller is closing and cannot serve tool calls."""

    code = "bridge_closed"
