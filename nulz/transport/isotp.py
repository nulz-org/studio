"""Shared ISO 15765-2 (ISO-TP) framing, segmentation, Flow Control, and reassembly engine.

Usable across all CAN and J2534 transport backends, ECU identity probes in
``sources.py``, diagnostic protocols (OBD-II, UDS, SSM), and MCP tools.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable


ISOTP_PCI_SF = 0x0
ISOTP_PCI_FF = 0x1
ISOTP_PCI_CF = 0x2
ISOTP_PCI_FC = 0x3

ISOTP_FS_CTS = 0x0
ISOTP_FS_WAIT = 0x1
ISOTP_FS_OVERFLOW = 0x2

DEFAULT_ISOTP_MAX_PAYLOAD = 4095
DEFAULT_ISOTP_PAD_BYTE = 0x00
DEFAULT_ISOTP_PAD_LENGTH = 8
DEFAULT_ISOTP_N_BS_TIMEOUT = 1.0
DEFAULT_ISOTP_N_CR_TIMEOUT = 1.0
DEFAULT_ISOTP_MAX_WFT = 10


class IsoTpError(ValueError):
    """Protocol, framing, or timeout error during ISO-TP exchange."""


class IsoTpTimeoutError(IsoTpError):
    """ISO-TP N_Bs / N_Cr / overall response timeout."""


@dataclass(frozen=True)
class IsoTpConfig:
    """Configuration for one ISO-TP channel."""

    tx_id: int = 0x7E0
    rx_id: int = 0x7E8
    is_extended_id: bool = False
    block_size: int = 0
    st_min: int = 0
    pad_byte: int | None = DEFAULT_ISOTP_PAD_BYTE
    pad_length: int = DEFAULT_ISOTP_PAD_LENGTH
    n_bs_timeout: float = DEFAULT_ISOTP_N_BS_TIMEOUT
    n_cr_timeout: float = DEFAULT_ISOTP_N_CR_TIMEOUT
    max_payload: int = DEFAULT_ISOTP_MAX_PAYLOAD
    max_wft: int = DEFAULT_ISOTP_MAX_WFT


@dataclass(frozen=True)
class IsoTpFlowControl:
    """Decoded ISO-TP Flow Control (PCI 0x3) frame."""

    status: int
    block_size: int
    st_min_raw: int
    st_min_s: float


@dataclass(frozen=True)
class IsoTpRxResult:
    """Outcome of feeding one CAN frame into ``IsoTpReceiver``."""

    accepted: bool
    complete: bool
    payload: bytes | None = None
    need_flow_control: bool = False
    flow_control_frame: bytes | None = None
    error: str | None = None
    expected_len: int | None = None
    source_id: int | None = None


def _apply_padding(frame: bytes, pad_byte: int | None, pad_length: int) -> bytes:
    if pad_byte is None:
        return frame
    if not (0 <= pad_byte <= 0xFF):
        raise IsoTpError(f"ISO-TP pad_byte out of range: {pad_byte!r}")
    target = max(len(frame), min(8, int(pad_length)))
    if len(frame) >= target:
        return frame
    return frame + bytes([pad_byte]) * (target - len(frame))


def parse_st_min(st_min_byte: int) -> float:
    """Decode ISO 15765-2 STmin byte into seconds."""
    val = int(st_min_byte) & 0xFF
    if val <= 0x7F:
        return val / 1000.0
    if 0xF1 <= val <= 0xF9:
        return (val - 0xF0) / 10_000.0
    # Reserved STmin values use the maximum valid separation time per ISO 15765-2.
    return 0.127


def encode_flow_control(
    *,
    status: int = ISOTP_FS_CTS,
    block_size: int = 0,
    st_min: int = 0,
    pad_byte: int | None = DEFAULT_ISOTP_PAD_BYTE,
    pad_length: int = DEFAULT_ISOTP_PAD_LENGTH,
) -> bytes:
    """Encode an ISO-TP Flow Control (FC) CAN frame."""
    if status not in (ISOTP_FS_CTS, ISOTP_FS_WAIT, ISOTP_FS_OVERFLOW):
        raise IsoTpError(f"invalid ISO-TP Flow Control status: {status!r}")
    if not (0 <= block_size <= 0xFF):
        raise IsoTpError(f"invalid ISO-TP block_size: {block_size!r}")
    if not (0 <= st_min <= 0xFF):
        raise IsoTpError(f"invalid ISO-TP st_min: {st_min!r}")
    raw = bytes([(ISOTP_PCI_FC << 4) | (status & 0x0F), block_size & 0xFF, st_min & 0xFF])
    return _apply_padding(raw, pad_byte, pad_length)


def parse_flow_control(data: bytes) -> IsoTpFlowControl:
    """Decode an ISO-TP Flow Control (PCI 0x3) CAN payload."""
    if len(data) < 3:
        raise IsoTpError(f"ISO-TP Flow Control frame too short ({len(data)} bytes)")
    pci = (data[0] >> 4) & 0x0F
    if pci != ISOTP_PCI_FC:
        raise IsoTpError(f"expected ISO-TP Flow Control PCI 0x3, got 0x{pci:X}")
    status = data[0] & 0x0F
    if status not in (ISOTP_FS_CTS, ISOTP_FS_WAIT, ISOTP_FS_OVERFLOW):
        raise IsoTpError(f"invalid ISO-TP Flow Control status 0x{status:X}")
    bs = data[1]
    st_raw = data[2]
    return IsoTpFlowControl(
        status=status,
        block_size=bs,
        st_min_raw=st_raw,
        st_min_s=parse_st_min(st_raw),
    )


def encode_single_frame(
    payload: bytes,
    *,
    pad_byte: int | None = DEFAULT_ISOTP_PAD_BYTE,
    pad_length: int = DEFAULT_ISOTP_PAD_LENGTH,
) -> bytes:
    """Encode a 1..7-byte payload as an ISO-TP Single Frame (SF)."""
    raw = bytes(payload)
    if not (1 <= len(raw) <= 7):
        raise IsoTpError(f"ISO-TP Single Frame requires 1..7 payload bytes, got {len(raw)}")
    frame = bytes([(ISOTP_PCI_SF << 4) | len(raw)]) + raw
    return _apply_padding(frame, pad_byte, pad_length)


def segment_payload(
    payload: bytes,
    *,
    pad_byte: int | None = DEFAULT_ISOTP_PAD_BYTE,
    pad_length: int = DEFAULT_ISOTP_PAD_LENGTH,
    max_payload: int = DEFAULT_ISOTP_MAX_PAYLOAD,
) -> tuple[bytes, ...]:
    """Segment an ISO-TP payload into Classic CAN (8-byte) SF or FF+CF frames."""
    raw = bytes(payload)
    total = len(raw)
    if total == 0:
        raise IsoTpError("ISO-TP payload cannot be empty")
    if total > max_payload:
        raise IsoTpError(f"ISO-TP payload length {total} exceeds max_payload {max_payload}")
    if total <= 7:
        return (encode_single_frame(raw, pad_byte=pad_byte, pad_length=pad_length),)

    frames: list[bytes] = []
    if total <= 4095:
        ff_hdr = bytes([(ISOTP_PCI_FF << 4) | ((total >> 8) & 0x0F), total & 0xFF])
        frames.append(ff_hdr + raw[:6])
        offset = 6
    else:
        # ISO 15765-2:2016 32-bit FF_DL escape (0x10 0x00 + 4-byte BE length + 2 bytes).
        ff_hdr = bytes([ISOTP_PCI_FF << 4, 0x00]) + total.to_bytes(4, "big")
        frames.append(ff_hdr + raw[:2])
        offset = 2

    seq = 1
    while offset < total:
        chunk = raw[offset : offset + 7]
        offset += len(chunk)
        cf = bytes([(ISOTP_PCI_CF << 4) | (seq & 0x0F)]) + chunk
        if offset >= total:
            cf = _apply_padding(cf, pad_byte, pad_length)
        frames.append(cf)
        seq = (seq + 1) & 0x0F
    return tuple(frames)


class IsoTpReceiver:
    """Stateful ISO-TP (ISO 15765-2) Single-Frame and Multi-Frame receiver."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        block_size: int = 0,
        st_min: int = 0,
        pad_byte: int | None = DEFAULT_ISOTP_PAD_BYTE,
        pad_length: int = DEFAULT_ISOTP_PAD_LENGTH,
        n_cr_timeout: float = DEFAULT_ISOTP_N_CR_TIMEOUT,
        max_payload: int = DEFAULT_ISOTP_MAX_PAYLOAD,
        require_exact_dlc: bool = False,
    ) -> None:
        self.block_size = int(block_size)
        self.st_min = int(st_min)
        self.pad_byte = pad_byte
        self.pad_length = int(pad_length)
        self.n_cr_timeout = float(n_cr_timeout)
        self.max_payload = int(max_payload)
        self.require_exact_dlc = bool(require_exact_dlc)
        self.reset()

    def reset(self) -> None:
        self.expected_len: int | None = None
        self.payload = bytearray()
        self.next_seq: int = 1
        self.complete: bool = False
        self.source_id: int | None = None
        self.error: str | None = None
        self._block_counter: int = 0
        self._last_rx_at: float | None = None

    @property
    def in_progress(self) -> bool:
        return self.expected_len is not None and not self.complete and self.error is None

    def check_timeout(self, now: float | None = None) -> str | None:
        """Return an error string if N_Cr timed out waiting for a Consecutive Frame."""
        if not self.in_progress or self._last_rx_at is None:
            return self.error
        current = time.monotonic() if now is None else float(now)
        if current - self._last_rx_at >= self.n_cr_timeout:
            self.error = (
                f"ISO-TP N_Cr timeout after {self.n_cr_timeout:.3f}s "
                f"({len(self.payload)}/{self.expected_len} bytes received)"
            )
            return self.error
        return None

    def make_flow_control(self, *, status: int = ISOTP_FS_CTS) -> bytes:
        return encode_flow_control(
            status=status,
            block_size=self.block_size,
            st_min=self.st_min,
            pad_byte=self.pad_byte,
            pad_length=self.pad_length,
        )

    def _feed_sf(self, raw: bytes, arbitration_id: int | None, ts: float) -> IsoTpRxResult:
        sf_len = raw[0] & 0x0F
        if sf_len == 0 or sf_len > 7 or sf_len > len(raw) - 1:
            return IsoTpRxResult(accepted=False, complete=False)
        if self.expected_len is not None:
            # ISO 15765-2 Table 21: valid SF from same peer aborts active RX.
            self.reset()
        self.source_id = arbitration_id
        self.expected_len = sf_len
        self.payload.extend(raw[1 : 1 + sf_len])
        self.complete = True
        self._last_rx_at = ts
        return IsoTpRxResult(
            accepted=True,
            complete=True,
            payload=bytes(self.payload),
            expected_len=sf_len,
            source_id=self.source_id,
        )

    def _feed_ff(self, raw: bytes, arbitration_id: int | None, ts: float) -> IsoTpRxResult:
        if len(raw) < 8:
            # ISO 15765-2 Table 14: ignore truncated/non-ISO-TP FF when DLC is not enforced.
            return IsoTpRxResult(accepted=False, complete=False)
        ff_len = ((raw[0] & 0x0F) << 8) | raw[1]
        data_start = 2
        if ff_len == 0:
            # 32-bit escaped First Frame length.
            ff_len = int.from_bytes(raw[2:6], "big")
            data_start = 6
            if ff_len <= 4095:
                return IsoTpRxResult(accepted=False, complete=False)
        elif ff_len < 8:
            return IsoTpRxResult(accepted=False, complete=False)

        if self.expected_len is not None:
            # ISO 15765-2 Table 21: valid FF from same peer aborts active RX.
            self.reset()

        if ff_len > self.max_payload:
            self.source_id = arbitration_id
            self.expected_len = ff_len
            self.error = f"ISO-TP payload length {ff_len} exceeds max_payload {self.max_payload}"
            return IsoTpRxResult(
                accepted=True,
                complete=False,
                need_flow_control=True,
                flow_control_frame=self.make_flow_control(status=ISOTP_FS_OVERFLOW),
                error=self.error,
                expected_len=ff_len,
                source_id=self.source_id,
            )

        self.source_id = arbitration_id
        self.expected_len = ff_len
        self.payload.extend(raw[data_start:])
        self.next_seq = 1
        self._block_counter = 0
        self._last_rx_at = ts
        if len(self.payload) >= ff_len:
            del self.payload[ff_len:]
            self.complete = True
            return IsoTpRxResult(
                accepted=True,
                complete=True,
                payload=bytes(self.payload),
                expected_len=ff_len,
                source_id=self.source_id,
            )
        return IsoTpRxResult(
            accepted=True,
            complete=False,
            need_flow_control=True,
            flow_control_frame=self.make_flow_control(status=ISOTP_FS_CTS),
            expected_len=ff_len,
            source_id=self.source_id,
        )

    def _feed_cf(self, raw: bytes, ts: float) -> IsoTpRxResult:
        if self.expected_len is None:
            return IsoTpRxResult(accepted=False, complete=False)
        seq = raw[0] & 0x0F
        if seq != self.next_seq:
            self.error = f"ISO-TP sequence mismatch: expected 0x{self.next_seq:X}, got 0x{seq:X}"
            return IsoTpRxResult(
                accepted=True,
                complete=False,
                error=self.error,
                expected_len=self.expected_len,
                source_id=self.source_id,
            )

        remaining = self.expected_len - len(self.payload)
        avail = len(raw) - 1
        take = min(avail, remaining)
        if take < min(7, remaining):
            self.error = (
                f"ISO-TP Consecutive Frame truncated: got {avail} data bytes, "
                f"need {min(7, remaining)}"
            )
            return IsoTpRxResult(
                accepted=True,
                complete=False,
                error=self.error,
                expected_len=self.expected_len,
                source_id=self.source_id,
            )

        self.payload.extend(raw[1 : 1 + take])
        self.next_seq = (self.next_seq + 1) & 0x0F
        self._last_rx_at = ts

        if len(self.payload) >= self.expected_len:
            del self.payload[self.expected_len :]
            self.complete = True
            return IsoTpRxResult(
                accepted=True,
                complete=True,
                payload=bytes(self.payload),
                expected_len=self.expected_len,
                source_id=self.source_id,
            )

        need_fc = False
        fc_frame = None
        if self.block_size > 0:
            self._block_counter += 1
            if self._block_counter >= self.block_size:
                self._block_counter = 0
                need_fc = True
                fc_frame = self.make_flow_control(status=ISOTP_FS_CTS)
        return IsoTpRxResult(
            accepted=True,
            complete=False,
            need_flow_control=need_fc,
            flow_control_frame=fc_frame,
            expected_len=self.expected_len,
            source_id=self.source_id,
        )

    def _dispatch_pci(self, raw: bytes, arbitration_id: int | None, ts: float) -> IsoTpRxResult:
        pci = (raw[0] >> 4) & 0x0F
        if pci == ISOTP_PCI_SF:
            return self._feed_sf(raw, arbitration_id, ts)
        if pci == ISOTP_PCI_FF:
            return self._feed_ff(raw, arbitration_id, ts)
        if pci == ISOTP_PCI_CF and self.expected_len is not None:
            return self._feed_cf(raw, ts)
        return IsoTpRxResult(accepted=False, complete=False)

    def feed(
        self,
        data: bytes,
        *,
        arbitration_id: int | None = None,
        now: float | None = None,
    ) -> IsoTpRxResult:
        """Process one incoming CAN payload."""
        if self.complete or self.error is not None:
            return IsoTpRxResult(
                accepted=False,
                complete=self.complete,
                payload=bytes(self.payload) if self.complete else None,
                error=self.error,
                expected_len=self.expected_len,
                source_id=self.source_id,
            )
        if not data:
            return IsoTpRxResult(accepted=False, complete=False)
        raw = bytes(data)
        ts = time.monotonic() if now is None else float(now)

        # Ignore unrelated CAN IDs while a multi-frame transfer is in progress
        # BEFORE enforcing DLC/timeout checks so foreign traffic cannot abort RX.
        if (
            self.expected_len is not None
            and self.source_id is not None
            and arbitration_id is not None
            and arbitration_id != self.source_id
        ):
            return IsoTpRxResult(accepted=False, complete=False)

        if self.require_exact_dlc and len(raw) != 8:
            self.error = f"invalid ISO-TP CAN frame length: {len(raw)} (expected 8)"
            return IsoTpRxResult(accepted=False, complete=False, error=self.error)

        if self.expected_len is not None and self.check_timeout(ts) is not None:
            return IsoTpRxResult(
                accepted=False,
                complete=False,
                error=self.error,
                expected_len=self.expected_len,
                source_id=self.source_id,
            )

        return self._dispatch_pci(raw, arbitration_id, ts)


