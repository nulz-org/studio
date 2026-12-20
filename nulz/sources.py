"""Background CAN transport, PCAN, and synthetic demo telemetry sources."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import queue
import threading
import time
from typing import Callable, Literal

from nulz.model import (
    DEFAULT_BITRATE,
    DemoGenerator,
    FrameRecord,
    SnapshotRecord,
)
from nulz.raw_log import BusRecording
from nulz.transport.base import TransportConfig, TransportError
from nulz.transport.isotp import (
    IsoTpReceiver,
    encode_flow_control,
)

# Maximum ready frames drained per blocking recv() turn in the CAN reader.
PCAN_RECV_BURST = 256
# Transient PCAN-Basic status errors that should not tear down an active session.
_TRANSIENT_PCAN_MARKERS = (
    "QOVERRUN",
    "OVERRUN",
    "BUSLIGHT",
    "BUSHEAVY",
    "BUSPASSIVE",
    "QXMTFULL",
    "XMTFULL",
    "QRCVEMPTY",
    "BUSWARNING",
)
_MAX_CONSECUTIVE_TRANSIENT_ERRORS = 50


def _is_transient_pcan_error(error: Exception) -> bool:
    text = str(error).upper()
    return any(marker in text for marker in _TRANSIENT_PCAN_MARKERS)


# The application owns one active hardware CAN session, including async cleanup.
_PCAN_SESSION = threading.Lock()
CALIBRATION_REQUEST_ID = 0x7E0
CALIBRATION_RESPONSE_ID = 0x7E8
CALIBRATION_REQUEST = bytes.fromhex("02 09 04 00 00 00 00 00")
UDS_SWVER_REQUEST = bytes.fromhex("03 22 F1 89 00 00 00 00")
UDS_VIN_REQUEST = bytes.fromhex("03 22 F1 90 00 00 00 00")
CALIBRATION_FLOW_CONTROL = encode_flow_control()
CALIBRATION_PHASE_TIMEOUT = 0.5
CALIBRATION_TIMEOUT = 1.5
IDENTIFY_ECU = "identify-ecu"


@dataclass(frozen=True)
class SourceStatus:
    state: str
    detail: str
    at: float | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ControlStatus:
    state: str
    detail: str
    command: str | None = None
    request_id: int | None = None
    frame_index: int = 0
    sent_at: float | None = None


@dataclass(frozen=True)
class EcuIdentity:
    run: int | None
    calibration_ids: tuple[str, ...] = ()
    request_id: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class SourceGate:
    """Controller-owned immutable fence sampled by workers before I/O."""

    generation: int = 0
    stop_requested: bool = False
    producer_run: int | None = None
    lease_id: int | None = None
    lease_expires_at: float | None = None
    page_tx_id: int | None = None


class GateHolder:
    """Single-writer atomic reference to a frozen gate value."""

    __slots__ = ("value",)

    def __init__(self, initial) -> None:
        self.value = initial

    def update(self, value) -> None:
        self.value = value


class _FallbackToNextProbe(Exception):
    """Signal that the current ECU identity probe should advance to the next standard request."""

    def __init__(self, reason: str, *, target_mode: str | None = None) -> None:
        super().__init__(reason)
        self.target_mode = target_mode


def _decode_uds_ascii(raw: bytes, expected_did: bytes, label: str) -> tuple[str, ...]:
    if len(raw) < 3 or raw[0] != 0x62 or raw[1:3] != expected_did:
        raise ValueError(f"ECU returned unexpected UDS {label} response")
    payload = raw[3:].rstrip(b"\x00 ")
    text = "".join(chr(b) for b in payload if 0x20 <= b < 0x7F).strip()
    if len(text) < 3:
        raise ValueError(f"ECU returned invalid UDS {label} payload")
    return (text,)


class CalibrationRead:
    """Read ECU identification via standard OBD-II 09 04 or UDS 0x22 F189 / F190."""

    def __init__(
        self,
        run: int | None,
        deadline: float,
        *,
        request_id: int | None = None,
        fallback_deadline: float | None = None,
    ) -> None:
        self.run = run
        self.deadline = deadline
        self.fallback_deadline = fallback_deadline
        self.request_id = request_id
        self.mode = "obd09"
        self._isotp = IsoTpReceiver(require_exact_dlc=False, max_payload=4095)
        self.reasons: list[str] = []

    @property
    def length(self) -> int:
        return self._isotp.expected_len or 0

    @length.setter
    def length(self, value: int) -> None:
        self._isotp.expected_len = value if value else None

    @property
    def payload(self) -> bytearray:
        return self._isotp.payload

    @property
    def sequence(self) -> int:
        return self._isotp.next_seq

    @sequence.setter
    def sequence(self, value: int) -> None:
        self._isotp.next_seq = value

    def failure_prefix(self) -> str:
        return "; ".join(self.reasons)

    def probe_label(self, mode: str | None = None) -> str:
        cur = self.mode if mode is None else mode
        return {
            "obd09": "OBD 09 04",
            "uds_f189": "UDS 0x22 F189",
            "uds_f190": "UDS 0x22 F190",
        }.get(cur, cur)

    def switch_to_next(
        self,
        now: float,
        reason: str,
        *,
        target_mode: str | None = None,
    ) -> bytes | None:
        if reason:
            self.reasons.append(reason)
        self._isotp.reset()
        next_mode = target_mode
        if next_mode is None:
            if self.mode == "obd09":
                next_mode = "uds_f189"
            elif self.mode == "uds_f189":
                next_mode = "uds_f190"
        if next_mode == "uds_f189":
            self.mode = "uds_f189"
            self.fallback_deadline = now + CALIBRATION_PHASE_TIMEOUT
            self.deadline = max(self.deadline, now + CALIBRATION_TIMEOUT)
            return UDS_SWVER_REQUEST
        if next_mode == "uds_f190":
            self.mode = "uds_f190"
            self.fallback_deadline = None
            self.deadline = max(self.deadline, now + CALIBRATION_PHASE_TIMEOUT)
            return UDS_VIN_REQUEST
        return None

    def _feed_isotp(self, data: bytes) -> tuple[bool, bytes | None]:
        res = self._isotp.feed(data)
        if res.error is not None:
            if "sequence" in res.error.lower():
                raise ValueError("invalid calibration response sequence")
            raise ValueError(res.error)
        if res.need_flow_control:
            return True, None
        if res.complete and res.payload is not None:
            return False, res.payload
        return False, None

    def receive(self, data: bytes) -> tuple[bool, tuple[str, ...] | None]:
        """Return ``(flow_control_needed, completed_ids)``."""
        if len(data) < 2:
            raise ValueError("invalid calibration response length")
        if self.mode == "uds_f189":
            return self._receive_uds(data, b"\xF1\x89", "F189", fallback_next="uds_f190")
        if self.mode == "uds_f190":
            return self._receive_uds(data, b"\xF1\x90", "F190", fallback_next=None)
        if not self.length:
            pci_type = data[0] >> 4
            pci_len = data[0] & 0x0F
            if (
                pci_type == 0
                and 3 <= pci_len <= 7
                and len(data) >= 4
                and data[1] == 0x7F
                and data[2] == 0x09
            ):
                raise _FallbackToNextProbe(f"OBD 09 04 NRC 0x{data[3]:02X}")
            if pci_type == 1 and len(data) >= 5:
                length = ((data[0] & 0x0F) << 8) | data[1]
                count = data[4]
                if data[2:4] != b"\x49\x04" or not count or length != 3 + 16 * count:
                    raise _FallbackToNextProbe("ECU did not return OBD 09 04 calibration IDs")
            else:
                raise _FallbackToNextProbe("ECU did not return OBD 09 04 calibration IDs")
        flow, assembled = self._feed_isotp(data)
        if assembled is None:
            return flow, None
        return False, tuple(
            assembled[offset : offset + 16].rstrip(b"\x00 ").decode("ascii", "replace")
            for offset in range(3, len(assembled), 16)
            if assembled[offset : offset + 16].rstrip(b"\x00 ")
        )

    def _receive_uds(
        self,
        data: bytes,
        expected_did: bytes,
        label: str,
        *,
        fallback_next: str | None,
    ) -> tuple[bool, tuple[str, ...] | None]:
        if not self.length:
            pci_type = data[0] >> 4
            if pci_type == 0:
                pci_len = data[0] & 0x0F
                if 3 <= pci_len <= 7 and len(data) >= 4 and data[1] == 0x7F and data[2] == 0x22:
                    msg = f"UDS 0x22 {label} NRC 0x{data[3]:02X}"
                    if fallback_next is not None:
                        raise _FallbackToNextProbe(msg, target_mode=fallback_next)
                    raise ValueError(msg)
                if 3 <= pci_len <= 7 and len(data) >= 4 and data[1] == 0x62:
                    _flow, assembled = self._feed_isotp(data)
                    assert assembled is not None
                    return False, _decode_uds_ascii(assembled, expected_did, label)
                if fallback_next is not None:
                    raise _FallbackToNextProbe(
                        f"unexpected UDS {label} response",
                        target_mode=fallback_next,
                    )
                raise ValueError(f"ECU did not return UDS {label} identity")
            if pci_type == 1:
                if len(data) < 5 or data[2] != 0x62 or data[3:5] != expected_did:
                    if fallback_next is not None:
                        raise _FallbackToNextProbe(
                            f"unexpected UDS {label} first frame",
                            target_mode=fallback_next,
                        )
                    raise ValueError(f"ECU did not return UDS {label} identity")
                flow, _assembled = self._feed_isotp(data)
                return flow, None
            if fallback_next is not None:
                raise _FallbackToNextProbe(
                    f"unexpected UDS {label} PCI",
                    target_mode=fallback_next,
                )
            raise ValueError(f"ECU did not return UDS {label} identity")
        flow, assembled = self._feed_isotp(data)
        if assembled is None:
            return flow, None
        return False, _decode_uds_ascii(assembled, expected_did, label)


@dataclass(frozen=True)
class ControlRequest:
    command: str
    can_id: int
    payload: bytes
    spacing: float = 0.0
    identity_run: int | None = None
    identity_valid: threading.Event | None = None
    request_id: int | None = None
    frame_index: int = 0
    lease_id: int | None = None
    final: bool = False
    is_extended_id: bool = False
    is_remote_frame: bool = False


TrySubmit = Literal["accepted", "busy", "full", "closed"]


class ControlMailbox:
    """Bounded control-frame queue accounting for one worker-held paced frame."""

    def __init__(self, capacity: int = 32) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self.maxsize = capacity
        self._lock = threading.Lock()
        self._items: deque[ControlRequest] = deque()
        self._has_items = False
        self._held = False
        self._closed = False

    def has_pending(self) -> bool:
        """Fast lock-free check for queued requests."""
        return self._has_items

    def qsize(self) -> int:
        with self._lock:
            return len(self._items) + (1 if self._held else 0)

    def empty(self) -> bool:
        with self._lock:
            return not self._items and not self._held

    def put_nowait(self, request: ControlRequest) -> None:
        result = self.try_submit_batch((request,))
        if result != "accepted":
            raise queue.Full

    def get_nowait(self) -> ControlRequest:
        with self._lock:
            if not self._items:
                raise queue.Empty
            item = self._items.popleft()
            self._has_items = bool(self._items)
            return item

    def try_submit_batch(
        self,
        batch: tuple[ControlRequest, ...],
        *,
        before_publish: Callable[[], None] | None = None,
    ) -> TrySubmit:
        if not self._lock.acquire(blocking=False):
            return "busy"
        try:
            if self._closed:
                return "closed"
            used = len(self._items) + (1 if self._held else 0)
            if used + len(batch) > self.maxsize:
                return "full"
            if before_publish is not None:
                before_publish()
            self._items.extend(batch)
            self._has_items = bool(self._items)
            return "accepted"
        finally:
            self._lock.release()

    def pop_for_send(self) -> ControlRequest | None:
        with self._lock:
            if not self._items:
                self._has_items = False
                return None
            self._held = True
            item = self._items.popleft()
            self._has_items = bool(self._items)
            return item

    def release_held(self) -> None:
        with self._lock:
            self._held = False

    def cancel_request(self, request_id: int | None) -> list[ControlRequest]:
        if request_id is None:
            return []
        cancelled: list[ControlRequest] = []
        with self._lock:
            kept: deque[ControlRequest] = deque()
            while self._items:
                item = self._items.popleft()
                if item.request_id == request_id:
                    cancelled.append(item)
                else:
                    kept.append(item)
            self._items = kept
            self._has_items = bool(self._items)
        return cancelled

    def close_and_drain(self) -> list[ControlRequest]:
        with self._lock:
            self._closed = True
            self._held = False
            drained = list(self._items)
            self._items.clear()
            self._has_items = False
            return drained


class ControlPacing:
    """Tracks inter-frame transmit spacing and pending ECU identification reads."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.pending: ControlRequest | None = None
        self.last_sent: float | None = None
        self.calibration_read: CalibrationRead | None = None

    def wait(self, limit: float) -> float:
        if self.pending is None or self.last_sent is None:
            return limit
        due = self.last_sent + self.pending.spacing - self.clock()
        return max(0.0, min(limit, due))


