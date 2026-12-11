"""Replay-to-ROM table cell correlation MCP tool."""

from __future__ import annotations

import math
from typing import Any

from tools.can_dashboard.mcp.bridge import WorkbenchBridge
from tools.can_dashboard import units as dashboard_units
from tools.can_dashboard.mcp.errors import McpToolError, ValidationError
from tools.can_dashboard.mcp.protocol import ToolRegistry, ToolSpec
from tools.can_dashboard.mcp.read_result import (
    ReadResults,
    extract_read_page,
    read_page_schema_properties,
)
from tools.can_dashboard.rom.tracker import project_axis


def _match_predicate(value: float | None, op: str, threshold: float) -> bool:
    if value is None or not math.isfinite(value):
        return False
    if op == ">":
        return value > threshold
    if op == ">=":
        return value >= threshold
    if op == "<":
        return value < threshold
    if op == "<=":
        return value <= threshold
    if op == "==":
        return abs(value - threshold) <= 1e-9
    if op == "!=":
        return abs(value - threshold) > 1e-9
    raise ValidationError(f"Unsupported where operator: {op!r}")


def _require_finite_float(raw: Any, name: str) -> float:
    if isinstance(raw, bool):
        raise ValidationError(f"{name} must be a finite number, not bool.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} must be a finite number.") from exc
    if not math.isfinite(val):
        raise ValidationError(f"{name} must be a finite number.")
    return val


