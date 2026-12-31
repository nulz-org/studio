"""Protocol-agnostic raw vehicle bus and K-Line MCP tool registration and monitoring."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Literal

from nulz.mcp.bridge import bus_exclusive_block_reason
from nulz.mcp.bus_arbiter import acquire_bus_access, current_mcp_session_id
from nulz.mcp.bus_sessions import KlineBusSession, get_bus_session_manager
from nulz.mcp.errors import McpToolError
from nulz.mcp.protocol import READ_ONLY_ANNOTATIONS, ToolRegistry, ToolSpec
from nulz.mcp.tools_kline_control import (
    handle_kline_close,
    handle_kline_init_action,
    handle_kline_open,
    handle_kline_reconfigure,
    resolve_session_for_control,
)
from nulz.mcp.tools_kline_init import (
    MAX_KLINE_BAUDRATE,
    MIN_KLINE_BAUDRATE,
    parse_optional_int,
)
from nulz.mcp.tools_kline_tx import (
    MAX_KLINE_RESPONSES,
    MAX_KLINE_TIMEOUT_MS,
    MAX_KLINE_TX_BATCH,
    handle_send_kline_request,
    parse_byte_address,
    parse_kline_framing,
)
from nulz.protocols.kline import KlineFraming, read_kline_frame_from_connection
from nulz.raw_bus import parse_hex_bytes
from nulz.transport.base import TransportError

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.transport.base import TransportProvider, TransportRegistry

MAX_CAPTURE_TIMEOUT_MS = 15_000
MAX_CAPTURE_FRAMES = 256

_SUPPORTED_BUS_TYPES: tuple[str, ...] = ("kline",)


def _bus_types_for_provider(provider: TransportProvider) -> list[str]:
    caps = provider.capabilities
    out: list[str] = []
    if caps.can_frames or caps.isotp_native:
        out.append("can")
    if caps.kline_bytes:
        out.append("kline")
    if caps.external_channels:
        out.append("external_sensor")
    return out


def _handle_discover_bus_adapters(
    bridge: WorkbenchBridge,
    args: dict[str, Any],
) -> dict[str, Any]:
    raw_bt = str(args.get("bus_type", "all") or "all").strip().lower()
    if raw_bt not in {"all", "can", "kline", "external_sensor"}:
        raise McpToolError(
            f"Unsupported bus_type {raw_bt!r}; expected all, can, kline, or external_sensor."
        )

    def _get_reg() -> TransportRegistry:
        block_reason = bus_exclusive_block_reason(bridge)
        if block_reason is not None:
            raise McpToolError(block_reason)
        return bridge.controller().transport_registry

    with acquire_bus_access(bridge, f"discover_bus_adapters:{raw_bt}"):
        reg = bridge.invoke(_get_reg)
        all_providers = reg.providers()
        selected_providers = [
            prov
            for prov in all_providers
            if raw_bt == "all" or raw_bt in _bus_types_for_provider(prov)
        ]
        selected_ids = {prov.provider_id.strip().lower() for prov in selected_providers}
        devices = [
            dev for dev in reg.discover_all() if dev.provider_id.strip().lower() in selected_ids
        ]

    providers_out: list[dict[str, Any]] = []
    for prov in selected_providers:
        avail, detail = prov.is_available()
        providers_out.append(
            {
                "provider_id": prov.provider_id,
                "display_name": prov.display_name,
                "kind": prov.kind,
                "bus_types": _bus_types_for_provider(prov),
                "available": avail,
                "detail": detail,
                "interfaces": list(prov.supported_interfaces()),
                "capabilities": {
                    "can_frames": prov.capabilities.can_frames,
                    "raw_tx": prov.capabilities.raw_tx,
                    "listen_only": prov.capabilities.listen_only,
                    "isotp_native": prov.capabilities.isotp_native,
                    "kline_bytes": prov.capabilities.kline_bytes,
                    "external_channels": prov.capabilities.external_channels,
                },
            }
        )
    return {
        "bus_type": raw_bt,
        "supported_non_can_bus_types": list(_SUPPORTED_BUS_TYPES),
        "providers": providers_out,
        "devices": [
            {
                "provider_id": d.provider_id,
                "interface": d.interface,
                "channel": d.channel,
                "label": d.label,
                "protocol_hint": d.protocol_hint,
                "details": d.details,
            }
            for d in devices
        ],
    }


def _handle_bus_status(bridge: WorkbenchBridge, bus_type: str | None) -> dict[str, Any]:
    sid = current_mcp_session_id()
    mgr = get_bus_session_manager(bridge)
    sessions = mgr.list_sessions(bus_type=bus_type)
    gate = bridge.can_tx_gate()
    out_sessions = [
        sess.status_dict(
            granted_targets=gate.granted_tx_ids(session_id=sid, bus_type=sess.bus_type)
        )
        for sess in sessions
    ]
    return {
        "action": "status",
        "bus_type": bus_type or "all",
        "supported_bus_types": list(_SUPPORTED_BUS_TYPES),
        "active_count": len(out_sessions),
        "sessions": out_sessions,
    }


def _handle_control_bus_connection(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip().lower()
    if action not in {"open", "init", "reconfigure", "close", "status"}:
        raise McpToolError(
            f"Unsupported bus connection action {action!r}; "
            "expected open, init, reconfigure, close, or status."
        )
    bus_type = str(args.get("bus_type", "kline") or "kline").strip().lower()
    if action == "status" and bus_type == "all":
        return _handle_bus_status(bridge, None)
    if bus_type not in _SUPPORTED_BUS_TYPES:
        raise McpToolError(
            f"Unsupported bus_type {bus_type!r}. Currently supported non-CAN bus types: "
            f"{', '.join(_SUPPORTED_BUS_TYPES)}."
        )
    if action == "status":
        return _handle_bus_status(bridge, bus_type)
    if action == "open":
        return handle_kline_open(bridge, args)
    if action == "init":
        return handle_kline_init_action(bridge, args)
    if action == "reconfigure":
        return handle_kline_reconfigure(bridge, args)
    return handle_kline_close(bridge, args)


def _capture_kline_passive(  # noqa: PLR0913
    bridge: WorkbenchBridge,
    session: KlineBusSession,
    *,
    timeout_ms: int,
    max_frames: int,
    inter_byte_timeout_ms: int,
    framing_override: KlineFraming | None,
) -> dict[str, Any]:
    eff_framing = framing_override or session.framing
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    ib_s = inter_byte_timeout_ms / 1000.0
    captured: list[dict[str, Any]] = []
    with acquire_bus_access(bridge, f"monitor_bus:capture:{session.session_id}"):
        block = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
        if block is not None:
            raise McpToolError(block)
        if session.closed or not getattr(session.conn, "is_open", False):
            raise McpToolError(f"K-Line session {session.session_id!r} is closed.")
        while len(captured) < max_frames:
            if session.is_closed():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            try:
                with session.io_scope():
                    frame = read_kline_frame_from_connection(
                        session.conn,
                        framing=eff_framing,
                        timeout_s=min(remaining, 0.25),
                        inter_byte_timeout_s=ib_s,
                        hardware_checksum=session.hardware_checksum,
                        rx_strips_checksum=session.rx_strips_checksum,
                    )
            except (TransportError, TimeoutError, OSError) as exc:
                if captured:
                    break
                raise McpToolError(f"Passive K-Line capture failed: {exc}") from exc
            if frame is None:
                continue
            rec = session.ring.record(
                bus_type=session.bus_type,
                session_id=session.session_id,
                direction="rx",
                raw_data=frame.raw,
                payload=frame.payload,
                protocol=session.protocol,
                framing=frame.framing,
                target_address=frame.target,
                source_address=frame.source,
                fmt=frame.fmt,
                checksum_ok=frame.checksum_ok,
                checksum_mode=frame.checksum_mode,
                parse_error=frame.parse_error,
                meta={"passive_capture": True},
            )
            entry = frame.to_dict()
            entry["seq"] = rec.seq
            entry["ts"] = round(rec.timestamp, 6)
            captured.append(entry)
    return {
        "mode": "capture",
        "bus_type": "kline",
        "session_id": session.session_id,
        "protocol": session.protocol,
        "framing": eff_framing,
        "baudrate": session.baudrate,
        "listen_only": session.listen_only,
        "captured_count": len(captured),
        "timed_out": len(captured) == 0,
        "latest_seq": session.ring.latest_seq(),
        "frames": captured,
    }


def _parse_direction(raw_dir: object) -> Literal["rx", "tx"] | None:
    if raw_dir is None:
        return None
    d_str = str(raw_dir).strip().lower()
    if d_str == "rx":
        return "rx"
    if d_str == "tx":
        return "tx"
    raise McpToolError("direction must be 'rx' or 'tx'.")


def _parse_prefix(raw_prefix: object) -> bytes | None:
    if raw_prefix is None:
        return None
    try:
        return parse_hex_bytes(str(raw_prefix))
    except ValueError as exc:
        raise McpToolError(f"Invalid payload_prefix: {exc}") from exc


def _handle_monitor_bus(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    bus_type = str(args.get("bus_type", "kline") or "kline").strip().lower()
    if bus_type not in {"kline", "can", "all"}:
        raise McpToolError(f"Unsupported bus_type {bus_type!r}; expected kline, can, or all.")
    mode = str(args.get("mode", "frames") or "frames").strip().lower()
    if mode not in {"status", "frames", "capture"}:
        raise McpToolError(
            f"Unsupported monitor_bus mode {mode!r}; expected status, frames, capture."
        )

    if mode == "status":
        status = _handle_bus_status(bridge, None if bus_type == "all" else bus_type)
        if bus_type in {"can", "all"}:
            sid = current_mcp_session_id()

            def _can_summary() -> dict[str, Any]:
                ctrl = bridge.controller()
                return {
                    "connected": bool(ctrl.source_is_active()),
                    "provider": getattr(ctrl, "transport_provider", None),
                    "interface": getattr(ctrl, "transport_interface", None),
                    "channel": getattr(ctrl, "pcan_channel", "") or None,
                    "bitrate": int(ctrl.bitrate),
                    "listen_only": bool(getattr(ctrl, "pcan_listen_only", not ctrl.control_active)),
                    "granted_tx_ids": [
                        f"0x{cid:X}" for cid in bridge.can_tx_gate().granted_tx_ids(session_id=sid)
                    ],
                }

            status["can"] = bridge.invoke(_can_summary)
        return status

    if bus_type == "can":
        if mode == "capture":
            raise McpToolError(
                "For live CAN monitoring use monitor_can_bus(mode='wait' or 'frames')."
            )
        max_frames = parse_optional_int(args.get("max_frames"), "max_frames", 1, 2000) or 256
        since_seq = parse_optional_int(args.get("since_seq"), "since_seq", 0, 10**9)
        snap = bridge.raw_bus_monitor().snapshot_frames(
            direction=_parse_direction(args.get("direction")),
            since_seq=since_seq,
            payload_prefix=_parse_prefix(args.get("payload_prefix")),
            limit=max_frames,
        )
        snap["bus_type"] = "can"
        return snap

    if bus_type == "all":
        raise McpToolError("Specify bus_type='kline' or 'can' for mode='frames' or 'capture'.")

    session = resolve_session_for_control(bridge, args)
    if mode == "capture":
        timeout_ms = (
            parse_optional_int(args.get("timeout_ms"), "timeout_ms", 50, MAX_CAPTURE_TIMEOUT_MS)
            or 1000
        )
        max_frames = (
            parse_optional_int(args.get("max_frames"), "max_frames", 1, MAX_CAPTURE_FRAMES) or 32
        )
        ib_ms = parse_optional_int(
            args.get("inter_byte_timeout_ms"), "inter_byte_timeout_ms", 5, 500
        ) or max(25, int(session.p1_max_ms or 20) + 15)
        framing_ov = (
            parse_kline_framing(args["framing"], session.framing)
            if args.get("framing") is not None
            else None
        )
        return _capture_kline_passive(
            bridge,
            session,
            timeout_ms=timeout_ms,
            max_frames=max_frames,
            inter_byte_timeout_ms=min(500, ib_ms),
            framing_override=framing_ov,
        )

    raw_tgt = args.get("target_address")
    tgt_filter = parse_byte_address(raw_tgt, "target_address") if raw_tgt is not None else None
    raw_src = args.get("source_address")
    src_filter = parse_byte_address(raw_src, "source_address") if raw_src is not None else None
    since_seq = parse_optional_int(args.get("since_seq"), "since_seq", 0, 10**9)
    max_frames = parse_optional_int(args.get("max_frames"), "max_frames", 1, 2000) or 256
    snap = session.ring.snapshot(
        direction=_parse_direction(args.get("direction")),
        target_address=tgt_filter,
        source_address=src_filter,
        since_seq=since_seq,
        payload_prefix=_parse_prefix(args.get("payload_prefix")),
        limit=max_frames,
    )
    snap["mode"] = "frames"
    snap["bus_type"] = "kline"
    snap["session_id"] = session.session_id
    return snap


def register_bus_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register protocol-agnostic raw vehicle bus and K-Line MCP tools."""
    registry.register(
        ToolSpec(
            name="discover_bus_adapters",
            description=(
                "Read-only discovery of registered vehicle bus transport providers and host "
                "adapters, optionally filtered by bus_type (all, can, kline, external_sensor)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "bus_type": {
                        "type": "string",
                        "enum": ["all", "can", "kline", "external_sensor"],
                        "default": "all",
                    },
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_discover_bus_adapters(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )

    registry.register(
        ToolSpec(
            name="control_bus_connection",
            description=(
                "Open, initialize (fast_init / five_baud), reconfigure, inspect status, or close "
                "a non-CAN raw vehicle bus session (currently K-Line ISO 14230 / ISO 9141 / raw; "
                "structured for future buses such as LIN). Passive listen-only open, status, and "
                "close run directly; active open and link initialization require explicit operator "
                "confirmation with a rationale. Hardware-checksum adapters (SM2/J2534 with "
                "no_checksum=false) reject raw init_request_hex unless no_checksum=true."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["open", "init", "reconfigure", "close", "status"],
                    },
                    "bus_type": {
                        "type": "string",
                        "enum": ["kline", "all"],
                        "default": "kline",
                    },
                    "session_id": {"type": "string"},
                    "provider": {"type": "string"},
                    "interface": {"type": "string"},
                    "channel": {"type": "string"},
                    "protocol": {
                        "type": "string",
                        "enum": ["iso14230", "kwp2000", "iso9141", "raw", "kline"],
                    },
                    "framing": {"type": "string", "enum": ["iso14230", "iso9141", "raw"]},
                    "header_mode": {
                        "type": "string",
                        "enum": ["auto", "short", "length_byte", "no_address"],
                    },
                    "address_mode": {"type": "string", "enum": ["physical", "functional"]},
                    "baudrate": {
                        "type": "integer",
                        "minimum": MIN_KLINE_BAUDRATE,
                        "maximum": MAX_KLINE_BAUDRATE,
                    },
                    "bitrate": {
                        "type": "integer",
                        "minimum": MIN_KLINE_BAUDRATE,
                        "maximum": MAX_KLINE_BAUDRATE,
                    },
                    "listen_only": {"type": "boolean"},
                    "target_address": {"type": ["integer", "string"]},
                    "source_address": {"type": ["integer", "string"]},
                    "priority": {"type": ["integer", "string"]},
                    "pins": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "k_pin": {"type": "integer"},
                                    "l_pin": {"type": "integer"},
                                    "k_line_only": {"type": "boolean"},
                                },
                            },
                        ],
                    },
                    "k_pin": {"type": "integer"},
                    "l_pin": {"type": "integer"},
                    "k_line_only": {"type": "boolean"},
                    "parity": {"type": "string", "enum": ["none", "odd", "even"]},
                    "no_checksum": {"type": "boolean"},
                    "strip_echo": {"type": "boolean"},
                    "p1_max_ms": {"type": "integer", "minimum": 1, "maximum": 500},
                    "p3_min_ms": {"type": "integer", "minimum": 0, "maximum": 5000},
                    "p4_min_ms": {"type": "integer", "minimum": 0, "maximum": 500},
                    "init_mode": {"type": "string", "enum": ["none", "fast_init", "five_baud"]},
                    "init_address": {"type": ["integer", "string"]},
                    "init_payload_hex": {"type": "string"},
                    "init_request_hex": {"type": "string"},
                    "init_timeout_ms": {"type": "integer", "minimum": 100, "maximum": 10000},
                    "rationale": {"type": "string"},
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_control_bus_connection(bridge, args),
            read_only=False,
        )
    )

    kline_req_item_props: dict[str, Any] = {
        "payload_hex": {"type": "string"},
        "raw_hex": {"type": "string"},
        "target_address": {"type": ["integer", "string"]},
        "source_address": {"type": ["integer", "string"]},
        "priority": {"type": ["integer", "string"]},
        "address_mode": {"type": "string", "enum": ["physical", "functional"]},
        "framing": {"type": "string", "enum": ["iso14230", "iso9141", "raw"]},
        "header_mode": {
            "type": "string",
            "enum": ["auto", "short", "length_byte", "no_address"],
        },
        "delay_ms": {"type": "number", "minimum": 0, "maximum": 5000},
        "expect_response": {"type": "boolean"},
        "timeout_ms": {"type": "integer", "minimum": 50, "maximum": MAX_KLINE_TIMEOUT_MS},
        "max_responses": {"type": "integer", "minimum": 1, "maximum": MAX_KLINE_RESPONSES},
        "inter_byte_timeout_ms": {"type": "integer", "minimum": 5, "maximum": 500},
    }

    registry.register(
        ToolSpec(
            name="send_kline_request",
            description=(
                "Transmit a single or batched (1..32) K-Line request on an open active K-Line "
                "session after explicit operator confirmation, with automatic ISO 14230 / "
                "ISO 9141 framing, sensitive-service safety checks, NRC 0x78 handling, optional "
                "per-session target grant (framed session-default requests only; raw_hex and "
                "per-request framing/source overrides always confirm per call), and decoded "
                "response capture. Sessions with hardware checksum enabled reject raw_hex and "
                "framing='raw' unless opened with no_checksum=true."
            ),
            input_schema={
                "type": "object",
                "required": ["rationale"],
                "properties": {
                    "session_id": {"type": "string"},
                    "rationale": {"type": "string"},
                    **kline_req_item_props,
                    "requests": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_KLINE_TX_BATCH,
                        "items": {
                            "type": "object",
                            "properties": kline_req_item_props,
                            "additionalProperties": False,
                        },
                    },
                    "flush_rx": {"type": "boolean", "default": True},
                    "handle_nrc78": {"type": "boolean", "default": True},
                    "skip_echo": {"type": "boolean", "default": True},
                    "stop_on_error": {"type": "boolean", "default": True},
                    "p2_star_ms": {"type": "integer", "minimum": 500, "maximum": 15000},
                },
                "additionalProperties": False,
            },
            handler=lambda args: handle_send_kline_request(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="monitor_bus",
            description=(
                "Read-only protocol-agnostic raw bus status, buffered RX/TX frame history, and "
                "passive non-transmitting K-Line live capture."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "bus_type": {
                        "type": "string",
                        "enum": ["kline", "can", "all"],
                        "default": "kline",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["status", "frames", "capture"],
                        "default": "frames",
                    },
                    "session_id": {"type": "string"},
                    "direction": {"type": "string", "enum": ["rx", "tx"]},
                    "target_address": {"type": ["integer", "string"]},
                    "source_address": {"type": ["integer", "string"]},
                    "since_seq": {"type": "integer", "minimum": 0},
                    "payload_prefix": {"type": "string"},
                    "max_frames": {"type": "integer", "minimum": 1, "maximum": 2000},
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 50,
                        "maximum": MAX_CAPTURE_TIMEOUT_MS,
                    },
                    "inter_byte_timeout_ms": {"type": "integer", "minimum": 5, "maximum": 500},
                    "framing": {"type": "string", "enum": ["iso14230", "iso9141", "raw"]},
                },
                "additionalProperties": False,
            },
            handler=lambda args: _handle_monitor_bus(bridge, args),
            read_only=True,
            annotations=READ_ONLY_ANNOTATIONS,
        )
    )


__all__ = ["register_bus_tools"]
