"""Mutating MCP tools for workspace tabs, widgets, and session presets."""

from __future__ import annotations

import base64
import copy
import mimetypes
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.mcp.errors import McpToolError, NotFoundError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_write_common import (
    _parse_cell_coords,
    _require_rom_session,
    _require_strict_int,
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
    find_free_rect,
    neutral_default_workspace,
    new_id,
)

if TYPE_CHECKING:
    from nulz.extensions import WidgetRegistry
    from nulz.mcp.bridge import WorkbenchBridge

_MAX_NOTE_IMAGE_BYTES = 8 * 1024 * 1024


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
    if action == "delete":
        remaining = tuple(t for t in ws.tabs if t.id != tab_id)
        next_active = (
            remaining[0].id
            if remaining and ws.active_tab_id == tab_id
            else (ws.active_tab_id if remaining else None)
        )
        bridge.commit_workspace(replace(ws, tabs=remaining, active_tab_id=next_active))
        return {"action": "delete", "deleted_tab_id": tab_id, "active_tab_id": next_active}
    if "target_index" not in args:
        raise ValidationError("target_index is required for action='reorder'.")
    tabs = list(ws.tabs)
    cur_idx = next(i for i, t in enumerate(tabs) if t.id == tab_id)
    moved = tabs.pop(cur_idx)
    dst = max(0, min(len(tabs), int(args["target_index"])))
    tabs.insert(dst, moved)
    bridge.commit_workspace(replace(ws, tabs=tuple(tabs)))
    return {"action": "reorder", "tab_id": tab_id, "index": dst}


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


def _load_note_image_entry(raw_p: object) -> tuple[dict[str, str], str]:
    if not isinstance(raw_p, str) or "\x00" in raw_p or not raw_p.strip():
        raise ValidationError(f"Invalid note image path: {raw_p!r}")
    try:
        p = Path(raw_p).expanduser().resolve()
        if not p.is_file():
            raise McpToolError(f"Note image file not found: {p}")
        if p.stat().st_size > _MAX_NOTE_IMAGE_BYTES:
            raise ValidationError(f"Note image file too large (>8 MiB): {p.name}")
        with p.open("rb") as fh:
            data = fh.read(_MAX_NOTE_IMAGE_BYTES + 1)
    except OSError as exc:
        raise ValidationError(f"Cannot read note image {raw_p!r}: {exc}") from exc
    if len(data) > _MAX_NOTE_IMAGE_BYTES:
        raise ValidationError(f"Note image file too large (>8 MiB): {p.name}")
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    if not mime.startswith("image/"):
        mime = "image/png"
    img_id = f"img-{uuid.uuid4().hex[:8]}"
    entry = {
        "id": img_id,
        "name": p.name,
        "mime": mime,
        "data_b64": base64.b64encode(data).decode("ascii"),
    }
    return entry, f"![{p.name}](note-img://{img_id})"


def _hydrate_note_options(w_type: str, opts: dict[str, Any]) -> dict[str, Any]:
    if w_type != "note":
        return opts
    raw_paths = opts.pop("image_paths", None)
    if not isinstance(raw_paths, list) or not raw_paths:
        return opts
    images = [dict(im) for im in opts.get("images", ()) if isinstance(im, dict)]
    md = str(opts.get("markdown", ""))
    added_refs: list[str] = []
    for raw_p in raw_paths[:16]:
        entry, ref = _load_note_image_entry(raw_p)
        images.append(entry)
        added_refs.append(ref)
    if added_refs:
        snippet = "\n".join(added_refs)
        opts["markdown"] = f"{md.rstrip()}\n\n{snippet}" if md.strip() else snippet
    opts["images"] = images[:24]
    return opts


