"""Mutating MCP tools for replay control, recording, markers, excerpts, and virtual channels."""

from __future__ import annotations

import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.controller_types import default_recording_name
from nulz.excerpt import ExcerptError, save_excerpt
from nulz.mcp.bridge import bus_exclusive_block_reason
from nulz.mcp.bus_arbiter import acquire_bus_access
from nulz.mcp.errors import McpToolError, SafetyDeniedError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_write_common import _safe_filename, _unique_timestamped_path
from nulz.plugins.api_providers import EventRuleRegistry
from nulz.replay import ReplayError, load_timeline

if TYPE_CHECKING:
    from nulz._replay_timelines import Timeline
    from nulz.channels import ChannelCatalog
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.replay import ReplayPlayer
    from nulz.virtuals import VirtualParam

_REPLAY_ACTIONS = frozenset(
    {
        "open",
        "play",
        "pause",
        "toggle_play",
        "seek",
        "step",
        "set_speed",
        "set_loop",
        "set_loop_in",
        "set_loop_out",
        "clear_loop",
        "reset_accel",
    }
)


def _notify_replay_controls(ctrl: DashboardController) -> None:
    cb = getattr(ctrl, "_on_replay_controls", None)
    if callable(cb):
        cb()


def _apply_loop_bounds(player: ReplayPlayer, args: dict[str, Any]) -> None:
    if "loop_in" in args:
        player.loop_in = (
            None
            if args["loop_in"] is None
            else max(0.0, min(player.duration, float(args["loop_in"])))
        )
    if "loop_out" in args:
        player.loop_out = (
            None
            if args["loop_out"] is None
            else max(0.0, min(player.duration, float(args["loop_out"])))
        )
    if (
        player.loop_in is not None
        and player.loop_out is not None
        and player.loop_in > player.loop_out
    ):
        player.loop_in, player.loop_out = player.loop_out, player.loop_in


def _install_replay_timeline(
    bridge: WorkbenchBridge,
    timeline: Timeline,
    replay_path: Path,
    args: dict[str, Any],
) -> dict[str, Any]:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        raise McpToolError(block_reason)
    ctrl = bridge.controller()
    ctrl.stop_source()
    ctrl.stop_all_protocol_sessions()
    ctrl.new_model()
    ctrl.open_replay(timeline)
    player = ctrl.player
    if player is not None:
        has_loop_bounds = args.get("loop_in") is not None or args.get("loop_out") is not None
        _apply_loop_bounds(player, args)
        if "loop" in args:
            player.loop = bool(args["loop"])
        elif has_loop_bounds:
            player.loop = True
        if args.get("paused", False):
            player.pause()
        seek_target = args.get("seek_s")
        if seek_target is None and player.loop_in is not None:
            seek_target = player.loop_in
        if seek_target is not None:
            ctrl.replay_seek(float(seek_target), keep_recording=True)
        _notify_replay_controls(ctrl)
    return {
        "action": "open",
        "path": str(replay_path),
        "kind": timeline.kind,
        "duration_s": round(float(timeline.duration), 6),
        "position_s": round(float(player.position), 6) if player is not None else 0.0,
        "playing": bool(player.playing) if player is not None else False,
        "loop": bool(player.loop) if player is not None else False,
        "loop_in": player.loop_in if player is not None else None,
        "loop_out": player.loop_out if player is not None else None,
    }


