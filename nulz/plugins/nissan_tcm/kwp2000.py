"""Reusable ISO 14230-2/3 KWP2000 over K-Line transport client for Nissan TCMs.

Supports both frame-oriented SAE J2534-1 PassThru connections (e.g. Scanmatik
SM2 Pro on ``ISO14230`` where the DLL handles checksums) and raw byte-stream
serial K-Line adapters (e.g. FTDI VAG-COM KKL via ``SerialKlineConnection``).
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

from tools.can_dashboard.protocols.base import ProtocolError
from tools.can_dashboard.transport.base import TransportError

KWP_INIT_BAUDRATE = 10_400

KWP_SID_START_SESSION = 0x10
KWP_SID_READ_ECU_ID = 0x1A
KWP_SID_READ_MEM_BY_ADDR = 0x23
KWP_SID_TESTER_PRESENT = 0x3E
KWP_SID_NEGATIVE_RESPONSE = 0x7F
KWP_SID_START_COMM = 0x81
KWP_SID_STOP_COMM = 0x82
KWP_SID_ACCESS_TIMING = 0x83

KWP_NRC_RESPONSE_PENDING = 0x78


@dataclass(frozen=True)
class KwpFrame:
    """Decoded ISO 14230-2 KWP2000 frame."""

    target: int | None
    source: int | None
    payload: bytes


def kwp_checksum(frame_no_cs: bytes) -> int:
    return sum(frame_no_cs) & 0xFF


def encode_kwp2000_frame(
    payload: bytes,
    *,
    target: int,
    source: int,
    include_checksum: bool = True,
) -> bytes:
    """Encode one physically addressed ISO 14230-2 KWP2000 frame."""
    n = len(payload)
    if n == 0 or n > 255:
        raise ProtocolError(f"KWP2000 payload length must be in 1..255, got {n}")
    if n <= 63:
        header = bytes((0x80 | n, target & 0xFF, source & 0xFF))
    else:
        header = bytes((0x80, target & 0xFF, source & 0xFF, n))
    body = header + bytes(payload)
    if include_checksum:
        return body + bytes((kwp_checksum(body),))
    return body


def decode_kwp2000_frame(raw: bytes, *, has_checksum: bool) -> KwpFrame:
    """Parse one complete ISO 14230-2 frame into ``KwpFrame``.

    When ``has_checksum=False`` (J2534 hardware checksum mode), accepts frames
    stripped of the trailing checksum byte while tolerating PassThru drivers
    that still append a valid checksum byte.
    """
    if len(raw) < 2:
        raise ProtocolError(f"KWP2000 frame too short ({len(raw)} B): {raw.hex(' ')}")
    fmt = raw[0]
    fmt_mode = fmt & 0xC0
    if fmt_mode == 0x40:
        raise ProtocolError(f"Unsupported CARB format byte 0x{fmt:02X}")
    idx = 1
    target: int | None = None
    source: int | None = None
    if fmt_mode in (0x80, 0xC0):
        if len(raw) < 4:
            raise ProtocolError(f"Truncated KWP2000 addressed header: {raw.hex(' ')}")
        target = raw[1]
        source = raw[2]
        idx += 2
    length = fmt & 0x3F
    if length == 0:
        if idx >= len(raw):
            raise ProtocolError(f"Truncated KWP2000 extended length byte: {raw.hex(' ')}")
        length = raw[idx]
        idx += 1
    if length == 0:
        raise ProtocolError(f"KWP2000 frame declared zero payload length (fmt=0x{fmt:02X})")
    payload_end = idx + length

    if has_checksum:
        if len(raw) != payload_end + 1:
            raise ProtocolError(
                f"KWP2000 length mismatch: expected {payload_end + 1} B, got {len(raw)} B"
            )
        expected_cs = kwp_checksum(raw[:payload_end])
        if raw[payload_end] != expected_cs:
            raise ProtocolError(
                f"KWP2000 checksum mismatch: got 0x{raw[payload_end]:02X}, expected 0x{expected_cs:02X}"
            )
        return KwpFrame(target=target, source=source, payload=bytes(raw[idx:payload_end]))

    if len(raw) == payload_end:
        return KwpFrame(target=target, source=source, payload=bytes(raw[idx:payload_end]))
    if len(raw) == payload_end + 1 and raw[payload_end] == kwp_checksum(raw[:payload_end]):
        return KwpFrame(target=target, source=source, payload=bytes(raw[idx:payload_end]))
    raise ProtocolError(
        f"KWP2000 message length mismatch: header declares {length} B payload "
        f"(total {payload_end} B without CS), got {len(raw)} B"
    )


class Kwp2000KlineClient:
    """ISO 14230-2/3 KWP2000 K-Line client with TX-echo filtering and Fast Init recovery."""

    def __init__(
        self,
        connection: Any,
        *,
        target_addr: int,
        source_addr: int,
        init_baudrate: int = KWP_INIT_BAUDRATE,
        timeout_s: float = 1.5,
        idle_before_init_s: float = 0.35,
        post_baud_delay_s: float = 0.05,
        session_timeout_s: float = 5.2,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._conn = connection
        self.target_addr = int(target_addr) & 0xFF
        self.source_addr = int(source_addr) & 0xFF
        self.init_baudrate = int(init_baudrate)
        self.timeout_s = float(timeout_s)
        self.idle_before_init_s = float(idle_before_init_s)
        self.post_baud_delay_s = float(post_baud_delay_s)
        self.session_timeout_s = float(session_timeout_s)
        self._clock = clock
        self._sleep = sleep
        self._active_baud: int = int(init_baudrate)
        self._comm_started: bool = False

    @property
    def active_baudrate(self) -> int:
        return self._active_baud

    @property
    def _has_hw_checksum(self) -> bool:
        return bool(getattr(self._conn, "has_hardware_checksum", False))

    def _read_exact_stream(self, nbytes: int, *, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < nbytes:
            rem = deadline - self._clock()
            if rem <= 0:
                raise ProtocolError(
                    f"K-Line timeout waiting for {nbytes} byte(s) (got {len(buf)})"
                )
            chunk = self._conn.read_bytes(nbytes - len(buf), timeout_s=min(0.25, rem))
            if chunk:
                buf.extend(chunk)
        return bytes(buf)

    def _recv_raw_frame(self, *, deadline: float) -> KwpFrame:
        rem = deadline - self._clock()
        if rem <= 0:
            raise ProtocolError("K-Line timeout waiting for KWP2000 response")
        read_msg_fn = getattr(self._conn, "read_kline_message", None)
        if callable(read_msg_fn):
            raw = read_msg_fn(timeout_s=rem)
            if not raw:
                raise ProtocolError("K-Line timeout waiting for KWP2000 response")
            return decode_kwp2000_frame(bytes(raw), has_checksum=not self._has_hw_checksum)

        # Raw byte-stream K-Line (SerialKlineConnection / FTDI KKL): read exact wire frame,
        # then pass through the single decode_kwp2000_frame() validator.
        raw_buf = bytearray(self._read_exact_stream(1, deadline=deadline))
        fmt = raw_buf[0]
        fmt_mode = fmt & 0xC0
        if fmt_mode == 0x40:
            raise ProtocolError(f"Unsupported CARB format byte 0x{fmt:02X}")
        if fmt_mode in (0x80, 0xC0):
            raw_buf.extend(self._read_exact_stream(2, deadline=deadline))
        length = fmt & 0x3F
        if length == 0:
            len_bytes = self._read_exact_stream(1, deadline=deadline)
            raw_buf.extend(len_bytes)
            length = len_bytes[0]
        if length == 0:
            raise ProtocolError(f"KWP2000 frame declared zero payload length (fmt=0x{fmt:02X})")
        raw_buf.extend(self._read_exact_stream(length + 1, deadline=deadline))
        return decode_kwp2000_frame(bytes(raw_buf), has_checksum=True)

    def _is_tx_echo_or_foreign(self, frame: KwpFrame) -> bool:
        if frame.target is None or frame.source is None:
            return False
        # Ignore half-duplex K-Line TX echo (our own target/source) or frames from other ECUs.
        if frame.target == self.target_addr and frame.source == self.source_addr:
            return True
        if frame.source != self.target_addr:
            return True
        return False

    def _recv_ecu_payload(self, *, req_sid: int, timeout_s: float) -> bytes:
        deadline = self._clock() + max(0.05, float(timeout_s))
        pending_count = 0
        for _ in range(32):
            frame = self._recv_raw_frame(deadline=deadline)
            if self._is_tx_echo_or_foreign(frame):
                continue
            resp = frame.payload
            if (
                len(resp) >= 3
                and resp[0] == KWP_SID_NEGATIVE_RESPONSE
                and resp[1] == req_sid
                and resp[2] == KWP_NRC_RESPONSE_PENDING
            ):
                pending_count += 1
                if pending_count >= 8:
                    raise ProtocolError(
                        f"KWP2000 SID 0x{req_sid:02X} exceeded NRC 0x78 pending limit"
                    )
                deadline = self._clock() + max(0.05, float(timeout_s))
                continue
            return resp
        raise ProtocolError(f"KWP2000 SID 0x{req_sid:02X} received only ignored/echo frames")

    def request(self, payload: bytes, *, timeout_s: float | None = None) -> bytes:
        """Send one KWP2000 service payload and return the ECU response payload."""
        eff_timeout = float(self.timeout_s if timeout_s is None else timeout_s)
        frame = encode_kwp2000_frame(
            payload,
            target=self.target_addr,
            source=self.source_addr,
            include_checksum=not self._has_hw_checksum,
        )
        self._conn.write_bytes(frame)
        return self._recv_ecu_payload(req_sid=payload[0], timeout_s=eff_timeout)

    def flush(self) -> None:
        flush_fn = getattr(self._conn, "flush", None)
        if callable(flush_fn):
            try:
                flush_fn()
            except Exception:
                pass

    def set_timings(self, *, p3_min_ms: float | None = None, p4_min_ms: float | None = None, loopback: int | None = None) -> None:
        """Best-effort K-Line timing/loopback configuration on J2534 adapters (0.5 ms units)."""
        set_fn = getattr(self._conn, "set_kline_timings", None)
        if not callable(set_fn):
            return
        kwargs: dict[str, int] = {}
        if p3_min_ms is not None:
            kwargs["p3_min"] = max(0, int(round(float(p3_min_ms) * 2.0)))
        if p4_min_ms is not None:
            kwargs["p4_min"] = max(0, int(round(float(p4_min_ms) * 2.0)))
        if loopback is not None:
            kwargs["loopback"] = int(loopback)
        if kwargs:
            try:
                set_fn(**kwargs)
            except Exception:
                pass

    def _restore_init_baud(self) -> None:
        if self._active_baud != self.init_baudrate:
            set_baud = getattr(self._conn, "set_baudrate", None)
            if callable(set_baud):
                try:
                    set_baud(self.init_baudrate)
                except Exception:
                    pass
            self._active_baud = self.init_baudrate

    def start_communication(self, *, attempts: int = 2) -> tuple[int, int]:
        """Execute ISO 14230 Fast Init + StartCommunication (0x81) at ``init_baudrate``."""
        self.set_timings(loopback=0)
        self._restore_init_baud()

        start_frame = encode_kwp2000_frame(
            bytes((KWP_SID_START_COMM,)),
            target=self.target_addr,
            source=self.source_addr,
            include_checksum=not self._has_hw_checksum,
        )
        fast_init_fn = getattr(self._conn, "fast_init", None)
        last_err: Exception | None = None

        for attempt in range(max(1, int(attempts))):
            self.flush()
            if self.idle_before_init_s > 0:
                self._sleep(self.idle_before_init_s)
            try:
                resp_payload: bytes | None = None
                if callable(fast_init_fn):
                    raw_rx = fast_init_fn(start_frame)
                    if raw_rx:
                        parsed = decode_kwp2000_frame(
                            bytes(raw_rx), has_checksum=not self._has_hw_checksum
                        )
                        if not self._is_tx_echo_or_foreign(parsed):
                            resp_payload = parsed.payload
                    if resp_payload is None:
                        resp_payload = self._recv_ecu_payload(
                            req_sid=KWP_SID_START_COMM, timeout_s=self.timeout_s
                        )
                else:
                    resp_payload = self.request(bytes((KWP_SID_START_COMM,)))

                if not resp_payload or resp_payload[0] != (KWP_SID_START_COMM + 0x40):
                    raise ProtocolError(
                        f"StartCommunication (0x81) failed: "
                        f"{resp_payload.hex(' ') if resp_payload else 'empty'}"
                    )
                kb1 = resp_payload[1] if len(resp_payload) > 1 else 0
                kb2 = resp_payload[2] if len(resp_payload) > 2 else 0
                self._comm_started = True
                return kb1, kb2
            except (ProtocolError, TransportError) as exc:
                last_err = exc
                if attempt + 1 >= max(1, int(attempts)):
                    raise
        raise ProtocolError(f"StartCommunication (0x81) failed: {last_err}")

    def stop_communication(self) -> bool:
        """Send StopCommunication (0x82) and restore initial K-Line baud rate.

        Returns True when the ECU acknowledged ``0xC2`` cleanly.
        """
        acked = False
        if self._comm_started:
            try:
                resp = self.request(bytes((KWP_SID_STOP_COMM,)), timeout_s=0.4)
                acked = bool(resp) and resp[0] == (KWP_SID_STOP_COMM + 0x40)
            except Exception:
                acked = False
            self._comm_started = False
        self._restore_init_baud()
        return acked

    def recover_to_init_baud(self) -> tuple[int, int]:
        """Drop back to ``init_baudrate`` and re-establish Fast Init cleanly.

        If ``StopCommunication`` was not acknowledged at elevated baud, waits
        for the ECU ``P3max`` session timeout before issuing Fast Init so the
        ECU UART has returned to ``init_baudrate``.
        """
        was_elevated = self._active_baud != self.init_baudrate
        acked = self.stop_communication()
        if was_elevated and not acked and self.session_timeout_s > 0:
            self._sleep(self.session_timeout_s)
        return self.start_communication()

    def tester_present(self) -> bool:
        try:
            resp = self.request(bytes((KWP_SID_TESTER_PRESENT,)), timeout_s=0.8)
            return bool(resp) and resp[0] == (KWP_SID_TESTER_PRESENT + 0x40)
        except Exception:
            return False

    def switch_baudrate(
        self,
        *,
        session_id: int,
        baud_id: int,
        target_baud: int,
        timing_payload: bytes | None = None,
        j2534_p3_min_ms: float | None = 5.0,
        j2534_p4_min_ms: float | None = 1.0,
    ) -> bool:
        """Switch K-Line speed via ``SID 0x10 <session> <baud_id>`` with safe fallback."""
        baud = int(target_baud)
        if baud == self._active_baud:
            return True
        set_baud = getattr(self._conn, "set_baudrate", None)
        if not callable(set_baud):
            return False
        try:
            resp = self.request(bytes((KWP_SID_START_SESSION, session_id & 0xFF, baud_id & 0xFF)))
            if not resp or resp[0] != (KWP_SID_START_SESSION + 0x40):
                return False
            if self.post_baud_delay_s > 0:
                self._sleep(self.post_baud_delay_s)
            set_baud(baud)
            self._active_baud = baud
            self.flush()
            if self.post_baud_delay_s > 0:
                self._sleep(self.post_baud_delay_s)
            if not self.tester_present():
                raise ProtocolError(f"TesterPresent failed after switching to {baud} bps")
            if timing_payload:
                try:
                    t_resp = self.request(timing_payload, timeout_s=0.6)
                    if t_resp and t_resp[0] == (KWP_SID_ACCESS_TIMING + 0x40):
                        self.set_timings(
                            p3_min_ms=j2534_p3_min_ms,
                            p4_min_ms=j2534_p4_min_ms,
                        )
                except Exception:
                    pass
            return True
        except Exception:
            self.recover_to_init_baud()
            return False


__all__ = [
    "KWP_INIT_BAUDRATE",
    "KWP_NRC_RESPONSE_PENDING",
    "KWP_SID_ACCESS_TIMING",
    "KWP_SID_NEGATIVE_RESPONSE",
    "KWP_SID_READ_ECU_ID",
    "KWP_SID_READ_MEM_BY_ADDR",
    "KWP_SID_START_COMM",
    "KWP_SID_START_SESSION",
    "KWP_SID_STOP_COMM",
    "KWP_SID_TESTER_PRESENT",
    "Kwp2000KlineClient",
    "KwpFrame",
    "decode_kwp2000_frame",
    "encode_kwp2000_frame",
    "kwp_checksum",
]
