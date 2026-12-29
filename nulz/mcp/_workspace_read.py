"""Workspace catalog metadata and full/scoped workspace snapshot serialization for MCP."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nulz.mcp.errors import NotFoundError, ValidationError
from nulz.workspace import GRID_COLS, GRID_MAX_COLS, grid_cols_for

if TYPE_CHECKING:
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import UiFocusSnapshot
    from nulz.workspace import Workspace

WIDGET_CATALOG: list[dict[str, Any]] = [
    {
        "type": "instrument",
        "default": [4, 3],
        "min": [3, 3],
        "channels": "1",
        "options": "face ('history'|'plain'), min, max, alerts, alert_mode ('any'|'all')",
    },
    {
        "type": "scale",
        "default": [4, 3],
        "min": [3, 3],
        "channels": "1",
        "options": "face ('scale'), min, max, alerts, alert_mode ('any'|'all')",
    },
    {
        "type": "plot",
        "default": [14, 9],
        "min": [4, 3],
        "channels": "many",
        "options": (
            "yMode ('auto'|'shared'|'normalized'), panes (list[list[key]]), "
            "alerts, alert_mode ('any'|'all')"
        ),
    },
    {
        "type": "table",
        "default": [7, 9],
        "min": [4, 3],
        "channels": "many",
        "options": (
            "paired (bool), extrema (bool), mean (bool), history (bool), "
            "alerts, alert_mode ('any'|'all')"
        ),
    },
    {
        "type": "bars",
        "default": [7, 6],
        "min": [4, 3],
        "channels": "many",
        "options": (
            "orientation ('vertical'|'horizontal'), "
            "scaleMode ('auto'|'fixed'|'per-channel'), min, max, alerts, alert_mode ('any'|'all')"
        ),
    },
    {
        "type": "timers",
        "default": [10, 5],
        "min": [4, 3],
        "channels": "0",
        "options": "ranges ([{from, to}])",
    },
    {
        "type": "road_dyno",
        "default": [14, 9],
        "min": [8, 6],
        "channels": "0",
        "options": "preset, curb_weight_kg, drivetrain_loss_pct, drag_coeff, frontal_area_m2",
    },
    {
        "type": "note",
        "default": [8, 8],
        "min": [4, 3],
        "channels": "0",
        "options": (
            "markdown (GFM string with tables/checklists/rom:// links), "
            "images ([{id,name,mime,data_b64}]), image_paths ([local file paths])"
        ),
    },
    {
        "type": "rom3d",
        "default": [14, 10],
        "min": [8, 6],
        "channels": "0",
        "options": (
            "table_id, display_mode ('table'|'surface'), fit_to_card (bool), "
            "heatmap (bool), crosshair (bool), trail (bool), cell_overlay ('hits'|'avg'|'off')"
        ),
        "sizing_hint": (
            "Toolbar requires roughly w >= 7 (recommended min w >= 8, h >= 6); for tall "
            "3D tables (>12 rows) with fit_to_card=true, allocate h >= 10..14 so scaled cell "
            "labels stay readable."
        ),
    },
    {
        "type": "rom2d",
        "default": [12, 7],
        "min": [6, 5],
        "channels": "0",
        "options": (
            "table_id, display_mode ('curve'|'table'; unset defaults to 'table' for discrete "
            "string-labeled X axes, else 'curve'), fit_to_card (bool), crosshair (bool)"
        ),
        "sizing_hint": (
            "Curve view clips the lower plot and X-axis ticks below h=5 (keep h >= 5 for curves; "
            "compact table view can use h >= 3..4). Widen or set fit_to_card=true for wide tables."
        ),
    },
    {
        "type": "romparams",
        "default": [10, 9],
        "min": [6, 5],
        "channels": "0",
        "options": "category (string prefix, e.g. 'Rotational Idle')",
        "sizing_hint": (
            "Allocate w >= 8 for readable parameter names and value editors; increase h for "
            "categories with many scalar or switch parameters."
        ),
    },
]


def strip_large_note_blobs(ws_dict: dict[str, Any]) -> dict[str, Any]:
    """Strip inline base64 image payloads from Note widgets in a serialized workspace dict."""
    for tab in ws_dict.get("tabs", ()):
        for widget in tab.get("widgets", ()):
            opts = widget.get("options")
            if (
                widget.get("type") == "note"
                and isinstance(opts, dict)
                and isinstance(opts.get("images"), list)
            ):
                opts["images"] = [
                    {
                        "id": str(im.get("id", "")),
                        "name": str(im.get("name", "")),
                        "mime": str(im.get("mime", "image/png")),
                        "has_data": bool(im.get("data_b64")),
                    }
                    for im in opts["images"]
                    if isinstance(im, dict)
                ]
    return ws_dict


def parse_workspace_scope_args(args: dict[str, Any]) -> tuple[str | None, bool]:
    """Validate optional ``tab_id`` and ``active_only`` scoping parameters."""
    raw_tab_id: object = args.get("tab_id")
    tab_id: str | None = None
    if raw_tab_id is not None:
        if not isinstance(raw_tab_id, str):
            raise ValidationError("tab_id must be a non-empty string.")
        cleaned = raw_tab_id.strip()
        if not cleaned:
            raise ValidationError("tab_id must be a non-empty string.")
        tab_id = cleaned

    raw_active_only: object = args.get("active_only", False)
    if not isinstance(raw_active_only, bool):
        raise ValidationError("active_only must be a boolean.")
    active_only: bool = raw_active_only

    if tab_id is not None and active_only:
        raise ValidationError("Specify either tab_id or active_only=True, not both.")
    return tab_id, active_only


def build_workspace_snapshot(
    ctrl: DashboardController,
    ws: Workspace,
    focus: UiFocusSnapshot,
    *,
    tab_id: str | None = None,
    active_only: bool = False,
) -> dict[str, Any]:
    """Serialize either a full workspace payload or a compact single-tab scoped payload."""
    if tab_id is not None or active_only:
        if tab_id is not None:
            target = next((t for t in ws.tabs if t.id == tab_id), None)
            if target is None:
                raise NotFoundError(f"Unknown tab_id: {tab_id!r}")
        else:
            target = ws.active_tab
        scoped_ws: dict[str, Any] = {
            "version": ws.version,
            "active": ws.active_tab_id,
            "tabs": [target.to_dict()] if target is not None else [],
        }
        cols = (
            grid_cols_for(target.widgets, min_cols=GRID_COLS) if target is not None else GRID_COLS
        )
        return {
            "scoped": True,
            "tab_id": target.id if target is not None else None,
            "tabs_count": len(ws.tabs),
            "workspace": strip_large_note_blobs(scoped_ws),
            "grid_cols": cols,
            "grid_min_cols": GRID_COLS,
            "grid_max_cols": GRID_MAX_COLS,
            "ui": focus.to_dict(),
        }

    active = ws.active_tab
    active_cols = (
        grid_cols_for(active.widgets, min_cols=GRID_COLS) if active is not None else GRID_COLS
    )
    tab_grid_cols = {tab.id: grid_cols_for(tab.widgets, min_cols=GRID_COLS) for tab in ws.tabs}
    return {
        "workspace": strip_large_note_blobs(ws.to_dict()),
        "widget_catalog": WIDGET_CATALOG,
        "grid_cols": active_cols,
        "grid_min_cols": GRID_COLS,
        "grid_max_cols": GRID_MAX_COLS,
        "tab_grid_cols": tab_grid_cols,
        "ui": focus.to_dict(),
        "presets": [
            {"id": p.id, "name": p.name, "tabs_count": len(p.workspace.tabs)}
            for p in ctrl.settings.presets
        ],
        "settings": {
            "theme": ctrl.settings.theme,
            "ui_rate": ctrl.settings.ui_rate,
            "dock_widths": dict(ctrl.settings.dock_widths),
            "record_trc": ctrl.settings.record_trc,
            "show_fps_overlay": ctrl.settings.show_fps_overlay,
        },
    }
