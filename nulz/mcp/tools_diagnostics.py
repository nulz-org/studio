"""Diagnostic MCP tools: list targets, read DTCs, read Freeze Frame, and confirmed Clear DTCs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.diagnostics import BUILTIN_OBD2_TARGET, DiagnosticsProvider, DiagnosticTargetSpec
from nulz.mcp.errors import McpToolError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_diagnostics_runtime import (
    _close_connection_quietly,
    _compatibility_reason,
    _compatible_targets_for_scan,
    _confirm_diagnostic_tx,
    _default_tx_session,
    _DiagnosticsSnapshot,
    _find_matching_session,
    _format_diag_tool_error,
    _open_target_connection,
    _parse_frame_number,
    _parse_timeout,
    _preflight_target,
    _run_on_target,
    _serialize_dtc,
    _session_can_tx,
    _snapshot_diagnostics_context,
    _tx_ids_for_session,
    _tx_ids_for_targets,
)
from nulz.protocols.base import DtcEntry, ProtocolError, ProtocolSession, encode_j2012_dtc
from nulz.transport.base import (
    TransportConnection,
    TransportError,
    is_unsupported_protocol_error,
)
from nulz.transport.isotp import IsoTpError

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge


@dataclass(frozen=True)
class _ReadDtcsParams:
    include_pending: bool
    include_permanent: bool
    timeout_s: float
    custom_rationale: str


def _handle_list_diagnostic_targets(bridge: WorkbenchBridge) -> dict[str, Any]:
    snap = bridge.invoke(lambda: _snapshot_diagnostics_context(bridge))
    items = []
    for tgt in snap.targets:
        reason = _compatibility_reason(tgt, snap.adapter, snap.transport_reg)
        items.append(
            {
                "target_id": tgt.target_id,
                "name": tgt.name,
                "protocol_id": tgt.protocol_id,
                "transport_hint": tgt.transport_hint,
                "supports_clear": bool(tgt.supports_clear),
                "supports_freeze_frame": bool(tgt.supports_freeze_frame),
                "description": tgt.description,
                "compatible": not reason,
                "compatibility_reason": reason,
            }
        )
    sessions_out = []
    for sid, sess in snap.active_sessions.items():
        conn = getattr(sess, "connection", None)
        cfg = getattr(conn, "config", None)
        sessions_out.append(
            {
                "session_id": sid,
                "protocol_id": sess.protocol_id,
                "is_open": bool(getattr(sess, "is_open", False)),
                "listen_only": bool(getattr(cfg, "listen_only", True)),
            }
        )
    return {
        "adapter": {
            "provider_id": snap.adapter.provider_id,
            "interface": snap.adapter.interface,
            "channel": snap.adapter.channel,
            "bitrate": snap.adapter.bitrate,
            "live_bus_busy": bool(snap.adapter.live_bus_busy_reason),
            "live_bus_busy_reason": snap.adapter.live_bus_busy_reason,
        },
        "targets": items,
        "active_sessions": sessions_out,
    }


_MCP_SCAN_IO_ERRORS = (ProtocolError, TransportError, IsoTpError, TimeoutError, OSError)


@dataclass
class _McpScanState:
    dtcs_out: list[dict[str, Any]]
    responded: list[str]
    no_response: list[str]
    multi_bus: bool = False
    opened_any: bool = False
    first_open_error: Exception | None = None


def _scan_one_target(
    tgt: DiagnosticTargetSpec,
    snap: _DiagnosticsSnapshot,
    params: _ReadDtcsParams,
    shared_conn: TransportConnection | None,
    *,
    state: _McpScanState | None = None,
) -> list[dict[str, Any]] | None:
    if snap.proto_reg is None:
        raise McpToolError("No protocol registry configured.")
    conn = shared_conn
    owns = False
    multi_bus = bool(state.multi_bus) if state is not None else False
    if conn is None:
        try:
            conn = _open_target_connection(tgt, snap.adapter, snap.transport_reg)
        except _MCP_SCAN_IO_ERRORS as exc:
            if multi_bus and is_unsupported_protocol_error(exc):
                if state is not None and state.first_open_error is None:
                    state.first_open_error = exc
                return None
            raise
        owns = True
        if state is not None:
            state.opened_any = True
    try:
        proto_prov = snap.proto_reg.get(tgt.protocol_id)
        sess = proto_prov.create_session(conn, **dict(tgt.protocol_options or {}))
        with sess:
            dprov = DiagnosticsProvider(sess, catalog=snap.catalog)
            entries = dprov.read_dtcs(
                include_pending=params.include_pending,
                include_permanent=params.include_permanent,
                timeout_s=min(params.timeout_s, 1.0),
            )
        return [_serialize_dtc(e, module_name=tgt.name, target_id=tgt.target_id) for e in entries]
    except _MCP_SCAN_IO_ERRORS:
        if shared_conn is not None and not getattr(shared_conn, "is_open", True):
            raise
        return None
    finally:
        if owns:
            _close_connection_quietly(conn)


def _scan_mcp_group(
    group: list[DiagnosticTargetSpec],
    snap: _DiagnosticsSnapshot,
    params: _ReadDtcsParams,
    state: _McpScanState,
) -> None:
    can_share = (
        len(group) >= 2
        and {(t.transport_hint or "").strip().lower() for t in group} == {"can"}
        and not (
            snap.adapter.provider_id in ("j2534", "sm2") and snap.adapter.interface == "iso15765"
        )
    )
    shared_conn: TransportConnection | None = None
    try:
        if can_share:
            try:
                shared_conn = _open_target_connection(group[0], snap.adapter, snap.transport_reg)
            except _MCP_SCAN_IO_ERRORS as exc:
                if state.multi_bus and is_unsupported_protocol_error(exc):
                    if state.first_open_error is None:
                        state.first_open_error = exc
                    state.no_response.extend(t.target_id for t in group)
                    return
                raise
            state.opened_any = True
        for tgt in group:
            rows = _scan_one_target(
                tgt,
                snap,
                params,
                shared_conn,
                state=state,
            )
            if rows is not None:
                state.responded.append(tgt.target_id)
                state.dtcs_out.extend(rows)
            else:
                state.no_response.append(tgt.target_id)
    finally:
        if shared_conn is not None:
            _close_connection_quietly(shared_conn)


def _run_scan_loop(
    compat: list[DiagnosticTargetSpec],
    snap: _DiagnosticsSnapshot,
    params: _ReadDtcsParams,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    can_targets = [t for t in compat if (t.transport_hint or "").strip().lower() == "can"]
    other_targets = [t for t in compat if (t.transport_hint or "").strip().lower() != "can"]
    groups = [g for g in (can_targets, other_targets) if g]
    state = _McpScanState(dtcs_out=[], responded=[], no_response=[], multi_bus=len(groups) > 1)
    for group in groups:
        _scan_mcp_group(group, snap, params, state)
    if not state.opened_any and state.first_open_error is not None:
        raise state.first_open_error
    return state.dtcs_out, state.responded, state.no_response


def _scan_all_dtcs(
    bridge: WorkbenchBridge,
    snap: _DiagnosticsSnapshot,
    params: _ReadDtcsParams,
) -> dict[str, Any]:
    if snap.proto_reg is None:
        raise McpToolError("No protocol registry configured.")
    compat = _compatible_targets_for_scan(snap.targets, snap.adapter, snap.transport_reg)
    if not compat:
        raise McpToolError("No compatible diagnostic modules available for the current adapter.")
    if snap.adapter.live_bus_busy_reason:
        raise McpToolError(
            f"Adapter is busy ({snap.adapter.live_bus_busy_reason}). "
            "Stop the live telemetry stream first via control_can_connection(action='disconnect')."
        )
    approved, detail, _used = _confirm_diagnostic_tx(
        bridge,
        action=f"Scan DTCs across {len(compat)} compatible module(s)",
        rationale=params.custom_rationale
        or f"Read diagnostic trouble codes from {len(compat)} compatible vehicle modules",
        adapter=snap.adapter,
        tx_ids=_tx_ids_for_targets(compat),
        allow_session_grant=True,
    )
    if not approved:
        return {
            "scan_all": True,
            "approved": False,
            "reason": detail,
            "modules_scanned": [],
            "modules_responded": [],
            "no_response": [],
            "count": 0,
            "dtcs": [],
        }
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")

    dtcs_out, responded, no_response = _run_scan_loop(compat, snap, params)
    return {
        "scan_all": True,
        "approved": True,
        "modules_scanned": [t.target_id for t in compat],
        "modules_responded": responded,
        "no_response": no_response,
        "count": len(dtcs_out),
        "dtcs": dtcs_out,
    }


def _read_dtcs_from_session(
    bridge: WorkbenchBridge,
    snap: _DiagnosticsSnapshot,
    matched_sess: tuple[str, ProtocolSession],
    params: _ReadDtcsParams,
) -> dict[str, Any]:
    sid, sess = matched_sess
    if not _session_can_tx(sess):
        raise McpToolError(f"Active session {sid!r} is closed or in listen-only mode.")
    approved, detail, _used = _confirm_diagnostic_tx(
        bridge,
        action=f"Read DTCs on {sid}",
        rationale=params.custom_rationale
        or f"Read diagnostic trouble codes via active session {sid}",
        adapter=snap.adapter,
        tx_ids=_tx_ids_for_session(sess),
        allow_session_grant=True,
    )
    if not approved:
        return {
            "scan_all": False,
            "target_id": sid,
            "module": sid,
            "approved": False,
            "reason": detail,
            "count": 0,
            "dtcs": [],
        }
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    dprov = DiagnosticsProvider(sess, catalog=snap.catalog)
    try:
        entries = dprov.read_dtcs(
            include_pending=params.include_pending,
            include_permanent=params.include_permanent,
            timeout_s=params.timeout_s,
        )
    except Exception as exc:
        raise _format_diag_tool_error(exc, action="Read DTCs", target_name=sid) from exc
    dtcs_out = [_serialize_dtc(e, module_name=sid, target_id=sid) for e in entries]
    return {
        "scan_all": False,
        "approved": True,
        "target_id": sid,
        "module": sid,
        "protocol_id": sess.protocol_id,
        "count": len(dtcs_out),
        "dtcs": dtcs_out,
    }


def _read_dtcs_from_target(
    bridge: WorkbenchBridge,
    snap: _DiagnosticsSnapshot,
    tgt: DiagnosticTargetSpec,
    params: _ReadDtcsParams,
) -> dict[str, Any]:
    _preflight_target(tgt, snap)
    approved, detail, _used = _confirm_diagnostic_tx(
        bridge,
        action=f"Read DTCs on {tgt.name}",
        rationale=params.custom_rationale or f"Read diagnostic trouble codes from {tgt.name}",
        adapter=snap.adapter,
        tx_ids=_tx_ids_for_targets((tgt,)),
        allow_session_grant=True,
    )
    if not approved:
        return {
            "scan_all": False,
            "target_id": tgt.target_id,
            "module": tgt.name,
            "approved": False,
            "reason": detail,
            "count": 0,
            "dtcs": [],
        }
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    try:
        entries = _run_on_target(
            tgt,
            snap,
            lambda dprov: dprov.read_dtcs(
                include_pending=params.include_pending,
                include_permanent=params.include_permanent,
                timeout_s=params.timeout_s,
            ),
        )
    except McpToolError:
        raise
    except Exception as exc:
        raise _format_diag_tool_error(exc, action="Read DTCs", target_name=tgt.name) from exc

    dtcs_out = [_serialize_dtc(e, module_name=tgt.name, target_id=tgt.target_id) for e in entries]
    return {
        "scan_all": False,
        "approved": True,
        "target_id": tgt.target_id,
        "module": tgt.name,
        "protocol_id": tgt.protocol_id,
        "count": len(dtcs_out),
        "dtcs": dtcs_out,
    }


def _handle_read_dtcs(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    scan_all = bool(args.get("scan_all", False))
    target_id = str(args.get("target_id") or "").strip()
    if scan_all and target_id:
        raise McpToolError("Specify either scan_all=true or target_id, not both.")
    params = _ReadDtcsParams(
        include_pending=bool(args.get("include_pending", True)),
        include_permanent=bool(args.get("include_permanent", False)),
        timeout_s=_parse_timeout(args, 1.5),
        custom_rationale=str(args.get("rationale") or "").strip(),
    )

    snap = bridge.invoke(lambda: _snapshot_diagnostics_context(bridge))
    if scan_all:
        return _scan_all_dtcs(bridge, snap, params)

    by_id = {t.target_id.lower(): t for t in snap.targets}
    matched_sess = (
        _find_matching_session(target_id, snap.active_sessions)
        if target_id
        else _default_tx_session(snap.active_sessions)
    )
    if matched_sess is not None and (not target_id or target_id.lower() not in by_id):
        return _read_dtcs_from_session(bridge, snap, matched_sess, params)

    if target_id:
        tgt = by_id.get(target_id.lower())
        if tgt is None:
            avail = ", ".join(t.target_id for t in snap.targets) or "(none)"
            raise McpToolError(f"Unknown target_id {target_id!r}. Available: {avail}")
    else:
        compat = _compatible_targets_for_scan(snap.targets, snap.adapter, snap.transport_reg)
        fallback = by_id.get(BUILTIN_OBD2_TARGET.target_id) or (
            snap.targets[0] if snap.targets else None
        )
        tgt = compat[0] if compat else fallback
        if tgt is None:
            raise McpToolError("No diagnostic targets are registered.")
    return _read_dtcs_from_target(bridge, snap, tgt, params)


@dataclass(frozen=True)
class _FreezeFrameParams:
    dtc_entry: DtcEntry | None
    frame_number: int
    timeout_s: float
    custom_rationale: str


def _read_freeze_frame_from_session(
    bridge: WorkbenchBridge,
    snap: _DiagnosticsSnapshot,
    matched_sess: tuple[str, ProtocolSession],
    params: _FreezeFrameParams,
) -> dict[str, Any]:
    sid, sess = matched_sess
    if not _session_can_tx(sess):
        raise McpToolError(f"Active session {sid!r} is closed or in listen-only mode.")
    approved, detail, _used = _confirm_diagnostic_tx(
        bridge,
        action=f"Read Freeze Frame on {sid}",
        rationale=params.custom_rationale or f"Read freeze frame snapshot via active session {sid}",
        adapter=snap.adapter,
        tx_ids=_tx_ids_for_session(sess),
        allow_session_grant=True,
    )
    if not approved:
        return {"target_id": sid, "approved": False, "reason": detail, "fields": []}
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    dprov = DiagnosticsProvider(sess, catalog=snap.catalog)
    try:
        ff = dprov.read_freeze_frame(
            dtc_entry=params.dtc_entry,
            frame_number=params.frame_number,
            timeout_s=params.timeout_s,
        )
    except Exception as exc:
        raise _format_diag_tool_error(exc, action="Read Freeze Frame", target_name=sid) from exc
    return {
        "approved": True,
        "target_id": sid,
        "protocol_id": ff.protocol_id,
        "dtc_code": ff.dtc_code,
        "frame_number": params.frame_number,
        "note": ff.note,
        "fields": [{"name": f.name, "value": f.value, "unit": f.unit} for f in ff.fields],
    }


def _read_freeze_frame_from_target(
    bridge: WorkbenchBridge,
    snap: _DiagnosticsSnapshot,
    tgt: DiagnosticTargetSpec,
    params: _FreezeFrameParams,
) -> dict[str, Any]:
    if not tgt.supports_freeze_frame:
        raise McpToolError(f"{tgt.name} does not support Freeze Frame snapshots.")
    _preflight_target(tgt, snap)
    approved, detail, _used = _confirm_diagnostic_tx(
        bridge,
        action=f"Read Freeze Frame on {tgt.name}",
        rationale=params.custom_rationale or f"Read freeze frame snapshot from {tgt.name}",
        adapter=snap.adapter,
        tx_ids=_tx_ids_for_targets((tgt,)),
        allow_session_grant=True,
    )
    if not approved:
        return {
            "target_id": tgt.target_id,
            "module": tgt.name,
            "approved": False,
            "reason": detail,
            "fields": [],
        }
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    try:
        ff = _run_on_target(
            tgt,
            snap,
            lambda dprov: dprov.read_freeze_frame(
                dtc_entry=params.dtc_entry,
                frame_number=params.frame_number,
                timeout_s=params.timeout_s,
            ),
        )
    except McpToolError:
        raise
    except Exception as exc:
        raise _format_diag_tool_error(
            exc, action="Read Freeze Frame", target_name=tgt.name
        ) from exc
    return {
        "approved": True,
        "target_id": tgt.target_id,
        "module": tgt.name,
        "protocol_id": ff.protocol_id,
        "dtc_code": ff.dtc_code,
        "frame_number": params.frame_number,
        "note": ff.note,
        "fields": [{"name": f.name, "value": f.value, "unit": f.unit} for f in ff.fields],
    }


def _handle_read_freeze_frame(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    target_id = str(args.get("target_id") or "").strip()
    dtc_code = str(args.get("dtc_code") or "").strip().upper()
    dtc_entry: DtcEntry | None = None
    if dtc_code:
        encoded = encode_j2012_dtc(dtc_code)
        if encoded is None:
            raise McpToolError(
                f"Invalid dtc_code {dtc_code!r} "
                "(expected SAE J2012 or UDS format like 'P0300' or 'P0300-12')."
            )
        raw_code, _is_16bit = encoded
        dtc_entry = DtcEntry(code=dtc_code, raw_code=raw_code)
    params = _FreezeFrameParams(
        dtc_entry=dtc_entry,
        frame_number=_parse_frame_number(args, 0),
        timeout_s=_parse_timeout(args, 1.5),
        custom_rationale=str(args.get("rationale") or "").strip(),
    )

    snap = bridge.invoke(lambda: _snapshot_diagnostics_context(bridge))
    by_id = {t.target_id.lower(): t for t in snap.targets}
    matched_sess = (
        _find_matching_session(target_id, snap.active_sessions)
        if target_id
        else _default_tx_session(snap.active_sessions)
    )
    if matched_sess is not None and (not target_id or target_id.lower() not in by_id):
        return _read_freeze_frame_from_session(bridge, snap, matched_sess, params)

    eff_tid = target_id.lower() if target_id else BUILTIN_OBD2_TARGET.target_id
    tgt = by_id.get(eff_tid)
    if tgt is None:
        avail = ", ".join(t.target_id for t in snap.targets) or "(none)"
        raise McpToolError(f"Unknown target_id {target_id or eff_tid!r}. Available: {avail}")
    return _read_freeze_frame_from_target(bridge, snap, tgt, params)


def _resolve_clear_target(
    snap: _DiagnosticsSnapshot, target_id: str
) -> tuple[DiagnosticTargetSpec | None, tuple[str, ProtocolSession] | None, str, str]:
    by_id = {t.target_id.lower(): t for t in snap.targets}
    matched_sess = _find_matching_session(target_id, snap.active_sessions)
    tgt = by_id.get(target_id.lower())
    if tgt is not None:
        if not tgt.supports_clear:
            raise McpToolError(f"{tgt.name} does not support clearing DTCs.")
        _preflight_target(tgt, snap)
        return tgt, matched_sess, tgt.name, tgt.target_id
    if matched_sess is not None:
        if not _session_can_tx(matched_sess[1]):
            raise McpToolError(
                f"Active session {matched_sess[0]!r} is closed or in listen-only mode."
            )
        return None, matched_sess, matched_sess[0], target_id
    avail = ", ".join(t.target_id for t in snap.targets) or "(none)"
    raise McpToolError(f"Unknown target_id {target_id!r}. Available: {avail}")


def _handle_clear_dtcs(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")
    target_id = str(args.get("target_id") or "").strip()
    if not target_id:
        raise McpToolError(
            "target_id is required for clear_dtcs (clearing is scoped to a single module)."
        )
    rationale = str(args.get("rationale") or "").strip()
    if not rationale:
        raise McpToolError("rationale is required for clear_dtcs.")
    timeout_s = _parse_timeout(args, 2.0)

    snap = bridge.invoke(lambda: _snapshot_diagnostics_context(bridge))
    tgt, matched_sess, display_target, resolved_id = _resolve_clear_target(snap, target_id)

    approved, detail, _used = _confirm_diagnostic_tx(
        bridge,
        action=f"Clear DTCs on {display_target}",
        rationale=rationale,
        adapter=snap.adapter,
        tx_ids=(),
        allow_session_grant=False,
    )
    if not approved:
        return {
            "target_id": resolved_id,
            "module": display_target,
            "approved": False,
            "cleared": False,
            "reason": detail,
        }
    if bridge.invoke(bridge.is_flashing_active):
        raise McpToolError("Blocked while ECU flashing is active.")

    try:
        if tgt is None and matched_sess is not None:
            dprov = DiagnosticsProvider(matched_sess[1], catalog=snap.catalog)
            dprov.clear_dtcs(confirmed=True, timeout_s=timeout_s)
        elif tgt is not None:
            _run_on_target(
                tgt,
                snap,
                lambda dprov: dprov.clear_dtcs(confirmed=True, timeout_s=timeout_s),
            )
    except McpToolError:
        raise
    except Exception as exc:
        raise _format_diag_tool_error(exc, action="Clear DTCs", target_name=display_target) from exc

    return {
        "target_id": resolved_id,
        "module": display_target,
        "approved": True,
        "cleared": True,
        "detail": detail,
    }


def register_diagnostics_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register diagnostic DTC and Freeze Frame MCP tools."""
    registry.register(
        ToolSpec(
            name="list_diagnostic_targets",
            description=(
                "List available vehicle diagnostic modules/targets (OBD-II and platform plugins), "
                "their compatibility with the current adapter, and any active diagnostic sessions."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda _args: _handle_list_diagnostic_targets(bridge),
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            name="read_dtcs",
            description=(
                "Read Diagnostic Trouble Codes (DTCs) with human-readable descriptions from a "
                "specific module (target_id) or scan all compatible vehicle modules "
                "(scan_all=true). Transmits active diagnostic requests on the bus and requires "
                "operator confirmation (supports session-level TX ID grants)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": (
                            "Diagnostic target_id from list_diagnostic_targets "
                            "(omit with scan_all=true)."
                        ),
                    },
                    "scan_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "Scan every compatible vehicle module on the current bus.",
                    },
                    "include_pending": {
                        "type": "boolean",
                        "default": True,
                        "description": "OBD-II only: include pending (unconfirmed) DTCs.",
                    },
                    "include_permanent": {
                        "type": "boolean",
                        "default": False,
                        "description": "OBD-II only: include permanent emissions DTCs.",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Optional reason shown in the operator confirmation prompt.",
                    },
                    "timeout_s": {
                        "type": "number",
                        "default": 1.5,
                        "description": "Per-request timeout in seconds (0.2..10.0).",
                    },
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_read_dtcs(bridge, args),
            read_only=False,
        )
    )
    registry.register(
        ToolSpec(
            name="read_freeze_frame",
            description=(
                "Read the Freeze Frame sensor snapshot for a stored DTC from a supporting module "
                "(e.g. core.obd2.standard or an active UDS session). Transmits active diagnostic "
                "requests and requires operator confirmation (supports session-level TX ID grants)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": (
                            "Diagnostic target_id (defaults to active session or "
                            "core.obd2.standard)."
                        ),
                    },
                    "dtc_code": {
                        "type": "string",
                        "description": (
                            "Optional DTC code (e.g. 'P0300' or 'P0300-12') for UDS snapshot "
                            "lookup."
                        ),
                    },
                    "frame_number": {
                        "type": "integer",
                        "default": 0,
                        "description": "Freeze frame record number (default 0).",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Optional reason shown in the operator confirmation prompt.",
                    },
                    "timeout_s": {
                        "type": "number",
                        "default": 1.5,
                        "description": "Request timeout in seconds (0.2..10.0).",
                    },
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_read_freeze_frame(bridge, args),
            read_only=False,
        )
    )
    registry.register(
        ToolSpec(
            name="clear_dtcs",
            description=(
                "Clear stored/pending DTCs and freeze frames on a single specified module. "
                "Mutates ECU diagnostic state and always requires explicit per-call operator "
                "confirmation."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": "Exact target_id of the single module to clear.",
                    },
                    "rationale": {
                        "type": "string",
                        "description": (
                            "Human-readable reason shown to the operator in the confirmation "
                            "prompt."
                        ),
                    },
                    "timeout_s": {
                        "type": "number",
                        "default": 2.0,
                        "description": "Request timeout in seconds (0.2..10.0).",
                    },
                },
                "required": ["target_id", "rationale"],
                "additionalProperties": False,
            },
            handler=lambda args: _handle_clear_dtcs(bridge, args),
            read_only=False,
        )
    )


__all__ = ["register_diagnostics_tools"]