def _apply_widget_add(
    tab_id: str,
    cur_widgets: list[WidgetSpec],
    item: dict[str, Any],
    *,
    widget_registry: WidgetRegistry,
) -> tuple[list[WidgetSpec], dict[str, Any]]:
    if len(cur_widgets) >= MAX_WIDGETS_PER_TAB:
        raise ValidationError(f"Maximum of {MAX_WIDGETS_PER_TAB} widgets per tab reached.")
    w_type = str(item.get("type", "instrument")).strip()
    type_spec = widget_registry.get(w_type)
    if type_spec is None:
        raise ValidationError(f"Unknown widget type: {w_type!r}")
    dw = _require_strict_int(item.get("w", type_spec.default_w), "widget w")
    dh = _require_strict_int(item.get("h", type_spec.default_h), "widget h")
    if dw <= 0 or dh <= 0 or dw > GRID_COLS:
        raise ValidationError(f"Invalid widget dimensions w={dw}, h={dh} (grid cols={GRID_COLS}).")
    if "x" in item and "y" in item:
        wx = _require_strict_int(item["x"], "widget x")
        wy = _require_strict_int(item["y"], "widget y")
        if wx < 0 or wy < 0 or wx + dw > GRID_COLS:
            raise ValidationError(f"Widget position x={wx}, y={wy}, w={dw} out of grid bounds.")
        collides = any(
            wx < existing.x + existing.w
            and existing.x < wx + dw
            and wy < existing.y + existing.h
            and existing.y < wy + dh
            for existing in cur_widgets
        )
        if collides:
            rect = find_free_rect(cur_widgets, dw, dh, max_cols=GRID_COLS)
            wx, wy = (rect.x, rect.y) if rect is not None else (wx, wy)
    else:
        rect = find_free_rect(cur_widgets, dw, dh, max_cols=GRID_COLS)
        wx, wy = (rect.x, rect.y) if rect is not None else (0, 0)
    ids = tuple(str(ch) for ch in (item.get("ids") or ()))
    title = str(item.get("title", "")).strip() or (ids[0] if ids else type_spec.label)
    options = _hydrate_note_options(w_type, dict(item.get("options") or {}))
    spec = WidgetSpec(
        id=new_id("w"),
        type=w_type,
        title=title,
        ids=ids,
        x=wx,
        y=wy,
        w=dw,
        h=dh,
        options=options,
    )
    cur_widgets.append(spec)
    return cur_widgets, {
        "action": "add",
        "tab_id": tab_id,
        "widget_id": spec.id,
        "type": spec.type,
        "title": spec.title,
        "rect": {"x": spec.x, "y": spec.y, "w": spec.w, "h": spec.h},
    }


def _apply_widget_update(
    tab_id: str, cur_widgets: list[WidgetSpec], item: dict[str, Any]
) -> tuple[list[WidgetSpec], dict[str, Any]]:
    wid = str(item.get("widget_id", "")).strip()
    idx = next((i for i, w in enumerate(cur_widgets) if w.id == wid), -1)
    if idx < 0:
        raise McpToolError(f"Widget {wid!r} not found on tab {tab_id!r}.")
    target = cur_widgets[idx]
    next_type = str(item.get("type", target.type))
    new_opts = copy.deepcopy(target.options)
    if isinstance(item.get("options"), dict):
        new_opts.update(item["options"])
    new_opts = _hydrate_note_options(next_type, new_opts)
    updated = WidgetSpec(
        id=target.id,
        type=next_type,
        title=str(item.get("title", target.title)),
        ids=tuple(str(c) for c in item["ids"]) if "ids" in item else target.ids,
        x=int(item.get("x", target.x)),
        y=int(item.get("y", target.y)),
        w=int(item.get("w", target.w)),
        h=int(item.get("h", target.h)),
        options=new_opts,
    )
    cur_widgets[idx] = updated
    return cur_widgets, {
        "action": "update",
        "tab_id": tab_id,
        "widget_id": updated.id,
        "type": updated.type,
        "title": updated.title,
    }


def _apply_widget_batch(
    bridge: WorkbenchBridge, ws: Workspace, tab: TabSpec, ops: object
) -> dict[str, Any]:
    if not isinstance(ops, list) or not ops:
        raise ValidationError("operations must be a non-empty list for action='batch'.")
    w_reg = _widget_registry(bridge)
    cur_widgets = list(tab.widgets)
    results: list[dict[str, Any]] = []
    for idx, op_item in enumerate(ops):
        if not isinstance(op_item, dict):
            raise ValidationError(f"operations[{idx}] must be an object.")
        sub = str(op_item.get("action", "")).strip()
        if sub == "add":
            cur_widgets, res = _apply_widget_add(
                tab.id, cur_widgets, op_item, widget_registry=w_reg
            )
            results.append(res)
        elif sub == "update":
            cur_widgets, res = _apply_widget_update(tab.id, cur_widgets, op_item)
            results.append(res)
        elif sub == "remove":
            wid = str(op_item.get("widget_id", "")).strip()
            before = len(cur_widgets)
            cur_widgets = [w for w in cur_widgets if w.id != wid]
            if len(cur_widgets) == before:
                raise McpToolError(f"Widget {wid!r} not found on tab {tab.id!r}.")
            results.append({"action": "remove", "tab_id": tab.id, "widget_id": wid})
        else:
            raise ValidationError(f"operations[{idx}].action must be 'add', 'update', or 'remove'.")
    next_ws = _validate_workspace_or_raise(
        _workspace_with_tab(
            ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
        ),
        registry=w_reg,
    )
    bridge.commit_workspace(next_ws, notice=f"Updated {len(results)} widgets · {tab.name}")
    return {"action": "batch", "tab_id": tab.id, "count": len(results), "results": results}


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
        rect = find_free_rect(tab.widgets, target.w, target.h, max_cols=GRID_COLS)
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
        return {"action": "duplicate", "tab_id": tab.id, "widget_id": cloned.id}
    cur_widgets = list(tab.widgets)
    cur_widgets, res = _apply_widget_update(tab.id, cur_widgets, args)
    next_ws = _validate_workspace_or_raise(
        _workspace_with_tab(
            ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
        ),
        registry=_widget_registry(bridge),
    )
    bridge.commit_workspace(next_ws)
    return res


