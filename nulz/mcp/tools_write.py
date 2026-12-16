"""Mutating workbench, replay, recording, virtual, ROM, and UI MCP tools."""

from __future__ import annotations

import base64
import copy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
import mimetypes
from pathlib import Path
import re
from typing import Any
import uuid

from tools.can_dashboard import presets as dashboard_presets
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.channels import COLOR_MODES, is_valid_color_spec
from tools.can_dashboard.controller_types import default_recording_name
from tools.can_dashboard.excerpt import ExcerptError, save_excerpt
from tools.can_dashboard.extensions import default_widget_registry
from tools.can_dashboard.mcp.bridge import (
    RomEditConfirmationRequest,
    WorkbenchBridge,
)
from tools.can_dashboard.mcp.errors import (
    McpToolError,
    NotFoundError,
    SafetyDeniedError,
    ValidationError,
)
from tools.can_dashboard.mcp.protocol import ToolRegistry, ToolSpec
from tools.can_dashboard.replay import ReplayError, load_timeline
from tools.can_dashboard.rom import ops as rom_ops
from tools.can_dashboard.rom.checksums import verify_checksums as verify_rom_checksums
from tools.can_dashboard.rom.engine import MirrorParityError, RomSession
from tools.can_dashboard.virtuals import MAX_VIRTUAL_PARAMS, VirtualParam
from tools.can_dashboard.workspace import (
    GRID_COLS,
    MAX_PRESETS,
    MAX_TABS,
    MAX_WIDGETS_PER_TAB,
    SessionPreset,
    TabSpec,
    WidgetSpec,
    Workspace,
    find_free_rect,
    new_id,
)

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_UI_SETTINGS_KEYS: frozenset[str] = frozenset({
    "theme",
    "ui_rate",
    "record_trc",
    "show_fps_overlay",
    "health_footer_expanded",
    "dock_visibility",
    "color_mode",
    "channel_colors",
    "agent",
})
_ALLOWED_AGENT_UI_KEYS: frozenset[str] = frozenset({
    "rom_edit_policy",
    "auto_compact",
    "mcp_auto_start",
})


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = _SAFE_STEM_RE.sub("_", Path(name).name).strip("._")
    return cleaned or fallback


def _require_rom_session(bridge: WorkbenchBridge) -> RomSession:
    session = bridge.rom_session()
    if session is None:
        raise McpToolError("No ROM image is currently loaded.")
    return session


def _parse_cell_coords(raw: Any, rows: int, cols: int) -> list[tuple[int, int]]:
    if not isinstance(raw, list) or not raw:
        raise ValidationError("cells must be a non-empty list of [row, col] pairs.")
    out: list[tuple[int, int]] = []
    for item in raw:
        if (
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or type(item[0]) is not int
            or type(item[1]) is not int
        ):
            raise ValidationError(f"Invalid cell coordinate {item!r}; expected [row, col] integers.")
        r, c = item[0], item[1]
        if not (0 <= r < rows and 0 <= c < cols):
            raise ValidationError(
                f"Cell [{r}, {c}] out of bounds for table ({rows}x{cols})."
            )
        out.append((r, c))
    return out


def _require_strict_int(raw: Any, name: str) -> int:
    if type(raw) is not int:
        raise ValidationError(f"{name} must be an integer, got {raw!r}.")
    return raw


def _require_finite_num(raw: Any, name: str) -> float:
    if isinstance(raw, bool):
        raise ValidationError(f"{name} must be a finite number, not bool.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} must be a finite number, got {raw!r}.") from exc
    if not math.isfinite(val):
        raise ValidationError(f"{name} must be finite, got {raw!r}.")
    return val