class IsoTpSender:
    """Stateful ISO-TP (ISO 15765-2) segmented transmitter with Flow Control pacing."""

    def __init__(  # noqa: PLR0913
        self,
        payload: bytes,
        *,
        pad_byte: int | None = DEFAULT_ISOTP_PAD_BYTE,
        pad_length: int = DEFAULT_ISOTP_PAD_LENGTH,
        n_bs_timeout: float = DEFAULT_ISOTP_N_BS_TIMEOUT,
        max_payload: int = DEFAULT_ISOTP_MAX_PAYLOAD,
        max_wft: int = DEFAULT_ISOTP_MAX_WFT,
    ) -> None:
        self._frames = segment_payload(
            payload,
            pad_byte=pad_byte,
            pad_length=pad_length,
            max_payload=max_payload,
        )
        self.n_bs_timeout = float(n_bs_timeout)
        self.max_wft = int(max_wft)
        self._index: int = 0
        self._waiting_fc: bool = False
        self._fc_deadline: float | None = None
        self._block_remaining: int | None = None
        self._st_min_s: float = 0.0
        self._wft_count: int = 0
        self.complete: bool = False
        self.error: str | None = None

    @property
    def waiting_for_fc(self) -> bool:
        return self._waiting_fc and not self.complete and self.error is None

    def has_more_frames(self) -> bool:
        return not self.complete

    @property
    def fc_deadline(self) -> float | None:
        return self._fc_deadline

    @property
    def st_min_s(self) -> float:
        return self._st_min_s

    def next_frame(self, now: float | None = None) -> bytes | None:
        """Pop the next frame ready to transmit, or None if waiting for Flow Control."""
        if self.complete or self.error is not None or self._waiting_fc:
            return None
        if self._index >= len(self._frames):
            self.complete = True
            return None
        ts = time.monotonic() if now is None else float(now)
        frame = self._frames[self._index]
        self._index += 1
        if self._index >= len(self._frames):
            self.complete = True
            return frame
        if self._index == 1:
            # First Frame just sent: must wait for receiver Flow Control.
            self._waiting_fc = True
            self._fc_deadline = ts + self.n_bs_timeout
            self._wft_count = 0
        elif self._block_remaining is not None:
            self._block_remaining -= 1
            if self._block_remaining <= 0:
                self._waiting_fc = True
                self._fc_deadline = ts + self.n_bs_timeout
                self._wft_count = 0
        return frame

    def check_timeout(self, now: float | None = None) -> str | None:
        if not self.waiting_for_fc or self._fc_deadline is None:
            return self.error
        ts = time.monotonic() if now is None else float(now)
        if ts >= self._fc_deadline:
            self._waiting_fc = False
            self._fc_deadline = None
            self.error = f"ISO-TP N_Bs timeout waiting for Flow Control ({self.n_bs_timeout:.3f}s)"
            return self.error
        return None

    def feed_flow_control(self, data: bytes, *, now: float | None = None) -> IsoTpFlowControl:
        """Apply an incoming Flow Control frame from the receiver."""
        if self.error is not None:
            raise IsoTpError(self.error)
        if not self._waiting_fc:
            return parse_flow_control(data)
        ts = time.monotonic() if now is None else float(now)
        err = self.check_timeout(now=ts)
        if err is not None:
            raise IsoTpTimeoutError(err)
        try:
            fc = parse_flow_control(data)
        except IsoTpError as exc:
            self._waiting_fc = False
            self._fc_deadline = None
            self.error = str(exc)
            raise
        if fc.status == ISOTP_FS_CTS:
            self._waiting_fc = False
            self._fc_deadline = None
            self._st_min_s = fc.st_min_s
            self._block_remaining = fc.block_size if fc.block_size > 0 else None
            self._wft_count = 0
            return fc
        if fc.status == ISOTP_FS_WAIT:
            self._wft_count += 1
            if self._wft_count > self.max_wft:
                self._waiting_fc = False
                self._fc_deadline = None
                self.error = f"ISO-TP Flow Control WAIT limit exceeded ({self.max_wft})"
                raise IsoTpError(self.error)
            self._fc_deadline = ts + self.n_bs_timeout
            return fc
        self._waiting_fc = False
        self._fc_deadline = None
        self.error = "ISO-TP receiver reported Flow Control OVERFLOW"
        raise IsoTpError(self.error)


