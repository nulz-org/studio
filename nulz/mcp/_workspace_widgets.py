"""Widget add, update, batch, and atomic replace_layout helpers for workspace MCP tools."""

from __future__ import annotations

import base64
import copy
import mimetypes
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.mcp.errors import McpToolError, NotFoundError, ValidationError
from nulz.mcp.tools_write_common import (
    _require_strict_int,
    _validate_workspace_or_raise,
    _widget_registry,
    _workspace_with_tab,
)
from nulz.rom.card_options import validate_rom_card_options
from nulz.workspace import (
    GRID_COLS,
    GRID_MAX_COLS,
    GRID_MAX_ROWS,
    MAX_WIDGETS_PER_TAB,
    TabSpec,
    WidgetSpec,
    Workspace,
    find_free_rect,
    grid_cols_for,
    new_id,
)

if TYPE_CHECKING:
    from nulz.extensions import WidgetRegistry
    from nulz.mcp.bridge import WorkbenchBridge

_MAX_NOTE_IMAGE_BYTES = 8 * 1024 * 1024


def widget_rect_dict(spec: WidgetSpec) -> dict[str, int]:
    """Serialize a widget's grid rectangle for MCP tool responses."""
    return {"x": spec.x, "y": spec.y, "w": spec.w, "h": spec.h}


def parse_strict_position(container: dict[str, Any], *, default: bool = False) -> bool:
    """Validate optional boolean ``strict_position`` flag."""
    if "strict_position" not in container:
        return default
    raw = container["strict_position"]
    if not isinstance(raw, bool):
        raise ValidationError(f"strict_position must be a boolean, got {raw!r}.")
    return raw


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


def _prepare_widget_options(w_type: str, opts: dict[str, Any]) -> dict[str, Any]:
    hydrated = _hydrate_note_options(w_type, opts)
    try:
        return validate_rom_card_options(w_type, hydrated)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def _parse_widget_ids(raw_ids: object) -> tuple[str, ...]:
    if raw_ids is None:
        return ()
    if not isinstance(raw_ids, list):
        raise ValidationError("ids must be an array of channel key strings.")
    return tuple(str(ch) for ch in raw_ids)


def _validate_widget_rect(wx: int, wy: int, dw: int, dh: int) -> None:
    if dw <= 0 or dh <= 0 or dw > GRID_MAX_COLS or dh > GRID_MAX_ROWS:
        raise ValidationError(
            f"Invalid widget dimensions w={dw}, h={dh} "
            f"(max cols={GRID_MAX_COLS}, max rows={GRID_MAX_ROWS})."
        )
    if wx < 0 or wy < 0 or wx + dw > GRID_MAX_COLS or wy + dh > GRID_MAX_ROWS:
        raise ValidationError(
            f"Widget position x={wx}, y={wy}, w={dw}, h={dh} out of grid bounds "
            f"(max cols={GRID_MAX_COLS}, max rows={GRID_MAX_ROWS})."
        )


def _extract_item_options(item: dict[str, Any]) -> dict[str, Any]:
    raw_opts = item.get("options")
    if raw_opts is None:
        return {}
    if not isinstance(raw_opts, dict):
        raise ValidationError("options must be an object.")
    return dict(raw_opts)


def _resolve_add_position(
    cur_widgets: list[WidgetSpec],
    item: dict[str, Any],
    dw: int,
    dh: int,
    *,
    strict_position: bool,
) -> tuple[int, int]:
    has_x = "x" in item
    has_y = "y" in item
    if strict_position:
        if not (has_x and has_y):
            raise ValidationError("strict_position=True requires explicit integer 'x' and 'y'.")
        wx = _require_strict_int(item["x"], "widget x")
        wy = _require_strict_int(item["y"], "widget y")
        _validate_widget_rect(wx, wy, dw, dh)
        return wx, wy

    if has_x != has_y:
        raise ValidationError("Provide both 'x' and 'y' or omit both for automatic placement.")

    scan_cols = grid_cols_for(cur_widgets, min_cols=GRID_COLS)
    if has_x and has_y:
        wx = _require_strict_int(item["x"], "widget x")
        wy = _require_strict_int(item["y"], "widget y")
        _validate_widget_rect(wx, wy, dw, dh)
        collides = any(
            wx < existing.x + existing.w
            and existing.x < wx + dw
            and wy < existing.y + existing.h
            and existing.y < wy + dh
            for existing in cur_widgets
        )
        if collides:
            rect = find_free_rect(cur_widgets, dw, dh, max_cols=scan_cols)
            wx, wy = (rect.x, rect.y) if rect is not None else (wx, wy)
        return wx, wy

    rect = find_free_rect(cur_widgets, dw, dh, max_cols=scan_cols)
    if rect is None:
        raise ValidationError(f"No free grid space available for {dw}x{dh} widget.")
    return rect.x, rect.y


