"""Runtime helpers, target transport setup, and confirmation gates for diagnostic MCP tools."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticsProvider,
    DiagnosticTargetSpec,
    DtcDescriptionCatalog,
    format_diagnostic_error,
)
from nulz.mcp.bridge import CanTxConfirmationRequest, bus_exclusive_block_reason
from nulz.mcp.bus_arbiter import acquire_bus_access, evaluate_can_tx
from nulz.mcp.errors import McpToolError
from nulz.protocols.base import DtcEntry, ProtocolSession

if TYPE_CHECKING:
    from nulz_studio_sdk.api_providers import DiagnosticsRegistry

    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.protocols.base import ProtocolRegistry
    from nulz.transport.base import TransportConfig, TransportConnection, TransportRegistry

_LOGGER = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass(frozen=True)
class _DiagAdapterInfo:
    provider_id: str
    interface: str
    channel: str
    bitrate: int
    reset_channel: bool
    live_bus_busy_reason: str
    source_generation: int
    transport_options: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class _DiagnosticsSnapshot:
    adapter: _DiagAdapterInfo
    targets: list[DiagnosticTargetSpec]
    active_sessions: dict[str, ProtocolSession]
    transport_reg: TransportRegistry | None
    proto_reg: ProtocolRegistry | None
    catalog: DtcDescriptionCatalog
    diag_reg: DiagnosticsRegistry | None = None
    session_meta: Mapping[str, Any] = field(default_factory=dict)
    controller: object = None
    bridge: WorkbenchBridge | None = None


def _opt_int(options: Mapping[str, object] | None, key: str, default: int = -1) -> int:
    if options is None or not options:
        return default
    raw = options.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    if not isinstance(raw, (int, str)):
        return default
    try:
        return int(raw, 0) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        return default


def _transport_kind_for(provider_id: str, interface: str) -> str:
    pid = (provider_id or "").strip().lower()
    iface = (interface or "").strip().lower()
    if pid == "serial-kline" or iface in ("kline", "iso9141", "iso14230"):
        return "kline"
    if pid in ("python-can", "gs_usb", "j2534", "sm2") or iface in (
        "can",
        "iso15765",
        "pcan",
        "socketcan",
        "slcan",
        "kvaser",
        "vector",
        "virtual",
    ):
        return "can"
    return ""


def _build_adapter_info(
    ctrl: object,
    *,
    service_action_active: bool = False,
) -> _DiagAdapterInfo:
    provider_id = str(getattr(ctrl, "transport_provider", "") or "").strip().lower()
    interface = str(getattr(ctrl, "transport_interface", "") or "").strip().lower()
    channel = str(getattr(ctrl, "pcan_channel", "") or "").strip()
    bitrate = int(getattr(ctrl, "bitrate", 500_000) or 500_000)
    reset_channel = bool(getattr(ctrl, "pcan_reset_channel", False))
    source_generation = int(getattr(ctrl, "generation", 0) or 0)

    worker = getattr(ctrl, "worker", None)
    worker_name = getattr(worker, "name", "")
    source_is_active_fn = getattr(ctrl, "source_is_active", None)
    source_active = bool(source_is_active_fn()) if callable(source_is_active_fn) else False
    has_proto_fn = getattr(ctrl, "has_primary_protocol_session", None)
    has_primary_proto = bool(has_proto_fn()) if callable(has_proto_fn) else False
    proto_connecting_fn = getattr(ctrl, "is_primary_protocol_connecting", None)
    proto_connecting = bool(proto_connecting_fn()) if callable(proto_connecting_fn) else False
    live_can = bool(
        source_active
        and not has_primary_proto
        and getattr(ctrl, "player", None) is None
        and getattr(ctrl, "replay_loading", None) is None
        and worker_name != "replay-loader"
        and not bool(getattr(ctrl, "demo_source", False))
    )
    retiring_live_fn = getattr(ctrl, "active_retiring_live_workers", None)
    retiring_live = bool(retiring_live_fn()) if callable(retiring_live_fn) else False
    bus_rec = getattr(ctrl, "bus_recording", None)
    bus_rec_active = bool(bus_rec.is_active()) if bus_rec is not None else False

    busy_parts: list[str] = []
    if proto_connecting:
        busy_parts.append("diagnostic protocol polling session is connecting")
    elif has_primary_proto:
        p_label = provider_id or "protocol"
        c_label = channel or "adapter"
        busy_parts.append(f"live diagnostic protocol session active on {p_label} ({c_label})")
    elif live_can:
        p_label = provider_id or "can"
        i_label = interface or "can"
        c_label = channel or "adapter"
        busy_parts.append(f"live CAN stream active on {p_label}/{i_label} ({c_label})")
    elif retiring_live:
        busy_parts.append("previous live CAN worker is still shutting down")
    if bus_rec_active:
        busy_parts.append("active CAN bus recording")
    if service_action_active:
        busy_parts.append("active service function session")
    ext_conflict_fn = getattr(ctrl, "external_bus_conflict_reason", None)
    if callable(ext_conflict_fn) and provider_id:
        ext_conflict = ext_conflict_fn(provider_id, channel)
        if isinstance(ext_conflict, str) and ext_conflict:
            busy_parts.append(ext_conflict)
    raw_opts = getattr(ctrl, "transport_options", None)
    opts_tuple = (
        tuple(sorted((str(k), v) for k, v in raw_opts.items()))
        if isinstance(raw_opts, Mapping)
        else ()
    )
    return _DiagAdapterInfo(
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        bitrate=bitrate,
        reset_channel=reset_channel,
        live_bus_busy_reason=", ".join(busy_parts),
        source_generation=source_generation,
        transport_options=opts_tuple,
    )


def _collect_targets(
    proto_reg: ProtocolRegistry | None,
    diag_reg: object,
) -> list[DiagnosticTargetSpec]:
    registered_protos = (
        {p.protocol_id.strip().lower() for p in proto_reg.providers()}
        if proto_reg is not None
        else set()
    )
    targets: list[DiagnosticTargetSpec] = []
    seen: set[str] = set()
    if BUILTIN_OBD2_TARGET.protocol_id in registered_protos:
        targets.append(BUILTIN_OBD2_TARGET)
        seen.add(BUILTIN_OBD2_TARGET.target_id.lower())
    diag_targets_fn = getattr(diag_reg, "diagnostic_targets", None)
    if callable(diag_targets_fn):
        for tgt in diag_targets_fn():
            tid = tgt.target_id.strip().lower()
            if tid in seen or tgt.protocol_id.strip().lower() not in registered_protos:
                continue
            seen.add(tid)
            targets.append(tgt)
    targets.sort(key=lambda t: (int(t.order), t.name.lower(), t.target_id.lower()))
    return targets


def _snapshot_diagnostics_context(bridge: WorkbenchBridge) -> _DiagnosticsSnapshot:
    """Capture immutable diagnostic registries, targets, sessions, and adapter config."""
    ctrl = bridge.controller()
    host = getattr(ctrl, "plugin_host", None)
    transport_reg = getattr(ctrl, "transport_registry", None)
    proto_reg = getattr(ctrl, "protocol_registry", None)
    diag_reg = getattr(host, "diagnostics", None) if host is not None else None

    svc_fn = getattr(bridge, "is_service_action_active", None)
    service_active = bool(svc_fn()) if callable(svc_fn) else False
    adapter = _build_adapter_info(ctrl, service_action_active=service_active)
    targets = _collect_targets(proto_reg, diag_reg)

    active_sessions: dict[str, ProtocolSession] = {}
    session_meta: dict[str, Any] = {}
    raw_sessions = getattr(ctrl, "_protocol_sessions", None)
    meta_fn = getattr(ctrl, "protocol_session_meta", None)
    if isinstance(raw_sessions, Mapping):
        for sid, entry in raw_sessions.items():
            sess = entry[0] if isinstance(entry, tuple) and entry else entry
            if isinstance(sess, ProtocolSession):
                sid_str = str(sid)
                active_sessions[sid_str] = sess
                meta = meta_fn(sid_str) if callable(meta_fn) else None
                if meta is not None:
                    session_meta[sid_str] = meta

    providers = diag_reg.providers() if diag_reg is not None else ()
    catalog = DtcDescriptionCatalog(
        logger_def=getattr(ctrl, "logger_xml_definition", None),
        rom_session=bridge.rom_session(),
        providers=providers,
    )
    return _DiagnosticsSnapshot(
        adapter=adapter,
        targets=targets,
        active_sessions=active_sessions,
        transport_reg=transport_reg,
        proto_reg=proto_reg,
        catalog=catalog,
        diag_reg=diag_reg,
        session_meta=session_meta,
        controller=ctrl,
        bridge=bridge,
    )


def _compatibility_reason(
    target: DiagnosticTargetSpec,
    adapter: _DiagAdapterInfo,
    transport_reg: TransportRegistry | None,
) -> str:
    if transport_reg is None:
        return "No transport registry configured."
    if not adapter.provider_id:
        return "No adapter configured."
    try:
        prov = transport_reg.get(adapter.provider_id)
    except KeyError:
        return f"Transport provider {adapter.provider_id!r} is not available."
    hint = (target.transport_hint or "").strip().lower()
    caps = getattr(prov, "capabilities", None)
    reason = ""
    if hint == "can" and caps is not None and not (caps.can_frames or caps.isotp_native):
        reason = f"Requires CAN adapter (current: {adapter.provider_id})."
    elif hint == "kline" and caps is not None and not caps.kline_bytes:
        reason = f"Requires K-Line adapter (current: {adapter.provider_id})."
    elif not adapter.channel:
        reason = "No adapter channel configured."
    return reason


def _provider_capabilities(
    adapter: _DiagAdapterInfo,
    transport_reg: TransportRegistry | None,
) -> object:
    if transport_reg is None or not adapter.provider_id:
        return None
    try:
        prov = transport_reg.get(adapter.provider_id)
    except KeyError:
        return None
    return getattr(prov, "capabilities", None)


def _compatible_targets_for_scan(
    targets: list[DiagnosticTargetSpec],
    adapter: _DiagAdapterInfo,
    transport_reg: TransportRegistry | None,
) -> list[DiagnosticTargetSpec]:
    caps = _provider_capabilities(adapter, transport_reg)
    cur_kind = (
        "" if caps is not None else _transport_kind_for(adapter.provider_id, adapter.interface)
    )
    out: list[DiagnosticTargetSpec] = []
    for tgt in targets:
        if _compatibility_reason(tgt, adapter, transport_reg):
            continue
        hint = (tgt.transport_hint or "").strip().lower()
        if cur_kind and hint and hint != cur_kind:
            continue
        out.append(tgt)
    has_native_ecm = any(
        t.target_id != BUILTIN_OBD2_TARGET.target_id
        and (t.transport_hint or "").strip().lower() == "can"
        and _opt_int(t.protocol_options, "tx_id") == 0x7E0
        and _opt_int(t.protocol_options, "rx_id") == 0x7E8
        for t in out
    )
    if has_native_ecm:
        out = [t for t in out if t.target_id != BUILTIN_OBD2_TARGET.target_id]
    return out


def _preflight_target(
    target: DiagnosticTargetSpec,
    snap: _DiagnosticsSnapshot,
) -> None:
    if snap.proto_reg is None:
        raise McpToolError("No protocol registry configured.")
    if snap.transport_reg is None:
        raise McpToolError("No transport registry configured.")
    reason = _compatibility_reason(target, snap.adapter, snap.transport_reg)
    if reason:
        raise McpToolError(f"{target.name}: {reason}")
    if snap.adapter.live_bus_busy_reason:
        raise McpToolError(
            f"Adapter is busy ({snap.adapter.live_bus_busy_reason}). "
            "Stop the live telemetry stream first via control_can_connection(action='disconnect')."
        )


def _build_target_transport_config(
    target: DiagnosticTargetSpec,
    adapter: _DiagAdapterInfo,
) -> TransportConfig:
    from nulz.diagnostics import build_target_transport_config  # noqa: PLC0415

    return build_target_transport_config(
        target,
        provider_id=adapter.provider_id,
        interface=adapter.interface,
        channel=adapter.channel,
        bitrate=adapter.bitrate,
        reset_channel=adapter.reset_channel,
        transport_options=dict(adapter.transport_options),
    )


def _open_target_connection(
    target: DiagnosticTargetSpec,
    adapter: _DiagAdapterInfo,
    transport_reg: TransportRegistry | None,
) -> TransportConnection:
    if transport_reg is None:
        raise McpToolError("No transport registry configured.")
    reason = _compatibility_reason(target, adapter, transport_reg)
    if reason:
        raise McpToolError(f"{target.name}: {reason}")
    if adapter.live_bus_busy_reason:
        if "control_bus_connection" in adapter.live_bus_busy_reason:
            raise McpToolError(f"Adapter is busy ({adapter.live_bus_busy_reason}).")
        raise McpToolError(
            f"Adapter is busy ({adapter.live_bus_busy_reason}). "
            "Stop the live telemetry stream first via control_can_connection(action='disconnect')."
        )
    prov = transport_reg.get(adapter.provider_id)
    cfg = _build_target_transport_config(target, adapter)
    conn = prov.open(cfg)
    if not getattr(conn, "is_open", False):
        conn.open()
    return conn


def _close_connection_quietly(conn: TransportConnection) -> None:
    try:
        conn.close()
    except Exception:
        _LOGGER.debug("Diagnostic transport close failed", exc_info=True)


def _make_diag_provider(
    session: ProtocolSession,
    snap: _DiagnosticsSnapshot,
    *,
    target_id: str | None = None,
) -> DiagnosticsProvider:
    return DiagnosticsProvider.for_session(
        session,
        catalog=snap.catalog,
        target_id=target_id,
        diagnostics_registry=snap.diag_reg,
    )


def _verify_adapter_still_ready(
    expected: _DiagAdapterInfo,
    ctrl: object,
    *,
    service_action_active: bool,
) -> None:
    if not hasattr(ctrl, "source_is_active"):
        return
    fresh = _build_adapter_info(ctrl, service_action_active=service_action_active)
    if fresh.live_bus_busy_reason:
        if "control_bus_connection" in fresh.live_bus_busy_reason:
            raise McpToolError(f"Adapter is busy ({fresh.live_bus_busy_reason}).")
        raise McpToolError(
            f"Adapter is busy ({fresh.live_bus_busy_reason}). "
            "Stop the live telemetry stream first via "
            "control_can_connection(action='disconnect')."
        )
    if fresh.source_generation != expected.source_generation or (
        fresh.provider_id,
        fresh.interface,
        fresh.channel,
        fresh.bitrate,
    ) != (
        expected.provider_id,
        expected.interface,
        expected.channel,
        expected.bitrate,
    ):
        raise McpToolError(
            "CAN/diagnostic adapter state changed while waiting for bus access; "
            "retry the diagnostic request."
        )


def _recheck_bus_ready_after_acquire(snap: _DiagnosticsSnapshot) -> None:
    bridge = snap.bridge
    if bridge is not None:

        def _check() -> None:
            block_reason = bus_exclusive_block_reason(bridge)
            if block_reason is not None:
                raise McpToolError(block_reason)
            ctrl = bridge.controller()
            svc_fn = getattr(bridge, "is_service_action_active", None)
            service_active = bool(svc_fn()) if callable(svc_fn) else False
            _verify_adapter_still_ready(snap.adapter, ctrl, service_action_active=service_active)

        bridge.invoke(_check)
        return
    ctrl = snap.controller
    if ctrl is None:
        return
    if getattr(ctrl, "bus_exclusive_active", False):
        raise McpToolError("Blocked while an exclusive bus operation is active.")
    _verify_adapter_still_ready(snap.adapter, ctrl, service_action_active=False)


def _run_on_target(
    target: DiagnosticTargetSpec,
    snap: _DiagnosticsSnapshot,
    fn: Callable[[DiagnosticsProvider], T],
) -> T:
    with acquire_bus_access(snap.controller or snap, f"diagnostics:{target.target_id}"):
        _recheck_bus_ready_after_acquire(snap)
        _preflight_target(target, snap)
        if snap.proto_reg is None:
            raise McpToolError("No protocol registry configured.")
        conn = _open_target_connection(target, snap.adapter, snap.transport_reg)
        try:
            proto_prov = snap.proto_reg.get(target.protocol_id)
            sess = proto_prov.create_session(conn, **dict(target.protocol_options or {}))
            with sess:
                dprov = _make_diag_provider(sess, snap, target_id=target.target_id)
                return fn(dprov)
        finally:
            _close_connection_quietly(conn)


def _serialize_dtc(
    entry: DtcEntry,
    *,
    module_name: str,
    target_id: str,
) -> dict[str, Any]:
    raw_int = int(entry.raw_code)
    return {
        "module": module_name,
        "target_id": target_id,
        "code": entry.code,
        "status": entry.status,
        "description": entry.description,
        "raw_code_hex": f"0x{raw_int:06X}" if raw_int > 0xFFFF else f"0x{raw_int:04X}",
        "status_byte_hex": (
            f"0x{int(entry.status_byte):02X}" if entry.status_byte is not None else None
        ),
    }


def _session_can_tx(sess: ProtocolSession) -> bool:
    conn = getattr(sess, "connection", None)
    cfg = getattr(conn, "config", None)
    return bool(
        getattr(sess, "is_open", False)
        and getattr(conn, "is_open", False)
        and not bool(getattr(cfg, "listen_only", True))
    )


def _resolved_session_target_id(sid: str, snap: _DiagnosticsSnapshot) -> str:
    meta = snap.session_meta.get(sid)
    meta_tid = str(getattr(meta, "target_id", "") or "").strip() if meta is not None else ""
    return meta_tid or sid


def _resolved_session_module_name(sid: str, snap: _DiagnosticsSnapshot) -> str:
    meta = snap.session_meta.get(sid)
    meta_name = str(getattr(meta, "display_name", "") or "").strip() if meta is not None else ""
    return meta_name or sid


def _run_with_mcp_borrowed_session(
    snap: _DiagnosticsSnapshot,
    sid: str,
    sess: ProtocolSession,
    fn: Callable[[ProtocolSession], T],
    *,
    mutating: bool = False,
) -> T:
    with acquire_bus_access(snap.controller or snap, f"diagnostics_session:{sid}"):
        borrow_fn = getattr(snap.controller, "borrow_protocol_session", None)
        if callable(borrow_fn):
            with borrow_fn(sid, mutating=mutating) as borrowed:
                return fn(borrowed)
        return fn(sess)


def _find_matching_session(
    target_id: str,
    active_sessions: Mapping[str, ProtocolSession],
    session_meta: Mapping[str, Any] | None = None,
) -> tuple[str, ProtocolSession] | None:
    if not active_sessions:
        return None
    tid = target_id.strip().lower()
    if tid in active_sessions:
        return tid, active_sessions[tid]
    for sid, sess in active_sessions.items():
        if sid.lower() == tid:
            return sid, sess
        meta = session_meta.get(sid) if isinstance(session_meta, Mapping) else None
        meta_tid = (
            str(getattr(meta, "target_id", "") or "").strip().lower() if meta is not None else ""
        )
        if meta_tid:
            if meta_tid == tid:
                return sid, sess
            continue
        if (sess.protocol_id or "").strip().lower() == tid:
            return sid, sess
    return None


def _default_tx_session(
    active_sessions: Mapping[str, ProtocolSession],
) -> tuple[str, ProtocolSession] | None:
    for sid, sess in active_sessions.items():
        if _session_can_tx(sess):
            return sid, sess
    return None


def _tx_ids_for_targets(targets: Sequence[DiagnosticTargetSpec]) -> tuple[int, ...]:
    ids: set[int] = set()
    for tgt in targets:
        tx_id = _opt_int(tgt.protocol_options, "tx_id")
        if tx_id >= 0:
            ids.add(tx_id)
    return tuple(sorted(ids))


def _tx_ids_for_session(sess: ProtocolSession) -> tuple[int, ...]:
    raw = getattr(sess, "tx_id", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return (raw,)
    return ()


def _confirm_diagnostic_tx(  # noqa: PLR0913
    bridge: WorkbenchBridge,
    *,
    action: str,
    rationale: str,
    adapter: _DiagAdapterInfo,
    tx_ids: tuple[int, ...] = (),
    allow_session_grant: bool = True,
) -> tuple[bool, str, bool]:
    """Gate active diagnostic bus TX through ``CanTxGate`` (fail-closed without confirmer)."""
    iface_desc = (
        f"{adapter.provider_id}:{adapter.interface}:{adapter.channel}".strip(":")
        or "active-session"
    )
    can_grant = bool(allow_session_grant and tx_ids)
    req = CanTxConfirmationRequest(
        kind="send_frames" if can_grant else "control_connection",
        action=action,
        rationale=rationale,
        interface=iface_desc,
        bitrate=adapter.bitrate,
        ack_mode=True,
        tx_ids=tx_ids,
        allow_session_grant=can_grant,
        source_generation=adapter.source_generation,
    )
    return evaluate_can_tx(bridge, req)


def _parse_timeout(args: Mapping[str, Any], default: float) -> float:
    raw = args.get("timeout_s", default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise McpToolError("timeout_s must be numeric.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise McpToolError("timeout_s must be numeric.") from exc
    if not (0.2 <= val <= 10.0):
        raise McpToolError("timeout_s must be between 0.2 and 10.0 seconds.")
    return val


def _parse_frame_number(args: Mapping[str, Any], default: int = 0) -> int:
    raw = args.get("frame_number", default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise McpToolError("frame_number must be an integer in 0..255.")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise McpToolError("frame_number must be an integer in 0..255.") from exc
    if not (0 <= val <= 0xFF):
        raise McpToolError("frame_number must be in 0..255.")
    return val


def _format_diag_tool_error(exc: Exception, *, action: str, target_name: str) -> McpToolError:
    u_msg, tech = format_diagnostic_error(exc, action=action, target_name=target_name)
    msg = f"{u_msg} [{tech}]" if tech and tech not in u_msg else u_msg
    return McpToolError(msg)


def _resolve_clear_target(
    snap: _DiagnosticsSnapshot, target_id: str
) -> tuple[DiagnosticTargetSpec | None, tuple[str, ProtocolSession] | None, str, str]:
    by_id = {t.target_id.lower(): t for t in snap.targets}
    matched_sess = _find_matching_session(target_id, snap.active_sessions, snap.session_meta)
    tgt = by_id.get(target_id.lower())
    if matched_sess is not None:
        if tgt is not None and not tgt.supports_clear:
            raise McpToolError(f"{tgt.name} does not support clearing DTCs.")
        if not _session_can_tx(matched_sess[1]):
            raise McpToolError(
                f"Active session {matched_sess[0]!r} is closed or in listen-only mode."
            )
        eff_tid = (
            tgt.target_id if tgt is not None else _resolved_session_target_id(matched_sess[0], snap)
        )
        mod_name = (
            tgt.name if tgt is not None else _resolved_session_module_name(matched_sess[0], snap)
        )
        return None, matched_sess, mod_name, eff_tid
    if tgt is not None:
        if not tgt.supports_clear:
            raise McpToolError(f"{tgt.name} does not support clearing DTCs.")
        _preflight_target(tgt, snap)
        return tgt, None, tgt.name, tgt.target_id
    avail = ", ".join(t.target_id for t in snap.targets) or "(none)"
    raise McpToolError(f"Unknown target_id {target_id!r}. Available: {avail}")
