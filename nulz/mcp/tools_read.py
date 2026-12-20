"""Phase 1 read-only MCP tools for telemetry, raw CAN monitor, ROM, and workspace."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Callable, Sequence

from nulz import __version__
from nulz.events import decimate_minmax, sidecar_path
from nulz.mcp.bridge import WorkbenchBridge
from nulz.mcp.errors import NotFoundError, ValidationError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.mcp.read_result import (
    ReadResults,
    extract_read_page,
    read_page_schema_properties,
)
from nulz.raw_bus import parse_hex_bytes, query_replay_raw_bus
from nulz.rom.ops import compute_diff_summary, compute_view_matrix

_VALID_STATE_SECTIONS = frozenset({
    "summary",
    "connection",
    "health",
    "replay",
    "recording",
    "rom",
    "workspace",
    "ui",
    "all",
})

_VALID_WHERE_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})
_VALID_TABLE_MODES = frozenset({
    "current",
    "stock",
    "compare",
    "delta_stock",
    "delta_compare",
})


def _finite_or_none(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _percentile(sorted_vals: Sequence[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = rank - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def _eval_predicate(value: float | None, op: str, target: float) -> bool:
    if value is None or not math.isfinite(value):
        return False
    if op == "==":
        return abs(value - target) <= 1e-9
    if op == "!=":
        return abs(value - target) > 1e-9
    if op == "<":
        return value < target
    if op == "<=":
        return value <= target
    if op == ">":
        return value > target
    if op == ">=":
        return value >= target
    return False


def _parse_int_list(raw: Any, name: str) -> list[int] | None:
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


def _parse_optional_can_id(raw: Any, name: str) -> int | None:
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


def _connection_section(ctrl) -> dict[str, Any]:
    mode = "idle"
    if ctrl.player is not None:
        mode = "replay"
    elif ctrl.demo_source:
        mode = "demo"
    elif ctrl.source_is_active():
        mode = "live"
    host = getattr(ctrl, "plugin_host", None)
    loaded_plugins = (
        list(host.loaded_plugin_ids())
        if host is not None and hasattr(host, "loaded_plugin_ids")
        else []
    )
    active_protocols = (
        list(ctrl.active_protocol_sessions())
        if hasattr(ctrl, "active_protocol_sessions")
        else []
    )
    model_can_id = getattr(ctrl.model, "can_id", None)
    return {
        "mode": mode,
        "source_state": ctrl.source_state,
        "source_detail": ctrl.source_detail,
        "transport_provider": getattr(ctrl, "transport_provider", None),
        "transport_interface": getattr(ctrl, "transport_interface", None),
        "channel": getattr(ctrl, "pcan_channel", "") or None,
        "control_active": bool(ctrl.control_active),
        "control_status": ctrl.control_status,
        "can_id": int(model_can_id) if model_can_id is not None else None,
        "can_id_hex": f"0x{int(model_can_id):03X}" if model_can_id is not None else None,
        "bitrate": ctrl.bitrate,
        "protocol_version": getattr(ctrl.model, "protocol_version", None),
        "schema_crc16": (
            f"0x{ctrl.model.schema_crc16:04X}"
            if getattr(ctrl.model, "schema_crc16", None) is not None
            else None
        ),
        "active_protocols": active_protocols,
        "loaded_plugins": loaded_plugins,
    }


def _decoder_identities(model) -> tuple[Any, Any]:
    decoder = getattr(model, "decoder", None)
    if decoder is not None:
        exp = getattr(decoder, "expected_identity", None)
        rec = getattr(decoder, "reported_identity", None)
        return (
            list(exp) if isinstance(exp, tuple) else exp,
            list(rec) if isinstance(rec, tuple) else rec,
        )
    return (
        getattr(model, "expected_identity", None),
        getattr(model, "received_identity", None),
    )


def _health_section(ctrl) -> dict[str, Any]:
    model = ctrl.model
    decoder = getattr(model, "decoder", None)
    expected_id, received_id = _decoder_identities(model)
    active_protocols = (
        list(ctrl.active_protocol_sessions())
        if hasattr(ctrl, "active_protocol_sessions")
        else []
    )
    return {
        "neutral_model": decoder is None,
        "schema_verified": bool(getattr(model, "schema_verified", False)),
        "expected_identity": expected_id,
        "received_identity": received_id,
        "completed_groups": ctrl.completed_groups(),
        "source_drops": ctrl.source_drops,
        "stale_discards": ctrl.stale_discards,
        "error_frames": int(getattr(model, "error_frames", 0)),
        "active_protocols": active_protocols,
    }


def _replay_section(ctrl) -> dict[str, Any]:
    player = ctrl.player
    if player is None:
        return {"active": False}
    timeline = player.timeline
    return {
        "active": True,
        "path": str(timeline.path),
        "name": timeline.path.name,
        "kind": timeline.kind,
        "duration_s": round(float(timeline.duration), 6),
        "position_s": round(float(player.position), 6),
        "phase": ctrl.replay_phase,
        "speed": float(player.speed),
        "loop": bool(player.loop),
        "loop_in_s": player.loop_in,
        "loop_out_s": player.loop_out,
        "events_count": len(timeline.events),
    }


def _recording_section(ctrl) -> dict[str, Any]:
    return {
        "recording": ctrl.recorder is not None,
        "record_status": ctrl.record_status,
        "raw_record_status": ctrl.raw_record_status,
        "record_trc": bool(ctrl.settings.record_trc),
        "mlg_path": str(ctrl._live_mlg_path) if ctrl._live_mlg_path is not None else None,
        "trc_path": str(ctrl._live_trc_path) if ctrl._live_trc_path is not None else None,
    }


def _rom_summary(session) -> dict[str, Any]:
    if session is None:
        return {"loaded": False}
    rid = session.definition.rom_id
    cs_info = session.checksum_provider_info()
    return {
        "loaded": True,
        "xmlid": rid.xmlid,
        "internal_id": rid.internal_id_string,
        "source_path": str(session.source_path) if session.source_path is not None else None,
        "size_bytes": len(session.working),
        "revision": session.revision,
        "tables_count": len(session.definition.tables),
        "modified_cells": session.total_modified_cells(),
        "modified_bytes": session.modified_byte_count(),
        "undo_depth": int(session.undo_depth),
        "redo_depth": int(session.redo_depth),
        "compare_loaded": session.has_compare,
        "compare_label": session.compare_label,
        "compare_path": str(session.compare_path) if session.compare_path is not None else None,
        "is_dirty": bool(session.is_dirty),
        "checksum_provider": (
            {"id": cs_info[0], "name": cs_info[1], "manual_override": False}
            if cs_info is not None
            else {"id": None, "name": None, "manual_override": True}
        ),
        "warnings": list(session.warnings),
    }


def _workspace_summary(ws) -> dict[str, Any]:
    active = ws.active_tab
    return {
        "active_tab_id": active.id if active is not None else None,
        "active_tab_name": active.name if active is not None else None,
        "tabs_count": len(ws.tabs),
        "tabs": [
            {
                "id": tab.id,
                "name": tab.name,
                "widgets_count": len(tab.widgets),
            }
            for tab in ws.tabs
        ],
        "virtuals_count": len(ws.virtuals),
    }


def _resolve_series_bounds(
    ctrl,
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
            hi = float(player.timeline.duration) if player.loop_out is None else float(player.loop_out)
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


def register_read_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register all Phase 1 read-only MCP tools on ``registry``."""

    page_props = read_page_schema_properties()

    def _paginated(
        tool_name: str,
        arguments: dict[str, Any],
        producer: Callable[[dict[str, Any]], Any],
    ) -> Any:
        page, filters = extract_read_page(arguments)
        return read_results.read(
            lambda: producer(filters),
            page,
            tool=tool_name,
            args=filters,
        )

    # 1. get_dashboard_state
    def _get_dashboard_state(args: dict[str, Any]) -> dict[str, Any]:
        section = args.get("section", "summary")
        if not isinstance(section, str) or section not in _VALID_STATE_SECTIONS:
            raise ValidationError(
                f"section must be one of {sorted(_VALID_STATE_SECTIONS)}"
            )

        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            ws = bridge.workspace()
            rom = bridge.rom_session()
            focus = bridge.ui_focus()
            replay = _replay_section(ctrl)
            ui_doc = {
                **focus.to_dict(),
                "replay_cursor_s": replay.get("position_s"),
                "replay_loop_in_s": replay.get("loop_in_s"),
                "replay_loop_out_s": replay.get("loop_out_s"),
            }
            if section == "connection":
                return {"section": section, "connection": _connection_section(ctrl)}
            if section == "health":
                return {"section": section, "health": _health_section(ctrl)}
            if section == "replay":
                return {"section": section, "replay": replay}
            if section == "recording":
                return {"section": section, "recording": _recording_section(ctrl)}
            if section == "rom":
                return {"section": section, "rom": _rom_summary(rom)}
            if section == "workspace":
                return {"section": section, "workspace": _workspace_summary(ws)}
            if section == "ui":
                return {"section": section, "ui": ui_doc}
            base = {
                "version": __version__,
                "connection": _connection_section(ctrl),
                "health": _health_section(ctrl),
                "replay": replay,
                "recording": _recording_section(ctrl),
                "rom": _rom_summary(rom),
                "workspace": _workspace_summary(ws),
                "ui": ui_doc,
                "raw_bus_latest_seq": ctrl.raw_bus_monitor.latest_seq(),
            }
            if section == "all":
                base["settings"] = {
                    "theme": ctrl.settings.theme,
                    "ui_rate": ctrl.settings.ui_rate,
                    "record_trc": ctrl.settings.record_trc,
                    "show_fps_overlay": ctrl.settings.show_fps_overlay,
                    "logs_dir": ctrl.settings.logs_dir,
                }
            return base

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="get_dashboard_state",
            description=(
                "Return a structured snapshot of the running dashboard state "
                "(connection, health, replay, recording, ROM session, workspace, and live UI focus/selection)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "section": {
                        "type": "string",
                        "enum": sorted(_VALID_STATE_SECTIONS),
                        "description": "State slice to read (default: summary).",
                    }
                },
                "additionalProperties": False,
            },
            handler=_get_dashboard_state,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"get_dashboard_state({a.get('section', 'summary')})",
        )
    )

    # 2. list_channels
    def _list_channels(args: dict[str, Any]) -> Any:
        def _produce(filters: dict[str, Any]) -> dict[str, Any]:
            group_filter = filters.get("group")
            search = str(filters.get("search", "")).strip().lower()
            only_active = bool(filters.get("only_active", False))
            include_virtual = filters.get("include_virtual", True) is not False
            include_dynamic = filters.get("include_dynamic", True) is not False
            raw_inc_desc = filters.get("include_descriptions")
            include_descriptions = (
                bool(raw_inc_desc)
                if raw_inc_desc is not None
                else bool(group_filter or search)
            )

            def _collect() -> dict[str, Any]:
                ctrl = bridge.controller()
                catalog = ctrl.catalog
                if catalog is None:
                    return {"count": 0, "groups": [], "channels": []}
                groups = sorted({spec.group for spec in catalog if spec.group})
                rows: list[dict[str, Any]] = []
                for spec in catalog:
                    if not include_virtual and spec.is_virtual:
                        continue
                    is_watch = spec.key.startswith("watch:")
                    if not include_dynamic and is_watch:
                        continue
                    if group_filter and spec.group.lower() != str(group_filter).lower():
                        continue
                    if search and not (
                        search in spec.key.lower()
                        or search in spec.label.lower()
                        or search in spec.alias.lower()
                        or search in spec.group.lower()
                    ):
                        continue
                    val = _finite_or_none(ctrl.metric_value(spec.key))
                    if only_active and val is None:
                        continue
                    if include_descriptions:
                        row: dict[str, Any] = {
                            "key": spec.key,
                            "label": spec.label,
                            "alias": spec.alias,
                            "group": spec.group,
                            "unit": spec.unit,
                            "digits": spec.digits,
                            "is_virtual": spec.is_virtual,
                            "is_watch": is_watch,
                            "value": val,
                        }
                        if spec.description:
                            row["description"] = spec.description
                    else:
                        row = {
                            "key": spec.key,
                            "label": spec.label,
                            "group": spec.group,
                        }
                        if spec.unit:
                            row["unit"] = spec.unit
                        if spec.is_virtual:
                            row["is_virtual"] = True
                        if is_watch:
                            row["is_watch"] = True
                        if val is not None:
                            row["value"] = val
                    rows.append(row)
                return {
                    "count": len(rows),
                    "groups": groups,
                    "channels": rows,
                }

            return bridge.invoke(_collect)

        return _paginated("list_channels", args, _produce)

    registry.register(
        ToolSpec(
            name="list_channels",
            description=(
                "List telemetry, CAN, protocol, and virtual (fx) channels with metadata "
                "and current values. Supports filtering and pagination."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "group": {"type": "string", "description": "Filter by channel group name."},
                    "search": {"type": "string", "description": "Case-insensitive substring match."},
                    "only_active": {"type": "boolean", "description": "Return only channels with a current value."},
                    "include_virtual": {"type": "boolean", "description": "Include virtual (fx) channels (default true)."},
                    "include_dynamic": {"type": "boolean", "description": "Include dynamic/plugin channels (default true)."},
                    "include_descriptions": {
                        "type": "boolean",
                        "description": "Include verbose channel descriptions (default: true when filtering by group/search, false for unfiltered listing).",
                    },
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=_list_channels,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"list_channels({a.get('search') or a.get('group') or 'all'})",
        )
    )

    # 3. get_protocol_info
    def _get_protocol_info(_args: dict[str, Any]) -> dict[str, Any]:
        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            model = ctrl.model
            decoder = getattr(model, "decoder", None)
            expected_id, received_id = _decoder_identities(model)
            host = getattr(ctrl, "plugin_host", None)
            loaded_plugins = (
                list(host.loaded_plugin_ids())
                if host is not None and hasattr(host, "loaded_plugin_ids")
                else []
            )
            registered_protocols: list[str] = []
            if host is not None and hasattr(host, "protocols"):
                proto_reg = host.protocols
                if hasattr(proto_reg, "providers"):
                    registered_protocols = [
                        str(getattr(p, "provider_id", getattr(p, "id", p)))
                        for p in proto_reg.providers()
                    ]
                elif hasattr(proto_reg, "describe_providers"):
                    registered_protocols = [
                        str(d.get("provider_id", ""))
                        for d in proto_reg.describe_providers()
                        if isinstance(d, dict) and d.get("provider_id")
                    ]
            active_protocol_sessions = (
                list(ctrl.active_protocol_sessions())
                if hasattr(ctrl, "active_protocol_sessions")
                else []
            )
            active_external_sensors = (
                list(ctrl.active_external_sensors())
                if hasattr(ctrl, "active_external_sensors")
                else []
            )
            schema_path = getattr(ctrl, "schema", None)
            model_can_id = getattr(model, "can_id", None)
            return {
                "neutral_model": decoder is None,
                "schema_path": str(schema_path) if schema_path is not None else None,
                "protocol_version": (
                    expected_id[0]
                    if isinstance(expected_id, list) and len(expected_id) >= 1
                    else getattr(model, "protocol_version", None)
                ),
                "schema_crc16": (
                    f"0x{expected_id[1]:04X}"
                    if isinstance(expected_id, list) and len(expected_id) >= 2
                    else (
                        f"0x{model.schema_crc16:04X}"
                        if getattr(model, "schema_crc16", None) is not None
                        else None
                    )
                ),
                "can_id": int(model_can_id) if model_can_id is not None else None,
                "can_id_hex": f"0x{int(model_can_id):03X}" if model_can_id is not None else None,
                "bitrate": ctrl.bitrate,
                "schema_verified": bool(getattr(model, "schema_verified", False)),
                "expected_identity": expected_id,
                "received_identity": received_id,
                "active_protocol_sessions": active_protocol_sessions,
                "active_external_sensors": active_external_sensors,
                "registered_protocols": registered_protocols,
                "loaded_plugins": loaded_plugins,
            }

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="get_protocol_info",
            description="Return active telemetry protocol metadata, loaded plugins, active protocol sessions, and wire identity.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_get_protocol_info,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 4. get_live_snapshot
    def _get_live_snapshot(args: dict[str, Any]) -> dict[str, Any]:
        requested = args.get("channels")
        if requested is not None and (
            not isinstance(requested, list) or any(not isinstance(k, str) for k in requested)
        ):
            raise ValidationError("channels must be an array of channel key strings")

        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            keys = requested
            if keys is None:
                keys = [spec.key for spec in (ctrl.catalog or ())]
            values: dict[str, Any] = {}
            for key in keys:
                val = _finite_or_none(ctrl.metric_value(key))
                if requested is not None or val is not None:
                    values[key] = val
            ts = (
                float(ctrl.player.position)
                if ctrl.player is not None
                else ctrl.history.latest_time
            )
            return {
                "mode": "replay" if ctrl.player is not None else ("demo" if ctrl.demo_source else "live"),
                "timestamp_s": round(ts, 6) if ts is not None else None,
                "schema_verified": bool(getattr(ctrl.model, "schema_verified", False)),
                "values": values,
            }

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="get_live_snapshot",
            description="Return current decoded values for the requested channels (or all currently populated channels).",
            input_schema={
                "type": "object",
                "properties": {
                    "channels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of channel keys to read.",
                    }
                },
                "additionalProperties": False,
            },
            handler=_get_live_snapshot,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 5. query_series
    def _query_series(args: dict[str, Any]) -> Any:
        def _produce(filters: dict[str, Any]) -> dict[str, Any]:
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
                    # Uniform stride downsampling across aligned multi-channel rows when over max_points.
                    n = len(times)
                    if n > max_points:
                        step = (n - 1) / (max_points - 1)
                        indices = sorted({int(round(i * step)) for i in range(max_points)})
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

        return _paginated("query_series", args, _produce)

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
                        "description": "Half-window around replay cursor (or trailing seconds in live).",
                    },
                    "use_loop": {"type": "boolean", "description": "Use active replay IN..OUT loop bounds."},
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
            handler=_query_series,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"query_series({', '.join(a.get('channels', [])[:3])})",
        )
    )

    # 6. compute_channel_stats
    def _compute_channel_stats(args: dict[str, Any]) -> dict[str, Any]:
        channels = args.get("channels")
        if (
            not isinstance(channels, list)
            or not channels
            or any(not isinstance(c, str) or not c.strip() for c in channels)
        ):
            raise ValidationError("channels must be a non-empty array of channel keys")
        where = args.get("where") or []
        if not isinstance(where, list):
            raise ValidationError("where must be a list of filter predicate objects")
        predicates: list[tuple[str, str, float]] = []
        for pred in where:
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
            matched_indices: list[int] = []
            for idx in range(n):
                if all(
                    _eval_predicate(window.series[ch][idx], op, target)
                    for ch, op, target in predicates
                ):
                    matched_indices.append(idx)

            stats_out: dict[str, Any] = {}
            for ch in channels:
                col = window.series[ch]
                vals = sorted(
                    float(col[i])
                    for i in matched_indices
                    if col[i] is not None and math.isfinite(col[i])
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

    registry.register(
        ToolSpec(
            name="compute_channel_stats",
            description=(
                "Compute min, max, mean, p5, p50, p95, and count over a live or replay time range, "
                "optionally filtered by channel predicates (e.g. rpm >= 4000 and tps >= 80)."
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
            handler=_compute_channel_stats,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 7. list_events
    def _list_events(args: dict[str, Any]) -> dict[str, Any]:
        kinds = args.get("kinds")
        if kinds is not None and (
            not isinstance(kinds, list) or any(not isinstance(k, str) for k in kinds)
        ):
            raise ValidationError("kinds must be an array of event kind strings")
        kind_set = {k.lower() for k in kinds} if kinds else None
        t_start = args.get("t_start")
        t_end = args.get("t_end")

        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            events = ctrl.events()
            out = []
            for idx, ev in enumerate(events):
                if kind_set is not None and ev.kind.lower() not in kind_set:
                    continue
                if t_start is not None and ev.time < float(t_start):
                    continue
                if t_end is not None and ev.time > float(t_end):
                    continue
                out.append({
                    "index": idx,
                    "time_s": round(float(ev.time), 6),
                    "kind": ev.kind,
                    "label": ev.label,
                    "source": ev.source,
                    "is_manual": ev.is_manual,
                })
            return {"count": len(out), "events": out}

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="list_events",
            description="List detected telemetry events from registered event rules and manual markers.",
            input_schema={
                "type": "object",
                "properties": {
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of event kind names to filter (e.g. 'Manual' or plugin-defined event kinds).",
                    },
                    "t_start": {"type": "number"},
                    "t_end": {"type": "number"},
                },
                "additionalProperties": False,
            },
            handler=_list_events,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 7b. list_recordings
    _LOG_SUFFIXES = frozenset({".mlg", ".trc", ".csv", ".log"})

    def _list_recordings(args: dict[str, Any]) -> dict[str, Any]:
        raw_dir = str(args.get("directory", "")).strip()
        pattern = str(args.get("search", "")).strip().lower()
        limit = max(1, min(200, int(args.get("limit", 40))))

        def _dirs() -> tuple[list[Path], str | None]:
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
            active_path = (
                str(ctrl.player.timeline.path)
                if ctrl.player is not None
                else None
            )
            return search_dirs, active_path

        search_dirs, active_path = bridge.invoke(_dirs)
        seen: set[Path] = set()
        entries: list[tuple[float, dict[str, Any]]] = []
        for directory in search_dirs:
            if not directory.is_dir():
                continue
            try:
                children = list(directory.iterdir())
            except OSError:
                continue
            for item in children:
                if not item.is_file():
                    continue
                if item.suffix.lower() not in _LOG_SUFFIXES:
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
                sidecar = sidecar_path(resolved)
                entries.append((
                    st.st_mtime,
                    {
                        "path": str(resolved),
                        "name": item.name,
                        "format": item.suffix.lower().lstrip("."),
                        "size_bytes": int(st.st_size),
                        "modified_utc": datetime.fromtimestamp(
                            st.st_mtime, tz=timezone.utc
                        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "has_markers_sidecar": sidecar.is_file(),
                        "active": active_path == str(resolved),
                    },
                ))
        entries.sort(key=lambda pair: pair[0], reverse=True)
        selected = [row for _mtime, row in entries[:limit]]
        return {
            "count": len(selected),
            "total_found": len(entries),
            "searched_directories": [str(d) for d in search_dirs if d.is_dir()],
            "recordings": selected,
        }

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
                        "description": "Optional directory to scan instead of the default dashboard log folders.",
                    },
                    "search": {
                        "type": "string",
                        "description": "Optional case-insensitive filename substring filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 40,
                    },
                },
                "additionalProperties": False,
            },
            handler=_list_recordings,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 8. get_acceleration_runs
    def _get_acceleration_runs(_args: dict[str, Any]) -> dict[str, Any]:
        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            drive = getattr(ctrl.model, "drive", None)
            accel = getattr(drive, "acceleration", None)
            runs = []
            if accel is not None:
                for run in getattr(accel, "runs", ()):
                    runs.append({
                        "name": run.name,
                        "start_kmh": run.start_kmh,
                        "end_kmh": run.end_kmh,
                        "state": run.state,
                        "now_s": round(run.now, 4) if run.now is not None else None,
                        "last_s": round(run.last.seconds, 4) if run.last is not None else None,
                        "best_s": round(run.best.seconds, 4) if run.best is not None else None,
                    })
            return {"count": len(runs), "runs": runs}

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="get_acceleration_runs",
            description="Return active acceleration timer ranges (e.g. 0-100, 100-200) and their current/last/best times.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_get_acceleration_runs,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 9. list_virtuals
    def _list_virtuals(_args: dict[str, Any]) -> dict[str, Any]:
        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            ws = bridge.workspace()
            ve = ctrl.virtual_engine
            items = []
            for vp in ws.virtuals:
                items.append({
                    "id": vp.id,
                    "key": vp.key,
                    "name": vp.name,
                    "alias": vp.effective_alias,
                    "formula": vp.formula,
                    "unit": vp.unit,
                    "digits": vp.digits,
                    "description": vp.description,
                    "error": ve.error_for(vp.key) if ve is not None else None,
                    "dependencies": (
                        sorted(ve.transitive_dependencies(vp.key))
                        if ve is not None
                        else []
                    ),
                    "value": _finite_or_none(ctrl.metric_value(vp.key)),
                })
            return {"count": len(items), "virtuals": items}

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="list_virtuals",
            description="List user-defined virtual (fx) channels, their formulas, dependencies, errors, and live values.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_list_virtuals,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 10. get_rom_info
    def _get_rom_info(_args: dict[str, Any]) -> dict[str, Any]:
        def _collect() -> dict[str, Any]:
            session = bridge.rom_session()
            if session is None:
                return {"loaded": False}
            info = _rom_summary(session)
            from nulz.rom.checksums import ChecksumError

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
            return info

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="get_rom_info",
            description="Return loaded ROM identity, definition pack metadata, checksum report, compare status, revision, and undo/redo depths.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_get_rom_info,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 11. list_rom_tables
    def _list_rom_tables(args: dict[str, Any]) -> Any:
        def _produce(filters: dict[str, Any]) -> dict[str, Any]:
            search = str(filters.get("search", "")).strip().lower()
            category = str(filters.get("category", "")).strip().lower()
            kind = str(filters.get("kind", "")).strip().lower()
            only_modified = bool(filters.get("only_modified", False))

            def _collect() -> dict[str, Any]:
                session = bridge.rom_session()
                if session is None:
                    raise NotFoundError("No ROM image is currently loaded.")
                mod_counts = session.modified_table_counts()
                rows = []
                for tbl in session.definition.tables:
                    mod_n = mod_counts.get(tbl.id, 0)
                    if only_modified and mod_n == 0:
                        continue
                    if category and category not in tbl.category.lower():
                        continue
                    if kind and tbl.type.lower() != kind:
                        continue
                    if search and not (
                        search in tbl.id.lower()
                        or search in tbl.name.lower()
                        or search in tbl.category.lower()
                    ):
                        continue
                    rows.append({
                        "id": tbl.id,
                        "name": tbl.name,
                        "category": tbl.category,
                        "type": tbl.type,
                        "address": f"0x{tbl.address:X}",
                        "rows": tbl.rows,
                        "cols": tbl.cols,
                        "unit": (
                            session.active_scaling(tbl.id).units
                            if (
                                tbl.scaling is not None
                                or tbl.scalings
                                or tbl.id in session._active_table_scalings
                            )
                            else ""
                        ),
                        "modified_cells": mod_n,
                        "has_mirrors": bool(tbl.has_mirrors),
                        "copy_count": int(tbl.copy_count),
                    })
                return {
                    "rom_id": session.definition.rom_id.xmlid,
                    "revision": session.revision,
                    "count": len(rows),
                    "tables": rows,
                }

            return bridge.invoke(_collect)

        return _paginated("list_rom_tables", args, _produce)

    registry.register(
        ToolSpec(
            name="list_rom_tables",
            description="Search and list calibration tables in the loaded ROM session.",
            input_schema={
                "type": "object",
                "properties": {
                    "search": {"type": "string"},
                    "category": {"type": "string"},
                    "kind": {"type": "string", "description": "Table kind (1D, 2D, 3D, Switch, BitwiseSwitch)."},
                    "only_modified": {"type": "boolean"},
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=_list_rom_tables,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"list_rom_tables({a.get('search') or a.get('category') or 'all'})",
        )
    )

    # 12. read_rom_table
    def _read_rom_table(args: dict[str, Any]) -> Any:
        def _produce(filters: dict[str, Any]) -> dict[str, Any]:
            table_id = filters.get("table_id")
            if not isinstance(table_id, str) or not table_id.strip():
                raise ValidationError("table_id must be a non-empty string")
            mode = filters.get("mode", "current")
            if not isinstance(mode, str) or mode not in _VALID_TABLE_MODES:
                raise ValidationError(f"mode must be one of {sorted(_VALID_TABLE_MODES)}")
            row_range = filters.get("row_range")
            col_range = filters.get("col_range")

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

                src = "stock" if mode == "stock" else ("compare" if mode == "compare" else "current")

                if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
                    if mode in {"delta_stock", "delta_compare"}:
                        raise ValidationError(
                            f"mode {mode!r} is only supported on numeric 1D/2D/3D tables "
                            f"(not {tbl.type}/{tbl.storage_type})"
                        )
                    try:
                        state_name = None
                        bits_map: dict[str, bool] | None = None
                        meta_tbl = tbl
                        meta_sess = session
                        cmp_rom_id: str | None = None
                        if mode == "compare" and session.compare_session is not None:
                            matched = session.find_compare_table(table_id)
                            if matched is None:
                                raise ValueError(
                                    f"Table {tbl.name!r} not found in compare ROM "
                                    f"{session.compare_session.definition.rom_id.xmlid}"
                                )
                            cmp_sess, cmp_tbl = matched
                            is_raw_blob_only = (
                                not tbl.is_switch
                                and not tbl.is_bitwise
                                and tbl.storage_type == "bloblist"
                            )
                            cmp_raw_blob_only = (
                                not cmp_tbl.is_switch
                                and not cmp_tbl.is_bitwise
                                and cmp_tbl.storage_type == "bloblist"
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
                            meta_tbl = cmp_tbl
                            meta_sess = cmp_sess
                            cmp_rom_id = cmp_sess.definition.rom_id.xmlid
                            raw_bytes = cmp_sess.read_table_raw_bytes(cmp_tbl.id, source="current")
                            if cmp_tbl.is_switch:
                                state_name, raw_bytes = cmp_sess.read_switch_state(cmp_tbl.id, source="current")
                            elif cmp_tbl.is_bitwise:
                                bits_map = cmp_sess.read_bitwise_state(cmp_tbl.id, source="current")
                        else:
                            raw_bytes = session.read_table_raw_bytes(table_id, source=src)
                            if tbl.is_switch:
                                state_name, raw_bytes = session.read_switch_state(table_id, source=src)
                            elif tbl.is_bitwise:
                                bits_map = session.read_bitwise_state(table_id, source=src)
                        mod_cells = sorted([r, c] for r, c in meta_sess.modified_cells(meta_tbl.id))
                    except (IndexError, ValueError) as exc:
                        raise ValidationError(str(exc)) from exc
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
                                m.describe()
                                for m in meta_sess.check_mirror_parity(table_id=meta_tbl.id)
                            ],
                            "rows": 1,
                            "cols": len(raw_bytes),
                            "unit": "",
                            "description": meta_tbl.description,
                        },
                        "mode": mode,
                        "row_slice": [0, 1],
                        "col_slice": [0, len(raw_bytes)],
                        "x_axis": {"name": None, "unit": "", "description": "", "mirrors": [], "values": []},
                        "y_axis": {"name": None, "unit": "", "description": "", "mirrors": [], "values": []},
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
                        out["available_bits"] = [
                            {"name": b.name, "position": b.position}
                            for b in (meta_tbl.bits or ())
                        ]
                    return out

                meta_tbl = tbl
                meta_sess = session
                cmp_rom_id = None
                try:
                    if mode == "current":
                        view_matrix = session.read_table_matrix_cached(table_id, source="current")
                    elif mode == "stock":
                        view_matrix = session.read_table_matrix_cached(table_id, source="stock")
                    elif mode in ("compare", "delta_compare") and session.compare_session is not None:
                        from nulz.rom.engine import match_compatible_scaling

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
                                f"({cmp_sess.active_scaling(cmp_tbl.id).units or 'raw'} vs {target_sc.units or 'raw'})"
                            )
                        cmp_rom_id = cmp_sess.definition.rom_id.xmlid
                        if mode == "compare":
                            meta_tbl = cmp_tbl
                            meta_sess = cmp_sess
                            raw_cmp = cmp_sess.read_table_matrix(
                                cmp_tbl.id, source="current", scaling=other_sc
                            )
                            view_matrix = tuple(tuple(float(v) for v in row) for row in raw_cmp)
                        else:
                            raw_delta = compute_view_matrix(session, table_id, "delta")
                            view_matrix = tuple(
                                tuple(float(v) if v is not None else math.nan for v in row)
                                for row in raw_delta
                            )
                    elif mode == "compare":
                        raw_cmp = compute_view_matrix(session, table_id, "compare")
                        view_matrix = tuple(
                            tuple(float(v) if v is not None else math.nan for v in row)
                            for row in raw_cmp
                        )
                    elif mode == "delta_stock":
                        cur = session.read_table_matrix_cached(table_id, source="current")
                        stk = session.read_table_matrix_cached(table_id, source="stock")
                        view_matrix = tuple(
                            tuple(c - s for c, s in zip(crow, srow))
                            for crow, srow in zip(cur, stk)
                        )
                    else:
                        raw_delta = compute_view_matrix(session, table_id, "delta")
                        view_matrix = tuple(
                            tuple(float(v) if v is not None else math.nan for v in row)
                            for row in raw_delta
                        )
                except (IndexError, ValueError) as exc:
                    raise ValidationError(str(exc)) from exc
                total_rows = len(view_matrix)
                total_cols = len(view_matrix[0]) if total_rows else 0
                r0, r1 = 0, total_rows
                c0, c1 = 0, total_cols
                if row_range is not None:
                    if (
                        not isinstance(row_range, list)
                        or len(row_range) != 2
                        or not all(type(x) is int for x in row_range)
                    ):
                        raise ValidationError("row_range must be [start_row, end_row_exclusive]")
                    r0 = max(0, min(total_rows, row_range[0]))
                    r1 = max(r0, min(total_rows, row_range[1]))
                if col_range is not None:
                    if (
                        not isinstance(col_range, list)
                        or len(col_range) != 2
                        or not all(type(x) is int for x in col_range)
                    ):
                        raise ValidationError("col_range must be [start_col, end_col_exclusive]")
                    c0 = max(0, min(total_cols, col_range[0]))
                    c1 = max(c0, min(total_cols, col_range[1]))

                axis_src = "current" if (mode == "compare" and session.compare_session is not None) else src
                x_unit = meta_sess.active_axis_scaling(meta_tbl.id, "x").units if meta_tbl.x_axis is not None else ""
                y_unit = meta_sess.active_axis_scaling(meta_tbl.id, "y").units if meta_tbl.y_axis is not None else ""
                try:
                    x_vals = list(meta_sess.read_axis_values_cached(meta_tbl.id, "x", source=axis_src)) if meta_tbl.x_axis is not None else []
                    y_vals = list(meta_sess.read_axis_values_cached(meta_tbl.id, "y", source=axis_src)) if meta_tbl.y_axis is not None else []
                except (IndexError, ValueError) as exc:
                    raise ValidationError(str(exc)) from exc
                tbl_unit = (
                    session.active_scaling(table_id).units
                    if (
                        tbl.scaling is not None
                        or tbl.scalings
                        or table_id in session._active_table_scalings
                    )
                    else ""
                )
                sliced = [
                    [
                        (
                            round(fv, 6)
                            if (fv := _finite_or_none(v)) is not None
                            else None
                        )
                        if isinstance(v, (int, float))
                        else v
                        for v in row[c0:c1]
                    ]
                    for row in view_matrix[r0:r1]
                ]
                x_vals_safe = [
                    _finite_or_none(v) if isinstance(v, (int, float)) else v
                    for v in x_vals[c0:c1]
                ] if x_vals else []
                y_vals_safe = [
                    _finite_or_none(v) if isinstance(v, (int, float)) else v
                    for v in y_vals[r0:r1]
                ] if y_vals else []
                mod_cells = sorted(
                    [r, c]
                    for r, c in meta_sess.modified_cells(meta_tbl.id)
                    if r0 <= r < r1 and c0 <= c < c1
                )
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
                            m.describe()
                            for m in meta_sess.check_mirror_parity(table_id=meta_tbl.id)
                        ],
                        "rows": total_rows,
                        "cols": total_cols,
                        "unit": tbl_unit,
                        "description": meta_tbl.description,
                    },
                    "mode": mode,
                    "row_slice": [r0, r1],
                    "col_slice": [c0, c1],
                    "x_axis": {
                        "name": meta_tbl.x_axis.name if meta_tbl.x_axis is not None else None,
                        "unit": x_unit,
                        "description": meta_tbl.x_axis.description if meta_tbl.x_axis is not None else "",
                        "mirrors": [f"0x{a:X}" for a in meta_tbl.x_axis.mirrors] if meta_tbl.x_axis is not None else [],
                        "values": x_vals_safe,
                    },
                    "y_axis": {
                        "name": meta_tbl.y_axis.name if meta_tbl.y_axis is not None else None,
                        "unit": y_unit,
                        "description": meta_tbl.y_axis.description if meta_tbl.y_axis is not None else "",
                        "mirrors": [f"0x{a:X}" for a in meta_tbl.y_axis.mirrors] if meta_tbl.y_axis is not None else [],
                        "values": y_vals_safe,
                    },
                    "values": sliced,
                    "modified_cells": mod_cells,
                }
                if cmp_rom_id is not None:
                    res_out["compare_rom_id"] = cmp_rom_id
                return res_out

            return bridge.invoke(_collect)

        return _paginated("read_rom_table", args, _produce)

    registry.register(
        ToolSpec(
            name="read_rom_table",
            description="Read a ROM calibration table matrix, axes, units, and modified cells in current/stock/compare/delta view.",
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
            handler=_read_rom_table,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"read_rom_table({a.get('table_id', '')})",
        )
    )

    # 13. get_rom_diff
    def _get_rom_diff(args: dict[str, Any]) -> Any:
        def _produce(filters: dict[str, Any]) -> dict[str, Any]:
            against = filters.get("against", "stock")
            if against not in {"stock", "compare"}:
                raise ValidationError("against must be 'stock' or 'compare'")

            def _collect() -> dict[str, Any]:
                session = bridge.rom_session()
                if session is None:
                    raise NotFoundError("No ROM image is currently loaded.")
                if against == "compare" and not session.has_compare:
                    raise ValidationError("No compare ROM is loaded.")
                diffs = compute_diff_summary(session, against=against)
                return {
                    "rom_id": session.definition.rom_id.xmlid,
                    "revision": session.revision,
                    "against": against,
                    "changed_tables": len(diffs),
                    "tables": [
                        {
                            "table_id": d.table_id,
                            "name": d.name,
                            "category": d.category,
                            "type": d.type,
                            "changed_cells": d.changed_cells,
                            "total_cells": d.total_cells,
                            "min_delta": (
                                round(d.min_delta, 6)
                                if (d.min_delta is not None and math.isfinite(d.min_delta))
                                else None
                            ),
                            "max_delta": (
                                round(d.max_delta, 6)
                                if (d.max_delta is not None and math.isfinite(d.max_delta))
                                else None
                            ),
                            "mean_delta": (
                                round(d.mean_delta, 6)
                                if (d.mean_delta is not None and math.isfinite(d.mean_delta))
                                else None
                            ),
                        }
                        for d in diffs
                    ],
                }

            return bridge.invoke(_collect)

        return _paginated("get_rom_diff", args, _produce)

    registry.register(
        ToolSpec(
            name="get_rom_diff",
            description="Return per-table diff summary of the loaded ROM session against stock or compare ROM.",
            input_schema={
                "type": "object",
                "properties": {
                    "against": {"type": "string", "enum": ["stock", "compare"]},
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=_get_rom_diff,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 14. get_rom_tracker_state
    def _get_rom_tracker_state(args: dict[str, Any]) -> dict[str, Any]:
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
            state = tracker._states.get(table_id)
            binding = tracker.binding_for(table_id)
            if state is None:
                return {
                    "table_id": table_id,
                    "watched": is_watched,
                    "binding": (
                        {
                            "x_channel": binding.x_channel,
                            "y_channel": binding.y_channel,
                            "overlay_channel": binding.overlay_channel,
                        }
                        if binding is not None
                        else None
                    ),
                }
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
                "binding": (
                    {
                        "x_channel": binding.x_channel,
                        "y_channel": binding.y_channel,
                        "overlay_channel": binding.overlay_channel,
                    }
                    if binding is not None
                    else None
                ),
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

    registry.register(
        ToolSpec(
            name="get_rom_tracker_state",
            description="Return live ROM map tracker state (axis bindings, crosshair, hit count matrix, overlay means, trail).",
            input_schema={
                "type": "object",
                "properties": {"table_id": {"type": "string"}},
                "required": ["table_id"],
                "additionalProperties": False,
            },
            handler=_get_rom_tracker_state,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 15. get_workspace
    _WIDGET_CATALOG: list[dict[str, Any]] = [
        {"type": "instrument", "default": [4, 3], "channels": "1", "options": "face ('history'|'plain'), min, max, alerts"},
        {"type": "scale", "default": [4, 3], "channels": "1", "options": "face ('scale'), min, max, alerts"},
        {"type": "plot", "default": [14, 9], "channels": "many", "options": "yMode ('auto'|'shared'|'normalized'), panes (list[list[key]]), alerts"},
        {"type": "table", "default": [7, 9], "channels": "many", "options": "paired (bool), extrema (bool), mean (bool), history (bool), alerts"},
        {"type": "bars", "default": [7, 6], "channels": "many", "options": "orientation ('vertical'|'horizontal'), scaleMode ('auto'|'fixed'|'per-channel'), min, max, alerts"},
        {"type": "timers", "default": [10, 5], "channels": "0", "options": "ranges ([{from, to}])"},
        {"type": "note", "default": [8, 8], "channels": "0", "options": "markdown (GFM string with tables/checklists/rom:// links), images ([{id,name,mime,data_b64}]), image_paths ([local file paths])"},
        {"type": "rom3d", "default": [14, 10], "channels": "0", "options": "table_id, fit_to_card (bool)"},
        {"type": "rom2d", "default": [12, 7], "channels": "0", "options": "table_id, fit_to_card (bool)"},
        {"type": "romparams", "default": [10, 9], "channels": "0", "options": "category (string prefix, e.g. 'Rotational Idle')"},
    ]

    def _strip_large_blobs(ws_dict: dict[str, Any]) -> dict[str, Any]:
        for tab in ws_dict.get("tabs", ()):
            for w in tab.get("widgets", ()):
                opts = w.get("options")
                if w.get("type") == "note" and isinstance(opts, dict) and isinstance(opts.get("images"), list):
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

    def _get_workspace(_args: dict[str, Any]) -> dict[str, Any]:
        def _collect() -> dict[str, Any]:
            ctrl = bridge.controller()
            ws = bridge.workspace()
            focus = bridge.ui_focus()
            return {
                "workspace": _strip_large_blobs(ws.to_dict()),
                "widget_catalog": _WIDGET_CATALOG,
                "grid_cols": 28,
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

        return bridge.invoke(_collect)

    registry.register(
        ToolSpec(
            name="get_workspace",
            description="Return complete workbench layout (tabs, widgets, channels, alerts, options), UI focus, presets, and presentation settings.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_get_workspace,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    # 16. monitor_can_bus
    def _monitor_can_bus(args: dict[str, Any]) -> Any:
        def _produce(filters: dict[str, Any]) -> dict[str, Any]:
            mode = filters.get("mode", "frames")
            if mode not in {"frames", "summary", "wait"}:
                raise ValidationError("mode must be 'frames', 'summary', or 'wait'")
            can_ids = _parse_int_list(filters.get("can_ids"), "can_ids")
            id_min = _parse_optional_can_id(filters.get("id_min"), "id_min")
            id_max = _parse_optional_can_id(filters.get("id_max"), "id_max")
            extended = filters.get("extended")
            if extended is not None and type(extended) is not bool:
                raise ValidationError("extended must be a boolean")
            direction = filters.get("direction")
            if direction is not None and direction not in {"rx", "tx"}:
                raise ValidationError("direction must be 'rx' or 'tx'")
            include_errors = filters.get("include_errors", True) is not False
            since_seq = filters.get("since_seq")
            if since_seq is not None and (type(since_seq) is not int or since_seq < 0):
                raise ValidationError("since_seq must be a non-negative integer")
            prefix_raw = filters.get("payload_prefix")
            payload_prefix = None
            if prefix_raw is not None:
                if not isinstance(prefix_raw, str):
                    raise ValidationError("payload_prefix must be a hex string")
                try:
                    payload_prefix = parse_hex_bytes(prefix_raw)
                except ValueError as error:
                    raise ValidationError(str(error)) from error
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

            def _inspect_state():
                ctrl = bridge.controller()
                return ctrl.player, ctrl.raw_bus_monitor

            player, monitor = bridge.invoke(_inspect_state)

            if player is not None:
                if mode == "wait":
                    raise ValidationError("mode='wait' is only supported on live CAN sources, not replay.")
                return query_replay_raw_bus(
                    player.timeline,
                    mode=mode,
                    can_ids=can_ids,
                    id_min=id_min,
                    id_max=id_max,
                    extended=extended,
                    direction=direction,
                    include_errors=include_errors,
                    since_seq=since_seq,
                    payload_prefix=payload_prefix,
                    t_start=float(t_start) if t_start is not None else None,
                    t_end=float(t_end) if t_end is not None else None,
                    limit=max_frames,
                )

            # Thread-safe RawBusMonitor queries run directly off the Qt main thread
            # so wait() never blocks the UI event loop.
            if mode == "summary":
                return monitor.summarize(
                    can_ids=can_ids,
                    id_min=id_min,
                    id_max=id_max,
                    extended=extended,
                    window_s=float(window_s) if window_s is not None else None,
                )
            if mode == "wait":
                return monitor.wait_frames(
                    can_ids=can_ids,
                    id_min=id_min,
                    id_max=id_max,
                    extended=extended,
                    direction=direction,
                    include_errors=include_errors,
                    since_seq=since_seq,
                    payload_prefix=payload_prefix,
                    timeout_s=float(timeout_s),
                    max_frames=max_frames,
                )
            return monitor.snapshot_frames(
                can_ids=can_ids,
                id_min=id_min,
                id_max=id_max,
                extended=extended,
                direction=direction,
                include_errors=include_errors,
                since_seq=since_seq,
                payload_prefix=payload_prefix,
                limit=max_frames,
            )

        return _paginated("monitor_can_bus", args, _produce)

    registry.register(
        ToolSpec(
            name="monitor_can_bus",
            description=(
                "Monitor raw CAN bus traffic (all 11-bit/29-bit/error RX and TX frames) from the "
                "live RawBusMonitor ring buffer or a loaded TRC replay. Modes: 'frames' (recent raw "
                "frames), 'summary' (distinct IDs with rates and changed-byte bitmasks), 'wait' "
                "(block up to 15s for matching live frames)."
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
                        "description": "Filter by exact CAN IDs (integers or hex strings like '0x7E8').",
                    },
                    "id_min": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                    "id_max": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                    "extended": {"type": "boolean", "description": "Filter by 29-bit extended IDs."},
                    "direction": {"type": "string", "enum": ["rx", "tx"]},
                    "include_errors": {"type": "boolean"},
                    "since_seq": {"type": "integer", "minimum": 0},
                    "payload_prefix": {"type": "string", "description": "Hex byte prefix filter (e.g. '03 7F')."},
                    "max_frames": {"type": "integer", "minimum": 1, "maximum": 2000},
                    "timeout_s": {"type": "number", "minimum": 0.05, "maximum": 15.0},
                    "window_s": {"type": "number", "description": "Trailing seconds window for live summary."},
                    "t_start": {"type": "number", "description": "Replay time start in seconds."},
                    "t_end": {"type": "number", "description": "Replay time end in seconds."},
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=_monitor_can_bus,
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"monitor_can_bus({a.get('mode', 'frames')})",
        )
    )
