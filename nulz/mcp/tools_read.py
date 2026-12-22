"""Phase 1 read-only MCP tools for telemetry, raw CAN monitor, ROM, and workspace."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.mcp.tools_read_rom import register_read_rom_tools
from nulz.mcp.tools_read_series import (
    _eval_predicate,
    _parse_int_list,
    _parse_optional_can_id,
    _resolve_series_bounds,
    register_read_series_tools,
)
from nulz.mcp.tools_read_state import (
    _connection_section,
    _decoder_identities,
    _finite_or_none,
    _health_section,
    _percentile,
    _recording_section,
    _replay_section,
    _rom_summary,
    _workspace_summary,
    register_read_state_tools,
)

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.mcp.protocol import ToolRegistry
    from nulz.mcp.read_result import ReadResults

__all__ = [
    "_connection_section",
    "_decoder_identities",
    "_eval_predicate",
    "_finite_or_none",
    "_health_section",
    "_parse_int_list",
    "_parse_optional_can_id",
    "_percentile",
    "_recording_section",
    "_replay_section",
    "_resolve_series_bounds",
    "_rom_summary",
    "_workspace_summary",
    "register_read_tools",
]


def register_read_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register all Phase 1 read-only MCP tools on ``registry``."""
    register_read_state_tools(registry, bridge, read_results)
    register_read_series_tools(registry, bridge, read_results)
    register_read_rom_tools(registry, bridge, read_results)
