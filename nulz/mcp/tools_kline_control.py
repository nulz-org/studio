"""K-Line bus session lifecycle handlers (open, init, reconfigure, close)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.mcp.bridge import bus_exclusive_block_reason
from nulz.mcp.bus_arbiter import acquire_bus_access
from nulz.mcp.bus_sessions import KlineBusSession, get_bus_session_manager
from nulz.mcp.errors import McpToolError
from nulz.mcp.tools_kline_init import (
    MAX_KLINE_BAUDRATE,
    MIN_KLINE_BAUDRATE,
    ValidatedKlineOpen,
    apply_kline_timings,
    build_init_preview,
    confirm_kline_link_action,
    controller_live_conflict,
    parse_init_params,
    parse_optional_int,
    run_kline_init,
    validate_kline_open,
)
from nulz.mcp.tools_kline_tx import (
    parse_byte_address,
    parse_kline_address_mode,
    parse_kline_framing,
    parse_kline_header_mode,
)
from nulz.transport.base import TransportConfig, TransportError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.protocols.kline import KlineAddressMode, KlineFraming, KlineHeaderMode
    from nulz.transport.base import TransportRegistry


def resolve_session_for_control(
    bridge: WorkbenchBridge,
    args: Mapping[str, Any],
) -> KlineBusSession:
    raw_sid = str(args.get("session_id") or "").strip() or None
    mgr = get_bus_session_manager(bridge)
    sess = mgr.get_session(raw_sid, bus_type="kline")
    if isinstance(sess, KlineBusSession) and not sess.closed:
        return sess
    open_list = mgr.list_sessions(bus_type="kline")
    if raw_sid is not None:
        avail = ", ".join(s.session_id for s in open_list) or "(none)"
        raise McpToolError(f"Unknown or closed K-Line session {raw_sid!r}. Open: {avail}")
    if len(open_list) > 1:
        avail = ", ".join(s.session_id for s in open_list)
        raise McpToolError(f"Multiple K-Line sessions open ({avail}); pass session_id.")
    raise McpToolError("No open K-Line session.")


def _confirm_kline_open_if_needed(
    bridge: WorkbenchBridge,
    params: ValidatedKlineOpen,
    args: Mapping[str, Any],
) -> tuple[bool, str]:
    if params.listen_only and params.init_mode == "none":
        return True, ""
    rationale = str(args.get("rationale", "")).strip()
    if not rationale:
        raise McpToolError("rationale is required for active K-Line open or link initialization.")
    preview_frames, danger = build_init_preview(
        init_mode=params.init_mode,
        init_address=params.init_address,
        init_payload=params.init_payload,
        init_raw_wire=params.init_raw_wire,
        source_address=params.source_address,
    )
    ch_part = f"ch {params.channel}" if params.provider_id == "sm2" else params.channel
    iface_parts = [ch_part]
    if params.pins_label:
        iface_parts.append(f"pins {params.pins_label}")
    if params.parity != "none":
        iface_parts.append(f"parity={params.parity}")
    if params.no_checksum:
        iface_parts.append("no-cs")
    iface_str = f"{params.provider_id} ({', '.join(iface_parts)})"
    details: list[tuple[str, str]] = [("Protocol", params.protocol)]
    if params.init_address is not None:
        details.append(("Target", f"0x{params.init_address:02X}"))
    details.append(("Init", params.init_mode))
    action_lbl = f"kline_open ({params.init_mode})" if params.init_mode != "none" else "kline_open"
    return confirm_kline_link_action(
        bridge,
        action=action_lbl,
        rationale=rationale,
        interface=iface_str,
        baudrate=params.baudrate,
        protocol=params.protocol,
        bus_details=tuple(details),
        preview_frames=preview_frames,
        dangerous_sids=danger,
    )


def _create_kline_session_object(
    params: ValidatedKlineOpen,
    conn: Any,  # noqa: ANN401
    generation: int,
) -> KlineBusSession:
    hw_cs = bool(getattr(conn, "has_hardware_checksum", False))
    return KlineBusSession(
        session_id=params.session_id,
        provider_id=params.provider_id,
        interface=params.interface,
        channel=params.channel,
        protocol=params.protocol,
        baudrate=params.baudrate,
        listen_only=params.listen_only,
        generation=generation,
        conn=conn,
        framing=params.framing,
        header_mode=params.header_mode,
        address_mode=params.address_mode,
        target_address=params.target_address,
        source_address=params.source_address,
        priority=params.priority,
        k_pin=params.k_pin,
        l_pin=params.l_pin,
        k_line_only=params.k_line_only,
        pins_label=params.pins_label,
        parity=params.parity,
        no_checksum=params.no_checksum,
        strip_echo=params.strip_echo,
        p1_max_ms=params.p1_max_ms,
        p3_min_ms=params.p3_min_ms,
        p4_min_ms=params.p4_min_ms,
        hardware_checksum=hw_cs,
        rx_strips_checksum=bool(hw_cs and params.provider_id == "sm2"),
    )


def _preflight_open_registry(
    bridge: WorkbenchBridge,
    params: ValidatedKlineOpen,
) -> TransportRegistry:
    def _check() -> TransportRegistry:
        block = bus_exclusive_block_reason(bridge)
        if block is not None:
            raise McpToolError(block)
        conflict = controller_live_conflict(
            bridge, provider_id=params.provider_id, channel=params.channel
        )
        if conflict is not None:
            raise McpToolError(conflict)
        return bridge.controller().transport_registry

    reg = bridge.invoke(_check)
    mgr = get_bus_session_manager(bridge)
    existing_conflict = mgr.active_conflict_for(params.provider_id, params.channel)
    if existing_conflict is not None:
        raise McpToolError(
            f"Adapter {params.provider_id} ({params.channel}) is already in use by "
            f"session {existing_conflict.session_id!r}."
        )
    if mgr.get_session(params.session_id) is not None:
        raise McpToolError(f"Bus session {params.session_id!r} is already open.")
    return reg


def _assert_session_still_open(bridge: WorkbenchBridge, session: KlineBusSession) -> None:
    block_reason = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
    if block_reason is not None:
        raise McpToolError(block_reason)
    if session.closed:
        raise McpToolError("K-Line open/init aborted because the session was closed concurrently.")


def _open_kline_session_under_lock(
    bridge: WorkbenchBridge,
    params: ValidatedKlineOpen,
) -> tuple[KlineBusSession, dict[str, Any] | None]:
    reg = _preflight_open_registry(bridge, params)
    mgr = get_bus_session_manager(bridge)

    cfg = TransportConfig(
        provider_id=params.provider_id,
        interface=params.interface,
        channel=params.channel,
        bitrate=params.baudrate,
        listen_only=params.listen_only,
        reset_channel=False,
        protocol=params.protocol,
        options=dict(params.transport_options),
    )
    try:
        conn = reg.open(cfg)
        if not getattr(conn, "is_open", False):
            conn.open()
    except TransportError as exc:
        raise McpToolError(f"Failed to open K-Line transport: {exc}") from exc

    session = _create_kline_session_object(params, conn, mgr.next_generation())
    init_res: dict[str, Any] | None = None
    try:
        # Register immediately so bus-exclusive teardown or bridge.close() racing with
        # open/init sees and closes this session cleanly instead of leaking the transport.
        mgr.add_session(session)
        _assert_session_still_open(bridge, session)
        if params.provider_id != "sm2":
            with session.io_scope():
                apply_kline_timings(
                    conn,
                    p1_max_ms=params.p1_max_ms,
                    p3_min_ms=params.p3_min_ms,
                    p4_min_ms=params.p4_min_ms,
                )
        if params.init_mode != "none":
            init_res = run_kline_init(
                session,
                init_mode=params.init_mode,
                init_address=params.init_address,
                init_payload=params.init_payload,
                init_raw_wire=params.init_raw_wire,
                init_timeout_ms=params.init_timeout_ms,
            )
        _assert_session_still_open(bridge, session)
    except Exception as exc:
        mgr.close_session(session.session_id)
        if isinstance(exc, McpToolError):
            raise
        raise McpToolError(f"K-Line open/init failed: {exc}") from exc
    return session, init_res


def handle_kline_open(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    params = bridge.invoke(lambda: validate_kline_open(bridge, args))
    approved, detail = _confirm_kline_open_if_needed(bridge, params, args)
    if not approved:
        return {
            "action": "open",
            "bus_type": "kline",
            "approved": False,
            "connected": False,
            "reason": detail,
        }

    with acquire_bus_access(bridge, f"control_bus_connection:open:{params.session_id}"):
        session, init_res = _open_kline_session_under_lock(bridge, params)
        revoked = bridge.can_tx_gate().revoke_session_grants(bus_type="kline")

    out = session.status_dict()
    out.update(
        {
            "action": "open",
            "approved": True,
            "ok": True,
            "init": init_res,
            "revoked_target_grants": [f"0x{t:02X}" for t in revoked],
        }
    )
    return out


def handle_kline_init_action(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    block = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
    if block is not None:
        raise McpToolError(block)
    session = resolve_session_for_control(bridge, args)
    if session.listen_only:
        raise McpToolError(
            f"Cannot initialize K-Line session {session.session_id!r} in listen-only mode."
        )
    rationale = str(args.get("rationale", "")).strip()
    if not rationale:
        raise McpToolError("rationale is required for K-Line link initialization.")

    init_mode, init_addr, init_payload, init_wire, init_timeout_ms = parse_init_params(
        args,
        default_mode="fast_init",
        target_address=session.target_address,
        address_mode=session.address_mode,
    )
    if init_mode == "none":
        raise McpToolError("action='init' requires init_mode='fast_init' or 'five_baud'.")
    if init_mode == "fast_init" and init_wire is not None and session.hardware_checksum:
        raise McpToolError(
            "Cannot use init_request_hex while hardware checksum is enabled; "
            "reopen with no_checksum=true or use init_payload_hex."
        )

    gen_pre = session.generation
    preview_frames, danger = build_init_preview(
        init_mode=init_mode,
        init_address=init_addr,
        init_payload=init_payload,
        init_raw_wire=init_wire,
        source_address=session.source_address,
    )
    approved, detail = confirm_kline_link_action(
        bridge,
        action=f"kline_{init_mode}",
        rationale=rationale,
        interface=session.display_interface(),
        baudrate=session.baudrate,
        protocol=session.protocol,
        bus_details=session.bus_details_for_confirm(target_override=init_addr),
        preview_frames=preview_frames,
        dangerous_sids=danger,
    )
    if not approved:
        return {
            "action": "init",
            "bus_type": "kline",
            "session_id": session.session_id,
            "approved": False,
            "ok": False,
            "reason": detail,
        }

    with acquire_bus_access(bridge, f"control_bus_connection:init:{session.session_id}"):
        block2 = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
        if block2 is not None:
            raise McpToolError(block2)
        mgr = get_bus_session_manager(bridge)
        live = mgr.get_session(session.session_id, bus_type="kline")
        if not isinstance(live, KlineBusSession) or live.closed or live.generation != gen_pre:
            return {
                "action": "init",
                "bus_type": "kline",
                "session_id": session.session_id,
                "approved": False,
                "ok": False,
                "reason": "K-Line session changed while awaiting operator confirmation.",
            }
        try:
            init_res = run_kline_init(
                live,
                init_mode=init_mode,
                init_address=init_addr,
                init_payload=init_payload,
                init_raw_wire=init_wire,
                init_timeout_ms=init_timeout_ms,
            )
        except (TransportError, TimeoutError, OSError) as exc:
            raise McpToolError(f"K-Line {init_mode} failed: {exc}") from exc
    return {
        "action": "init",
        "bus_type": "kline",
        "session_id": live.session_id,
        "approved": True,
        "ok": bool(init_res.get("ok", False)),
        "init": init_res,
    }


@dataclass(frozen=True)
class _KlineReconfigurePatch:
    baudrate: int | None
    p1_max_ms: int | None
    p3_min_ms: int | None
    p4_min_ms: int | None
    target_address: int | None
    source_address: int | None
    framing: KlineFraming | None
    header_mode: KlineHeaderMode | None
    address_mode: KlineAddressMode | None
    strip_echo: bool | None


def _parse_reconfigure_patch(
    args: Mapping[str, Any],
    session: KlineBusSession,
) -> _KlineReconfigurePatch:
    if args.get("listen_only") is not None and bool(args["listen_only"]) != session.listen_only:
        raise McpToolError(
            "Changing listen_only requires closing and reopening the K-Line session."
        )
    raw_tgt = args.get("target_address")
    raw_src = args.get("source_address")
    return _KlineReconfigurePatch(
        baudrate=parse_optional_int(
            args.get("baudrate", args.get("bitrate")),
            "baudrate",
            MIN_KLINE_BAUDRATE,
            MAX_KLINE_BAUDRATE,
        ),
        p1_max_ms=parse_optional_int(args.get("p1_max_ms"), "p1_max_ms", 1, 500),
        p3_min_ms=parse_optional_int(args.get("p3_min_ms"), "p3_min_ms", 0, 5_000),
        p4_min_ms=parse_optional_int(args.get("p4_min_ms"), "p4_min_ms", 0, 500),
        target_address=(
            parse_byte_address(raw_tgt, "target_address") if raw_tgt is not None else None
        ),
        source_address=(
            parse_byte_address(raw_src, "source_address") if raw_src is not None else None
        ),
        framing=(
            parse_kline_framing(args["framing"], session.framing)
            if args.get("framing") is not None
            else None
        ),
        header_mode=(
            parse_kline_header_mode(args["header_mode"], session.header_mode)
            if args.get("header_mode") is not None
            else None
        ),
        address_mode=(
            parse_kline_address_mode(args["address_mode"], session.address_mode)
            if args.get("address_mode") is not None
            else None
        ),
        strip_echo=bool(args["strip_echo"]) if args.get("strip_echo") is not None else None,
    )


def _apply_reconfigure_patch(live: KlineBusSession, patch: _KlineReconfigurePatch) -> None:
    try:
        with live.io_scope():
            if patch.baudrate is not None and patch.baudrate != live.baudrate:
                live.conn.set_baudrate(patch.baudrate)
                live.baudrate = patch.baudrate
            if (
                patch.p1_max_ms is not None
                or patch.p3_min_ms is not None
                or patch.p4_min_ms is not None
            ):
                apply_kline_timings(
                    live.conn,
                    p1_max_ms=patch.p1_max_ms,
                    p3_min_ms=patch.p3_min_ms,
                    p4_min_ms=patch.p4_min_ms,
                )
                live.p1_max_ms = patch.p1_max_ms if patch.p1_max_ms is not None else live.p1_max_ms
                live.p3_min_ms = patch.p3_min_ms if patch.p3_min_ms is not None else live.p3_min_ms
                live.p4_min_ms = patch.p4_min_ms if patch.p4_min_ms is not None else live.p4_min_ms
    except (TransportError, NotImplementedError, OSError) as exc:
        raise McpToolError(f"Failed to reconfigure K-Line session: {exc}") from exc
    if patch.target_address is not None:
        live.target_address = patch.target_address
    if patch.source_address is not None:
        live.source_address = patch.source_address
    if patch.framing is not None:
        live.framing = patch.framing
    if patch.header_mode is not None:
        live.header_mode = patch.header_mode
    if patch.address_mode is not None:
        live.address_mode = patch.address_mode
    if patch.strip_echo is not None:
        live.strip_echo = patch.strip_echo


def handle_kline_reconfigure(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    block = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
    if block is not None:
        raise McpToolError(block)
    session = resolve_session_for_control(bridge, args)
    patch = _parse_reconfigure_patch(args, session)

    with acquire_bus_access(bridge, f"control_bus_connection:reconfigure:{session.session_id}"):
        block2 = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
        if block2 is not None:
            raise McpToolError(block2)
        mgr = get_bus_session_manager(bridge)
        live = mgr.get_session(session.session_id, bus_type="kline")
        if not isinstance(live, KlineBusSession) or live.closed:
            raise McpToolError(f"K-Line session {session.session_id!r} was closed.")
        _apply_reconfigure_patch(live, patch)
        mgr.bump_session_generation(live)
        revoked = bridge.can_tx_gate().revoke_session_grants(bus_type="kline")

    out = live.status_dict()
    out.update(
        {
            "action": "reconfigure",
            "ok": True,
            "revoked_target_grants": [f"0x{t:02X}" for t in revoked],
        }
    )
    return out


def handle_kline_close(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    raw_sid = str(args.get("session_id") or "").strip() or None
    with acquire_bus_access(bridge, f"control_bus_connection:close:{raw_sid or 'all'}"):
        mgr = get_bus_session_manager(bridge)
        closed_ids: list[str] = []
        if raw_sid is not None:
            sess = mgr.close_session(raw_sid, wait_timeout_s=2.0)
            if sess is not None:
                closed_ids.append(sess.session_id)
        else:
            closed_ids = mgr.close_all(bus_type="kline", wait_timeout_s=2.0)
        revoked = bridge.can_tx_gate().revoke_session_grants(bus_type="kline")
    return {
        "action": "close",
        "bus_type": "kline",
        "connected": bool(mgr.list_sessions(bus_type="kline")),
        "closed_sessions": closed_ids,
        "revoked_target_grants": [f"0x{t:02X}" for t in revoked],
    }


__all__ = [
    "handle_kline_close",
    "handle_kline_init_action",
    "handle_kline_open",
    "handle_kline_reconfigure",
    "resolve_session_for_control",
]