@dataclass(frozen=True)
class PcanConfiguration:
    channel: str = "PCAN_USBBUS1"
    bitrate: int = DEFAULT_BITRATE
    listen_only: bool = False
    reset_channel: bool = False
    provider_id: str = "python-can"
    interface: str = "pcan"
    protocol: str = ""
    options: dict = field(default_factory=dict, hash=False)


def _reset_pcan_channel(channel: str) -> None:
    """Release a PCAN-Basic channel before opening it again."""
    from can.interfaces.pcan.basic import PCANBasic, PCAN_CHANNEL_NAMES

    normalized = channel.strip().upper()
    try:
        handle = PCAN_CHANNEL_NAMES[normalized]
    except KeyError as error:
        raise ValueError(f"unknown PCAN channel: {channel}") from error
    PCANBasic().Uninitialize(handle)


def _check_pcan_driver() -> None:
    """Load the PCAN-Basic library without changing channel state."""
    from can.interfaces.pcan.basic import PCANBasic

    PCANBasic()


def _cancel_remaining(requests, request_id, emit, reason: str) -> None:
    if request_id is None or not isinstance(requests, ControlMailbox):
        return
    for item in requests.cancel_request(request_id):
        emit(
            ControlStatus(
                "cancelled",
                reason,
                item.command,
                request_id=item.request_id,
                frame_index=item.frame_index,
            )
        )


