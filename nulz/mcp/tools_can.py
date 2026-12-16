"""Confirmed CAN bus transmit/receive and connection control MCP tools."""

from __future__ import annotations

import time
from typing import Any, Sequence

from tools.can_dashboard.controller_pages import _catalog_entry_to_slot
from tools.can_dashboard.controller_types import CONTROL_QUEUE_SIZE
from tools.can_dashboard.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    WorkbenchBridge,
    detect_dangerous_sids,
)
from tools.can_dashboard.mcp.errors import McpToolError
from tools.can_dashboard.mcp.protocol import ToolRegistry, ToolSpec
from tools.can_dashboard.raw_bus import RawCanFrame, parse_hex_bytes
from tools.can_dashboard.sources import CALIBRATION_REQUEST, CALIBRATION_REQUEST_ID
from tools.can_dashboard.transport.isotp import (
    IsoTpReceiver,
    encode_flow_control,
)
from tools.logs import can_telemetry_schema

MAX_TX_BATCH = 64
MAX_EXPECT_TIMEOUT_MS = 10_000
MAX_EXPECT_FRAMES = 256
ISOTP_FLOW_CONTROL = encode_flow_control()


def _resolve_mcp_watch_args(
    ctrl,
    args: dict[str, Any],
) -> tuple[tuple[can_telemetry_schema.WatchSlotSpec, ...], int]:
    preset = args.get("preset")
    parameters = args.get("parameters")
    divider_raw = args.get("divider")
    if preset:
        try:
            slots, default_div = ctrl.resolve_watch_preset(str(preset))
        except ValueError as error:
            raise McpToolError(str(error)) from error
        divider = default_div if divider_raw is None else int(divider_raw)
        return slots, divider
    if not isinstance(parameters, list) or not parameters:
        raise McpToolError(
            "set_dynamic_watch requires either 'preset' or a non-empty 'parameters' list."
        )
    by_name = {
        str(row["name"]): row
        for row in ctrl.watch_catalog_parameters()
        if isinstance(row, dict) and "name" in row
    }
    slots = []
    missing = []
    for name in parameters:
        entry = by_name.get(str(name))
        if entry is None:
            missing.append(str(name))
        else:
            slots.append(_catalog_entry_to_slot(entry))
    if missing:
        raise McpToolError(
            f"Unknown Dynamic Watch catalog parameters: {', '.join(missing)}"
        )
    divider = 1 if divider_raw is None else int(divider_raw)
    return tuple(slots), divider


def parse_can_id(value: Any, *, extended: bool = False) -> int:
    """Parse an integer or hex string CAN ID and validate standard/extended bounds."""
    if isinstance(value, bool):
        raise McpToolError("can_id must be an integer or hex string, not bool.")
    if isinstance(value, int):
        cid = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise McpToolError("can_id cannot be empty.")
        try:
            cid = int(text, 16) if text.lower().startswith("0x") else int(text, 0)
        except ValueError as error:
            raise McpToolError(f"Invalid can_id {value!r}.") from error
    else:
        raise McpToolError(f"Unsupported can_id type: {type(value).__name__}")
    upper = 0x1FFFFFFF if extended else 0x7FF
    if not (0 <= cid <= upper):
        kind = "extended (29-bit)" if extended else "standard (11-bit)"
        raise McpToolError(
            f"can_id 0x{cid:X} out of range for {kind} CAN frame (0..0x{upper:X})."
        )
    return cid


