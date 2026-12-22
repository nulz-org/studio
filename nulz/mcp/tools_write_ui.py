"""UI presentation settings and workbench screenshot capture MCP tools."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nulz import settings as dashboard_settings
from nulz.channels import COLOR_MODES, is_valid_color_spec
from nulz.mcp.errors import SafetyDeniedError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_write_common import (
    _ALLOWED_AGENT_UI_KEYS,
    _ALLOWED_UI_SETTINGS_KEYS,
    _unique_timestamped_path,
)

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.workspace import Workspace


def _validate_agent_ui_updates(
    raw_agent: object,
    cur_agent: dashboard_settings.AgentSettings,
) -> tuple[dashboard_settings.AgentSettings | None, dict[str, Any]]:
    if not isinstance(raw_agent, dict):
        raise ValidationError("agent must be an object.")
    agent_updates: dict[str, Any] = {}
    for k, v in raw_agent.items():
        if k not in _ALLOWED_AGENT_UI_KEYS:
            raise ValidationError(f"Agent setting {k!r} cannot be updated via update_ui_settings.")
        if k == "rom_edit_policy":
            if v not in dashboard_settings.ROM_EDIT_POLICIES:
                raise ValidationError(
                    f"rom_edit_policy must be one of {dashboard_settings.ROM_EDIT_POLICIES}"
                )
            agent_updates[k] = str(v)
        else:
            if not isinstance(v, bool):
                raise ValidationError(f"agent.{k} must be a boolean.")
            agent_updates[k] = v
    if not agent_updates:
        return None, {}
    return replace(cur_agent, **agent_updates), agent_updates


def _validate_color_updates(
    ws: Workspace, args: dict[str, Any]
) -> tuple[Workspace, dict[str, Any]]:
    next_mode = ws.color_mode
    next_colors = dict(ws.colors)
    applied: dict[str, Any] = {}
    if "color_mode" in args:
        cm = str(args["color_mode"]).strip()
        if cm not in COLOR_MODES:
            raise ValidationError(f"color_mode must be one of {COLOR_MODES}")
        next_mode = cm
        applied["color_mode"] = cm
    if "channel_colors" in args:
        raw_cols = args["channel_colors"]
        if not isinstance(raw_cols, dict):
            raise ValidationError("channel_colors must be an object of {key: color|null}.")
        for ch_key, col_val in raw_cols.items():
            if col_val is None or col_val == "":
                next_colors.pop(str(ch_key), None)
            elif isinstance(col_val, str) and is_valid_color_spec(col_val):
                next_colors[str(ch_key)] = col_val
            else:
                raise ValidationError(f"Invalid color spec {col_val!r} for {ch_key!r}.")
        applied["channel_colors"] = raw_cols
    return replace(ws, color_mode=next_mode, colors=next_colors), applied


def _validate_dock_visibility(raw_docks: object) -> dict[str, bool]:
    if not isinstance(raw_docks, dict):
        raise ValidationError("dock_visibility must be an object of {dock_id: bool}.")
    validated: dict[str, bool] = {}
    for dock_id, vis in raw_docks.items():
        if not isinstance(vis, bool):
            raise ValidationError(f"dock_visibility[{dock_id!r}] must be a boolean.")
        validated[str(dock_id)] = vis
    return validated


@dataclass(frozen=True)
class _ValidatedUiPlan:
    theme: str | None
    fps_overlay: bool | None
    footer_exp: bool | None
    settings_updates: dict[str, Any]
    validated_docks: dict[str, bool] | None
    next_ws: Workspace | None
    applied: dict[str, Any]


def _build_ui_settings_plan(bridge: WorkbenchBridge, args: dict[str, Any]) -> _ValidatedUiPlan:
    ctrl = bridge.controller()
    settings_updates: dict[str, Any] = {}
    applied: dict[str, Any] = {}

    theme = args.get("theme")
    fps_overlay = args.get("show_fps_overlay")
    footer_exp = args.get("health_footer_expanded")
    if theme is not None and not isinstance(theme, str):
        raise ValidationError("theme must be a string.")
    if fps_overlay is not None and not isinstance(fps_overlay, bool):
        raise ValidationError("show_fps_overlay must be a boolean.")
    if footer_exp is not None and not isinstance(footer_exp, bool):
        raise ValidationError("health_footer_expanded must be a boolean.")

    if "ui_rate" in args:
        rate = dashboard_settings.normalize_ui_rate(args["ui_rate"])
        settings_updates["ui_rate"] = rate
        applied["ui_rate"] = rate

    if "record_trc" in args:
        if not isinstance(args["record_trc"], bool):
            raise ValidationError("record_trc must be a boolean.")
        settings_updates["record_trc"] = args["record_trc"]
        applied["record_trc"] = args["record_trc"]

    if "agent" in args:
        next_agent, agent_applied = _validate_agent_ui_updates(args["agent"], ctrl.settings.agent)
        if next_agent is not None:
            settings_updates["agent"] = next_agent
            applied["agent"] = agent_applied

    validated_docks = (
        _validate_dock_visibility(args["dock_visibility"]) if "dock_visibility" in args else None
    )
    next_ws: Workspace | None = None
    if "color_mode" in args or "channel_colors" in args:
        next_ws, color_applied = _validate_color_updates(bridge.workspace(), args)
        applied.update(color_applied)

    return _ValidatedUiPlan(
        theme=theme,
        fps_overlay=fps_overlay,
        footer_exp=footer_exp,
        settings_updates=settings_updates,
        validated_docks=validated_docks,
        next_ws=next_ws,
        applied=applied,
    )


def _apply_ui_settings_plan(bridge: WorkbenchBridge, plan: _ValidatedUiPlan) -> dict[str, Any]:
    applied = dict(plan.applied)
    if plan.theme is not None or plan.fps_overlay is not None or plan.footer_exp is not None:
        bridge.set_ui_flags(
            theme=plan.theme,
            health_footer_expanded=plan.footer_exp,
            fps_overlay=plan.fps_overlay,
        )
        if plan.theme is not None:
            applied["theme"] = bridge.controller().settings.theme
        if plan.fps_overlay is not None:
            applied["show_fps_overlay"] = plan.fps_overlay
        if plan.footer_exp is not None:
            applied["health_footer_expanded"] = plan.footer_exp

    if plan.settings_updates:
        bridge.store_settings(**plan.settings_updates)
    if plan.validated_docks is not None:
        applied["dock_visibility"] = {
            dock_id: bridge.set_dock_visible(dock_id, vis)
            for dock_id, vis in plan.validated_docks.items()
        }
    if plan.next_ws is not None:
        bridge.commit_workspace(plan.next_ws)
    return {"updated": applied}


def _handle_update_ui_settings(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    for key in args:
        if key in dashboard_settings.FORBIDDEN_PERSISTED_KEYS:
            raise SafetyDeniedError(
                f"Setting {key!r} is forbidden in UI settings (CAN connection/transport "
                "parameters are never persisted and must be controlled via control_can_connection)."
            )
        if key not in _ALLOWED_UI_SETTINGS_KEYS:
            raise ValidationError(
                f"Unsupported UI setting key: {key!r}. Allowed: {sorted(_ALLOWED_UI_SETTINGS_KEYS)}"
            )

    def _run() -> dict[str, Any]:
        plan = _build_ui_settings_plan(bridge, args)
        return _apply_ui_settings_plan(bridge, plan)

    return bridge.invoke(_run)


def _handle_capture_workbench_image(
    bridge: WorkbenchBridge, args: dict[str, Any]
) -> dict[str, Any]:
    target = str(args.get("target", "window")).strip()
    if target not in {"window", "canvas", "widget", "dock"}:
        raise ValidationError("target must be 'window', 'canvas', 'widget', or 'dock'.")
    widget_id = str(args.get("widget_id", "")).strip() or None
    dock_id = str(args.get("dock_id", "")).strip() or None
    max_edge = max(128, min(2400, int(args.get("max_edge", 1600))))
    save_artifact = bool(args.get("save_artifact", False))
    if target == "widget" and (widget_id is None or not widget_id):
        raise ValidationError("widget_id is required when target='widget'.")
    if target == "dock" and (dock_id is None or not dock_id):
        raise ValidationError("dock_id is required when target='dock'.")

    png_bytes, width, height = bridge.invoke(
        lambda: bridge.capture_image(
            target, widget_id=widget_id, dock_id=dock_id, max_edge=max_edge
        )
    )
    saved_path: str | None = None
    if save_artifact:
        shots_dir = bridge.invoke(lambda: bridge.artifacts_dir() / "screenshots")
        out_file = _unique_timestamped_path(shots_dir, f"shot_{target}", ".png")
        out_file.write_bytes(png_bytes)
        saved_path = str(out_file)
    meta = {
        "target": target,
        "widget_id": widget_id,
        "dock_id": dock_id,
        "width": int(width),
        "height": int(height),
        "bytes": len(png_bytes),
        "artifact_path": saved_path,
    }
    return {
        "content": [
            {
                "type": "image",
                "data": base64.b64encode(png_bytes).decode("ascii"),
                "mimeType": "image/png",
            },
            {
                "type": "text",
                "text": json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
            },
        ],
        "isError": False,
    }


def register_write_ui_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register UI presentation settings and screenshot capture MCP tools."""
    registry.register(
        ToolSpec(
            name="update_ui_settings",
            description=(
                "Update safe UI presentation settings (theme, ui_rate, docks, colors, FPS "
                "overlay, footer, ROM edit policy). Rejects all CAN transport/connection keys."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "theme": {"type": "string", "enum": ["dark", "day", "light"]},
                    "ui_rate": {"type": "integer"},
                    "record_trc": {"type": "boolean"},
                    "show_fps_overlay": {"type": "boolean"},
                    "health_footer_expanded": {"type": "boolean"},
                    "dock_visibility": {"type": "object"},
                    "color_mode": {"type": "string"},
                    "channel_colors": {"type": "object"},
                    "agent": {"type": "object"},
                },
            },
            handler=lambda args: _handle_update_ui_settings(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="capture_workbench_image",
            description=(
                "Capture a PNG screenshot of the dashboard window, active canvas, a specific "
                "widget (including plots and 2D/3D ROM maps), or a side dock (scaled to <= "
                "max_edge px) for visual inspection and layout verification."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": ["window", "canvas", "widget", "dock"],
                    },
                    "widget_id": {"type": "string"},
                    "dock_id": {"type": "string"},
                    "max_edge": {"type": "integer"},
                    "save_artifact": {"type": "boolean"},
                },
            },
            handler=lambda args: _handle_capture_workbench_image(bridge, args),
            read_only=True,
        )
    )
