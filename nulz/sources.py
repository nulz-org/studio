"""Background PCAN and demo sources."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import queue
import threading
import time
from typing import Callable, Literal

from tools.can_dashboard.model import (
    BASE_TICK_SECONDS,
    DEFAULT_BITRATE,
    DEFAULT_CAN_ID,
    OBSERVED_IDS,
    DemoGenerator,
    FrameRecord,
)
from tools.can_dashboard.raw_log import BusRecording
from tools.logs.can_telemetry_schema import PAGE_COMMANDS

# Maximum ready frames drained per blocking recv() turn in the PCAN reader.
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


# The application owns one PCAN source, including its asynchronous cleanup.
_PCAN_SESSION = threading.Lock()
CALIBRATION_REQUEST_ID = 0x7E0
CALIBRATION_RESPONSE_ID = 0x7E8
CALIBRATION_REQUEST = bytes.fromhex("02 09 04 00 00 00 00 00")
NISSAN_DIAG_SESSION_REQUEST = bytes.fromhex("02 10 C0 00 00 00 00 00")
NISSAN_DEFAULT_SESSION_REQUEST = bytes.fromhex("02 10 81 00 00 00 00 00")
NISSAN_CAN_ECUID_REQUEST = bytes.fromhex("02 21 10 00 00 00 00 00")
NISSAN_ECUID_REQUEST = bytes.fromhex("02 1A 81 00 00 00 00 00")
CALIBRATION_FLOW_CONTROL = bytes.fromhex("30 00 00 00 00 00 00 00")
CALIBRATION_OBD_PHASE_TIMEOUT = 0.5
CALIBRATION_TIMEOUT = 1.0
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
    run: int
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
    """Signal that the current ECU identity probe should advance to another request."""

    def __init__(self, reason: str, *, target_mode: str | None = None) -> None:
        super().__init__(reason)
        self.target_mode = target_mode


def _decode_nissan_21_10(raw: bytes) -> tuple[str, ...]:
    payload = raw[1:] if raw.startswith(b"\x10") and len(raw) >= 5 else raw
    trimmed = payload.rstrip(b"\x00 ")
    if len(trimmed) < 4 or any(byte <= 0x20 or byte >= 0x7F for byte in trimmed):
        raise ValueError("ECU returned invalid 0x21 0x10 identity")
    text = trimmed.decode("ascii")
    if len(text) == 11 and text.endswith("00000"):
        return (text[:6], text)
    return (text,)


def _decode_nissan_ecuid(raw: bytes) -> str:
    payload = raw[1:] if raw.startswith(b"\x81") and len(raw) >= 5 else raw
    trimmed = payload.rstrip(b"\x00 ")
    if len(trimmed) < 4 or any(byte <= 0x20 or byte >= 0x7F for byte in trimmed):
        raise ValueError("ECU returned invalid 0x1A 0x81 identity")
    return trimmed.decode("ascii")


class CalibrationRead:
    """Receive the engine ECU's calibration ID via OBD 09 04, Nissan CAN 21 10, or 1A 81."""

    def __init__(
        self,
        run,
        deadline,
        *,
        request_id: int | None = None,
        fallback_deadline: float | None = None,
    ):
        self.run = run
        self.deadline = deadline
        self.fallback_deadline = fallback_deadline
        self.request_id = request_id
        self.mode = "obd09"
        self.length = 0
        self.payload = bytearray()
        self.sequence = 1
        self.session_opened = False
        self.reasons: list[str] = []

    def failure_prefix(self) -> str:
        return "; ".join(self.reasons)

    def probe_label(self, mode: str | None = None) -> str:
        cur = self.mode if mode is None else mode
        return {
            "obd09": "OBD 09 04",
            "nissan10": "0x10 0xC0",
            "nissan21": "0x21 0x10",
            "nissan1a": "0x1A 0x81",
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
        self.length = 0
        self.payload.clear()
        self.sequence = 1
        next_mode = target_mode
        if next_mode is None:
            if self.mode == "obd09":
                next_mode = "nissan21"
            elif self.mode in ("nissan21", "nissan10"):
                next_mode = "nissan1a"
        if next_mode == "nissan10":
            self.mode = "nissan10"
            self.fallback_deadline = now + CALIBRATION_OBD_PHASE_TIMEOUT
            self.deadline = max(self.deadline, now + CALIBRATION_TIMEOUT)
            return NISSAN_DIAG_SESSION_REQUEST
        if next_mode == "nissan21":
            self.mode = "nissan21"
            self.fallback_deadline = now + CALIBRATION_OBD_PHASE_TIMEOUT
            self.deadline = max(self.deadline, now + CALIBRATION_TIMEOUT)
            return NISSAN_CAN_ECUID_REQUEST
        if next_mode == "nissan1a":
            self.mode = "nissan1a"
            self.fallback_deadline = None
            self.deadline = max(self.deadline, now + CALIBRATION_OBD_PHASE_TIMEOUT)
            return NISSAN_ECUID_REQUEST
        return None

    def receive(self, data):
        """Return (flow control needed, completed calibration IDs)."""
        if len(data) != 8:
            raise ValueError("invalid calibration response length")
        if self.mode == "nissan10":
            return self._receive_nissan10(data)
        if self.mode == "nissan21":
            return self._receive_nissan21(data)
        if self.mode == "nissan1a":
            return self._receive_nissan1a(data)
        if not self.length:
            pci_len = data[0] & 0x0F
            if (
                data[0] >> 4 == 0
                and 3 <= pci_len <= 7
                and data[1] == 0x7F
                and data[2] == 0x09
            ):
                raise _FallbackToNextProbe(f"OBD 09 04 NRC 0x{data[3]:02X}")
            length = (data[0] & 0x0F) << 8 | data[1]
            count = data[4]
            if (data[0] >> 4 != 1 or data[2:4] != b"\x49\x04" or not count
                    or length != 3 + 16 * count):
                raise ValueError("ECU did not return calibration IDs")
            self.length = length
            self.payload.extend(data[2:])
            return True, None
        if data[0] != (0x20 | self.sequence):
            raise ValueError("invalid calibration response sequence")
        self.sequence = (self.sequence + 1) & 0x0F
        self.payload.extend(data[1:1 + min(7, self.length - len(self.payload))])
        if len(self.payload) < self.length:
            return False, None
        return False, tuple(
            self.payload[offset:offset + 16].rstrip(b"\0").decode("ascii")
            for offset in range(3, self.length, 16)
        )

    def _receive_nissan10(self, data):
        pci_type = data[0] >> 4
        if pci_type != 0:
            raise _FallbackToNextProbe("0x10 0xC0 unexpected response", target_mode="nissan1a")
        length = data[0] & 0x0F
        if 3 <= length <= 7 and data[1] == 0x7F and data[2] == 0x10:
            raise _FallbackToNextProbe(f"0x10 0xC0 NRC 0x{data[3]:02X}", target_mode="nissan1a")
        if 1 <= length <= 7 and data[1] == 0x50:
            self.session_opened = True
            raise _FallbackToNextProbe("", target_mode="nissan21")
        raise _FallbackToNextProbe("0x10 0xC0 unexpected response", target_mode="nissan1a")

    def _receive_nissan21(self, data):
        if not self.length:
            pci_type = data[0] >> 4
            if pci_type == 0:
                length = data[0] & 0x0F
                if 3 <= length <= 7 and data[1] == 0x7F and data[2] == 0x21:
                    nrc = data[3]
                    if nrc in (0x80, 0x7F) and not self.session_opened:
                        raise _FallbackToNextProbe(
                            f"0x21 0x10 NRC 0x{nrc:02X}",
                            target_mode="nissan10",
                        )
                    raise _FallbackToNextProbe(
                        f"0x21 0x10 NRC 0x{nrc:02X}",
                        target_mode="nissan1a",
                    )
                if 2 <= length <= 7 and data[1] == 0x61:
                    return False, _decode_nissan_21_10(bytes(data[2:1 + length]))
                raise ValueError("ECU did not return calibration IDs")
            if pci_type == 1:
                length = ((data[0] & 0x0F) << 8) | data[1]
                if data[2] != 0x61 or length < 2 or length > 64:
                    raise ValueError("ECU did not return calibration IDs")
                self.length = length
                self.payload.extend(data[2:])
                return True, None
            raise ValueError("ECU did not return calibration IDs")
        if data[0] != (0x20 | self.sequence):
            raise ValueError("invalid calibration response sequence")
        self.sequence = (self.sequence + 1) & 0x0F
        self.payload.extend(data[1:1 + min(7, self.length - len(self.payload))])
        if len(self.payload) < self.length:
            return False, None
        return False, _decode_nissan_21_10(bytes(self.payload[1:self.length]))

    def _receive_nissan1a(self, data):
        if not self.length:
            pci_type = data[0] >> 4
            if pci_type == 0:
                length = data[0] & 0x0F
                if 3 <= length <= 7 and data[1] == 0x7F and data[2] == 0x1A:
                    raise ValueError(f"ECU rejected 0x1A 0x81 (NRC 0x{data[3]:02X})")
                if 2 <= length <= 7 and data[1] == 0x5A:
                    ecuid = _decode_nissan_ecuid(bytes(data[2:1 + length]))
                    return False, (ecuid,)
                raise ValueError("ECU did not return calibration IDs")
            if pci_type == 1:
                length = ((data[0] & 0x0F) << 8) | data[1]
                if data[2] != 0x5A or length < 2 or length > 64:
                    raise ValueError("ECU did not return calibration IDs")
                self.length = length
                self.payload.extend(data[2:])
                return True, None
            raise ValueError("ECU did not return calibration IDs")
        if data[0] != (0x20 | self.sequence):
            raise ValueError("invalid calibration response sequence")
        self.sequence = (self.sequence + 1) & 0x0F
        self.payload.extend(data[1:1 + min(7, self.length - len(self.payload))])
        if len(self.payload) < self.length:
            return False, None
        ecuid = _decode_nissan_ecuid(bytes(self.payload[1:self.length]))
        return False, (ecuid,)


@dataclass(frozen=True)
class ControlRequest:
    command: str
    can_id: int
    payload: bytes
    # The least time in seconds after the previous control frame. The ECU
    # consumes at most one control frame per 10.24 ms tick from a mailbox
    # that does not overwrite, so frames of one configuration keep a spacing.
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
        if result == "full":
            raise queue.Full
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
    """The request that waits for its spacing and the send time of the
    previous control frame of one connection."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.pending = None
        self.last_sent = None
        self.calibration_read = None

    def wait(self, limit):
        """The receive timeout that wakes the sender when the pending
        request is due, at most ``limit``."""
        if self.pending is None or self.last_sent is None:
            return limit
        due = self.last_sent + self.pending.spacing - self.clock()
        return max(0.0, min(limit, due))


@dataclass(frozen=True)
class PcanConfiguration:
    channel: str = "PCAN_USBBUS1"
    bitrate: int = DEFAULT_BITRATE
    can_id: int = DEFAULT_CAN_ID
    listen_only: bool = False
    reset_channel: bool = False


def _reset_pcan_channel(channel):
    """Release a PCAN-Basic channel before opening it again.

    MacCAN can retain an initialized channel after an interrupted client. The
    Cansult macOS tools avoid that state by explicitly uninitializing the
    handle before constructing python-can's Bus. The return code is
    intentionally ignored: an already-uninitialized channel is the desired
    precondition, and the following Bus initialization reports real failures.
    """
    from can.interfaces.pcan.basic import PCANBasic, PCAN_CHANNEL_NAMES

    normalized = channel.strip().upper()
    try:
        handle = PCAN_CHANNEL_NAMES[normalized]
    except KeyError as error:
        raise ValueError(f"unknown PCAN channel: {channel}") from error
    PCANBasic().Uninitialize(handle)


def _check_pcan_driver():
    """Load the PCAN-Basic library without changing channel state."""
    from can.interfaces.pcan.basic import PCANBasic

    PCANBasic()


def _cancel_remaining(requests, request_id, emit, reason):
    if request_id is None or not isinstance(requests, ControlMailbox):
        return
    for item in requests.cancel_request(request_id):
        emit(ControlStatus(
            "cancelled",
            reason,
            item.command,
            request_id=item.request_id,
            frame_index=item.frame_index,
        ))


def _gate_rejects_request(request, gate_holder, now):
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
            return "PAGE transaction was superseded or cancelled"
        if gate.lease_expires_at is not None and now > gate.lease_expires_at:
            return "ECU identity lease expired"
    return None


def _send_control_requests(
    bus,
    can_module,
    config,
    requests,
    emit,
    pacing=None,
    gate_holder: GateHolder | None = None,
    tx_observer=None,
):
    """Send the queued control frames in order, each no sooner than its
    spacing after the previous frame; a request whose spacing has not
    elapsed waits in ``pacing`` for a later call."""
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
        if (
            pacing.last_sent is not None
            and now - pacing.last_sent < request.spacing
        ):
            pacing.pending = request
            return
        pacing.pending = None
        try:
            if config.listen_only:
                emit(ControlStatus(
                    "error",
                    "stream control requires an active/ACK connection",
                    request.command,
                    request_id=request.request_id,
                    frame_index=request.frame_index,
                ))
                _cancel_remaining(
                    requests,
                    request.request_id,
                    emit,
                    "cancelled after listen-only rejection",
                )
                continue
            gate_reason = _gate_rejects_request(request, gate_holder, now)
            if gate_reason is not None:
                emit(ControlStatus(
                    "cancelled",
                    gate_reason,
                    request.command,
                    request_id=request.request_id,
                    frame_index=request.frame_index,
                ))
                _cancel_remaining(requests, request.request_id, emit, gate_reason)
                continue
            if request.identity_valid is not None and not request.identity_valid.is_set():
                emit(ControlStatus(
                    "error",
                    "ECU identity was lost",
                    request.command,
                    request_id=request.request_id,
                    frame_index=request.frame_index,
                ))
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
                    emit(EcuIdentity(
                        request.identity_run,
                        request_id=request.request_id,
                        reason=f"send failed: {error}",
                    ))
                emit(ControlStatus(
                    "error",
                    f"telemetry {request.command.upper()} failed: {error}",
                    request.command,
                    request_id=request.request_id,
                    frame_index=request.frame_index,
                ))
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
                    fallback_deadline=sent_at + CALIBRATION_OBD_PHASE_TIMEOUT,
                )
                continue
            can_fmt = f"0x{request.can_id:08X}" if request.is_extended_id else f"0x{request.can_id:03X}"
            detail = (
                f"raw TX sent on {can_fmt}"
                if request.command == "raw_tx"
                else f"telemetry {request.command.upper()} sent on {can_fmt}"
            )
            emit(ControlStatus(
                "sent",
                detail,
                request.command,
                request_id=request.request_id,
                frame_index=request.frame_index,
                sent_at=sent_at,
            ))
        finally:
            if is_mailbox:
                requests.release_held()


def _read_calibration(bus, can_module, frame, emit, pacing):
    read = pacing.calibration_read
    if read is None:
        return
    now = pacing.clock()
    if now >= read.deadline:
        pacing.calibration_read = None
        prefix = read.failure_prefix()
        emit(EcuIdentity(
            read.run,
            request_id=read.request_id,
            reason=f"timeout ({prefix})" if prefix else "timeout",
        ))
        return
    if (
        read.mode in ("obd09", "nissan21", "nissan10")
        and not read.length
        and read.fallback_deadline is not None
        and now >= read.fallback_deadline
    ):
        timeout_label = f"{read.probe_label()} timeout"
        payload = read.switch_to_next(now, timeout_label)
        next_label = read.probe_label()
        try:
            bus.send(can_module.Message(
                arbitration_id=CALIBRATION_REQUEST_ID,
                data=payload,
                is_extended_id=False,
            ), timeout=0.1)
        except Exception as error:
            pacing.calibration_read = None
            emit(EcuIdentity(
                read.run,
                request_id=read.request_id,
                reason=f"{next_label} fallback send failed: {error}",
            ))
        return
    if (frame is None or frame.arbitration_id != CALIBRATION_RESPONSE_ID
            or frame.is_extended_id or frame.is_error_frame or frame.is_remote_frame):
        return
    reason = None
    try:
        flow, ids = read.receive(frame.data)
        if flow:
            bus.send(can_module.Message(
                arbitration_id=CALIBRATION_REQUEST_ID,
                data=CALIBRATION_FLOW_CONTROL,
                is_extended_id=False,
            ), timeout=0.1)
    except _FallbackToNextProbe as fallback:
        payload = read.switch_to_next(
            now, str(fallback), target_mode=fallback.target_mode
        )
        next_label = read.probe_label()
        try:
            bus.send(can_module.Message(
                arbitration_id=CALIBRATION_REQUEST_ID,
                data=payload,
                is_extended_id=False,
            ), timeout=0.1)
            return
        except Exception as error:
            ids = ()
            prefix = read.failure_prefix()
            reason = f"{prefix}; {next_label} send failed: {error}" if prefix else f"{next_label} send failed: {error}"
    except (ValueError, can_module.CanError) as error:
        ids = ()
        prefix = read.failure_prefix()
        reason = f"{prefix}; {error}" if prefix else str(error)
    if ids is not None:
        if read.session_opened:
            try:
                bus.send(can_module.Message(
                    arbitration_id=CALIBRATION_REQUEST_ID,
                    data=NISSAN_DEFAULT_SESSION_REQUEST,
                    is_extended_id=False,
                ), timeout=0.05)
            except Exception:
                pass
        pacing.calibration_read = None
        emit(EcuIdentity(
            read.run,
            ids,
            request_id=read.request_id,
            reason=reason,
        ))


def _cancel_queued_on_exit(requests, emit, reason):
    if requests is None or not isinstance(requests, ControlMailbox):
        return
    for item in requests.close_and_drain():
        emit(ControlStatus(
            "cancelled",
            reason,
            item.command,
            request_id=item.request_id,
            frame_index=item.frame_index,
        ))


def run_pcan(
    config,
    stop_event,
    emit,
    control_requests=None,
    capture=None,
    gate_holder: GateHolder | None = None,
):
    """Serialize PCAN open, receive and complete cleanup across reconnects."""
    if stop_event.is_set():
        _cancel_queued_on_exit(control_requests, emit, "PCAN connection cancelled")
        emit(SourceStatus("stopped", "PCAN connection cancelled", at=time.monotonic()))
        return
    if not _PCAN_SESSION.acquire(blocking=False):
        emit(SourceStatus("connecting", "waiting for previous PCAN source to close", at=time.monotonic()))
        while not stop_event.is_set():
            if _PCAN_SESSION.acquire(timeout=0.1):
                break
        else:
            _cancel_queued_on_exit(control_requests, emit, "PCAN connection cancelled")
            emit(SourceStatus("stopped", "PCAN connection cancelled", at=time.monotonic()))
            return
    try:
        if stop_event.is_set():
            _cancel_queued_on_exit(control_requests, emit, "PCAN connection cancelled")
            emit(SourceStatus("stopped", "PCAN connection cancelled", at=time.monotonic()))
            return
        _run_pcan(config, stop_event, emit, control_requests, capture, gate_holder)
    finally:
        _PCAN_SESSION.release()


def _run_pcan(
    config,
    stop_event,
    emit,
    control_requests,
    capture=None,
    gate_holder: GateHolder | None = None,
):
    """Read selected frames through python-can's PCAN-Basic backend."""
    try:
        import can
    except ImportError:
        _cancel_queued_on_exit(control_requests, emit, "python-can is not installed")
        emit(SourceStatus("error", "python-can is not installed", at=time.monotonic()))
        return

    data_ids = frozenset((config.can_id, *OBSERVED_IDS))
    state = can.BusState.PASSIVE if config.listen_only else can.BusState.ACTIVE
    try:
        if config.reset_channel:
            _reset_pcan_channel(config.channel)
        bus = can.Bus(
            interface="pcan",
            channel=config.channel,
            bitrate=config.bitrate,
            state=state,
            # Select data after recv so error-frame identifiers are preserved.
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
        _cancel_queued_on_exit(control_requests, emit, f"PCAN initialization failed: {error}")
        emit(SourceStatus("error", f"PCAN initialization failed: {error}", at=time.monotonic()))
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
    attached_bus_recording = getattr(capture, "bus_recording", None)
    attached_raw_monitor = getattr(capture, "raw_bus_monitor", None)
    capture_accepts_stamp = bool(getattr(capture, "accepts_stamp", False))
    bus_recording = (
        direct_bus_recording
        if direct_bus_recording is not None
        else (
            attached_bus_recording
            if isinstance(attached_bus_recording, BusRecording)
            else None
        )
    )
    post_frames = getattr(emit, "post_frames", None)
    tx_observer = getattr(capture, "record_tx", None)
    is_mailbox = isinstance(control_requests, ControlMailbox)
    monotonic = time.monotonic
    batch: list[FrameRecord] = []
    try:
        emit(SourceStatus(
            "connected",
            f"{config.channel}, {config.bitrate} bit/s, {mode}",
            at=monotonic(),
        ))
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
            trc_active = bus_recording is not None and bus_recording.clock is not None
            raw_monitor_all = (
                attached_raw_monitor is not None
                and attached_raw_monitor.wants_all_frames
            )
            can_skip_unwanted = (
                capture is None
                or direct_bus_recording is not None
                or attached_bus_recording is not None
            ) and not trc_active and not raw_monitor_all
            while message is not None:
                is_err = message.is_error_frame
                is_ext = message.is_extended_id
                arb_id = message.arbitration_id
                wanted = is_err or (not is_ext and arb_id in data_ids)
                cal_active = pacing.calibration_read is not None
                if can_skip_unwanted and not wanted and (
                    not cal_active or arb_id != CALIBRATION_RESPONSE_ID
                ):
                    pass
                else:
                    raw_data = message.data
                    data = raw_data if type(raw_data) is bytes else bytes(raw_data)
                    frame = FrameRecord(
                        arbitration_id=arb_id,
                        data=data,
                        timestamp=message.timestamp,
                        received_monotonic=monotonic(),
                        is_extended_id=is_ext,
                        is_remote_frame=message.is_remote_frame,
                        is_error_frame=is_err,
                        dlc=getattr(message, "dlc", None),
                    )
                    if cal_active:
                        if batch:
                            post_frames(batch)
                            batch.clear()
                        _read_calibration(bus, can, frame, emit, pacing)
                    if direct_bus_recording is not None:
                        if direct_bus_recording.clock is not None:
                            frame = direct_bus_recording.capture(frame, stamp=wanted)
                    elif capture is not None:
                        if capture_accepts_stamp:
                            frame = capture(frame, stamp=wanted)
                        else:
                            frame = capture(frame)
                    if wanted:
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
            if batch:
                post_frames(batch)
                batch.clear()
            if terminal_error is not None:
                break
    finally:
        if pacing.pending is not None:
            emit(ControlStatus(
                "cancelled",
                "PCAN channel closed",
                pacing.pending.command,
                request_id=pacing.pending.request_id,
                frame_index=pacing.pending.frame_index,
            ))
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


DEMO_CONTROL_COMMANDS = frozenset(PAGE_COMMANDS.values()) | {
    "autostart_on",
    "autostart_off",
}


def _demo_control(generator, requests, emit, *, clock=time.monotonic):
    """Consume at most one queued control frame, as the ECU does per tick.

    A page frame or autostart command on the control ID reaches the generator
    and reports `sent`, as a PCAN transmission does; the demo, like the ECU,
    answers no frame. START and STOP have no demo counterpart and report an
    error.
    """
    if requests is None:
        return
    is_mailbox = isinstance(requests, ControlMailbox)
    if is_mailbox:
        request = requests.pop_for_send()
        if request is None:
            return
    else:
        try:
            request = requests.get_nowait()
        except queue.Empty:
            return
    try:
        if request.command not in DEMO_CONTROL_COMMANDS:
            emit(ControlStatus(
                "error",
                f"telemetry {request.command.upper()} has no demo counterpart",
                request.command,
                request_id=request.request_id,
                frame_index=request.frame_index,
            ))
            _cancel_remaining(
                requests,
                request.request_id,
                emit,
                "cancelled after demo control error",
            )
            return
        if request.can_id == generator.can_id + 1:
            generator.control(request.payload)
        emit(ControlStatus(
            "sent",
            f"telemetry {request.command.upper()} sent to the demo source",
            request.command,
            request_id=request.request_id,
            frame_index=request.frame_index,
            sent_at=clock(),
        ))
    finally:
        if is_mailbox:
            requests.release_held()


def run_demo(
    can_id,
    stop_event,
    emit,
    profile="tuning",
    schema_path=None,
    capture=None,
    control_requests=None,
):
    options = {"profile": profile}
    if schema_path is not None:
        options["schema_path"] = schema_path
    generator = DemoGenerator(can_id, **options)
    started = time.monotonic()
    emit(SourceStatus("connected", "deterministic demo source", at=started))
    tick = 1
    deadline = started
    while not stop_event.is_set():
        now = time.monotonic()
        if now < deadline:
            stop_event.wait(deadline - now)
            continue
        elapsed = now - started
        # A COMMIT applies to the group of the same tick.
        _demo_control(generator, control_requests, emit)
        for frame in generator.group(tick, elapsed):
            received = FrameRecord(
                frame.arbitration_id,
                frame.data,
                frame.timestamp,
                now,
            )
            emit(capture(received) if capture is not None else received)
        if tick % 10 == 0:
            for frame in generator.stock_context(tick, elapsed, bus_detail=True):
                received = FrameRecord(
                    frame.arbitration_id,
                    frame.data,
                    frame.timestamp,
                    now,
                )
                emit(capture(received) if capture is not None else received)
        tick = (tick + 1) & 0xFFFF
        deadline += BASE_TICK_SECONDS
        if now - deadline > 0.25:
            deadline = now + BASE_TICK_SECONDS
    _cancel_queued_on_exit(control_requests, emit, "demo source stopped")
    emit(SourceStatus("stopped", "demo source stopped", at=time.monotonic()))

