"""Control-frame mailbox, pacing, gate checks, and CAN TX dispatch helpers."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from nulz._sources_calibration import (
    CALIBRATION_PHASE_TIMEOUT,
    CALIBRATION_TIMEOUT,
    IDENTIFY_ECU,
    CalibrationRead,
    EcuIdentity,
)
from nulz.model import DEFAULT_BITRATE
from nulz.transport.base import TransportError

if TYPE_CHECKING:
    from collections.abc import Callable

LOG = logging.getLogger(__name__)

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

TrySubmit = Literal["accepted", "busy", "full", "closed"]


def _is_transient_pcan_error(error: Exception) -> bool:
    text = str(error).upper()
    return any(marker in text for marker in _TRANSIENT_PCAN_MARKERS)


@dataclass(frozen=True)
class SourceStatus:
    state: str
    detail: str
    at: float | None = field(default=None, compare=False)
    error_kind: str = field(default="", compare=False)


@dataclass(frozen=True)
class ControlStatus:
    state: str
    detail: str
    command: str | None = None
    request_id: int | None = None
    frame_index: int = 0
    sent_at: float | None = None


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

    def __init__(self, initial: SourceGate) -> None:
        self.value = initial

    def update(self, value: SourceGate) -> None:
        self.value = value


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
    options: dict[str, object] = field(default_factory=dict, hash=False)


class _TransportBusShim:
    """Adapt a CAN ``TransportConnection`` to the send() contract used by control helpers."""

    def __init__(self, conn: object) -> None:
        self._conn = conn

    def send(self, message: object, timeout: float = 0.1) -> None:
        send_frame = getattr(self._conn, "send_frame", None)
        if not callable(send_frame):
            raise TransportError("transport connection does not support send_frame")
        send_frame(
            int(getattr(message, "arbitration_id", 0)),
            bytes(getattr(message, "data", b"")),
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


def _cancel_remaining(
    requests: object,
    request_id: int | None,
    emit: Callable[[object], object],
    reason: str,
) -> None:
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


def _cancel_queued_on_exit(
    requests: object,
    emit: Callable[[object], object],
    reason: str,
) -> None:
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


def _gate_rejects_request(
    request: ControlRequest,
    gate_holder: GateHolder | None,
    now: float,
) -> str | None:
    if gate_holder is None:
        return None
    gate = gate_holder.value
    reason: str | None = None
    if gate.stop_requested:
        reason = "source is stopping"
    elif request.lease_id is not None:
        if gate.lease_id != request.lease_id:
            reason = "ECU identity lease was revoked"
        elif request.identity_run is not None and gate.producer_run != request.identity_run:
            reason = "ECU producer run changed"
        elif request.request_id is not None and gate.page_tx_id != request.request_id:
            reason = "transaction was superseded or cancelled"
        elif gate.lease_expires_at is not None and now > gate.lease_expires_at:
            reason = "ECU identity lease expired"
    return reason


@dataclass(frozen=True, slots=True)
class _ControlSendContext:
    bus: object
    can_module: object
    config: object
    requests: object
    emit: Callable[[object], object]
    pacing: ControlPacing
    gate_holder: GateHolder | None = None
    tx_observer: Callable[[ControlRequest, float], object] | None = None


def _pop_next_control_request(
    requests: object,
    pacing: ControlPacing,
) -> ControlRequest | None:
    if pacing.pending is not None:
        return pacing.pending
    if isinstance(requests, ControlMailbox):
        return requests.pop_for_send()
    get_nowait = getattr(requests, "get_nowait", None)
    if not callable(get_nowait):
        return None
    try:
        item = get_nowait()
    except queue.Empty:
        return None
    return item if isinstance(item, ControlRequest) else None


def _reject_precheck(ctx: _ControlSendContext, request: ControlRequest, now: float) -> bool:
    if getattr(ctx.config, "listen_only", False):
        ctx.emit(
            ControlStatus(
                "error",
                "bus transmit requires an active/ACK connection",
                request.command,
                request_id=request.request_id,
                frame_index=request.frame_index,
            )
        )
        _cancel_remaining(
            ctx.requests,
            request.request_id,
            ctx.emit,
            "cancelled after listen-only rejection",
        )
        return True
    gate_reason = _gate_rejects_request(request, ctx.gate_holder, now)
    if gate_reason is not None:
        ctx.emit(
            ControlStatus(
                "cancelled",
                gate_reason,
                request.command,
                request_id=request.request_id,
                frame_index=request.frame_index,
            )
        )
        _cancel_remaining(ctx.requests, request.request_id, ctx.emit, gate_reason)
        return True
    if request.identity_valid is not None and not request.identity_valid.is_set():
        ctx.emit(
            ControlStatus(
                "error",
                "ECU identity was lost",
                request.command,
                request_id=request.request_id,
                frame_index=request.frame_index,
            )
        )
        _cancel_remaining(ctx.requests, request.request_id, ctx.emit, "ECU identity was lost")
        return True
    return False


def _emit_sent_status(
    request: ControlRequest,
    sent_at: float,
    emit: Callable[[object], object],
    pacing: ControlPacing,
) -> None:
    if request.command == IDENTIFY_ECU:
        pacing.calibration_read = CalibrationRead(
            request.identity_run,
            sent_at + CALIBRATION_TIMEOUT,
            request_id=request.request_id,
            fallback_deadline=sent_at + CALIBRATION_PHASE_TIMEOUT,
        )
        return
    can_fmt = f"0x{request.can_id:08X}" if request.is_extended_id else f"0x{request.can_id:03X}"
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


def _transmit_single_request(ctx: _ControlSendContext, request: ControlRequest) -> None:
    if request.command == IDENTIFY_ECU:
        ctx.pacing.calibration_read = None
    try:
        message_cls = getattr(ctx.can_module, "Message", None)
        send_fn = getattr(ctx.bus, "send", None)
        if not callable(message_cls) or not callable(send_fn):
            raise TransportError("CAN bus/module does not support transmit")  # noqa: TRY301
        message = message_cls(
            arbitration_id=request.can_id,
            data=request.payload,
            is_extended_id=request.is_extended_id,
            is_remote_frame=request.is_remote_frame,
        )
        send_fn(message, timeout=0.1)
        sent_at = ctx.pacing.clock()
        ctx.pacing.last_sent = sent_at
        if ctx.tx_observer is not None:
            try:
                ctx.tx_observer(request, sent_at)
            except Exception:
                LOG.debug("tx_observer callback failed", exc_info=True)
    except Exception as error:  # noqa: BLE001
        if request.command == IDENTIFY_ECU:
            ctx.emit(
                EcuIdentity(
                    request.identity_run,
                    request_id=request.request_id,
                    reason=f"send failed: {error}",
                )
            )
        ctx.emit(
            ControlStatus(
                "error",
                f"CAN TX {request.command.upper()} failed: {error}",
                request.command,
                request_id=request.request_id,
                frame_index=request.frame_index,
            )
        )
        _cancel_remaining(
            ctx.requests,
            request.request_id,
            ctx.emit,
            f"cancelled after frame {request.frame_index} send failure",
        )
        return
    _emit_sent_status(request, sent_at, ctx.emit, ctx.pacing)


def _send_control_requests(  # noqa: PLR0913, PLR0917
    bus: object,
    can_module: object,
    config: object,
    requests: object,
    emit: Callable[[object], object],
    pacing: ControlPacing | None = None,
    gate_holder: GateHolder | None = None,
    tx_observer: Callable[[ControlRequest, float], object] | None = None,
) -> None:
    """Send queued control/TX frames in order respecting spacing and listen-only safety."""
    if requests is None:
        return
    active_pacing = ControlPacing() if pacing is None else pacing
    is_mailbox = isinstance(requests, ControlMailbox)
    if active_pacing.pending is None and is_mailbox and not requests.has_pending():
        return
    ctx = _ControlSendContext(
        bus=bus,
        can_module=can_module,
        config=config,
        requests=requests,
        emit=emit,
        pacing=active_pacing,
        gate_holder=gate_holder,
        tx_observer=tx_observer,
    )
    while True:
        request = _pop_next_control_request(requests, active_pacing)
        if request is None:
            return
        now = active_pacing.clock()
        if active_pacing.last_sent is not None and now - active_pacing.last_sent < request.spacing:
            active_pacing.pending = request
            return
        active_pacing.pending = None
        try:
            if _reject_precheck(ctx, request, now):
                continue
            _transmit_single_request(ctx, request)
        finally:
            if is_mailbox:
                requests.release_held()