def _gate_rejects_request(request: ControlRequest, gate_holder: GateHolder | None, now: float) -> str | None:
    if gate_holder is None:
        return None
    gate = gate_holder.value
    if gate.stop_requested:
        return "source is stopping"
    if request.lease_id is not None:
        if gate.lease_id != request.lease_id:
            return "ECU identity lease was revoked"
        if request.identity_run is not None and gate.producer_run != request.identity_run:
            return "ECU producer run changed"
        if request.request_id is not None and gate.page_tx_id != request.request_id:
            return "transaction was superseded or cancelled"
        if gate.lease_expires_at is not None and now > gate.lease_expires_at:
            return "ECU identity lease expired"
    return None


def _send_control_requests(
    bus,
    can_module,
    config,
    requests,
    emit,
    pacing: ControlPacing | None = None,
    gate_holder: GateHolder | None = None,
    tx_observer=None,
) -> None:
    """Send queued control/TX frames in order respecting spacing and listen-only safety."""
    if requests is None:
        return
    if pacing is None:
        pacing = ControlPacing()
    is_mailbox = isinstance(requests, ControlMailbox)
    if pacing.pending is None and is_mailbox and not requests.has_pending():
        return
    while True:
        request = pacing.pending
        if request is None:
            if is_mailbox:
                request = requests.pop_for_send()
                if request is None:
                    return
            else:
                try:
                    request = requests.get_nowait()
                except queue.Empty:
                    return
        now = pacing.clock()
        if pacing.last_sent is not None and now - pacing.last_sent < request.spacing:
            pacing.pending = request
            return
        pacing.pending = None
        try:
            if config.listen_only:
                emit(
                    ControlStatus(
                        "error",
                        "bus transmit requires an active/ACK connection",
                        request.command,
                        request_id=request.request_id,
                        frame_index=request.frame_index,
                    )
                )
                _cancel_remaining(
                    requests,
                    request.request_id,
                    emit,
                    "cancelled after listen-only rejection",
                )
                continue
            gate_reason = _gate_rejects_request(request, gate_holder, now)
            if gate_reason is not None:
                emit(
                    ControlStatus(
                        "cancelled",
                        gate_reason,
                        request.command,
                        request_id=request.request_id,
                        frame_index=request.frame_index,
                    )
                )
                _cancel_remaining(requests, request.request_id, emit, gate_reason)
                continue
            if request.identity_valid is not None and not request.identity_valid.is_set():
                emit(
                    ControlStatus(
                        "error",
                        "ECU identity was lost",
                        request.command,
                        request_id=request.request_id,
                        frame_index=request.frame_index,
                    )
                )
                _cancel_remaining(
                    requests,
                    request.request_id,
                    emit,
                    "ECU identity was lost",
                )
                continue
            if request.command == IDENTIFY_ECU:
                pacing.calibration_read = None
            try:
                message = can_module.Message(
                    arbitration_id=request.can_id,
                    data=request.payload,
                    is_extended_id=request.is_extended_id,
                    is_remote_frame=request.is_remote_frame,
                )
                bus.send(message, timeout=0.1)
                sent_at = pacing.clock()
                pacing.last_sent = sent_at
                if tx_observer is not None:
                    try:
                        tx_observer(request, sent_at)
                    except Exception:
                        pass
            except Exception as error:
                if request.command == IDENTIFY_ECU:
                    emit(
                        EcuIdentity(
                            request.identity_run,
                            request_id=request.request_id,
                            reason=f"send failed: {error}",
                        )
                    )
                emit(
                    ControlStatus(
                        "error",
                        f"CAN TX {request.command.upper()} failed: {error}",
                        request.command,
                        request_id=request.request_id,
                        frame_index=request.frame_index,
                    )
                )
                _cancel_remaining(
                    requests,
                    request.request_id,
                    emit,
                    f"cancelled after frame {request.frame_index} send failure",
                )
                continue
            if request.command == IDENTIFY_ECU:
                pacing.calibration_read = CalibrationRead(
                    request.identity_run,
                    sent_at + CALIBRATION_TIMEOUT,
                    request_id=request.request_id,
                    fallback_deadline=sent_at + CALIBRATION_PHASE_TIMEOUT,
                )
                continue
            can_fmt = (
                f"0x{request.can_id:08X}"
                if request.is_extended_id
                else f"0x{request.can_id:03X}"
            )
            detail = (
                f"raw TX sent on {can_fmt}"
                if request.command == "raw_tx"
                else f"CAN TX {request.command.upper()} sent on {can_fmt}"
            )
            emit(
                ControlStatus(
                    "sent",
                    detail,
                    request.command,
                    request_id=request.request_id,
                    frame_index=request.frame_index,
                    sent_at=sent_at,
                )
            )
        finally:
            if is_mailbox:
                requests.release_held()


