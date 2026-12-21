"""Diagnostic MCP tools: list targets, read DTCs (single or scan all), Freeze Frame, and confirmed Clear DTCs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from nulz.diagnostics import (
    BUILTIN_OBD2_TARGET,
    DiagnosticTargetSpec,
    DiagnosticsProvider,
    DtcDescriptionCatalog,
    format_diagnostic_error,
)
from nulz.mcp.bridge import CanTxConfirmationRequest, WorkbenchBridge
from nulz.mcp.errors import McpToolError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.protocols.base import (
    DtcEntry,
    ProtocolError,
    ProtocolSession,
    encode_j2012_dtc,
)
from nulz.transport.base import TransportConfig, TransportConnection, TransportError
from nulz.transport.isotp import IsoTpError


@dataclass(frozen=True)
class _DiagAdapterInfo:
    provider_id: str
    interface: str
    channel: str
    bitrate: int
    reset_channel: bool
    live_bus_busy_reason: str
    source_generation: int


def _opt_int(options: Any, key: str, default: int = -1) -> int:
    if not options:
        return default
    raw = options.get(key)
    if raw is None or isinstance(raw, bool):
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
    if pid in ("python-can", "j2534") or iface in (
        "can",
        "iso15765",
        "pcan",
        "gs_usb",
        "socketcan",
        "slcan",
        "kvaser",
        "vector",
        "virtual",
    ):
        return "can"
    return ""


def _snapshot_diagnostics_context(
    bridge: WorkbenchBridge,
) -> tuple[
    _DiagAdapterInfo,
    list[DiagnosticTargetSpec],
    dict[str, ProtocolSession],
    Any,
    Any,
    DtcDescriptionCatalog,
]:
    """Capture immutable diagnostic registries, targets, active sessions, and adapter config on the UI thread."""
    ctrl = bridge.controller()
    host = getattr(ctrl, "plugin_host", None)
    transport_reg = getattr(ctrl, "transport_registry", None)
    proto_reg = getattr(ctrl, "protocol_registry", None)
    diag_reg = getattr(host, "diagnostics", None) if host is not None else None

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
    live_can = bool(
        source_active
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
    if live_can:
        busy_parts.append(
            f"live CAN stream active on {provider_id or 'can'}/{interface or 'can'} ({channel or 'adapter'})"
        )
    elif retiring_live:
        busy_parts.append("previous live CAN worker is still shutting down")
    if bus_rec_active:
        busy_parts.append("active CAN bus recording")
    busy_reason = ", ".join(busy_parts)

    adapter = _DiagAdapterInfo(
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        bitrate=bitrate,
        reset_channel=reset_channel,
        live_bus_busy_reason=busy_reason,
        source_generation=source_generation,
    )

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
    if diag_reg is not None:
        for tgt in diag_reg.diagnostic_targets():
            tid = tgt.target_id.strip().lower()
            if tid in seen:
                continue
            if tgt.protocol_id.strip().lower() not in registered_protos:
                continue
            seen.add(tid)
            targets.append(tgt)
    targets.sort(key=lambda t: (int(t.order), t.name.lower(), t.target_id.lower()))

    active_sessions: dict[str, ProtocolSession] = {}
    raw_sessions = getattr(ctrl, "_protocol_sessions", None)
    if isinstance(raw_sessions, Mapping):
        for sid, entry in raw_sessions.items():
            sess = entry[0] if isinstance(entry, tuple) and entry else entry
            if isinstance(sess, ProtocolSession):
                active_sessions[str(sid)] = sess

    providers = diag_reg.providers() if diag_reg is not None else ()
    catalog = DtcDescriptionCatalog(
        logger_def=getattr(ctrl, "logger_xml_definition", None),
        rom_session=bridge.rom_session(),
        providers=providers,
    )
    return adapter, targets, active_sessions, transport_reg, proto_reg, catalog


def _compatibility_reason(
    target: DiagnosticTargetSpec,
    adapter: _DiagAdapterInfo,
    transport_reg: Any,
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
    if hint == "can" and caps is not None and not (caps.can_frames or caps.isotp_native):
        return f"Requires CAN adapter (current: {adapter.provider_id})."
    if hint == "kline" and caps is not None and not caps.kline_bytes:
        return f"Requires K-Line adapter (current: {adapter.provider_id})."
    if not adapter.channel:
        return "No adapter channel configured."
    return ""


def _compatible_targets_for_scan(
    targets: list[DiagnosticTargetSpec],
    adapter: _DiagAdapterInfo,
    transport_reg: Any,
) -> list[DiagnosticTargetSpec]:
    cur_kind = _transport_kind_for(adapter.provider_id, adapter.interface)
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
    adapter: _DiagAdapterInfo,
    transport_reg: Any,
    proto_reg: Any,
) -> None:
    if proto_reg is None:
        raise McpToolError("No protocol registry configured.")
    if transport_reg is None:
        raise McpToolError("No transport registry configured.")
    reason = _compatibility_reason(target, adapter, transport_reg)
    if reason:
        raise McpToolError(f"{target.name}: {reason}")
    if adapter.live_bus_busy_reason:
        raise McpToolError(
            f"Adapter is busy ({adapter.live_bus_busy_reason}). "
            "Stop the live telemetry stream first via control_can_connection(action='disconnect')."
        )


def _open_target_connection(
    target: DiagnosticTargetSpec,
    adapter: _DiagAdapterInfo,
    transport_reg: Any,
) -> TransportConnection:
    if transport_reg is None:
        raise McpToolError("No transport registry configured.")
    reason = _compatibility_reason(target, adapter, transport_reg)
    if reason:
        raise McpToolError(f"{target.name}: {reason}")
    if adapter.live_bus_busy_reason:
        raise McpToolError(
            f"Adapter is busy ({adapter.live_bus_busy_reason}). "
            "Stop the live telemetry stream first via control_can_connection(action='disconnect')."
        )
    prov = transport_reg.get(adapter.provider_id)
    hint = (target.transport_hint or "").strip().lower()
    iface = adapter.interface
    bitrate = adapter.bitrate
    options: dict[str, Any] = {}
    if hint == "kline":
        if adapter.provider_id == "j2534" and iface not in ("iso14230", "iso9141"):
            iface = "iso14230"
        elif adapter.provider_id == "serial-kline" and not iface:
            iface = "kline"
        if bitrate >= 50_000 or bitrate <= 0:
            bitrate = 10_400
        protocol = iface if iface in ("iso14230", "iso9141") else "kline"
    elif hint == "can":
        if adapter.provider_id == "j2534" and iface in ("iso14230", "iso9141"):
            iface = "can"
        if bitrate < 50_000:
            bitrate = 500_000
        protocol = (
            "iso15765"
            if (adapter.provider_id == "j2534" and iface == "iso15765")
            else "can"
        )
        if protocol == "iso15765":
            tx_id = _opt_int(target.protocol_options, "tx_id")
            rx_id = _opt_int(target.protocol_options, "rx_id")
            if tx_id >= 0 and rx_id >= 0:
                options["isotp_tx_id"] = tx_id
                options["isotp_rx_id"] = rx_id
    else:
        protocol = iface or "can"

    cfg = TransportConfig(
        provider_id=adapter.provider_id,
        interface=iface,
        channel=adapter.channel,
        bitrate=bitrate,
        listen_only=False,
        protocol=protocol,
        reset_channel=adapter.reset_channel,
        options=options,
    )
    conn = prov.open(cfg)
    if not getattr(conn, "is_open", False):
        conn.open()
    return conn


def _run_on_target(
    target: DiagnosticTargetSpec,
    adapter: _DiagAdapterInfo,
    transport_reg: Any,
    proto_reg: Any,
    catalog: DtcDescriptionCatalog,
    fn: Callable[[DiagnosticsProvider], Any],
) -> Any:
    _preflight_target(target, adapter, transport_reg, proto_reg)
    conn = _open_target_connection(target, adapter, transport_reg)
    try:
        proto_prov = proto_reg.get(target.protocol_id)
        sess = proto_prov.create_session(conn, **dict(target.protocol_options or {}))
        with sess:
            dprov = DiagnosticsProvider(sess, catalog=catalog)
            return fn(dprov)
    finally:
        try:
            conn.close()
        except Exception:
            pass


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


def _find_matching_session(
    target_id: str,
    active_sessions: Mapping[str, ProtocolSession],
) -> tuple[str, ProtocolSession] | None:
    if not active_sessions:
        return None
    tid = target_id.strip().lower()
    if tid in active_sessions:
        return tid, active_sessions[tid]
    for sid, sess in active_sessions.items():
        if sid.lower() == tid or (sess.protocol_id or "").strip().lower() == tid:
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


def _confirm_diagnostic_tx(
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
    return bridge.can_tx_gate().evaluate(
        req,
        confirmer=lambda r: bridge.invoke(
            lambda: bridge.confirm_can_tx(r), timeout_s=300.0
        ),
    )


def _parse_timeout(args: Mapping[str, Any], default: float) -> float:
    raw = args.get("timeout_s", default)
    if isinstance(raw, bool):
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
    if isinstance(raw, bool):
        raise McpToolError("frame_number must be an integer in 0..255.")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise McpToolError("frame_number must be an integer in 0..255.") from exc
    if not (0 <= val <= 0xFF):
        raise McpToolError("frame_number must be in 0..255.")
    return val


def register_diagnostics_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register diagnostic DTC and Freeze Frame MCP tools."""

    def list_diagnostic_targets(_args: dict[str, Any]) -> dict[str, Any]:
        adapter, targets, active_sessions, transport_reg, _proto_reg, _cat = bridge.invoke(
            lambda: _snapshot_diagnostics_context(bridge)
        )
        items = []
        for tgt in targets:
            reason = _compatibility_reason(tgt, adapter, transport_reg)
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
        for sid, sess in active_sessions.items():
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
                "provider_id": adapter.provider_id,
                "interface": adapter.interface,
                "channel": adapter.channel,
                "bitrate": adapter.bitrate,
                "live_bus_busy": bool(adapter.live_bus_busy_reason),
                "live_bus_busy_reason": adapter.live_bus_busy_reason,
            },
            "targets": items,
            "active_sessions": sessions_out,
        }

    def read_dtcs(args: dict[str, Any]) -> dict[str, Any]:
        if bridge.invoke(bridge.is_flashing_active):
            raise McpToolError("Blocked while ECU flashing is active.")
        scan_all = bool(args.get("scan_all", False))
        target_id = str(args.get("target_id") or "").strip()
        if scan_all and target_id:
            raise McpToolError("Specify either scan_all=true or target_id, not both.")
        include_pending = bool(args.get("include_pending", True))
        include_permanent = bool(args.get("include_permanent", False))
        timeout_s = _parse_timeout(args, 1.5)
        custom_rationale = str(args.get("rationale") or "").strip()

        adapter, targets, active_sessions, transport_reg, proto_reg, catalog = bridge.invoke(
            lambda: _snapshot_diagnostics_context(bridge)
        )
        by_id = {t.target_id.lower(): t for t in targets}

        # 1) Multi-module scan across all compatible modules.
        if scan_all:
            if proto_reg is None:
                raise McpToolError("No protocol registry configured.")
            compat = _compatible_targets_for_scan(targets, adapter, transport_reg)
            if not compat:
                raise McpToolError(
                    "No compatible diagnostic modules available for the current adapter."
                )
            if adapter.live_bus_busy_reason:
                raise McpToolError(
                    f"Adapter is busy ({adapter.live_bus_busy_reason}). "
                    "Stop the live telemetry stream first via control_can_connection(action='disconnect')."
                )
            approved, detail, _used = _confirm_diagnostic_tx(
                bridge,
                action=f"Scan DTCs across {len(compat)} compatible module(s)",
                rationale=custom_rationale
                or f"Read diagnostic trouble codes from {len(compat)} compatible vehicle modules",
                adapter=adapter,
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

            dtcs_out: list[dict[str, Any]] = []
            responded: list[str] = []
            no_response: list[str] = []
            can_share = (
                len(compat) >= 2
                and {(t.transport_hint or "").strip().lower() for t in compat} == {"can"}
                and not (adapter.provider_id == "j2534" and adapter.interface == "iso15765")
            )
            shared_conn: TransportConnection | None = None
            try:
                if can_share:
                    shared_conn = _open_target_connection(compat[0], adapter, transport_reg)
                for tgt in compat:
                    conn = shared_conn
                    owns = False
                    if conn is None:
                        conn = _open_target_connection(tgt, adapter, transport_reg)
                        owns = True
                    try:
                        proto_prov = proto_reg.get(tgt.protocol_id)
                        sess = proto_prov.create_session(conn, **dict(tgt.protocol_options or {}))
                        with sess:
                            dprov = DiagnosticsProvider(sess, catalog=catalog)
                            entries = dprov.read_dtcs(
                                include_pending=include_pending,
                                include_permanent=include_permanent,
                                timeout_s=min(timeout_s, 1.0),
                            )
                        responded.append(tgt.target_id)
                        for entry in entries:
                            dtcs_out.append(
                                _serialize_dtc(entry, module_name=tgt.name, target_id=tgt.target_id)
                            )
                    except (ProtocolError, TransportError, IsoTpError, TimeoutError, OSError):
                        if shared_conn is not None and not getattr(shared_conn, "is_open", True):
                            raise
                        no_response.append(tgt.target_id)
                    finally:
                        if owns and conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
            finally:
                if shared_conn is not None:
                    try:
                        shared_conn.close()
                    except Exception:
                        pass
            return {
                "scan_all": True,
                "approved": True,
                "modules_scanned": [t.target_id for t in compat],
                "modules_responded": responded,
                "no_response": no_response,
                "count": len(dtcs_out),
                "dtcs": dtcs_out,
            }

        # 2) Single active session match (explicit session_id/protocol_id, or default open TX session).
        matched_sess = (
            _find_matching_session(target_id, active_sessions)
            if target_id
            else _default_tx_session(active_sessions)
        )
        if matched_sess is not None and (not target_id or target_id.lower() not in by_id):
            sid, sess = matched_sess
            if not _session_can_tx(sess):
                raise McpToolError(
                    f"Active session {sid!r} is closed or in listen-only mode."
                )
            approved, detail, _used = _confirm_diagnostic_tx(
                bridge,
                action=f"Read DTCs on {sid}",
                rationale=custom_rationale or f"Read diagnostic trouble codes via active session {sid}",
                adapter=adapter,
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
            dprov = DiagnosticsProvider(sess, catalog=catalog)
            try:
                entries = dprov.read_dtcs(
                    include_pending=include_pending,
                    include_permanent=include_permanent,
                    timeout_s=timeout_s,
                )
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(exc, action="Read DTCs", target_name=sid)
                raise McpToolError(f"{u_msg} [{tech}]" if tech and tech not in u_msg else u_msg) from exc
            dtcs_out = [
                _serialize_dtc(e, module_name=sid, target_id=sid) for e in entries
            ]
            return {
                "scan_all": False,
                "approved": True,
                "target_id": sid,
                "module": sid,
                "protocol_id": sess.protocol_id,
                "count": len(dtcs_out),
                "dtcs": dtcs_out,
            }

        # 3) Single registered target (default to first compatible target or OBD-II).
        if target_id:
            tgt = by_id.get(target_id.lower())
            if tgt is None:
                avail = ", ".join(t.target_id for t in targets) or "(none)"
                raise McpToolError(f"Unknown target_id {target_id!r}. Available: {avail}")
        else:
            compat = _compatible_targets_for_scan(targets, adapter, transport_reg)
            tgt = compat[0] if compat else (by_id.get(BUILTIN_OBD2_TARGET.target_id) or (targets[0] if targets else None))
            if tgt is None:
                raise McpToolError("No diagnostic targets are registered.")

        _preflight_target(tgt, adapter, transport_reg, proto_reg)
        approved, detail, _used = _confirm_diagnostic_tx(
            bridge,
            action=f"Read DTCs on {tgt.name}",
            rationale=custom_rationale or f"Read diagnostic trouble codes from {tgt.name}",
            adapter=adapter,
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
                adapter,
                transport_reg,
                proto_reg,
                catalog,
                lambda dprov: dprov.read_dtcs(
                    include_pending=include_pending,
                    include_permanent=include_permanent,
                    timeout_s=timeout_s,
                ),
            )
        except McpToolError:
            raise
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(exc, action="Read DTCs", target_name=tgt.name)
            raise McpToolError(f"{u_msg} [{tech}]" if tech and tech not in u_msg else u_msg) from exc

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

    def read_freeze_frame(args: dict[str, Any]) -> dict[str, Any]:
        if bridge.invoke(bridge.is_flashing_active):
            raise McpToolError("Blocked while ECU flashing is active.")
        target_id = str(args.get("target_id") or "").strip()
        dtc_code = str(args.get("dtc_code") or "").strip().upper()
        frame_number = _parse_frame_number(args, 0)
        timeout_s = _parse_timeout(args, 1.5)
        custom_rationale = str(args.get("rationale") or "").strip()

        dtc_entry: DtcEntry | None = None
        if dtc_code:
            encoded = encode_j2012_dtc(dtc_code)
            if encoded is None:
                raise McpToolError(
                    f"Invalid dtc_code {dtc_code!r} (expected SAE J2012 or UDS format like 'P0300' or 'P0300-12')."
                )
            raw_code, _is_16bit = encoded
            dtc_entry = DtcEntry(code=dtc_code, raw_code=raw_code)

        adapter, targets, active_sessions, transport_reg, proto_reg, catalog = bridge.invoke(
            lambda: _snapshot_diagnostics_context(bridge)
        )
        by_id = {t.target_id.lower(): t for t in targets}

        matched_sess = (
            _find_matching_session(target_id, active_sessions)
            if target_id
            else _default_tx_session(active_sessions)
        )
        if matched_sess is not None and (not target_id or target_id.lower() not in by_id):
            sid, sess = matched_sess
            if not _session_can_tx(sess):
                raise McpToolError(
                    f"Active session {sid!r} is closed or in listen-only mode."
                )
            approved, detail, _used = _confirm_diagnostic_tx(
                bridge,
                action=f"Read Freeze Frame on {sid}",
                rationale=custom_rationale or f"Read freeze frame snapshot via active session {sid}",
                adapter=adapter,
                tx_ids=_tx_ids_for_session(sess),
                allow_session_grant=True,
            )
            if not approved:
                return {
                    "target_id": sid,
                    "approved": False,
                    "reason": detail,
                    "fields": [],
                }
            if bridge.invoke(bridge.is_flashing_active):
                raise McpToolError("Blocked while ECU flashing is active.")
            dprov = DiagnosticsProvider(sess, catalog=catalog)
            try:
                snap = dprov.read_freeze_frame(
                    dtc_entry=dtc_entry, frame_number=frame_number, timeout_s=timeout_s
                )
            except Exception as exc:
                u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame", target_name=sid)
                raise McpToolError(f"{u_msg} [{tech}]" if tech and tech not in u_msg else u_msg) from exc
            return {
                "approved": True,
                "target_id": sid,
                "protocol_id": snap.protocol_id,
                "dtc_code": snap.dtc_code,
                "frame_number": frame_number,
                "note": snap.note,
                "fields": [
                    {"name": f.name, "value": f.value, "unit": f.unit} for f in snap.fields
                ],
            }

        eff_tid = target_id.lower() if target_id else BUILTIN_OBD2_TARGET.target_id
        tgt = by_id.get(eff_tid)
        if tgt is None:
            avail = ", ".join(t.target_id for t in targets) or "(none)"
            raise McpToolError(f"Unknown target_id {target_id or eff_tid!r}. Available: {avail}")
        if not tgt.supports_freeze_frame:
            raise McpToolError(f"{tgt.name} does not support Freeze Frame snapshots.")

        _preflight_target(tgt, adapter, transport_reg, proto_reg)
        approved, detail, _used = _confirm_diagnostic_tx(
            bridge,
            action=f"Read Freeze Frame on {tgt.name}",
            rationale=custom_rationale or f"Read freeze frame snapshot from {tgt.name}",
            adapter=adapter,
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
            snap = _run_on_target(
                tgt,
                adapter,
                transport_reg,
                proto_reg,
                catalog,
                lambda dprov: dprov.read_freeze_frame(
                    dtc_entry=dtc_entry, frame_number=frame_number, timeout_s=timeout_s
                ),
            )
        except McpToolError:
            raise
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame", target_name=tgt.name)
            raise McpToolError(f"{u_msg} [{tech}]" if tech and tech not in u_msg else u_msg) from exc

        return {
            "approved": True,
            "target_id": tgt.target_id,
            "module": tgt.name,
            "protocol_id": snap.protocol_id,
            "dtc_code": snap.dtc_code,
            "frame_number": frame_number,
            "note": snap.note,
            "fields": [
                {"name": f.name, "value": f.value, "unit": f.unit} for f in snap.fields
            ],
        }

    def clear_dtcs(args: dict[str, Any]) -> dict[str, Any]:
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

        adapter, targets, active_sessions, transport_reg, proto_reg, catalog = bridge.invoke(
            lambda: _snapshot_diagnostics_context(bridge)
        )
        by_id = {t.target_id.lower(): t for t in targets}

        matched_sess = _find_matching_session(target_id, active_sessions)
        tgt = by_id.get(target_id.lower())
        if tgt is None and matched_sess is None:
            avail = ", ".join(t.target_id for t in targets) or "(none)"
            raise McpToolError(f"Unknown target_id {target_id!r}. Available: {avail}")
        if tgt is not None:
            if not tgt.supports_clear:
                raise McpToolError(f"{tgt.name} does not support clearing DTCs.")
            _preflight_target(tgt, adapter, transport_reg, proto_reg)
        else:
            assert matched_sess is not None
            if not _session_can_tx(matched_sess[1]):
                raise McpToolError(
                    f"Active session {matched_sess[0]!r} is closed or in listen-only mode."
                )

        display_target = tgt.name if tgt is not None else matched_sess[0]  # type: ignore[index]
        approved, detail, _used = _confirm_diagnostic_tx(
            bridge,
            action=f"Clear DTCs on {display_target}",
            rationale=rationale,
            adapter=adapter,
            tx_ids=(),
            allow_session_grant=False,
        )
        if not approved:
            return {
                "target_id": tgt.target_id if tgt is not None else target_id,
                "module": display_target,
                "approved": False,
                "cleared": False,
                "reason": detail,
            }
        if bridge.invoke(bridge.is_flashing_active):
            raise McpToolError("Blocked while ECU flashing is active.")

        try:
            if tgt is None and matched_sess is not None:
                _sid, sess = matched_sess
                dprov = DiagnosticsProvider(sess, catalog=catalog)
                dprov.clear_dtcs(confirmed=True, timeout_s=timeout_s)
            else:
                assert tgt is not None
                _run_on_target(
                    tgt,
                    adapter,
                    transport_reg,
                    proto_reg,
                    catalog,
                    lambda dprov: dprov.clear_dtcs(confirmed=True, timeout_s=timeout_s),
                )
        except McpToolError:
            raise
        except Exception as exc:
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs", target_name=display_target)
            raise McpToolError(f"{u_msg} [{tech}]" if tech and tech not in u_msg else u_msg) from exc

        return {
            "target_id": tgt.target_id if tgt is not None else target_id,
            "module": display_target,
            "approved": True,
            "cleared": True,
            "detail": detail,
        }

    registry.register(
        ToolSpec(
            name="list_diagnostic_targets",
            description=(
                "List available vehicle diagnostic modules/targets (OBD-II and platform plugins), "
                "their compatibility with the current adapter, and any active diagnostic sessions."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=list_diagnostic_targets,
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            name="read_dtcs",
            description=(
                "Read Diagnostic Trouble Codes (DTCs) with human-readable descriptions from a specific "
                "module (target_id) or scan all compatible vehicle modules (scan_all=true). "
                "Transmits active diagnostic requests on the bus and requires operator confirmation "
                "(supports session-level TX ID grants)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": "Diagnostic target_id from list_diagnostic_targets (omit with scan_all=true).",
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
            handler=read_dtcs,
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
                        "description": "Diagnostic target_id (defaults to active session or core.obd2.standard).",
                    },
                    "dtc_code": {
                        "type": "string",
                        "description": "Optional DTC code (e.g. 'P0300' or 'P0300-12') for UDS snapshot lookup.",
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
            handler=read_freeze_frame,
            read_only=False,
        )
    )
    registry.register(
        ToolSpec(
            name="clear_dtcs",
            description=(
                "Clear stored/pending DTCs and freeze frames on a single specified module. "
                "Mutates ECU diagnostic state and always requires explicit per-call operator confirmation."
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
                        "description": "Human-readable reason shown to the operator in the confirmation prompt.",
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
            handler=clear_dtcs,
            read_only=False,
        )
    )


__all__ = ["register_diagnostics_tools"]
