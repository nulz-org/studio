"""Typed error hierarchy for MCP tools and bridges."""

from __future__ import annotations


class McpToolError(Exception):
    """Base error mapped to an MCP tool error response."""

    code: str = "tool_error"


class ValidationError(McpToolError):
    """Invalid or out-of-range tool arguments."""

    code: str = "validation_error"


class NotFoundError(McpToolError):
    """Requested resource (table, channel, widget, tab, session) does not exist."""

    code: str = "not_found"


class ConflictError(McpToolError):
    """Optimistic concurrency mismatch, stale snapshot revision, or state conflict."""

    code: str = "conflict"


class SafetyDeniedError(McpToolError):
    """Operation blocked by safety policy or missing user confirmation."""

    code: str = "safety_denied"


class BridgeClosedError(McpToolError):
    """Workbench window or controller is closing and cannot serve tool calls."""

    code: str = "bridge_closed"


__all__ = [
    "BridgeClosedError",
    "ConflictError",
    "McpToolError",
    "NotFoundError",
    "SafetyDeniedError",
    "ValidationError",
]