def _read_calibration(bus, can_module, frame: FrameRecord | None, emit, pacing: ControlPacing) -> None:
    read = pacing.calibration_read
    if read is None:
        return
    now = pacing.clock()
    if now >= read.deadline:
        pacing.calibration_read = None
        prefix = read.failure_prefix()
        emit(
            EcuIdentity(
                read.run,
                request_id=read.request_id,
                reason=f"timeout ({prefix})" if prefix else "timeout",
            )
        )
        return
    if (
        read.mode in ("obd09", "uds_f189")
        and not read.length
        and read.fallback_deadline is not None
        and now >= read.fallback_deadline
    ):
        timeout_label = f"{read.probe_label()} timeout"
        payload = read.switch_to_next(now, timeout_label)
        if payload is None:
            pacing.calibration_read = None
            emit(
                EcuIdentity(
                    read.run,
                    request_id=read.request_id,
                    reason=read.failure_prefix() or "timeout",
                )
            )
            return
        next_label = read.probe_label()
        try:
            bus.send(
                can_module.Message(
                    arbitration_id=CALIBRATION_REQUEST_ID,
                    data=payload,
                    is_extended_id=False,
                ),
                timeout=0.1,
            )
        except Exception as error:
            pacing.calibration_read = None
            emit(
                EcuIdentity(
                    read.run,
                    request_id=read.request_id,
                    reason=f"{next_label} fallback send failed: {error}",
                )
            )
        return
    if (
        frame is None
        or frame.arbitration_id != CALIBRATION_RESPONSE_ID
        or frame.is_extended_id
        or frame.is_error_frame
        or frame.is_remote_frame
    ):
        return
    reason = None
    try:
        flow, ids = read.receive(frame.data)
        if flow:
            bus.send(
                can_module.Message(
                    arbitration_id=CALIBRATION_REQUEST_ID,
                    data=CALIBRATION_FLOW_CONTROL,
                    is_extended_id=False,
                ),
                timeout=0.1,
            )
    except _FallbackToNextProbe as fallback:
        payload = read.switch_to_next(
            now, str(fallback), target_mode=fallback.target_mode
        )
        if payload is None:
            ids = ()
            reason = read.failure_prefix() or str(fallback)
        else:
            next_label = read.probe_label()
            try:
                bus.send(
                    can_module.Message(
                        arbitration_id=CALIBRATION_REQUEST_ID,
                        data=payload,
                        is_extended_id=False,
                    ),
                    timeout=0.1,
                )
                return
            except Exception as error:
                ids = ()
                prefix = read.failure_prefix()
                reason = (
                    f"{prefix}; {next_label} send failed: {error}"
                    if prefix
                    else f"{next_label} send failed: {error}"
                )
    except (ValueError, can_module.CanError, TransportError, OSError) as error:
        ids = ()
        prefix = read.failure_prefix()
        reason = f"{prefix}; {error}" if prefix else str(error)
    if ids is not None:
        pacing.calibration_read = None
        emit(
            EcuIdentity(
                read.run,
                ids,
                request_id=read.request_id,
                reason=reason,
            )
        )


