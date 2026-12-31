"""Toolkit-free ISO 14230 (KWP2000), ISO 9141-2, and raw K-Line framing utilities."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.transport.base import TransportConnection

KlineFraming = Literal["iso14230", "iso9141", "raw"]
KlineAddressMode = Literal["physical", "functional"]
KlineHeaderMode = Literal["auto", "short", "length_byte", "no_address"]
KlineChecksumMode = Literal["software", "hardware", "none"]

ISO14230_START_COMM_SID = 0x81
ISO14230_START_COMM_RESP = 0xC1
ISO14230_DEFAULT_TESTER_ADDR = 0xF1
ISO9141_DEFAULT_PRIORITY = 0x68
ISO9141_DEFAULT_OBD_TARGET = 0x6A
ISO9141_DEFAULT_INIT_ADDR = 0x33
KLINE_MAX_ISO14230_SHORT_LEN = 63
KLINE_MAX_ISO14230_PAYLOAD_LEN = 255
KLINE_NRC_SID = 0x7F
KLINE_NRC_RESPONSE_PENDING = 0x78

KLINE_NRC_NAMES: dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x23: "routineNotComplete",
    0x24: "requestSequenceError",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x40: "downloadNotAccepted",
    0x50: "uploadNotAccepted",
    0x71: "transferSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "responsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
    0x80: "serviceNotSupportedInActiveDiagnosticMode",
}

# Sensitive diagnostic/programming services on K-Line (ISO 14230-3 KWP2000, UDS, SAE J1979).
# Whenever any of these services appears in a K-Line TX batch, session-level target grants
# are disabled and an explicit warning is shown to the operator.
DANGEROUS_KLINE_SIDS: dict[int, str] = {
    0x04: "ClearOBDDTCs",
    0x11: "ECUReset",
    0x14: "ClearDiagnosticInformation",
    0x27: "SecurityAccess",
    0x2E: "WriteDataByIdentifier",
    0x2F: "InputOutputControlByIdentifier",
    0x30: "InputOutputControlByLocalIdentifier",
    0x31: "RoutineControl",
    0x34: "RequestDownload",
    0x36: "TransferData",
    0x37: "RequestTransferExit",
    0x3B: "WriteDataByLocalIdentifier",
    0x3D: "WriteMemoryByAddress",
    0xA0: "OEM/Programming",
}

_PROGRAMMING_SESSION_SUBFUNCTIONS = frozenset({0x02, 0x85})


def kline_checksum(data: bytes) -> int:
    """Compute the standard ISO 9141 / ISO 14230 8-bit additive checksum."""
    return sum(data) & 0xFF


def _validate_byte(value: int, name: str) -> int:
    iv = int(value)
    if not (0 <= iv <= 0xFF):
        raise ValueError(f"{name} must be in 0x00..0xFF, got 0x{iv:X}")
    return iv


@dataclass(frozen=True)
class KlineKeywordInfo:
    """Decoded ISO 14230-2 / ISO 9141-2 keyword pair ``[KB1, KB2]``."""

    kb1: int
    kb2: int
    protocol_hint: str
    supports_length_in_format: bool | None = None
    supports_additional_length: bool | None = None
    supports_one_byte_header: bool | None = None
    supports_target_source_header: bool | None = None
    normal_timing: bool | None = None
    extended_timing: bool | None = None

    @property
    def keywords(self) -> bytes:
        return bytes((self.kb1, self.kb2))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kb1": self.kb1,
            "kb2": self.kb2,
            "kb1_hex": f"0x{self.kb1:02X}",
            "kb2_hex": f"0x{self.kb2:02X}",
            "keywords_hex": f"{self.kb1:02X} {self.kb2:02X}",
            "protocol_hint": self.protocol_hint,
        }
        if self.protocol_hint == "iso14230":
            out["iso14230"] = {
                "length_in_format_byte": self.supports_length_in_format,
                "additional_length_byte": self.supports_additional_length,
                "one_byte_header": self.supports_one_byte_header,
                "target_source_header": self.supports_target_source_header,
                "normal_timing": self.normal_timing,
                "extended_timing": self.extended_timing,
            }
        return out


def decode_kline_keywords(keywords: bytes) -> KlineKeywordInfo | None:
    """Decode ISO 14230-2 / ISO 9141-2 keyword bytes ``[KB1, KB2]``."""
    if len(keywords) < 2:
        return None
    kb1, kb2 = int(keywords[0]), int(keywords[1])
    if kb2 == 0x8F:
        return KlineKeywordInfo(
            kb1=kb1,
            kb2=kb2,
            protocol_hint="iso14230",
            supports_length_in_format=bool(kb1 & 0x01),
            supports_additional_length=bool(kb1 & 0x02),
            supports_one_byte_header=bool(kb1 & 0x04),
            supports_target_source_header=bool(kb1 & 0x08),
            normal_timing=bool(kb1 & 0x10),
            extended_timing=bool(kb1 & 0x20),
        )
    if (kb1, kb2) in {(0x08, 0x08), (0x94, 0x94)}:
        return KlineKeywordInfo(kb1=kb1, kb2=kb2, protocol_hint="iso9141")
    return KlineKeywordInfo(kb1=kb1, kb2=kb2, protocol_hint="unknown")


@dataclass(frozen=True)
class KlineFrame:
    """Decoded K-Line message (ISO 14230, ISO 9141, or raw byte payload)."""

    raw: bytes
    payload: bytes
    framing: KlineFraming
    fmt: int | None = None
    target: int | None = None
    source: int | None = None
    length_byte: int | None = None
    checksum: int | None = None
    checksum_ok: bool | None = None
    checksum_mode: KlineChecksumMode = "none"
    parse_error: str | None = None

    @property
    def is_negative_response(self) -> bool:
        return len(self.payload) >= 3 and self.payload[0] == KLINE_NRC_SID

    @property
    def nrc_service(self) -> int | None:
        return int(self.payload[1]) if self.is_negative_response else None

    @property
    def nrc_code(self) -> int | None:
        return int(self.payload[2]) if self.is_negative_response else None

    @property
    def nrc_name(self) -> str | None:
        code = self.nrc_code
        if code is None:
            return None
        return KLINE_NRC_NAMES.get(code, f"NRC_0x{code:02X}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "framing": self.framing,
            "raw_hex": self.raw.hex(" ").upper(),
            "raw_len": len(self.raw),
            "payload_hex": self.payload.hex(" ").upper(),
            "payload_len": len(self.payload),
            "fmt": f"0x{self.fmt:02X}" if self.fmt is not None else None,
            "target_address": f"0x{self.target:02X}" if self.target is not None else None,
            "source_address": f"0x{self.source:02X}" if self.source is not None else None,
            "length_byte": self.length_byte,
            "checksum": f"0x{self.checksum:02X}" if self.checksum is not None else None,
            "checksum_ok": self.checksum_ok,
            "checksum_mode": self.checksum_mode,
            "is_negative_response": self.is_negative_response,
            "nrc": f"0x{self.nrc_code:02X}" if self.nrc_code is not None else None,
            "nrc_service": f"0x{self.nrc_service:02X}" if self.nrc_service is not None else None,
            "nrc_name": self.nrc_name,
        }
        if self.parse_error is not None:
            out["parse_error"] = self.parse_error
        return out


def encode_iso14230_frame(  # noqa: PLR0913
    payload: bytes,
    *,
    target: int | None = None,
    source: int | None = None,
    address_mode: KlineAddressMode = "physical",
    header_mode: KlineHeaderMode = "auto",
    include_checksum: bool = True,
) -> bytes:
    """Encode an ISO 14230-2 (KWP2000) K-Line frame."""
    data = bytes(payload)
    if not data or len(data) > KLINE_MAX_ISO14230_PAYLOAD_LEN:
        raise ValueError(
            f"ISO 14230 payload length must be 1..{KLINE_MAX_ISO14230_PAYLOAD_LEN}, got {len(data)}"
        )
    if header_mode == "no_address":
        header = bytearray()
        if len(data) <= KLINE_MAX_ISO14230_SHORT_LEN:
            header.append(len(data))
        else:
            header.extend((0x00, len(data)))
    else:
        if target is None or source is None:
            raise ValueError(
                "ISO 14230 addressed framing requires both target_address and source_address."
            )
        tgt = _validate_byte(target, "target_address")
        src = _validate_byte(source, "source_address")
        addr_bits = 0xC0 if address_mode == "functional" else 0x80
        if header_mode == "short":
            if len(data) > KLINE_MAX_ISO14230_SHORT_LEN:
                raise ValueError(
                    f"ISO 14230 short header supports at most "
                    f"{KLINE_MAX_ISO14230_SHORT_LEN} bytes, got {len(data)}"
                )
            header = bytearray((addr_bits | len(data), tgt, src))
        elif header_mode == "length_byte":
            header = bytearray((addr_bits, tgt, src, len(data)))
        elif len(data) <= KLINE_MAX_ISO14230_SHORT_LEN:
            header = bytearray((addr_bits | len(data), tgt, src))
        else:
            header = bytearray((addr_bits, tgt, src, len(data)))
    body = bytes(header) + data
    if include_checksum:
        return body + bytes((kline_checksum(body),))
    return body


def encode_iso9141_frame(
    payload: bytes,
    *,
    target: int = ISO9141_DEFAULT_OBD_TARGET,
    source: int = ISO14230_DEFAULT_TESTER_ADDR,
    priority: int = ISO9141_DEFAULT_PRIORITY,
    include_checksum: bool = True,
) -> bytes:
    """Encode an ISO 9141-2 3-byte-header K-Line frame ``[priority, target, source, data, cs]``."""
    data = bytes(payload)
    if not data or len(data) > KLINE_MAX_ISO14230_PAYLOAD_LEN:
        raise ValueError(
            f"ISO 9141 payload length must be 1..{KLINE_MAX_ISO14230_PAYLOAD_LEN}, got {len(data)}"
        )
    prio = _validate_byte(priority, "priority")
    tgt = _validate_byte(target, "target_address")
    src = _validate_byte(source, "source_address")
    body = bytes((prio, tgt, src)) + data
    if include_checksum:
        return body + bytes((kline_checksum(body),))
    return body


def encode_kline_frame(  # noqa: PLR0913
    payload: bytes,
    *,
    framing: KlineFraming,
    target: int | None = None,
    source: int | None = None,
    address_mode: KlineAddressMode = "physical",
    header_mode: KlineHeaderMode = "auto",
    priority: int = ISO9141_DEFAULT_PRIORITY,
    include_checksum: bool = True,
) -> bytes:
    """Encode a K-Line payload according to the selected framing mode."""
    if framing == "raw":
        data = bytes(payload)
        if not data:
            raise ValueError("K-Line raw payload cannot be empty.")
        return data
    if framing == "iso14230":
        return encode_iso14230_frame(
            payload,
            target=target,
            source=source,
            address_mode=address_mode,
            header_mode=header_mode,
            include_checksum=include_checksum,
        )
    return encode_iso9141_frame(
        payload,
        target=ISO9141_DEFAULT_OBD_TARGET if target is None else target,
        source=ISO14230_DEFAULT_TESTER_ADDR if source is None else source,
        priority=priority,
        include_checksum=include_checksum,
    )


def _decode_iso14230_body(  # noqa: PLR0913
    buf: bytes,
    *,
    fmt: int,
    tgt: int | None,
    src: int | None,
    length_byte: int | None,
    idx: int,
    data_len: int,
    hardware_checksum: bool,
) -> KlineFrame:
    expected_no_cs = idx + data_len
    expected_with_cs = expected_no_cs + 1
    if len(buf) == expected_with_cs:
        payload = buf[idx:expected_no_cs]
        cs = buf[-1]
        cs_ok = kline_checksum(buf[:-1]) == cs
        return KlineFrame(
            raw=buf,
            payload=payload,
            framing="iso14230",
            fmt=fmt,
            target=tgt,
            source=src,
            length_byte=length_byte,
            checksum=cs,
            checksum_ok=cs_ok,
            checksum_mode="software",
            parse_error=(
                None
                if cs_ok
                else f"ISO 14230 checksum mismatch: expected 0x{kline_checksum(buf[:-1]):02X}, "
                f"got 0x{cs:02X}"
            ),
        )
    if len(buf) == expected_no_cs:
        return KlineFrame(
            raw=buf,
            payload=buf[idx:expected_no_cs],
            framing="iso14230",
            fmt=fmt,
            target=tgt,
            source=src,
            length_byte=length_byte,
            checksum=None,
            checksum_ok=hardware_checksum,
            checksum_mode="hardware" if hardware_checksum else "none",
            parse_error=None
            if hardware_checksum
            else "ISO 14230 frame missing trailing checksum byte",
        )
    return KlineFrame(
        raw=buf,
        payload=buf[idx:] if idx < len(buf) else b"",
        framing="iso14230",
        fmt=fmt,
        target=tgt,
        source=src,
        length_byte=length_byte,
        checksum=None,
        checksum_ok=False,
        checksum_mode="none",
        parse_error=(
            f"ISO 14230 frame length mismatch: got {len(buf)} bytes, "
            f"expected {expected_with_cs}"
            + (f" (or {expected_no_cs} without checksum)" if hardware_checksum else "")
        ),
    )


def decode_iso14230_frame(raw: bytes, *, hardware_checksum: bool = False) -> KlineFrame:
    """Decode an ISO 14230-2 frame, supporting both software and hardware-stripped checksums."""
    buf = bytes(raw)
    if not buf:
        return KlineFrame(
            raw=b"",
            payload=b"",
            framing="iso14230",
            checksum_ok=False,
            parse_error="empty ISO 14230 frame",
        )
    fmt = buf[0]
    has_addrs = bool(fmt & 0x80)
    idx = 1
    tgt: int | None = None
    src: int | None = None
    if has_addrs:
        if len(buf) < 3:
            return KlineFrame(
                raw=buf,
                payload=b"",
                framing="iso14230",
                fmt=fmt,
                checksum_ok=False,
                parse_error=f"truncated ISO 14230 addressed header ({len(buf)} bytes)",
            )
        tgt, src, idx = buf[1], buf[2], 3

    len_in_fmt = fmt & 0x3F
    length_byte: int | None = None
    if len_in_fmt == 0:
        if len(buf) <= idx or buf[idx] == 0:
            err = (
                "truncated ISO 14230 additional length byte"
                if len(buf) <= idx
                else "ISO 14230 additional length byte cannot be 0"
            )
            return KlineFrame(
                raw=buf,
                payload=b"",
                framing="iso14230",
                fmt=fmt,
                target=tgt,
                source=src,
                length_byte=0 if len(buf) > idx else None,
                checksum_ok=False,
                parse_error=err,
            )
        length_byte = buf[idx]
        data_len = length_byte
        idx += 1
    else:
        data_len = len_in_fmt

    return _decode_iso14230_body(
        buf,
        fmt=fmt,
        tgt=tgt,
        src=src,
        length_byte=length_byte,
        idx=idx,
        data_len=data_len,
        hardware_checksum=hardware_checksum,
    )


def decode_iso9141_frame(
    raw: bytes,
    *,
    hardware_checksum: bool = False,
    rx_strips_checksum: bool = False,
) -> KlineFrame:
    """Decode an ISO 9141-2 frame ``[priority, target, source, data..., (cs)]``."""
    buf = bytes(raw)
    min_len = 4 if hardware_checksum else 5
    if len(buf) < min_len:
        return KlineFrame(
            raw=buf,
            payload=buf[3:] if len(buf) > 3 else b"",
            framing="iso9141",
            fmt=buf[0] if buf else None,
            target=buf[1] if len(buf) > 1 else None,
            source=buf[2] if len(buf) > 2 else None,
            checksum_ok=False,
            parse_error=f"ISO 9141 frame too short ({len(buf)} bytes, minimum {min_len})",
        )
    fmt, tgt, src = buf[0], buf[1], buf[2]
    payload: bytes
    cs_val: int | None = None
    cs_ok: bool | None
    cs_mode: KlineChecksumMode
    parse_err: str | None = None
    if hardware_checksum and (rx_strips_checksum or len(buf) == 4):
        payload = buf[3:]
        cs_ok = True if rx_strips_checksum else None
        cs_mode = "hardware"
    else:
        cs = buf[-1]
        expected_cs = kline_checksum(buf[:-1])
        if expected_cs == cs:
            payload, cs_val, cs_ok, cs_mode = buf[3:-1], cs, True, "software"
        elif hardware_checksum:
            # Adapter enabled hardware checksum without signaling whether it was stripped;
            # keep post-header bytes and mark checksum_ok=None (unverified).
            payload, cs_ok, cs_mode = buf[3:], None, "hardware"
        else:
            payload, cs_val, cs_ok, cs_mode = buf[3:-1], cs, False, "software"
            parse_err = f"ISO 9141 checksum mismatch: expected 0x{expected_cs:02X}, got 0x{cs:02X}"
    return KlineFrame(
        raw=buf,
        payload=payload,
        framing="iso9141",
        fmt=fmt,
        target=tgt,
        source=src,
        checksum=cs_val,
        checksum_ok=cs_ok,
        checksum_mode=cs_mode,
        parse_error=parse_err,
    )


def decode_kline_frame(
    raw: bytes,
    *,
    framing: KlineFraming,
    hardware_checksum: bool = False,
    rx_strips_checksum: bool = False,
) -> KlineFrame:
    """Decode raw K-Line bytes according to ``framing``."""
    buf = bytes(raw)
    if framing == "raw":
        return KlineFrame(
            raw=buf,
            payload=buf,
            framing="raw",
            checksum_ok=None,
            checksum_mode="none",
        )
    if framing == "iso14230":
        return decode_iso14230_frame(buf, hardware_checksum=hardware_checksum)
    return decode_iso9141_frame(
        buf,
        hardware_checksum=hardware_checksum,
        rx_strips_checksum=rx_strips_checksum,
    )


def extract_start_comm_keywords(frame: KlineFrame) -> bytes | None:
    """Extract ``[KB1, KB2]`` from an ISO 14230 StartCommunication positive response (``0xC1``)."""
    payload = frame.payload
    if len(payload) >= 3 and payload[0] == ISO14230_START_COMM_RESP:
        return bytes(payload[1:3])
    return None


def _read_stream_iso14230(
    conn: TransportConnection,
    *,
    timeout_s: float,
    inter_byte_timeout_s: float,
    hardware_checksum: bool,
    clock: Callable[[], float],
) -> bytes | None:
    first = conn.read_bytes(1, timeout_s=max(0.005, float(timeout_s)))
    if not first:
        return None
    buf = bytearray(first)
    fmt = buf[0]
    has_addrs = bool(fmt & 0x80)
    len_in_fmt = fmt & 0x3F
    ib_timeout = max(0.02, float(inter_byte_timeout_s))
    deadline = clock() + max(0.05, float(timeout_s))

    def _read_exact(want: int) -> bytes:
        rem = deadline - clock()
        if rem <= 0.0:
            return b""
        return conn.read_bytes(want, timeout_s=min(rem, max(ib_timeout * max(2, want), 0.2)))

    if has_addrs:
        addrs = _read_exact(2)
        buf.extend(addrs)
        if len(addrs) < 2:
            return bytes(buf)
    if len_in_fmt == 0:
        len_b = _read_exact(1)
        buf.extend(len_b)
        if not len_b or len_b[0] == 0:
            return bytes(buf)
        data_len = len_b[0]
    else:
        data_len = len_in_fmt

    tail_len = data_len + (0 if hardware_checksum else 1)
    tail = _read_exact(tail_len)
    buf.extend(tail)
    return bytes(buf)


def _read_stream_until_idle(
    conn: TransportConnection,
    *,
    timeout_s: float,
    inter_byte_timeout_s: float,
    max_bytes: int,
    clock: Callable[[], float],
) -> bytes | None:
    first = conn.read_bytes(1, timeout_s=max(0.005, float(timeout_s)))
    if not first:
        return None
    buf = bytearray(first)
    ib_timeout = max(0.005, float(inter_byte_timeout_s))
    deadline = clock() + max(0.05, float(timeout_s))
    while len(buf) < max_bytes:
        rem = deadline - clock()
        if rem <= 0.0:
            break
        nxt = conn.read_bytes(1, timeout_s=min(ib_timeout, rem))
        if not nxt:
            break
        buf.extend(nxt)
    return bytes(buf)


def decode_kline_frame_for_connection(
    raw: bytes,
    conn: object,
    *,
    framing: KlineFraming,
    hardware_checksum: bool = False,
    rx_strips_checksum: bool = False,
) -> KlineFrame:
    """Decode raw bytes honoring per-message transport checksum presence metadata if available."""
    cs_present = getattr(conn, "last_rx_checksum_present", None)
    if cs_present is True:
        eff_hw, eff_strips = False, False
    elif cs_present is False:
        eff_hw, eff_strips = True, True
    else:
        eff_hw, eff_strips = hardware_checksum, rx_strips_checksum
    return decode_kline_frame(
        raw,
        framing=framing,
        hardware_checksum=eff_hw,
        rx_strips_checksum=eff_strips,
    )


def read_kline_frame_from_connection(  # noqa: PLR0913
    conn: TransportConnection,
    *,
    framing: KlineFraming,
    timeout_s: float = 0.5,
    inter_byte_timeout_s: float = 0.035,
    hardware_checksum: bool = False,
    rx_strips_checksum: bool = False,
    max_bytes: int = 512,
    clock: Callable[[], float] = time.monotonic,
) -> KlineFrame | None:
    """Read and decode one K-Line message from either message-oriented or byte-stream transports."""
    read_msg = getattr(conn, "read_kline_message", None)
    if callable(read_msg):
        raw_obj = read_msg(timeout_s=max(0.005, float(timeout_s)))
        if not raw_obj:
            return None
        return decode_kline_frame_for_connection(
            bytes(raw_obj),
            conn,
            framing=framing,
            hardware_checksum=hardware_checksum,
            rx_strips_checksum=rx_strips_checksum,
        )
    if framing == "iso14230":
        raw_bytes_opt = _read_stream_iso14230(
            conn,
            timeout_s=timeout_s,
            inter_byte_timeout_s=inter_byte_timeout_s,
            hardware_checksum=hardware_checksum,
            clock=clock,
        )
        if raw_bytes_opt is None or not raw_bytes_opt:
            return None
        raw_bytes = raw_bytes_opt
    else:
        raw_bytes_opt = _read_stream_until_idle(
            conn,
            timeout_s=timeout_s,
            inter_byte_timeout_s=inter_byte_timeout_s,
            max_bytes=max(1, int(max_bytes)),
            clock=clock,
        )
        if raw_bytes_opt is None or not raw_bytes_opt:
            return None
        raw_bytes = raw_bytes_opt

    return decode_kline_frame(
        raw_bytes,
        framing=framing,
        hardware_checksum=hardware_checksum,
        rx_strips_checksum=rx_strips_checksum,
    )


def _dangerous_hits_in_payload(payload: bytes) -> list[tuple[int, str]]:
    if not payload:
        return []
    hits: list[tuple[int, str]] = []
    sid = int(payload[0])
    name = DANGEROUS_KLINE_SIDS.get(sid)
    if name is not None:
        hits.append((sid, name))
    elif sid == 0x10 and len(payload) >= 2 and payload[1] in _PROGRAMMING_SESSION_SUBFUNCTIONS:
        hits.append((0x10, "StartDiagnosticSession(Programming)"))
    return hits


def _raw_header_payload_candidates(target_addr: int, data: bytes) -> list[tuple[int, bytes]]:
    """Extract ISO 14230 / ISO 9141 payload slices from raw bytes regardless of checksum errors."""
    out: list[tuple[int, bytes]] = [(target_addr, data)]
    for hw_cs in (False, True):
        dec = decode_iso14230_frame(data, hardware_checksum=hw_cs)
        if dec.parse_error is None and dec.payload:
            eff_tgt = dec.target if dec.target is not None else target_addr
            out.append((eff_tgt, dec.payload))
    fmt = data[0]
    has_addrs = bool(fmt & 0x80)
    len_in_fmt = fmt & 0x3F
    if has_addrs and len_in_fmt == 0 and len(data) >= 5:
        out.append((data[1], data[4:]))
    elif not has_addrs and len_in_fmt == 0 and len(data) >= 3:
        out.append((target_addr, data[2:]))
    elif not has_addrs and len_in_fmt != 0 and len(data) >= 2:
        out.append((target_addr, data[1:]))
    if len(data) >= 4:
        out.append((data[1], data[3:]))
    return out


def detect_dangerous_kline_sids(
    items: Sequence[tuple[int, bytes, bool]],
) -> tuple[tuple[int, int, str], ...]:
    """Detect sensitive KWP2000/UDS/OBD service IDs across framed payloads and raw K-Line frames.

    Each entry in ``items`` is ``(target_addr, data_bytes, is_raw_wire_frame)``.
    For raw wire frames, inspects ISO 14230 unwrapped payload (including header-implied offsets
    even when length/checksum is malformed), ISO 9141 byte[3:], and raw byte[0] so raw K-Line
    frames cannot bypass safety warnings.
    """
    hits: list[tuple[int, int, str]] = []
    seen: set[tuple[int, int]] = set()
    for target_addr, data, is_raw in items:
        if not data:
            continue
        candidates = (
            _raw_header_payload_candidates(target_addr, data) if is_raw else [(target_addr, data)]
        )
        for eff_target, payload in candidates:
            for sid, name in _dangerous_hits_in_payload(payload):
                key = (eff_target, sid)
                if key not in seen:
                    seen.add(key)
                    hits.append((eff_target, sid, name))
    return tuple(hits)


__all__ = [
    "DANGEROUS_KLINE_SIDS",
    "ISO9141_DEFAULT_INIT_ADDR",
    "ISO9141_DEFAULT_OBD_TARGET",
    "ISO9141_DEFAULT_PRIORITY",
    "ISO14230_DEFAULT_TESTER_ADDR",
    "ISO14230_START_COMM_RESP",
    "ISO14230_START_COMM_SID",
    "KLINE_MAX_ISO14230_PAYLOAD_LEN",
    "KLINE_MAX_ISO14230_SHORT_LEN",
    "KLINE_NRC_NAMES",
    "KLINE_NRC_RESPONSE_PENDING",
    "KLINE_NRC_SID",
    "KlineAddressMode",
    "KlineChecksumMode",
    "KlineFrame",
    "KlineFraming",
    "KlineHeaderMode",
    "KlineKeywordInfo",
    "decode_iso9141_frame",
    "decode_iso14230_frame",
    "decode_kline_frame",
    "decode_kline_frame_for_connection",
    "decode_kline_keywords",
    "detect_dangerous_kline_sids",
    "encode_iso9141_frame",
    "encode_iso14230_frame",
    "encode_kline_frame",
    "extract_start_comm_keywords",
    "kline_checksum",
    "read_kline_frame_from_connection",
]