class IsoTpChannel:
    """Synchronous ISO-TP request/response helper over arbitrary send/recv callbacks."""

    def __init__(
        self,
        config: IsoTpConfig,
        *,
        send_frame: Callable[[int, bytes, bool], None],
        recv_frame: Callable[[float], tuple[int, bytes, bool] | None],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._send_frame = send_frame
        self._recv_frame = recv_frame
        self._clock = clock
        self._sleep = sleep

    def send(self, payload: bytes) -> None:
        """Transmit an ISO-TP payload (SF or segmented FF/CF with FC handshake)."""
        cfg = self.config
        sender = IsoTpSender(
            payload,
            pad_byte=cfg.pad_byte,
            pad_length=cfg.pad_length,
            n_bs_timeout=cfg.n_bs_timeout,
            max_payload=cfg.max_payload,
            max_wft=cfg.max_wft,
        )
        while sender.has_more_frames():
            if sender.error is not None:
                raise IsoTpError(sender.error)
            now = self._clock()
            frame = sender.next_frame(now=now)
            if frame is not None:
                self._send_frame(cfg.tx_id, frame, cfg.is_extended_id)
                if sender.has_more_frames() and not sender.waiting_for_fc and sender.st_min_s > 0.0:
                    self._sleep(sender.st_min_s)
                continue
            err = sender.check_timeout(now=now)
            if err is not None:
                raise IsoTpTimeoutError(err)
            remaining = max(0.001, min(0.05, (sender.fc_deadline or now) - now))
            incoming = self._recv_frame(remaining)
            if incoming is None:
                continue
            arb_id, data, is_ext = incoming
            if arb_id != cfg.rx_id or bool(is_ext) != cfg.is_extended_id:
                continue
            if data and ((data[0] >> 4) & 0x0F) == ISOTP_PCI_FC:
                now_fc = self._clock()
                err = sender.check_timeout(now=now_fc)
                if err is not None:
                    raise IsoTpTimeoutError(err)
                sender.feed_flow_control(data, now=now_fc)

    def receive(self, *, timeout_s: float = 1.0) -> bytes:
        """Receive one complete ISO-TP message, sending Flow Control frames as required."""
        cfg = self.config
        rx = IsoTpReceiver(
            block_size=cfg.block_size,
            st_min=cfg.st_min,
            pad_byte=cfg.pad_byte,
            pad_length=cfg.pad_length,
            n_cr_timeout=cfg.n_cr_timeout,
            max_payload=cfg.max_payload,
        )
        deadline = self._clock() + max(0.001, float(timeout_s))
        while True:
            now = self._clock()
            err = rx.check_timeout(now)
            if err is not None:
                raise IsoTpTimeoutError(err)
            remaining = deadline - now
            if remaining <= 0.0:
                raise IsoTpTimeoutError(
                    f"ISO-TP response timeout after {timeout_s:.3f}s on 0x{cfg.rx_id:X}"
                )
            incoming = self._recv_frame(min(0.05, remaining))
            if incoming is None:
                continue
            arb_id, data, is_ext = incoming
            if arb_id != cfg.rx_id or bool(is_ext) != cfg.is_extended_id:
                continue
            now_rx = self._clock()
            err = rx.check_timeout(now_rx)
            if err is not None:
                raise IsoTpTimeoutError(err)
            res = rx.feed(data, arbitration_id=arb_id, now=now_rx)
            if res.need_flow_control and res.flow_control_frame is not None:
                self._send_frame(cfg.tx_id, res.flow_control_frame, cfg.is_extended_id)
            if res.error is not None:
                raise IsoTpError(res.error)
            if res.complete and res.payload is not None:
                return res.payload

    def drain_rx(self, *, max_frames: int = 4096, max_time_s: float = 0.025) -> int:
        """Discard stale queued frames prior to issuing a fresh request."""
        drained = 0
        limit = max(0, int(max_frames))
        deadline = self._clock() + max(0.0, float(max_time_s)) if max_time_s > 0.0 else None
        for _ in range(limit):
            if self._recv_frame(0.0) is None:
                break
            drained += 1
            if deadline is not None and self._clock() >= deadline:
                break
        return drained

    def request(self, payload: bytes, *, timeout_s: float = 1.0) -> bytes:
        """Send an ISO-TP request payload and return the reassembled response payload."""
        self.drain_rx()
        self.send(payload)
        return self.receive(timeout_s=timeout_s)