def apply_widget_add(
    tab_id: str,
    cur_widgets: list[WidgetSpec],
    item: dict[str, Any],
    *,
    widget_registry: WidgetRegistry,
    strict_position: bool = False,
) -> tuple[list[WidgetSpec], dict[str, Any]]:
    if len(cur_widgets) >= MAX_WIDGETS_PER_TAB:
        raise ValidationError(f"Maximum of {MAX_WIDGETS_PER_TAB} widgets per tab reached.")
    w_type = str(item.get("type", "instrument")).strip()
    type_spec = widget_registry.get(w_type)
    if type_spec is None:
        raise ValidationError(f"Unknown widget type: {w_type!r}")
    dw = _require_strict_int(item.get("w", type_spec.default_w), "widget w")
    dh = _require_strict_int(item.get("h", type_spec.default_h), "widget h")
    if dw <= 0 or dh <= 0 or dw > GRID_MAX_COLS or dh > GRID_MAX_ROWS:
        raise ValidationError(
            f"Invalid widget dimensions w={dw}, h={dh} "
            f"(max cols={GRID_MAX_COLS}, max rows={GRID_MAX_ROWS})."
        )
    wx, wy = _resolve_add_position(cur_widgets, item, dw, dh, strict_position=strict_position)
    ids = _parse_widget_ids(item.get("ids"))
    title = str(item.get("title", "")).strip() or (ids[0] if ids else type_spec.label)
    options = _prepare_widget_options(w_type, _extract_item_options(item))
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
        "rect": widget_rect_dict(spec),
    }


_CROSS_TYPE_COMMON_OPTION_KEYS = ("collapsed", "expanded_h")
_ROM_CARD_WIDGET_TYPES = frozenset({"rom2d", "rom3d"})


def _base_options_for_update(
    target: WidgetSpec,
    next_type: str,
    widget_registry: WidgetRegistry,
) -> dict[str, Any]:
    if next_type == target.type:
        return copy.deepcopy(target.options)
    kept: dict[str, Any] = {}
    for key in _CROSS_TYPE_COMMON_OPTION_KEYS:
        if key in target.options:
            kept[key] = copy.deepcopy(target.options[key])
    next_spec = widget_registry.get(next_type)
    if next_spec is not None and next_spec.supports_alerts:
        for key in ("alerts", "alert_mode"):
            if key in target.options:
                kept[key] = copy.deepcopy(target.options[key])
    if (
        target.type in _ROM_CARD_WIDGET_TYPES
        and next_type in _ROM_CARD_WIDGET_TYPES
        and "table_id" in target.options
    ):
        kept["table_id"] = copy.deepcopy(target.options["table_id"])
    return kept


def _build_updated_widget(
    target: WidgetSpec,
    item: dict[str, Any],
    *,
    widget_registry: WidgetRegistry,
) -> WidgetSpec:
    next_type = str(item.get("type", target.type)).strip()
    if widget_registry.get(next_type) is None:
        raise ValidationError(f"Unknown widget type: {next_type!r}")
    wx = _require_strict_int(item["x"], "widget x") if "x" in item else target.x
    wy = _require_strict_int(item["y"], "widget y") if "y" in item else target.y
    dw = _require_strict_int(item["w"], "widget w") if "w" in item else target.w
    dh = _require_strict_int(item["h"], "widget h") if "h" in item else target.h
    _validate_widget_rect(wx, wy, dw, dh)
    new_opts = _base_options_for_update(target, next_type, widget_registry)
    if "options" in item:
        raw_opts = item["options"]
        if not isinstance(raw_opts, dict):
            raise ValidationError("options must be an object.")
        new_opts.update(raw_opts)
    new_opts = _prepare_widget_options(next_type, new_opts)
    ids = _parse_widget_ids(item["ids"]) if "ids" in item else target.ids
    title = str(item.get("title", target.title))
    return WidgetSpec(
        id=target.id,
        type=next_type,
        title=title,
        ids=ids,
        x=wx,
        y=wy,
        w=dw,
        h=dh,
        options=new_opts,
    )


def apply_widget_update(
    tab_id: str,
    cur_widgets: list[WidgetSpec],
    item: dict[str, Any],
    *,
    widget_registry: WidgetRegistry,
) -> tuple[list[WidgetSpec], dict[str, Any]]:
    wid = str(item.get("widget_id", "")).strip()
    idx = next((i for i, w in enumerate(cur_widgets) if w.id == wid), -1)
    if idx < 0:
        raise McpToolError(f"Widget {wid!r} not found on tab {tab_id!r}.")
    updated = _build_updated_widget(cur_widgets[idx], item, widget_registry=widget_registry)
    cur_widgets[idx] = updated
    return cur_widgets, {
        "action": "update",
        "tab_id": tab_id,
        "widget_id": updated.id,
        "type": updated.type,
        "title": updated.title,
        "rect": widget_rect_dict(updated),
    }