def _parse_where(raw: Any) -> list[tuple[str, str, float]]:
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    parsed: list[tuple[str, str, float]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValidationError("where entries must be objects with {channel, op, value}.")
        ch = str(item.get("channel", "")).strip()
        op = str(item.get("op", "")).strip()
        if not ch or op not in {">", ">=", "<", "<=", "==", "!="} or "value" not in item:
            raise ValidationError(
                "Each where predicate requires channel, op in [>,>=,<,<=,==,!=], and numeric value."
            )
        parsed.append((ch, op, _require_finite_float(item["value"], "where.value")))
    return parsed


def register_correlate_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register replay-to-ROM cell correlation MCP tools."""

    page_props = read_page_schema_properties()

    def _correlate_replay_with_rom_table(args: dict[str, Any]) -> Any:
        page, filters = extract_read_page(args)

        def _compute() -> dict[str, Any]:
            table_id = str(filters.get("table_id", "")).strip()
            if not table_id:
                raise ValidationError("table_id is required.")
            raw_targets = filters.get("target_channels")
            if not isinstance(raw_targets, list) or not raw_targets:
                raise ValidationError("target_channels must be a non-empty list of channel keys.")
            target_channels = [str(ch).strip() for ch in raw_targets if str(ch).strip()]
            if not target_channels:
                raise ValidationError("target_channels must contain at least one channel key.")
            where_preds = _parse_where(filters.get("where"))
            event_kind = str(filters.get("event_kind", "")).strip() or None
            event_window_s = max(
                0.05, _require_finite_float(filters.get("event_window_s", 1.5), "event_window_s")
            )
            use_loop = bool(filters.get("use_loop", False))
            t_start = (
                _require_finite_float(filters["t_start"], "t_start")
                if filters.get("t_start") is not None
                else None
            )
            t_end = (
                _require_finite_float(filters["t_end"], "t_end")
                if filters.get("t_end") is not None
                else None
            )

            def _gather():
                ctrl = bridge.controller()
                session = bridge.rom_session()
                if session is None:
                    raise McpToolError("No ROM image is currently loaded.")
                try:
                    tbl = session.table(table_id)
                except KeyError as error:
                    raise McpToolError(f"Unknown ROM table_id: {table_id!r}") from error
                if not (tbl.is_3d or tbl.is_2d):
                    raise ValidationError(
                        f"Table {tbl.name!r} ({tbl.type}) is not a 2D or 3D map."
                    )

                tracker = bridge.rom_tracker()
                binding = tracker.binding_for(table_id) if tracker is not None else None
                explicit_x = bool(filters.get("x_channel"))
                explicit_y = bool(filters.get("y_channel"))
                x_ch = (
                    str(filters["x_channel"]).strip()
                    if explicit_x
                    else (
                        (binding.x_channel if binding is not None else None)
                        or (
                            (tbl.x_axis.channel_key or tbl.x_axis.logparam)
                            if tbl.x_axis is not None
                            else None
                        )
                    )
                )
                y_ch = (
                    str(filters["y_channel"]).strip()
                    if explicit_y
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
                    if (not explicit_x and binding is not None and binding.x_channel == x_ch)
                    else 1.0
                )
                y_scale = (
                    float(binding.y_scale)
                    if (not explicit_y and binding is not None and binding.y_channel == y_ch)
                    else 1.0
                )
                if not x_ch:
                    raise McpToolError(
                        f"Table {tbl.name!r} has no X-axis channel binding; pass x_channel."
                    )
                if tbl.is_3d and not y_ch:
                    raise McpToolError(
                        f"3D table {tbl.name!r} has no Y-axis channel binding; pass y_channel."
                    )

                x_axis_scaling = tbl.x_axis.scaling if tbl.x_axis is not None else None
                y_axis_scaling = (
                    tbl.y_axis.scaling if (tbl.is_3d and tbl.y_axis is not None) else None
                )
                x_bp_raw = (
                    session.read_axis_values(
                        table_id, "x", source="current", scaling=x_axis_scaling
                    )
                    if x_axis_scaling is not None
                    else session.read_axis_values_cached(table_id, "x", source="current")
                )
                try:
                    x_bp = tuple(float(v) for v in x_bp_raw)
                except (TypeError, ValueError) as error:
                    raise McpToolError("X axis breakpoints are non-numeric.") from error
                if not x_bp or not all(math.isfinite(v) for v in x_bp):
                    raise McpToolError("X axis breakpoints contain non-finite values.")
                y_bp: tuple[float, ...] = ()
                if tbl.is_3d:
                    y_bp_raw = (
                        session.read_axis_values(
                            table_id, "y", source="current", scaling=y_axis_scaling
                        )
                        if y_axis_scaling is not None
                        else session.read_axis_values_cached(table_id, "y", source="current")
                    )
                    try:
                        y_bp = tuple(float(v) for v in y_bp_raw)
                    except (TypeError, ValueError) as error:
                        raise McpToolError("Y axis breakpoints are non-numeric.") from error
                    if not y_bp or not all(math.isfinite(v) for v in y_bp):
                        raise McpToolError("Y axis breakpoints contain non-finite values.")

                rom_matrix = session.read_table_matrix_cached(table_id, source="current")

                player = ctrl.player
                if player is not None:
                    if use_loop and (player.loop_in is not None or player.loop_out is not None):
                        lo = 0.0 if player.loop_in is None else float(player.loop_in)
                        hi = (
                            float(player.timeline.duration)
                            if player.loop_out is None
                            else float(player.loop_out)
                        )
                        if lo > hi:
                            lo, hi = hi, lo
                    else:
                        lo = 0.0 if t_start is None else float(t_start)
                        hi = float(player.timeline.duration) if t_end is None else float(t_end)
                    source_kind = "replay"
                else:
                    latest = ctrl.history.latest_time
                    hi_default = 0.0 if latest is None else float(latest)
                    hi = hi_default if t_end is None else float(t_end)
                    lo = 0.0 if t_start is None else float(t_start)
                    source_kind = "live_history"

                cat = getattr(ctrl, "catalog", None)

                def _mapped_logparam(ch_name: str) -> str | None:
                    if cat is not None and ch_name and cat.get(ch_name) is None:
                        mapped = cat.resolve_logparam(ch_name)
                        if mapped is not None and mapped != ch_name:
                            return mapped
                    return None

                x_orig = x_ch
                y_orig = y_ch
                x_mapped = _mapped_logparam(x_orig) if x_orig else None
                y_mapped = _mapped_logparam(y_orig) if y_orig else None
                target_mapped = {ch: _mapped_logparam(ch) for ch in target_channels}
                where_mapped = [
                    (p_ch, _mapped_logparam(p_ch), p_op, p_thr)
                    for p_ch, p_op, p_thr in where_preds
                ]

                needed_candidates: list[str] = []
                for cand in (x_orig, x_mapped, y_orig, y_mapped):
                    if cand:
                        needed_candidates.append(cand)
                for ch, mapped in target_mapped.items():
                    needed_candidates.append(ch)
                    if mapped:
                        needed_candidates.append(mapped)
                for p_ch, mapped, _op, _thr in where_mapped:
                    needed_candidates.append(p_ch)
                    if mapped:
                        needed_candidates.append(mapped)
                needed_keys = list(dict.fromkeys(needed_candidates))
                window = ctrl.series_window(
                    needed_keys,
                    t_start=lo,
                    t_end=hi,
                    max_points=None,
                    convert_units=False,
                )

                def _has_finite(vals: Any) -> bool:
                    return any(v is not None and math.isfinite(v) for v in vals)

                def _pick_key(orig: str, mapped: str | None) -> str:
                    if not mapped or mapped == orig:
                        return orig
                    if _has_finite(window.series.get(orig, ())):
                        return orig
                    if _has_finite(window.series.get(mapped, ())):
                        return mapped
                    return mapped

                x_ch = _pick_key(x_orig, x_mapped) if x_orig else x_orig
                y_ch = _pick_key(y_orig, y_mapped) if y_orig else y_orig
                target_series_keys = {
                    ch: _pick_key(ch, mapped) for ch, mapped in target_mapped.items()
                }
                resolved_where_preds = [
                    (_pick_key(p_ch, mapped), p_op, p_thr)
                    for p_ch, mapped, p_op, p_thr in where_mapped
                ]

                def _unit_for(primary: str | None, alt: str | None) -> str:
                    if cat is None:
                        return ""
                    if primary:
                        u = cat.base_unit_for(primary)
                        if u:
                            return u
                    if alt:
                        return cat.base_unit_for(alt)
                    return ""

                x_src_unit = _unit_for(x_ch, x_mapped)
                y_src_unit = _unit_for(y_ch, y_mapped)
                x_target_unit = (
                    (x_axis_scaling.units or "")
                    if (x_axis_scaling is not None and x_scale == 1.0)
                    else ""
                )
                y_target_unit = (
                    (y_axis_scaling.units or "")
                    if (y_axis_scaling is not None and y_scale == 1.0)
                    else ""
                )
                event_intervals: list[tuple[float, float]] = []
                if event_kind is not None:
                    needle = event_kind.lower()
                    for ev in ctrl.events():
                        if ev.kind.lower() == needle:
                            event_intervals.append(
                                (ev.time - event_window_s, ev.time + event_window_s)
                            )
                return (
                    tbl,
                    session.revision,
                    x_ch,
                    y_ch,
                    x_scale,
                    y_scale,
                    x_src_unit,
                    x_target_unit,
                    y_src_unit,
                    y_target_unit,
                    x_bp,
                    y_bp,
                    rom_matrix,
                    window,
                    source_kind,
                    lo,
                    hi,
                    event_intervals,
                    target_series_keys,
                    resolved_where_preds,
                )

            (
                tbl,
                revision,
                x_ch,
                y_ch,
                x_scale,
                y_scale,
                x_src_unit,
                x_target_unit,
                y_src_unit,
                y_target_unit,
                x_bp,
                y_bp,
                rom_matrix,
                window,
                source_kind,
                lo,
                hi,
                event_intervals,
                target_series_keys,
                resolved_where_preds,
            ) = bridge.invoke(_gather)

            rows, cols = tbl.rows, tbl.cols
            hits = [[0 for _ in range(cols)] for _ in range(rows)]
            ch_sum: dict[str, list[list[float]]] = {
                ch: [[0.0 for _ in range(cols)] for _ in range(rows)]
                for ch in target_channels
            }
            ch_cnt: dict[str, list[list[int]]] = {
                ch: [[0 for _ in range(cols)] for _ in range(rows)]
                for ch in target_channels
            }
            ch_min: dict[str, list[list[float | None]]] = {
                ch: [[None for _ in range(cols)] for _ in range(rows)]
                for ch in target_channels
            }
            ch_max: dict[str, list[list[float | None]]] = {
                ch: [[None for _ in range(cols)] for _ in range(rows)]
                for ch in target_channels
            }

            times = window.times
            x_series = window.series.get(x_ch, ())
            y_series = window.series.get(y_ch, ()) if y_ch else ()
            matched_samples = 0
            total_samples = len(times)

            for idx, t_val in enumerate(times):
                if event_kind is not None:
                    if not any(a <= t_val <= b for a, b in event_intervals):
                        continue
                x_val = x_series[idx] if idx < len(x_series) else None
                if x_val is None or not math.isfinite(x_val):
                    continue
                if tbl.is_3d:
                    y_val = y_series[idx] if idx < len(y_series) else None
                    if y_val is None or not math.isfinite(y_val):
                        continue
                else:
                    y_val = 0.0

                pred_ok = True
                for p_ch, p_op, p_thr in resolved_where_preds:
                    p_series = window.series.get(p_ch, ())
                    p_val = p_series[idx] if idx < len(p_series) else None
                    if not _match_predicate(p_val, p_op, p_thr):
                        pred_ok = False
                        break
                if not pred_ok:
                    continue

                x_proj = float(x_val)
                if x_src_unit and x_target_unit:
                    x_proj = dashboard_units.convert_value(x_proj, x_src_unit, x_target_unit)
                _fx, c_idx = project_axis(x_proj * x_scale, x_bp)
                c_idx = max(0, min(cols - 1, c_idx))
                if tbl.is_3d:
                    y_proj = float(y_val)
                    if y_src_unit and y_target_unit:
                        y_proj = dashboard_units.convert_value(y_proj, y_src_unit, y_target_unit)
                    _fy, r_idx = project_axis(y_proj * y_scale, y_bp)
                    r_idx = max(0, min(rows - 1, r_idx))
                else:
                    r_idx = 0

                hits[r_idx][c_idx] += 1
                matched_samples += 1

                for ch in target_channels:
                    t_series = window.series.get(target_series_keys.get(ch, ch), ())
                    val = t_series[idx] if idx < len(t_series) else None
                    if val is None or not math.isfinite(val):
                        continue
                    fval = float(val)
                    ch_sum[ch][r_idx][c_idx] += fval
                    ch_cnt[ch][r_idx][c_idx] += 1
                    cur_min = ch_min[ch][r_idx][c_idx]
                    cur_max = ch_max[ch][r_idx][c_idx]
                    if cur_min is None or fval < cur_min:
                        ch_min[ch][r_idx][c_idx] = fval
                    if cur_max is None or fval > cur_max:
                        ch_max[ch][r_idx][c_idx] = fval

            def _safe_mean(total: float, cnt: int) -> float | None:
                if cnt <= 0:
                    return None
                val = total / cnt
                return round(val, 4) if math.isfinite(val) else None

            channel_matrices: dict[str, Any] = {}
            for ch in target_channels:
                mean_mat: list[list[float | None]] = []
                for r in range(rows):
                    row_mean: list[float | None] = []
                    for c in range(cols):
                        cnt = ch_cnt[ch][r][c]
                        row_mean.append(_safe_mean(ch_sum[ch][r][c], cnt))
                    mean_mat.append(row_mean)
                channel_matrices[ch] = {
                    "mean": mean_mat,
                    "min": ch_min[ch],
                    "max": ch_max[ch],
                }

            hot_cells: list[dict[str, Any]] = []
            for r in range(rows):
                for c in range(cols):
                    if hits[r][c] <= 0:
                        continue
                    entry: dict[str, Any] = {
                        "row": r,
                        "col": c,
                        "x": x_bp[c] if c < len(x_bp) else None,
                        "y": (y_bp[r] if (tbl.is_3d and r < len(y_bp)) else None),
                        "hits": hits[r][c],
                        "rom_value": (
                            rom_matrix[r][c]
                            if math.isfinite(rom_matrix[r][c])
                            else None
                        ),
                    }
                    for ch in target_channels:
                        cnt = ch_cnt[ch][r][c]
                        entry[ch] = {
                            "mean": _safe_mean(ch_sum[ch][r][c], cnt),
                            "min": ch_min[ch][r][c],
                            "max": ch_max[ch][r][c],
                        }
                    hot_cells.append(entry)
            hot_cells.sort(key=lambda item: item["hits"], reverse=True)

            return {
                "table_id": table_id,
                "table_name": tbl.name,
                "table_type": tbl.type,
                "rom_revision": revision,
                "source": source_kind,
                "window": {"t_start": round(lo, 6), "t_end": round(hi, 6)},
                "axes": {
                    "x_channel": x_ch,
                    "y_channel": y_ch,
                    "x_breakpoints": list(x_bp),
                    "y_breakpoints": list(y_bp),
                },
                "samples_total": total_samples,
                "samples_matched": matched_samples,
                "hit_cells_count": len(hot_cells),
                "hits": hits,
                "rom_values": [
                    [v if math.isfinite(v) else None for v in row]
                    for row in rom_matrix
                ],
                "channels": channel_matrices,
                "hot_cells": hot_cells[:64],
            }

        return read_results.read(
            _compute,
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
