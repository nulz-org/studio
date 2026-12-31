"""CAN frame parsing, chunked submission, ISO-TP response collection, and TX handler."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.controller_types import CONTROL_QUEUE_SIZE
from nulz.mcp.bridge import (
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    bus_exclusive_block_reason,
    detect_dangerous_sids,
)
from nulz.mcp.bus_arbiter import acquire_bus_access, evaluate_can_tx
from nulz.mcp.errors import McpToolError
from nulz.raw_bus import RawCanFrame, parse_hex_bytes
from nulz.transport.isotp import (
    IsoTpReceiver,
    encode_flow_control,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nulz.mcp.bridge import WorkbenchBridge

MAX_TX_BATCH = 64
MAX_EXPECT_TIMEOUT_MS = 10_000
MAX_EXPECT_FRAMES = 256
ISOTP_FLOW_CONTROL = encode_flow_control()


def parse_can_id(value: object, *, extended: bool = False) -> int:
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
        raise McpToolError(f"can_id 0x{cid:X} out of range for {kind} CAN frame (0..0x{upper:X}).")
    return cid


def _parse_frame_payload(idx: int, raw_data: object, *, is_rtr: bool) -> bytes:
    if is_rtr and not raw_data:
        return b""
    if isinstance(raw_data, list):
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
    return data


def _parse_frame_delay_ms(idx: int, raw_delay: object) -> float:
    if isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float, str)):
        raise McpToolError(f"frames[{idx}] delay_ms must be numeric.")
    try:
        delay_ms = float(raw_delay)
    except (TypeError, ValueError) as error:
        raise McpToolError(f"frames[{idx}] delay_ms must be numeric.") from error
    if delay_ms < 0.0 or delay_ms > 5000.0:
        raise McpToolError(f"frames[{idx}] delay_ms must be in 0..5000 ms.")
    return delay_ms


def _parse_frame_specs(raw_frames: object) -> tuple[CanTxFrameSpec, ...]:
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
        data = _parse_frame_payload(idx, raw_data, is_rtr=is_rtr)
        delay_ms = _parse_frame_delay_ms(idx, item.get("delay_ms", 0.0))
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
    return evaluate_can_tx(bridge, request)


class _BusChangedError(Exception):
    """Internal signal when the active CAN connection changes before/during TX."""


def _submit_one_chunk(
    bridge: WorkbenchBridge,
    tuples: list[tuple[int, bytes, bool, bool, float]],
    *,
    capture_seq: bool,
    expected_generation: int | None,
) -> tuple[str, str, int | None, int | None]:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        return (
            "flashing" if bridge.is_flashing_active() else "service_action",
            block_reason,
            None,
            None,
        )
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
    ok, detail, req_id = ctrl.submit_raw_can_frames(tuples)
    return ("ok" if ok else "err", detail, req_id, seq_now)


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
    for idx in range(0, len(frames), chunk_size):
        chunk = frames[idx : idx + chunk_size]
        tuples = [
            (f.can_id, f.data, f.is_extended_id, f.is_remote_frame, f.delay_ms / 1000.0)
            for f in chunk
        ]
        deadline = time.monotonic() + 5.0
        while True:
            status, detail, req_id, seq_now = bridge.invoke(
                lambda t=tuples, cap=not captured_seq: _submit_one_chunk(
                    bridge,
                    t,
                    capture_seq=cap,
                    expected_generation=expected_generation,
                )
            )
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


def _send_isotp_flow_control(
    bridge: WorkbenchBridge,
    *,
    tx_id: int,
    payload: bytes,
    extended: bool,
    expected_generation: int | None,
) -> tuple[bool, str, int | None]:
    def _send_fc() -> tuple[bool, str, int | None]:
        if bus_exclusive_block_reason(bridge) is not None:
            return False, "bus_changed", None
        ctrl = bridge.controller()
        if expected_generation is not None and int(ctrl.generation) != expected_generation:
            return False, "bus_changed", None
        return ctrl.submit_raw_can_frames([(tx_id, payload, extended, False, 0.0)])

    return bridge.invoke(_send_fc)


@dataclass
class _RxCollectState:
    collected: list[RawCanFrame]
    isotp: _IsoTpCollector | None
    flow_control_tx_id: int | None
    flow_control_extended: bool
    expected_generation: int | None
    fc_sent: bool = False
    bus_changed: bool = False


def _process_rx_batch(
    bridge: WorkbenchBridge,
    state: _RxCollectState,
    rows: list[RawCanFrame],
) -> None:
    for frame in rows:
        state.collected.append(frame)
        if state.isotp is None:
            continue
        need_fc = state.isotp.feed(frame)
        if need_fc and state.flow_control_tx_id is not None:
            fc_bytes = state.isotp.last_flow_control_frame or ISOTP_FLOW_CONTROL
            ok, detail, _req_id = _send_isotp_flow_control(
                bridge,
                tx_id=state.flow_control_tx_id,
                payload=fc_bytes,
                extended=state.flow_control_extended,
                expected_generation=state.expected_generation,
            )
            if detail == "bus_changed":
                state.bus_changed = True
                return
            if ok:
                state.fc_sent = True
        if state.isotp.complete or state.isotp.error is not None:
            return


def _collect_responses(  # noqa: PLR0913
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
    state = _RxCollectState(
        collected=[],
        isotp=(
            _IsoTpCollector(n_cr_timeout=max(1.0, timeout_ms / 1000.0))
            if isotp_reassemble
            else None
        ),
        flow_control_tx_id=flow_control_tx_id,
        flow_control_extended=flow_control_extended,
        expected_generation=expected_generation,
    )

    while len(state.collected) < max_frames:
        remaining_s = deadline - time.monotonic()
        if remaining_s <= 0.0:
            break
        rows, new_cursor = monitor.wait_for_frames(
            since_seq=cursor,
            can_ids=tuple(can_ids) if can_ids else None,
            direction="rx",
            limit=max_frames - len(state.collected),
            timeout_s=min(0.05, remaining_s),
        )
        cursor = max(cursor, new_cursor)
        if expected_generation is not None and rows:
            still_same = bridge.invoke(
                lambda: int(bridge.controller().generation) == expected_generation
            )
            if not still_same:
                state.bus_changed = True
                break
        _process_rx_batch(bridge, state, rows)
        if state.bus_changed or (
            state.isotp is not None and (state.isotp.complete or state.isotp.error is not None)
        ):
            break

    isotp = state.isotp
    result: dict[str, Any] = {
        "frames": [frame.to_dict() for frame in state.collected],
        "count": len(state.collected),
        "timed_out": len(state.collected) == 0
        or (isotp is not None and not isotp.complete and isotp.error is None),
        "latest_seq": cursor,
    }
    if isotp is not None:
        result["isotp"] = {
            "complete": isotp.complete,
            "source_id": f"0x{isotp.source_id:X}" if isotp.source_id is not None else None,
            "expected_length": isotp.expected_len,
            "payload_hex": isotp.payload.hex(" ").upper(),
            "flow_control_sent": state.fc_sent,
            "error": isotp.error,
        }
    return result


@dataclass(frozen=True)
class _ExpectOptions:
    can_ids: set[int]
    timeout_ms: int
    max_frames: int
    isotp_reassemble: bool
    flow_control_tx_id: int | None
    flow_control_ext: bool


def _parse_expect_options(
    expect: object, frames: tuple[CanTxFrameSpec, ...]
) -> _ExpectOptions | None:
    if expect is None:
        return None
    if not isinstance(expect, dict):
        raise McpToolError("expect_response must be an object.")
    expect_ids: set[int] = set()
    raw_ids = expect.get("can_ids", [])
    if isinstance(raw_ids, list):
        for raw_id in raw_ids:
            expect_ids.add(parse_can_id(raw_id, extended=True))
    timeout_ms = max(10, min(MAX_EXPECT_TIMEOUT_MS, int(expect.get("timeout_ms", 500))))
    max_frames = max(1, min(MAX_EXPECT_FRAMES, int(expect.get("max_frames", 32))))
    isotp_reassemble = bool(expect.get("isotp_reassemble", False))
    flow_control_tx_id: int | None = None
    flow_control_ext = False
    if expect.get("flow_control_tx_id") is not None:
        flow_control_ext = bool(expect.get("flow_control_extended", False))
        flow_control_tx_id = parse_can_id(expect["flow_control_tx_id"], extended=flow_control_ext)
    elif len({f.can_id for f in frames}) == 1:
        flow_control_tx_id = frames[0].can_id
        flow_control_ext = frames[0].is_extended_id
    return _ExpectOptions(
        can_ids=expect_ids,
        timeout_ms=timeout_ms,
        max_frames=max_frames,
        isotp_reassemble=isotp_reassemble,
        flow_control_tx_id=flow_control_tx_id,
        flow_control_ext=flow_control_ext,
    )


def _preflight_can_tx(bridge: WorkbenchBridge) -> tuple[str, int, bool, int, int]:
    block_reason = bus_exclusive_block_reason(bridge)
    if block_reason is not None:
        raise McpToolError(block_reason)
    ctrl = bridge.controller()
    if ctrl.player is not None:
        raise McpToolError("CAN transmit is unavailable while replay is active.")
    if ctrl.demo_source:
        raise McpToolError(
            "Raw CAN transmit requires an active/ACK PCAN connection (not demo mode)."
        )
    if ctrl.control_requests is None or ctrl.worker is None or not ctrl.worker.is_alive():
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


def _handle_send_can_frames(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    frames = _parse_frame_specs(args.get("frames"))
    rationale = _require_rationale(args)
    expect_opts = _parse_expect_options(args.get("expect_response"), frames)

    interface, bitrate, ack_mode, _seq_pre, gen_pre = bridge.invoke(
        lambda: _preflight_can_tx(bridge)
    )
    dangerous = detect_dangerous_sids(frames)
    tx_ids_set = {f.can_id for f in frames}
    confirm_frames: list[CanTxFrameSpec] = list(frames)
    if (
        expect_opts is not None
        and expect_opts.isotp_reassemble
        and expect_opts.flow_control_tx_id is not None
    ):
        if expect_opts.flow_control_tx_id not in tx_ids_set:
            confirm_frames.append(
                CanTxFrameSpec(
                    can_id=expect_opts.flow_control_tx_id,
                    data=ISOTP_FLOW_CONTROL,
                    is_extended_id=expect_opts.flow_control_ext,
                )
            )
        tx_ids_set.add(expect_opts.flow_control_tx_id)

    confirm_req = CanTxConfirmationRequest(
        kind="send_frames",
        action="send_can_frames",
        rationale=rationale,
        interface=interface,
        bitrate=bitrate,
        ack_mode=ack_mode,
        frames=tuple(confirm_frames),
        tx_ids=tuple(sorted(tx_ids_set)),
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

    with acquire_bus_access(bridge, "send_can_frames"):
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
        if expect_opts is not None:
            out["response"] = _collect_responses(
                bridge,
                since_seq=since_seq,
                can_ids=expect_opts.can_ids,
                timeout_ms=expect_opts.timeout_ms,
                max_frames=expect_opts.max_frames,
                isotp_reassemble=expect_opts.isotp_reassemble,
                flow_control_tx_id=expect_opts.flow_control_tx_id,
                flow_control_extended=expect_opts.flow_control_ext,
                expected_generation=gen_pre,
            )
        return out