def apply_widget_batch(
    bridge: WorkbenchBridge,
    ws: Workspace,
    tab: TabSpec,
    ops: object,
    *,
    strict_position: bool = False,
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
            op_strict = parse_strict_position(op_item, default=strict_position)
            cur_widgets, res = apply_widget_add(
                tab.id,
                cur_widgets,
                op_item,
                widget_registry=w_reg,
                strict_position=op_strict,
            )
            results.append(res)
        elif sub == "update":
            cur_widgets, res = apply_widget_update(
                tab.id, cur_widgets, op_item, widget_registry=w_reg
            )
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
    return {
        "action": "batch",
        "tab_id": tab.id,
        "grid_cols": grid_cols_for(cur_widgets, min_cols=GRID_COLS),
        "count": len(results),
        "results": results,
    }


def _build_replace_layout_item(
    tab_id: str,
    idx: int,
    item: object,
    existing_by_id: dict[str, WidgetSpec],
    widget_registry: WidgetRegistry,
) -> tuple[WidgetSpec, str | None]:
    if not isinstance(item, dict):
        raise ValidationError(f"widgets[{idx}] must be an object.")
    raw_wid: object = item.get("widget_id")
    if raw_wid is not None:
        if not isinstance(raw_wid, str):
            raise ValidationError(f"widgets[{idx}].widget_id must be a non-empty string.")
        wid = raw_wid.strip()
        if not wid:
            raise ValidationError(f"widgets[{idx}].widget_id must be a non-empty string.")
        existing = existing_by_id.get(wid)
        if existing is None:
            raise NotFoundError(f"Widget {wid!r} not found on tab {tab_id!r}.")
        return _build_updated_widget(existing, item, widget_registry=widget_registry), wid

    raw_type = item.get("type")
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise ValidationError(f"widgets[{idx}].type is required for new widgets.")
    w_type = raw_type.strip()
    type_spec = widget_registry.get(w_type)
    if type_spec is None:
        raise ValidationError(f"Unknown widget type: {w_type!r}")
    if "x" not in item or "y" not in item:
        raise ValidationError(
            f"widgets[{idx}] requires explicit integer 'x' and 'y' in replace_layout."
        )
    wx = _require_strict_int(item["x"], f"widgets[{idx}].x")
    wy = _require_strict_int(item["y"], f"widgets[{idx}].y")
    dw = _require_strict_int(item.get("w", type_spec.default_w), f"widgets[{idx}].w")
    dh = _require_strict_int(item.get("h", type_spec.default_h), f"widgets[{idx}].h")
    _validate_widget_rect(wx, wy, dw, dh)
    ids = _parse_widget_ids(item.get("ids"))
    title = str(item.get("title", "")).strip() or (ids[0] if ids else type_spec.label)
    options = _prepare_widget_options(w_type, _extract_item_options(item))
    return (
        WidgetSpec(
            id=new_id("w"),
            type=w_type,
            title=title,
            ids=ids,
            x=wx,
            y=wy,
            w=dw,
            h=dh,
            options=options,
        ),
        None,
    )


def apply_replace_layout(
    bridge: WorkbenchBridge,
    ws: Workspace,
    tab: TabSpec,
    raw_widgets: object,
) -> dict[str, Any]:
    """Atomically replace a tab's widget layout with strict, overlap-validated positions."""
    if not isinstance(raw_widgets, list):
        raise ValidationError("widgets must be a list for action='replace_layout'.")
    if len(raw_widgets) > MAX_WIDGETS_PER_TAB:
        raise ValidationError(f"Maximum of {MAX_WIDGETS_PER_TAB} widgets per tab reached.")

    w_reg = _widget_registry(bridge)
    existing_by_id = {w.id: w for w in tab.widgets}
    preserved_ids: set[str] = set()
    next_widgets: list[WidgetSpec] = []
    for idx, item in enumerate(raw_widgets):
        spec, preserved_wid = _build_replace_layout_item(tab.id, idx, item, existing_by_id, w_reg)
        if preserved_wid is not None:
            if preserved_wid in preserved_ids:
                raise ValidationError(f"Duplicate widget_id {preserved_wid!r} in replace_layout.")
            preserved_ids.add(preserved_wid)
        next_widgets.append(spec)

    next_ws = _validate_workspace_or_raise(
        _workspace_with_tab(
            ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(next_widgets))
        ),
        registry=w_reg,
    )
    bridge.commit_workspace(
        next_ws,
        notice=f"Replaced layout ({len(next_widgets)} widgets) · {tab.name}",
    )
    removed_ids = [w.id for w in tab.widgets if w.id not in preserved_ids]
    return {
        "action": "replace_layout",
        "tab_id": tab.id,
        "grid_cols": grid_cols_for(next_widgets, min_cols=GRID_COLS),
        "count": len(next_widgets),
        "removed_widget_ids": removed_ids,
        "widgets": [
            {
                "widget_id": w.id,
                "type": w.type,
                "title": w.title,
                "rect": widget_rect_dict(w),
                "preserved": w.id in preserved_ids,
            }
            for w in next_widgets
        ],
    }
