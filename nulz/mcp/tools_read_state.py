"""Shared read-tool helpers and dashboard/channel/workspace/protocol read MCP tools."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from nulz import __version__
from nulz.mcp.errors import ValidationError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.mcp.read_result import ReadResults, extract_read_page, read_page_schema_properties

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.channels import ChannelSpec
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession
    from nulz.workspace import Workspace

_VALID_STATE_SECTIONS = frozenset(
    {
        "summary",
        "connection",
        "health",
        "replay",
        "recording",
        "rom",
        "workspace",
        "ui",
        "all",
    }
)

_WIDGET_CATALOG: list[dict[str, Any]] = [
    {
        "type": "instrument",
        "default": [4, 3],
        "channels": "1",
        "options": "face ('history'|'plain'), min, max, alerts, alert_mode ('any'|'all')",
    },
    {
        "type": "scale",
        "default": [4, 3],
        "channels": "1",
        "options": "face ('scale'), min, max, alerts, alert_mode ('any'|'all')",
    },
    {
        "type": "plot",
        "default": [14, 9],
        "channels": "many",
        "options": (
            "yMode ('auto'|'shared'|'normalized'), panes (list[list[key]]), "
            "alerts, alert_mode ('any'|'all')"
        ),
    },
    {
        "type": "table",
        "default": [7, 9],
        "channels": "many",
        "options": (
            "paired (bool), extrema (bool), mean (bool), history (bool), "
            "alerts, alert_mode ('any'|'all')"
        ),
    },
    {
        "type": "bars",
        "default": [7, 6],
        "channels": "many",
        "options": (
            "orientation ('vertical'|'horizontal'), "
            "scaleMode ('auto'|'fixed'|'per-channel'), min, max, alerts, alert_mode ('any'|'all')"
        ),
    },
    {
        "type": "timers",
        "default": [10, 5],
        "channels": "0",
        "options": "ranges ([{from, to}])",
    },
    {
        "type": "note",
        "default": [8, 8],
        "channels": "0",
        "options": (
            "markdown (GFM string with tables/checklists/rom:// links), "
            "images ([{id,name,mime,data_b64}]), image_paths ([local file paths])"
        ),
    },
    {
        "type": "rom3d",
        "default": [14, 10],
        "channels": "0",
        "options": "table_id, fit_to_card (bool)",
    },
    {
        "type": "rom2d",
        "default": [12, 7],
        "channels": "0",
        "options": "table_id, fit_to_card (bool)",
    },
    {
        "type": "romparams",
        "default": [10, 9],
        "channels": "0",
        "options": "category (string prefix, e.g. 'Rotational Idle')",
    },
]


def _finite_or_none(value: object) -> object:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _percentile(sorted_vals: Sequence[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = rank - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def _paginated_read(
    read_results: ReadResults,
    tool_name: str,
    arguments: dict[str, Any],
    producer: Callable[[dict[str, Any]], object],
) -> object:
    page, filters = extract_read_page(arguments)
    return read_results.read(
        lambda: producer(filters),
        page,
        tool=tool_name,
        args=filters,
    )


def _connection_section(ctrl: DashboardController) -> dict[str, Any]:
    if hasattr(ctrl, "connection_mode"):
        mode: str = ctrl.connection_mode()
    elif ctrl.player is not None:
        mode = "replay"
    elif ctrl.demo_source:
        mode = "demo"
    elif ctrl.source_is_active():
        mode = "live"
    else:
        mode = "idle"
    host = getattr(ctrl, "plugin_host", None)
    loaded_plugins = (
        list(host.loaded_plugin_ids())
        if host is not None and hasattr(host, "loaded_plugin_ids")
        else []
    )
    active_protocols = (
        list(ctrl.active_protocol_sessions()) if hasattr(ctrl, "active_protocol_sessions") else []
    )
    model_can_id = getattr(ctrl.model, "can_id", None)
    raw_crc = getattr(ctrl.model, "schema_crc16", None)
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
        "schema_crc16": f"0x{raw_crc:04X}" if raw_crc is not None else None,
        "active_protocols": active_protocols,
        "loaded_plugins": loaded_plugins,
        "demo_source_selection": getattr(ctrl, "demo_source_selection", "auto"),
        "demo_source_id": getattr(ctrl, "active_demo_source_id", None),
        "demo_source_name": getattr(ctrl, "active_demo_source_name", "") or None,
    }


def _decoder_identities(model: object) -> tuple[object, object]:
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


def _health_section(ctrl: DashboardController) -> dict[str, Any]:
    model = ctrl.model
    decoder = getattr(model, "decoder", None)
    expected_id, received_id = _decoder_identities(model)
    active_protocols = (
        list(ctrl.active_protocol_sessions()) if hasattr(ctrl, "active_protocol_sessions") else []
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


def _replay_section(ctrl: DashboardController) -> dict[str, Any]:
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


def _recording_section(ctrl: DashboardController) -> dict[str, Any]:
    live_mlg = getattr(ctrl, "_live_mlg_path", None)
    live_trc = getattr(ctrl, "_live_trc_path", None)
    return {
        "recording": ctrl.recorder is not None,
        "record_status": ctrl.record_status,
        "raw_record_status": ctrl.raw_record_status,
        "record_trc": bool(ctrl.settings.record_trc),
        "mlg_path": str(live_mlg) if live_mlg is not None else None,
        "trc_path": str(live_trc) if live_trc is not None else None,
    }


def _rom_summary(session: RomSession | None) -> dict[str, Any]:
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


def _workspace_summary(ws: Workspace) -> dict[str, Any]:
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


def _strip_large_blobs(ws_dict: dict[str, Any]) -> dict[str, Any]:
    for tab in ws_dict.get("tabs", ()):
        for widget in tab.get("widgets", ()):
            opts = widget.get("options")
            if (
                widget.get("type") == "note"
                and isinstance(opts, dict)
                and isinstance(opts.get("images"), list)
            ):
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


def _handle_get_dashboard_state(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    section = args.get("section", "summary")
    if not isinstance(section, str) or section not in _VALID_STATE_SECTIONS:
        raise ValidationError(f"section must be one of {sorted(_VALID_STATE_SECTIONS)}")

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
        single_sections: dict[str, Callable[[], object]] = {
            "connection": lambda: _connection_section(ctrl),
            "health": lambda: _health_section(ctrl),
            "replay": lambda: replay,
            "recording": lambda: _recording_section(ctrl),
            "rom": lambda: _rom_summary(rom),
            "workspace": lambda: _workspace_summary(ws),
            "ui": lambda: ui_doc,
        }
        if section in single_sections:
            return {"section": section, section: single_sections[section]()}
        base: dict[str, Any] = {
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
                "log_level": ctrl.settings.log_level,
            }
        return base

    return bridge.invoke(_collect)


def _format_channel_row(
    spec: ChannelSpec,
    val: object,
    *,
    is_watch: bool,
    include_descriptions: bool,
) -> dict[str, Any]:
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
        return row
    row = {"key": spec.key, "label": spec.label, "group": spec.group}
    if spec.unit:
        row["unit"] = spec.unit
    if spec.is_virtual:
        row["is_virtual"] = True
    if is_watch:
        row["is_watch"] = True
    if val is not None:
        row["value"] = val
    return row


def _produce_list_channels(bridge: WorkbenchBridge, filters: dict[str, Any]) -> dict[str, Any]:
    group_filter = filters.get("group")
    search = str(filters.get("search", "")).strip().lower()
    only_active = bool(filters.get("only_active", False))
    include_virtual = filters.get("include_virtual", True) is not False
    include_dynamic = filters.get("include_dynamic", True) is not False
    raw_inc_desc = filters.get("include_descriptions")
    include_descriptions = (
        bool(raw_inc_desc) if raw_inc_desc is not None else bool(group_filter or search)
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
            rows.append(
                _format_channel_row(
                    spec, val, is_watch=is_watch, include_descriptions=include_descriptions
                )
            )
        return {"count": len(rows), "groups": groups, "channels": rows}

    return bridge.invoke(_collect)


def _handle_get_protocol_info(bridge: WorkbenchBridge) -> dict[str, Any]:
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
            list(ctrl.active_external_sensors()) if hasattr(ctrl, "active_external_sensors") else []
        )
        schema_path = getattr(ctrl, "schema", None)
        model_can_id = getattr(model, "can_id", None)
        raw_crc = getattr(model, "schema_crc16", None)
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
                else (f"0x{raw_crc:04X}" if raw_crc is not None else None)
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
            "demo_sources": [
                {"source_id": sid, "display_name": name, "mode": mode}
                for sid, name, mode in (
                    ctrl.available_demo_sources() if hasattr(ctrl, "available_demo_sources") else ()
                )
            ],
        }

    return bridge.invoke(_collect)


def _handle_get_live_snapshot(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    requested = args.get("channels")
    if requested is not None and (
        not isinstance(requested, list) or any(not isinstance(k, str) for k in requested)
    ):
        raise ValidationError("channels must be an array of channel key strings")

    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        keys = [spec.key for spec in (ctrl.catalog or ())] if requested is None else requested
        values: dict[str, Any] = {}
        for key in keys:
            val = _finite_or_none(ctrl.metric_value(key))
            if requested is not None or val is not None:
                values[key] = val
        ts = float(ctrl.player.position) if ctrl.player is not None else ctrl.history.latest_time
        return {
            "mode": (
                "replay" if ctrl.player is not None else ("demo" if ctrl.demo_source else "live")
            ),
            "timestamp_s": round(ts, 6) if ts is not None else None,
            "schema_verified": bool(getattr(ctrl.model, "schema_verified", False)),
            "values": values,
        }

    return bridge.invoke(_collect)


def _handle_get_acceleration_runs(bridge: WorkbenchBridge) -> dict[str, Any]:
    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        drive = getattr(ctrl.model, "drive", None)
        accel = getattr(drive, "acceleration", None)
        runs = [
            {
                "name": run.name,
                "start_kmh": run.start_kmh,
                "end_kmh": run.end_kmh,
                "state": run.state,
                "now_s": round(run.now, 4) if run.now is not None else None,
                "last_s": round(run.last.seconds, 4) if run.last is not None else None,
                "best_s": round(run.best.seconds, 4) if run.best is not None else None,
            }
            for run in (getattr(accel, "runs", ()) if accel is not None else ())
        ]
        return {"count": len(runs), "runs": runs}

    return bridge.invoke(_collect)


def _handle_list_virtuals(bridge: WorkbenchBridge) -> dict[str, Any]:
    def _collect() -> dict[str, Any]:
        ctrl = bridge.controller()
        ws = bridge.workspace()
        ve = ctrl.virtual_engine
        items = [
            {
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
                    sorted(ve.transitive_dependencies(vp.key)) if ve is not None else []
                ),
                "value": _finite_or_none(ctrl.metric_value(vp.key)),
            }
            for vp in ws.virtuals
        ]
        return {"count": len(items), "virtuals": items}

    return bridge.invoke(_collect)


def _handle_get_workspace(bridge: WorkbenchBridge) -> dict[str, Any]:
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


def register_read_state_tools(
    registry: ToolRegistry,
    bridge: WorkbenchBridge,
    read_results: ReadResults,
) -> None:
    """Register dashboard state, channel catalog, protocol, live, virtual, and workspace tools."""
    page_props = read_page_schema_properties()

    registry.register(
        ToolSpec(
            name="get_dashboard_state",
            description=(
                "Return a structured snapshot of the running dashboard state "
                "(connection, health, replay, recording, ROM session, workspace, and live UI "
                "focus/selection)."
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
            handler=lambda args: _handle_get_dashboard_state(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"get_dashboard_state({a.get('section', 'summary')})",
        )
    )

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
                    "search": {
                        "type": "string",
                        "description": "Case-insensitive substring match.",
                    },
                    "only_active": {
                        "type": "boolean",
                        "description": "Return only channels with a current value.",
                    },
                    "include_virtual": {
                        "type": "boolean",
                        "description": "Include virtual (fx) channels (default true).",
                    },
                    "include_dynamic": {
                        "type": "boolean",
                        "description": "Include dynamic/plugin channels (default true).",
                    },
                    "include_descriptions": {
                        "type": "boolean",
                        "description": (
                            "Include verbose channel descriptions (default: true when filtering "
                            "by group/search, false for unfiltered listing)."
                        ),
                    },
                    **page_props,
                },
                "additionalProperties": False,
            },
            handler=lambda args: _paginated_read(
                read_results,
                "list_channels",
                args,
                lambda f: _produce_list_channels(bridge, f),
            ),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
            activity_label=lambda a: f"list_channels({a.get('search') or a.get('group') or 'all'})",
        )
    )

    registry.register(
        ToolSpec(
            name="get_protocol_info",
            description=(
                "Return active telemetry protocol metadata, loaded plugins, active protocol "
                "sessions, and wire identity."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: _handle_get_protocol_info(bridge),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="get_live_snapshot",
            description=(
                "Return current decoded values for the requested channels "
                "(or all currently populated channels)."
            ),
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
            handler=lambda args: _handle_get_live_snapshot(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="get_acceleration_runs",
            description=(
                "Return active acceleration timer ranges (e.g. 0-100, 100-200) and their "
                "current/last/best times."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: _handle_get_acceleration_runs(bridge),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="list_virtuals",
            description=(
                "List user-defined virtual (fx) channels, their formulas, dependencies, "
                "errors, and live values."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: _handle_list_virtuals(bridge),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="get_workspace",
            description=(
                "Return complete workbench layout (tabs, widgets, channels, alerts, options), "
                "UI focus, presets, and presentation settings."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: _handle_get_workspace(bridge),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )
