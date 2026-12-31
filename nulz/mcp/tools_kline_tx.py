"""Guarded K-Line request/response and batch transmit MCP tool implementation."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.mcp.bridge import (
    CanTxConfirmationRequest,
    CanTxFrameSpec,
    bus_exclusive_block_reason,
)
from nulz.mcp.bus_arbiter import acquire_bus_access, evaluate_can_tx
from nulz.mcp.bus_sessions import KlineBusSession, get_bus_session_manager
from nulz.mcp.errors import McpToolError
from nulz.protocols.kline import (
    ISO9141_DEFAULT_OBD_TARGET,
    KLINE_NRC_RESPONSE_PENDING,
    KlineAddressMode,
    KlineFrame,
    KlineFraming,
    KlineHeaderMode,
    decode_iso9141_frame,
    decode_iso14230_frame,
    detect_dangerous_kline_sids,
    encode_kline_frame,
    read_kline_frame_from_connection,
)
from nulz.raw_bus import parse_hex_bytes
from nulz.transport.base import TransportError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.mcp.bridge import WorkbenchBridge

MAX_KLINE_TX_BATCH = 32
MAX_KLINE_TIMEOUT_MS = 10_000
MAX_KLINE_RESPONSES = 32
MAX_KLINE_DELAY_MS = 5_000.0
MAX_KLINE_NRC78_COUNT = 10
DEFAULT_KLINE_P2_STAR_MS = 5_000


def parse_byte_address(value: object, name: str) -> int:
    """Parse an 8-bit K-Line node address (integer or hex string in 0x00..0xFF)."""
    if isinstance(value, bool):
        raise McpToolError(f"{name} must be an integer or hex string, not bool.")
    if isinstance(value, int):
        addr = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise McpToolError(f"{name} cannot be empty.")
        try:
            addr = int(text, 16) if text.lower().startswith("0x") else int(text, 0)
        except ValueError as exc:
            raise McpToolError(f"Invalid {name} {value!r}.") from exc
    else:
        raise McpToolError(f"Unsupported {name} type: {type(value).__name__}")
    if not (0 <= addr <= 0xFF):
        raise McpToolError(f"{name} 0x{addr:X} out of 8-bit range (0x00..0xFF).")
    return addr


def parse_kline_framing(value: object, default: KlineFraming) -> KlineFraming:
    if value is None or str(value).strip() == "":
        return default
    raw = str(value).strip().lower()
    if raw in ("iso14230", "kwp2000", "kwp"):
        return "iso14230"
    if raw == "iso9141":
        return "iso9141"
    if raw == "raw":
        return "raw"
    raise McpToolError(f"Unsupported K-Line framing: {value!r} (expected iso14230, iso9141, raw).")


def parse_kline_address_mode(value: object, default: KlineAddressMode) -> KlineAddressMode:
    if value is None or str(value).strip() == "":
        return default
    raw = str(value).strip().lower()
    if raw == "physical":
        return "physical"
    if raw == "functional":
        return "functional"
    raise McpToolError(
        f"Unsupported K-Line address_mode: {value!r} (expected physical or functional)."
    )


def parse_kline_header_mode(value: object, default: KlineHeaderMode) -> KlineHeaderMode:
    if value is None or str(value).strip() == "":
        return default
    raw = str(value).strip().lower()
    if raw == "auto":
        return "auto"
    if raw == "short":
        return "short"
    if raw == "length_byte":
        return "length_byte"
    if raw == "no_address":
        return "no_address"
    raise McpToolError(
        f"Unsupported K-Line header_mode: {value!r} "
        "(expected auto, short, length_byte, or no_address)."
    )


def _parse_hex_field(raw: object, field_name: str) -> bytes:
    if isinstance(raw, list):
        try:
            data = bytes(int(b) for b in raw)
        except (TypeError, ValueError) as exc:
            raise McpToolError(f"{field_name} has invalid byte list.") from exc
    elif isinstance(raw, str):
        try:
            data = parse_hex_bytes(raw)
        except ValueError as exc:
            raise McpToolError(f"Invalid {field_name}: {exc}") from exc
    else:
        raise McpToolError(f"{field_name} must be a hex string or byte list.")
    if not data:
        raise McpToolError(f"{field_name} cannot be empty.")
    if len(data) > 512:
        raise McpToolError(f"{field_name} length {len(data)} exceeds 512-byte limit.")
    return data


def _parse_delay_ms(raw: object, prefix: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise McpToolError(f"{prefix}delay_ms must be numeric.")
    try:
        delay = float(raw)
    except (TypeError, ValueError) as exc:
        raise McpToolError(f"{prefix}delay_ms must be numeric.") from exc
    if delay < 0.0 or delay > MAX_KLINE_DELAY_MS:
        raise McpToolError(f"{prefix}delay_ms must be in 0..{int(MAX_KLINE_DELAY_MS)} ms.")
    return delay


def _parse_int_bounded(raw: object, name: str, lo: int, hi: int, default: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise McpToolError(f"{name} must be an integer in {lo}..{hi}.")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise McpToolError(f"{name} must be an integer in {lo}..{hi}.") from exc
    if not (lo <= val <= hi):
        raise McpToolError(f"{name} must be in {lo}..{hi}, got {val}.")
    return val


@dataclass(frozen=True)
class _ParsedKlineRequest:
    index: int
    wire_bytes: bytes
    logical_payload: bytes
    is_raw_wire: bool
    overrides_session: bool
    framing: KlineFraming
    target_address: int | None
    source_address: int | None
    delay_ms: float
    expect_response: bool
    timeout_ms: int
    max_responses: int
    inter_byte_timeout_ms: int


def _infer_raw_target(raw_bytes: bytes, fallback: int | None) -> int | None:
    for hw_cs in (False, True):
        dec = decode_iso14230_frame(raw_bytes, hardware_checksum=hw_cs)
        if dec.parse_error is None and dec.target is not None:
            return dec.target
    dec9141 = decode_iso9141_frame(raw_bytes, hardware_checksum=False)
    if dec9141.parse_error is None and dec9141.target is not None:
        return dec9141.target
    return fallback


def _encode_kline_wire_and_addrs(  # noqa: PLR0913
    *,
    prefix: str,
    item: Mapping[str, Any],
    session: KlineBusSession,
    has_raw: bool,
    framing: KlineFraming,
    addr_mode: KlineAddressMode,
    header_mode: KlineHeaderMode,
    target_addr: int | None,
    source_addr: int,
    priority: int,
) -> tuple[bytes, bytes, int | None, int | None, bool]:
    if has_raw:
        wire_bytes = _parse_hex_field(item["raw_hex"], f"{prefix}raw_hex")
        return wire_bytes, wire_bytes, _infer_raw_target(wire_bytes, None), None, True
    logical_payload = _parse_hex_field(item["payload_hex"], f"{prefix}payload_hex")
    try:
        wire_bytes = encode_kline_frame(
            logical_payload,
            framing=framing,
            target=target_addr,
            source=source_addr,
            address_mode=addr_mode,
            header_mode=header_mode,
            priority=priority,
            include_checksum=not session.hardware_checksum,
        )
    except ValueError as exc:
        raise McpToolError(f"{prefix}{exc}") from exc
    if framing == "raw":
        eff_target, eff_source = None, None
    elif framing == "iso9141":
        eff_target = ISO9141_DEFAULT_OBD_TARGET if target_addr is None else target_addr
        eff_source = source_addr
    elif header_mode == "no_address":
        eff_target, eff_source = None, None
    else:
        eff_target, eff_source = target_addr, source_addr
    return wire_bytes, logical_payload, eff_target, eff_source, framing == "raw"


def _parse_one_kline_request(
    idx: int,
    item: Mapping[str, Any],
    session: KlineBusSession,
    defaults: Mapping[str, Any],
) -> _ParsedKlineRequest:
    prefix = f"requests[{idx}]." if "requests" in defaults else ""
    has_payload = item.get("payload_hex") is not None
    has_raw = item.get("raw_hex") is not None
    if has_payload and has_raw:
        raise McpToolError(f"{prefix}specify either payload_hex or raw_hex, not both.")
    if not has_payload and not has_raw:
        raise McpToolError(f"{prefix}requires either payload_hex or raw_hex.")

    framing = parse_kline_framing(item.get("framing", defaults.get("framing")), session.framing)
    addr_mode = parse_kline_address_mode(
        item.get("address_mode", defaults.get("address_mode")),
        session.address_mode,
    )
    header_mode = parse_kline_header_mode(
        item.get("header_mode", defaults.get("header_mode")),
        session.header_mode,
    )
    if has_raw and item.get("target_address") is not None:
        raise McpToolError(
            f"{prefix}target_address cannot be combined with raw_hex; "
            "raw_hex specifies wire bytes directly."
        )
    if session.hardware_checksum and (has_raw or framing == "raw"):
        raise McpToolError(
            f"{prefix}cannot send raw_hex or framing='raw' while hardware checksum is enabled "
            "on this session; reopen with no_checksum=true or use payload_hex with "
            "iso14230/iso9141 framing."
        )

    raw_tgt = item.get("target_address", defaults.get("target_address"))
    target_addr = (
        parse_byte_address(raw_tgt, f"{prefix}target_address")
        if raw_tgt is not None and not has_raw
        else session.target_address
    )
    raw_src = item.get("source_address", defaults.get("source_address"))
    source_addr = (
        parse_byte_address(raw_src, f"{prefix}source_address")
        if raw_src is not None
        else session.source_address
    )
    raw_prio = item.get("priority", defaults.get("priority"))
    priority = (
        parse_byte_address(raw_prio, f"{prefix}priority")
        if raw_prio is not None
        else session.priority
    )
    overrides_session = bool(
        framing != session.framing
        or addr_mode != session.address_mode
        or source_addr != session.source_address
        or header_mode != session.header_mode
        or (framing == "iso9141" and priority != session.priority)
    )
    wire_bytes, logical_payload, eff_target, eff_source, is_raw_wire = _encode_kline_wire_and_addrs(
        prefix=prefix,
        item=item,
        session=session,
        has_raw=has_raw,
        framing=framing,
        addr_mode=addr_mode,
        header_mode=header_mode,
        target_addr=target_addr,
        source_addr=source_addr,
        priority=priority,
    )

    delay_ms = _parse_delay_ms(item.get("delay_ms", 0.0), prefix)
    expect_resp = bool(item.get("expect_response", defaults.get("expect_response", True)))
    timeout_ms = _parse_int_bounded(
        item.get("timeout_ms", defaults.get("timeout_ms")),
        f"{prefix}timeout_ms",
        50,
        MAX_KLINE_TIMEOUT_MS,
        1000,
    )
    max_responses = _parse_int_bounded(
        item.get("max_responses", defaults.get("max_responses")),
        f"{prefix}max_responses",
        1,
        MAX_KLINE_RESPONSES,
        1,
    )
    ib_default = max(25, int(session.p1_max_ms or 20) + 15)
    ib_timeout_ms = _parse_int_bounded(
        item.get("inter_byte_timeout_ms", defaults.get("inter_byte_timeout_ms")),
        f"{prefix}inter_byte_timeout_ms",
        5,
        500,
        min(500, ib_default),
    )
    return _ParsedKlineRequest(
        index=idx,
        wire_bytes=wire_bytes,
        logical_payload=logical_payload,
        is_raw_wire=is_raw_wire,
        overrides_session=overrides_session,
        framing=framing,
        target_address=eff_target,
        source_address=eff_source,
        delay_ms=delay_ms,
        expect_response=expect_resp,
        timeout_ms=timeout_ms,
        max_responses=max_responses,
        inter_byte_timeout_ms=ib_timeout_ms,
    )


def _parse_kline_batch(
    args: Mapping[str, Any],
    session: KlineBusSession,
) -> tuple[list[_ParsedKlineRequest], bool]:
    raw_batch = args.get("requests")
    has_single = args.get("payload_hex") is not None or args.get("raw_hex") is not None
    if raw_batch is not None and has_single:
        raise McpToolError("Specify either requests=[...] or single payload_hex/raw_hex, not both.")
    if raw_batch is not None:
        if not isinstance(raw_batch, list) or not raw_batch:
            raise McpToolError(
                f"requests must be a non-empty list of 1..{MAX_KLINE_TX_BATCH} objects."
            )
        if len(raw_batch) > MAX_KLINE_TX_BATCH:
            raise McpToolError(f"At most {MAX_KLINE_TX_BATCH} K-Line requests per call.")
        parsed: list[_ParsedKlineRequest] = []
        for idx, entry in enumerate(raw_batch):
            if not isinstance(entry, dict):
                raise McpToolError(f"requests[{idx}] must be an object.")
            parsed.append(_parse_one_kline_request(idx, entry, session, args))
        return parsed, True
    if not has_single:
        raise McpToolError("Provide payload_hex, raw_hex, or a non-empty requests list.")
    return [_parse_one_kline_request(0, args, session, args)], False


def _resolve_open_kline_session(
    bridge: WorkbenchBridge,
    session_id: str | None,
) -> KlineBusSession:
    mgr = get_bus_session_manager(bridge)
    sess = mgr.get_session(session_id, bus_type="kline")
    if isinstance(sess, KlineBusSession) and not sess.closed:
        return sess
    open_kline = mgr.list_sessions(bus_type="kline")
    if session_id is not None and session_id:
        avail = ", ".join(s.session_id for s in open_kline) or "(none)"
        raise McpToolError(f"Unknown or closed K-Line session {session_id!r}. Open: {avail}")
    if len(open_kline) > 1:
        avail = ", ".join(s.session_id for s in open_kline)
        raise McpToolError(
            f"Multiple K-Line sessions are open ({avail}); pass session_id explicitly."
        )
    raise McpToolError(
        "No open K-Line bus session. Open one first via "
        "control_bus_connection(bus_type='kline', action='open', ...)."
    )


def _is_tx_echo(frame: KlineFrame, req: _ParsedKlineRequest) -> bool:
    if frame.raw == req.wire_bytes:
        return True
    return bool(
        not req.is_raw_wire
        and frame.target is not None
        and frame.source is not None
        and req.target_address is not None
        and req.source_address is not None
        and frame.target == req.target_address
        and frame.source == req.source_address
        and frame.payload == req.logical_payload
    )


def _read_kline_responses(
    session: KlineBusSession,
    req: _ParsedKlineRequest,
    *,
    handle_nrc78: bool,
    skip_echo: bool,
    p2_star_ms: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    responses: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    nrc78_seen = 0
    deadline = time.monotonic() + (req.timeout_ms / 1000.0)
    ib_s = req.inter_byte_timeout_ms / 1000.0
    req_sid = req.logical_payload[0] if (not req.is_raw_wire and req.logical_payload) else None

    while len(responses) < req.max_responses:
        if session.closed:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        # For subsequent responses in a multi-response exchange, bound wait once one arrived.
        wait_s = remaining if not responses else min(remaining, max(0.1, ib_s * 3.0))
        with session.io_scope():
            frame = read_kline_frame_from_connection(
                session.conn,
                framing=req.framing,
                timeout_s=wait_s,
                inter_byte_timeout_s=ib_s,
                hardware_checksum=session.hardware_checksum,
                rx_strips_checksum=session.rx_strips_checksum,
            )
        if frame is None:
            break
        if skip_echo and _is_tx_echo(frame, req):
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
        )
        entry = frame.to_dict()
        entry["seq"] = rec.seq
        entry["ts"] = round(rec.timestamp, 6)
        is_pending = (
            handle_nrc78
            and frame.is_negative_response
            and frame.nrc_code == KLINE_NRC_RESPONSE_PENDING
            and (req_sid is None or frame.nrc_service == req_sid)
        )
        if is_pending and nrc78_seen < MAX_KLINE_NRC78_COUNT:
            nrc78_seen += 1
            pending.append(entry)
            deadline = time.monotonic() + (p2_star_ms / 1000.0)
            continue
        responses.append(entry)
        if req.max_responses == 1:
            break
    return responses, pending, len(responses) == 0


def _confirm_frame_spec(req: _ParsedKlineRequest) -> CanTxFrameSpec:
    if req.is_raw_wire:
        tgt_label = f"RAW (0x{req.target_address:02X})" if req.target_address is not None else "RAW"
        cid = req.target_address or 0
        meta_label = (
            "RAW (unverified)"
            if req.framing == "raw"
            else f"{req.framing.upper()} RAW (unverified)"
        )
    elif req.target_address is None:
        tgt_label = "NO-ADDR"
        cid = 0
        meta_label = req.framing.upper()
    else:
        tgt_label = (
            f"0x{req.source_address:02X}->0x{req.target_address:02X}"
            if req.source_address is not None
            else f"0x{req.target_address:02X}"
        )
        cid = req.target_address
        meta_label = req.framing.upper()
    return CanTxFrameSpec(
        can_id=cid,
        data=req.logical_payload,
        delay_ms=req.delay_ms,
        target_label=tgt_label,
        meta_label=meta_label,
    )


def _build_confirm_request(
    session: KlineBusSession,
    requests: list[_ParsedKlineRequest],
    rationale: str,
) -> CanTxConfirmationRequest:
    danger_items = [(r.target_address or 0, r.logical_payload, r.is_raw_wire) for r in requests]
    dangerous = detect_dangerous_kline_sids(danger_items)
    confirm_frames = tuple(_confirm_frame_spec(req) for req in requests)
    has_raw_wire = any(req.is_raw_wire for req in requests)
    has_session_override = any(req.overrides_session for req in requests)
    targets = {req.target_address for req in requests if req.target_address is not None}
    all_addressed = all(req.target_address is not None for req in requests)
    grant_eligible = bool(
        all_addressed and targets and not has_raw_wire and not has_session_override
    )
    tx_ids = tuple(sorted(targets)) if grant_eligible else ()

    framings = {req.framing for req in requests}
    framing_override = next(iter(framings)) if len(framings) == 1 else "mixed"
    sources = {req.source_address for req in requests if req.source_address is not None}
    target_ov: int | None = None
    target_lbl_ov: str | None = None
    if has_raw_wire and not targets:
        target_lbl_ov = "RAW"
    elif len(targets) == 1:
        target_ov = next(iter(targets))
        if has_raw_wire:
            target_lbl_ov = f"RAW (0x{target_ov:02X})"
    elif len(targets) > 1:
        target_lbl_ov = "mixed"
    source_ov: int | None = next(iter(sources)) if len(sources) == 1 else None
    source_lbl_ov: str | None = "mixed" if len(sources) > 1 else None

    return CanTxConfirmationRequest(
        kind="send_frames",
        action="send_kline_request",
        rationale=rationale,
        interface=session.display_interface(),
        bitrate=session.baudrate,
        ack_mode=True,
        frames=confirm_frames,
        tx_ids=tx_ids,
        dangerous_sids=dangerous,
        allow_session_grant=bool(grant_eligible and not dangerous),
        source_generation=session.generation,
        bus_type="kline",
        protocol=session.protocol,
        bus_details=session.bus_details_for_confirm(
            target_override=target_ov,
            source_override=source_ov,
            framing_override=framing_override,
            target_label_override=target_lbl_ov,
            source_label_override=source_lbl_ov,
        ),
    )


def _preflight_kline_tx(
    bridge: WorkbenchBridge,
    session_id: str | None,
) -> KlineBusSession:
    block_reason = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
    if block_reason is not None:
        raise McpToolError(block_reason)
    session = _resolve_open_kline_session(bridge, session_id)
    if session.listen_only:
        raise McpToolError(
            f"K-Line session {session.session_id!r} is in passive listen-only mode. "
            "Reopen or reconfigure with listen_only=false first."
        )
    if not getattr(session.conn, "is_open", False):
        raise McpToolError(f"K-Line session {session.session_id!r} transport is not open.")
    return session


def _verify_kline_session_unchanged(
    bridge: WorkbenchBridge,
    session_id: str,
    expected_generation: int,
) -> tuple[KlineBusSession | None, str | None]:
    block_reason = bridge.invoke(lambda: bus_exclusive_block_reason(bridge))
    if block_reason is not None:
        raise McpToolError(block_reason)
    mgr = get_bus_session_manager(bridge)
    current = mgr.get_session(session_id, bus_type="kline")
    if (
        not isinstance(current, KlineBusSession)
        or current.closed
        or current.listen_only
        or not getattr(current.conn, "is_open", False)
        or current.generation != expected_generation
    ):
        return None, (
            "K-Line session changed or closed while awaiting operator confirmation; "
            "transmit cancelled."
        )
    return current, None


def _execute_kline_requests(  # noqa: PLR0913
    session: KlineBusSession,
    requests: list[_ParsedKlineRequest],
    *,
    flush_rx: bool,
    handle_nrc78: bool,
    skip_echo: bool,
    stop_on_error: bool,
    p2_star_ms: int,
) -> tuple[list[dict[str, Any]], int]:
    results: list[dict[str, Any]] = []
    sent_count = 0
    for req in requests:
        if req.delay_ms > 0.0:
            time.sleep(req.delay_ms / 1000.0)
        entry: dict[str, Any] = {
            "index": req.index,
            "framing": req.framing,
            "target_address": (
                f"0x{req.target_address:02X}" if req.target_address is not None else None
            ),
            "source_address": (
                f"0x{req.source_address:02X}" if req.source_address is not None else None
            ),
            "tx_wire_hex": req.wire_bytes.hex(" ").upper(),
            "tx_payload_hex": req.logical_payload.hex(" ").upper(),
            "sent_bytes": 0,
            "responses": [],
            "pending_responses": [],
            "timed_out": False,
            "error": None,
        }
        try:
            with session.io_scope():
                if flush_rx:
                    session.conn.flush()
                written = session.conn.write_bytes(req.wire_bytes, strip_echo=session.strip_echo)
            entry["sent_bytes"] = int(written)
            sent_count += 1
            tx_rec = session.ring.record(
                bus_type=session.bus_type,
                session_id=session.session_id,
                direction="tx",
                raw_data=req.wire_bytes,
                payload=req.logical_payload,
                protocol=session.protocol,
                framing=req.framing,
                target_address=req.target_address,
                source_address=req.source_address,
                checksum_ok=True if not req.is_raw_wire else None,
                checksum_mode=(
                    "none"
                    if req.is_raw_wire
                    else ("hardware" if session.hardware_checksum else "software")
                ),
            )
            entry["tx_seq"] = tx_rec.seq
            if req.expect_response:
                resps, pending, timed_out = _read_kline_responses(
                    session,
                    req,
                    handle_nrc78=handle_nrc78,
                    skip_echo=skip_echo,
                    p2_star_ms=p2_star_ms,
                )
                entry["responses"] = resps
                entry["pending_responses"] = pending
                entry["timed_out"] = timed_out
        except (TransportError, TimeoutError, OSError) as exc:
            entry["error"] = str(exc)
            results.append(entry)
            if stop_on_error:
                break
            continue
        results.append(entry)
        if stop_on_error and req.expect_response and entry["timed_out"]:
            break
    return results, sent_count


def handle_send_kline_request(bridge: WorkbenchBridge, args: dict[str, Any]) -> dict[str, Any]:
    """Handle guarded single or batched K-Line request/response transactions."""
    rationale = str(args.get("rationale", "")).strip()
    if not rationale:
        raise McpToolError("rationale is required for K-Line transmit actions.")

    raw_sid = str(args.get("session_id") or "").strip() or None
    session = _preflight_kline_tx(bridge, raw_sid)
    gen_pre = session.generation
    requests, is_batch = _parse_kline_batch(args, session)

    flush_rx = bool(args.get("flush_rx", True))
    handle_nrc78 = bool(args.get("handle_nrc78", True))
    skip_echo = bool(args.get("skip_echo", True))
    stop_on_error = bool(args.get("stop_on_error", True))
    p2_star_ms = _parse_int_bounded(
        args.get("p2_star_ms"), "p2_star_ms", 500, 15_000, DEFAULT_KLINE_P2_STAR_MS
    )

    confirm_req = _build_confirm_request(session, requests, rationale)
    approved, decision_detail, used_grant = evaluate_can_tx(bridge, confirm_req)
    if not approved:
        return {
            "transmitted": False,
            "approved": False,
            "bus_type": "kline",
            "session_id": session.session_id,
            "reason": decision_detail,
            "dangerous_sids": confirm_req.to_dict()["dangerous_sids"],
        }

    with acquire_bus_access(bridge, f"send_kline_request:{session.session_id}"):
        live_session, err_reason = _verify_kline_session_unchanged(
            bridge, session.session_id, gen_pre
        )
        if live_session is None:
            return {
                "transmitted": False,
                "approved": False,
                "bus_type": "kline",
                "session_id": session.session_id,
                "reason": err_reason or "K-Line session is no longer available.",
                "dangerous_sids": confirm_req.to_dict()["dangerous_sids"],
            }
        results, sent_count = _execute_kline_requests(
            live_session,
            requests,
            flush_rx=flush_rx,
            handle_nrc78=handle_nrc78,
            skip_echo=skip_echo,
            stop_on_error=stop_on_error,
            p2_star_ms=p2_star_ms,
        )

    out: dict[str, Any] = {
        "transmitted": sent_count > 0,
        "approved": True,
        "approval_detail": decision_detail,
        "used_session_grant": used_grant,
        "bus_type": "kline",
        "session_id": live_session.session_id,
        "protocol": live_session.protocol,
        "baudrate": live_session.baudrate,
        "interface": live_session.display_interface(),
        "sent_count": sent_count,
        "total_requests": len(requests),
        "dangerous_sids": confirm_req.to_dict()["dangerous_sids"],
        "results": results,
    }
    if not is_batch and results:
        first = results[0]
        resps = first["responses"]
        out["response"] = resps[0] if resps else None
        out["responses"] = resps
        out["timed_out"] = bool(first["timed_out"])
        out["error"] = first["error"]
    return out


__all__ = [
    "MAX_KLINE_DELAY_MS",
    "MAX_KLINE_RESPONSES",
    "MAX_KLINE_TIMEOUT_MS",
    "MAX_KLINE_TX_BATCH",
    "handle_send_kline_request",
    "parse_byte_address",
    "parse_kline_address_mode",
    "parse_kline_framing",
    "parse_kline_header_mode",
]
