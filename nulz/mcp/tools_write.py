"""Mutating workbench, replay, recording, virtual, ROM, and UI MCP tools."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.mcp.tools_write_common import (
    _ALLOWED_AGENT_UI_KEYS,
    _ALLOWED_UI_SETTINGS_KEYS,
    _SAFE_STEM_RE,
    _parse_cell_coords,
    _require_finite_num,
    _require_rom_session,
    _require_strict_int,
    _safe_filename,
    _unique_timestamped_path,
    _workspace_with_tab,
)
from nulz.mcp.tools_write_replay import register_write_replay_tools
from nulz.mcp.tools_write_rom import register_write_rom_tools
from nulz.mcp.tools_write_rom_edit import register_write_rom_edit_tools
from nulz.mcp.tools_write_ui import register_write_ui_tools
from nulz.mcp.tools_write_virtuals import register_write_virtual_tools
from nulz.mcp.tools_write_workspace import register_write_workspace_tools

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.mcp.protocol import ToolRegistry

__all__ = [
    "_ALLOWED_AGENT_UI_KEYS",
    "_ALLOWED_UI_SETTINGS_KEYS",
    "_SAFE_STEM_RE",
    "_parse_cell_coords",
    "_require_finite_num",
    "_require_rom_session",
    "_require_strict_int",
    "_safe_filename",
    "_unique_timestamped_path",
    "_workspace_with_tab",
    "register_write_tools",
]


def register_write_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register all Phase 2 mutating tools (plus validate_virtual_formula and capture image)."""
    register_write_replay_tools(registry, bridge)
    register_write_virtual_tools(registry, bridge)
    register_write_rom_tools(registry, bridge)
    register_write_rom_edit_tools(registry, bridge)
    register_write_workspace_tools(registry, bridge)
    register_write_ui_tools(registry, bridge)