def _handle_manage_widgets(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    valid = {"add", "update", "remove", "duplicate", "focus", "open_rom_table", "batch"}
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
        tab_id = str(args.get("tab_id", "")).strip() or (ws.active_tab_id or "")
        tab = next((t for t in ws.tabs if t.id == tab_id), ws.active_tab)
        if tab is None:
            raise McpToolError("No workspace tab exists; create a tab first.")

        if action == "batch":
            return _apply_widget_batch(bridge, ws, tab, args.get("operations"))
        if action == "add":
            w_reg = _widget_registry(bridge)
            cur_widgets = list(tab.widgets)
            cur_widgets, res = _apply_widget_add(tab.id, cur_widgets, args, widget_registry=w_reg)
            next_ws = _validate_workspace_or_raise(
                _workspace_with_tab(
                    ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
                ),
                registry=w_reg,
            )
            bridge.commit_workspace(next_ws, notice=f"Added widget · {res['title']}")
            return res
        return _mutate_existing_widget(bridge, ws, tab, action, args)

    return bridge.invoke(_run)


def _save_preset(
    bridge: WorkbenchBridge, presets: list[SessionPreset], args: dict[str, Any]
) -> dict[str, Any]:
    name = str(args.get("name", "")).strip()
    if not name:
        raise ValidationError("name is required for action='save'.")
    desc = str(args.get("description", "")).strip()
    ws = bridge.workspace()
    preset_id = str(args.get("preset_id", "")).strip() or new_id("preset")
    existing_idx = next(
        (i for i, p in enumerate(presets) if p.id == preset_id or p.name == name),
        -1,
    )
    entry = SessionPreset(
        id=presets[existing_idx].id if existing_idx >= 0 else preset_id,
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


def _handle_manage_presets(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "list")).strip()
    valid = {"list", "save", "apply", "delete", "restore_default"}
    if action not in valid:
        raise ValidationError(f"action must be one of {sorted(valid)}")

    def _run() -> dict[str, Any]:
        ctrl = bridge.controller()
        presets = list(ctrl.settings.presets)
        if action == "list":
            default_preset = ctrl.plugin_host.presets.default_preset()
            return {
                "presets": [
                    {
                        "id": p.id,
                        "name": p.name,
                        "description": p.description,
                        "tabs": len(p.workspace.tabs),
                    }
                    for p in presets
                ],
                "builtin": (
                    {"id": default_preset.id, "name": default_preset.name}
                    if default_preset is not None
                    else None
                ),
            }
        if action == "restore_default":
            default_preset = ctrl.plugin_host.presets.default_preset()
            if default_preset is not None:
                default_ws = default_preset.workspace
                notice = f"Restored {default_preset.name} preset"
            else:
                default_ws = neutral_default_workspace()
                notice = "Restored default workspace"
            bridge.commit_workspace(default_ws, notice=notice)
            return {"action": "restore_default", "tabs": len(default_ws.tabs)}
        if action == "save":
            return _save_preset(bridge, presets, args)

        preset_id = str(args.get("preset_id", "")).strip()
        name_q = str(args.get("name", "")).strip()
        target = next(
            (
                p
                for p in presets
                if (preset_id and p.id == preset_id) or (name_q and p.name == name_q)
            ),
            None,
        )
        if target is None:
            raise McpToolError("Matching session preset not found.")
        if action == "apply":
            bridge.commit_workspace(target.workspace, notice=f"Applied preset · {target.name}")
            return {"action": "apply", "preset_id": target.id, "name": target.name}
        bridge.store_settings(presets=tuple(p for p in presets if p.id != target.id))
        return {"action": "delete", "deleted_preset_id": target.id}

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
                "Add, update, remove, duplicate, focus, or batch-mutate widgets on the 28-col "
                "workspace, or open a ROM table widget. Types: instrument, scale, plot, table, "
                "bars, timers, note, rom3d, rom2d, romparams. Key options: romparams={category}, "
                "table={paired,extrema,mean,history}, plot={yMode,panes}, "
                "note={markdown,images,image_paths}, "
                "alerts=[{channel,op,value,value_max?}], alert_mode=('any'|'all')."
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
                    "operations": {
                        "type": "array",
                        "description": (
                            "List of {action: 'add'|'update'|'remove', ...} items for "
                            "action='batch'."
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
            description="List, save, apply, delete, or restore default session presets.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "save", "apply", "delete", "restore_default"],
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
