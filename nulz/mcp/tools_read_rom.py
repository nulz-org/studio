"""Read-only MCP tools for ROM inspection, tables, diffs, and live tracker state."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.errors import NotFoundError, ValidationError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.mcp.read_result import ReadResults, read_page_schema_properties
from nulz.mcp.tools_read_rom_diff import (
    get_rom_diff_input_schema,
    produce_filtered_rom_diff,
    register_diff_rom_bytes_tool,
)
from nulz.mcp.tools_read_rom_live import (
    axis_channel_key,
    read_non_numeric_delta,
    resolve_live_tuning_manager,
    serialize_axis_live_tuning,
    serialize_list_axis,
    serialize_runtime_live_tuning,
    serialize_table_live_tuning,
)
from nulz.mcp.tools_read_state import _finite_or_none, _paginated_read, _rom_summary
from nulz.rom.card_options import x_axis_metadata
from nulz.rom.checksums import ChecksumError
from nulz.rom.engine import RomSession, match_compatible_scaling
from nulz.rom.ops import compute_view_matrix

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.models import TableDef

_VALID_TABLE_MODES = frozenset(
    {
        "current",
        "stock",
        "compare",
        "delta_stock",
        "delta_compare",
    }
)


def _table_unit(session: RomSession, tbl: TableDef) -> str:
    active_map = getattr(session, "_active_table_scalings", {})
    if tbl.scaling is not None or tbl.scalings or tbl.id in active_map:
        return session.active_scaling(tbl.id).units
    return ""


def _handle_get_rom_info(bridge: WorkbenchBridge) -> dict[str, Any]:
    def _collect() -> dict[str, Any]:
        session = bridge.rom_session()
        if session is None:
            return {"loaded": False}
        info = _rom_summary(session)
        try:
            cs_report = session.verify_checksums()
        except ChecksumError as exc:
            cs_key = (
                session.definition.checksum_layout.key
                if session.definition.checksum_layout is not None
                else (
                    f"{session.definition.rom_id.xmlid}:{session.checksum_provider.provider_id}"
                    if session.checksum_provider is not None
                    else None
                )
            )
            info["checksums"] = {
                "layout_key": cs_key,
                "all_ok": False,
                "error": str(exc),
                "domains": [],
            }
        else:
            info["checksums"] = (
                {
                    "layout_key": cs_report.layout_key,
                    "all_ok": cs_report.valid,
                    "domains": [
                        {
                            "key": d.key,
                            "kind": d.kind,
                            "ok": d.valid,
                            "stored": f"0x{d.stored:X}",
                            "calculated": f"0x{d.calculated:X}",
                            "retained": d.retained,
                        }
                        for d in cs_report.domains
                    ],
                }
                if cs_report is not None
                else None
            )
        info["modified_tables"] = session.modified_table_counts()
        mismatches = session.check_mirror_parity(source="current")
        info["mirror_parity"] = {
            "in_sync": not mismatches,
            "mismatch_count": len(mismatches),
            "mismatches": [m.describe() for m in mismatches],
        }
        info["live_tuning"] = serialize_runtime_live_tuning(bridge, session, include_rom_meta=True)
        return info

    return bridge.invoke(_collect)


def _produce_list_rom_tables(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    search = str(filters.get("search", "")).strip().lower()
    category = str(filters.get("category", "")).strip().lower()
    kind = str(filters.get("kind", "")).strip().lower()
    only_modified = bool(filters.get("only_modified", False))

    def _collect() -> dict[str, Any]:
        session = bridge.rom_session()
        if session is None:
            raise NotFoundError("No ROM image is currently loaded.")
        mod_counts = session.modified_table_counts()
        lt_mgr = resolve_live_tuning_manager(bridge, session)
        rows = []
        for tbl in session.definition.tables:
            mod_n = mod_counts.get(tbl.id, 0)
            if only_modified and mod_n == 0:
                continue
            if category and category not in tbl.category.lower():
                continue
            if kind and tbl.type.lower() != kind:
                continue
            if search and not tbl.matches_query(search):
                continue
            entry: dict[str, Any] = {
                "id": tbl.id,
                "name": tbl.name,
                "category": tbl.category,
                "type": tbl.type,
                "address": f"0x{tbl.address:X}",
                "rows": tbl.rows,
                "cols": tbl.cols,
                "unit": _table_unit(session, tbl),
                "modified_cells": mod_n,
                "has_mirrors": bool(tbl.has_mirrors),
                "copy_count": int(tbl.copy_count),
                "x_axis": serialize_list_axis(session, tbl, "x"),
                "y_axis": serialize_list_axis(session, tbl, "y"),
                "live_tuning": serialize_table_live_tuning(tbl, mgr=lt_mgr, session=session),
            }
            if tbl.is_2d or tbl.x_axis is not None:
                entry.update(x_axis_metadata(session, tbl))
            rows.append(entry)
        return {
            "rom_id": session.definition.rom_id.xmlid,
            "revision": session.revision,
            "live_tuning": serialize_runtime_live_tuning(bridge, session, mgr=lt_mgr),
            "count": len(rows),
            "tables": rows,
        }

    return bridge.invoke(_collect)


def _resolve_blob_compare_table(
    session: RomSession, tbl: TableDef, table_id: str
) -> tuple[RomSession, TableDef]:
    if session.compare_session is None:
        raise ValueError("No compare ROM is loaded.")
    matched = session.find_compare_table(table_id)
    if matched is None:
        raise ValueError(
            f"Table {tbl.name!r} not found in compare ROM "
            f"{session.compare_session.definition.rom_id.xmlid}"
        )
    cmp_sess, cmp_tbl = matched
    is_raw_blob_only = not tbl.is_switch and not tbl.is_bitwise and tbl.storage_type == "bloblist"
    cmp_raw_blob_only = (
        not cmp_tbl.is_switch and not cmp_tbl.is_bitwise and cmp_tbl.storage_type == "bloblist"
    )
    if (
        cmp_tbl.is_switch != tbl.is_switch
        or cmp_tbl.is_bitwise != tbl.is_bitwise
        or is_raw_blob_only != cmp_raw_blob_only
    ):
        raise ValueError(
            f"Compare table {cmp_tbl.name!r} has incompatible type "
            f"{cmp_tbl.type}/{cmp_tbl.storage_type} (expected {tbl.type}/{tbl.storage_type})"
        )
    return cmp_sess, cmp_tbl


def _serialize_available_bits(tbl: TableDef) -> list[dict[str, Any]]:
    avail_bits: list[dict[str, Any]] = []
    for b in tbl.bits or ():
        entry: dict[str, Any] = {"name": b.name, "position": b.position}
        if b.address is not None:
            entry["address"] = f"0x{b.address:06X}"
        if b.description:
            entry["description"] = b.description
        avail_bits.append(entry)
    return avail_bits


def _read_non_numeric_table(  # noqa: PLR0913
    session: RomSession,
    tbl: TableDef,
    table_id: str,
    mode: str,
    src: Literal["current", "stock", "compare"],
    *,
    bridge: WorkbenchBridge,
) -> dict[str, Any]:
    if mode in {"delta_stock", "delta_compare"}:
        delta_mode: Literal["delta_stock", "delta_compare"] = (
            "delta_stock" if mode == "delta_stock" else "delta_compare"
        )
        return read_non_numeric_delta(
            session,
            tbl,
            table_id,
            delta_mode,
            bridge=bridge,
            resolve_compare_table=_resolve_blob_compare_table,
            serialize_available_bits=_serialize_available_bits,
        )
    try:
        state_name: str | None = None
        bits_map: dict[str, bool] | None = None
        meta_tbl = tbl
        meta_sess = session
        cmp_rom_id: str | None = None
        if mode == "compare" and session.compare_session is not None:
            meta_sess, meta_tbl = _resolve_blob_compare_table(session, tbl, table_id)
            cmp_rom_id = meta_sess.definition.rom_id.xmlid
            read_src: Literal["current", "stock", "compare"] = "current"
        else:
            read_src = src
        raw_bytes = meta_sess.read_table_raw_bytes(meta_tbl.id, source=read_src)
        if meta_tbl.is_switch:
            state_name, raw_bytes = meta_sess.read_switch_state(meta_tbl.id, source=read_src)
        elif meta_tbl.is_bitwise:
            bits_map = meta_sess.read_bitwise_state(meta_tbl.id, source=read_src)
        mod_cells = sorted([r, c] for r, c in meta_sess.modified_cells(meta_tbl.id))
    except (IndexError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc

    lt_mgr = resolve_live_tuning_manager(bridge, session)
    out: dict[str, Any] = {
        "rom_id": session.definition.rom_id.xmlid,
        "revision": session.revision,
        "table": {
            "id": meta_tbl.id,
            "name": meta_tbl.name,
            "category": meta_tbl.category,
            "type": meta_tbl.type,
            "address": f"0x{meta_tbl.address:X}",
            "mirrors": [f"0x{a:X}" for a in meta_tbl.mirrors],
            "mirror_mismatches": [
                m.describe() for m in meta_sess.check_mirror_parity(table_id=meta_tbl.id)
            ],
            "rows": 1,
            "cols": len(raw_bytes),
            "unit": "",
            "description": meta_tbl.description,
            "live_tuning": serialize_table_live_tuning(
                meta_tbl, mgr=lt_mgr, session=meta_sess, include_protocol_meta=True
            ),
        },
        "live_tuning": serialize_runtime_live_tuning(bridge, session, mgr=lt_mgr),
        "mode": mode,
        "row_slice": [0, 1],
        "col_slice": [0, len(raw_bytes)],
        "x_axis": {
            "name": None,
            "unit": "",
            "channel_key": None,
            "description": "",
            "mirrors": [],
            "live_tuning": None,
            "values": [],
        },
        "y_axis": {
            "name": None,
            "unit": "",
            "channel_key": None,
            "description": "",
            "mirrors": [],
            "live_tuning": None,
            "values": [],
        },
        "raw_hex": raw_bytes.hex(" ").upper(),
        "values": [[int(b) for b in raw_bytes]],
        "modified_cells": mod_cells,
    }
    if cmp_rom_id is not None:
        out["compare_rom_id"] = cmp_rom_id
    if meta_tbl.is_switch:
        out["state"] = state_name
        out["available_states"] = [st.name for st in (meta_tbl.states or ())]
    if meta_tbl.is_bitwise:
        out["bits"] = bits_map or {}
        out["available_bits"] = _serialize_available_bits(meta_tbl)
    return out


def _read_compare_numeric_matrix(
    session: RomSession,
    tbl: TableDef,
    table_id: str,
    mode: str,
) -> tuple[RomSession, TableDef, str, tuple[tuple[float, ...], ...]]:
    if session.compare_session is None:
        raise ValueError("No compare ROM is loaded.")
    matched = session.find_compare_table(table_id)
    if matched is None:
        raise ValueError(
            f"Table {tbl.name!r} not found in compare ROM "
            f"{session.compare_session.definition.rom_id.xmlid}"
        )
    cmp_sess, cmp_tbl = matched
    if cmp_tbl.is_switch or cmp_tbl.is_bitwise or cmp_tbl.storage_type == "bloblist":
        raise ValueError(
            f"Compare table {cmp_tbl.name!r} has incompatible type "
            f"{cmp_tbl.type}/{cmp_tbl.storage_type} (expected numeric {tbl.type})"
        )
    target_sc = session.active_scaling(table_id)
    other_sc = match_compatible_scaling(
        cmp_tbl.available_scalings,
        cmp_sess.active_scaling(cmp_tbl.id),
        target_sc,
    )
    if other_sc is None:
        raise ValueError(
            f"Compare table {cmp_tbl.name!r} has incompatible units "
            f"({cmp_sess.active_scaling(cmp_tbl.id).units or 'raw'} "
            f"vs {target_sc.units or 'raw'})"
        )
    cmp_rom_id = cmp_sess.definition.rom_id.xmlid
    if mode == "compare":
        raw_cmp = cmp_sess.read_table_matrix(cmp_tbl.id, source="current", scaling=other_sc)
        matrix = tuple(tuple(float(v) for v in row) for row in raw_cmp)
        return cmp_sess, cmp_tbl, cmp_rom_id, matrix
    raw_delta = compute_view_matrix(session, table_id, "delta")
    matrix = tuple(tuple(float(v) if v is not None else math.nan for v in row) for row in raw_delta)
    return session, tbl, cmp_rom_id, matrix


def _resolve_numeric_view_matrix(
    session: RomSession,
    tbl: TableDef,
    table_id: str,
    mode: str,
) -> tuple[RomSession, TableDef, str | None, tuple[tuple[float, ...], ...]]:
    if mode == "current":
        raw = session.read_table_matrix_cached(table_id, source="current")
        return session, tbl, None, tuple(tuple(float(v) for v in row) for row in raw)
    if mode == "stock":
        raw = session.read_table_matrix_cached(table_id, source="stock")
        return session, tbl, None, tuple(tuple(float(v) for v in row) for row in raw)
    if mode in ("compare", "delta_compare") and session.compare_session is not None:
        return _read_compare_numeric_matrix(session, tbl, table_id, mode)
    if mode == "compare":
        raw_cmp = compute_view_matrix(session, table_id, "compare")
        return (
            session,
            tbl,
            None,
            tuple(tuple(float(v) if v is not None else math.nan for v in row) for row in raw_cmp),
        )
    if mode == "delta_stock":
        cur = session.read_table_matrix_cached(table_id, source="current")
        stk = session.read_table_matrix_cached(table_id, source="stock")
        return (
            session,
            tbl,
            None,
            tuple(
                tuple(c - s for c, s in zip(crow, srow, strict=True))
                for crow, srow in zip(cur, stk, strict=True)
            ),
        )
    raw_delta = compute_view_matrix(session, table_id, "delta")
    return (
        session,
        tbl,
        None,
        tuple(tuple(float(v) if v is not None else math.nan for v in row) for row in raw_delta),
    )


def _slice_bounds(raw_range: object, total: int, name: str) -> tuple[int, int]:
    if raw_range is None:
        return 0, total
    if (
        not isinstance(raw_range, list)
        or len(raw_range) != 2
        or not all(type(x) is int for x in raw_range)
    ):
        raise ValidationError(f"{name} must be [start, end_exclusive]")
    lo = max(0, min(total, int(raw_range[0])))
    hi = max(lo, min(total, int(raw_range[1])))
    return lo, hi


def _read_numeric_table(
    session: RomSession,
    tbl: TableDef,
    table_id: str,
    filters: dict[str, Any],
    *,
    bridge: WorkbenchBridge,
) -> dict[str, Any]:
    mode = str(filters.get("mode", "current"))
    src: Literal["current", "stock", "compare"] = (
        "stock" if mode == "stock" else ("compare" if mode == "compare" else "current")
    )
    try:
        meta_sess, meta_tbl, cmp_rom_id, view_matrix = _resolve_numeric_view_matrix(
            session, tbl, table_id, mode
        )
    except (IndexError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc

    total_rows = len(view_matrix)
    total_cols = len(view_matrix[0]) if total_rows else 0
    r0, r1 = _slice_bounds(filters.get("row_range"), total_rows, "row_range")
    c0, c1 = _slice_bounds(filters.get("col_range"), total_cols, "col_range")

    axis_src: Literal["current", "stock", "compare"] = (
        "current" if (mode == "compare" and session.compare_session is not None) else src
    )
    x_unit = (
        meta_sess.active_axis_scaling(meta_tbl.id, "x").units if meta_tbl.x_axis is not None else ""
    )
    y_unit = (
        meta_sess.active_axis_scaling(meta_tbl.id, "y").units if meta_tbl.y_axis is not None else ""
    )
    try:
        x_vals = (
            list(meta_sess.read_axis_values_cached(meta_tbl.id, "x", source=axis_src))
            if meta_tbl.x_axis is not None
            else []
        )
        y_vals = (
            list(meta_sess.read_axis_values_cached(meta_tbl.id, "y", source=axis_src))
            if meta_tbl.y_axis is not None
            else []
        )
    except (IndexError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc

    sliced = [
        [
            (round(fv, 6) if isinstance((fv := _finite_or_none(v)), (int, float)) else None)
            for v in row[c0:c1]
        ]
        for row in view_matrix[r0:r1]
    ]
    x_vals_safe = (
        [_finite_or_none(v) if isinstance(v, (int, float)) else v for v in x_vals[c0:c1]]
        if x_vals
        else []
    )
    y_vals_safe = (
        [_finite_or_none(v) if isinstance(v, (int, float)) else v for v in y_vals[r0:r1]]
        if y_vals
        else []
    )
    mod_cells = sorted(
        [r, c] for r, c in meta_sess.modified_cells(meta_tbl.id) if r0 <= r < r1 and c0 <= c < c1
    )
    lt_mgr = resolve_live_tuning_manager(bridge, session)
    res_out: dict[str, Any] = {
        "rom_id": session.definition.rom_id.xmlid,
        "revision": session.revision,
        "table": {
            "id": meta_tbl.id,
            "name": meta_tbl.name,
            "category": meta_tbl.category,
            "type": meta_tbl.type,
            "address": f"0x{meta_tbl.address:X}",
            "mirrors": [f"0x{a:X}" for a in meta_tbl.mirrors],
            "mirror_mismatches": [
                m.describe() for m in meta_sess.check_mirror_parity(table_id=meta_tbl.id)
            ],
            "rows": total_rows,
            "cols": total_cols,
            "unit": _table_unit(session, tbl),
            "description": meta_tbl.description,
            "live_tuning": serialize_table_live_tuning(
                meta_tbl, mgr=lt_mgr, session=meta_sess, include_protocol_meta=True
            ),
        },
        "live_tuning": serialize_runtime_live_tuning(bridge, session, mgr=lt_mgr),
        "mode": mode,
        "row_slice": [r0, r1],
        "col_slice": [c0, c1],
        "x_axis": {
            "name": meta_tbl.x_axis.name if meta_tbl.x_axis is not None else None,
            "unit": x_unit,
            "channel_key": axis_channel_key(meta_tbl.x_axis),
            "description": meta_tbl.x_axis.description if meta_tbl.x_axis is not None else "",
            "mirrors": (
                [f"0x{a:X}" for a in meta_tbl.x_axis.mirrors] if meta_tbl.x_axis is not None else []
            ),
            "live_tuning": serialize_axis_live_tuning(meta_tbl.x_axis),
            "values": x_vals_safe,
        },
        "y_axis": {
            "name": meta_tbl.y_axis.name if meta_tbl.y_axis is not None else None,
            "unit": y_unit,
            "channel_key": axis_channel_key(meta_tbl.y_axis),
            "description": meta_tbl.y_axis.description if meta_tbl.y_axis is not None else "",
            "mirrors": (
                [f"0x{a:X}" for a in meta_tbl.y_axis.mirrors] if meta_tbl.y_axis is not None else []
            ),
            "live_tuning": serialize_axis_live_tuning(meta_tbl.y_axis),
            "values": y_vals_safe,
        },
        "values": sliced,
        "modified_cells": mod_cells,
    }
    if cmp_rom_id is not None:
        res_out["compare_rom_id"] = cmp_rom_id
    return res_out


def _produce_read_rom_table(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    table_id = filters.get("table_id")
    if not isinstance(table_id, str) or not table_id.strip():
        raise ValidationError("table_id must be a non-empty string")
    mode = filters.get("mode", "current")
    if not isinstance(mode, str) or mode not in _VALID_TABLE_MODES:
        raise ValidationError(f"mode must be one of {sorted(_VALID_TABLE_MODES)}")

    def _collect() -> dict[str, Any]:
        session = bridge.rom_session()
        if session is None:
            raise NotFoundError("No ROM image is currently loaded.")
        try:
            tbl = session.table(table_id)
        except KeyError as error:
            raise NotFoundError(f"Unknown ROM table: {table_id!r}") from error
        if mode in {"compare", "delta_compare"} and not session.has_compare:
            raise ValidationError("No compare ROM is loaded for compare view mode.")
        src: Literal["current", "stock", "compare"] = (
            "stock" if mode == "stock" else ("compare" if mode == "compare" else "current")
        )
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            return _read_non_numeric_table(session, tbl, table_id, mode, src, bridge=bridge)
        return _read_numeric_table(session, tbl, table_id, filters, bridge=bridge)

    return bridge.invoke(_collect)


def _produce_get_rom_diff(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    return produce_filtered_rom_diff(bridge, filters)


def _handle_get_rom_tracker_state(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    table_id = args.get("table_id")
    if not isinstance(table_id, str) or not table_id.strip():
        raise ValidationError("table_id must be a non-empty string")

    def _collect() -> dict[str, Any]:
        tracker = bridge.rom_tracker()
        session = bridge.rom_session()
        if tracker is None or session is None:
            raise NotFoundError("ROM live tracker is not active.")
        try:
            session.table(table_id)
        except KeyError as exc:
            raise NotFoundError(f"Unknown ROM table: {table_id!r}") from exc
        is_watched = table_id in tracker.tracked_table_ids()
        states_map = getattr(tracker, "_states", {})
        state = states_map.get(table_id)
        binding = tracker.binding_for(table_id)
        binding_doc = {
            "x_channel": binding.x_channel,
            "y_channel": binding.y_channel,
            "overlay_channel": binding.overlay_channel,
        }
        if state is None:
            return {"table_id": table_id, "watched": is_watched, "binding": binding_doc}
        rows = len(state.hits)
        cols = len(state.hits[0]) if rows else 0
        overlay = [
            [
                round(m, 6)
                if ((m := state.overlay_mean(r, c)) is not None and math.isfinite(m))
                else None
                for c in range(cols)
            ]
            for r in range(rows)
        ]
        return {
            "table_id": table_id,
            "watched": is_watched,
            "hit_mode": tracker.hit_mode,
            "trail_length": tracker.trail_length,
            "binding": binding_doc,
            "cursor": {
                "fx": (
                    round(state.fx, 4)
                    if (state.fx is not None and math.isfinite(state.fx))
                    else None
                ),
                "fy": (
                    round(state.fy, 4)
                    if (state.fy is not None and math.isfinite(state.fy))
                    else None
                ),
                "row": state.active_r,
                "col": state.active_c,
                "x_val": _finite_or_none(state.x_val),
                "y_val": _finite_or_none(state.y_val),
                "interpolated_z": _finite_or_none(state.interpolated_output),
            },
            "max_hits": state.max_hits(),
            "hit_counts": [list(row) for row in state.hits],
            "overlay_mean": overlay,
            "trail": [
                {
                    "fx": round(pt.fx, 4) if math.isfinite(pt.fx) else None,
                    "fy": round(pt.fy, 4) if math.isfinite(pt.fy) else None,
                    "ts": round(pt.timestamp, 4) if math.isfinite(pt.timestamp) else None,
                }
                for pt in state.trail
            ],
        }

    return bridge.invoke(_collect)


def register_read_rom_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register read-only ROM info, table, diff, and tracker MCP tools."""
    page_props = read_page_schema_properties()

    registry.register(
        ToolSpec(
            name="get_rom_info",
            description=(
                "Return loaded ROM identity, definition pack metadata, checksum report, "
                "compare status, Live Tuning metadata and runtime state, revision, and "
                "undo/redo depths."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: _handle_get_rom_info(bridge),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="list_rom_tables",
            description="Search and list calibration tables in the loaded ROM session.",
            input_schema={
                "type": "object",
                "properties": {
                    "search": {"type": "string"},
                    "category": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "description": "Table kind (1D, 2D, 3D, Switch, BitwiseSwitch).",
                    },
                    "only_modified": {"type": "boolean"},
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=lambda args: _paginated_read(
                read_results,
                "list_rom_tables",
                args,
                lambda f: _produce_list_rom_tables(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: (
                f"list_rom_tables({a.get('search') or a.get('category') or 'all'})"
            ),
        )
    )

    registry.register(
        ToolSpec(
            name="read_rom_table",
            description=(
                "Read a ROM calibration table matrix, axes, units, and modified cells in "
                "current/stock/compare/delta view."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "table_id": {"type": "string"},
                    "mode": {
                        "type": "string",
                        "enum": sorted(_VALID_TABLE_MODES),
                        "description": "Matrix view mode (default: current).",
                    },
                    "row_range": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                    },
                    "col_range": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                    },
                    **page_props,
                },
                "required": ["table_id"],
                "additionalProperties": False,
            },
            handler=lambda args: _paginated_read(
                read_results,
                "read_rom_table",
                args,
                lambda f: _produce_read_rom_table(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"read_rom_table({a.get('table_id', '')})",
        )
    )

    registry.register(
        ToolSpec(
            name="get_rom_diff",
            description=(
                "Return per-table diff summary of the loaded ROM session against stock or "
                "compare ROM, with optional category/search/kind filters, compact summary mode, "
                "and unmapped byte diff preview."
            ),
            input_schema=get_rom_diff_input_schema(page_props),
            handler=lambda args: _paginated_read(
                read_results,
                "get_rom_diff",
                args,
                lambda f: _produce_get_rom_diff(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    register_diff_rom_bytes_tool(registry, bridge, read_results)

    registry.register(
        ToolSpec(
            name="get_rom_tracker_state",
            description=(
                "Return live ROM map tracker state (axis bindings, crosshair, hit count matrix, "
                "overlay means, trail)."
            ),
            input_schema={
                "type": "object",
                "properties": {"table_id": {"type": "string"}},
                "required": ["table_id"],
                "additionalProperties": False,
            },
            handler=lambda args: _handle_get_rom_tracker_state(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )
