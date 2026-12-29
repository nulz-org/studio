"""Mutating MCP tools for ROM session lifecycle, undo/revert history, export, and tracker."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.errors import McpToolError, NotFoundError, ValidationError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_read_rom_live import serialize_rom_resolution_meta
from nulz.mcp.tools_write_common import (
    _parse_cell_coords,
    _require_finite_num,
    _require_rom_session,
)
from nulz.rom.checksums import ChecksumError
from nulz.rom.checksums import verify_checksums as verify_rom_checksums
from nulz.rom.engine import MirrorParityError

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.rom.engine import RomSession
    from nulz.rom.tracker import RomLiveTracker

_HISTORY_ACTIONS = frozenset(
    {
        "undo",
        "redo",
        "undo_short_term",
        "revert_cells",
        "revert_table",
        "revert_all",
        "resync_mirrors",
    }
)

_TRACKER_ACTIONS = frozenset(
    {
        "watch",
        "unwatch",
        "bind_axes",
        "set_trail_length",
        "set_hit_mode",
        "reset",
        "set_compare_view",
    }
)


def _open_rom_with_path(
    bridge: WorkbenchBridge, action: str, target: Path, args: dict[str, Any]
) -> dict[str, Any]:
    if action == "load_defs":
        if not target.exists():
            raise McpToolError(f"Definition source not found: {target}")
        try:
            pack = bridge.load_definition_pack(target)
        except (ValueError, FileNotFoundError, OSError) as exc:
            raise ValidationError(str(exc)) from exc
        return {"action": "load_defs", "path": str(target), "rom_count": len(pack.roms)}
    if not target.is_file():
        raise McpToolError(f"File not found: {target}")
    if action == "load_compare":
        try:
            notes = bridge.load_compare_rom(target)
        except (ValueError, FileNotFoundError, OSError) as exc:
            raise ValidationError(str(exc)) from exc
        return {"action": "load_compare", "path": str(target), "notes": list(notes)}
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
        **serialize_rom_resolution_meta(session.definition),
        "table_count": len(session.definition.tables),
        "revision": session.revision,
        "warnings": list(session.warnings),
    }


def _handle_open_rom_session(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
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
        except OSError as exc:
            raise ValidationError(f"Invalid path: {exc}") from exc
        return _open_rom_with_path(bridge, action, target, args)

    return bridge.invoke(_run)


def _require_history_table_id(table_id: str | None, action: str) -> str:
    if table_id is None or not table_id:
        raise ValidationError(f"table_id is required for action={action!r}.")
    return table_id


def _apply_history_action(
    session: RomSession,
    action: str,
    table_id: str | None,
    args: dict[str, Any],
) -> tuple[bool, str | None]:
    changed = False
    tx_label: str | None = None
    if action == "undo":
        tx = session.undo()
        changed, tx_label = tx is not None, (tx.label if tx is not None else None)
    elif action == "redo":
        tx = session.redo()
        changed, tx_label = tx is not None, (tx.label if tx is not None else None)
    elif action == "undo_short_term":
        changed = session.undo_short_term(_require_history_table_id(table_id, action))
    elif action == "revert_cells":
        tid = _require_history_table_id(table_id, action)
        tbl = session.table(tid)
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            raise ValidationError(f"Use action='revert_table' for {tbl.type} table {tbl.name!r}.")
        coords = _parse_cell_coords(args.get("cells"), tbl.rows, tbl.cols)
        changed = session.revert_selection(tid, coords)
    elif action == "revert_table":
        changed = session.revert_table(_require_history_table_id(table_id, action))
    elif action == "revert_all":
        changed = session.revert_all()
    else:
        synced = session.resync_mirrors(table_id=table_id)
        changed = synced > 0
        tx_label = f"Resynced {synced} mirrored region(s)" if synced else None
    return changed, tx_label


def _handle_rom_history_action(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in _HISTORY_ACTIONS:
        raise ValidationError(f"action must be one of {sorted(_HISTORY_ACTIONS)}")

    def _run() -> dict[str, Any]:
        session = _require_rom_session(bridge)
        table_id = str(args.get("table_id", "")).strip() or None
        try:
            changed, tx_label = _apply_history_action(session, action, table_id, args)
        except KeyError as exc:
            raise NotFoundError(f"Unknown ROM table_id: {table_id!r}") from exc
        except (IndexError, ValueError) as exc:
            raise ValidationError(str(exc)) from exc

        if changed:
            suffix = f": {tx_label}" if tx_label is not None and tx_label else ""
            bridge.notify_rom_edited(
                summary=f"ROM {action}{suffix}",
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


def _resolve_export_dest(session: RomSession, raw_out: str, *, overwrite: bool) -> Path:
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
        raise ValidationError(hint + "Specify a new output_path or pass overwrite=True.")
    return dest


def _verify_exported_checksums(session: RomSession, payload: bytes) -> dict[str, Any] | None:
    provider = session.checksum_provider
    layout = session.definition.checksum_layout
    if provider is None and layout is None:
        return None
    try:
        if provider is not None:
            report = provider.verify(payload, session.definition)
        else:
            if layout is None:
                return None
            report = verify_rom_checksums(payload, layout)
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
        return {
            "layout": fallback_layout,
            "provider": provider.provider_id if provider is not None else None,
            "valid": False,
            "error": str(error),
            "domains": [],
        }
    return {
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


def _export_summary_and_note(
    filename: str,
    *,
    did_recalc: bool,
    has_backend: bool,
    ck_info: dict[str, Any] | None,
) -> tuple[str, str]:
    ck_verified = bool(did_recalc and ck_info is not None and ck_info.get("valid") is True)
    if ck_verified:
        return (
            f"Exported verified ROM · {filename}",
            (
                "ROM image written atomically with verified checksums. "
                "Qualify with make preflash before flashing to an ECU."
            ),
        )
    if did_recalc:
        return (
            f"Exported ROM (checksum verification failed) · {filename}",
            (
                "ROM image written atomically, but post-write checksum verification failed. "
                "Do not flash without inspecting checksums."
            ),
        )
    if has_backend:
        return (
            f"Exported ROM (checksums not recalculated) · {filename}",
            (
                "ROM image written atomically without checksum recalculation "
                "(recalculate_checksums=False)."
            ),
        )
    return (
        f"Exported ROM (checksums not recalculated) · {filename}",
        (
            "ROM image written atomically without checksum recalculation "
            "(no checksum provider bound for this definition)."
        ),
    )


def _handle_export_rom_bin(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    raw_out = str(args.get("output_path") or "").strip()
    raw_recalc = args.get("recalculate_checksums", True)
    raw_overwrite = args.get("overwrite", False)
    if not isinstance(raw_recalc, bool):
        raise ValidationError("recalculate_checksums must be a boolean.")
    if not isinstance(raw_overwrite, bool):
        raise ValidationError("overwrite must be a boolean.")
    rationale = str(args.get("rationale") or "").strip()

    def _run() -> dict[str, Any]:
        session = _require_rom_session(bridge)
        dest = _resolve_export_dest(session, raw_out, overwrite=raw_overwrite)
        src_path = session.source_path
        is_saving_in_place = src_path is not None and dest == src_path.resolve()
        try:
            if is_saving_in_place:
                written = session.save_as(dest, recalculate_checksums=raw_recalc)
            else:
                written = session.export_file(dest, recalculate_checksums=raw_recalc)
        except MirrorParityError as error:
            raise ValidationError(
                f"{error} Call rom_history_action(action='resync_mirrors') before exporting."
            ) from error
        except (ChecksumError, OSError, ValueError) as error:
            raise ValidationError(str(error)) from error

        payload = written.read_bytes()
        sha256_hex = hashlib.sha256(payload).hexdigest()
        md5_hex = hashlib.md5(payload, usedforsecurity=False).hexdigest()
        has_backend = (
            session.checksum_provider is not None or session.definition.checksum_layout is not None
        )
        ck_info = _verify_exported_checksums(session, payload)
        did_recalc = bool(raw_recalc and has_backend)
        summary_txt, note = _export_summary_and_note(
            written.name, did_recalc=did_recalc, has_backend=has_backend, ck_info=ck_info
        )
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


def _tracker_set_hit_mode(tracker: RomLiveTracker, args: dict[str, Any]) -> dict[str, Any]:
    raw_mode = str(args.get("hit_mode", "cadence")).strip()
    hit_mode: Literal["cadence", "on_entry"]
    if raw_mode == "cadence":
        hit_mode = "cadence"
    elif raw_mode == "on_entry":
        hit_mode = "on_entry"
    else:
        raise ValidationError("hit_mode must be 'cadence' or 'on_entry'.")
    interval = args.get("interval_s")
    parsed_interval = None if interval is None else _require_finite_num(interval, "interval_s")
    if parsed_interval is not None and parsed_interval < 0:
        raise ValidationError("interval_s must be >= 0.")
    tracker.set_hit_mode(hit_mode, interval_s=parsed_interval)
    return {"action": "set_hit_mode", "hit_mode": tracker.hit_mode}


def _tracker_reset(
    tracker: RomLiveTracker, table_id: str | None, args: dict[str, Any]
) -> dict[str, Any]:
    raw_scope = str(args.get("scope", "all")).strip()
    scope_lit: Literal["trail", "hits", "all"]
    if raw_scope == "trail":
        scope_lit = "trail"
    elif raw_scope == "hits":
        scope_lit = "hits"
    elif raw_scope == "all":
        scope_lit = "all"
    else:
        raise ValidationError("scope must be 'trail', 'hits', or 'all'.")
    tracker.reset(table_id=table_id, scope=scope_lit)
    return {"action": "reset", "table_id": table_id, "scope": scope_lit}


def _configure_tracker_action(
    tracker: RomLiveTracker, action: str, table_id: str | None, args: dict[str, Any]
) -> dict[str, Any]:
    if action == "watch":
        tid = _require_history_table_id(table_id, action)
        try:
            tracker.watch_table(tid)
        except KeyError as exc:
            raise NotFoundError(f"Unknown ROM table_id: {tid!r}") from exc
        return {"action": action, "tracked_tables": list(tracker.tracked_table_ids())}
    if action == "unwatch":
        tid = _require_history_table_id(table_id, action)
        tracker.unwatch_table(tid)
        return {"action": action, "tracked_tables": list(tracker.tracked_table_ids())}
    if action == "bind_axes":
        tid = _require_history_table_id(table_id, action)
        binding = tracker.set_binding(
            tid,
            x_channel=args.get("x_channel"),
            y_channel=args.get("y_channel"),
            overlay_channel=args.get("overlay_channel"),
            keep_unset=bool(args.get("keep_unset", True)),
        )
        return {
            "action": action,
            "table_id": tid,
            "binding": {
                "x_channel": binding.x_channel,
                "y_channel": binding.y_channel,
                "overlay_channel": binding.overlay_channel,
            },
        }
    if action == "set_trail_length":
        tracker.set_trail_length(int(args.get("trail_length", 24)))
        return {"action": action, "trail_length": tracker.trail_length}
    if action == "set_hit_mode":
        return _tracker_set_hit_mode(tracker, args)
    return _tracker_reset(tracker, table_id, args)


def _handle_configure_rom_tracker(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in _TRACKER_ACTIONS:
        raise ValidationError(f"action must be one of {sorted(_TRACKER_ACTIONS)}")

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
        return _configure_tracker_action(tracker, action, table_id, args)

    return bridge.invoke(_run)


def register_write_rom_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register ROM session, history, binary export, and tracker configuration MCP tools."""
    registry.register(
        ToolSpec(
            name="open_rom_session",
            description=(
                "Open a ROM image (.bin) in memory, load or clear a compare ROM, or load a "
                "definition pack (.json/.zip)."
            ),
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
            handler=lambda args: _handle_open_rom_session(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="rom_history_action",
            description=(
                "Undo, redo, undo short-term changes, revert selected cells, a table, or all ROM "
                "edits back to stock, or resync diverged synchronized mirror copies in memory."
            ),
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
                    "cells": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "integer"}},
                    },
                },
            },
            handler=lambda args: _handle_rom_history_action(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="export_rom_bin",
            description=(
                "Atomically export the current in-memory ROM session to a .bin file on disk with "
                "automatic checksum recalculation and verification. Refuses to overwrite an "
                "existing file (including the source ROM) unless overwrite=true."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "output_path": {
                        "type": "string",
                        "description": (
                            "Target .bin path (optional; defaults to "
                            "<source_stem>-edited-rev<N>.bin beside the loaded ROM)."
                        ),
                    },
                    "recalculate_checksums": {
                        "type": "boolean",
                        "description": (
                            "Recalculate all ROM checksum domains before writing (default: true)."
                        ),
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
            handler=lambda args: _handle_export_rom_bin(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="configure_rom_tracker",
            description=(
                "Watch/unwatch ROM tables, bind live X/Y/overlay telemetry axes, adjust trail/hit "
                "mode, reset hits/trails, or switch ROM compare view."
            ),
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
            handler=lambda args: _handle_configure_rom_tracker(bridge, args),
            read_only=False,
        )
    )
