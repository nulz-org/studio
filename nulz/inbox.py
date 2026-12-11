"""Sequenced, reliable FIFO inbox for CAN dashboard workers and writers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Callable, Literal

from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.protocols.base import ProtocolSample
from tools.can_dashboard.replay import ReplayLoaded, ReplayProgress
from tools.can_dashboard.sources import ControlStatus, EcuIdentity, SourceStatus
from tools.can_dashboard.transport.external_sensors import ExternalSensorSample

Resource = Literal["source", "mlg", "trc", "feed", "excerpt", "settings", "external", "protocol"]
Offer = Literal["accepted", "frame_limit", "sealed"]
PullKind = Literal["item", "empty", "busy"]
WriterStage = Literal["open", "append", "backlog", "finalize", "publish", "close", "send"]
NoticeKind = Literal["source", "control", "recording", "feed", "export", "settings", "application"]
NoticeSeverity = Literal["info", "warning", "error"]

DEFAULT_FRAME_LIMIT = 20_000
DEFAULT_DRAIN_LIMIT = 4_000


@dataclass(frozen=True, slots=True)
class WorkerExited:
    at: float
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class WriterReady:
    output: Path | None = None


@dataclass(frozen=True, slots=True)
class WriterSaved:
    output: Path | None
    records: int
    bridge_records: int = 0
    empty: bool = False
    output_existed: bool = False


@dataclass(frozen=True, slots=True)
class WriterFailed:
    stage: WriterStage
    detail: str
    output: Path | None = None
    retained: Path | None = None
    close_error: str | None = None
    terminal: bool = True


@dataclass(frozen=True, slots=True)
class FeedProgress:
    sent: int
    errors: int
    replaced: int
    last_error: str | None = None


InboxEvent = (
    FrameRecord
    | ExternalSensorSample
    | ProtocolSample
    | SourceStatus
    | ControlStatus
    | EcuIdentity
    | ReplayProgress
    | ReplayLoaded
    | WorkerExited
    | WriterReady
    | WriterSaved
    | WriterFailed
    | FeedProgress
)


@dataclass(frozen=True, slots=True)
class Origin:
    resource: Resource
    instance_id: int
    generation: int | None = None


@dataclass(frozen=True, slots=True)
class Envelope:
    sequence: int
    accepted_at: float
    origin: Origin
    event: InboxEvent
    recording_id: int | None = None


@dataclass(frozen=True, slots=True)
class Pull:
    kind: PullKind
    envelope: Envelope | None = None
    observed_at: float | None = None


@dataclass(frozen=True, slots=True)
class InboxStats:
    pending_frames: int
    pending_reliable: int
    frame_limit_drops: int
    sealed_frame_drops: int
    last_sequence: int
    port_frame_limit_drops: int | None = None


@dataclass(frozen=True, slots=True)
class Notice:
    id: int
    origin_sequence: int | None
    origin: Origin | None
    retired: bool
    kind: NoticeKind
    severity: NoticeSeverity
    detail: str
    retained: Path | None = None


class ProducerPort:
    """Single-resource producer handle posting into a shared sequenced Inbox."""

    __slots__ = (
        "_inbox",
        "origin",
        "_sealed",
        "_frame_limit_drops",
        "_sealed_frame_drops",
    )

    def __init__(self, inbox: Inbox, origin: Origin) -> None:
        self._inbox = inbox
        self.origin = origin
        self._sealed = False
        self._frame_limit_drops = 0
        self._sealed_frame_drops = 0

    def seal_frames(self) -> None:
        """Stop admitting new FrameRecord events while keeping reliable events open."""
        self._sealed = True

    def post(
        self,
        event: InboxEvent,
        *,
        recording_id: int | None = None,
    ) -> Offer:
        return self._inbox._post(self, event, recording_id=recording_id)

    def post_frames(self, frames: list[FrameRecord] | tuple[FrameRecord, ...]) -> int:
        """Append a burst of FrameRecord items under a single inbox lock acquisition."""
        if not frames:
            return 0
        return self._inbox._post_frames(self, frames)

    def __call__(self, event: InboxEvent) -> Offer:
        return self.post(event)


class Inbox:
    """Single sequenced FIFO across all producers with frame-only backpressure.

    Only FrameRecord traffic is bounded by ``frame_limit`` or blocked by
    ``ProducerPort.seal_frames()``. Status, control, identity, replay-load,
    writer, feed, and exit events are always admitted in strict FIFO order.
    """

    def __init__(
        self,
        clock: Callable[[], float] | object | None = None,
        *,
        frame_limit: int = DEFAULT_FRAME_LIMIT,
    ) -> None:
        if frame_limit < 0:
            raise ValueError("frame_limit must be non-negative")
        if clock is None:
            self._monotonic: Callable[[], float] = time.monotonic
        elif callable(clock):
            self._monotonic = clock
        else:
            self._monotonic = clock.monotonic
        self._frame_limit = frame_limit
        self._lock = threading.Lock()
        self._queue: deque[Envelope] = deque()
        self._sequence = 0
        self._pending_frames = 0
        self._pending_reliable = 0
        self._frame_limit_drops = 0
        self._sealed_frame_drops = 0

    def producer(self, origin: Origin) -> ProducerPort:
        return ProducerPort(self, origin)

    def _post(
        self,
        port: ProducerPort,
        event: InboxEvent,
        *,
        recording_id: int | None = None,
    ) -> Offer:
        is_frame = isinstance(event, (FrameRecord, ExternalSensorSample, ProtocolSample))
        if is_frame and port._sealed:
            with self._lock:
                port._sealed_frame_drops += 1
                self._sealed_frame_drops += 1
            return "sealed"
        with self._lock:
            if is_frame:
                if port._sealed:
                    port._sealed_frame_drops += 1
                    self._sealed_frame_drops += 1
                    return "sealed"
                if self._pending_frames >= self._frame_limit:
                    port._frame_limit_drops += 1
                    self._frame_limit_drops += 1
                    return "frame_limit"
                self._pending_frames += 1
            else:
                self._pending_reliable += 1
            self._sequence += 1
            envelope = Envelope(
                sequence=self._sequence,
                accepted_at=self._monotonic(),
                origin=port.origin,
                event=event,
                recording_id=recording_id,
            )
            self._queue.append(envelope)
        return "accepted"

    def _post_frames(
        self,
        port: ProducerPort,
        frames: list[FrameRecord] | tuple[FrameRecord, ...],
    ) -> int:
        count = len(frames)
        if not count:
            return 0
        if port._sealed:
            with self._lock:
                port._sealed_frame_drops += count
                self._sealed_frame_drops += count
            return 0
        accepted = 0
        with self._lock:
            if port._sealed:
                port._sealed_frame_drops += count
                self._sealed_frame_drops += count
                return 0
            available = self._frame_limit - self._pending_frames
            if available <= 0:
                port._frame_limit_drops += count
                self._frame_limit_drops += count
                return 0
            now = self._monotonic()
            origin = port.origin
            seq = self._sequence
            q_append = self._queue.append
            take = count if count <= available else available
            for idx in range(take):
                seq += 1
                q_append(
                    Envelope(
                        sequence=seq,
                        accepted_at=now,
                        origin=origin,
                        event=frames[idx],
                        recording_id=None,
                    )
                )
            self._sequence = seq
            self._pending_frames += take
            accepted = take
            dropped = count - take
            if dropped:
                port._frame_limit_drops += dropped
                self._frame_limit_drops += dropped
        return accepted

    def try_pop(self) -> Pull:
        """Nonblocking pop of one envelope, returning ``busy`` on lock contention."""
        if not self._lock.acquire(blocking=False):
            return Pull("busy")
        try:
            if not self._queue:
                return Pull("empty", None, self._monotonic())
            envelope = self._queue.popleft()
            if isinstance(envelope.event, (FrameRecord, ExternalSensorSample, ProtocolSample)):
                self._pending_frames -= 1
            else:
                self._pending_reliable -= 1
            return Pull("item", envelope, None)
        finally:
            self._lock.release()

    def try_stats(self, port: ProducerPort | None = None) -> InboxStats | None:
        """Nonblocking snapshot of queue depth and drop counters."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return InboxStats(
                pending_frames=self._pending_frames,
                pending_reliable=self._pending_reliable,
                frame_limit_drops=self._frame_limit_drops,
                sealed_frame_drops=self._sealed_frame_drops,
                last_sequence=self._sequence,
                port_frame_limit_drops=(
                    None if port is None else port._frame_limit_drops
                ),
            )
        finally:
            self._lock.release()