def _cancel_queued_on_exit(requests, emit, reason: str) -> None:
    if requests is None or not isinstance(requests, ControlMailbox):
        return
    for item in requests.close_and_drain():
        emit(
            ControlStatus(
                "cancelled",
                reason,
                item.command,
                request_id=item.request_id,
                frame_index=item.frame_index,
            )
        )


def run_pcan(
    config,
    stop_event: threading.Event,
    emit,
    control_requests=None,
    capture=None,
    gate_holder: GateHolder | None = None,
    *,
    registry=None,
) -> None:
    """Serialize CAN adapter open, receive, and complete cleanup across reconnects."""
    if stop_event.is_set():
        _cancel_queued_on_exit(control_requests, emit, "CAN connection cancelled")
        emit(SourceStatus("stopped", "CAN connection cancelled", at=time.monotonic()))
        return
    if not _PCAN_SESSION.acquire(blocking=False):
        emit(
            SourceStatus(
                "connecting",
                "waiting for previous CAN source to close",
                at=time.monotonic(),
            )
        )
        while not stop_event.is_set():
            if _PCAN_SESSION.acquire(timeout=0.1):
                break
        else:
            _cancel_queued_on_exit(control_requests, emit, "CAN connection cancelled")
            emit(SourceStatus("stopped", "CAN connection cancelled", at=time.monotonic()))
            return
    try:
        if stop_event.is_set():
            _cancel_queued_on_exit(control_requests, emit, "CAN connection cancelled")
            emit(SourceStatus("stopped", "CAN connection cancelled", at=time.monotonic()))
            return
        prov_id = getattr(config, "provider_id", "python-can")
        iface = getattr(config, "interface", "pcan")
        if prov_id == "python-can" and iface == "pcan":
            _run_pcan(config, stop_event, emit, control_requests, capture, gate_holder)
        else:
            _run_transport(
                config,
                stop_event,
                emit,
                control_requests,
                capture,
                gate_holder,
                registry=registry,
            )
    finally:
        _PCAN_SESSION.release()