def _open_replay_file(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    raw_path = str(args.get("path", "")).strip()
    if not raw_path or "\x00" in raw_path:
        raise ValidationError("path is required for action='open'.")
    try:
        replay_path = Path(raw_path).expanduser().resolve()
        is_file = replay_path.is_file()
    except OSError as exc:
        raise ValidationError(f"Invalid replay path: {exc}") from exc
    if not is_file:
        raise McpToolError(f"Replay file not found: {replay_path}")

    def _get_load_params() -> tuple[ChannelCatalog, object, EventRuleRegistry | None]:
        block_reason = bus_exclusive_block_reason(bridge)
        if block_reason is not None:
            raise McpToolError(block_reason)
        ctrl = bridge.controller()
        raw_rules: object = getattr(ctrl.plugin_host, "event_rules", None)
        rules = raw_rules if isinstance(raw_rules, EventRuleRegistry) else None
        return (
            ctrl.base_catalog(include_replay=False, include_live_sessions=False),
            ctrl.plugin_host.can_decoders,
            rules,
        )

    base_cat, can_decoders, rule_registry = bridge.invoke(_get_load_params)
    # Load timeline off the UI thread so large logs do not block Qt.
    try:
        timeline = load_timeline(
            replay_path,
            catalog=base_cat,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
        )
    except ReplayError as error:
        raise McpToolError(str(error)) from error

    with acquire_bus_access(bridge, "control_replay:open"):
        return bridge.invoke(lambda: _install_replay_timeline(bridge, timeline, replay_path, args))


def _apply_replay_loop_action(
    ctrl: DashboardController,
    player: ReplayPlayer,
    action: str,
    args: dict[str, Any],
) -> None:
    if action == "set_loop":
        default_enabled = True if ("loop_in" in args or "loop_out" in args) else (not player.loop)
        player.loop = bool(args.get("enabled", default_enabled))
        _apply_loop_bounds(player, args)
        seek_to_start = bool(args.get("seek_to_start", player.loop_in is not None))
        if seek_to_start and player.loop_in is not None:
            ctrl.replay_seek(player.loop_in, keep_recording=True)
    elif action == "set_loop_in":
        if "position_s" in args and args["position_s"] is not None:
            player.loop_in = max(0.0, min(player.duration, float(args["position_s"])))
        else:
            player.set_loop_in()
    elif action == "set_loop_out":
        if "position_s" in args and args["position_s"] is not None:
            player.loop_out = max(0.0, min(player.duration, float(args["position_s"])))
        else:
            player.set_loop_out()
    elif action == "clear_loop":
        player.loop_in = None
        player.loop_out = None
        player.loop = False
    _notify_replay_controls(ctrl)


def _apply_replay_speed(
    ctrl: DashboardController, player: ReplayPlayer, args: dict[str, Any]
) -> None:
    if "speed" not in args:
        raise ValidationError("speed is required for action='set_speed'.")
    speed = float(args["speed"])
    if not math.isfinite(speed) or speed <= 0.0 or speed > 32.0:
        raise ValidationError("speed must be in (0, 32].")
    player.set_speed(speed, ctrl.clock.monotonic())


def _apply_playback_step(
    ctrl: DashboardController,
    player: ReplayPlayer,
    action: str,
    args: dict[str, Any],
) -> None:
    if action == "play":
        if not player.playing:
            ctrl.toggle_play()
    elif action == "pause":
        if player.playing:
            ctrl.toggle_play()
    elif action == "toggle_play":
        ctrl.toggle_play()
    elif action == "seek":
        if "position_s" not in args:
            raise ValidationError("position_s is required for action='seek'.")
        ctrl.replay_seek(float(args["position_s"]), keep_recording=True)
    elif action == "step":
        ctrl.replay_step(float(args.get("delta_s", 1.0)))
    elif action == "set_speed":
        _apply_replay_speed(ctrl, player, args)
    else:
        _apply_replay_loop_action(ctrl, player, action, args)


def _mutate_replay_playback(
    bridge: WorkbenchBridge, action: str, args: dict[str, Any]
) -> dict[str, Any]:
    ctrl = bridge.controller()
    if action == "reset_accel":
        names = args.get("ranges")
        ctrl.reset_acceleration(names if isinstance(names, list) else None)
        return {"action": "reset_accel", "ok": True}

    player = ctrl.player
    if player is None:
        raise McpToolError("No replay is currently loaded.")
    _apply_playback_step(ctrl, player, action, args)
    return {
        "action": action,
        "position_s": round(float(player.position), 6),
        "duration_s": round(float(player.duration), 6),
        "playing": bool(player.playing),
        "speed": float(player.speed),
        "loop": bool(player.loop),
        "loop_in": player.loop_in,
        "loop_out": player.loop_out,
    }


def _handle_control_replay(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in _REPLAY_ACTIONS:
        raise ValidationError(f"action must be one of {sorted(_REPLAY_ACTIONS)}")
    if action == "open":
        return _open_replay_file(bridge, args)
    return bridge.invoke(lambda: _mutate_replay_playback(bridge, action, args))


def _start_recording(
    bridge: WorkbenchBridge, ctrl: DashboardController, args: dict[str, Any]
) -> dict[str, Any]:
    if ctrl.recorder is not None:
        raise McpToolError("Recording is already active.")
    if ctrl.player is not None:
        raise McpToolError("Live recording cannot be started while replay is active.")
    if not ctrl.source_is_active():
        raise McpToolError("Connect a live or demo source before starting recording.")
    saved_dir = ctrl.settings.last_dirs.get("logs", "").strip()
    logs_dir = Path(saved_dir) if saved_dir else (bridge.artifacts_dir() / "logs")
    prefix = str(args.get("filename_prefix", "")).strip()
    eff_trc = (
        ctrl.effective_record_trc()
        if hasattr(ctrl, "effective_record_trc")
        else bool(ctrl.settings.record_trc)
    )
    if prefix:
        target = _unique_timestamped_path(logs_dir, prefix, ".mlg")
    else:
        default_name = default_recording_name(ctrl.clock)
        target = logs_dir / default_name
        if target.exists() or (eff_trc and target.with_suffix(".trc").exists()):
            target = _unique_timestamped_path(logs_dir, target.stem, ".mlg")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Never overwrite an existing capture file.
    if target.exists() or (eff_trc and target.with_suffix(".trc").exists()):
        raise SafetyDeniedError(f"Refusing to overwrite existing recording destination: {target}")
    if not ctrl.start_recording(target, force=False):
        raise McpToolError(ctrl.record_status)
    return {
        "action": "start",
        "recording": True,
        "mlg_path": str(target),
        "trc_path": str(target.with_suffix(".trc")) if eff_trc else None,
        "record_status": ctrl.record_status,
        "raw_record_status": ctrl.raw_record_status,
    }


def _handle_control_recording(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in {"start", "stop", "status"}:
        raise ValidationError("action must be 'start', 'stop', or 'status'.")

    def _run() -> dict[str, Any]:
        ctrl = bridge.controller()
        if action == "status":
            live_mlg = getattr(ctrl, "_live_mlg_path", None)
            live_trc = getattr(ctrl, "_live_trc_path", None)
            elapsed = getattr(ctrl, "_last_recording_elapsed", 0.0)
            return {
                "recording": ctrl.recorder is not None,
                "record_status": ctrl.record_status,
                "raw_record_status": ctrl.raw_record_status,
                "mlg_path": str(live_mlg) if live_mlg is not None else None,
                "trc_path": str(live_trc) if live_trc is not None else None,
                "elapsed_s": round(float(elapsed), 3),
            }
        block_reason = bus_exclusive_block_reason(bridge)
        if block_reason is not None:
            raise McpToolError(block_reason)
        if action == "stop":
            was_recording = ctrl.recorder is not None
            ctrl.stop_recording()
            return {
                "action": "stop",
                "was_recording": was_recording,
                "recording": ctrl.recorder is not None,
                "record_status": ctrl.record_status,
                "raw_record_status": ctrl.raw_record_status,
            }
        return _start_recording(bridge, ctrl, args)

    if action == "status":
        return bridge.invoke(_run)
    with acquire_bus_access(bridge, f"control_recording:{action}"):
        return bridge.invoke(_run)


def _add_markers(ctrl: DashboardController, args: dict[str, Any]) -> dict[str, Any]:
    batch = args.get("markers")
    if ctrl.player is not None:
        if isinstance(batch, list) and batch:
            created = []
            for item in batch:
                if not isinstance(item, dict):
                    raise ValidationError("Each entry in markers must be an object.")
                t_val = item.get("time_s")
                lbl_val = item.get("label")
                rec = ctrl.add_replay_marker(
                    None if t_val is None else float(t_val),
                    None if lbl_val is None else str(lbl_val),
                )
                if rec is None:
                    raise McpToolError("Failed to add replay marker.")
                created.append(
                    {
                        "time_s": round(float(rec.time), 6),
                        "kind": rec.kind,
                        "label": rec.label,
                        "source": rec.source,
                    }
                )
            return {"action": "add", "count": len(created), "markers": created}
        t_val = args.get("time_s")
        label = args.get("label")
        rec = ctrl.add_replay_marker(
            None if t_val is None else float(t_val),
            None if label is None else str(label),
        )
        if rec is None:
            raise McpToolError("Failed to add replay marker.")
        return {
            "action": "add",
            "marker": {
                "time_s": round(float(rec.time), 6),
                "kind": rec.kind,
                "label": rec.label,
                "source": rec.source,
            },
        }
    label = args.get("label")
    rec = ctrl.mark_now(str(label) if label is not None else None)
    if rec is None:
        raise McpToolError("Cannot add marker: open a replay log or start live recording first.")
    return {
        "action": "add",
        "marker": {
            "time_s": round(float(rec.time), 6),
            "kind": rec.kind,
            "label": rec.label,
            "source": rec.source,
        },
    }


def _rename_marker(ctrl: DashboardController, args: dict[str, Any]) -> dict[str, Any]:
    new_label = str(args.get("new_label", "")).strip()
    if not new_label:
        raise ValidationError("new_label is required for action='rename'.")
    time_s = args.get("time_s")
    old_label = args.get("label")
    events = [ev for ev in ctrl.events() if ev.is_manual]
    target = None
    for ev in events:
        if time_s is not None and abs(ev.time - float(time_s)) <= 1e-3:
            if (
                old_label is None
                or ev.label == str(old_label)
                or ev.original_label == str(old_label)
            ):
                target = ev
                break
        elif time_s is None and old_label is not None and ev.label == str(old_label):
            target = ev
            break
    if target is None:
        raise McpToolError("Matching manual marker was not found.")
    updated = ctrl.rename_marker(target, new_label)
    if updated is None:
        raise McpToolError("Failed to rename manual marker.")
    _notify_replay_controls(ctrl)
    return {
        "action": "rename",
        "marker": {
            "time_s": round(float(updated.time), 6),
            "kind": updated.kind,
            "label": updated.label,
            "original_label": updated.original_label,
        },
    }


def _handle_manage_markers(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in {"add", "rename", "remove", "clear"}:
        raise ValidationError("action must be 'add', 'rename', 'remove', or 'clear'.")

    def _run() -> dict[str, Any]:
        ctrl = bridge.controller()
        if action == "add":
            return _add_markers(ctrl, args)
        if action == "remove":
            if ctrl.player is None:
                raise McpToolError("Removing markers requires an active replay.")
            time_s = args.get("time_s")
            label = args.get("label")
            if time_s is None and label is None:
                raise ValidationError("time_s or label is required for action='remove'.")
            removed = ctrl.remove_replay_marker(
                time_s=None if time_s is None else float(time_s),
                label=None if label is None else str(label),
            )
            if removed is None:
                raise McpToolError("Matching sidecar marker was not found.")
            return {
                "action": "remove",
                "marker": {
                    "time_s": round(float(removed.time), 6),
                    "kind": removed.kind,
                    "label": removed.label,
                    "source": removed.source,
                },
            }
        if action == "clear":
            if ctrl.player is None:
                raise McpToolError("Clearing replay markers requires an active replay.")
            return {"action": "clear", "removed_count": ctrl.clear_replay_markers()}
        return _rename_marker(ctrl, args)

    return bridge.invoke(_run)


def _handle_export_replay_excerpt(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    fmt = str(args.get("format", "csv")).strip().lower()
    if fmt not in {"csv", "mlg", "trc", "candump"}:
        raise ValidationError("format must be 'csv', 'mlg', 'trc', or 'candump'.")

    def _snapshot() -> tuple[
        Timeline, float, float, tuple[VirtualParam, ...], ChannelCatalog | None, Path
    ]:
        ctrl = bridge.controller()
        player = ctrl.player
        if player is None:
            raise McpToolError("No replay is currently loaded.")
        default_start, default_stop = player.region()
        start = default_start if args.get("start") is None else float(args["start"])
        stop = default_stop if args.get("end") is None else float(args["end"])
        if stop <= start:
            raise ValidationError("end must be strictly greater than start.")
        ws = bridge.workspace()
        out_dir = bridge.artifacts_dir() / "excerpts"
        return player.timeline, start, stop, ws.virtuals, ctrl.catalog, out_dir

    timeline, start, stop, virtuals, catalog, out_dir = bridge.invoke(_snapshot)
    suffix_map = {"csv": ".csv", "mlg": ".mlg", "trc": ".trc", "candump": ".log"}
    suffix = suffix_map[fmt]
    if fmt != "csv":
        expected_fmt = timeline.kind.lower()
        if fmt != expected_fmt:
            raise ValidationError(
                f"Active replay is {timeline.kind}; raw excerpt format must be "
                f"{expected_fmt!r} or 'csv'."
            )
        suffix = timeline.path.suffix or suffix
    raw_name = str(args.get("filename", "")).strip()
    if raw_name:
        stem = _safe_filename(Path(raw_name).stem, timeline.path.stem)
        output = _unique_timestamped_path(out_dir, stem, suffix)
    else:
        output = _unique_timestamped_path(
            out_dir, f"{timeline.path.stem}_{start:.1f}-{stop:.1f}s", suffix
        )

    try:
        saved = save_excerpt(
            timeline,
            start,
            stop,
            output,
            force=False,
            origin=start,
            virtuals=virtuals,
            catalog=catalog,
        )
    except ExcerptError as error:
        raise McpToolError(str(error)) from error
    return {
        "output_path": str(saved.output),
        "format": fmt,
        "records": int(saved.records),
        "duration_s": round(float(saved.duration), 6),
        "start_s": round(float(start), 6),
        "end_s": round(float(stop), 6),
    }


def register_write_replay_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register replay, recording, marker, and excerpt MCP tools."""
    registry.register(
        ToolSpec(
            name="control_replay",
            description=(
                "Open a log file for replay or control playback, seeking, speed, loop range, "
                "and acceleration timers."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "open",
                            "play",
                            "pause",
                            "toggle_play",
                            "seek",
                            "step",
                            "set_speed",
                            "set_loop",
                            "set_loop_in",
                            "set_loop_out",
                            "clear_loop",
                            "reset_accel",
                        ],
                    },
                    "path": {"type": "string"},
                    "can_id": {"type": ["integer", "string"]},
                    "paused": {"type": "boolean"},
                    "seek_s": {"type": "number"},
                    "seek_to_start": {"type": "boolean"},
                    "loop": {"type": "boolean"},
                    "position_s": {"type": "number"},
                    "delta_s": {"type": "number"},
                    "speed": {"type": "number"},
                    "enabled": {"type": "boolean"},
                    "loop_in": {"type": ["number", "null"]},
                    "loop_out": {"type": ["number", "null"]},
                    "ranges": {"type": "array", "items": {"type": "string"}},
                },
            },
            handler=lambda args: _handle_control_replay(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="control_recording",
            description=(
                "Start a new timestamped MLG/TRC capture, stop recording, or inspect recording "
                "status (never overwrites existing files)."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop", "status"]},
                    "filename_prefix": {"type": "string"},
                },
            },
            handler=lambda args: _handle_control_recording(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_markers",
            description=(
                "Add, rename, remove, or clear manual timeline markers (works during both replay "
                "via sidecar JSON and live recording; markers render on the replay scrubber and "
                "time plots)."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["add", "rename", "remove", "clear"]},
                    "label": {"type": "string"},
                    "time_s": {"type": "number"},
                    "new_label": {"type": "string"},
                    "markers": {
                        "type": "array",
                        "description": (
                            "Optional batch of {time_s, label} markers to add in replay."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "time_s": {"type": "number"},
                                "label": {"type": "string"},
                            },
                        },
                    },
                },
            },
            handler=lambda args: _handle_manage_markers(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="export_replay_excerpt",
            description=(
                "Export a time slice of the active replay to CSV, MLG, TRC, or candump inside "
                "the isolated MCP artifacts directory."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "format": {"type": "string", "enum": ["csv", "mlg", "trc", "candump"]},
                    "start": {"type": "number"},
                    "end": {"type": "number"},
                    "filename": {"type": "string"},
                },
            },
            handler=lambda args: _handle_export_replay_excerpt(bridge, args),
            read_only=False,
        )
    )