def _unique_timestamped_path(directory: Path, prefix: str, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = _safe_filename(prefix, "telemetry")
    candidate = directory / f"{base}_{stamp}{suffix}"
    counter = 1
    while candidate.exists() or candidate.with_suffix(".trc").exists():
        candidate = directory / f"{base}_{stamp}_{counter}{suffix}"
        counter += 1
    return candidate


def _workspace_with_tab(
    ws: Workspace,
    tab_id: str,
    new_tab: TabSpec,
) -> Workspace:
    return replace(
        ws,
        tabs=tuple(new_tab if t.id == tab_id else t for t in ws.tabs),
    )


def register_write_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register all Phase 2 mutating tools (plus validate_virtual_formula and capture_workbench_image)."""

    # 1. control_replay
    def _control_replay(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        valid = {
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
        if action not in valid:
            raise ValidationError(f"action must be one of {sorted(valid)}")

        if action == "open":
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
            can_id_val = args.get("can_id")

            def _get_load_params() -> tuple[int, Path | None, Any]:
                if bridge.is_flashing_active():
                    raise McpToolError("Blocked while ECU flashing is active.")
                ctrl = bridge.controller()
                cid = int(ctrl.model.can_id) if can_id_val is None else int(
                    int(str(can_id_val), 0) if isinstance(can_id_val, str) else can_id_val
                )
                return cid, ctrl.schema, ctrl.base_catalog(
                    include_replay=False,
                    include_live_sessions=False,
                )

            can_id, schema, base_cat = bridge.invoke(_get_load_params)
            # Load timeline off the UI thread so large logs do not block Qt.
            try:
                timeline = load_timeline(
                    replay_path,
                    can_id,
                    schema_path=schema,
                    catalog=base_cat,
                )
            except ReplayError as error:
                raise McpToolError(str(error)) from error

            def _install() -> dict[str, Any]:
                if bridge.is_flashing_active():
                    raise McpToolError("Blocked while ECU flashing is active.")
                ctrl = bridge.controller()
                ctrl.stop_source()
                ctrl.stop_all_protocol_sessions()
                ctrl.new_model(can_id)
                ctrl.open_replay(timeline)
                player = ctrl.player
                if player is not None:
                    has_loop_bounds = (
                        args.get("loop_in") is not None
                        or args.get("loop_out") is not None
                    )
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
                    if ctrl._on_replay_controls is not None:
                        ctrl._on_replay_controls()
                return {
                    "action": "open",
                    "path": str(replay_path),
                    "kind": timeline.kind,
                    "duration_s": round(float(timeline.duration), 6),
                    "position_s": round(float(player.position), 6) if player else 0.0,
                    "playing": bool(player.playing) if player else False,
                    "loop": bool(player.loop) if player else False,
                    "loop_in": player.loop_in if player else None,
                    "loop_out": player.loop_out if player else None,
                }

            return bridge.invoke(_install)

        def _mutate() -> dict[str, Any]:
            ctrl = bridge.controller()
            if action == "reset_accel":
                names = args.get("ranges")
                ctrl.reset_acceleration(names if isinstance(names, list) else None)
                return {"action": "reset_accel", "ok": True}

            player = ctrl.player
            if player is None:
                raise McpToolError("No replay is currently loaded.")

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
                target = float(args["position_s"])
                ctrl.replay_seek(target, keep_recording=True)
            elif action == "step":
                delta = float(args.get("delta_s", 1.0))
                ctrl.replay_step(delta)
            elif action == "set_speed":
                if "speed" not in args:
                    raise ValidationError("speed is required for action='set_speed'.")
                speed = float(args["speed"])
                if not math.isfinite(speed) or speed <= 0.0 or speed > 32.0:
                    raise ValidationError("speed must be in (0, 32].")
                player.set_speed(speed, ctrl.clock.monotonic())
            elif action == "set_loop":
                enabled = bool(args.get("enabled", True if ("loop_in" in args or "loop_out" in args) else (not player.loop)))
                player.loop = enabled
                if "loop_in" in args:
                    player.loop_in = (
                        None if args["loop_in"] is None else max(0.0, min(player.duration, float(args["loop_in"])))
                    )
                if "loop_out" in args:
                    player.loop_out = (
                        None if args["loop_out"] is None else max(0.0, min(player.duration, float(args["loop_out"])))
                    )
                if (
                    player.loop_in is not None
                    and player.loop_out is not None
                    and player.loop_in > player.loop_out
                ):
                    player.loop_in, player.loop_out = player.loop_out, player.loop_in
                seek_to_start = bool(
                    args.get("seek_to_start", player.loop_in is not None)
                )
                if seek_to_start and player.loop_in is not None:
                    ctrl.replay_seek(player.loop_in, keep_recording=True)
                if ctrl._on_replay_controls is not None:
                    ctrl._on_replay_controls()
            elif action == "set_loop_in":
                if "position_s" in args and args["position_s"] is not None:
                    player.loop_in = max(0.0, min(player.duration, float(args["position_s"])))
                else:
                    player.set_loop_in()
                if ctrl._on_replay_controls is not None:
                    ctrl._on_replay_controls()
            elif action == "set_loop_out":
                if "position_s" in args and args["position_s"] is not None:
                    player.loop_out = max(0.0, min(player.duration, float(args["position_s"])))
                else:
                    player.set_loop_out()
                if ctrl._on_replay_controls is not None:
                    ctrl._on_replay_controls()
            elif action == "clear_loop":
                player.loop_in = None
                player.loop_out = None
                player.loop = False
                if ctrl._on_replay_controls is not None:
                    ctrl._on_replay_controls()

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

        return bridge.invoke(_mutate)

    # 2. control_recording
    def _control_recording(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        if action not in {"start", "stop", "status"}:
            raise ValidationError("action must be 'start', 'stop', or 'status'.")

        def _run() -> dict[str, Any]:
            ctrl = bridge.controller()
            if action == "status":
                return {
                    "recording": ctrl.recorder is not None,
                    "record_status": ctrl.record_status,
                    "raw_record_status": ctrl.raw_record_status,
                    "mlg_path": str(ctrl._live_mlg_path) if ctrl._live_mlg_path else None,
                    "trc_path": str(ctrl._live_trc_path) if ctrl._live_trc_path else None,
                    "elapsed_s": round(float(ctrl._last_recording_elapsed), 3),
                }
            if bridge.is_flashing_active():
                raise McpToolError("Blocked while ECU flashing is active.")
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
            # action == "start"
            if ctrl.recorder is not None:
                raise McpToolError("Recording is already active.")
            if ctrl.player is not None:
                raise McpToolError("Live recording cannot be started while replay is active.")
            if not ctrl.source_is_active():
                raise McpToolError("Connect a live or demo source before starting recording.")
            saved_dir = ctrl.settings.last_dirs.get("logs", "").strip()
            logs_dir = Path(saved_dir) if saved_dir else (bridge.artifacts_dir() / "logs")
            prefix = str(args.get("filename_prefix", "")).strip()
            if prefix:
                target = _unique_timestamped_path(logs_dir, prefix, ".mlg")
            else:
                default_name = default_recording_name(ctrl.clock)
                target = logs_dir / default_name
                if target.exists() or target.with_suffix(".trc").exists():
                    target = _unique_timestamped_path(logs_dir, target.stem, ".mlg")
            target.parent.mkdir(parents=True, exist_ok=True)
            # Never overwrite an existing capture file.
            if target.exists() or (ctrl.settings.record_trc and target.with_suffix(".trc").exists()):
                raise SafetyDeniedError(
                    f"Refusing to overwrite existing recording destination: {target}"
                )
            ok = ctrl.start_recording(target, force=False)
            if not ok:
                raise McpToolError(ctrl.record_status)
            return {
                "action": "start",
                "recording": True,
                "mlg_path": str(target),
                "trc_path": str(target.with_suffix(".trc")) if ctrl.settings.record_trc else None,
                "record_status": ctrl.record_status,
                "raw_record_status": ctrl.raw_record_status,
            }

        return bridge.invoke(_run)

    # 3. manage_markers
    def _manage_markers(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        if action not in {"add", "rename", "remove", "clear"}:
            raise ValidationError("action must be 'add', 'rename', 'remove', or 'clear'.")

        def _run() -> dict[str, Any]:
            ctrl = bridge.controller()
            if action == "add":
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
                            assert rec is not None
                            created.append({
                                "time_s": round(float(rec.time), 6),
                                "kind": rec.kind,
                                "label": rec.label,
                                "source": rec.source,
                            })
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
                    raise McpToolError(
                        "Cannot add marker: open a replay log or start live recording first."
                    )
                return {
                    "action": "add",
                    "marker": {
                        "time_s": round(float(rec.time), 6),
                        "kind": rec.kind,
                        "label": rec.label,
                        "source": rec.source,
                    },
                }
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
                removed_count = ctrl.clear_replay_markers()
                return {"action": "clear", "removed_count": removed_count}
            # action == "rename"
            new_label = str(args.get("new_label", "")).strip()
            if not new_label:
                raise ValidationError("new_label is required for action='rename'.")
            time_s = args.get("time_s")
            old_label = args.get("label")
            events = [ev for ev in ctrl.events() if ev.is_manual]
            target = None
            for ev in events:
                if time_s is not None and abs(ev.time - float(time_s)) <= 1e-3:
                    if old_label is None or ev.label == str(old_label) or ev.original_label == str(old_label):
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
            if ctrl._on_replay_controls is not None:
                ctrl._on_replay_controls()
            return {
                "action": "rename",
                "marker": {
                    "time_s": round(float(updated.time), 6),
                    "kind": updated.kind,
                    "label": updated.label,
                    "original_label": updated.original_label,
                },
            }

        return bridge.invoke(_run)

    # 4. export_replay_excerpt
    def _export_replay_excerpt(args: dict[str, Any]) -> dict[str, Any]:
        fmt = str(args.get("format", "csv")).strip().lower()
        if fmt not in {"csv", "mlg", "trc", "candump"}:
            raise ValidationError("format must be 'csv', 'mlg', 'trc', or 'candump'.")

        def _snapshot_for_export():
            ctrl = bridge.controller()
            player = ctrl.player
            if player is None:
                raise McpToolError("No replay is currently loaded.")
            timeline = player.timeline
            default_start, default_stop = player.region()
            start = default_start if args.get("start") is None else float(args["start"])
            stop = default_stop if args.get("end") is None else float(args["end"])
            if stop <= start:
                raise ValidationError("end must be strictly greater than start.")
            ws = bridge.workspace()
            out_dir = bridge.artifacts_dir() / "excerpts"
            return (
                timeline,
                start,
                stop,
                ws.virtuals,
                ctrl.schema,
                out_dir,
            )

        timeline, start, stop, virtuals, schema, out_dir = bridge.invoke(
            _snapshot_for_export
        )
        suffix_map = {
            "csv": ".csv",
            "mlg": ".mlg",
            "trc": ".trc",
            "candump": ".log",
        }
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
                schema_path=schema,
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

    # 5. validate_virtual_formula (read-only)
    def _validate_virtual_formula(args: dict[str, Any]) -> dict[str, Any]:
        formula = str(args.get("formula", "")).strip()
        if not formula:
            raise ValidationError("formula is required.")
        alias = str(args.get("alias", "")).strip()

        def _run() -> dict[str, Any]:
            ctrl = bridge.controller()
            engine = ctrl.virtual_engine
            if engine is None:
                raise McpToolError("Channel catalog / virtual engine is not initialized.")
            self_key = f"fx:{alias}" if alias else None
            val = engine.validate_candidate(formula, self_key=self_key)
            return {
                "ok": bool(val.ok),
                "dependencies": list(val.dependencies),
                "error": val.error or None,
            }

        return bridge.invoke(_run)

    # 6. manage_virtual
    def _manage_virtual(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        if action not in {"create", "update", "delete"}:
            raise ValidationError("action must be 'create', 'update', or 'delete'.")

        def _run() -> dict[str, Any]:
            ctrl = bridge.controller()
            ws = bridge.workspace()
            engine = ctrl.virtual_engine
            if engine is None:
                raise McpToolError("Virtual engine is not initialized.")
            existing = list(ws.virtuals)

            if action == "delete":
                target_id = str(args.get("id", "")).strip()
                target_key = str(args.get("key", "")).strip()
                target_alias = str(args.get("alias", "")).strip()
                kept = [
                    vp
                    for vp in existing
                    if not (
                        (target_id and vp.id == target_id)
                        or (target_key and vp.key == target_key)
                        or (target_alias and vp.effective_alias == target_alias)
                    )
                ]
                if len(kept) == len(existing):
                    raise McpToolError("Virtual parameter not found.")
                bridge.commit_workspace(
                    replace(ws, virtuals=tuple(kept)),
                    notice="Removed virtual parameter",
                )
                return {"action": "delete", "remaining": len(kept)}

            # create or update
            if action == "create" and len(existing) >= MAX_VIRTUAL_PARAMS:
                raise ValidationError(f"Maximum of {MAX_VIRTUAL_PARAMS} virtual parameters reached.")
            payload = {
                "id": args.get("id"),
                "name": args.get("name"),
                "alias": args.get("alias", ""),
                "formula": args.get("formula"),
                "unit": args.get("unit", ""),
                "digits": int(args.get("digits", 2)),
                "description": args.get("description", ""),
            }
            if action == "update":
                match_idx = -1
                target_id = str(args.get("id", "")).strip()
                target_key = str(args.get("key", "")).strip()
                for idx, vp in enumerate(existing):
                    if (target_id and vp.id == target_id) or (target_key and vp.key == target_key):
                        match_idx = idx
                        break
                if match_idx < 0:
                    raise McpToolError("Virtual parameter to update was not found.")
                prev = existing[match_idx]
                payload["id"] = prev.id
                if payload["name"] is None:
                    payload["name"] = prev.name
                if payload["formula"] is None:
                    payload["formula"] = prev.formula
                if "alias" not in args:
                    payload["alias"] = prev.alias
                if "unit" not in args:
                    payload["unit"] = prev.unit
                if "digits" not in args:
                    payload["digits"] = prev.digits
                if "description" not in args:
                    payload["description"] = prev.description

            try:
                vp = VirtualParam.from_dict(payload)
            except ValueError as error:
                raise ValidationError(str(error)) from error

            validation = engine.validate_candidate(vp.formula, self_key=vp.key)
            if not validation.ok:
                raise ValidationError(f"Invalid virtual formula: {validation.error}")

            if action == "create":
                if any(item.key == vp.key or item.id == vp.id for item in existing):
                    raise ValidationError(
                        f"Virtual parameter with key {vp.key!r} or id {vp.id!r} already exists."
                    )
                next_virtuals = (*existing, vp)
            else:
                next_virtuals = tuple(
                    vp if item.id == vp.id else item for item in existing
                )

            bridge.commit_workspace(
                replace(ws, virtuals=next_virtuals),
                notice=f"{'Created' if action == 'create' else 'Updated'} virtual {vp.key}",
            )
            return {
                "action": action,
                "virtual": vp.to_dict(),
                "key": vp.key,
                "dependencies": list(validation.dependencies),
            }

        return bridge.invoke(_run)

    # 7. open_rom_session
    def _open_rom_session(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "open")).strip()
        if action not in {"open", "load_compare", "clear_compare", "load_defs"}:
            raise ValidationError(
                "action must be 'open', 'load_compare', 'clear_compare', or 'load_defs'."
            )

        def _run() -> dict[str, Any]:
            if action == "clear_compare":
                bridge.clear_compare_rom()
                return {"action": "clear_compare", "ok": True}
            raw_path = str(args.get("path", "")).strip()
            if not raw_path or "\x00" in raw_path:
                raise ValidationError(f"path is required for action={action!r}.")
            try:
                target = Path(raw_path).expanduser().resolve()
                target_exists = target.exists()
                target_is_file = target.is_file()
            except OSError as exc:
                raise ValidationError(f"Invalid path: {exc}") from exc
            if action == "load_defs":
                if not target_exists:
                    raise McpToolError(f"Definition source not found: {target}")
                try:
                    pack = bridge.load_definition_pack(target)
                except (ValueError, FileNotFoundError, OSError) as exc:
                    raise ValidationError(str(exc)) from exc
                return {
                    "action": "load_defs",
                    "path": str(target),
                    "rom_count": len(pack.roms),
                }
            if not target_is_file:
                raise McpToolError(f"File not found: {target}")
            if action == "load_compare":
                try:
                    notes = bridge.load_compare_rom(target)
                except (ValueError, FileNotFoundError, OSError) as exc:
                    raise ValidationError(str(exc)) from exc
                return {
                    "action": "load_compare",
                    "path": str(target),
                    "notes": list(notes),
                }
            defs_raw = str(args.get("defs_path", "")).strip()
            if "\x00" in defs_raw:
                raise ValidationError("defs_path contains invalid characters.")
            defs_path = Path(defs_raw).expanduser().resolve() if defs_raw else None
            try:
                session = bridge.open_rom(target, defs_path=defs_path)
            except (ValueError, FileNotFoundError, OSError) as exc:
                raise ValidationError(str(exc)) from exc
            rid = session.definition.rom_id
            return {
                "action": "open",
                "path": str(target),
                "rom_id": rid.xmlid,
                "model": rid.model,
                "submodel": rid.submodel,
                "memmodel": rid.memmodel,
                "table_count": len(session.definition.tables),
                "revision": session.revision,
                "warnings": list(session.warnings),
            }

        return bridge.invoke(_run)

    # 8. edit_rom_cells (in-memory only; never writes .bin to disk)
    def _edit_rom_cells(args: dict[str, Any]) -> dict[str, Any]:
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

        valid_ops = {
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
        if op not in valid_ops:
            raise ValidationError(f"op must be one of {sorted(valid_ops)}")

        def _safe_num(val: Any) -> Any:
            if isinstance(val, float) and not math.isfinite(val):
                return None
            return val

        def _compute_preview(session: RomSession) -> tuple[str, list[tuple[int, int]], list[dict[str, Any]]]:
            try:
                tbl = session.table(table_id)
            except KeyError as error:
                raise McpToolError(f"Unknown ROM table_id: {table_id!r}") from error

            numeric_ops = {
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
            if op in numeric_ops:
                if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
                    hint = (
                        "use op='set_switch'"
                        if tbl.is_switch
                        else ("use op='set_bitwise'" if tbl.is_bitwise else "bloblist storage is not numerically editable")
                    )
                    raise ValidationError(
                        f"Operation {op!r} is not supported on {tbl.type} table {tbl.name!r} ({hint})."
                    )
                tbl_scaling = session.active_scaling(table_id)
                if not tbl_scaling.is_writable:
                    raise ValidationError(
                        f"Table {tbl.name!r} scaling ({tbl_scaling.units}) has no inverse expression and is read-only."
                    )

            if op == "set_cells":
                raw_updates = args.get("updates")
                if not isinstance(raw_updates, list) or not raw_updates:
                    raise ValidationError("updates must be a non-empty list of {row, col, value}.")
                tbl_scaling = session.active_scaling(table_id)
                coords: list[tuple[int, int]] = []
                preview: list[dict[str, Any]] = []
                for item in raw_updates:
                    if not isinstance(item, dict) or "row" not in item or "col" not in item or "value" not in item:
                        raise ValidationError("Each update entry must be an object with {row, col, value}.")
                    r = _require_strict_int(item["row"], "update.row")
                    c = _require_strict_int(item["col"], "update.col")
                    if not (0 <= r < tbl.rows and 0 <= c < tbl.cols):
                        raise ValidationError(f"Cell [{r}, {c}] out of bounds ({tbl.rows}x{tbl.cols}).")
                    after = _require_finite_num(item["value"], f"Cell [{r}, {c}] value")
                    try:
                        raw_check = tbl_scaling.eng_to_raw(after)
                        if not math.isfinite(raw_check):
                            raise ValueError("non-finite raw value")
                    except (ValueError, ZeroDivisionError, OverflowError) as exc:
                        raise ValidationError(f"Cell [{r}, {c}] value cannot be encoded: {exc}") from exc
                    before = _safe_num(session.read_cell(table_id, r, c))
                    coords.append((r, c))
                    if len(preview) < 64:
                        preview.append({"row": r, "col": c, "before": before, "after": after})
                return tbl.name, coords, preview

            if op == "pclink_math":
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
                    raise ValidationError(
                        f"Table {tbl.name!r} scaling ({tbl_scaling.units}) is read-only."
                    )
                try:
                    prev_map = rom_ops.preview_pclink_math(session, table_id, cells, expr)
                    for _coord, (_b, after_v) in prev_map.items():
                        if math.isfinite(after_v):
                            raw_chk = tbl_scaling.eng_to_raw(after_v)
                            if not math.isfinite(raw_chk):
                                raise ValueError("non-finite raw value")
                except (ValueError, ZeroDivisionError, IndexError, OverflowError) as error:
                    raise ValidationError(str(error)) from error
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
                return tbl.name, coords, preview

            if op == "fill":
                if "value" not in args:
                    raise ValidationError("value is required for op='fill'.")
                val = _require_finite_num(args["value"], "fill value")
                tbl_scaling = session.active_scaling(table_id)
                try:
                    raw_check = tbl_scaling.eng_to_raw(val)
                    if not math.isfinite(raw_check):
                        raise ValueError("non-finite raw value")
                except (ValueError, ZeroDivisionError, OverflowError) as exc:
                    raise ValidationError(f"fill value cannot be encoded: {exc}") from exc
                cells = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
                preview = [
                    {
                        "row": r,
                        "col": c,
                        "before": _safe_num(session.read_cell(table_id, r, c)),
                        "after": val,
                    }
                    for r, c in cells[:64]
                ]
                return tbl.name, cells, preview

            if op == "nudge":
                cells = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
                steps = _require_strict_int(args.get("steps", 1), "steps")
                coarse = bool(args.get("coarse", False))
                scaling = session.active_scaling(table_id)
                if not scaling.is_writable:
                    raise ValidationError(
                        f"Table {tbl.name!r} scaling ({scaling.units}) is read-only."
                    )
                step_val = scaling.coarse_step() if coarse else scaling.fine_step()
                try:
                    delta = step_val * float(steps)
                    if not math.isfinite(delta):
                        raise ValueError("nudge delta is non-finite")
                except (OverflowError, ValueError) as exc:
                    raise ValidationError(f"steps out of range: {exc}") from exc
                preview = []
                for r, c in cells:
                    try:
                        cur = session.read_cell(table_id, r, c)
                        after = cur + delta
                        if math.isfinite(after):
                            raw_chk = scaling.eng_to_raw(after)
                            if not math.isfinite(raw_chk):
                                raise ValueError("non-finite raw value")
                    except (IndexError, ValueError, ZeroDivisionError, OverflowError) as exc:
                        raise ValidationError(str(exc)) from exc
                    if len(preview) < 64:
                        preview.append(
                            {
                                "row": r,
                                "col": c,
                                "before": _safe_num(cur),
                                "after": _safe_num(after),
                            }
                        )
                return tbl.name, cells, preview

            if op in {
                "interpolate_h",
                "interpolate_v",
                "interpolate_2d",
                "extrapolate_h",
                "extrapolate_v",
                "smooth",
            }:
                cells = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
                preview = [
                    {"row": r, "col": c, "before": _safe_num(session.read_cell(table_id, r, c))}
                    for r, c in cells[:64]
                ]
                return tbl.name, cells, preview

            if op == "edit_axis":
                axis = str(args.get("axis", "")).strip().lower()
                if axis not in {"x", "y"}:
                    raise ValidationError("axis must be 'x' or 'y'.")
                ax_def = tbl.x_axis if axis == "x" else tbl.y_axis
                if ax_def is None or not ax_def.is_editable:
                    raise ValidationError(f"Table {tbl.name!r} {axis}-axis is not editable in ROM.")
                ax_scaling = session.active_axis_scaling(table_id, axis)  # type: ignore[arg-type]
                if not ax_scaling.is_writable:
                    raise ValidationError(
                        f"Table {tbl.name!r} {axis}-axis scaling ({ax_scaling.units}) is read-only."
                    )
                raw_updates = args.get("updates")
                if not isinstance(raw_updates, list) or not raw_updates:
                    raise ValidationError("updates must be a non-empty list of {index, value}.")
                cur_axis = session.read_axis_values(table_id, axis)  # type: ignore[arg-type]
                preview = []
                for item in raw_updates:
                    if not isinstance(item, dict) or "index" not in item or "value" not in item:
                        raise ValidationError("Each axis update entry must be an object with {index, value}.")
                    idx = _require_strict_int(item["index"], "axis update index")
                    if not (0 <= idx < len(cur_axis)):
                        raise ValidationError(f"axis index {idx} out of range 0..{len(cur_axis) - 1}.")
                    after = _require_finite_num(item["value"], f"axis index {idx} value")
                    try:
                        raw_check = ax_scaling.eng_to_raw(after)
                        if not math.isfinite(raw_check):
                            raise ValueError("non-finite raw value")
                    except (ValueError, ZeroDivisionError, OverflowError) as exc:
                        raise ValidationError(f"axis index {idx} value cannot be encoded: {exc}") from exc
                    if len(preview) < 64:
                        preview.append({"axis": axis, "index": idx, "before": _safe_num(cur_axis[idx]), "after": after})
                return tbl.name, [], preview, len(raw_updates)

            if op == "interpolate_axis":
                axis = str(args.get("axis", "")).strip().lower()
                if axis not in {"x", "y"}:
                    raise ValidationError("axis must be 'x' or 'y'.")
                ax_def = tbl.x_axis if axis == "x" else tbl.y_axis
                if ax_def is None or not ax_def.is_editable:
                    raise ValidationError(f"Table {tbl.name!r} {axis}-axis is not editable in ROM.")
                ax_scaling = session.active_axis_scaling(table_id, axis)  # type: ignore[arg-type]
                if not ax_scaling.is_writable:
                    raise ValidationError(
                        f"Table {tbl.name!r} {axis}-axis scaling ({ax_scaling.units}) is read-only."
                    )
                indices = args.get("indices")
                if not isinstance(indices, list) or len(indices) < 3:
                    raise ValidationError("indices must contain at least 3 axis indices.")
                cur_axis = session.read_axis_values(table_id, axis)  # type: ignore[arg-type]
                parsed_idx = [_require_strict_int(i, "axis index") for i in indices]
                uniq_sorted = sorted(set(parsed_idx))
                if len(uniq_sorted) < 3:
                    raise ValidationError("indices must contain at least 3 distinct axis indices.")
                i0, i1 = uniq_sorted[0], uniq_sorted[-1]
                if i0 < 0 or i1 >= len(cur_axis):
                    raise ValidationError(
                        f"axis indices [{i0}..{i1}] out of range 0..{len(cur_axis) - 1}."
                    )
                v0 = float(cur_axis[i0])
                v1 = float(cur_axis[i1])
                if not (math.isfinite(v0) and math.isfinite(v1)):
                    raise ValidationError("axis interpolation endpoints must be finite.")
                preview = []
                for idx in uniq_sorted[1:-1]:
                    t = (idx - i0) / (i1 - i0)
                    after = v0 + t * (v1 - v0)
                    try:
                        raw_chk = ax_scaling.eng_to_raw(after)
                        if not math.isfinite(raw_chk):
                            raise ValueError("non-finite raw value")
                    except (ValueError, ZeroDivisionError, OverflowError) as exc:
                        raise ValidationError(
                            f"interpolated axis index {idx} cannot be encoded: {exc}"
                        ) from exc
                    if len(preview) < 64:
                        preview.append(
                            {
                                "axis": axis,
                                "index": idx,
                                "before": _safe_num(cur_axis[idx]),
                                "after": _safe_num(after),
                            }
                        )
                return tbl.name, [], preview, len(uniq_sorted) - 2

            if op == "set_switch":
                if not tbl.is_switch or not tbl.states:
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
                return tbl.name, [(0, 0)], [{"before": cur_name, "after": state_name}]

            if op == "set_bitwise":
                if not tbl.is_bitwise or not tbl.bits:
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
                return (
                    tbl.name,
                    [(0, 0)],
                    [{"bit": bit_name, "before": cur_bits.get(bit_name), "after": args["enabled"]}],
                )

            raise ValidationError(f"Unsupported op: {op!r}")

        def _prepare() -> tuple[RomSession, str, int, str, list[tuple[int, int]], list[dict[str, Any]], int]:
            session = _require_rom_session(bridge)
            if session.revision != expected_revision:
                raise McpToolError(
                    f"ROM revision conflict: expected {expected_revision}, "
                    f"current revision is {session.revision}. Re-read the table and retry."
                )
            try:
                res = _compute_preview(session)
                if len(res) == 4:
                    tbl_name, coords, preview, target_count = res
                else:
                    tbl_name, coords, preview = res
                    target_count = len(coords)
            except (IndexError, OverflowError) as exc:
                raise ValidationError(str(exc)) from exc
            policy = bridge.controller().settings.agent.rom_edit_policy
            return session, tbl_name, session.revision, policy, coords, preview, target_count

        prepared_session, tbl_name, cur_rev, policy, coords, preview, target_count = bridge.invoke(_prepare)

        if dry_run:
            return {
                "dry_run": True,
                "applied": False,
                "table_id": table_id,
                "table_name": tbl_name,
                "op": op,
                "revision": cur_rev,
                "target_cells": target_count,
                "preview": preview,
                "rationale": rationale,
            }

        if policy == "confirm":
            confirm_req = RomEditConfirmationRequest(
                table_id=table_id,
                table_name=tbl_name,
                op=op,
                rationale=rationale,
                changed_cells=max(1, target_count),
                preview=tuple(preview[:32]),
            )
            ok_confirm = bridge.invoke(
                lambda: bridge.confirm_rom_edit(confirm_req), timeout_s=300.0
            )
            if not ok_confirm:
                return {
                    "applied": False,
                    "approved": False,
                    "table_id": table_id,
                    "table_name": tbl_name,
                    "reason": "ROM edit denied by operator (rom_edit_policy='confirm').",
                }

        def _apply() -> dict[str, Any]:
            session = _require_rom_session(bridge)
            if session is not prepared_session:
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
            changed = False
            affected_cells: list[tuple[int, int]] = list(coords)
            try:
                if op == "set_cells":
                    updates = {
                        (int(item["row"]), int(item["col"])): float(item["value"])
                        for item in args["updates"]
                    }
                    changed = session.write_table_cells(
                        table_id, updates, label=f"MCP: {rationale[:60]}"
                    )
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
                elif op == "interpolate_h":
                    changed = rom_ops.interpolate_horizontal(session, table_id, coords)
                elif op == "interpolate_v":
                    changed = rom_ops.interpolate_vertical(session, table_id, coords)
                elif op == "interpolate_2d":
                    changed = rom_ops.interpolate_2d(session, table_id, coords)
                elif op == "extrapolate_h":
                    changed = rom_ops.extrapolate_horizontal(session, table_id, coords)
                elif op == "extrapolate_v":
                    changed = rom_ops.extrapolate_vertical(session, table_id, coords)
                elif op == "smooth":
                    changed = rom_ops.smooth_selection(session, table_id, coords)
                elif op == "edit_axis":
                    axis = str(args["axis"]).strip().lower()
                    updates_ax = {int(item["index"]): float(item["value"]) for item in args["updates"]}
                    changed = session.write_axis_values(
                        table_id, axis, updates_ax, label=f"MCP: {rationale[:60]}"  # type: ignore[arg-type]
                    )
                elif op == "interpolate_axis":
                    axis = str(args["axis"]).strip().lower()
                    indices = [int(i) for i in args["indices"]]
                    changed = rom_ops.interpolate_axis(session, table_id, axis, indices)  # type: ignore[arg-type]
                elif op == "set_switch":
                    changed = session.write_switch_state(table_id, str(args["state_name"]).strip())
                elif op == "set_bitwise":
                    changed = session.write_bitwise_bit(
                        table_id, str(args["bit_name"]).strip(), bool(args["enabled"])
                    )
            except (KeyError, IndexError, ValueError, ZeroDivisionError, OverflowError) as error:
                raise McpToolError(str(error)) from error

            if changed:
                bridge.notify_rom_edited(
                    summary=f"ROM edited: {tbl.name} ({op})",
                    table_id=table_id,
                    cells=affected_cells,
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
                "preview": preview,
            }

        return bridge.invoke(_apply)

    # 9. rom_history_action
    def _rom_history_action(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        valid = {
            "undo",
            "redo",
            "undo_short_term",
            "revert_cells",
            "revert_table",
            "revert_all",
            "resync_mirrors",
        }
        if action not in valid:
            raise ValidationError(f"action must be one of {sorted(valid)}")

        def _run() -> dict[str, Any]:
            session = _require_rom_session(bridge)
            table_id = str(args.get("table_id", "")).strip() or None
            changed = False
            tx_label: str | None = None
            try:
                if action == "undo":
                    tx = session.undo()
                    changed = tx is not None
                    tx_label = tx.label if tx is not None else None
                elif action == "redo":
                    tx = session.redo()
                    changed = tx is not None
                    tx_label = tx.label if tx is not None else None
                elif action == "undo_short_term":
                    if not table_id:
                        raise ValidationError("table_id is required for action='undo_short_term'.")
                    changed = session.undo_short_term(table_id)
                elif action == "revert_cells":
                    if not table_id:
                        raise ValidationError("table_id is required for action='revert_cells'.")
                    tbl = session.table(table_id)
                    if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
                        raise ValidationError(
                            f"Use action='revert_table' for {tbl.type} table {tbl.name!r}."
                        )
                    coords = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
                    changed = session.revert_selection(table_id, coords)
                elif action == "revert_table":
                    if not table_id:
                        raise ValidationError("table_id is required for action='revert_table'.")
                    changed = session.revert_table(table_id)
                elif action == "revert_all":
                    changed = session.revert_all()
                elif action == "resync_mirrors":
                    synced = session.resync_mirrors(table_id=table_id)
                    changed = synced > 0
                    tx_label = f"Resynced {synced} mirrored region(s)" if synced else None
            except KeyError as exc:
                raise NotFoundError(f"Unknown ROM table_id: {table_id!r}") from exc
            except (IndexError, ValueError) as exc:
                raise ValidationError(str(exc)) from exc

            if changed:
                bridge.notify_rom_edited(
                    summary=f"ROM {action}" + (f": {tx_label}" if tx_label else ""),
                    table_id=table_id,
                    can_undo=session.can_undo,
                )
            return {
                "action": action,
                "changed": bool(changed),
                "transaction_label": tx_label,
                "revision": session.revision,
                "undo_depth": int(session.undo_depth),
                "redo_depth": int(session.redo_depth),
                "total_modified_cells": int(session.total_modified_cells()),
                "mirror_mismatches": len(session.check_mirror_parity(source="current")),
            }

        return bridge.invoke(_run)

    # 9b. export_rom_bin
    def _export_rom_bin(args: dict[str, Any]) -> dict[str, Any]:
        raw_out = str(args.get("output_path") or "").strip()
        raw_recalc = args.get("recalculate_checksums", True)
        raw_overwrite = args.get("overwrite", False)
        if not isinstance(raw_recalc, bool):
            raise ValidationError("recalculate_checksums must be a boolean.")
        if not isinstance(raw_overwrite, bool):
            raise ValidationError("overwrite must be a boolean.")
        recalc = raw_recalc
        overwrite = raw_overwrite
        rationale = str(args.get("rationale") or "").strip()

        def _run() -> dict[str, Any]:
            session = _require_rom_session(bridge)
            src_path = session.source_path
            if raw_out:
                if "\x00" in raw_out:
                    raise ValidationError("output_path contains invalid characters.")
                candidate = Path(raw_out).expanduser()
                if not candidate.name:
                    raise ValidationError(f"output_path {raw_out!r} must include a filename.")
                if not candidate.is_absolute():
                    base_dir = src_path.parent if src_path is not None else Path.cwd()
                    candidate = base_dir / candidate
                if candidate.exists() and candidate.is_dir():
                    raise ValidationError(f"Target path {str(candidate.resolve())!r} is a directory.")
                matches_source = src_path is not None and candidate.resolve() == src_path.resolve()
                if not matches_source and candidate.suffix.lower() not in {".bin", ".rom", ".ori"}:
                    candidate = candidate.with_name(candidate.name + ".bin")
            else:
                base_dir = src_path.parent if src_path is not None else Path.cwd()
                stem = src_path.stem if src_path is not None else session.definition.rom_id.xmlid
                candidate = base_dir / f"{stem}-edited-rev{session.revision}.bin"
            dest = candidate.resolve()
            if dest.exists() and dest.is_dir():
                raise ValidationError(f"Target path {str(dest)!r} is a directory.")

            if dest.exists() and not overwrite:
                is_src = src_path is not None and dest == src_path.resolve()
                hint = (
                    "Refusing to overwrite the currently loaded source ROM without overwrite=True. "
                    if is_src
                    else f"Target file {str(dest)!r} already exists. "
                )
                raise ValidationError(
                    hint + "Specify a new output_path or pass overwrite=True."
                )

            from tools.can_dashboard.rom.checksums import ChecksumError

            is_saving_in_place = src_path is not None and dest == src_path.resolve()
            try:
                if is_saving_in_place:
                    written = session.save_as(dest, recalculate_checksums=recalc)
                else:
                    written = session.export_file(dest, recalculate_checksums=recalc)
            except MirrorParityError as error:
                raise ValidationError(
                    f"{error} Call rom_history_action(action='resync_mirrors') before exporting."
                ) from error
            except (ChecksumError, OSError, ValueError) as error:
                raise ValidationError(str(error)) from error
            payload = written.read_bytes()
            sha256_hex = hashlib.sha256(payload).hexdigest()
            md5_hex = hashlib.md5(payload).hexdigest()
            provider = session.checksum_provider
            layout = session.definition.checksum_layout
            has_checksum_backend = provider is not None or layout is not None
            ck_info: dict[str, Any] | None = None
            if has_checksum_backend:
                try:
                    if provider is not None:
                        report = provider.verify(payload, session.definition)
                    else:
                        assert layout is not None
                        report = verify_rom_checksums(payload, layout)
                    ck_info = {
                        "layout": report.layout_key,
                        "provider": report.provider_id,
                        "valid": bool(report.valid),
                        "domains": [
                            {
                                "key": d.key,
                                "kind": d.kind,
                                "stored": f"0x{d.stored:X}",
                                "calculated": f"0x{d.calculated:X}",
                                "valid": bool(d.valid),
                                "retained": bool(d.retained),
                            }
                            for d in report.domains
                        ],
                    }
                except ChecksumError as error:
                    fallback_layout = (
                        layout.key
                        if layout is not None
                        else (
                            f"{session.definition.rom_id.xmlid}:{provider.provider_id}"
                            if provider is not None
                            else None
                        )
                    )
                    ck_info = {
                        "layout": fallback_layout,
                        "provider": provider.provider_id if provider is not None else None,
                        "valid": False,
                        "error": str(error),
                        "domains": [],
                    }

            did_recalc = bool(recalc and has_checksum_backend)
            ck_verified = bool(did_recalc and ck_info is not None and ck_info.get("valid") is True)
            if ck_verified:
                summary_txt = f"Exported verified ROM · {written.name}"
                note = "ROM image written atomically with verified checksums. Qualify with make preflash before flashing to an ECU."
            elif did_recalc:
                summary_txt = f"Exported ROM (checksum verification failed) · {written.name}"
                note = "ROM image written atomically, but post-write checksum verification failed. Do not flash without inspecting checksums."
            elif has_checksum_backend:
                summary_txt = f"Exported ROM (checksums not recalculated) · {written.name}"
                note = "ROM image written atomically without checksum recalculation (recalculate_checksums=False)."
            else:
                summary_txt = f"Exported ROM (checksums not recalculated) · {written.name}"
                note = "ROM image written atomically without checksum recalculation (no checksum provider bound for this definition)."
            bridge.notify_rom_exported(written, summary=summary_txt)
            return {
                "exported": True,
                "path": str(written),
                "filename": written.name,
                "size_bytes": len(payload),
                "sha256": sha256_hex,
                "md5": md5_hex,
                "xmlid": session.definition.rom_id.xmlid,
                "revision": int(session.revision),
                "modified_cells": int(session.total_modified_cells()),
                "modified_bytes": int(session.modified_byte_count()),
                "checksums_recalculated": did_recalc,
                "checksums": ck_info,
                "rationale": rationale,
                "note": note,
            }

        return bridge.invoke(_run)

    # 10. configure_rom_tracker
    def _configure_rom_tracker(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        valid = {
            "watch",
            "unwatch",
            "bind_axes",
            "set_trail_length",
            "set_hit_mode",
            "reset",
            "set_compare_view",
        }
        if action not in valid:
            raise ValidationError(f"action must be one of {sorted(valid)}")

        def _run() -> dict[str, Any]:
            if action == "set_compare_view":
                mode = str(args.get("mode", "")).strip()
                if mode not in {"current", "compare", "delta", "pct_diff"}:
                    raise ValidationError("mode must be 'current', 'compare', 'delta', or 'pct_diff'.")
                bridge.set_rom_compare_view(mode)
                return {"action": action, "compare_view": mode}

            tracker = bridge.rom_tracker()
            if tracker is None:
                raise McpToolError("ROM live tracker is unavailable.")
            table_id = str(args.get("table_id", "")).strip() or None

            if action == "watch":
                if not table_id:
                    raise ValidationError("table_id is required for action='watch'.")
                try:
                    tracker.watch_table(table_id)
                except KeyError as exc:
                    raise NotFoundError(f"Unknown ROM table_id: {table_id!r}") from exc
                return {"action": action, "tracked_tables": list(tracker.tracked_table_ids())}
            if action == "unwatch":
                if not table_id:
                    raise ValidationError("table_id is required for action='unwatch'.")
                tracker.unwatch_table(table_id)
                return {"action": action, "tracked_tables": list(tracker.tracked_table_ids())}
            if action == "bind_axes":
                if not table_id:
                    raise ValidationError("table_id is required for action='bind_axes'.")
                binding = tracker.set_binding(
                    table_id,
                    x_channel=args.get("x_channel"),
                    y_channel=args.get("y_channel"),
                    overlay_channel=args.get("overlay_channel"),
                    keep_unset=bool(args.get("keep_unset", True)),
                )
                return {
                    "action": action,
                    "table_id": table_id,
                    "binding": {
                        "x_channel": binding.x_channel,
                        "y_channel": binding.y_channel,
                        "overlay_channel": binding.overlay_channel,
                    },
                }
            if action == "set_trail_length":
                length = int(args.get("trail_length", 24))
                tracker.set_trail_length(length)
                return {"action": action, "trail_length": tracker.trail_length}
            if action == "set_hit_mode":
                mode = str(args.get("hit_mode", "cadence")).strip()
                if mode not in {"cadence", "on_entry"}:
                    raise ValidationError("hit_mode must be 'cadence' or 'on_entry'.")
                interval = args.get("interval_s")
                parsed_interval = (
                    None
                    if interval is None
                    else _require_finite_num(interval, "interval_s")
                )
                if parsed_interval is not None and parsed_interval < 0:
                    raise ValidationError("interval_s must be >= 0.")
                tracker.set_hit_mode(
                    mode,  # type: ignore[arg-type]
                    interval_s=parsed_interval,
                )
                return {"action": action, "hit_mode": tracker.hit_mode}
            # reset
            scope = str(args.get("scope", "all")).strip()
            if scope not in {"trail", "hits", "all"}:
                raise ValidationError("scope must be 'trail', 'hits', or 'all'.")
            tracker.reset(table_id=table_id, scope=scope)  # type: ignore[arg-type]
            return {"action": action, "table_id": table_id, "scope": scope}

        return bridge.invoke(_run)

    def _validate_workspace_or_raise(ws: Workspace) -> Workspace:
        try:
            return Workspace.from_dict(ws.to_dict())
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    # 11. manage_tabs
    def _manage_tabs(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        valid = {"create", "select", "rename", "duplicate", "delete", "reorder"}
        if action not in valid:
            raise ValidationError(f"action must be one of {sorted(valid)}")

        def _run() -> dict[str, Any]:
            ws = bridge.workspace()
            tab_id = str(args.get("tab_id", "")).strip()

            if action == "create":
                if len(ws.tabs) >= MAX_TABS:
                    raise ValidationError(f"Maximum of {MAX_TABS} tabs reached.")
                name = str(args.get("name", "")).strip() or f"Tab {len(ws.tabs) + 1}"
                tid = new_id("tab")
                tab = TabSpec(id=tid, name=name, widgets=())
                next_ws = _validate_workspace_or_raise(
                    replace(ws, tabs=(*ws.tabs, tab), active_tab_id=tid)
                )
                bridge.commit_workspace(next_ws, notice=f"Created tab · {name}")
                return {"action": "create", "tab_id": tid, "name": name}

            target = next((t for t in ws.tabs if t.id == tab_id), None)
            if target is None:
                raise McpToolError(f"Unknown tab_id: {tab_id!r}")

            if action == "select":
                bridge.commit_workspace(replace(ws, active_tab_id=tab_id))
                return {"action": "select", "active_tab_id": tab_id, "name": target.name}
            if action == "rename":
                name = str(args.get("name", "")).strip()
                if not name:
                    raise ValidationError("name is required for action='rename'.")
                next_ws = _validate_workspace_or_raise(
                    _workspace_with_tab(
                        ws, tab_id, TabSpec(id=target.id, name=name, widgets=target.widgets)
                    )
                )
                bridge.commit_workspace(next_ws)
                return {"action": "rename", "tab_id": tab_id, "name": name}
            if action == "duplicate":
                if len(ws.tabs) >= MAX_TABS:
                    raise ValidationError(f"Maximum of {MAX_TABS} tabs reached.")
                new_tid = new_id("tab")
                cloned_widgets = tuple(
                    WidgetSpec(
                        id=new_id("w"),
                        type=w.type,
                        title=w.title,
                        ids=w.ids,
                        x=w.x,
                        y=w.y,
                        w=w.w,
                        h=w.h,
                        options=copy.deepcopy(w.options),
                    )
                    for w in target.widgets
                )
                new_name = str(args.get("name", "")).strip() or f"{target.name} Copy"
                cloned = TabSpec(id=new_tid, name=new_name, widgets=cloned_widgets)
                next_ws = _validate_workspace_or_raise(
                    replace(ws, tabs=(*ws.tabs, cloned), active_tab_id=new_tid)
                )
                bridge.commit_workspace(
                    next_ws,
                    notice=f"Duplicated tab · {new_name}",
                )
                return {"action": "duplicate", "tab_id": new_tid, "name": new_name}
            if action == "delete":
                remaining = tuple(t for t in ws.tabs if t.id != tab_id)
                next_active = (
                    remaining[0].id
                    if remaining and ws.active_tab_id == tab_id
                    else (ws.active_tab_id if remaining else None)
                )
                bridge.commit_workspace(replace(ws, tabs=remaining, active_tab_id=next_active))
                return {"action": "delete", "deleted_tab_id": tab_id, "active_tab_id": next_active}
            # reorder
            if "target_index" not in args:
                raise ValidationError("target_index is required for action='reorder'.")
            tabs = list(ws.tabs)
            cur_idx = next(i for i, t in enumerate(tabs) if t.id == tab_id)
            moved = tabs.pop(cur_idx)
            dst = max(0, min(len(tabs), int(args["target_index"])))
            tabs.insert(dst, moved)
            bridge.commit_workspace(replace(ws, tabs=tuple(tabs)))
            return {"action": "reorder", "tab_id": tab_id, "index": dst}

        return bridge.invoke(_run)

    # 12. manage_widgets
    def _hydrate_note_options(w_type: str, opts: dict[str, Any]) -> dict[str, Any]:
        if w_type != "note":
            return opts
        raw_paths = opts.pop("image_paths", None)
        if not isinstance(raw_paths, list) or not raw_paths:
            return opts
        images = [dict(im) for im in opts.get("images", ()) if isinstance(im, dict)]
        md = str(opts.get("markdown", ""))
        added_refs: list[str] = []
        max_img_bytes = 8 * 1024 * 1024
        for raw_p in raw_paths[:16]:
            if not isinstance(raw_p, str) or "\x00" in raw_p or not raw_p.strip():
                raise ValidationError(f"Invalid note image path: {raw_p!r}")
            try:
                p = Path(raw_p).expanduser().resolve()
                if not p.is_file():
                    raise McpToolError(f"Note image file not found: {p}")
                size = p.stat().st_size
                if size > max_img_bytes:
                    raise ValidationError(f"Note image file too large (>8 MiB): {p.name}")
                with p.open("rb") as fh:
                    data = fh.read(max_img_bytes + 1)
            except OSError as exc:
                raise ValidationError(f"Cannot read note image {raw_p!r}: {exc}") from exc
            if len(data) > max_img_bytes:
                raise ValidationError(f"Note image file too large (>8 MiB): {p.name}")
            mime = mimetypes.guess_type(p.name)[0] or "image/png"
            if not mime.startswith("image/"):
                mime = "image/png"
            img_id = f"img-{uuid.uuid4().hex[:8]}"
            images.append(
                {
                    "id": img_id,
                    "name": p.name,
                    "mime": mime,
                    "data_b64": base64.b64encode(data).decode("ascii"),
                }
            )
            added_refs.append(f"![{p.name}](note-img://{img_id})")
        if added_refs:
            snippet = "\n".join(added_refs)
            opts["markdown"] = f"{md.rstrip()}\n\n{snippet}" if md.strip() else snippet
        opts["images"] = images[:24]
        return opts

    def _manage_widgets(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        valid = {"add", "update", "remove", "duplicate", "focus", "open_rom_table", "batch"}
        if action not in valid:
            raise ValidationError(f"action must be one of {sorted(valid)}")

        def _run() -> dict[str, Any]:
            ws = bridge.workspace()

            if action == "open_rom_table":
                table_id = str(args.get("table_id", "")).strip()
                if not table_id:
                    raise ValidationError("table_id is required for action='open_rom_table'.")
                session = _require_rom_session(bridge)
                try:
                    tbl = session.table(table_id)
                except KeyError as exc:
                    raise NotFoundError(f"Unknown ROM table_id: {table_id!r}") from exc
                raw_cells = args.get("select_cells")
                selected = (
                    _parse_cell_coords(raw_cells, tbl.rows, tbl.cols)
                    if raw_cells
                    else []
                )
                widget_id = bridge.open_rom_table_widget(
                    table_id,
                    select_cells=selected,
                    force_new=bool(args.get("force_new", False)),
                )
                return {
                    "action": "open_rom_table",
                    "table_id": table_id,
                    "table_name": tbl.name,
                    "widget_id": widget_id,
                    "selected_cells": [list(c) for c in selected],
                }

            if action == "focus":
                wid = str(args.get("widget_id", "")).strip()
                if not wid:
                    raise ValidationError("widget_id is required for action='focus'.")
                ok = bridge.focus_widget(wid)
                if not ok:
                    raise McpToolError(f"Widget not found: {wid!r}")
                return {"action": "focus", "widget_id": wid, "focused": True}

            tab_id = str(args.get("tab_id", "")).strip() or (ws.active_tab_id or "")
            tab = next((t for t in ws.tabs if t.id == tab_id), ws.active_tab)
            if tab is None:
                raise McpToolError("No workspace tab exists; create a tab first.")

            w_reg = default_widget_registry()

            def _apply_add(cur_widgets: list[WidgetSpec], item: dict[str, Any]) -> tuple[list[WidgetSpec], dict[str, Any]]:
                if len(cur_widgets) >= MAX_WIDGETS_PER_TAB:
                    raise ValidationError(f"Maximum of {MAX_WIDGETS_PER_TAB} widgets per tab reached.")
                w_type = str(item.get("type", "instrument")).strip()
                type_spec = w_reg.get(w_type)
                if type_spec is None:
                    raise ValidationError(f"Unknown widget type: {w_type!r}")
                dw = _require_strict_int(
                    item.get("w", type_spec.default_w), "widget w"
                )
                dh = _require_strict_int(
                    item.get("h", type_spec.default_h), "widget h"
                )
                if dw <= 0 or dh <= 0 or dw > GRID_COLS:
                    raise ValidationError(
                        f"Invalid widget dimensions w={dw}, h={dh} (grid cols={GRID_COLS})."
                    )
                if "x" in item and "y" in item:
                    wx = _require_strict_int(item["x"], "widget x")
                    wy = _require_strict_int(item["y"], "widget y")
                    if wx < 0 or wy < 0 or wx + dw > GRID_COLS:
                        raise ValidationError(
                            f"Widget position x={wx}, y={wy}, w={dw} out of grid bounds."
                        )
                    collides = any(
                        wx < existing.x + existing.w
                        and existing.x < wx + dw
                        and wy < existing.y + existing.h
                        and existing.y < wy + dh
                        for existing in cur_widgets
                    )
                    if collides:
                        rect = find_free_rect(cur_widgets, dw, dh, max_cols=GRID_COLS)
                        wx, wy = (rect.x, rect.y) if rect is not None else (wx, wy)
                else:
                    rect = find_free_rect(cur_widgets, dw, dh, max_cols=GRID_COLS)
                    wx, wy = (rect.x, rect.y) if rect is not None else (0, 0)
                ids = tuple(str(ch) for ch in (item.get("ids") or ()))
                title = str(item.get("title", "")).strip() or (
                    ids[0] if ids else (type_spec.label if type_spec else w_type)
                )
                options = _hydrate_note_options(w_type, dict(item.get("options") or {}))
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
                    "tab_id": tab.id,
                    "widget_id": spec.id,
                    "type": spec.type,
                    "title": spec.title,
                    "rect": {"x": spec.x, "y": spec.y, "w": spec.w, "h": spec.h},
                }

            def _apply_update(cur_widgets: list[WidgetSpec], item: dict[str, Any]) -> tuple[list[WidgetSpec], dict[str, Any]]:
                wid = str(item.get("widget_id", "")).strip()
                idx = next((i for i, w in enumerate(cur_widgets) if w.id == wid), -1)
                if idx < 0:
                    raise McpToolError(f"Widget {wid!r} not found on tab {tab.id!r}.")
                target = cur_widgets[idx]
                next_type = str(item.get("type", target.type))
                new_opts = copy.deepcopy(target.options)
                if isinstance(item.get("options"), dict):
                    new_opts.update(item["options"])
                new_opts = _hydrate_note_options(next_type, new_opts)
                updated = WidgetSpec(
                    id=target.id,
                    type=next_type,
                    title=str(item.get("title", target.title)),
                    ids=tuple(str(c) for c in item["ids"]) if "ids" in item else target.ids,
                    x=int(item.get("x", target.x)),
                    y=int(item.get("y", target.y)),
                    w=int(item.get("w", target.w)),
                    h=int(item.get("h", target.h)),
                    options=new_opts,
                )
                cur_widgets[idx] = updated
                return cur_widgets, {
                    "action": "update",
                    "tab_id": tab.id,
                    "widget_id": updated.id,
                    "type": updated.type,
                    "title": updated.title,
                }

            if action == "batch":
                ops = args.get("operations")
                if not isinstance(ops, list) or not ops:
                    raise ValidationError("operations must be a non-empty list for action='batch'.")
                cur_widgets = list(tab.widgets)
                results: list[dict[str, Any]] = []
                for idx, op_item in enumerate(ops):
                    if not isinstance(op_item, dict):
                        raise ValidationError(f"operations[{idx}] must be an object.")
                    sub = str(op_item.get("action", "")).strip()
                    if sub == "add":
                        cur_widgets, res = _apply_add(cur_widgets, op_item)
                        results.append(res)
                    elif sub == "update":
                        cur_widgets, res = _apply_update(cur_widgets, op_item)
                        results.append(res)
                    elif sub == "remove":
                        wid = str(op_item.get("widget_id", "")).strip()
                        before = len(cur_widgets)
                        cur_widgets = [w for w in cur_widgets if w.id != wid]
                        if len(cur_widgets) == before:
                            raise McpToolError(f"Widget {wid!r} not found on tab {tab.id!r}.")
                        results.append({"action": "remove", "tab_id": tab.id, "widget_id": wid})
                    else:
                        raise ValidationError(
                            f"operations[{idx}].action must be 'add', 'update', or 'remove'."
                        )
                next_ws = _validate_workspace_or_raise(
                    _workspace_with_tab(
                        ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
                    )
                )
                bridge.commit_workspace(next_ws, notice=f"Updated {len(results)} widgets · {tab.name}")
                return {
                    "action": "batch",
                    "tab_id": tab.id,
                    "count": len(results),
                    "results": results,
                }

            if action == "add":
                cur_widgets = list(tab.widgets)
                cur_widgets, res = _apply_add(cur_widgets, args)
                next_ws = _validate_workspace_or_raise(
                    _workspace_with_tab(
                        ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
                    )
                )
                bridge.commit_workspace(next_ws, notice=f"Added widget · {res['title']}")
                return res

            wid = str(args.get("widget_id", "")).strip()
            target = next((w for w in tab.widgets if w.id == wid), None)
            if target is None:
                raise McpToolError(f"Widget {wid!r} not found on tab {tab.id!r}.")

            if action == "remove":
                next_ws = _workspace_with_tab(
                    ws,
                    tab.id,
                    TabSpec(
                        id=tab.id,
                        name=tab.name,
                        widgets=tuple(w for w in tab.widgets if w.id != wid),
                    ),
                )
                bridge.commit_workspace(next_ws)
                return {"action": "remove", "tab_id": tab.id, "widget_id": wid}

            if action == "duplicate":
                if len(tab.widgets) >= MAX_WIDGETS_PER_TAB:
                    raise ValidationError(f"Maximum of {MAX_WIDGETS_PER_TAB} widgets per tab reached.")
                rect = find_free_rect(tab.widgets, target.w, target.h, max_cols=GRID_COLS)
                nx, ny = (rect.x, rect.y) if rect is not None else (target.x, target.y + target.h)
                cloned = WidgetSpec(
                    id=new_id("w"),
                    type=target.type,
                    title=target.title,
                    ids=target.ids,
                    x=nx,
                    y=ny,
                    w=target.w,
                    h=target.h,
                    options=copy.deepcopy(target.options),
                )
                next_ws = _validate_workspace_or_raise(
                    _workspace_with_tab(
                        ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=(*tab.widgets, cloned))
                    )
                )
                bridge.commit_workspace(next_ws)
                return {"action": "duplicate", "tab_id": tab.id, "widget_id": cloned.id}

            # update
            cur_widgets = list(tab.widgets)
            cur_widgets, res = _apply_update(cur_widgets, args)
            next_ws = _validate_workspace_or_raise(
                _workspace_with_tab(
                    ws, tab.id, TabSpec(id=tab.id, name=tab.name, widgets=tuple(cur_widgets))
                )
            )
            bridge.commit_workspace(next_ws)
            return res

        return bridge.invoke(_run)

    # 13. manage_presets
    def _manage_presets(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).strip()
        valid = {"list", "save", "apply", "delete", "restore_default"}
        if action not in valid:
            raise ValidationError(f"action must be one of {sorted(valid)}")

        def _run() -> dict[str, Any]:
            ctrl = bridge.controller()
            presets = list(ctrl.settings.presets)
            if action == "list":
                default_preset = ctrl.plugin_host.presets.default_preset()
                return {
                    "presets": [
                        {
                            "id": p.id,
                            "name": p.name,
                            "description": p.description,
                            "tabs": len(p.workspace.tabs),
                        }
                        for p in presets
                    ],
                    "builtin": (
                        {
                            "id": default_preset.id,
                            "name": default_preset.name,
                        }
                        if default_preset is not None
                        else None
                    ),
                }
            if action == "restore_default":
                default_preset = ctrl.plugin_host.presets.default_preset()
                if default_preset is not None:
                    default_ws = default_preset.workspace
                    notice = f"Restored {default_preset.name} preset"
                else:
                    from tools.can_dashboard.workspace import neutral_default_workspace

                    default_ws = neutral_default_workspace()
                    notice = "Restored default workspace"
                bridge.commit_workspace(default_ws, notice=notice)
                return {"action": "restore_default", "tabs": len(default_ws.tabs)}

            if action == "save":
                name = str(args.get("name", "")).strip()
                if not name:
                    raise ValidationError("name is required for action='save'.")
                desc = str(args.get("description", "")).strip()
                ws = bridge.workspace()
                preset_id = str(args.get("preset_id", "")).strip() or new_id("preset")
                existing_idx = next(
                    (i for i, p in enumerate(presets) if p.id == preset_id or p.name == name),
                    -1,
                )
                entry = SessionPreset(
                    id=presets[existing_idx].id if existing_idx >= 0 else preset_id,
                    name=name,
                    workspace=ws,
                    description=desc,
                )
                try:
                    entry = SessionPreset.from_dict(entry.to_dict())
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc
                if existing_idx >= 0:
                    presets[existing_idx] = entry
                else:
                    if len(presets) >= MAX_PRESETS:
                        raise ValidationError(f"Maximum of {MAX_PRESETS} presets reached.")
                    presets.append(entry)
                bridge.store_settings(presets=tuple(presets))
                return {"action": "save", "preset_id": entry.id, "name": entry.name}

            preset_id = str(args.get("preset_id", "")).strip()
            name_q = str(args.get("name", "")).strip()
            target = next(
                (
                    p
                    for p in presets
                    if (preset_id and p.id == preset_id) or (name_q and p.name == name_q)
                ),
                None,
            )
            if target is None:
                raise McpToolError("Matching session preset not found.")

            if action == "apply":
                bridge.commit_workspace(target.workspace, notice=f"Applied preset · {target.name}")
                return {"action": "apply", "preset_id": target.id, "name": target.name}

            # delete
            remaining = tuple(p for p in presets if p.id != target.id)
            bridge.store_settings(presets=remaining)
            return {"action": "delete", "deleted_preset_id": target.id}

        return bridge.invoke(_run)

    # 14. update_ui_settings
    def _update_ui_settings(args: dict[str, Any]) -> dict[str, Any]:
        for key in args:
            if key in dashboard_settings.FORBIDDEN_PERSISTED_KEYS:
                raise SafetyDeniedError(
                    f"Setting {key!r} is forbidden in UI settings (CAN connection/transport "
                    "parameters are never persisted and must be controlled via control_can_connection)."
                )
            if key not in _ALLOWED_UI_SETTINGS_KEYS:
                raise ValidationError(
                    f"Unsupported UI setting key: {key!r}. Allowed: {sorted(_ALLOWED_UI_SETTINGS_KEYS)}"
                )

        def _run() -> dict[str, Any]:
            ctrl = bridge.controller()
            settings_updates: dict[str, Any] = {}
            applied: dict[str, Any] = {}

            # 1. Validate EVERY requested field up-front so invalid inputs never partially mutate state.
            theme = args.get("theme")
            fps_overlay = args.get("show_fps_overlay")
            footer_exp = args.get("health_footer_expanded")
            if theme is not None and not isinstance(theme, str):
                raise ValidationError("theme must be a string.")
            if fps_overlay is not None and not isinstance(fps_overlay, bool):
                raise ValidationError("show_fps_overlay must be a boolean.")
            if footer_exp is not None and not isinstance(footer_exp, bool):
                raise ValidationError("health_footer_expanded must be a boolean.")

            if "ui_rate" in args:
                rate = dashboard_settings.normalize_ui_rate(args["ui_rate"])
                settings_updates["ui_rate"] = rate
                applied["ui_rate"] = rate

            if "record_trc" in args:
                if not isinstance(args["record_trc"], bool):
                    raise ValidationError("record_trc must be a boolean.")
                val = args["record_trc"]
                settings_updates["record_trc"] = val
                applied["record_trc"] = val

            if "agent" in args:
                raw_agent = args["agent"]
                if not isinstance(raw_agent, dict):
                    raise ValidationError("agent must be an object.")
                cur_agent = ctrl.settings.agent
                agent_updates: dict[str, Any] = {}
                for k, v in raw_agent.items():
                    if k not in _ALLOWED_AGENT_UI_KEYS:
                        raise ValidationError(
                            f"Agent setting {k!r} cannot be updated via update_ui_settings."
                        )
                    if k == "rom_edit_policy":
                        if v not in dashboard_settings.ROM_EDIT_POLICIES:
                            raise ValidationError(
                                f"rom_edit_policy must be one of {dashboard_settings.ROM_EDIT_POLICIES}"
                            )
                        agent_updates[k] = str(v)
                    else:
                        if not isinstance(v, bool):
                            raise ValidationError(f"agent.{k} must be a boolean.")
                        agent_updates[k] = v
                if agent_updates:
                    settings_updates["agent"] = replace(cur_agent, **agent_updates)
                    applied["agent"] = agent_updates

            validated_docks: dict[str, bool] | None = None
            if "dock_visibility" in args:
                raw_docks = args["dock_visibility"]
                if not isinstance(raw_docks, dict):
                    raise ValidationError("dock_visibility must be an object of {dock_id: bool}.")
                validated_docks = {}
                for dock_id, vis in raw_docks.items():
                    if not isinstance(vis, bool):
                        raise ValidationError(f"dock_visibility[{dock_id!r}] must be a boolean.")
                    validated_docks[str(dock_id)] = vis

            next_ws_to_commit: Workspace | None = None
            if "color_mode" in args or "channel_colors" in args:
                ws = bridge.workspace()
                next_mode = ws.color_mode
                next_colors = dict(ws.colors)
                if "color_mode" in args:
                    cm = str(args["color_mode"]).strip()
                    if cm not in COLOR_MODES:
                        raise ValidationError(f"color_mode must be one of {COLOR_MODES}")
                    next_mode = cm
                    applied["color_mode"] = cm
                if "channel_colors" in args:
                    raw_cols = args["channel_colors"]
                    if not isinstance(raw_cols, dict):
                        raise ValidationError("channel_colors must be an object of {key: color|null}.")
                    for ch_key, col_val in raw_cols.items():
                        if col_val is None or col_val == "":
                            next_colors.pop(str(ch_key), None)
                        elif isinstance(col_val, str) and is_valid_color_spec(col_val):
                            next_colors[str(ch_key)] = col_val
                        else:
                            raise ValidationError(f"Invalid color spec {col_val!r} for {ch_key!r}.")
                    applied["channel_colors"] = raw_cols
                next_ws_to_commit = replace(ws, color_mode=next_mode, colors=next_colors)

            # 2. Apply all validated mutations atomically.
            if theme is not None or fps_overlay is not None or footer_exp is not None:
                bridge.set_ui_flags(
                    theme=theme,
                    health_footer_expanded=footer_exp,
                    fps_overlay=fps_overlay,
                )
                if theme is not None:
                    applied["theme"] = bridge.controller().settings.theme
                if fps_overlay is not None:
                    applied["show_fps_overlay"] = fps_overlay
                if footer_exp is not None:
                    applied["health_footer_expanded"] = footer_exp

            if settings_updates:
                bridge.store_settings(**settings_updates)

            if validated_docks is not None:
                dock_res: dict[str, bool] = {}
                for dock_id, vis in validated_docks.items():
                    dock_res[dock_id] = bridge.set_dock_visible(dock_id, vis)
                applied["dock_visibility"] = dock_res

            if next_ws_to_commit is not None:
                bridge.commit_workspace(next_ws_to_commit)

            return {"updated": applied}

        return bridge.invoke(_run)

    # 15. capture_workbench_image (read-only)
    def _capture_workbench_image(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "window")).strip()
        if target not in {"window", "canvas", "widget", "dock"}:
            raise ValidationError("target must be 'window', 'canvas', 'widget', or 'dock'.")
        widget_id = str(args.get("widget_id", "")).strip() or None
        dock_id = str(args.get("dock_id", "")).strip() or None
        max_edge = max(128, min(2400, int(args.get("max_edge", 1600))))
        save_artifact = bool(args.get("save_artifact", False))
        if target == "widget" and not widget_id:
            raise ValidationError("widget_id is required when target='widget'.")
        if target == "dock" and not dock_id:
            raise ValidationError("dock_id is required when target='dock'.")

        png_bytes, width, height = bridge.invoke(
            lambda: bridge.capture_image(
                target, widget_id=widget_id, dock_id=dock_id, max_edge=max_edge
            )
        )
        saved_path: str | None = None
        if save_artifact:
            shots_dir = bridge.invoke(lambda: bridge.artifacts_dir() / "screenshots")
            out_file = _unique_timestamped_path(shots_dir, f"shot_{target}", ".png")
            out_file.write_bytes(png_bytes)
            saved_path = str(out_file)
        meta = {
            "target": target,
            "widget_id": widget_id,
            "dock_id": dock_id,
            "width": int(width),
            "height": int(height),
            "bytes": len(png_bytes),
            "artifact_path": saved_path,
        }
        return {
            "content": [
                {
                    "type": "image",
                    "data": base64.b64encode(png_bytes).decode("ascii"),
                    "mimeType": "image/png",
                },
                {
                    "type": "text",
                    "text": json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                },
            ],
            "isError": False,
        }

    # --- Registration ---
    registry.register(
        ToolSpec(
            name="control_replay",
            description="Open a log file for replay or control playback, seeking, speed, loop range, and acceleration timers.",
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
            handler=_control_replay,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="control_recording",
            description="Start a new timestamped MLG/TRC capture, stop recording, or inspect recording status (never overwrites existing files).",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop", "status"]},
                    "filename_prefix": {"type": "string"},
                },
            },
            handler=_control_recording,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_markers",
            description=(
                "Add, rename, remove, or clear manual timeline markers (works during both replay "
                "via sidecar JSON and live recording; markers render on the replay scrubber and time plots)."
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
                        "description": "Optional batch of {time_s, label} markers to add in replay.",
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
            handler=_manage_markers,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="export_replay_excerpt",
            description="Export a time slice of the active replay to CSV, MLG, TRC, or candump inside the isolated MCP artifacts directory.",
            input_schema={
                "type": "object",
                "properties": {
                    "format": {"type": "string", "enum": ["csv", "mlg", "trc", "candump"]},
                    "start": {"type": "number"},
                    "end": {"type": "number"},
                    "filename": {"type": "string"},
                },
            },
            handler=_export_replay_excerpt,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="validate_virtual_formula",
            description="Validate a virtual (fx) channel formula against the active channel catalog without modifying the workspace.",
            input_schema={
                "type": "object",
                "required": ["formula"],
                "properties": {
                    "formula": {"type": "string"},
                    "alias": {"type": "string"},
                },
            },
            handler=_validate_virtual_formula,
            read_only=True,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_virtual",
            description="Create, update, or delete a virtual (fx) parameter in the active workspace.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": ["create", "update", "delete"]},
                    "id": {"type": "string"},
                    "key": {"type": "string"},
                    "name": {"type": "string"},
                    "alias": {"type": "string"},
                    "formula": {"type": "string"},
                    "unit": {"type": "string"},
                    "digits": {"type": "integer"},
                    "description": {"type": "string"},
                },
            },
            handler=_manage_virtual,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="open_rom_session",
            description="Open a ROM image (.bin) in memory, load or clear a compare ROM, or load a definition pack (.json/.zip).",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["open", "load_compare", "clear_compare", "load_defs"],
                    },
                    "path": {"type": "string"},
                    "defs_path": {"type": "string"},
                },
            },
            handler=_open_rom_session,
            read_only=False,
        )
    )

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
                    "cells": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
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
            handler=_edit_rom_cells,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="rom_history_action",
            description="Undo, redo, undo short-term changes, revert selected cells, a table, or all ROM edits back to stock, or resync diverged synchronized mirror copies in memory.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "undo",
                            "redo",
                            "undo_short_term",
                            "revert_cells",
                            "revert_table",
                            "revert_all",
                            "resync_mirrors",
                        ],
                    },
                    "table_id": {"type": "string"},
                    "cells": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
                },
            },
            handler=_rom_history_action,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="export_rom_bin",
            description=(
                "Atomically export the current in-memory ROM session to a .bin file on disk with "
                "automatic checksum recalculation and verification. Refuses to overwrite an existing "
                "file (including the source ROM) unless overwrite=true."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "output_path": {
                        "type": "string",
                        "description": "Target .bin path (optional; defaults to <source_stem>-edited-rev<N>.bin beside the loaded ROM).",
                    },
                    "recalculate_checksums": {
                        "type": "boolean",
                        "description": "Recalculate all ROM checksum domains before writing (default: true).",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "Allow overwriting an existing file (default: false).",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Short summary of exported calibration changes.",
                    },
                },
            },
            handler=_export_rom_bin,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="configure_rom_tracker",
            description="Watch/unwatch ROM tables, bind live X/Y/overlay telemetry axes, adjust trail/hit mode, reset hits/trails, or switch ROM compare view.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "watch",
                            "unwatch",
                            "bind_axes",
                            "set_trail_length",
                            "set_hit_mode",
                            "reset",
                            "set_compare_view",
                        ],
                    },
                    "table_id": {"type": "string"},
                    "x_channel": {"type": ["string", "null"]},
                    "y_channel": {"type": ["string", "null"]},
                    "overlay_channel": {"type": ["string", "null"]},
                    "keep_unset": {"type": "boolean"},
                    "trail_length": {"type": "integer"},
                    "hit_mode": {"type": "string", "enum": ["cadence", "on_entry"]},
                    "interval_s": {"type": "number"},
                    "scope": {"type": "string", "enum": ["trail", "hits", "all"]},
                    "mode": {"type": "string", "enum": ["current", "compare", "delta", "pct_diff"]},
                },
            },
            handler=_configure_rom_tracker,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_tabs",
            description="Create, select, rename, duplicate, delete, or reorder workspace tabs.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "select", "rename", "duplicate", "delete", "reorder"],
                    },
                    "tab_id": {"type": "string"},
                    "name": {"type": "string"},
                    "target_index": {"type": "integer"},
                },
            },
            handler=_manage_tabs,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_widgets",
            description=(
                "Add, update, remove, duplicate, focus, or batch-mutate widgets on the 28-col workspace, "
                "or open a ROM table widget. Types: instrument, scale, plot, table, bars, timers, note, "
                "rom3d, rom2d, romparams. Key options: romparams={category}, table={paired,extrema,mean,history}, "
                "plot={yMode,panes}, note={markdown,images,image_paths}, alerts=[{channel,op,value}]."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "update", "remove", "duplicate", "focus", "open_rom_table", "batch"],
                    },
                    "tab_id": {"type": "string"},
                    "widget_id": {"type": "string"},
                    "type": {
                        "type": "string",
                        "enum": ["instrument", "scale", "plot", "table", "bars", "timers", "note", "rom3d", "rom2d", "romparams"],
                    },
                    "title": {"type": "string"},
                    "ids": {"type": "array", "items": {"type": "string"}},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "w": {"type": "integer"},
                    "h": {"type": "integer"},
                    "options": {"type": "object"},
                    "operations": {
                        "type": "array",
                        "description": "List of {action: 'add'|'update'|'remove', ...} items for action='batch'.",
                        "items": {"type": "object"},
                    },
                    "table_id": {"type": "string"},
                    "select_cells": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "integer"}},
                    },
                    "force_new": {"type": "boolean"},
                },
            },
            handler=_manage_widgets,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="manage_presets",
            description="List, save, apply, delete, or restore default session presets.",
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "save", "apply", "delete", "restore_default"],
                    },
                    "preset_id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                },
            },
            handler=_manage_presets,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="update_ui_settings",
            description="Update safe UI presentation settings (theme, ui_rate, docks, colors, FPS overlay, footer, ROM edit policy). Rejects all CAN transport/connection keys.",
            input_schema={
                "type": "object",
                "properties": {
                    "theme": {"type": "string", "enum": ["dark", "day", "light"]},
                    "ui_rate": {"type": "integer"},
                    "record_trc": {"type": "boolean"},
                    "show_fps_overlay": {"type": "boolean"},
                    "health_footer_expanded": {"type": "boolean"},
                    "dock_visibility": {"type": "object"},
                    "color_mode": {"type": "string"},
                    "channel_colors": {"type": "object"},
                    "agent": {"type": "object"},
                },
            },
            handler=_update_ui_settings,
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="capture_workbench_image",
            description=(
                "Capture a PNG screenshot of the dashboard window, active canvas, a specific widget "
                "(including plots and 2D/3D ROM maps), or a side dock (scaled to <= max_edge px) "
                "for visual inspection and layout verification."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["window", "canvas", "widget", "dock"]},
                    "widget_id": {"type": "string"},
                    "dock_id": {"type": "string"},
                    "max_edge": {"type": "integer"},
                    "save_artifact": {"type": "boolean"},
                },
            },
            handler=_capture_workbench_image,
            read_only=True,
        )
    )