def _parse_frame_specs(raw_frames: Any) -> tuple[CanTxFrameSpec, ...]:
    if not isinstance(raw_frames, list) or not raw_frames:
        raise McpToolError("frames must be a non-empty list of 1..64 CAN frame objects.")
    if len(raw_frames) > MAX_TX_BATCH:
        raise McpToolError(f"At most {MAX_TX_BATCH} frames may be transmitted per call.")
    parsed: list[CanTxFrameSpec] = []
    for idx, item in enumerate(raw_frames):
        if not isinstance(item, dict):
            raise McpToolError(f"frames[{idx}] must be an object.")
        is_ext = bool(item.get("is_extended_id", False))
        is_rtr = bool(item.get("is_remote_frame", False))
        cid = parse_can_id(item.get("can_id"), extended=is_ext)
        raw_data = item.get("data_hex", item.get("data", ""))
        if is_rtr and not raw_data:
            data = b""
        elif isinstance(raw_data, list):
            try:
                data = bytes(int(b) for b in raw_data)
            except (TypeError, ValueError) as error:
                raise McpToolError(f"frames[{idx}] has invalid byte list.") from error
        elif isinstance(raw_data, str):
            try:
                data = parse_hex_bytes(raw_data)
            except ValueError as error:
                raise McpToolError(f"frames[{idx}] invalid data_hex: {error}") from error
        else:
            raise McpToolError(f"frames[{idx}] data_hex must be a hex string or byte list.")
        if len(data) > 8:
            raise McpToolError(f"frames[{idx}] payload length {len(data)} exceeds Classic CAN DLC 8.")
        raw_delay = item.get("delay_ms", 0.0)
        try:
            delay_ms = float(raw_delay)
        except (TypeError, ValueError) as error:
            raise McpToolError(f"frames[{idx}] delay_ms must be numeric.") from error
        if delay_ms < 0.0 or delay_ms > 5000.0:
            raise McpToolError(f"frames[{idx}] delay_ms must be in 0..5000 ms.")
        parsed.append(
            CanTxFrameSpec(
                can_id=cid,
                data=data,
                is_extended_id=is_ext,
                is_remote_frame=is_rtr,
                delay_ms=delay_ms,
            )
        )
    return tuple(parsed)


def _require_rationale(args: dict[str, Any]) -> str:
    rationale = str(args.get("rationale", "")).strip()
    if not rationale:
        raise McpToolError("rationale is required for CAN transmit actions.")
    return rationale


def _confirm_tx(
    bridge: WorkbenchBridge,
    request: CanTxConfirmationRequest,
) -> tuple[bool, str, bool]:
    gate = bridge.can_tx_gate()
    return gate.evaluate(
        request,
        confirmer=lambda req: bridge.invoke(
            lambda: bridge.confirm_can_tx(req), timeout_s=300.0
        ),
    )


class _BusChangedError(Exception):
    """Internal signal when the active CAN connection changes before/during TX."""


def _submit_frames_chunked(
    bridge: WorkbenchBridge,
    frames: Sequence[CanTxFrameSpec],
    *,
    expected_generation: int | None = None,
) -> tuple[list[int], int, int]:
    """Submit frames through DashboardController in queue-safe chunks.

    Atomically verifies ``expected_generation`` inside each ``bridge.invoke``
    call and captures ``since_seq`` immediately before queuing the first chunk.
    """
    request_ids: list[int] = []
    sent_count = 0
    since_seq = 0
    captured_seq = False
    chunk_size = max(1, CONTROL_QUEUE_SIZE - 2)
    idx = 0
    while idx < len(frames):
        chunk = frames[idx : idx + chunk_size]
        tuples = [
            (
                f.can_id,
                f.data,
                f.is_extended_id,
                f.is_remote_frame,
                f.delay_ms / 1000.0,
            )
            for f in chunk
        ]
        deadline = time.monotonic() + 5.0
        while True:
            def _submit_one(t=tuples, capture_seq=not captured_seq) -> tuple[str, str, int | None, int | None]:
                if bridge.is_flashing_active():
                    return ("flashing", "Blocked while ECU flashing is active.", None, None)
                ctrl = bridge.controller()
                if expected_generation is not None and (
                    int(ctrl.generation) != expected_generation
                    or ctrl.player is not None
                    or ctrl.demo_source
                    or not ctrl.control_active
                    or ctrl.control_requests is None
                    or ctrl.worker is None
                    or not ctrl.worker.is_alive()
                ):
                    return (
                        "bus_changed",
                        "CAN connection changed while awaiting operator confirmation; transmit cancelled.",
                        None,
                        None,
                    )
                seq_now = ctrl.raw_bus_monitor.latest_seq() if capture_seq else None
                ok, detail, req_id = ctrl.submit_raw_can_frames(t)
                return ("ok" if ok else "err", detail, req_id, seq_now)

            status, detail, req_id, seq_now = bridge.invoke(_submit_one)
            if status == "flashing":
                raise McpToolError(detail)
            if status == "bus_changed":
                if sent_count == 0:
                    raise _BusChangedError(detail)
                raise McpToolError(detail)
            if status == "ok":
                if not captured_seq and seq_now is not None:
                    since_seq = seq_now
                    captured_seq = True
                if req_id is not None:
                    request_ids.append(req_id)
                sent_count += len(chunk)
                break
            if "full" in detail.lower() and time.monotonic() < deadline:
                time.sleep(0.01)
                continue
            raise McpToolError(detail)
        idx += len(chunk)
    return request_ids, sent_count, since_seq


