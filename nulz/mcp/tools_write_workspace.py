"""Mutating MCP tools for workspace tabs, widgets, and session presets."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nulz.mcp._workspace_widgets import (
    apply_replace_layout,
    apply_widget_add,
    apply_widget_batch,
    apply_widget_update,
    parse_strict_position,
    widget_rect_dict,
)
from nulz.mcp.errors import McpToolError, NotFoundError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_write_common import (
    _parse_cell_coords,
    _require_rom_session,
    _validate_workspace_or_raise,
    _widget_registry,
    _workspace_with_tab,
)
from nulz.workspace import (
    GRID_COLS,
    MAX_PRESETS,
    MAX_TABS,
    MAX_WIDGETS_PER_TAB,
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    delete_workspace_tab,
    find_free_rect,
    grid_cols_for,
    new_id,
    reorder_workspace_tab,
)

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge


def _delete_or_reorder_tab(
    bridge: WorkbenchBridge,
    ws: Workspace,
    tab_id: str,
    action: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    if action == "delete":
        next_ws = delete_workspace_tab(ws, tab_id)
        if next_ws is None:
            raise NotFoundError(f"Unknown tab_id {tab_id!r}.")
        bridge.commit_workspace(next_ws)
        return {
            "action": "delete",
            "deleted_tab_id": tab_id,
            "active_tab_id": next_ws.active_tab_id,
        }
    if "target_index" not in args:
        raise ValidationError("target_index is required for action='reorder'.")
    result = reorder_workspace_tab(ws, tab_id, int(args["target_index"]))
    if result is None:
        raise NotFoundError(f"Unknown tab_id {tab_id!r}.")
    next_ws, dst, changed = result
    if changed:
        bridge.commit_workspace(next_ws)
    return {"action": "reorder", "tab_id": tab_id, "index": dst}


def _mutate_existing_tab(
    bridge: WorkbenchBridge,
    ws: Workspace,
    target: TabSpec,
    action: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    tab_id = target.id
    if action == "select":
        bridge.commit_workspace(replace(ws, active_tab_id=tab_id))
        return {"action": "select", "active_tab_id": tab_id, "name": target.name}
    if action == "rename":
        name = str(args.get("name", "")).strip()
        if not name:
            raise ValidationError("name is required for action='rename'.")
        next_ws = _validate_workspace_or_raise(
            _workspace_with_tab(
                ws, tab_id, TabSpec(id=target.id, name=name, widgets=target.widgets)
            ),
            registry=_widget_registry(bridge),
        )
        bridge.commit_workspace(next_ws)
        return {"action": "rename", "tab_id": tab_id, "name": name}
    if action == "duplicate":
        if len(ws.tabs) >= MAX_TABS:
            raise ValidationError(f"Maximum of {MAX_TABS} tabs reached.")
        new_tid = new_id("tab")
        cloned_widgets = tuple(
            WidgetSpec(
                id=new_id("w"),
                type=w.type,
                title=w.title,
                ids=w.ids,
                x=w.x,
                y=w.y,
                w=w.w,
                h=w.h,
                options=copy.deepcopy(w.options),
            )
            for w in target.widgets
        )
        new_name = str(args.get("name", "")).strip() or f"{target.name} Copy"
        cloned = TabSpec(id=new_tid, name=new_name, widgets=cloned_widgets)
        next_ws = _validate_workspace_or_raise(
            replace(ws, tabs=(*ws.tabs, cloned), active_tab_id=new_tid),
            registry=_widget_registry(bridge),
        )
        bridge.commit_workspace(next_ws, notice=f"Duplicated tab · {new_name}")
        return {"action": "duplicate", "tab_id": new_tid, "name": new_name}
    return _delete_or_reorder_tab(bridge, ws, tab_id, action, args)


def _handle_manage_tabs(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    valid = {"create", "select", "rename", "duplicate", "delete", "reorder"}
    if action not in valid:
        raise ValidationError(f"action must be one of {sorted(valid)}")

    def _run() -> dict[str, Any]:
        ws = bridge.workspace()
        if action == "create":
            if len(ws.tabs) >= MAX_TABS:
                raise ValidationError(f"Maximum of {MAX_TABS} tabs reached.")
            name = str(args.get("name", "")).strip() or f"Tab {len(ws.tabs) + 1}"
            tid = new_id("tab")
            tab = TabSpec(id=tid, name=name, widgets=())
            next_ws = _validate_workspace_or_raise(
                replace(ws, tabs=(*ws.tabs, tab), active_tab_id=tid),
                registry=_widget_registry(bridge),
            )
            bridge.commit_workspace(next_ws, notice=f"Created tab · {name}")
            return {"action": "create", "tab_id": tid, "name": name}
        tab_id = str(args.get("tab_id", "")).strip()
        target = next((t for t in ws.tabs if t.id == tab_id), None)
        if target is None:
            raise McpToolError(f"Unknown tab_id: {tab_id!r}")
        return _mutate_existing_tab(bridge, ws, target, action, args)

    return bridge.invoke(_run)


def _handle_open_rom_table_widget(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    table_id = str(args.get("table_id", "")).strip()
    if not table_id:
        raise ValidationError("table_id is required for action='open_rom_table'.")
    session = _require_rom_session(bridge)
    try:
        tbl = session.table(table_id)
    except KeyError as exc:
        raise NotFoundError(f"Unknown ROM table_id: {table_id!r}") from exc
    raw_cells = args.get("select_cells")
    selected = _parse_cell_coords(raw_cells, tbl.rows, tbl.cols) if raw_cells else []
    widget_id = bridge.open_rom_table_widget(
        table_id,
        select_cells=selected,
        force_new=bool(args.get("force_new", False)),
    )
    return {
        "action": "open_rom_table",
        "table_id": table_id,
        "table_name": tbl.name,
        "widget_id": widget_id,
        "selected_cells": [list(c) for c in selected],
    }


def _mutate_existing_widget(
    bridge: WorkbenchBridge,
    ws: Workspace,
    tab: TabSpec,
    action: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    wid = str(args.get("widget_id", "")).strip()
    target = next((w for w in tab.widgets if w.id == wid), None)
    if target is None:
        raise McpToolError(f"Widget {wid!r} not found on tab {tab.id!r}.")
    if action == "remove":
        next_ws = _workspace_with_tab(
            ws,
            tab.id,
            TabSpec(id=tab.id, name=tab.name, widgets=tuple(w for w in tab.widgets if w.id != wid)),
        )
        bridge.commit_workspace(next_ws)
        return {"action": "remove", "tab_id": tab.id, "widget_id": wid}
    if action == "duplicate":
        if len(tab.widgets) >= MAX_WIDGETS_PER_TAB:
            raise ValidationError(f"Maximum of {MAX_WIDGETS_PER_TAB} widgets per tab reached.")
        scan_cols = grid_cols_for(tab.widgets, min_cols=GRID_COLS)
        rect = find_free_rect(tab.widgets, target.w, target.h, max_cols=scan_cols)
        nx, ny = (rect.x, rect.y) if rect is not None else (target.x, target.y + target.h)
        cloned = WidgetSpec(
            id=new_id("w"),
            type=target.type,
            title=target.title,
            ids=target.ids,
            x=nx,
            y=ny,
            w=target.w,
            h=target.h,
            options=copy.deepcopy(target.options),
        )
        next_ws = _validate_workspace_or_raise(
            _workspace_with_tab(
                ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=(*tab.widgets, cloned))
            ),
            registry=_widget_registry(bridge),
        )
        bridge.commit_workspace(next_ws)
        return {
            "action": "duplicate",
            "tab_id": tab.id,
            "widget_id": cloned.id,
            "rect": widget_rect_dict(cloned),
        }
    w_reg = _widget_registry(bridge)
    cur_widgets = list(tab.widgets)
    cur_widgets, res = apply_widget_update(tab.id, cur_widgets, args, widget_registry=w_reg)
    next_ws = _validate_workspace_or_raise(
        _workspace_with_tab(
            ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
        ),
        registry=w_reg,
    )
    bridge.commit_workspace(next_ws)
    return res


def _resolve_target_tab(ws: Workspace, args: dict[str, Any]) -> TabSpec:
    raw_tab_id = args.get("tab_id")
    if raw_tab_id is not None and not isinstance(raw_tab_id, str):
        raise ValidationError("tab_id must be a string.")
    explicit_tab_id = raw_tab_id.strip() if isinstance(raw_tab_id, str) else ""
    if explicit_tab_id:
        tab = next((t for t in ws.tabs if t.id == explicit_tab_id), None)
        if tab is None:
            raise NotFoundError(f"Unknown tab_id: {explicit_tab_id!r}")
        return tab
    if ws.active_tab is None:
        raise McpToolError("No workspace tab exists; create a tab first.")
    return ws.active_tab


def _handle_widget_add(
    bridge: WorkbenchBridge, ws: Workspace, tab: TabSpec, args: dict[str, Any]
) -> dict[str, Any]:
    w_reg = _widget_registry(bridge)
    strict_pos = parse_strict_position(args, default=False)
    cur_widgets, res = apply_widget_add(
        tab.id,
        list(tab.widgets),
        args,
        widget_registry=w_reg,
        strict_position=strict_pos,
    )
    next_ws = _validate_workspace_or_raise(
        _workspace_with_tab(
            ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
        ),
        registry=w_reg,
    )
    bridge.commit_workspace(next_ws, notice=f"Added widget · {res['title']}")
    return res


def _handle_manage_widgets(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    valid = {
        "add",
        "update",
        "remove",
        "duplicate",
        "focus",
        "open_rom_table",
        "batch",
        "replace_layout",
    }
    if action not in valid:
        raise ValidationError(f"action must be one of {sorted(valid)}")

    def _run() -> dict[str, Any]:
        if action == "open_rom_table":
            return _handle_open_rom_table_widget(bridge, args)
        if action == "focus":
            wid = str(args.get("widget_id", "")).strip()
            if not wid:
                raise ValidationError("widget_id is required for action='focus'.")
            if not bridge.focus_widget(wid):
                raise McpToolError(f"Widget not found: {wid!r}")
            return {"action": "focus", "widget_id": wid, "focused": True}

        ws = bridge.workspace()
        tab = _resolve_target_tab(ws, args)
        if action == "replace_layout":
            return apply_replace_layout(bridge, ws, tab, args.get("widgets"))
        if action == "batch":
            strict_pos = parse_strict_position(args, default=False)
            return apply_widget_batch(
                bridge, ws, tab, args.get("operations"), strict_position=strict_pos
            )
        if action == "add":
            return _handle_widget_add(bridge, ws, tab, args)
        return _mutate_existing_widget(bridge, ws, tab, action, args)

    return bridge.invoke(_run)


def _save_preset(
    bridge: WorkbenchBridge,
    presets: list[SessionPreset],
    args: dict[str, Any],
    *,
    protected_ids: frozenset[str],
) -> dict[str, Any]:
    name = str(args.get("name", "")).strip()
    if not name:
        raise ValidationError("name is required for action='save'.")
    desc = str(args.get("description", "")).strip()
    ws = bridge.workspace()
    raw_preset_id = str(args.get("preset_id", "")).strip()
    if raw_preset_id and raw_preset_id in protected_ids:
        raise ValidationError(
            f"Cannot overwrite built-in or plugin session preset {raw_preset_id!r}."
        )
    preset_id = raw_preset_id or new_id("preset")
    existing_idx = next(
        (
            i
            for i, p in enumerate(presets)
            if p.id not in protected_ids and (p.id == preset_id or p.name == name)
        ),
        -1,
    )
    target_id = presets[existing_idx].id if existing_idx >= 0 else preset_id
    if target_id in protected_ids:
        raise ValidationError(f"Cannot overwrite built-in or plugin session preset {target_id!r}.")
    entry = SessionPreset(
        id=target_id,
        name=name,
        workspace=ws,
        description=desc,
    )
    try:
        entry = SessionPreset.from_dict(entry.to_dict(), registry=_widget_registry(bridge))
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if existing_idx >= 0:
        presets[existing_idx] = entry
    else:
        if len(presets) >= MAX_PRESETS:
            raise ValidationError(f"Maximum of {MAX_PRESETS} presets reached.")
        presets.append(entry)
    bridge.store_settings(presets=tuple(presets))
    return {"action": "save", "preset_id": entry.id, "name": entry.name}


def _delete_preset(
    bridge: WorkbenchBridge,
    user_presets: list[SessionPreset],
    protected_presets: tuple[SessionPreset, ...],
    preset_id: str,
    name_q: str,
) -> dict[str, Any]:
    protected_ids = {p.id for p in protected_presets}
    if preset_id and preset_id in protected_ids:
        raise ValidationError("Cannot delete a built-in or plugin session preset.")
    deletable = [p for p in user_presets if p.id not in protected_ids]
    target = (
        next((p for p in deletable if p.id == preset_id), None)
        if preset_id
        else (next((p for p in deletable if p.name == name_q), None) if name_q else None)
    )
    if target is None:
        if not preset_id and name_q and any(p.name == name_q for p in protected_presets):
            raise ValidationError("Cannot delete a built-in or plugin session preset.")
        raise McpToolError("Matching session preset not found.")
    remaining = tuple(p for p in user_presets if p.id != target.id)
    changes: dict[str, object] = {"presets": remaining}
    if bridge.controller().settings.active_preset_id == target.id:
        changes["active_preset_id"] = ""
        changes["active_preset_name"] = ""
    bridge.store_settings(**changes)
    return {"action": "delete", "deleted_preset_id": target.id}


def _handle_manage_presets(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "list")).strip()
    valid = {"list", "save", "apply", "delete"}
    if action not in valid:
        raise ValidationError(f"action must be one of {sorted(valid)}")

    def _run() -> dict[str, Any]:
        ctrl = bridge.controller()
        protected_presets = ctrl.builtin_and_plugin_presets()
        protected_ids = frozenset(p.id for p in protected_presets)
        user_presets = list(ctrl.settings.presets)
        user_ids = {p.id for p in user_presets} - protected_ids
        if action == "list":
            return {
                "presets": [
                    {
                        "id": p.id,
                        "name": p.name,
                        "description": p.description,
                        "tabs": len(p.workspace.tabs),
                        "builtin": p.id not in user_ids,
                    }
                    for p in ctrl.all_presets()
                ],
            }
        if action == "save":
            return _save_preset(bridge, user_presets, args, protected_ids=protected_ids)

        preset_id = str(args.get("preset_id", "")).strip()
        name_q = str(args.get("name", "")).strip()
        if action == "apply":
            all_items = ctrl.all_presets()
            target = (
                next((p for p in all_items if p.id == preset_id), None)
                if preset_id
                else (next((p for p in all_items if p.name == name_q), None) if name_q else None)
            )
            if target is None:
                raise McpToolError("Matching session preset not found.")
            bridge.apply_preset(target)
            return {"action": "apply", "preset_id": target.id, "name": target.name}
        return _delete_preset(bridge, user_presets, protected_presets, preset_id, name_q)

    return bridge.invoke(_run)


def register_write_workspace_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register workspace tab, widget, and preset MCP tools."""
    registry.register(
        ToolSpec(
            name="manage_tabs",
            description="Create, select, rename, duplicate, delete, or reorder workspace tabs.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "select", "rename", "duplicate", "delete", "reorder"],
                    },
                    "tab_id": {"type": "string"},
                    "name": {"type": "string"},
                    "target_index": {"type": "integer"},
                },
            },
            handler=lambda args: _handle_manage_tabs(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_widgets",
            description=(
                "Add, update, remove, duplicate, focus, batch-mutate, or atomically replace_layout "
                "widgets on the dynamic 28..112-col workspace, or open a ROM table widget. "
                "Types: instrument, scale, plot, table, bars, timers, note, rom3d, rom2d, "
                "romparams. Key options: rom2d={table_id,display_mode,fit_to_card,crosshair}, "
                "rom3d={table_id,display_mode,fit_to_card,heatmap,crosshair,trail,cell_overlay}, "
                "romparams={category}, table={paired,extrema,mean,history}, plot={yMode,panes}, "
                "note={markdown,images,image_paths}, alerts=[{channel,op,value,value_max?}], "
                "alert_mode=('any'|'all'). Pass strict_position=true on add/batch or use "
                "action='replace_layout' for deterministic overlap-checked layouts without silent "
                "relocation."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "add",
                            "update",
                            "remove",
                            "duplicate",
                            "focus",
                            "open_rom_table",
                            "batch",
                            "replace_layout",
                        ],
                    },
                    "tab_id": {"type": "string"},
                    "widget_id": {"type": "string"},
                    "type": {
                        "type": "string",
                        "description": (
                            "Widget type ID registered in the active widget registry "
                            "(built-in types include instrument, scale, plot, table, bars, "
                            "timers, road_dyno, note; plugins may register additional types "
                            "such as rom3d, rom2d, romparams)."
                        ),
                    },
                    "title": {"type": "string"},
                    "ids": {"type": "array", "items": {"type": "string"}},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "w": {"type": "integer"},
                    "h": {"type": "integer"},
                    "options": {"type": "object"},
                    "strict_position": {
                        "type": "boolean",
                        "description": (
                            "When true on add/batch, require explicit x/y, disable silent "
                            "collision relocation, and validate final overlap atomically."
                        ),
                    },
                    "operations": {
                        "type": "array",
                        "description": (
                            "List of {action: 'add'|'update'|'remove', ...} items for "
                            "action='batch'."
                        ),
                        "items": {"type": "object"},
                    },
                    "widgets": {
                        "type": "array",
                        "description": (
                            "Target widget list for action='replace_layout'. Items with "
                            "widget_id preserve and update existing widgets on the tab; items "
                            "without widget_id create new widgets at explicit x/y."
                        ),
                        "items": {"type": "object"},
                    },
                    "table_id": {"type": "string"},
                    "select_cells": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "integer"}},
                    },
                    "force_new": {"type": "boolean"},
                },
            },
            handler=lambda args: _handle_manage_widgets(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_presets",
            description="List, save, apply, or delete session presets.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "save", "apply", "delete"],
                    },
                    "preset_id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                },
            },
            handler=lambda args: _handle_manage_presets(bridge, args),
            read_only=False,
        )
    )
