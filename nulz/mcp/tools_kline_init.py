"""Validation, link initialization, and confirmation helpers for K-Line MCP tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.bridge import (
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    bus_exclusive_block_reason,
)
from nulz.mcp.bus_arbiter import evaluate_can_tx
from nulz.mcp.bus_sessions import (
    KlineBusSession,
    _channels_conflict,
    get_bus_session_manager,
)
from nulz.mcp.errors import McpToolError
from nulz.mcp.tools_kline_tx import (
    parse_byte_address,
    parse_kline_address_mode,
    parse_kline_framing,
    parse_kline_header_mode,
)
from nulz.protocols.kline import (
    ISO9141_DEFAULT_INIT_ADDR,
    ISO9141_DEFAULT_PRIORITY,
    ISO14230_DEFAULT_TESTER_ADDR,
    ISO14230_START_COMM_SID,
    KlineAddressMode,
    KlineFraming,
    KlineHeaderMode,
    decode_kline_frame_for_connection,
    decode_kline_keywords,
    detect_dangerous_kline_sids,
    encode_kline_frame,
    extract_start_comm_keywords,
    read_kline_frame_from_connection,
)
from nulz.raw_bus import parse_hex_bytes
from nulz.transport.base import TransportError
from nulz.transport.sm2_defs import parse_sm2_kline_pins

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.mcp.bridge import WorkbenchBridge

MIN_KLINE_BAUDRATE = 300
MAX_KLINE_BAUDRATE = 250_000
DEFAULT_KLINE_BAUDRATE = 10_400

_PROTOCOL_TO_INTERFACE: dict[str, str] = {
    "iso14230": "iso14230",
    "kwp2000": "iso14230",
    "iso9141": "iso9141",
    "kline": "kline",
    "raw": "iso9141",
}


def parse_optional_int(raw: object, name: str, lo: int, hi: int) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise McpToolError(f"{name} must be an integer in {lo}..{hi}.")
    try:
        val = int(raw, 0) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError) as exc:
        raise McpToolError(f"{name} must be an integer in {lo}..{hi}.") from exc
    if not (lo <= val <= hi):
        raise McpToolError(f"{name} must be in {lo}..{hi}, got {val}.")
    return val


def parse_kline_parity(raw: object) -> Literal["none", "odd", "even"]:
    text = str(raw or "none").strip().lower()
    if text == "none":
        return "none"
    if text == "odd":
        return "odd"
    if text == "even":
        return "even"
    raise McpToolError(f"Unsupported K-Line parity {raw!r}; expected none, odd, or even.")


def parse_kline_pins(
    args: Mapping[str, Any], *, provider_id: str
) -> tuple[int | None, int | None, bool, str]:
    raw_pins = args.get("pins")
    pin_opts: dict[str, Any] = {}
    if isinstance(raw_pins, dict):
        pin_opts.update(raw_pins)
    elif raw_pins is not None and str(raw_pins).strip():
        pin_opts["kline_pins"] = str(raw_pins).strip()
    for key in ("k_pin", "l_pin", "k_line_only", "kline_pins"):
        if args.get(key) is not None:
            pin_opts[key] = args[key]
    if not pin_opts:
        if provider_id == "sm2":
            return 7, 15, False, "7/15"
        return None, None, False, ""
    try:
        k_pin, l_pin, k_only = parse_sm2_kline_pins(pin_opts)
    except TransportError as exc:
        raise McpToolError(str(exc)) from exc
    label = str(k_pin) if k_only else f"{k_pin}/{l_pin}"
    return k_pin, (None if k_only else l_pin), k_only, label


def parse_kline_protocol(raw_proto: object, raw_iface: object) -> tuple[str, KlineFraming]:
    proto_text = str(raw_proto or "").strip().lower()
    iface_text = str(raw_iface or "").strip().lower()
    proto_key = proto_text or iface_text or "iso14230"
    if proto_key in {"iso14230", "kwp2000", "kwp"}:
        return "iso14230", "iso14230"
    if proto_key == "iso9141":
        return "iso9141", "iso9141"
    if proto_key in {"raw", "kline"}:
        return "raw", "raw"
    raise McpToolError(
        f"Unsupported K-Line protocol {proto_key!r}; expected iso14230, iso9141, or raw."
    )


def controller_live_conflict(
    bridge: WorkbenchBridge,
    *,
    provider_id: str,
    channel: str,
) -> str | None:
    ctrl = bridge.controller()
    ctrl_prov = str(getattr(ctrl, "transport_provider", "") or "").strip().lower()
    ctrl_ch = str(getattr(ctrl, "pcan_channel", "") or "").strip()
    if not _channels_conflict(ctrl_prov, ctrl_ch, provider_id, channel):
        return None
    has_proto = bool(
        hasattr(ctrl, "has_primary_protocol_session") and ctrl.has_primary_protocol_session()
    )
    proto_connecting = bool(
        hasattr(ctrl, "is_primary_protocol_connecting") and ctrl.is_primary_protocol_connecting()
    )
    live_can = bool(
        ctrl.source_is_active()
        and not has_proto
        and ctrl.player is None
        and not bool(getattr(ctrl, "demo_source", False))
    )
    retiring = bool(
        hasattr(ctrl, "active_retiring_live_workers") and ctrl.active_retiring_live_workers()
    )
    if proto_connecting or has_proto or live_can or retiring:
        return (
            f"Adapter {provider_id} ({channel or ctrl_ch or 'default'}) is currently busy "
            "with an active live CAN/protocol session. Disconnect it first via "
            "control_can_connection(action='disconnect')."
        )
    return None


@dataclass(frozen=True)
class ValidatedKlineOpen:
    """Validated parameters for opening a K-Line bus session."""

    session_id: str
    provider_id: str
    interface: str
    channel: str
    protocol: str
    framing: KlineFraming
    header_mode: KlineHeaderMode
    address_mode: KlineAddressMode
    baudrate: int
    listen_only: bool
    target_address: int | None
    source_address: int
    priority: int
    k_pin: int | None
    l_pin: int | None
    k_line_only: bool
    pins_label: str
    parity: Literal["none", "odd", "even"]
    no_checksum: bool
    strip_echo: bool
    p1_max_ms: int | None
    p3_min_ms: int | None
    p4_min_ms: int | None
    init_mode: Literal["none", "fast_init", "five_baud"]
    init_address: int | None
    init_payload: bytes | None
    init_raw_wire: bytes | None
    init_timeout_ms: int
    transport_options: dict[str, Any]


def _pick_default_kline_provider(bridge: WorkbenchBridge) -> str:
    ctrl = bridge.controller()
    reg = ctrl.transport_registry
    ctrl_prov = str(getattr(ctrl, "transport_provider", "") or "").strip().lower()
    if ctrl_prov:
        try:
            cand = reg.get(ctrl_prov)
        except KeyError:
            cand = None
        if cand is not None and cand.capabilities.kline_bytes:
            return ctrl_prov
    kline_provs = [p for p in reg.providers() if p.capabilities.kline_bytes]
    avail_provs = [p for p in kline_provs if p.is_available()[0]]
    if len(avail_provs) == 1:
        return avail_provs[0].provider_id
    if len(kline_provs) == 1:
        return kline_provs[0].provider_id
    names = ", ".join(p.provider_id for p in kline_provs) or "(none)"
    raise McpToolError(f"Specify a K-Line transport 'provider' explicitly. Available: {names}")


def _resolve_kline_provider_and_channel(
    bridge: WorkbenchBridge,
    args: Mapping[str, Any],
) -> tuple[str, str]:
    ctrl = bridge.controller()
    reg = ctrl.transport_registry
    raw_prov = str(args.get("provider") or "").strip().lower() or _pick_default_kline_provider(
        bridge
    )
    try:
        prov = reg.get(raw_prov)
    except KeyError as exc:
        raise McpToolError(f"Unknown transport provider {raw_prov!r}.") from exc
    if not prov.capabilities.kline_bytes:
        raise McpToolError(
            f"Transport provider {raw_prov!r} does not support K-Line byte/message I/O."
        )

    channel = str(args.get("channel") or "").strip()
    if not channel:
        ctrl_prov = str(getattr(ctrl, "transport_provider", "") or "").strip().lower()
        if ctrl_prov == raw_prov:
            channel = str(getattr(ctrl, "pcan_channel", "") or "").strip()
    if not channel and raw_prov == "sm2":
        channel = "0"
    if not channel:
        raise McpToolError(
            f"K-Line open requires a non-empty 'channel' for provider {raw_prov!r} "
            "(e.g. serial port path, J2534 DLL path, or '0' for sm2)."
        )
    return raw_prov, channel


def _parse_optional_hex(raw: object, field_name: str) -> bytes | None:
    if raw is None:
        return None
    try:
        data = parse_hex_bytes(str(raw))
    except ValueError as exc:
        raise McpToolError(f"Invalid {field_name}: {exc}") from exc
    if not data:
        raise McpToolError(f"{field_name} cannot be empty.")
    return data


def parse_init_params(
    args: Mapping[str, Any],
    *,
    default_mode: Literal["none", "fast_init", "five_baud"],
    target_address: int | None,
    address_mode: KlineAddressMode,
) -> tuple[Literal["none", "fast_init", "five_baud"], int | None, bytes | None, bytes | None, int]:
    raw_mode = str(args.get("init_mode") or default_mode).strip().lower()
    if raw_mode not in {"none", "fast_init", "five_baud"}:
        raise McpToolError(
            f"Unsupported init_mode {raw_mode!r}; expected none, fast_init, or five_baud."
        )
    init_mode: Literal["none", "fast_init", "five_baud"] = (
        "fast_init"
        if raw_mode == "fast_init"
        else ("five_baud" if raw_mode == "five_baud" else "none")
    )
    raw_init_addr = args.get("init_address")
    init_addr = (
        parse_byte_address(raw_init_addr, "init_address")
        if raw_init_addr is not None
        else target_address
    )
    if init_addr is None and (
        init_mode == "five_baud" or (init_mode == "fast_init" and address_mode == "functional")
    ):
        init_addr = ISO9141_DEFAULT_INIT_ADDR

    init_payload = _parse_optional_hex(args.get("init_payload_hex"), "init_payload_hex")
    init_wire = _parse_optional_hex(args.get("init_request_hex"), "init_request_hex")
    if init_payload is not None and init_wire is not None:
        raise McpToolError("Specify either init_payload_hex or init_request_hex, not both.")
    if init_mode == "fast_init" and init_wire is None and init_addr is None:
        raise McpToolError(
            "fast_init requires target_address or init_address "
            "(or pass init_request_hex explicitly)."
        )
    timeout_ms = parse_optional_int(args.get("init_timeout_ms"), "init_timeout_ms", 100, 10_000)
    return init_mode, init_addr, init_payload, init_wire, timeout_ms or 2_000


def _resolve_kline_interface(provider_id: str, protocol: str, raw_iface: object) -> str:
    cleaned = str(raw_iface or "").strip().lower()
    if provider_id == "serial-kline":
        if cleaned in {"kline", "ssm", "iso9141", "kwp2000"}:
            return cleaned
        if protocol == "iso14230":
            return "kwp2000"
        return "iso9141" if protocol == "iso9141" else "kline"
    return cleaned or _PROTOCOL_TO_INTERFACE.get(protocol, "iso14230")


def _build_kline_transport_options(  # noqa: PLR0913
    *,
    no_checksum: bool,
    strip_echo: bool,
    parity: str,
    pins_label: str,
    k_pin: int | None,
    l_pin: int | None,
    k_only: bool,
    timings: tuple[int | None, int | None, int | None],
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "no_checksum": no_checksum,
        "strip_echo": strip_echo,
        "parity": parity,
    }
    if pins_label:
        opts["kline_pins"] = pins_label
        if k_pin is not None:
            opts["k_pin"] = k_pin
        opts["l_pin"] = 0 if k_only else (l_pin or 0)
        opts["k_line_only"] = k_only
    opts.update(
        {
            key: val
            for key, val in zip(("p1_max_ms", "p3_min_ms", "p4_min_ms"), timings, strict=True)
            if val is not None
        }
    )
    return opts


def _allocate_checked_session_id(
    bridge: WorkbenchBridge,
    *,
    provider_id: str,
    channel: str,
    requested_sid: str | None,
) -> str:
    ctrl_conflict = controller_live_conflict(bridge, provider_id=provider_id, channel=channel)
    if ctrl_conflict is not None:
        raise McpToolError(ctrl_conflict)
    mgr = get_bus_session_manager(bridge)
    if requested_sid is not None and mgr.get_session(requested_sid) is not None:
        raise McpToolError(
            f"Bus session {requested_sid!r} is already open; close it first or use a new "
            "session_id."
        )
    existing_conflict = mgr.active_conflict_for(provider_id, channel)
    if existing_conflict is not None:
        raise McpToolError(
            f"Adapter {provider_id} ({channel}) is already in use by open bus session "
            f"{existing_conflict.session_id!r}; close it first via "
            "control_bus_connection(action='close')."
        )
    return mgr.allocate_session_id("kline", requested_sid)


def validate_kline_open(bridge: WorkbenchBridge, args: Mapping[str, Any]) -> ValidatedKlineOpen:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        raise McpToolError(block_reason)

    provider_id, channel = _resolve_kline_provider_and_channel(bridge, args)
    protocol, default_framing = parse_kline_protocol(args.get("protocol"), args.get("interface"))
    framing = parse_kline_framing(args.get("framing"), default_framing)
    header_mode = parse_kline_header_mode(args.get("header_mode"), "auto")
    address_mode = parse_kline_address_mode(args.get("address_mode"), "physical")
    baudrate = (
        parse_optional_int(
            args.get("baudrate", args.get("bitrate")),
            "baudrate",
            MIN_KLINE_BAUDRATE,
            MAX_KLINE_BAUDRATE,
        )
        or DEFAULT_KLINE_BAUDRATE
    )
    listen_only = bool(args.get("listen_only", False))
    raw_tgt = args.get("target_address")
    target_address = parse_byte_address(raw_tgt, "target_address") if raw_tgt is not None else None
    raw_src = args.get("source_address")
    source_address = (
        parse_byte_address(raw_src, "source_address")
        if raw_src is not None
        else ISO14230_DEFAULT_TESTER_ADDR
    )
    raw_prio = args.get("priority")
    priority = (
        parse_byte_address(raw_prio, "priority")
        if raw_prio is not None
        else ISO9141_DEFAULT_PRIORITY
    )
    k_pin, l_pin, k_only, pins_label = parse_kline_pins(args, provider_id=provider_id)
    parity = parse_kline_parity(args.get("parity"))
    if parity != "none" and provider_id not in {"sm2", "serial-kline"}:
        raise McpToolError(
            f"Provider {provider_id!r} does not support K-Line parity={parity!r}; "
            "only parity='none' is supported."
        )
    no_checksum = (
        bool(args["no_checksum"]) if args.get("no_checksum") is not None else (framing == "raw")
    )
    strip_echo = bool(args.get("strip_echo", True))
    p1_max_ms = parse_optional_int(args.get("p1_max_ms"), "p1_max_ms", 1, 500)
    p3_min_ms = parse_optional_int(args.get("p3_min_ms"), "p3_min_ms", 0, 5_000)
    p4_min_ms = parse_optional_int(args.get("p4_min_ms"), "p4_min_ms", 0, 500)
    if provider_id == "serial-kline" and (p3_min_ms is not None or p4_min_ms is not None):
        raise McpToolError(
            "Provider 'serial-kline' does not support configuring p3_min_ms/p4_min_ms timings "
            "(only p1_max_ms is supported for software inter-byte framing)."
        )

    init_mode, init_addr, init_payload, init_wire, init_timeout_ms = parse_init_params(
        args,
        default_mode="none",
        target_address=target_address,
        address_mode=address_mode,
    )
    if listen_only and init_mode != "none":
        raise McpToolError(f"Cannot run K-Line {init_mode} while listen_only=true.")
    if (
        init_mode == "fast_init"
        and init_wire is not None
        and provider_id in {"sm2", "j2534"}
        and not no_checksum
    ):
        raise McpToolError(
            "Cannot use init_request_hex while hardware checksum is enabled; "
            "pass no_checksum=true or use init_payload_hex."
        )

    req_sid = str(args.get("session_id") or "").strip() or None
    session_id = _allocate_checked_session_id(
        bridge, provider_id=provider_id, channel=channel, requested_sid=req_sid
    )
    interface = _resolve_kline_interface(provider_id, protocol, args.get("interface"))
    opts = _build_kline_transport_options(
        no_checksum=no_checksum,
        strip_echo=strip_echo,
        parity=parity,
        pins_label=pins_label,
        k_pin=k_pin,
        l_pin=l_pin,
        k_only=k_only,
        timings=(p1_max_ms, p3_min_ms, p4_min_ms),
    )

    return ValidatedKlineOpen(
        session_id=session_id,
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        protocol=protocol,
        framing=framing,
        header_mode=header_mode,
        address_mode=address_mode,
        baudrate=baudrate,
        listen_only=listen_only,
        target_address=target_address,
        source_address=source_address,
        priority=priority,
        k_pin=k_pin,
        l_pin=l_pin,
        k_line_only=k_only,
        pins_label=pins_label,
        parity=parity,
        no_checksum=no_checksum,
        strip_echo=strip_echo,
        p1_max_ms=p1_max_ms,
        p3_min_ms=p3_min_ms,
        p4_min_ms=p4_min_ms,
        init_mode=init_mode,
        init_address=init_addr,
        init_payload=init_payload,
        init_raw_wire=init_wire,
        init_timeout_ms=init_timeout_ms,
        transport_options=opts,
    )


def apply_kline_timings(
    conn: object,
    *,
    p1_max_ms: int | None,
    p3_min_ms: int | None,
    p4_min_ms: int | None,
) -> None:
    if p1_max_ms is None and p3_min_ms is None and p4_min_ms is None:
        return
    setter = getattr(conn, "set_kline_timings", None)
    if not callable(setter):
        if p3_min_ms is not None or p4_min_ms is not None:
            raise McpToolError(
                "This K-Line transport does not support configuring p3_min_ms/p4_min_ms timings."
            )
        return
    setter(
        p1_max=None if p1_max_ms is None else p1_max_ms * 2,
        p3_min=None if p3_min_ms is None else p3_min_ms * 2,
        p4_min=None if p4_min_ms is None else p4_min_ms * 2,
    )


def run_kline_init(  # noqa: PLR0913
    session: KlineBusSession,
    *,
    init_mode: Literal["fast_init", "five_baud"],
    init_address: int | None,
    init_payload: bytes | None,
    init_raw_wire: bytes | None,
    init_timeout_ms: int,
) -> dict[str, Any]:
    if init_mode == "five_baud":
        addr = ISO9141_DEFAULT_INIT_ADDR if init_address is None else init_address
        with session.io_scope():
            session.conn.flush()
            kw_bytes = bytes(session.conn.five_baud_init(addr))
        kw_info = decode_kline_keywords(kw_bytes)
        session.ring.record(
            bus_type=session.bus_type,
            session_id=session.session_id,
            direction="tx",
            raw_data=bytes((addr,)),
            payload=bytes((addr,)),
            protocol=session.protocol,
            framing="raw",
            target_address=addr,
            meta={"init_mode": "five_baud"},
        )
        if kw_bytes:
            session.ring.record(
                bus_type=session.bus_type,
                session_id=session.session_id,
                direction="rx",
                raw_data=kw_bytes,
                payload=kw_bytes,
                protocol=session.protocol,
                framing="raw",
                source_address=addr,
                meta={"init_mode": "five_baud", "keywords": True},
            )
        result: dict[str, Any] = {
            "mode": "five_baud",
            "ok": len(kw_bytes) >= 2,
            "init_address": f"0x{addr:02X}",
            "keywords": [int(b) for b in kw_bytes],
            "keywords_hex": kw_bytes.hex(" ").upper(),
            "keyword_info": kw_info.to_dict() if kw_info is not None else None,
        }
        session.last_init = result
        return result

    payload = bytes((ISO14230_START_COMM_SID,)) if init_payload is None else init_payload
    if init_raw_wire is not None:
        if session.hardware_checksum:
            raise McpToolError(
                "Cannot use init_request_hex while hardware checksum is enabled; "
                "reopen with no_checksum=true or use init_payload_hex."
            )
        wire = init_raw_wire
        logical = init_raw_wire
        eff_tgt = init_address
    else:
        wire = encode_kline_frame(
            payload,
            framing="iso14230",
            target=init_address,
            source=session.source_address,
            address_mode=session.address_mode,
            header_mode=session.header_mode,
            include_checksum=not session.hardware_checksum,
        )
        logical = payload
        eff_tgt = init_address

    session.ring.record(
        bus_type=session.bus_type,
        session_id=session.session_id,
        direction="tx",
        raw_data=wire,
        payload=logical,
        protocol=session.protocol,
        framing="iso14230" if init_raw_wire is None else "raw",
        target_address=eff_tgt,
        source_address=session.source_address if init_raw_wire is None else None,
        checksum_ok=True if init_raw_wire is None else None,
        checksum_mode=(
            "none"
            if init_raw_wire is not None
            else ("hardware" if session.hardware_checksum else "software")
        ),
        meta={"init_mode": "fast_init"},
    )
    decoded = None
    resp_framing: KlineFraming = "iso14230" if session.framing != "raw" else "raw"
    with session.io_scope():
        raw_resp = session.conn.fast_init(wire)
        if raw_resp is None or len(raw_resp) == 0:
            if not session.is_closed():
                decoded = read_kline_frame_from_connection(
                    session.conn,
                    framing=resp_framing,
                    timeout_s=init_timeout_ms / 1000.0,
                    inter_byte_timeout_s=max(0.025, (session.p1_max_ms or 20) / 1000.0 + 0.015),
                    hardware_checksum=session.hardware_checksum,
                    rx_strips_checksum=session.rx_strips_checksum,
                )
        else:
            decoded = decode_kline_frame_for_connection(
                bytes(raw_resp),
                session.conn,
                framing=resp_framing,
                hardware_checksum=session.hardware_checksum,
                rx_strips_checksum=session.rx_strips_checksum,
            )

    keywords_bytes = extract_start_comm_keywords(decoded) if decoded is not None else None
    has_keywords = keywords_bytes is not None and len(keywords_bytes) > 0
    kw_info = (
        decode_kline_keywords(keywords_bytes)
        if (keywords_bytes is not None and has_keywords)
        else None
    )
    if decoded is not None:
        session.ring.record(
            bus_type=session.bus_type,
            session_id=session.session_id,
            direction="rx",
            raw_data=decoded.raw,
            payload=decoded.payload,
            protocol=session.protocol,
            framing=decoded.framing,
            target_address=decoded.target,
            source_address=decoded.source,
            fmt=decoded.fmt,
            checksum_ok=decoded.checksum_ok,
            checksum_mode=decoded.checksum_mode,
            parse_error=decoded.parse_error,
            meta={"init_mode": "fast_init"},
        )
    result = {
        "mode": "fast_init",
        "ok": (
            decoded is not None
            and decoded.parse_error is None
            and decoded.checksum_ok is not False
            and not decoded.is_negative_response
        ),
        "init_address": f"0x{eff_tgt:02X}" if eff_tgt is not None else None,
        "request_wire_hex": wire.hex(" ").upper(),
        "request_payload_hex": logical.hex(" ").upper(),
        "response": decoded.to_dict() if decoded is not None else None,
        "timed_out": decoded is None,
        "keywords": (
            [int(b) for b in keywords_bytes]
            if (keywords_bytes is not None and has_keywords)
            else []
        ),
        "keywords_hex": (
            keywords_bytes.hex(" ").upper() if (keywords_bytes is not None and has_keywords) else ""
        ),
        "keyword_info": kw_info.to_dict() if kw_info is not None else None,
    }
    session.last_init = result
    return result


def confirm_kline_link_action(  # noqa: PLR0913
    bridge: WorkbenchBridge,
    *,
    action: str,
    rationale: str,
    interface: str,
    baudrate: int,
    protocol: str,
    bus_details: tuple[tuple[str, str], ...],
    preview_frames: tuple[CanTxFrameSpec, ...] = (),
    dangerous_sids: tuple[tuple[int, int, str], ...] = (),
) -> tuple[bool, str]:
    req = CanTxConfirmationRequest(
        kind="control_connection",
        action=action,
        rationale=rationale,
        interface=interface,
        bitrate=baudrate,
        ack_mode=True,
        frames=preview_frames,
        tx_ids=(),
        dangerous_sids=dangerous_sids,
        allow_session_grant=False,
        bus_type="kline",
        protocol=protocol,
        bus_details=bus_details,
    )
    approved, detail, _used = evaluate_can_tx(bridge, req)
    return approved, detail


def build_init_preview(
    *,
    init_mode: Literal["none", "fast_init", "five_baud"],
    init_address: int | None,
    init_payload: bytes | None,
    init_raw_wire: bytes | None,
    source_address: int,
) -> tuple[tuple[CanTxFrameSpec, ...], tuple[tuple[int, int, str], ...]]:
    if init_mode == "none":
        return (), ()
    if init_mode == "five_baud":
        addr = ISO9141_DEFAULT_INIT_ADDR if init_address is None else init_address
        frame = CanTxFrameSpec(
            can_id=addr,
            data=bytes((addr,)),
            target_label=f"0x{addr:02X}",
            meta_label="5-BAUD INIT",
        )
        return (frame,), ()
    if init_raw_wire is not None:
        tgt = init_address or 0
        frame = CanTxFrameSpec(
            can_id=tgt,
            data=init_raw_wire,
            target_label=f"0x{tgt:02X}" if init_address is not None else "RAW",
            meta_label="FAST_INIT RAW",
        )
        danger = detect_dangerous_kline_sids(((tgt, init_raw_wire, True),))
        return (frame,), danger
    payload = bytes((ISO14230_START_COMM_SID,)) if init_payload is None else init_payload
    tgt = init_address or 0
    tgt_label = f"0x{source_address:02X}->0x{tgt:02X}" if init_address is not None else "RAW"
    frame = CanTxFrameSpec(
        can_id=tgt,
        data=payload,
        target_label=tgt_label,
        meta_label="FAST_INIT",
    )
    danger = detect_dangerous_kline_sids(((tgt, payload, False),))
    return (frame,), danger


__all__ = [
    "DEFAULT_KLINE_BAUDRATE",
    "MAX_KLINE_BAUDRATE",
    "MIN_KLINE_BAUDRATE",
    "ValidatedKlineOpen",
    "apply_kline_timings",
    "build_init_preview",
    "confirm_kline_link_action",
    "controller_live_conflict",
    "parse_init_params",
    "parse_kline_parity",
    "parse_kline_pins",
    "parse_kline_protocol",
    "parse_optional_int",
    "run_kline_init",
    "validate_kline_open",
]
