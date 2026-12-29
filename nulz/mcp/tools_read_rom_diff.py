"""Filtered ROM diff, compact summary mode, and raw/unmapped byte diff MCP tools."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.errors import NotFoundError, ValidationError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.mcp.read_result import ReadResults, read_page_schema_properties
from nulz.mcp.tools_read_rom_live import (
    serialize_detected_features,
    serialize_rom_resolution_meta,
)
from nulz.mcp.tools_read_state import _paginated_read
from nulz.rom.byte_diff import (
    DEFAULT_MAX_BYTES_PER_RUN,
    DEFAULT_MAX_RUNS,
    ByteDiffOptions,
    ByteDiffRun,
    ByteDiffSnapshot,
    RomByteDiffResult,
    compute_rom_byte_diff_from_snapshot,
    snapshot_rom_byte_diff,
)
from nulz.rom.ops import compute_diff_summary, compute_feature_compare_summary

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession
    from nulz.rom.ops_view import TableDiffSummary

_MAX_CONTEXT_BYTES = 64
_MAX_RUNS_LIMIT = 1000
_MAX_BYTES_PER_RUN_LIMIT = 4096
_UNMAPPED_PREVIEW_MAX_RUNS = 128
_UNMAPPED_PREVIEW_MAX_BYTES = 64


def _require_optional_str(raw: object, name: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValidationError(f"{name} must be a string")
    return raw.strip()


def _require_optional_bool(raw: object, name: str, *, default: bool) -> bool:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise ValidationError(f"{name} must be a boolean")
    return raw


def _require_optional_int(
    raw: object,
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if raw is None:
        return default
    if type(raw) is not int or raw < minimum or raw > maximum:
        raise ValidationError(f"{name} must be an integer in {minimum}..{maximum}")
    return raw


def _parse_optional_address(raw: object, name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValidationError(f"{name} must be a non-negative integer or hex string")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValidationError(f"{name} must be a non-negative integer or hex string")
        try:
            val = int(text, 0)
        except ValueError as exc:
            raise ValidationError(
                f"{name} must be a non-negative integer or hex string, got {raw!r}"
            ) from exc
    else:
        raise ValidationError(f"{name} must be a non-negative integer or hex string")
    if val < 0:
        raise ValidationError(f"{name} must be non-negative, got {raw!r}")
    return val


def _matches_diff_filters(
    session: RomSession,
    diff: TableDiffSummary,
    *,
    category: str,
    kind: str,
    search: str,
) -> bool:
    if category and category not in diff.category.lower():
        return False
    if kind and diff.type.lower() != kind:
        return False
    if search:
        tbl = session.definition.table_by_id(diff.table_id)
        if tbl is not None:
            return tbl.matches_query(search)
        return (
            search in diff.table_id.lower()
            or search in diff.name.lower()
            or search in diff.category.lower()
        )
    return True


def _serialize_diff_table_row(diff: TableDiffSummary) -> dict[str, Any]:
    row: dict[str, Any] = {
        "table_id": diff.table_id,
        "name": diff.name,
        "category": diff.category,
        "type": diff.type,
        "feature_id": diff.feature_id,
        "via_base_fallback": diff.via_base_fallback,
        "changed_cells": diff.changed_cells,
        "total_cells": diff.total_cells,
        "changed_axes": list(diff.changed_axes),
        "min_delta": (
            round(diff.min_delta, 6)
            if (diff.min_delta is not None and math.isfinite(diff.min_delta))
            else None
        ),
        "max_delta": (
            round(diff.max_delta, 6)
            if (diff.max_delta is not None and math.isfinite(diff.max_delta))
            else None
        ),
        "mean_delta": (
            round(diff.mean_delta, 6)
            if (diff.mean_delta is not None and math.isfinite(diff.mean_delta))
            else None
        ),
    }
    if diff.compare_table_id is not None:
        row["compare_table_id"] = diff.compare_table_id
        row["compare_table_name"] = diff.compare_table_name
    return row


@dataclass
class _CategoryBucket:
    category: str
    changed_tables: int = 0
    changed_cells: int = 0
    changed_axes_tables: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)


def _build_diff_summary_buckets(diffs: list[TableDiffSummary]) -> dict[str, Any]:
    by_cat_map: dict[str, _CategoryBucket] = {}
    by_kind: dict[str, int] = {}
    changed_cells_total = 0
    changed_axes_tables = 0
    for item in diffs:
        changed_cells_total += item.changed_cells
        if item.changed_axes:
            changed_axes_tables += 1
        by_kind[item.type] = by_kind.get(item.type, 0) + 1
        bucket = by_cat_map.get(item.category)
        if bucket is None:
            bucket = _CategoryBucket(category=item.category)
            by_cat_map[item.category] = bucket
        bucket.changed_tables += 1
        bucket.changed_cells += item.changed_cells
        if item.changed_axes:
            bucket.changed_axes_tables += 1
        bucket.by_kind[item.type] = bucket.by_kind.get(item.type, 0) + 1

    categories = [
        {
            "category": bucket.category,
            "changed_tables": bucket.changed_tables,
            "changed_cells": bucket.changed_cells,
            "changed_axes_tables": bucket.changed_axes_tables,
            "by_kind": dict(sorted(bucket.by_kind.items())),
        }
        for _cat, bucket in sorted(by_cat_map.items())
    ]
    return {
        "changed_cells": changed_cells_total,
        "changed_axes_tables": changed_axes_tables,
        "by_category": categories,
        "by_kind": dict(sorted(by_kind.items())),
    }


def _serialize_byte_diff_run(run: ByteDiffRun, *, include_context: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "start": f"0x{run.start:X}",
        "end": f"0x{run.end:X}",
        "length": run.length,
        "mapped": run.mapped,
        "in_checksum": run.in_checksum,
        "before_hex": run.before_bytes.hex(" ").upper(),
        "after_hex": run.after_bytes.hex(" ").upper(),
        "truncated": run.truncated,
    }
    if run.table_ids:
        entry["table_ids"] = list(run.table_ids)
    if include_context:
        entry["leading_context_hex"] = run.leading_context.hex(" ").upper()
        entry["trailing_context_hex"] = run.trailing_context.hex(" ").upper()
    return entry


def _serialize_unmapped_section(res: RomByteDiffResult, *, include_runs: bool) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "changed_bytes": res.matched_changed_bytes,
        "unmapped_changed_bytes": res.unmapped_changed_bytes,
        "checksum_changed_bytes": res.checksum_changed_bytes,
        "run_count": res.total_runs,
        "working_size": res.working_size,
        "baseline_size": res.baseline_size,
        "size_mismatch": res.size_mismatch,
        "uncompared_tail_bytes": res.uncompared_tail_bytes,
        "cross_rom": res.cross_rom,
        "address_space_aligned": res.address_space_aligned,
    }
    if include_runs:
        doc["returned_runs"] = len(res.runs)
        doc["truncated_runs"] = res.truncated_runs
        doc["runs"] = [_serialize_byte_diff_run(run, include_context=False) for run in res.runs]
    return doc


def get_rom_diff_input_schema(page_props: dict[str, object]) -> dict[str, Any]:
    """Return JSON Schema for ``get_rom_diff`` with filters, summary, and unmapped options."""
    return {
        "type": "object",
        "properties": {
            "against": {"type": "string", "enum": ["stock", "compare"]},
            "category": {
                "type": "string",
                "description": "Case-insensitive substring filter on table category.",
            },
            "search": {
                "type": "string",
                "description": (
                    "Case-insensitive filter matching table id, name, category, or "
                    "BitwiseSwitch bits."
                ),
            },
            "kind": {
                "type": "string",
                "description": "Table kind (1D, 2D, 3D, Switch, BitwiseSwitch).",
            },
            "summary_only": {
                "type": "boolean",
                "description": (
                    "Return compact category/kind summary counts without individual table rows."
                ),
            },
            "include_unmapped": {
                "type": "boolean",
                "description": (
                    "Include unmapped byte diff summary (and capped runs when summary_only is "
                    "false) outside active ROM definitions."
                ),
            },
            "include_checksums": {
                "type": "boolean",
                "description": (
                    "Include known checksum field bytes in unmapped_bytes (default: false)."
                ),
            },
            **page_props,
        },
        "additionalProperties": False,
    }


def _filter_unavailable_tables(
    session: RomSession,
    unavailable: tuple[tuple[str, str, str | None, str], ...],
    query: tuple[str, str, str],
) -> list[dict[str, Any]]:
    category, kind, search = query
    rows: list[dict[str, Any]] = []
    for tid, tname, fid, reason in unavailable:
        tbl = session.definition.table_by_id(tid)
        if tbl is not None and (
            (category and category not in tbl.category.lower())
            or (kind and tbl.type.lower() != kind)
            or (search and not tbl.matches_query(search))
        ):
            continue
        rows.append({"table_id": tid, "name": tname, "feature_id": fid, "reason": reason})
    return rows


def _attach_compare_diff_metadata(
    out: dict[str, Any],
    session: RomSession,
    query: tuple[str, str, str],
    *,
    summary_only: bool,
) -> None:
    if session.compare_session is not None:
        cmp_def = session.compare_session.definition
        out["compare_rom_id"] = cmp_def.rom_id.xmlid
        out["compare_match_kind"] = cmp_def.match_kind
        out["compare_code_layout_id"] = cmp_def.code_layout_id or None
        out["compare_checksum_layout_id"] = cmp_def.checksum_layout_id or None
    feat_cmp = compute_feature_compare_summary(session)
    if feat_cmp is None:
        return
    out["compare_features"] = {
        "differs": feat_cmp.differs,
        "primary": serialize_detected_features(feat_cmp.primary_features),
        "compare": serialize_detected_features(feat_cmp.compare_features),
        "shared_ids": list(feat_cmp.shared_ids),
        "only_in_primary": serialize_detected_features(feat_cmp.only_in_primary),
        "only_in_compare": serialize_detected_features(feat_cmp.only_in_compare),
        "fallback_tables_count": feat_cmp.fallback_tables_count,
    }
    unavail_rows = _filter_unavailable_tables(session, feat_cmp.unavailable_tables, query)
    out["unavailable_table_count"] = len(unavail_rows)
    if not summary_only:
        out["unavailable_tables"] = unavail_rows


def produce_filtered_rom_diff(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    """Produce filtered, summary-capable, and optional unmapped-byte-aware ROM diff."""
    against = filters.get("against", "stock")
    if against not in {"stock", "compare"}:
        raise ValidationError("against must be 'stock' or 'compare'")
    against_lit: Literal["stock", "compare"] = "compare" if against == "compare" else "stock"
    category = _require_optional_str(filters.get("category"), "category").lower()
    search = _require_optional_str(filters.get("search"), "search").lower()
    kind = _require_optional_str(filters.get("kind"), "kind").lower()
    summary_only = _require_optional_bool(
        filters.get("summary_only"), "summary_only", default=False
    )
    include_unmapped = _require_optional_bool(
        filters.get("include_unmapped"), "include_unmapped", default=False
    )
    include_checksums = _require_optional_bool(
        filters.get("include_checksums"), "include_checksums", default=False
    )

    def _collect() -> tuple[dict[str, Any], ByteDiffSnapshot | None]:
        session = bridge.rom_session()
        if session is None:
            raise NotFoundError("No ROM image is currently loaded.")
        if against_lit == "compare" and not session.has_compare:
            raise ValidationError("No compare ROM is loaded.")
        all_diffs = compute_diff_summary(session, against=against_lit)
        filtered = [
            d
            for d in all_diffs
            if _matches_diff_filters(session, d, category=category, kind=kind, search=search)
        ]
        out: dict[str, Any] = {
            "rom_id": session.definition.rom_id.xmlid,
            "revision": session.revision,
            **serialize_rom_resolution_meta(session.definition),
            "against": against_lit,
            "changed_tables": len(filtered),
            "total_changed_tables": len(all_diffs),
        }
        if against_lit == "compare":
            _attach_compare_diff_metadata(
                out,
                session,
                (category, kind, search),
                summary_only=summary_only,
            )
        if summary_only:
            out["summary_only"] = True
            out.update(_build_diff_summary_buckets(filtered))
        else:
            out["tables"] = [_serialize_diff_table_row(d) for d in filtered]
        byte_snapshot = (
            snapshot_rom_byte_diff(session, against=against_lit) if include_unmapped else None
        )
        return out, byte_snapshot

    out, byte_snapshot = bridge.invoke(_collect)
    if byte_snapshot is not None:
        byte_res = compute_rom_byte_diff_from_snapshot(
            byte_snapshot,
            options=ByteDiffOptions(
                against=against_lit,
                unmapped_only=True,
                include_checksums=include_checksums,
                max_runs=_UNMAPPED_PREVIEW_MAX_RUNS,
                max_bytes_per_run=_UNMAPPED_PREVIEW_MAX_BYTES,
            ),
        )
        out["unmapped_bytes"] = _serialize_unmapped_section(byte_res, include_runs=not summary_only)
    return out


def produce_diff_rom_bytes(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    """Produce raw or unmapped contiguous byte-diff runs against stock or compare ROM."""
    against = filters.get("against", "stock")
    if against not in {"stock", "compare"}:
        raise ValidationError("against must be 'stock' or 'compare'")
    against_lit: Literal["stock", "compare"] = "compare" if against == "compare" else "stock"
    unmapped_only = _require_optional_bool(
        filters.get("unmapped_only"), "unmapped_only", default=True
    )
    include_checksums = _require_optional_bool(
        filters.get("include_checksums"), "include_checksums", default=False
    )
    start_addr = _parse_optional_address(filters.get("start_address"), "start_address")
    end_addr = _parse_optional_address(filters.get("end_address"), "end_address")
    if start_addr is not None and end_addr is not None and start_addr > end_addr:
        raise ValidationError(
            f"start_address (0x{start_addr:X}) must be <= end_address (0x{end_addr:X})"
        )
    context_bytes = _require_optional_int(
        filters.get("context_bytes"),
        "context_bytes",
        default=0,
        minimum=0,
        maximum=_MAX_CONTEXT_BYTES,
    )
    max_runs = _require_optional_int(
        filters.get("max_runs"),
        "max_runs",
        default=DEFAULT_MAX_RUNS,
        minimum=1,
        maximum=_MAX_RUNS_LIMIT,
    )
    max_bytes_per_run = _require_optional_int(
        filters.get("max_bytes_per_run"),
        "max_bytes_per_run",
        default=DEFAULT_MAX_BYTES_PER_RUN,
        minimum=1,
        maximum=_MAX_BYTES_PER_RUN_LIMIT,
    )

    def _collect_snapshot() -> ByteDiffSnapshot:
        session = bridge.rom_session()
        if session is None:
            raise NotFoundError("No ROM image is currently loaded.")
        if against_lit == "compare" and not session.has_compare:
            raise ValidationError("No compare ROM is loaded.")
        try:
            return snapshot_rom_byte_diff(session, against=against_lit)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    snapshot = bridge.invoke(_collect_snapshot)
    try:
        res = compute_rom_byte_diff_from_snapshot(
            snapshot,
            options=ByteDiffOptions(
                against=against_lit,
                unmapped_only=unmapped_only,
                include_checksums=include_checksums,
                start_address=start_addr,
                end_address=end_addr,
                context_bytes=context_bytes,
                max_runs=max_runs,
                max_bytes_per_run=max_bytes_per_run,
            ),
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc

    out: dict[str, Any] = {
        "rom_id": snapshot.rom_id,
        "revision": snapshot.revision,
        "against": against_lit,
        "unmapped_only": unmapped_only,
        "include_checksums": include_checksums,
        "range": {"start": f"0x{res.scan_start:X}", "end": f"0x{res.scan_end:X}"},
        "working_size": res.working_size,
        "baseline_size": res.baseline_size,
        "size_mismatch": res.size_mismatch,
        "uncompared_tail_bytes": res.uncompared_tail_bytes,
        "cross_rom": res.cross_rom,
        "address_space_aligned": res.address_space_aligned,
        "total_changed_bytes": res.total_changed_bytes,
        "matched_changed_bytes": res.matched_changed_bytes,
        "mapped_changed_bytes": res.mapped_changed_bytes,
        "unmapped_changed_bytes": res.unmapped_changed_bytes,
        "checksum_changed_bytes": res.checksum_changed_bytes,
        "run_count": res.total_runs,
        "returned_runs": len(res.runs),
        "truncated_runs": res.truncated_runs,
        "runs": [
            _serialize_byte_diff_run(run, include_context=context_bytes > 0) for run in res.runs
        ],
    }
    if res.compare_rom_id is not None:
        out["compare_rom_id"] = res.compare_rom_id
    return out


def register_diff_rom_bytes_tool(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register the read-only ``diff_rom_bytes`` MCP tool."""
    page_props = read_page_schema_properties()
    registry.register(
        ToolSpec(
            name="diff_rom_bytes",
            description=(
                "Inspect contiguous raw or unmapped ROM byte differences against stock or "
                "compare ROMs outside loaded ROM definitions."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "against": {
                        "type": "string",
                        "enum": ["stock", "compare"],
                        "description": "Baseline ROM image to diff against (default: stock).",
                    },
                    "unmapped_only": {
                        "type": "boolean",
                        "description": (
                            "Return only byte runs outside active ROM definitions (default: true)."
                        ),
                    },
                    "include_checksums": {
                        "type": "boolean",
                        "description": (
                            "Include known checksum field offsets in diff runs (default: false)."
                        ),
                    },
                    "start_address": {
                        "type": ["integer", "string"],
                        "description": (
                            "Optional inclusive start ROM offset (integer or hex string '0x...')."
                        ),
                    },
                    "end_address": {
                        "type": ["integer", "string"],
                        "description": (
                            "Optional exclusive end ROM offset (integer or hex string '0x...')."
                        ),
                    },
                    "context_bytes": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": _MAX_CONTEXT_BYTES,
                        "description": (
                            "Optional unchanged leading/trailing context bytes per run "
                            "(default: 0)."
                        ),
                    },
                    "max_runs": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _MAX_RUNS_LIMIT,
                        "description": (
                            f"Maximum detailed runs returned (default: {DEFAULT_MAX_RUNS})."
                        ),
                    },
                    "max_bytes_per_run": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _MAX_BYTES_PER_RUN_LIMIT,
                        "description": (
                            "Maximum hex bytes serialized per run "
                            f"(default: {DEFAULT_MAX_BYTES_PER_RUN})."
                        ),
                    },
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=lambda args: _paginated_read(
                read_results,
                "diff_rom_bytes",
                args,
                lambda f: produce_diff_rom_bytes(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"diff_rom_bytes({a.get('against', 'stock')})",
        )
    )