class _IsoTpCollector:
    """Thin adapter over shared ``IsoTpReceiver`` for MCP ``send_can_frames``."""

    def __init__(self, *, n_cr_timeout: float = 1.0) -> None:
        self._rx = IsoTpReceiver(n_cr_timeout=max(1.0, float(n_cr_timeout)))
        self.last_flow_control_frame: bytes | None = None

    @property
    def expected_len(self) -> int | None:
        return self._rx.expected_len

    @property
    def payload(self) -> bytearray:
        return self._rx.payload

    @property
    def complete(self) -> bool:
        return self._rx.complete

    @property
    def source_id(self) -> int | None:
        return self._rx.source_id

    @property
    def error(self) -> str | None:
        return self._rx.error

    def feed(self, frame: RawCanFrame) -> bool:
        """Process one RX frame. Returns True if an ISO-TP Flow Control frame should be sent."""
        self.last_flow_control_frame = None
        if not frame.data:
            return False
        res = self._rx.feed(
            frame.data,
            arbitration_id=frame.arbitration_id,
            now=frame.received_monotonic,
        )
        if res.need_flow_control:
            self.last_flow_control_frame = res.flow_control_frame
        return res.need_flow_control


def _collect_responses(
    bridge: WorkbenchBridge,
    *,
    since_seq: int,
    can_ids: set[int],
    timeout_ms: int,
    max_frames: int,
    isotp_reassemble: bool,
    flow_control_tx_id: int | None,
    flow_control_extended: bool,
    expected_generation: int | None = None,
) -> dict[str, Any]:
    monitor = bridge.raw_bus_monitor()
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    cursor = since_seq
    collected: list[RawCanFrame] = []
    isotp = (
        _IsoTpCollector(n_cr_timeout=max(1.0, timeout_ms / 1000.0))
        if isotp_reassemble
        else None
    )
    fc_sent = False
    bus_changed = False

    while len(collected) < max_frames:
        remaining_s = deadline - time.monotonic()
        if remaining_s <= 0.0:
            break
        rows, new_cursor = monitor.wait_for_frames(
            since_seq=cursor,
            can_ids=tuple(can_ids) if can_ids else None,
            direction="rx",
            limit=max_frames - len(collected),
            timeout_s=min(0.05, remaining_s),
        )
        if new_cursor > cursor:
            cursor = new_cursor
        if expected_generation is not None and rows:
            still_same = bridge.invoke(
                lambda: int(bridge.controller().generation) == expected_generation
            )
            if not still_same:
                bus_changed = True
                break
        for frame in rows:
            collected.append(frame)
            if isotp is not None:
                need_fc = isotp.feed(frame)
                if need_fc and flow_control_tx_id is not None:
                    fc_bytes = isotp.last_flow_control_frame or ISOTP_FLOW_CONTROL

                    def _send_fc(payload=fc_bytes) -> tuple[bool, str, int | None]:
                        if bridge.is_flashing_active():
                            return False, "bus_changed", None
                        ctrl = bridge.controller()
                        if (
                            expected_generation is not None
                            and int(ctrl.generation) != expected_generation
                        ):
                            return False, "bus_changed", None
                        return ctrl.submit_raw_can_frames(
                            [
                                (
                                    flow_control_tx_id,
                                    payload,
                                    flow_control_extended,
                                    False,
                                    0.0,
                                )
                            ]
                        )

                    ok, detail, _req_id = bridge.invoke(_send_fc)
                    if detail == "bus_changed":
                        bus_changed = True
                        break
                    if ok:
                        fc_sent = True
                if isotp.complete or isotp.error is not None:
                    break
        if bus_changed:
            break
        if isotp is not None and (isotp.complete or isotp.error is not None):
            break
        if len(collected) >= max_frames:
            break

    result: dict[str, Any] = {
        "frames": [frame.to_dict() for frame in collected],
        "count": len(collected),
        "timed_out": len(collected) == 0
        or (isotp is not None and not isotp.complete and isotp.error is None),
        "latest_seq": cursor,
    }
    if isotp is not None:
        result["isotp"] = {
            "complete": isotp.complete,
            "source_id": (
                f"0x{isotp.source_id:X}" if isotp.source_id is not None else None
            ),
            "expected_length": isotp.expected_len,
            "payload_hex": isotp.payload.hex(" ").upper(),
            "flow_control_sent": fc_sent,
            "error": isotp.error,
        }
    return result