class _TransportBusShim:
    """Adapt a CAN ``TransportConnection`` to the send() contract used by control helpers."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def send(self, message, timeout: float = 0.1) -> None:
        self._conn.send_frame(
            int(message.arbitration_id),
            bytes(message.data),
            is_extended_id=bool(getattr(message, "is_extended_id", False)),
            is_remote_frame=bool(getattr(message, "is_remote_frame", False)),
            timeout_s=timeout,
        )


class _SimpleCanModuleShim:
    class CanError(Exception):
        pass

    @dataclass
    class Message:
        arbitration_id: int
        data: bytes
        is_extended_id: bool = False
        is_remote_frame: bool = False


def run_transport(
    config,
    stop_event: threading.Event,
    emit,
    control_requests=None,
    capture=None,
    gate_holder: GateHolder | None = None,
    *,
    registry=None,
) -> None:
    """Run any CAN-capable TransportProvider under the serialized session lock."""
    if stop_event.is_set():
        _cancel_queued_on_exit(control_requests, emit, "Transport connection cancelled")
        emit(SourceStatus("stopped", "Transport connection cancelled", at=time.monotonic()))
        return
    if not _PCAN_SESSION.acquire(blocking=False):
        emit(
            SourceStatus(
                "connecting",
                "waiting for previous transport to close",
                at=time.monotonic(),
            )
        )
        while not stop_event.is_set():
            if _PCAN_SESSION.acquire(timeout=0.1):
                break
        else:
            _cancel_queued_on_exit(control_requests, emit, "Transport connection cancelled")
            emit(SourceStatus("stopped", "Transport connection cancelled", at=time.monotonic()))
            return
    try:
        if stop_event.is_set():
            _cancel_queued_on_exit(control_requests, emit, "Transport connection cancelled")
            emit(SourceStatus("stopped", "Transport connection cancelled", at=time.monotonic()))
            return
        _run_transport(
            config,
            stop_event,
            emit,
            control_requests,
            capture,
            gate_holder,
            registry=registry,
        )
    finally:
        _PCAN_SESSION.release()


def _run_transport(
    config,
    stop_event: threading.Event,
    emit,
    control_requests,
    capture=None,
    gate_holder: GateHolder | None = None,
    *,
    registry=None,
) -> None:
    """Read/write CAN frames through any registered CAN ``TransportProvider``."""
    from nulz.transport import default_transport_registry

    reg = registry if registry is not None else default_transport_registry()
    prov_id = str(getattr(config, "provider_id", "python-can") or "python-can")
    iface = str(getattr(config, "interface", "pcan") or "pcan")
    proto = str(getattr(config, "protocol", "") or iface)
    try:
        prov = reg.get(prov_id)
    except KeyError as error:
        _cancel_queued_on_exit(
            control_requests, emit, f"{prov_id}/{iface} initialization failed: {error}"
        )
        emit(
            SourceStatus(
                "error",
                f"{prov_id}/{iface} initialization failed: {error}",
                at=time.monotonic(),
            )
        )
        return
    live_ifaces = prov.live_can_interfaces()
    iface_low = iface.strip().lower()
    proto_low = proto.strip().lower()
    if not prov.capabilities.can_frames or not live_ifaces:
        msg = f"{prov_id}/{iface} does not support live raw CAN streaming"
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(SourceStatus("error", msg, at=time.monotonic()))
        return
    if prov.provider_id != "python-can" and (
        iface_low not in live_ifaces
        or (proto_low not in ("", "can") and proto_low not in live_ifaces)
    ):
        msg = (
            f"{prov_id}/{iface} (protocol={proto_low or iface_low}) "
            "does not support live raw CAN streaming"
        )
        _cancel_queued_on_exit(control_requests, emit, msg)
        emit(SourceStatus("error", msg, at=time.monotonic()))
        return

    tcfg = TransportConfig(
        provider_id=prov_id,
        interface=iface,
        channel=str(config.channel),
        bitrate=int(config.bitrate),
        listen_only=bool(config.listen_only),
        reset_channel=bool(getattr(config, "reset_channel", False)),
        protocol=proto,
        options=dict(getattr(config, "options", {}) or {}),
    )
    try:
        conn = reg.open(tcfg)
    except Exception as error:
        _cancel_queued_on_exit(
            control_requests, emit, f"{prov_id}/{iface} initialization failed: {error}"
        )
        emit(
            SourceStatus(
                "error",
                f"{prov_id}/{iface} initialization failed: {error}",
                at=time.monotonic(),
            )
        )
        return

    mode = "listen-only" if config.listen_only else "active/ACK"
    terminal_error = None
    consecutive_transient = 0
    pacing = ControlPacing()
    bus_shim = _TransportBusShim(conn)
    can_shim = _SimpleCanModuleShim
    capture_owner = getattr(capture, "__self__", None)
    direct_bus_recording = (
        capture_owner
        if isinstance(capture_owner, BusRecording)
        and getattr(capture, "__func__", None) is BusRecording.capture
        else None
    )
    capture_accepts_stamp = bool(getattr(capture, "accepts_stamp", False))
    post_frames = getattr(emit, "post_frames", None)
    tx_observer = getattr(capture, "record_tx", None)
    is_mailbox = isinstance(control_requests, ControlMailbox)
    monotonic = time.monotonic
    batch: list[FrameRecord] = []
    try:
        emit(
            SourceStatus(
                "connected",
                f"{prov_id}:{iface}:{config.channel}, {config.bitrate} bit/s, {mode}",
                at=monotonic(),
            )
        )
        while not stop_event.is_set():
            _send_control_requests(
                bus_shim,
                can_shim,
                config,
                control_requests,
                emit,
                pacing,
                gate_holder=gate_holder,
                tx_observer=tx_observer,
            )
            wait_s = pacing.wait(0.1)
            if wait_s <= 0.0 and not getattr(conn, "supports_nonblocking_burst_drain", True):
                continue
            try:
                frame = conn.recv_frame(timeout_s=wait_s)
                consecutive_transient = 0
            except Exception as error:
                if conn.is_transient_error(error):
                    consecutive_transient += 1
                    if consecutive_transient < _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                        continue
                terminal_error = f"{prov_id}/{iface} receive failed: {error}"
                break
            if frame is None:
                if pacing.calibration_read is not None:
                    _read_calibration(bus_shim, can_shim, None, emit, pacing)
                continue
            burst_count = 0
            while frame is not None:
                if pacing.calibration_read is not None:
                    if batch and post_frames is not None:
                        post_frames(batch)
                        batch.clear()
                    _read_calibration(bus_shim, can_shim, frame, emit, pacing)
                if direct_bus_recording is not None:
                    if direct_bus_recording.clock is not None:
                        frame = direct_bus_recording.capture(frame, stamp=True)
                elif capture is not None:
                    if capture_accepts_stamp:
                        frame = capture(frame, stamp=True)
                    else:
                        frame = capture(frame)
                if post_frames is not None:
                    batch.append(frame)
                else:
                    emit(frame)
                burst_count += 1
                if burst_count >= PCAN_RECV_BURST or stop_event.is_set():
                    break
                if pacing.pending is not None:
                    break
                if is_mailbox:
                    if control_requests.has_pending():
                        break
                elif control_requests is not None and not control_requests.empty():
                    break
                if not getattr(conn, "supports_nonblocking_burst_drain", True):
                    break
                try:
                    frame = conn.recv_frame(timeout_s=0.0)
                    consecutive_transient = 0
                except Exception as error:
                    if conn.is_transient_error(error):
                        consecutive_transient += 1
                        if consecutive_transient < _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                            frame = None
                            break
                    terminal_error = f"{prov_id}/{iface} receive failed: {error}"
                    frame = None
                    break
            if batch and post_frames is not None:
                post_frames(batch)
                batch.clear()
            if terminal_error is not None:
                break
    finally:
        if pacing.pending is not None:
            emit(
                ControlStatus(
                    "cancelled",
                    f"{prov_id}/{iface} channel closed",
                    pacing.pending.command,
                    request_id=pacing.pending.request_id,
                    frame_index=pacing.pending.frame_index,
                )
            )
            pacing.pending = None
        _cancel_queued_on_exit(
            control_requests, emit, f"{prov_id}/{iface} channel closed"
        )
        try:
            conn.close()
        except Exception as error:
            detail = f"close failed: {error}"
            terminal_error = f"{terminal_error}; {detail}" if terminal_error else detail
        if terminal_error:
            emit(SourceStatus("error", terminal_error, at=time.monotonic()))
        else:
            emit(
                SourceStatus(
                    "stopped",
                    f"{prov_id}/{iface} channel closed",
                    at=time.monotonic(),
                )
            )


def _run_pcan(
    config,
    stop_event: threading.Event,
    emit,
    control_requests,
    capture=None,
    gate_holder: GateHolder | None = None,
) -> None:
    """Read CAN frames through python-can's PCAN-Basic backend."""
    try:
        import can
    except ImportError:
        _cancel_queued_on_exit(control_requests, emit, "python-can is not installed")
        emit(SourceStatus("error", "python-can is not installed", at=time.monotonic()))
        return

    state = can.BusState.PASSIVE if config.listen_only else can.BusState.ACTIVE
    try:
        if config.reset_channel:
            _reset_pcan_channel(config.channel)
        bus = can.Bus(
            interface="pcan",
            channel=config.channel,
            bitrate=config.bitrate,
            state=state,
            can_filters=None,
            receive_own_messages=False,
            ignore_config=True,
        )
    except Exception as error:
        if config.reset_channel:
            try:
                _reset_pcan_channel(config.channel)
            except Exception:
                pass
        _cancel_queued_on_exit(
            control_requests, emit, f"PCAN initialization failed: {error}"
        )
        emit(
            SourceStatus(
                "error", f"PCAN initialization failed: {error}", at=time.monotonic()
            )
        )
        return

    mode = "listen-only" if config.listen_only else "active/ACK"
    terminal_error = None
    consecutive_transient = 0
    pacing = ControlPacing()
    capture_owner = getattr(capture, "__self__", None)
    direct_bus_recording = (
        capture_owner
        if isinstance(capture_owner, BusRecording)
        and getattr(capture, "__func__", None) is BusRecording.capture
        else None
    )
    capture_accepts_stamp = bool(getattr(capture, "accepts_stamp", False))
    post_frames = getattr(emit, "post_frames", None)
    tx_observer = getattr(capture, "record_tx", None)
    is_mailbox = isinstance(control_requests, ControlMailbox)
    monotonic = time.monotonic
    batch: list[FrameRecord] = []
    try:
        emit(
            SourceStatus(
                "connected",
                f"{config.channel}, {config.bitrate} bit/s, {mode}",
                at=monotonic(),
            )
        )
        recv_bus = getattr(bus, "recv", None)
        while not stop_event.is_set():
            _send_control_requests(
                bus,
                can,
                config,
                control_requests,
                emit,
                pacing,
                gate_holder=gate_holder,
                tx_observer=tx_observer,
            )
            try:
                message = recv_bus(timeout=pacing.wait(0.1))
                consecutive_transient = 0
            except Exception as error:
                if _is_transient_pcan_error(error):
                    consecutive_transient += 1
                    if consecutive_transient < _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                        continue
                terminal_error = f"PCAN receive failed: {error}"
                break
            if message is None:
                if pacing.calibration_read is not None:
                    _read_calibration(bus, can, None, emit, pacing)
                continue
            burst_count = 0
            while message is not None:
                raw_data = message.data
                data = raw_data if type(raw_data) is bytes else bytes(raw_data)
                frame = FrameRecord(
                    arbitration_id=message.arbitration_id,
                    data=data,
                    timestamp=message.timestamp,
                    received_monotonic=monotonic(),
                    is_extended_id=message.is_extended_id,
                    is_remote_frame=message.is_remote_frame,
                    is_error_frame=message.is_error_frame,
                    dlc=getattr(message, "dlc", None),
                )
                if pacing.calibration_read is not None:
                    if batch and post_frames is not None:
                        post_frames(batch)
                        batch.clear()
                    _read_calibration(bus, can, frame, emit, pacing)
                if direct_bus_recording is not None:
                    if direct_bus_recording.clock is not None:
                        frame = direct_bus_recording.capture(frame, stamp=True)
                elif capture is not None:
                    if capture_accepts_stamp:
                        frame = capture(frame, stamp=True)
                    else:
                        frame = capture(frame)
                if post_frames is not None:
                    batch.append(frame)
                else:
                    emit(frame)
                burst_count += 1
                if burst_count >= PCAN_RECV_BURST or stop_event.is_set():
                    break
                if pacing.pending is not None:
                    break
                if is_mailbox:
                    if control_requests.has_pending():
                        break
                elif control_requests is not None and not control_requests.empty():
                    break
                try:
                    message = recv_bus(timeout=0.0)
                    consecutive_transient = 0
                except Exception as error:
                    if _is_transient_pcan_error(error):
                        consecutive_transient += 1
                        if consecutive_transient < _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                            message = None
                            break
                    terminal_error = f"PCAN receive failed: {error}"
                    message = None
                    break
            if batch and post_frames is not None:
                post_frames(batch)
                batch.clear()
            if terminal_error is not None:
                break
    finally:
        if pacing.pending is not None:
            emit(
                ControlStatus(
                    "cancelled",
                    "PCAN channel closed",
                    pacing.pending.command,
                    request_id=pacing.pending.request_id,
                    frame_index=pacing.pending.frame_index,
                )
            )
            pacing.pending = None
        _cancel_queued_on_exit(control_requests, emit, "PCAN channel closed")
        cleanup_errors = []
        try:
            bus.shutdown()
        except Exception as error:
            cleanup_errors.append(f"shutdown failed: {error}")
        if config.reset_channel:
            try:
                _reset_pcan_channel(config.channel)
            except Exception as error:
                cleanup_errors.append(f"channel release failed: {error}")
        if cleanup_errors:
            detail = "; ".join(cleanup_errors)
            terminal_error = (
                f"{terminal_error}; {detail}" if terminal_error else detail
            )
        if terminal_error:
            emit(SourceStatus("error", terminal_error, at=time.monotonic()))
        else:
            emit(SourceStatus("stopped", "PCAN channel closed", at=time.monotonic()))


def run_demo(
    stop_event: threading.Event,
    emit,
    *,
    interval_seconds: float = 0.02,
    control_requests=None,
) -> None:
    """Emit deterministic universal engine telemetry snapshots from ``DemoGenerator``."""
    generator = DemoGenerator()
    step = max(0.005, float(interval_seconds))
    started = time.monotonic()
    emit(SourceStatus("connected", "deterministic demo source", at=started))
    deadline = started
    while not stop_event.is_set():
        now = time.monotonic()
        if now < deadline:
            stop_event.wait(deadline - now)
            continue
        elapsed = max(0.0, now - started)
        snapshot = SnapshotRecord(
            timestamp=elapsed,
            values=generator.sample(elapsed),
            received_monotonic=now,
            decoded=True,
        )
        emit(snapshot)
        deadline += step
        if now - deadline > 0.25:
            deadline = now + step
    _cancel_queued_on_exit(control_requests, emit, "demo source stopped")
    emit(SourceStatus("stopped", "demo source stopped", at=time.monotonic()))
