"""Shared validation, path, and workspace helpers for mutating MCP tools."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from nulz.extensions import WidgetRegistry, default_widget_registry
from nulz.mcp.errors import McpToolError, ValidationError
from nulz.workspace import TabSpec, Workspace

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_UI_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "theme",
        "ui_rate",
        "record_trc",
        "show_fps_overlay",
        "health_footer_expanded",
        "dock_visibility",
        "color_mode",
        "channel_colors",
        "agent",
    }
)
_ALLOWED_AGENT_UI_KEYS: frozenset[str] = frozenset(
    {
        "rom_edit_policy",
        "auto_compact",
        "mcp_auto_start",
    }
)


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = _SAFE_STEM_RE.sub("_", Path(name).name).strip("._")
    return cleaned or fallback


def _safe_num(val: object) -> object:
    if isinstance(val, float) and not math.isfinite(val):
        return None
    return val


def _require_rom_session(bridge: WorkbenchBridge) -> RomSession:
    session = bridge.rom_session()
    if session is None:
        raise McpToolError("No ROM image is currently loaded.")
    return session


def _parse_cell_coords(raw: object, rows: int, cols: int) -> list[tuple[int, int]]:
    if not isinstance(raw, list) or not raw:
        raise ValidationError("cells must be a non-empty list of [row, col] pairs.")
    out: list[tuple[int, int]] = []
    for item in raw:
        if (
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or type(item[0]) is not int
            or type(item[1]) is not int
        ):
            raise ValidationError(
                f"Invalid cell coordinate {item!r}; expected [row, col] integers."
            )
        r, c = item[0], item[1]
        if not (0 <= r < rows and 0 <= c < cols):
            raise ValidationError(f"Cell [{r}, {c}] out of bounds for table ({rows}x{cols}).")
        out.append((r, c))
    return out


def _require_strict_int(raw: object, name: str) -> int:
    if type(raw) is not int:
        raise ValidationError(f"{name} must be an integer, got {raw!r}.")
    return raw


def _require_finite_num(raw: object, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValidationError(f"{name} must be a finite number, got {raw!r}.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} must be a finite number, got {raw!r}.") from exc
    if not math.isfinite(val):
        raise ValidationError(f"{name} must be finite, got {raw!r}.")
    return val


def _unique_timestamped_path(directory: Path, prefix: str, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
    base = _safe_filename(prefix, "telemetry")
    candidate = directory / f"{base}_{stamp}{suffix}"
    counter = 1
    while candidate.exists() or candidate.with_suffix(".trc").exists():
        candidate = directory / f"{base}_{stamp}_{counter}{suffix}"
        counter += 1
    return candidate


def _workspace_with_tab(ws: Workspace, tab_id: str, new_tab: TabSpec) -> Workspace:
    return replace(ws, tabs=tuple(new_tab if t.id == tab_id else t for t in ws.tabs))


def _widget_registry(bridge: WorkbenchBridge) -> WidgetRegistry:
    ctrl = bridge.controller()
    host = getattr(ctrl, "plugin_host", None)
    widgets = getattr(host, "widgets", None)
    if isinstance(widgets, WidgetRegistry):
        return widgets
    return default_widget_registry()


def _validate_workspace_or_raise(
    ws: Workspace,
    *,
    registry: WidgetRegistry | None = None,
) -> Workspace:
    try:
        return Workspace.from_dict(ws.to_dict(), registry=registry)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
