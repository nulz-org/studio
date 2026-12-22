"""Read-only MCP tools for series queries, channel stats, events, recordings, and CAN monitor."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from nulz.events import decimate_minmax, sidecar_path
from nulz.mcp.errors import ValidationError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.mcp.read_result import ReadResults, read_page_schema_properties
from nulz.mcp.tools_read_state import _finite_or_none, _paginated_read, _percentile
from nulz.raw_bus import parse_hex_bytes, query_replay_raw_bus

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.controller import DashboardController
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.raw_bus import RawBusMonitor
    from nulz.replay import ReplayPlayer

_VALID_WHERE_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})
_LOG_SUFFIXES = frozenset({".mlg", ".trc", ".csv", ".log"})

_PREDICATE_EVAL: dict[str, Callable[[float, float], bool]] = {
    "==": lambda v, t: abs(v - t) <= 1e-9,
    "!=": lambda v, t: abs(v - t) > 1e-9,
    "<": lambda v, t: v < t,
    "<=": lambda v, t: v <= t,
    ">": lambda v, t: v > t,
    ">=": lambda v, t: v >= t,
}


def _eval_predicate(value: float | None, op: str, target: float) -> bool:
    if value is None or not math.isfinite(value):
        return False
    matcher = _PREDICATE_EVAL.get(op)
    return False if matcher is None else matcher(value, target)


def _parse_int_list(raw: object, name: str) -> list[int] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValidationError(f"{name} must be a list of integers or hex strings")
    result: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            raise ValidationError(f"{name} elements must be integers or hex strings")
        if isinstance(item, int):
            result.append(item)
        elif isinstance(item, str):
            try:
                result.append(int(item.strip(), 0))
            except ValueError as error:
                raise ValidationError(f"invalid CAN ID {item!r} in {name}") from error
        else:
            raise ValidationError(f"{name} elements must be integers or hex strings")
    return result


def _parse_optional_can_id(raw: object, name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValidationError(f"{name} must be an integer or hex string")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip(), 0)
        except ValueError as error:
            raise ValidationError(f"invalid CAN ID {raw!r} for {name}") from error
    raise ValidationError(f"{name} must be an integer or hex string")


def _resolve_series_bounds(
    ctrl: DashboardController,
    *,
    t_start: float | None,
    t_end: float | None,
    around_cursor_s: float | None,
    use_loop: bool,
) -> tuple[float, float]:
    player = ctrl.player
    if player is not None:
        if use_loop and (player.loop_in is not None or player.loop_out is not None):
            lo = 0.0 if player.loop_in is None else float(player.loop_in)
            hi = (
                float(player.timeline.duration)
                if player.loop_out is None
                else float(player.loop_out)
            )
            return (lo, hi) if lo <= hi else (hi, lo)
        if around_cursor_s is not None:
            half = max(0.05, float(around_cursor_s))
            pos = float(player.position)
            return max(0.0, pos - half), min(float(player.timeline.duration), pos + half)
        lo = 0.0 if t_start is None else float(t_start)
        hi = float(player.timeline.duration) if t_end is None else float(t_end)
        return lo, hi
    latest = ctrl.history.latest_time
    hi_default = 0.0 if latest is None else float(latest)
    if around_cursor_s is not None:
        span = max(0.05, float(around_cursor_s))
        return max(0.0, hi_default - span), hi_default
    hi = hi_default if t_end is None else float(t_end)
    lo = max(0.0, hi - 30.0) if t_start is None else float(t_start)
    return lo, hi


def _produce_query_series(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    channels = filters.get("channels")
    if (
        not isinstance(channels, list)
        or not channels
        or any(not isinstance(c, str) or not c.strip() for c in channels)
    ):
        raise ValidationError("channels must be a non-empty array of channel keys")
    t_start = filters.get("t_start")
    t_end = filters.get("t_end")
    around_cursor = filters.get("around_cursor_s")
    use_loop = bool(filters.get("use_loop", False))
    max_points = filters.get("max_points", 500)
    if type(max_points) is not int or not 10 <= max_points <= 5000:
        raise ValidationError("max_points must be an integer in 10..5000")

    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        lo, hi = _resolve_series_bounds(
            ctrl,
            t_start=float(t_start) if t_start is not None else None,
            t_end=float(t_end) if t_end is not None else None,
            around_cursor_s=float(around_cursor) if around_cursor is not None else None,
            use_loop=use_loop,
        )
        window = ctrl.series_window(channels, lo, hi)
        times = list(window.times)
        out_series: dict[str, Any] = {}
        if len(channels) == 1:
            only = channels[0]
            dt, dv = decimate_minmax(times, window.series[only], max_points)
            out_times = [round(t, 6) for t in dt]
            out_series[only] = [_finite_or_none(v) for v in dv]
        else:
            n = len(times)
            if n > max_points:
                step = (n - 1) / (max_points - 1)
                indices = sorted({round(i * step) for i in range(max_points)})
            else:
                indices = list(range(n))
            out_times = [round(times[i], 6) for i in indices]
            for ch in channels:
                vals = window.series[ch]
                out_series[ch] = [_finite_or_none(vals[i]) for i in indices]
        return {
            "source": "replay" if ctrl.player is not None else "live",
            "t_start": round(window.t_start, 6),
            "t_end": round(window.t_end, 6),
            "raw_sample_count": len(times),
            "returned_points": len(out_times),
            "gaps": [[round(a, 6), round(b, 6)] for a, b in window.gaps],
            "times": out_times,
            "series": out_series,
        }

    return bridge.invoke(_collect)


def _parse_stats_where(raw_where: object) -> list[tuple[str, str, float]]:
    if raw_where is None:
        return []
    if not isinstance(raw_where, list):
        raise ValidationError("where must be a list of filter predicate objects")
    predicates: list[tuple[str, str, float]] = []
    for pred in raw_where:
        if not isinstance(pred, dict):
            raise ValidationError("each where entry must be an object")
        ch = pred.get("channel")
        op = pred.get("op")
        val = pred.get("value")
        if not isinstance(ch, str) or not ch.strip():
            raise ValidationError("where.channel must be a non-empty string")
        if not isinstance(op, str) or op not in _VALID_WHERE_OPS:
            raise ValidationError(f"where.op must be one of {sorted(_VALID_WHERE_OPS)}")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValidationError("where.value must be a finite number")
        predicates.append((ch.strip(), op, float(val)))
    return predicates


def _handle_compute_channel_stats(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    channels = args.get("channels")
    if (
        not isinstance(channels, list)
        or not channels
        or any(not isinstance(c, str) or not c.strip() for c in channels)
    ):
        raise ValidationError("channels must be a non-empty array of channel keys")
    predicates = _parse_stats_where(args.get("where"))
    t_start = args.get("t_start")
    t_end = args.get("t_end")
    use_loop = bool(args.get("use_loop", False))

    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        lo, hi = _resolve_series_bounds(
            ctrl,
            t_start=float(t_start) if t_start is not None else None,
            t_end=float(t_end) if t_end is not None else None,
            around_cursor_s=None,
            use_loop=use_loop,
        )
        needed = list(dict.fromkeys([*channels, *(p[0] for p in predicates)]))
        window = ctrl.series_window(needed, lo, hi)
        n = len(window.times)
        matched_indices = [
            idx
            for idx in range(n)
            if all(
                _eval_predicate(window.series[ch][idx], op, target) for ch, op, target in predicates
            )
        ]

        stats_out: dict[str, Any] = {}
        for ch in channels:
            col = window.series[ch]
            vals = sorted(
                float(v) for i in matched_indices if (v := col[i]) is not None and math.isfinite(v)
            )
            if not vals:
                stats_out[ch] = {
                    "count": 0,
                    "min": None,
                    "max": None,
                    "mean": None,
                    "p5": None,
                    "p50": None,
                    "p95": None,
                }
            else:
                stats_out[ch] = {
                    "count": len(vals),
                    "min": round(vals[0], 6),
                    "max": round(vals[-1], 6),
                    "mean": round(sum(vals) / len(vals), 6),
                    "p5": round(_percentile(vals, 5.0) or 0.0, 6),
                    "p50": round(_percentile(vals, 50.0) or 0.0, 6),
                    "p95": round(_percentile(vals, 95.0) or 0.0, 6),
                }
        return {
            "source": "replay" if ctrl.player is not None else "live",
            "t_start": round(window.t_start, 6),
            "t_end": round(window.t_end, 6),
            "total_samples": n,
            "matched_samples": len(matched_indices),
            "stats": stats_out,
        }

    return bridge.invoke(_collect)


def _handle_list_events(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    kinds = args.get("kinds")
    if kinds is not None and (
        not isinstance(kinds, list) or any(not isinstance(k, str) for k in kinds)
    ):
        raise ValidationError("kinds must be an array of event kind strings")
    kind_set = {k.lower() for k in kinds} if kinds is not None and kinds else None
    t_start = args.get("t_start")
    t_end = args.get("t_end")

    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        out = []
        for idx, ev in enumerate(ctrl.events()):
            if kind_set is not None and ev.kind.lower() not in kind_set:
                continue
            if t_start is not None and ev.time < float(t_start):
                continue
            if t_end is not None and ev.time > float(t_end):
                continue
            out.append(
                {
                    "index": idx,
                    "time_s": round(float(ev.time), 6),
                    "kind": ev.kind,
                    "label": ev.label,
                    "source": ev.source,
                    "is_manual": ev.is_manual,
                }
            )
        return {"count": len(out), "events": out}

    return bridge.invoke(_collect)


def _collect_recording_dirs(bridge: WorkbenchBridge, raw_dir: str) -> tuple[list[Path], str | None]:
    ctrl = bridge.controller()
    search_dirs: list[Path] = []
    if raw_dir:
        search_dirs.append(Path(raw_dir).expanduser().resolve())
    else:
        for key in ("logs", "replay", "export"):
            val = str(ctrl.settings.last_dirs.get(key, "")).strip()
            if val:
                p = Path(val).expanduser().resolve()
                if p not in search_dirs:
                    search_dirs.append(p)
        art_logs = (bridge.artifacts_dir() / "logs").resolve()
        if art_logs not in search_dirs:
            search_dirs.append(art_logs)
        art_root = bridge.artifacts_dir().resolve()
        if art_root not in search_dirs:
            search_dirs.append(art_root)
    active_path = str(ctrl.player.timeline.path) if ctrl.player is not None else None
    return search_dirs, active_path


def _scan_recording_dir(
    directory: Path,
    *,
    seen: set[Path],
    pattern: str,
    active_path: str | None,
) -> list[tuple[float, dict[str, Any]]]:
    if not directory.is_dir():
        return []
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    found: list[tuple[float, dict[str, Any]]] = []
    for item in children:
        if not item.is_file() or item.suffix.lower() not in _LOG_SUFFIXES:
            continue
        resolved = item.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if pattern and pattern not in item.name.lower():
            continue
        try:
            st = resolved.stat()
        except OSError:
            continue
        found.append(
            (
                st.st_mtime,
                {
                    "path": str(resolved),
                    "name": item.name,
                    "format": item.suffix.lower().lstrip("."),
                    "size_bytes": int(st.st_size),
                    "modified_utc": datetime.fromtimestamp(st.st_mtime, tz=UTC).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "has_markers_sidecar": sidecar_path(resolved).is_file(),
                    "active": active_path == str(resolved),
                },
            )
        )
    return found


def _handle_list_recordings(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    raw_dir = str(args.get("directory", "")).strip()
    pattern = str(args.get("search", "")).strip().lower()
    limit = max(1, min(200, int(args.get("limit", 40))))

    search_dirs, active_path = bridge.invoke(lambda: _collect_recording_dirs(bridge, raw_dir))
    seen: set[Path] = set()
    entries: list[tuple[float, dict[str, Any]]] = []
    for directory in search_dirs:
        entries.extend(
            _scan_recording_dir(directory, seen=seen, pattern=pattern, active_path=active_path)
        )
    entries.sort(key=lambda pair: pair[0], reverse=True)
    selected = [row for _mtime, row in entries[:limit]]
    return {
        "count": len(selected),
        "total_found": len(entries),
        "searched_directories": [str(d) for d in search_dirs if d.is_dir()],
        "recordings": selected,
    }


@dataclass(frozen=True)
class _MonitorQuery:
    mode: Literal["frames", "summary", "wait"]
    can_ids: list[int] | None
    id_min: int | None
    id_max: int | None
    extended: bool | None
    direction: Literal["rx", "tx"] | None
    include_errors: bool
    since_seq: int | None
    payload_prefix: bytes | None
    max_frames: int
    timeout_s: float
    window_s: float | None
    t_start: float | None
    t_end: float | None


def _parse_monitor_mode(raw: object) -> Literal["frames", "summary", "wait"]:
    if raw == "frames":
        return "frames"
    if raw == "summary":
        return "summary"
    if raw == "wait":
        return "wait"
    raise ValidationError("mode must be 'frames', 'summary', or 'wait'")


def _parse_monitor_direction(raw: object) -> Literal["rx", "tx"] | None:
    if raw is None:
        return None
    if raw == "rx":
        return "rx"
    if raw == "tx":
        return "tx"
    raise ValidationError("direction must be 'rx' or 'tx'")


def _parse_monitor_payload_prefix(raw: object) -> bytes | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValidationError("payload_prefix must be a hex string")
    try:
        return parse_hex_bytes(raw)
    except ValueError as error:
        raise ValidationError(str(error)) from error


def _parse_monitor_query(filters: dict[str, Any]) -> _MonitorQuery:
    mode = _parse_monitor_mode(filters.get("mode", "frames"))
    extended = filters.get("extended")
    if extended is not None and type(extended) is not bool:
        raise ValidationError("extended must be a boolean")
    direction = _parse_monitor_direction(filters.get("direction"))
    since_seq = filters.get("since_seq")
    if since_seq is not None and (type(since_seq) is not int or since_seq < 0):
        raise ValidationError("since_seq must be a non-negative integer")
    payload_prefix = _parse_monitor_payload_prefix(filters.get("payload_prefix"))
    max_frames = filters.get("max_frames", 256 if mode == "frames" else 16)
    if type(max_frames) is not int or not 1 <= max_frames <= 2000:
        raise ValidationError("max_frames must be an integer in 1..2000")
    timeout_s = filters.get("timeout_s", 5.0)
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or timeout_s <= 0
    ):
        raise ValidationError("timeout_s must be a positive finite number")
    window_s = filters.get("window_s")
    t_start = filters.get("t_start")
    t_end = filters.get("t_end")
    return _MonitorQuery(
        mode=mode,
        can_ids=_parse_int_list(filters.get("can_ids"), "can_ids"),
        id_min=_parse_optional_can_id(filters.get("id_min"), "id_min"),
        id_max=_parse_optional_can_id(filters.get("id_max"), "id_max"),
        extended=extended,
        direction=direction,
        include_errors=filters.get("include_errors", True) is not False,
        since_seq=since_seq,
        payload_prefix=payload_prefix,
        max_frames=max_frames,
        timeout_s=float(timeout_s),
        window_s=float(window_s) if window_s is not None else None,
        t_start=float(t_start) if t_start is not None else None,
        t_end=float(t_end) if t_end is not None else None,
    )


def _produce_monitor_can_bus(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    q = _parse_monitor_query(filters)

    def _inspect_state() -> tuple[ReplayPlayer | None, RawBusMonitor]:
        ctrl = bridge.controller()
        return ctrl.player, ctrl.raw_bus_monitor

    player, monitor = bridge.invoke(_inspect_state)
    if player is not None:
        if q.mode == "wait":
            raise ValidationError("mode='wait' is only supported on live CAN sources, not replay.")
        replay_mode: Literal["frames", "summary"] = "summary" if q.mode == "summary" else "frames"
        return query_replay_raw_bus(
            player.timeline,
            mode=replay_mode,
            can_ids=q.can_ids,
            id_min=q.id_min,
            id_max=q.id_max,
            extended=q.extended,
            direction=q.direction,
            include_errors=q.include_errors,
            since_seq=q.since_seq,
            payload_prefix=q.payload_prefix,
            t_start=q.t_start,
            t_end=q.t_end,
            limit=q.max_frames,
        )

    # Thread-safe RawBusMonitor queries run directly off the Qt main thread
    # so wait() never blocks the UI event loop.
    if q.mode == "summary":
        return monitor.summarize(
            can_ids=q.can_ids,
            id_min=q.id_min,
            id_max=q.id_max,
            extended=q.extended,
            window_s=q.window_s,
        )
    if q.mode == "wait":
        return monitor.wait_frames(
            can_ids=q.can_ids,
            id_min=q.id_min,
            id_max=q.id_max,
            extended=q.extended,
            direction=q.direction,
            include_errors=q.include_errors,
            since_seq=q.since_seq,
            payload_prefix=q.payload_prefix,
            timeout_s=q.timeout_s,
            max_frames=q.max_frames,
        )
    return monitor.snapshot_frames(
        can_ids=q.can_ids,
        id_min=q.id_min,
        id_max=q.id_max,
        extended=q.extended,
        direction=q.direction,
        include_errors=q.include_errors,
        since_seq=q.since_seq,
        payload_prefix=q.payload_prefix,
        limit=q.max_frames,
    )


def register_read_series_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register series query, channel stats, events, recordings, and CAN monitor tools."""
    page_props = read_page_schema_properties()

    registry.register(
        ToolSpec(
            name="query_series",
            description=(
                "Query time-aligned telemetry series from the live ring buffer or loaded replay, "
                "with optional loop/cursor bounds and decimation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "channels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Channel keys to sample.",
                    },
                    "t_start": {"type": "number", "description": "Window start time in seconds."},
                    "t_end": {"type": "number", "description": "Window end time in seconds."},
                    "around_cursor_s": {
                        "type": "number",
                        "description": (
                            "Half-window around replay cursor (or trailing seconds in live)."
                        ),
                    },
                    "use_loop": {
                        "type": "boolean",
                        "description": "Use active replay IN..OUT loop bounds.",
                    },
                    "max_points": {
                        "type": "integer",
                        "minimum": 10,
                        "maximum": 5000,
                        "description": "Maximum samples to return per channel (default 500).",
                    },
                    **page_props,
                },
                "required": ["channels"],
                "additionalProperties": False,
            },
            handler=lambda args: _paginated_read(
                read_results,
                "query_series",
                args,
                lambda f: _produce_query_series(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"query_series({', '.join(a.get('channels', [])[:3])})",
        )
    )

    registry.register(
        ToolSpec(
            name="compute_channel_stats",
            description=(
                "Compute min, max, mean, p5, p50, p95, and count over a live or replay time "
                "range, optionally filtered by channel predicates "
                "(e.g. rpm >= 4000 and tps >= 80)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "channels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "t_start": {"type": "number"},
                    "t_end": {"type": "number"},
                    "use_loop": {"type": "boolean"},
                    "where": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "channel": {"type": "string"},
                                "op": {"type": "string", "enum": sorted(_VALID_WHERE_OPS)},
                                "value": {"type": "number"},
                            },
                            "required": ["channel", "op", "value"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["channels"],
                "additionalProperties": False,
            },
            handler=lambda args: _handle_compute_channel_stats(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="list_events",
            description=(
                "List detected telemetry events from registered event rules and manual markers."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional list of event kind names to filter "
                            "(e.g. 'Manual' or plugin-defined event kinds)."
                        ),
                    },
                    "t_start": {"type": "number"},
                    "t_end": {"type": "number"},
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_list_events(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="list_recordings",
            description=(
                "List available telemetry log recordings (.mlg, .trc, .csv, .log) "
                "sorted newest-first so they can be opened with control_replay(action='open')."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": (
                            "Optional directory to scan instead of the default dashboard "
                            "log folders."
                        ),
                    },
                    "search": {
                        "type": "string",
                        "description": "Optional case-insensitive filename substring filter.",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40},
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_list_recordings(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="monitor_can_bus",
            description=(
                "Monitor raw CAN bus traffic (all 11-bit/29-bit/error RX and TX frames) from the "
                "live RawBusMonitor ring buffer or a loaded TRC replay. Modes: 'frames' (recent "
                "raw frames), 'summary' (distinct IDs with rates and changed-byte bitmasks), "
                "'wait' (block up to 15s for matching live frames)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["frames", "summary", "wait"],
                        "description": "Query mode (default: frames).",
                    },
                    "can_ids": {
                        "type": "array",
                        "items": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                        "description": (
                            "Filter by exact CAN IDs (integers or hex strings like '0x7E8')."
                        ),
                    },
                    "id_min": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                    "id_max": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                    "extended": {
                        "type": "boolean",
                        "description": "Filter by 29-bit extended IDs.",
                    },
                    "direction": {"type": "string", "enum": ["rx", "tx"]},
                    "include_errors": {"type": "boolean"},
                    "since_seq": {"type": "integer", "minimum": 0},
                    "payload_prefix": {
                        "type": "string",
                        "description": "Hex byte prefix filter (e.g. '03 7F').",
                    },
                    "max_frames": {"type": "integer", "minimum": 1, "maximum": 2000},
                    "timeout_s": {"type": "number", "minimum": 0.05, "maximum": 15.0},
                    "window_s": {
                        "type": "number",
                        "description": "Trailing seconds window for live summary.",
                    },
                    "t_start": {"type": "number", "description": "Replay time start in seconds."},
                    "t_end": {"type": "number", "description": "Replay time end in seconds."},
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=lambda args: _paginated_read(
                read_results,
                "monitor_can_bus",
                args,
                lambda f: _produce_monitor_can_bus(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"monitor_can_bus({a.get('mode', 'frames')})",
        )
    )
