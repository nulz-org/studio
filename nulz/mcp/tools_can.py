"""Confirmed CAN bus transmit/receive and connection control MCP tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.mcp.bridge import CanTxConfirmationRequest, bus_exclusive_block_reason
from nulz.mcp.bus_arbiter import acquire_bus_access, current_mcp_session_id
from nulz.mcp.bus_sessions import active_bus_session_conflict
from nulz.mcp.errors import McpToolError
from nulz.mcp.protocol import ToolRegistry, ToolSpec
from nulz.mcp.tools_bus import register_bus_tools
from nulz.mcp.tools_can_tx import (
    ISOTP_FLOW_CONTROL,
    MAX_EXPECT_FRAMES,
    MAX_EXPECT_TIMEOUT_MS,
    MAX_TX_BATCH,
    _BusChangedError,
    _collect_responses,
    _confirm_tx,
    _handle_send_can_frames,
    _IsoTpCollector,
    _parse_frame_specs,
    _require_rationale,
    _submit_frames_chunked,
    parse_can_id,
)

if TYPE_CHECKING:
    from nulz.mcp.bridge import WorkbenchBridge
    from nulz.transport.base import TransportRegistry

__all__ = [
    "ISOTP_FLOW_CONTROL",
    "MAX_EXPECT_FRAMES",
    "MAX_EXPECT_TIMEOUT_MS",
    "MAX_TX_BATCH",
    "_BusChangedError",
    "_IsoTpCollector",
    "_collect_responses",
    "_confirm_tx",
    "_parse_frame_specs",
    "_require_rationale",
    "_submit_frames_chunked",
    "parse_can_id",
    "register_can_tools",
]

_DEFAULT_PYTHON_CAN_CHANNELS: dict[str, str] = {
    "pcan": "PCAN_USBBUS1",
    "socketcan": "can0",
    "virtual": "vcan0",
    "kvaser": "0",
    "vector": "0",
}


def _discover_adapters_payload(bridge: WorkbenchBridge) -> dict[str, Any]:
    # Fetch only the registry reference on the UI thread; run OS/driver
    # discovery off the Qt GUI thread so scanning never freezes the UI.
    def _get_reg() -> TransportRegistry:
        block_reason = bus_exclusive_block_reason(bridge)
        if block_reason is not None:
            raise McpToolError(block_reason)
        return bridge.controller().transport_registry

    with acquire_bus_access(bridge, "discover_can_adapters"):
        reg = bridge.invoke(_get_reg)
        devices = reg.discover_all()
    return {
        "action": "discover_adapters",
        "providers": reg.describe_providers(),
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


def _can_connection_status(
    bridge: WorkbenchBridge,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    ctrl = bridge.controller()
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
    model_can_id = getattr(ctrl.model, "can_id", None)
    prov_id = getattr(ctrl, "transport_provider", None)
    iface = getattr(ctrl, "transport_interface", None)
    hw_listen_only: bool | None = None
    if isinstance(prov_id, str) and prov_id.strip():
        norm_prov = prov_id.strip().lower()
        norm_iface = iface.strip().lower() if isinstance(iface, str) else ""
        eff_iface = "can" if (norm_prov in {"sm2", "j2534"} and norm_iface == "iso15765") else iface
        try:
            prov = ctrl.transport_registry.get(norm_prov)
        except KeyError:
            hw_listen_only = None
        else:
            hw_listen_only = bool(prov.supports_hardware_listen_only(eff_iface))
    return {
        "action": "status",
        "connected": bool(ctrl.source_is_active()),
        "mode": mode,
        "provider": prov_id,
        "interface": iface,
        "channel": getattr(ctrl, "pcan_channel", "") or None,
        "bitrate": int(ctrl.bitrate),
        "can_id": f"0x{int(model_can_id):03X}" if model_can_id is not None else None,
        "listen_only": bool(getattr(ctrl, "pcan_listen_only", not ctrl.control_active)),
        "hardware_listen_only": hw_listen_only,
        "control_active": bool(ctrl.control_active),
        "source_state": ctrl.source_state,
        "source_detail": ctrl.source_detail,
        "granted_tx_ids": [
            f"0x{cid:X}" for cid in bridge.can_tx_gate().granted_tx_ids(session_id=session_id)
        ],
    }


def _can_connection_disconnect(bridge: WorkbenchBridge) -> dict[str, Any]:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        raise McpToolError(block_reason)
    revoked = bridge.can_tx_gate().revoke_session_grants(bus_type="can")
    ctrl = bridge.controller()
    ctrl.stop_source()
    return {
        "action": "disconnect",
        "connected": False,
        "revoked_tx_grants": [f"0x{cid:X}" for cid in revoked],
    }


@dataclass(frozen=True)
class _ValidatedConnectParams:
    action: str
    is_reconnect: bool
    provider_id: str
    interface: str
    channel: str
    listen_only: bool
    hw_listen_only: bool
    can_id: int | None
    eff_bitrate: int
    bitrate_val: int | None


def _check_bus_session_conflict(bridge: WorkbenchBridge, provider_id: str, channel: str) -> None:
    bus_conflict = active_bus_session_conflict(bridge, provider_id=provider_id, channel=channel)
    if bus_conflict is not None:
        raise McpToolError(
            f"Adapter {provider_id} ({channel}) is currently held by open "
            f"{bus_conflict.bus_type} session {bus_conflict.session_id!r}. Close it first via "
            "control_bus_connection(action='close')."
        )


def _validate_connect_params(
    bridge: WorkbenchBridge,
    args: dict[str, Any],
    *,
    action: str,
    is_reconnect: bool,
    bitrate_val: int | None,
) -> _ValidatedConnectParams:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        raise McpToolError(block_reason)
    ctrl = bridge.controller()
    if is_reconnect:
        raw_provider = (
            str(args.get("provider", "")).strip().lower()
            or str(getattr(ctrl, "transport_provider", "python-can") or "python-can")
            .strip()
            .lower()
        )
        raw_interface = (
            str(args.get("interface", "")).strip().lower()
            or str(getattr(ctrl, "transport_interface", "") or "").strip().lower()
        )
        raw_channel = (
            str(args.get("channel", "")).strip()
            or str(getattr(ctrl, "pcan_channel", "") or "").strip()
        )
        if "listen_only" in args and args["listen_only"] is not None:
            eff_listen_only = bool(args["listen_only"])
        else:
            eff_listen_only = bool(getattr(ctrl, "pcan_listen_only", not ctrl.control_active))
    else:
        raw_provider = str(args.get("provider", "python-can")).strip().lower() or "python-can"
        raw_interface = str(args.get("interface", "")).strip().lower()
        raw_channel = str(args.get("channel", "")).strip()
        eff_listen_only = bool(args.get("listen_only", True))

    ok_tr, err_tr, norm_prov, norm_iface = ctrl.validate_live_can_transport(
        raw_provider, raw_interface
    )
    if not ok_tr:
        raise McpToolError(err_tr)
    prov = ctrl.transport_registry.get(norm_prov)
    hw_listen_only = prov.supports_hardware_listen_only(norm_iface)
    ch = raw_channel
    if not ch and norm_prov == "python-can":
        ch = _DEFAULT_PYTHON_CAN_CHANNELS.get(norm_iface, "")
    elif not ch and norm_prov in {"sm2", "gs_usb"}:
        ch = "0"
    if not ch:
        raise McpToolError(f"{action} requires a non-empty 'channel' for {norm_prov}/{norm_iface}")
    _check_bus_session_conflict(bridge, norm_prov, ch)
    can_id_val = args.get("can_id")
    cid: int | None
    if can_id_val is None:
        raw_cid = getattr(ctrl.model, "can_id", None)
        cid = int(raw_cid) if raw_cid is not None else None
    else:
        cid = parse_can_id(can_id_val, extended=False)
        if not (0 <= cid <= 0x7FF):
            raise McpToolError(f"can_id must be in 0x000..0x7FF, got 0x{cid:X}")
    return _ValidatedConnectParams(
        action=action,
        is_reconnect=is_reconnect,
        provider_id=norm_prov,
        interface=norm_iface,
        channel=ch,
        listen_only=eff_listen_only,
        hw_listen_only=hw_listen_only,
        can_id=cid,
        eff_bitrate=bitrate_val or int(ctrl.bitrate),
        bitrate_val=bitrate_val,
    )


def _execute_can_connect(
    bridge: WorkbenchBridge,
    params: _ValidatedConnectParams,
    revoked: list[int],
) -> dict[str, Any]:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        raise McpToolError(block_reason)
    _check_bus_session_conflict(bridge, params.provider_id, params.channel)
    ctrl = bridge.controller()
    prev_provider = str(getattr(ctrl, "transport_provider", "") or "").strip().lower()
    preserved_opts = (
        dict(getattr(ctrl, "transport_options", {}) or {})
        if params.provider_id == prev_provider
        else {}
    )
    if params.is_reconnect or (
        hasattr(ctrl, "has_primary_protocol_session") and ctrl.has_primary_protocol_session()
    ):
        ctrl.stop_source()
    ok = ctrl.start_pcan(
        params.channel,
        listen_only=params.listen_only,
        provider_id=params.provider_id,
        interface=params.interface,
        bitrate=params.bitrate_val,
        transport_options=preserved_opts,
    )
    if ok:
        bridge.sync_source_mode(
            channel=params.channel,
            can_id=params.can_id,
            ack=not params.listen_only,
            demo=False,
            provider_id=params.provider_id,
            interface=params.interface,
            bitrate=int(ctrl.bitrate),
            transport_options=preserved_opts,
            connect_mode="can",
            connect_target_id="",
        )
    return {
        "action": params.action,
        "approved": True,
        "ok": ok,
        "provider": params.provider_id,
        "interface": params.interface,
        "channel": params.channel,
        "bitrate": int(ctrl.bitrate),
        "can_id": f"0x{params.can_id:03X}" if params.can_id is not None else None,
        "listen_only": params.listen_only,
        "hardware_listen_only": params.hw_listen_only,
        "revoked_tx_grants": [f"0x{cid:X}" for cid in revoked],
        "source_state": ctrl.source_state,
        "source_detail": ctrl.source_detail,
    }


def _handle_control_can_connection(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).strip()
    if action not in {"connect", "disconnect", "status", "reconnect"}:
        raise McpToolError(f"Unsupported CAN connection action: {action!r}")

    if action == "status":
        sid = current_mcp_session_id()
        return bridge.invoke(lambda: _can_connection_status(bridge, session_id=sid))
    if action == "disconnect":
        with acquire_bus_access(bridge, "control_can_connection:disconnect"):
            return bridge.invoke(lambda: _can_connection_disconnect(bridge))

    is_reconnect = action == "reconnect"
    raw_bitrate = args.get("bitrate")
    bitrate_val = int(raw_bitrate) if raw_bitrate is not None else None
    if bitrate_val is not None and not (1_200 <= bitrate_val <= 8_000_000):
        raise McpToolError(f"bitrate out of range (1200..8000000): {bitrate_val}")

    params = bridge.invoke(
        lambda: _validate_connect_params(
            bridge,
            args,
            action=action,
            is_reconnect=is_reconnect,
            bitrate_val=bitrate_val,
        )
    )
    # Require explicit operator confirmation whenever active bus ACK is
    # enabled OR the chosen adapter lacks hardware listen-only support.
    if (not params.listen_only) or (not params.hw_listen_only):
        rationale = _require_rationale(args)
        req = CanTxConfirmationRequest(
            kind="control_connection",
            action="reconnect_ack" if is_reconnect else "connect_ack",
            rationale=rationale,
            interface=f"{params.provider_id}:{params.interface}:{params.channel}",
            bitrate=params.eff_bitrate,
            ack_mode=True,
            allow_session_grant=False,
        )
        approved, detail, _used = _confirm_tx(bridge, req)
        if not approved:
            return {
                "action": action,
                "approved": False,
                "connected": False,
                "hardware_listen_only": params.hw_listen_only,
                "reason": detail,
            }

    # Always revoke prior session TX grants when opening/switching a CAN transport
    # so approvals granted on e.g. virtual:vcan0 cannot carry over to a live vehicle bus.
    with acquire_bus_access(bridge, f"control_can_connection:{action}"):
        revoked = bridge.can_tx_gate().revoke_session_grants(bus_type="can")
        return bridge.invoke(lambda: _execute_can_connect(bridge, params, revoked))


def register_can_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register confirmed CAN TX/RX and connection-control MCP tools."""
    registry.register(
        ToolSpec(
            name="send_can_frames",
            description=(
                "Transmit 1..64 validated Classic CAN frames on an active/ACK CAN connection "
                "after explicit operator confirmation, optionally capturing RX responses and "
                "reassembling ISO-TP multi-frame replies."
            ),
            input_schema={
                "type": "object",
                "required": ["frames", "rationale"],
                "properties": {
                    "frames": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_TX_BATCH,
                        "items": {
                            "type": "object",
                            "required": ["can_id"],
                            "properties": {
                                "can_id": {"type": ["integer", "string"]},
                                "data_hex": {"type": "string"},
                                "is_extended_id": {"type": "boolean"},
                                "is_remote_frame": {"type": "boolean"},
                                "delay_ms": {"type": "number"},
                            },
                        },
                    },
                    "rationale": {"type": "string"},
                    "expect_response": {
                        "type": "object",
                        "properties": {
                            "can_ids": {
                                "type": "array",
                                "items": {"type": ["integer", "string"]},
                            },
                            "timeout_ms": {"type": "integer"},
                            "max_frames": {"type": "integer"},
                            "isotp_reassemble": {"type": "boolean"},
                            "flow_control_tx_id": {"type": ["integer", "string"]},
                            "flow_control_extended": {"type": "boolean"},
                        },
                    },
                },
            },
            handler=lambda args: _handle_send_can_frames(bridge, args),
            read_only=False,
        )
    )

    registry.register(
        ToolSpec(
            name="discover_can_adapters",
            description=(
                "Read-only discovery of registered CAN, J2534 PassThru, K-Line, and "
                "external sensor transport providers and connected host adapters."
            ),
            input_schema={
                "type": "object",
                "properties": {},
            },
            handler=lambda _args: _discover_adapters_payload(bridge),
            read_only=True,
        )
    )

    registry.register(
        ToolSpec(
            name="control_can_connection",
            description=(
                "Connect, disconnect, reconnect, or inspect status of a live CAN bus adapter. "
                "Passive listen-only connect, status, and disconnect run directly; active ACK "
                "connect/reconnect requires explicit operator confirmation."
            ),
            input_schema={
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "connect",
                            "disconnect",
                            "status",
                            "reconnect",
                        ],
                    },
                    "provider": {"type": "string"},
                    "interface": {"type": "string"},
                    "channel": {"type": "string"},
                    "bitrate": {"type": "integer", "minimum": 1200, "maximum": 8000000},
                    "can_id": {"type": ["integer", "string"]},
                    "listen_only": {"type": "boolean"},
                    "rationale": {"type": "string"},
                },
            },
            handler=lambda args: _handle_control_can_connection(bridge, args),
            read_only=False,
        )
    )
    register_bus_tools(registry, bridge)