def register_can_tools(registry: ToolRegistry, bridge: WorkbenchBridge) -> None:
    """Register confirmed CAN TX/RX and connection-control MCP tools."""

    def send_can_frames(args: dict[str, Any]) -> dict[str, Any]:
        frames = _parse_frame_specs(args.get("frames"))
        rationale = _require_rationale(args)

        expect = args.get("expect_response")
        expect_ids: set[int] = set()
        expect_timeout_ms = 500
        expect_max_frames = 32
        isotp_reassemble = False
        flow_control_tx_id: int | None = None
        flow_control_ext = False
        if expect is not None:
            if not isinstance(expect, dict):
                raise McpToolError("expect_response must be an object.")
            raw_ids = expect.get("can_ids", [])
            if isinstance(raw_ids, list):
                for raw_id in raw_ids:
                    expect_ids.add(parse_can_id(raw_id, extended=True))
            expect_timeout_ms = max(
                10,
                min(MAX_EXPECT_TIMEOUT_MS, int(expect.get("timeout_ms", 500))),
            )
            expect_max_frames = max(
                1,
                min(MAX_EXPECT_FRAMES, int(expect.get("max_frames", 32))),
            )
            isotp_reassemble = bool(expect.get("isotp_reassemble", False))
            if expect.get("flow_control_tx_id") is not None:
                flow_control_ext = bool(expect.get("flow_control_extended", False))
                flow_control_tx_id = parse_can_id(
                    expect["flow_control_tx_id"], extended=flow_control_ext
                )
            elif len({f.can_id for f in frames}) == 1:
                flow_control_tx_id = frames[0].can_id
                flow_control_ext = frames[0].is_extended_id

        def _preflight() -> tuple[str, int, bool, int, int]:
            if bridge.is_flashing_active():
                raise McpToolError("Blocked while ECU flashing is active.")
            ctrl = bridge.controller()
            if ctrl.player is not None:
                raise McpToolError("CAN transmit is unavailable while replay is active.")
            if ctrl.demo_source:
                raise McpToolError(
                    "Raw CAN transmit requires an active/ACK PCAN connection (not demo mode)."
                )
            if (
                ctrl.control_requests is None
                or ctrl.worker is None
                or not ctrl.worker.is_alive()
            ):
                raise McpToolError("CAN transmit requires an active PCAN connection.")
            if not ctrl.control_active:
                raise McpToolError(
                    "CAN transmit rejected: connection is in passive listen-only mode. "
                    "Reconnect with ACK enabled first."
                )
            prov = getattr(ctrl, "transport_provider", "python-can") or "python-can"
            iface = getattr(ctrl, "transport_interface", "pcan") or "pcan"
            ch = ctrl.pcan_channel or "PCAN"
            return (
                f"{prov}:{iface}:{ch}",
                int(ctrl.bitrate),
                bool(ctrl.control_active),
                ctrl.raw_bus_monitor.latest_seq(),
                int(ctrl.generation),
            )

        interface, bitrate, ack_mode, _seq_pre, gen_pre = bridge.invoke(_preflight)
        dangerous = detect_dangerous_sids(frames)
        tx_ids_set = {f.can_id for f in frames}
        confirm_frames: list[CanTxFrameSpec] = list(frames)
        if isotp_reassemble and flow_control_tx_id is not None:
            if flow_control_tx_id not in tx_ids_set:
                confirm_frames.append(
                    CanTxFrameSpec(
                        can_id=flow_control_tx_id,
                        data=ISOTP_FLOW_CONTROL,
                        is_extended_id=flow_control_ext,
                    )
                )
            tx_ids_set.add(flow_control_tx_id)
        unique_tx_ids = tuple(sorted(tx_ids_set))
        confirm_req = CanTxConfirmationRequest(
            kind="send_frames",
            action="send_can_frames",
            rationale=rationale,
            interface=interface,
            bitrate=bitrate,
            ack_mode=ack_mode,
            frames=tuple(confirm_frames),
            tx_ids=unique_tx_ids,
            dangerous_sids=dangerous,
            allow_session_grant=not bool(dangerous),
            source_generation=gen_pre,
        )
        approved, decision_detail, used_grant = _confirm_tx(bridge, confirm_req)
        if not approved:
            return {
                "transmitted": False,
                "approved": False,
                "reason": decision_detail,
                "dangerous_sids": confirm_req.to_dict()["dangerous_sids"],
            }

        try:
            request_ids, queued_count, since_seq = _submit_frames_chunked(
                bridge,
                frames,
                expected_generation=gen_pre,
            )
        except _BusChangedError as exc:
            return {
                "transmitted": False,
                "approved": False,
                "reason": str(exc),
                "dangerous_sids": confirm_req.to_dict()["dangerous_sids"],
            }
        out: dict[str, Any] = {
            "transmitted": True,
            "approved": True,
            "approval_detail": decision_detail,
            "used_session_grant": used_grant,
            "queued_frames": queued_count,
            "request_ids": request_ids,
            "frames": [f.to_dict() for f in frames],
            "dangerous_sids": confirm_req.to_dict()["dangerous_sids"],
        }
        if expect is not None:
            out["response"] = _collect_responses(
                bridge,
                since_seq=since_seq,
                can_ids=expect_ids,
                timeout_ms=expect_timeout_ms,
                max_frames=expect_max_frames,
                isotp_reassemble=isotp_reassemble,
                flow_control_tx_id=flow_control_tx_id,
                flow_control_extended=flow_control_ext,
                expected_generation=gen_pre,
            )
        return out

    def _discover_adapters_payload() -> dict[str, Any]:
        # Fetch only the registry reference on the UI thread; run OS/driver
        # discovery off the Qt GUI thread so scanning never freezes the UI.
        def _get_reg():
            if bridge.is_flashing_active():
                raise McpToolError("Blocked while ECU flashing is active.")
            return bridge.controller().transport_registry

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

    def discover_can_adapters(_args: dict[str, Any]) -> dict[str, Any]:
        return _discover_adapters_payload()

    def control_can_connection(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).strip()
        if action not in {
            "connect",
            "disconnect",
            "discover_adapters",
            "stream_start",
            "stream_stop",
            "autostart_on",
            "autostart_off",
            "set_dynamic_watch",
            "clear_dynamic_watch",
        }:
            raise McpToolError(f"Unsupported CAN connection action: {action!r}")

        if action == "discover_adapters":
            return _discover_adapters_payload()

        if action == "disconnect":
            def _disconnect() -> dict[str, Any]:
                if bridge.is_flashing_active():
                    raise McpToolError("Blocked while ECU flashing is active.")
                revoked = bridge.can_tx_gate().revoke_session_grants()
                ctrl = bridge.controller()
                ctrl.stop_source()
                return {
                    "action": "disconnect",
                    "connected": False,
                    "revoked_tx_grants": [f"0x{cid:X}" for cid in revoked],
                }

            return bridge.invoke(_disconnect)

        if action == "connect":
            raw_provider = str(args.get("provider", "python-can")).strip().lower() or "python-can"
            raw_interface = str(args.get("interface", "")).strip().lower()
            raw_channel = str(args.get("channel", "")).strip()
            listen_only = bool(args.get("listen_only", True))
            raw_bitrate = args.get("bitrate")
            bitrate_val = int(raw_bitrate) if raw_bitrate is not None else None
            if bitrate_val is not None and not (1_200 <= bitrate_val <= 8_000_000):
                raise McpToolError(f"bitrate out of range (1200..8000000): {bitrate_val}")

            def _validate_connect() -> tuple[str, str, str, bool, int, int]:
                if bridge.is_flashing_active():
                    raise McpToolError("Blocked while ECU flashing is active.")
                ctrl = bridge.controller()
                ok_tr, err_tr, norm_prov, norm_iface = ctrl.validate_live_can_transport(
                    raw_provider, raw_interface
                )
                if not ok_tr:
                    raise McpToolError(err_tr)
                prov = ctrl.transport_registry.get(norm_prov)
                hw_listen_only = prov.supports_hardware_listen_only(norm_iface)
                ch = raw_channel
                if not ch:
                    if norm_prov == "python-can":
                        default_ch_map = {
                            "pcan": "PCAN_USBBUS1",
                            "socketcan": "can0",
                            "virtual": "vcan0",
                            "gs_usb": "0",
                            "kvaser": "0",
                            "vector": "0",
                        }
                        ch = default_ch_map.get(norm_iface, "")
                    if not ch:
                        raise McpToolError(
                            f"connect requires a non-empty 'channel' for {norm_prov}/{norm_iface}"
                        )
                can_id_val = args.get("can_id")
                cid = (
                    int(ctrl.model.can_id)
                    if can_id_val is None
                    else parse_can_id(can_id_val, extended=False)
                )
                if not (1 <= cid <= can_telemetry_schema.MAX_BASE_CAN_ID):
                    raise McpToolError(
                        f"can_id must be in 0x001..0x{can_telemetry_schema.MAX_BASE_CAN_ID:03X}, got 0x{cid:X}"
                    )
                cur_br = bitrate_val or int(ctrl.bitrate)
                return norm_prov, norm_iface, ch, hw_listen_only, cid, cur_br

            provider_id, interface, channel, hw_listen_only, can_id, eff_bitrate = (
                bridge.invoke(_validate_connect)
            )
            # Require explicit operator confirmation whenever active bus ACK is
            # enabled OR the chosen adapter lacks hardware listen-only support.
            requires_ack_confirmation = (not listen_only) or (not hw_listen_only)
            if requires_ack_confirmation:
                rationale = _require_rationale(args)
                req = CanTxConfirmationRequest(
                    kind="control_connection",
                    action="connect_ack",
                    rationale=rationale,
                    interface=f"{provider_id}:{interface}:{channel}",
                    bitrate=eff_bitrate,
                    ack_mode=True,
                    allow_session_grant=False,
                )
                approved, detail, _used = _confirm_tx(bridge, req)
                if not approved:
                    return {
                        "action": "connect",
                        "approved": False,
                        "connected": False,
                        "hardware_listen_only": hw_listen_only,
                        "reason": detail,
                    }

            # Always revoke prior session TX grants when opening/switching a CAN transport
            # so approvals granted on e.g. virtual:vcan0 cannot carry over to a live vehicle bus.
            revoked = bridge.can_tx_gate().revoke_session_grants()

            def _connect() -> dict[str, Any]:
                if bridge.is_flashing_active():
                    raise McpToolError("Blocked while ECU flashing is active.")
                ctrl = bridge.controller()
                ok = ctrl.start_pcan(
                    channel,
                    can_id,
                    listen_only=listen_only,
                    provider_id=provider_id,
                    interface=interface,
                    bitrate=bitrate_val,
                )
                if ok:
                    bridge.sync_source_mode(
                        channel=channel,
                        can_id=can_id,
                        ack=not listen_only,
                        demo=False,
                        provider_id=provider_id,
                        interface=interface,
                        bitrate=int(ctrl.bitrate),
                    )
                return {
                    "action": "connect",
                    "approved": True,
                    "ok": ok,
                    "provider": provider_id,
                    "interface": interface,
                    "channel": channel,
                    "bitrate": int(ctrl.bitrate),
                    "can_id": f"0x{can_id:03X}",
                    "listen_only": listen_only,
                    "hardware_listen_only": hw_listen_only,
                    "revoked_tx_grants": [f"0x{cid:X}" for cid in revoked],
                    "source_state": ctrl.source_state,
                    "source_detail": ctrl.source_detail,
                }

            return bridge.invoke(_connect)

        # All remaining actions transmit frames onto the CAN bus and require confirmation.
        rationale = _require_rationale(args)

        def _prepare_control() -> tuple[str, int, bool, tuple[CanTxFrameSpec, ...], int]:
            if bridge.is_flashing_active():
                raise McpToolError("Blocked while ECU flashing is active.")
            ctrl = bridge.controller()
            if not ctrl.control_ready():
                raise McpToolError(ctrl.control_status)
            if ctrl.demo_source:
                interface = "DEMO"
            else:
                prov = getattr(ctrl, "transport_provider", "python-can") or "python-can"
                iface = getattr(ctrl, "transport_interface", "pcan") or "pcan"
                ch = ctrl.pcan_channel or "PCAN"
                interface = f"{prov}:{iface}:{ch}"
            bitrate = int(ctrl.bitrate)
            preview: list[CanTxFrameSpec] = []
            if action in {"stream_start", "stream_stop", "autostart_on", "autostart_off"}:
                cmd_map = {
                    "stream_start": "start",
                    "stream_stop": "stop",
                    "autostart_on": "autostart_on",
                    "autostart_off": "autostart_off",
                }
                cid, payload = can_telemetry_schema.control_frame(
                    ctrl.model.decoder.schema,
                    ctrl.model.can_id,
                    cmd_map[action],
                )
                preview.append(CanTxFrameSpec(can_id=cid, data=bytes(payload)))
            elif action == "clear_dynamic_watch":
                cid, payload = can_telemetry_schema.control_frame(
                    ctrl.model.decoder.schema,
                    ctrl.model.can_id,
                    "watch_clear",
                )
                preview.append(CanTxFrameSpec(can_id=cid, data=bytes(payload)))
            elif action == "set_dynamic_watch":
                slots, divider = _resolve_mcp_watch_args(ctrl, args)
                groups = can_telemetry_schema.pack_watch_slots(slots)
                preview_gen = (int(ctrl.model.watch_active_generation or 0) % 63) + 1
                cid, frames = can_telemetry_schema.watch_commands(
                    ctrl.model.can_id,
                    preview_gen,
                    groups,
                    divider=divider,
                )
                for _cmd, payload in frames:
                    preview.append(CanTxFrameSpec(can_id=cid, data=bytes(payload)))
            return (
                interface,
                bitrate,
                bool(ctrl.control_active),
                tuple(preview),
                int(ctrl.generation),
            )

        interface, bitrate, ack_mode, preview_frames, gen_pre = bridge.invoke(
            _prepare_control
        )
        req = CanTxConfirmationRequest(
            kind="control_connection",
            action=action,
            rationale=rationale,
            interface=interface,
            bitrate=bitrate,
            ack_mode=ack_mode,
            frames=preview_frames,
            tx_ids=tuple(sorted({f.can_id for f in preview_frames})),
            dangerous_sids=detect_dangerous_sids(preview_frames),
            allow_session_grant=False,
            source_generation=gen_pre,
        )
        approved, detail, _used = _confirm_tx(bridge, req)
        if not approved:
            return {
                "action": action,
                "approved": False,
                "ok": False,
                "reason": detail,
            }

        def _execute() -> dict[str, Any]:
            if bridge.is_flashing_active():
                raise McpToolError("Blocked while ECU flashing is active.")
            ctrl = bridge.controller()
            if int(ctrl.generation) != gen_pre or not ctrl.control_ready():
                return {
                    "action": action,
                    "approved": False,
                    "ok": False,
                    "reason": "CAN connection changed while awaiting operator confirmation; command cancelled.",
                }
            if action == "stream_start":
                ok = ctrl.send_stream_command("start")
            elif action == "stream_stop":
                ok = ctrl.send_stream_command("stop")
            elif action == "autostart_on":
                ok = ctrl.send_stream_command("autostart_on")
            elif action == "autostart_off":
                ok = ctrl.send_stream_command("autostart_off")
            elif action == "clear_dynamic_watch":
                ok = ctrl.clear_watch()
            else:
                slots, divider = _resolve_mcp_watch_args(ctrl, args)
                ok = ctrl.send_watch_slots(slots, divider=divider)
            return {
                "action": action,
                "approved": True,
                "ok": bool(ok),
                "control_status": ctrl.control_status,
            }

        return bridge.invoke(_execute)

    registry.register(
        ToolSpec(
            name="send_can_frames",
            description=(
                "Transmit 1..64 validated Classic CAN frames on an active/ACK PCAN connection "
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
            handler=send_can_frames,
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
            handler=discover_can_adapters,
            read_only=True,
        )
    )

    registry.register(
        ToolSpec(
            name="control_can_connection",
            description=(
                "Connect/disconnect PCAN or send v3 telemetry stream/Dynamic Watch control commands. "
                "Passive listen-only connect and disconnect run directly; ACK connect and "
                "all CAN TX commands require explicit operator confirmation."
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
                            "discover_adapters",
                            "stream_start",
                            "stream_stop",
                            "autostart_on",
                            "autostart_off",
                            "set_dynamic_watch",
                            "clear_dynamic_watch",
                        ],
                    },
                    "provider": {"type": "string"},
                    "interface": {"type": "string"},
                    "channel": {"type": "string"},
                    "bitrate": {"type": "integer", "minimum": 1200, "maximum": 8000000},
                    "can_id": {"type": ["integer", "string"]},
                    "listen_only": {"type": "boolean"},
                    "preset": {"type": "string"},
                    "parameters": {"type": "array", "items": {"type": "string"}},
                    "divider": {"type": "integer", "enum": [1, 2, 4, 8]},
                    "rationale": {"type": "string"},
                },
            },
            handler=control_can_connection,
            read_only=False,
        )
    )
