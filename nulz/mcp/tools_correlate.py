"""Replay-to-ROM table cell correlation MCP tool."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from nulz import units as dashboard_units
from nulz.mcp.errors import McpToolError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.read_result import (
    ReadResults,
    extract_read_page,
    read_page_schema_properties,
)
from nulz.rom.tracker import project_axis

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from nulz._events_timeseries import SeriesWindow
    from nulz.channels import ChannelCatalog
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef
    from nulz.rom.scaling import ScalingDef


_PREDICATE_OPS: dict[str, Callable[[float, float], bool]] = {
    ">": lambda v, t: v > t,
    ">=": lambda v, t: v >= t,
    "<": lambda v, t: v < t,
    "<=": lambda v, t: v <= t,
    "==": lambda v, t: abs(v - t) <= 1e-9,
    "!=": lambda v, t: abs(v - t) > 1e-9,
}


def _match_predicate(value: float | None, op: str, threshold: float) -> bool:
    if value is None or not math.isfinite(value):
        return False
    matcher = _PREDICATE_OPS.get(op)
    if matcher is None:
        raise ValidationError(f"Unsupported where operator: {op!r}")
    return matcher(value, threshold)


def _require_finite_float(raw: object, name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValidationError(f"{name} must be a finite number.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} must be a finite number.") from exc
    if not math.isfinite(val):
        raise ValidationError(f"{name} must be a finite number.")
    return val


def _parse_where(raw: object) -> list[tuple[str, str, float]]:
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    parsed: list[tuple[str, str, float]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValidationError("where entries must be objects with {channel, op, value}.")
        ch = str(item.get("channel", "")).strip()
        op = str(item.get("op", "")).strip()
        if not ch or op not in _PREDICATE_OPS or "value" not in item:
            raise ValidationError(
                "Each where predicate requires channel, op in [>,>=,<,<=,==,!=], and numeric value."
            )
        parsed.append((ch, op, _require_finite_float(item["value"], "where.value")))
    return parsed


@dataclass(frozen=True)
class _CorrelateRequest:
    table_id: str
    target_channels: list[str]
    where_preds: list[tuple[str, str, float]]
    event_kind: str | None
    event_window_s: float
    use_loop: bool
    t_start: float | None
    t_end: float | None
    x_channel: str | None
    y_channel: str | None


@dataclass(frozen=True)
class _CorrelateContext:
    tbl: TableDef
    revision: int
    x_ch: str
    y_ch: str | None
    x_scale: float
    y_scale: float
    x_src_unit: str
    x_target_unit: str
    y_src_unit: str
    y_target_unit: str
    x_bp: tuple[float, ...]
    y_bp: tuple[float, ...]
    rom_matrix: tuple[tuple[float, ...], ...]
    window: SeriesWindow
    source_kind: str
    lo: float
    hi: float
    event_intervals: list[tuple[float, float]]
    target_series_keys: dict[str, str]
    resolved_where_preds: list[tuple[str, str, float]]


def _parse_correlate_request(filters: dict[str, Any]) -> _CorrelateRequest:
    table_id = str(filters.get("table_id", "")).strip()
    if not table_id:
        raise ValidationError("table_id is required.")
    raw_targets = filters.get("target_channels")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ValidationError("target_channels must be a non-empty list of channel keys.")
    target_channels = [str(ch).strip() for ch in raw_targets if str(ch).strip()]
    if not target_channels:
        raise ValidationError("target_channels must contain at least one channel key.")
    raw_x = filters.get("x_channel")
    raw_y = filters.get("y_channel")
    return _CorrelateRequest(
        table_id=table_id,
        target_channels=target_channels,
        where_preds=_parse_where(filters.get("where")),
        event_kind=str(filters.get("event_kind", "")).strip() or None,
        event_window_s=max(
            0.05, _require_finite_float(filters.get("event_window_s", 1.5), "event_window_s")
        ),
        use_loop=bool(filters.get("use_loop", False)),
        t_start=(
            _require_finite_float(filters["t_start"], "t_start")
            if filters.get("t_start") is not None
            else None
        ),
        t_end=(
            _require_finite_float(filters["t_end"], "t_end")
            if filters.get("t_end") is not None
            else None
        ),
        x_channel=str(raw_x).strip() if raw_x is not None and str(raw_x).strip() else None,
        y_channel=str(raw_y).strip() if raw_y is not None and str(raw_y).strip() else None,
    )


def _read_axis_breakpoints(
    session: RomSession,
    table_id: str,
    axis: Literal["x", "y"],
    scaling: ScalingDef | None,
) -> tuple[float, ...]:
    raw = (
        session.read_axis_values(table_id, axis, source="current", scaling=scaling)
        if scaling is not None
        else session.read_axis_values_cached(table_id, axis, source="current")
    )
    label = axis.upper()
    try:
        bps = tuple(float(v) for v in raw)
    except (TypeError, ValueError) as error:
        raise McpToolError(f"{label} axis breakpoints are non-numeric.") from error
    if not bps or not all(math.isfinite(v) for v in bps):
        raise McpToolError(f"{label} axis breakpoints contain non-finite values.")
    return bps


def _resolve_axis_bindings(
    bridge: WorkbenchBridge,
    tbl: TableDef,
    req: _CorrelateRequest,
) -> tuple[str, str | None, float, float]:
    tracker = bridge.rom_tracker()
    binding = tracker.binding_for(req.table_id) if tracker is not None else None
    x_ch = (
        req.x_channel
        if req.x_channel is not None
        else (
            (binding.x_channel if binding is not None else None)
            or ((tbl.x_axis.channel_key or tbl.x_axis.logparam) if tbl.x_axis is not None else None)
        )
    )
    y_ch = (
        req.y_channel
        if req.y_channel is not None
        else (
            (binding.y_channel if binding is not None else None)
            or (
                (tbl.y_axis.channel_key or tbl.y_axis.logparam)
                if tbl.is_3d and tbl.y_axis is not None
                else None
            )
        )
    )
    x_scale = (
        float(binding.x_scale)
        if (req.x_channel is None and binding is not None and binding.x_channel == x_ch)
        else 1.0
    )
    y_scale = (
        float(binding.y_scale)
        if (req.y_channel is None and binding is not None and binding.y_channel == y_ch)
        else 1.0
    )
    if x_ch is None or not x_ch:
        raise McpToolError(f"Table {tbl.name!r} has no X-axis channel binding; pass x_channel.")
    if tbl.is_3d and (y_ch is None or not y_ch):
        raise McpToolError(f"3D table {tbl.name!r} has no Y-axis channel binding; pass y_channel.")
    return str(x_ch), (str(y_ch) if y_ch is not None else None), x_scale, y_scale


def _resolve_time_bounds(
    ctrl: DashboardController, req: _CorrelateRequest
) -> tuple[float, float, str]:
    player = ctrl.player
    if player is not None:
        if req.use_loop and (player.loop_in is not None or player.loop_out is not None):
            lo = 0.0 if player.loop_in is None else float(player.loop_in)
            hi = (
                float(player.timeline.duration)
                if player.loop_out is None
                else float(player.loop_out)
            )
            if lo > hi:
                lo, hi = hi, lo
        else:
            lo = 0.0 if req.t_start is None else float(req.t_start)
            hi = float(player.timeline.duration) if req.t_end is None else float(req.t_end)
        return lo, hi, "replay"
    latest = ctrl.history.latest_time
    hi_default = 0.0 if latest is None else float(latest)
    hi = hi_default if req.t_end is None else float(req.t_end)
    lo = 0.0 if req.t_start is None else float(req.t_start)
    return lo, hi, "live_history"


def _mapped_logparam(cat: ChannelCatalog | None, ch_name: str) -> str | None:
    if cat is not None and ch_name and cat.get(ch_name) is None:
        mapped = cat.resolve_logparam(ch_name)
        if isinstance(mapped, str) and mapped != ch_name:
            return str(mapped)
    return None


def _channel_series_candidates(cat: ChannelCatalog | None, ch_name: str) -> tuple[str, ...]:
    """Return ordered series-key candidates, sharing ``RomLiveTracker`` fallback aliases."""
    from nulz.rom.tracker import RomLiveTracker  # noqa: PLC0415

    ordered: list[str] = []
    for base in RomLiveTracker.channel_fallback_candidates(ch_name):
        if base not in ordered:
            ordered.append(base)
        mapped = _mapped_logparam(cat, base)
        if mapped is not None and mapped and mapped not in ordered:
            ordered.append(mapped)
    return tuple(ordered) if ordered else ((ch_name,) if ch_name else ())


def _has_finite(vals: Iterable[float | None]) -> bool:
    return any(v is not None and math.isfinite(v) for v in vals)


def _pick_series_key(
    window: SeriesWindow,
    candidates: tuple[str, ...],
    fallback: str,
    primary_mapped: str | None = None,
) -> str:
    for key in candidates:
        if _has_finite(window.series.get(key, ())):
            return key
    return primary_mapped if (primary_mapped is not None and primary_mapped) else fallback


def _resolve_unit(cat: ChannelCatalog | None, primary: str | None, alt: str | None) -> str:
    if cat is None:
        return ""
    if primary is not None and primary:
        unit = cat.base_unit_for(primary)
        if unit:
            return unit
    if alt is not None and alt:
        return cat.base_unit_for(alt)
    return ""


def _gather_correlate_context(bridge: WorkbenchBridge, req: _CorrelateRequest) -> _CorrelateContext:
    ctrl = bridge.controller()
    session = bridge.rom_session()
    if session is None:
        raise McpToolError("No ROM image is currently loaded.")
    try:
        tbl = session.table(req.table_id)
    except KeyError as error:
        raise McpToolError(f"Unknown ROM table_id: {req.table_id!r}") from error
    if not (tbl.is_3d or tbl.is_2d):
        raise ValidationError(f"Table {tbl.name!r} ({tbl.type}) is not a 2D or 3D map.")

    x_orig, y_orig, x_scale, y_scale = _resolve_axis_bindings(bridge, tbl, req)
    x_axis_scaling = tbl.x_axis.scaling if tbl.x_axis is not None else None
    y_axis_scaling = tbl.y_axis.scaling if (tbl.is_3d and tbl.y_axis is not None) else None
    x_bp = _read_axis_breakpoints(session, req.table_id, "x", x_axis_scaling)
    y_bp = _read_axis_breakpoints(session, req.table_id, "y", y_axis_scaling) if tbl.is_3d else ()
    rom_matrix = session.read_table_matrix_cached(req.table_id, source="current")
    lo, hi, source_kind = _resolve_time_bounds(ctrl, req)

    cat = getattr(ctrl, "catalog", None)
    x_candidates = _channel_series_candidates(cat, x_orig)
    y_candidates = _channel_series_candidates(cat, y_orig) if y_orig is not None else ()
    target_candidates = {ch: _channel_series_candidates(cat, ch) for ch in req.target_channels}
    where_candidates = [
        (p_ch, _channel_series_candidates(cat, p_ch), p_op, p_thr)
        for p_ch, p_op, p_thr in req.where_preds
    ]

    needed_candidates: list[str] = [*x_candidates, *y_candidates]
    for cands in target_candidates.values():
        needed_candidates.extend(cands)
    for _p_ch, cands, _op, _thr in where_candidates:
        needed_candidates.extend(cands)
    needed_keys = list(dict.fromkeys(needed_candidates))
    window = ctrl.series_window(
        needed_keys,
        t_start=lo,
        t_end=hi,
        max_points=None,
        convert_units=False,
    )

    x_ch = _pick_series_key(window, x_candidates, x_orig, _mapped_logparam(cat, x_orig))
    y_ch = (
        _pick_series_key(window, y_candidates, y_orig, _mapped_logparam(cat, y_orig))
        if y_orig is not None
        else None
    )
    target_series_keys = {
        ch: _pick_series_key(window, cands, ch, _mapped_logparam(cat, ch))
        for ch, cands in target_candidates.items()
    }
    resolved_where_preds = [
        (_pick_series_key(window, cands, p_ch, _mapped_logparam(cat, p_ch)), p_op, p_thr)
        for p_ch, cands, p_op, p_thr in where_candidates
    ]

    event_intervals: list[tuple[float, float]] = []
    if req.event_kind is not None:
        needle = req.event_kind.lower()
        event_intervals.extend(
            (ev.time - req.event_window_s, ev.time + req.event_window_s)
            for ev in ctrl.events()
            if ev.kind.lower() == needle
        )

    return _CorrelateContext(
        tbl=tbl,
        revision=session.revision,
        x_ch=x_ch,
        y_ch=y_ch,
        x_scale=x_scale,
        y_scale=y_scale,
        x_src_unit=_resolve_unit(cat, x_ch, _mapped_logparam(cat, x_ch)),
        x_target_unit=(
            (x_axis_scaling.units or "") if (x_axis_scaling is not None and x_scale == 1.0) else ""
        ),
        y_src_unit=_resolve_unit(
            cat,
            y_ch,
            _mapped_logparam(cat, y_ch) if (y_ch is not None and y_ch) else None,
        ),
        y_target_unit=(
            (y_axis_scaling.units or "") if (y_axis_scaling is not None and y_scale == 1.0) else ""
        ),
        x_bp=x_bp,
        y_bp=y_bp,
        rom_matrix=rom_matrix,
        window=window,
        source_kind=source_kind,
        lo=lo,
        hi=hi,
        event_intervals=event_intervals,
        target_series_keys=target_series_keys,
        resolved_where_preds=resolved_where_preds,
    )


def _safe_mean(total: float, cnt: int) -> float | None:
    if cnt <= 0:
        return None
    val = total / cnt
    return round(val, 4) if math.isfinite(val) else None


def _project_sample_cell(ctx: _CorrelateContext, x_val: float, y_val: float) -> tuple[int, int]:
    x_proj = float(x_val)
    if ctx.x_src_unit and ctx.x_target_unit:
        x_proj = dashboard_units.convert_value(x_proj, ctx.x_src_unit, ctx.x_target_unit)
    _fx, c_idx = project_axis(x_proj * ctx.x_scale, ctx.x_bp)
    c_idx = max(0, min(ctx.tbl.cols - 1, int(c_idx)))
    if not ctx.tbl.is_3d:
        return 0, c_idx
    y_proj = float(y_val)
    if ctx.y_src_unit and ctx.y_target_unit:
        y_proj = dashboard_units.convert_value(y_proj, ctx.y_src_unit, ctx.y_target_unit)
    _fy, r_idx = project_axis(y_proj * ctx.y_scale, ctx.y_bp)
    return max(0, min(ctx.tbl.rows - 1, int(r_idx))), c_idx


def _matches_all_predicates(ctx: _CorrelateContext, idx: int) -> bool:
    for p_ch, p_op, p_thr in ctx.resolved_where_preds:
        p_series = ctx.window.series.get(p_ch, ())
        p_val = p_series[idx] if idx < len(p_series) else None
        if not _match_predicate(p_val, p_op, p_thr):
            return False
    return True


@dataclass
class _CellAccumulators:
    hits: list[list[int]]
    ch_sum: dict[str, list[list[float]]]
    ch_cnt: dict[str, list[list[int]]]
    ch_min: dict[str, list[list[float | None]]]
    ch_max: dict[str, list[list[float | None]]]


def _record_target_channels(
    acc: _CellAccumulators,
    ctx: _CorrelateContext,
    target_channels: list[str],
    sample_idx: int,
    cell: tuple[int, int],
) -> None:
    r_idx, c_idx = cell
    for ch in target_channels:
        t_series = ctx.window.series.get(ctx.target_series_keys.get(ch, ch), ())
        val = t_series[sample_idx] if sample_idx < len(t_series) else None
        if val is None or not math.isfinite(val):
            continue
        fval = float(val)
        acc.ch_sum[ch][r_idx][c_idx] += fval
        acc.ch_cnt[ch][r_idx][c_idx] += 1
        cur_min = acc.ch_min[ch][r_idx][c_idx]
        cur_max = acc.ch_max[ch][r_idx][c_idx]
        if cur_min is None or fval < cur_min:
            acc.ch_min[ch][r_idx][c_idx] = fval
        if cur_max is None or fval > cur_max:
            acc.ch_max[ch][r_idx][c_idx] = fval


def _aggregate_samples(
    ctx: _CorrelateContext,
    req: _CorrelateRequest,
) -> tuple[_CellAccumulators, int, int]:
    rows, cols = ctx.tbl.rows, ctx.tbl.cols
    acc = _CellAccumulators(
        hits=[[0 for _ in range(cols)] for _ in range(rows)],
        ch_sum={
            ch: [[0.0 for _ in range(cols)] for _ in range(rows)] for ch in req.target_channels
        },
        ch_cnt={ch: [[0 for _ in range(cols)] for _ in range(rows)] for ch in req.target_channels},
        ch_min={
            ch: [[None for _ in range(cols)] for _ in range(rows)] for ch in req.target_channels
        },
        ch_max={
            ch: [[None for _ in range(cols)] for _ in range(rows)] for ch in req.target_channels
        },
    )

    times = ctx.window.times
    x_series = ctx.window.series.get(ctx.x_ch, ())
    y_series = ctx.window.series.get(ctx.y_ch, ()) if ctx.y_ch is not None else ()
    matched_samples = 0

    for idx, t_val in enumerate(times):
        if req.event_kind is not None and not any(a <= t_val <= b for a, b in ctx.event_intervals):
            continue
        x_val = x_series[idx] if idx < len(x_series) else None
        if x_val is None or not math.isfinite(x_val):
            continue
        if ctx.tbl.is_3d:
            y_val = y_series[idx] if idx < len(y_series) else None
            if y_val is None or not math.isfinite(y_val):
                continue
        else:
            y_val = 0.0
        if not _matches_all_predicates(ctx, idx):
            continue

        r_idx, c_idx = _project_sample_cell(ctx, float(x_val), float(y_val))
        acc.hits[r_idx][c_idx] += 1
        matched_samples += 1
        _record_target_channels(acc, ctx, req.target_channels, idx, (r_idx, c_idx))

    return acc, len(times), matched_samples


def _compute_correlation(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    req = _parse_correlate_request(filters)
    ctx = bridge.invoke(lambda: _gather_correlate_context(bridge, req))
    acc, total_samples, matched_samples = _aggregate_samples(ctx, req)
    hits = acc.hits
    ch_sum = acc.ch_sum
    ch_cnt = acc.ch_cnt
    ch_min = acc.ch_min
    ch_max = acc.ch_max
    rows, cols = ctx.tbl.rows, ctx.tbl.cols
    channel_matrices: dict[str, Any] = {
        ch: {
            "mean": [
                [_safe_mean(ch_sum[ch][r][c], ch_cnt[ch][r][c]) for c in range(cols)]
                for r in range(rows)
            ],
            "min": ch_min[ch],
            "max": ch_max[ch],
        }
        for ch in req.target_channels
    }

    hot_cells: list[dict[str, Any]] = []
    for r in range(rows):
        for c in range(cols):
            if hits[r][c] <= 0:
                continue
            entry: dict[str, Any] = {
                "row": r,
                "col": c,
                "x": ctx.x_bp[c] if c < len(ctx.x_bp) else None,
                "y": ctx.y_bp[r] if (ctx.tbl.is_3d and r < len(ctx.y_bp)) else None,
                "hits": hits[r][c],
                "rom_value": (
                    ctx.rom_matrix[r][c] if math.isfinite(ctx.rom_matrix[r][c]) else None
                ),
            }
            for ch in req.target_channels:
                cnt = ch_cnt[ch][r][c]
                entry[ch] = {
                    "mean": _safe_mean(ch_sum[ch][r][c], cnt),
                    "min": ch_min[ch][r][c],
                    "max": ch_max[ch][r][c],
                }
            hot_cells.append(entry)
    hot_cells.sort(key=lambda item: item["hits"], reverse=True)

    return {
        "table_id": req.table_id,
        "table_name": ctx.tbl.name,
        "table_type": ctx.tbl.type,
        "rom_revision": ctx.revision,
        "source": ctx.source_kind,
        "window": {"t_start": round(ctx.lo, 6), "t_end": round(ctx.hi, 6)},
        "axes": {
            "x_channel": ctx.x_ch,
            "y_channel": ctx.y_ch,
            "x_breakpoints": list(ctx.x_bp),
            "y_breakpoints": list(ctx.y_bp),
        },
        "samples_total": total_samples,
        "samples_matched": matched_samples,
        "hit_cells_count": len(hot_cells),
        "hits": hits,
        "rom_values": [[v if math.isfinite(v) else None for v in row] for row in ctx.rom_matrix],
        "channels": channel_matrices,
        "hot_cells": hot_cells[:64],
    }


def register_correlate_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register replay-to-ROM cell correlation MCP tools."""
    page_props = read_page_schema_properties()

    def _correlate_replay_with_rom_table(args: dict[str, Any]) -> object:
        page, filters = extract_read_page(args)
        return read_results.read(
            lambda: _compute_correlation(bridge, filters),
            page,
            tool="correlate_replay_with_rom_table",
            args=filters,
        )

    registry.register(
        ToolSpec(
            name="correlate_replay_with_rom_table",
            description=(
                "Project replay or live-history telemetry samples onto a 2D/3D ROM table's "
                "X/Y breakpoints to compute per-cell hit counts and target-channel mean/min/max "
                "matrices alongside current ROM cell values."
            ),
            input_schema={
                "type": "object",
                "required": ["table_id", "target_channels"],
                "properties": {
                    "table_id": {"type": "string"},
                    "target_channels": {"type": "array", "items": {"type": "string"}},
                    "t_start": {"type": "number"},
                    "t_end": {"type": "number"},
                    "use_loop": {"type": "boolean"},
                    "event_kind": {"type": "string"},
                    "event_window_s": {"type": "number"},
                    "x_channel": {"type": "string"},
                    "y_channel": {"type": "string"},
                    "where": {
                        "type": ["object", "array"],
                        "description": "Filter predicate(s): {channel, op, value}.",
                    },
                    **page_props,
                },
            },
            handler=_correlate_replay_with_rom_table,
            read_only=True,
        )
    )
