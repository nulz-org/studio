"""Transactional in-memory ROM table/axis/switch edit MCP tool (edit_rom_cells)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.bridge import RomEditConfirmationRequest
from nulz.mcp.errors import McpToolError, NotFoundError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_write_common import (
    _parse_cell_coords,
    _require_finite_num,
    _require_rom_session,
    _require_strict_int,
    _safe_num,
)
from nulz.rom import ops as rom_ops

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef
    from nulz.rom.scaling import ScalingDef

_VALID_EDIT_OPS = frozenset(
    {
        "set_cells",
        "pclink_math",
        "fill",
        "nudge",
        "interpolate_h",
        "interpolate_v",
        "interpolate_2d",
        "extrapolate_h",
        "extrapolate_v",
        "smooth",
        "edit_axis",
        "interpolate_axis",
        "set_switch",
        "set_bitwise",
    }
)

_NUMERIC_OPS = frozenset(
    {
        "set_cells",
        "pclink_math",
        "fill",
        "nudge",
        "interpolate_h",
        "interpolate_v",
        "interpolate_2d",
        "extrapolate_h",
        "extrapolate_v",
        "smooth",
    }
)

_SPATIAL_OPS = frozenset(
    {
        "interpolate_h",
        "interpolate_v",
        "interpolate_2d",
        "extrapolate_h",
        "extrapolate_v",
        "smooth",
    }
)


@dataclass(frozen=True)
class _PreviewResult:
    table_name: str
    coords: list[tuple[int, int]]
    preview: list[dict[str, Any]]
    target_count: int


@dataclass(frozen=True)
class _PreparedEdit:
    session: RomSession
    table_name: str
    revision: int
    policy: str
    coords: list[tuple[int, int]]
    preview: list[dict[str, Any]]
    target_count: int


def _parse_axis_lit(raw: object) -> Literal["x", "y"]:
    axis = str(raw or "").strip().lower()
    if axis == "x":
        return "x"
    if axis == "y":
        return "y"
    raise ValidationError("axis must be 'x' or 'y'.")


def _assert_encodable(scaling: ScalingDef, value: float, context: str) -> None:
    try:
        raw_check = scaling.eng_to_raw(value)
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        raise ValidationError(f"{context} cannot be encoded: {exc}") from exc
    if not math.isfinite(raw_check):
        raise ValidationError(f"{context} cannot be encoded: non-finite raw value")


def _preview_set_cells(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    raw_updates = args.get("updates")
    if not isinstance(raw_updates, list) or not raw_updates:
        raise ValidationError("updates must be a non-empty list of {row, col, value}.")
    tbl_scaling = session.active_scaling(table_id)
    coords: list[tuple[int, int]] = []
    preview: list[dict[str, Any]] = []
    for item in raw_updates:
        if (
            not isinstance(item, dict)
            or "row" not in item
            or "col" not in item
            or "value" not in item
        ):
            raise ValidationError("Each update entry must be an object with {row, col, value}.")
        r = _require_strict_int(item["row"], "update.row")
        c = _require_strict_int(item["col"], "update.col")
        if not (0 <= r < tbl.rows and 0 <= c < tbl.cols):
            raise ValidationError(f"Cell [{r}, {c}] out of bounds ({tbl.rows}x{tbl.cols}).")
        after = _require_finite_num(item["value"], f"Cell [{r}, {c}] value")
        _assert_encodable(tbl_scaling, after, f"Cell [{r}, {c}] value")
        before = _safe_num(session.read_cell(table_id, r, c))
        coords.append((r, c))
        if len(preview) < 64:
            preview.append({"row": r, "col": c, "before": before, "after": after})
    return _PreviewResult(tbl.name, coords, preview, len(coords))


def _preview_pclink_math(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    expr = str(args.get("expression", "")).strip()
    if not expr:
        raise ValidationError("expression is required for op='pclink_math'.")
    cells = (
        _parse_cell_coords(args["cells"], tbl.rows, tbl.cols)
        if args.get("cells") is not None
        else [(r, c) for r in range(tbl.rows) for c in range(tbl.cols)]
    )
    tbl_scaling = session.active_scaling(table_id)
    if not tbl_scaling.is_writable:
        raise ValidationError(f"Table {tbl.name!r} scaling ({tbl_scaling.units}) is read-only.")
    try:
        prev_map = rom_ops.preview_pclink_math(session, table_id, cells, expr)
    except (ValueError, ZeroDivisionError, IndexError, OverflowError) as error:
        raise ValidationError(str(error)) from error
    for _b, after_v in prev_map.values():
        if math.isfinite(after_v):
            _assert_encodable(tbl_scaling, after_v, "pclink_math result")
    coords = sorted(prev_map.keys())
    preview = [
        {
            "row": r,
            "col": c,
            "before": _safe_num(prev_map[(r, c)][0]),
            "after": _safe_num(prev_map[(r, c)][1]),
        }
        for r, c in coords[:64]
    ]
    return _PreviewResult(tbl.name, coords, preview, len(coords))


def _preview_fill(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    if "value" not in args:
        raise ValidationError("value is required for op='fill'.")
    val = _require_finite_num(args["value"], "fill value")
    tbl_scaling = session.active_scaling(table_id)
    _assert_encodable(tbl_scaling, val, "fill value")
    cells = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
    preview = [
        {"row": r, "col": c, "before": _safe_num(session.read_cell(table_id, r, c)), "after": val}
        for r, c in cells[:64]
    ]
    return _PreviewResult(tbl.name, cells, preview, len(cells))


def _preview_nudge(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    cells = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
    steps = _require_strict_int(args.get("steps", 1), "steps")
    coarse = bool(args.get("coarse", False))
    scaling = session.active_scaling(table_id)
    if not scaling.is_writable:
        raise ValidationError(f"Table {tbl.name!r} scaling ({scaling.units}) is read-only.")
    step_val = scaling.coarse_step() if coarse else scaling.fine_step()
    try:
        delta = step_val * float(steps)
    except OverflowError as exc:
        raise ValidationError(f"steps out of range: {exc}") from exc
    if not math.isfinite(delta):
        raise ValidationError("steps out of range: nudge delta is non-finite")
    preview: list[dict[str, Any]] = []
    for r, c in cells:
        try:
            cur = session.read_cell(table_id, r, c)
            after = cur + delta
        except (IndexError, ValueError, OverflowError) as exc:
            raise ValidationError(str(exc)) from exc
        if math.isfinite(after):
            _assert_encodable(scaling, after, f"Cell [{r}, {c}] nudged value")
        if len(preview) < 64:
            preview.append(
                {"row": r, "col": c, "before": _safe_num(cur), "after": _safe_num(after)}
            )
    return _PreviewResult(tbl.name, cells, preview, len(cells))


def _preview_spatial(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    cells = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
    preview = [
        {"row": r, "col": c, "before": _safe_num(session.read_cell(table_id, r, c))}
        for r, c in cells[:64]
    ]
    return _PreviewResult(tbl.name, cells, preview, len(cells))


def _preview_edit_axis(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    axis = _parse_axis_lit(args.get("axis"))
    ax_def = tbl.x_axis if axis == "x" else tbl.y_axis
    if ax_def is None or not ax_def.is_editable:
        raise ValidationError(f"Table {tbl.name!r} {axis}-axis is not editable in ROM.")
    ax_scaling = session.active_axis_scaling(table_id, axis)
    if not ax_scaling.is_writable:
        raise ValidationError(
            f"Table {tbl.name!r} {axis}-axis scaling ({ax_scaling.units}) is read-only."
        )
    raw_updates = args.get("updates")
    if not isinstance(raw_updates, list) or not raw_updates:
        raise ValidationError("updates must be a non-empty list of {index, value}.")
    cur_axis = session.read_axis_values(table_id, axis)
    preview: list[dict[str, Any]] = []
    for item in raw_updates:
        if not isinstance(item, dict) or "index" not in item or "value" not in item:
            raise ValidationError("Each axis update entry must be an object with {index, value}.")
        idx = _require_strict_int(item["index"], "axis update index")
        if not (0 <= idx < len(cur_axis)):
            raise ValidationError(f"axis index {idx} out of range 0..{len(cur_axis) - 1}.")
        after = _require_finite_num(item["value"], f"axis index {idx} value")
        _assert_encodable(ax_scaling, after, f"axis index {idx} value")
        if len(preview) < 64:
            preview.append(
                {"axis": axis, "index": idx, "before": _safe_num(cur_axis[idx]), "after": after}
            )
    return _PreviewResult(tbl.name, [], preview, len(raw_updates))


def _preview_interpolate_axis(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    axis = _parse_axis_lit(args.get("axis"))
    ax_def = tbl.x_axis if axis == "x" else tbl.y_axis
    if ax_def is None or not ax_def.is_editable:
        raise ValidationError(f"Table {tbl.name!r} {axis}-axis is not editable in ROM.")
    ax_scaling = session.active_axis_scaling(table_id, axis)
    if not ax_scaling.is_writable:
        raise ValidationError(
            f"Table {tbl.name!r} {axis}-axis scaling ({ax_scaling.units}) is read-only."
        )
    indices = args.get("indices")
    if not isinstance(indices, list) or len(indices) < 3:
        raise ValidationError("indices must contain at least 3 axis indices.")
    cur_axis = session.read_axis_values(table_id, axis)
    uniq_sorted = sorted({_require_strict_int(i, "axis index") for i in indices})
    if len(uniq_sorted) < 3:
        raise ValidationError("indices must contain at least 3 distinct axis indices.")
    i0, i1 = uniq_sorted[0], uniq_sorted[-1]
    if i0 < 0 or i1 >= len(cur_axis):
        raise ValidationError(f"axis indices [{i0}..{i1}] out of range 0..{len(cur_axis) - 1}.")
    v0, v1 = float(cur_axis[i0]), float(cur_axis[i1])
    if not (math.isfinite(v0) and math.isfinite(v1)):
        raise ValidationError("axis interpolation endpoints must be finite.")
    preview: list[dict[str, Any]] = []
    for idx in uniq_sorted[1:-1]:
        after = v0 + ((idx - i0) / (i1 - i0)) * (v1 - v0)
        _assert_encodable(ax_scaling, after, f"interpolated axis index {idx}")
        if len(preview) < 64:
            preview.append(
                {
                    "axis": axis,
                    "index": idx,
                    "before": _safe_num(cur_axis[idx]),
                    "after": _safe_num(after),
                }
            )
    return _PreviewResult(tbl.name, [], preview, len(uniq_sorted) - 2)


def _preview_switch(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    if not tbl.is_switch or tbl.states is None or not tbl.states:
        raise ValidationError(f"Table {tbl.name!r} is not a Switch with defined states.")
    state_name = str(args.get("state_name", "")).strip()
    if not state_name:
        raise ValidationError("state_name is required for op='set_switch'.")
    valid_states = [st.name for st in tbl.states]
    if state_name not in valid_states:
        raise ValidationError(
            f"Unknown switch state {state_name!r} for {tbl.name!r}; expected one of {valid_states}."
        )
    cur_name, _raw = session.read_switch_state(table_id)
    return _PreviewResult(tbl.name, [(0, 0)], [{"before": cur_name, "after": state_name}], 1)


def _preview_bitwise(
    session: RomSession, tbl: TableDef, table_id: str, args: dict[str, Any]
) -> _PreviewResult:
    if not tbl.is_bitwise or tbl.bits is None or not tbl.bits:
        raise ValidationError(f"Table {tbl.name!r} is not a BitwiseSwitch with defined bits.")
    bit_name = str(args.get("bit_name", "")).strip()
    if not bit_name or "enabled" not in args:
        raise ValidationError("bit_name and enabled are required for op='set_bitwise'.")
    if not isinstance(args["enabled"], bool):
        raise ValidationError("enabled must be a boolean for op='set_bitwise'.")
    valid_bits = [b.name for b in tbl.bits]
    if bit_name not in valid_bits:
        raise ValidationError(
            f"Unknown bit {bit_name!r} for {tbl.name!r}; expected one of {valid_bits}."
        )
    cur_bits = session.read_bitwise_state(table_id)
    return _PreviewResult(
        tbl.name,
        [(0, 0)],
        [{"bit": bit_name, "before": cur_bits.get(bit_name), "after": args["enabled"]}],
        1,
    )


_PREVIEW_DISPATCH: dict[
    str, Callable[[RomSession, TableDef, str, dict[str, Any]], _PreviewResult]
] = {
    "set_cells": _preview_set_cells,
    "pclink_math": _preview_pclink_math,
    "fill": _preview_fill,
    "nudge": _preview_nudge,
    "interpolate_h": _preview_spatial,
    "interpolate_v": _preview_spatial,
    "interpolate_2d": _preview_spatial,
    "extrapolate_h": _preview_spatial,
    "extrapolate_v": _preview_spatial,
    "smooth": _preview_spatial,
    "edit_axis": _preview_edit_axis,
    "interpolate_axis": _preview_interpolate_axis,
    "set_switch": _preview_switch,
    "set_bitwise": _preview_bitwise,
}


def _compute_edit_preview(
    session: RomSession, table_id: str, op: str, args: dict[str, Any]
) -> _PreviewResult:
    try:
        tbl = session.table(table_id)
    except KeyError as error:
        raise McpToolError(f"Unknown ROM table_id: {table_id!r}") from error

    if op in _NUMERIC_OPS:
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            hint = (
                "use op='set_switch'"
                if tbl.is_switch
                else (
                    "use op='set_bitwise'"
                    if tbl.is_bitwise
                    else "bloblist storage is not numerically editable"
                )
            )
            raise ValidationError(
                f"Operation {op!r} is not supported on {tbl.type} table {tbl.name!r} ({hint})."
            )
        tbl_scaling = session.active_scaling(table_id)
        if not tbl_scaling.is_writable:
            raise ValidationError(
                f"Table {tbl.name!r} scaling ({tbl_scaling.units}) has no inverse expression "
                "and is read-only."
            )

    handler = _PREVIEW_DISPATCH.get(op)
    if handler is None:
        raise ValidationError(f"Unsupported op: {op!r}")
    return handler(session, tbl, table_id, args)


_SPATIAL_APPLY: dict[str, Callable[[RomSession, str, list[tuple[int, int]]], bool]] = {
    "interpolate_h": rom_ops.interpolate_horizontal,
    "interpolate_v": rom_ops.interpolate_vertical,
    "interpolate_2d": rom_ops.interpolate_2d,
    "extrapolate_h": rom_ops.extrapolate_horizontal,
    "extrapolate_v": rom_ops.extrapolate_vertical,
    "smooth": rom_ops.smooth_selection,
}


def _apply_edit_operation(
    session: RomSession,
    tbl: TableDef,
    op: str,
    args: dict[str, Any],
    coords: list[tuple[int, int]],
) -> bool:
    table_id = tbl.id
    rationale = str(args["rationale"]).strip()
    if op == "set_cells":
        updates = {
            (int(item["row"]), int(item["col"])): float(item["value"]) for item in args["updates"]
        }
        changed = session.write_table_cells(table_id, updates, label=f"MCP: {rationale[:60]}")
    elif op == "pclink_math":
        expr = str(args["expression"]).strip()
        cells = (
            _parse_cell_coords(args["cells"], tbl.rows, tbl.cols)
            if args.get("cells") is not None
            else [(r, c) for r in range(tbl.rows) for c in range(tbl.cols)]
        )
        changed = rom_ops.apply_pclink_math(session, table_id, cells, expr) > 0
    elif op == "fill":
        cells = _parse_cell_coords(args["cells"], tbl.rows, tbl.cols)
        changed = rom_ops.fill_selection(session, table_id, cells, float(args["value"]))
    elif op == "nudge":
        cells = _parse_cell_coords(args["cells"], tbl.rows, tbl.cols)
        changed = rom_ops.nudge_selection(
            session,
            table_id,
            cells,
            steps=int(args.get("steps", 1)),
            coarse=bool(args.get("coarse", False)),
        )
    elif op in _SPATIAL_APPLY:
        changed = _SPATIAL_APPLY[op](session, table_id, coords)
    elif op == "edit_axis":
        axis = _parse_axis_lit(args["axis"])
        updates_ax = {int(item["index"]): float(item["value"]) for item in args["updates"]}
        changed = session.write_axis_values(
            table_id, axis, updates_ax, label=f"MCP: {rationale[:60]}"
        )
    elif op == "interpolate_axis":
        axis = _parse_axis_lit(args["axis"])
        indices = [int(i) for i in args["indices"]]
        changed = rom_ops.interpolate_axis(session, table_id, axis, indices)
    elif op == "set_switch":
        changed = session.write_switch_state(table_id, str(args["state_name"]).strip())
    else:
        changed = session.write_bitwise_bit(
            table_id, str(args["bit_name"]).strip(), bool(args["enabled"])
        )
    return changed


def _apply_prepared_rom_edit(
    bridge: WorkbenchBridge,
    prep: _PreparedEdit,
    args: dict[str, Any],
) -> dict[str, Any]:
    table_id = str(args["table_id"]).strip()
    op = str(args["op"]).strip()
    rationale = str(args["rationale"]).strip()
    expected_revision = int(args["expected_revision"])

    session = _require_rom_session(bridge)
    if session is not prep.session:
        raise McpToolError(
            "ROM session changed while awaiting confirmation; re-read the active ROM and retry."
        )
    if session.revision != expected_revision:
        raise McpToolError(
            f"ROM revision conflict: expected {expected_revision}, "
            f"current revision is {session.revision}."
        )
    try:
        tbl = session.table(table_id)
    except KeyError as exc:
        raise NotFoundError(f"Unknown ROM table_id: {table_id!r}") from exc
    try:
        changed = _apply_edit_operation(session, tbl, op, args, prep.coords)
    except (KeyError, IndexError, ValueError, ZeroDivisionError, OverflowError) as error:
        raise McpToolError(str(error)) from error

    if changed:
        bridge.notify_rom_edited(
            summary=f"ROM edited: {tbl.name} ({op})",
            table_id=table_id,
            cells=list(prep.coords),
            can_undo=session.can_undo,
        )
    return {
        "applied": bool(changed),
        "in_memory_only": True,
        "table_id": table_id,
        "table_name": tbl.name,
        "op": op,
        "rationale": rationale,
        "previous_revision": expected_revision,
        "revision": session.revision,
        "undo_depth": int(session.undo_depth),
        "redo_depth": int(session.redo_depth),
        "total_modified_cells": int(session.total_modified_cells()),
        "preview": prep.preview,
    }


def _prepare_rom_edit(
    bridge: WorkbenchBridge,
    table_id: str,
    op: str,
    expected_revision: int,
    args: dict[str, Any],
) -> _PreparedEdit:
    session = _require_rom_session(bridge)
    if session.revision != expected_revision:
        raise McpToolError(
            f"ROM revision conflict: expected {expected_revision}, "
            f"current revision is {session.revision}. Re-read the table and retry."
        )
    try:
        res = _compute_edit_preview(session, table_id, op, args)
    except (IndexError, OverflowError) as exc:
        raise ValidationError(str(exc)) from exc
    policy = bridge.controller().settings.agent.rom_edit_policy
    return _PreparedEdit(
        session=session,
        table_name=res.table_name,
        revision=session.revision,
        policy=policy,
        coords=res.coords,
        preview=res.preview,
        target_count=res.target_count,
    )


def _handle_edit_rom_cells(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    table_id = str(args.get("table_id", "")).strip()
    op = str(args.get("op", "")).strip()
    rationale = str(args.get("rationale", "")).strip()
    dry_run = bool(args.get("dry_run", False))
    if not table_id:
        raise ValidationError("table_id is required.")
    if not rationale:
        raise ValidationError("rationale is required for ROM edits.")
    if "expected_revision" not in args or type(args["expected_revision"]) is not int:
        raise ValidationError("expected_revision (integer) is required for ROM edits.")
    expected_revision = args["expected_revision"]
    if op not in _VALID_EDIT_OPS:
        raise ValidationError(f"op must be one of {sorted(_VALID_EDIT_OPS)}")

    prep = bridge.invoke(lambda: _prepare_rom_edit(bridge, table_id, op, expected_revision, args))
    if dry_run:
        return {
            "dry_run": True,
            "applied": False,
            "table_id": table_id,
            "table_name": prep.table_name,
            "op": op,
            "revision": prep.revision,
            "target_cells": prep.target_count,
            "preview": prep.preview,
            "rationale": rationale,
        }

    if prep.policy == "confirm":
        confirm_req = RomEditConfirmationRequest(
            table_id=table_id,
            table_name=prep.table_name,
            op=op,
            rationale=rationale,
            changed_cells=max(1, prep.target_count),
            preview=tuple(prep.preview[:32]),
        )
        ok_confirm = bridge.invoke(lambda: bridge.confirm_rom_edit(confirm_req), timeout_s=300.0)
        if not ok_confirm:
            return {
                "applied": False,
                "approved": False,
                "table_id": table_id,
                "table_name": prep.table_name,
                "reason": "ROM edit denied by operator (rom_edit_policy='confirm').",
            }

    return bridge.invoke(lambda: _apply_prepared_rom_edit(bridge, prep, args))


def register_write_rom_edit_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register the transactional in-memory ROM edit tool (edit_rom_cells)."""
    registry.register(
        ToolSpec(
            name="edit_rom_cells",
            description=(
                "Apply a transactional in-memory ROM calibration edit (cells, PCLink math, fill, "
                "nudge, interpolate, extrapolate, smooth, axis, switch, or bitwise). Requires "
                "expected_revision and rationale; never writes a .bin file to disk."
            ),
            input_schema={
                "type": "object",
                "required": ["table_id", "op", "expected_revision", "rationale"],
                "properties": {
                    "table_id": {"type": "string"},
                    "op": {
                        "type": "string",
                        "enum": [
                            "set_cells",
                            "pclink_math",
                            "fill",
                            "nudge",
                            "interpolate_h",
                            "interpolate_v",
                            "interpolate_2d",
                            "extrapolate_h",
                            "extrapolate_v",
                            "smooth",
                            "edit_axis",
                            "interpolate_axis",
                            "set_switch",
                            "set_bitwise",
                        ],
                    },
                    "expected_revision": {"type": "integer"},
                    "rationale": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                    "cells": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "integer"}},
                    },
                    "updates": {"type": "array", "items": {"type": "object"}},
                    "expression": {"type": "string"},
                    "value": {"type": "number"},
                    "steps": {"type": "integer"},
                    "coarse": {"type": "boolean"},
                    "axis": {"type": "string", "enum": ["x", "y"]},
                    "indices": {"type": "array", "items": {"type": "integer"}},
                    "state_name": {"type": "string"},
                    "bit_name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
            },
            handler=lambda args: _handle_edit_rom_cells(bridge, args),
            read_only=False,
        )
    )
