"""Sequenced, reliable FIFO inbox for CAN dashboard workers and writers."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol, cast, runtime_checkable

from nulz.model import FrameRecord, SnapshotRecord
from nulz.protocols.base import ProtocolParameter, ProtocolSample
from nulz.replay import ReplayLoaded, ReplayProgress
from nulz.sources import ControlStatus, EcuIdentity, SourceStatus
from nulz.transport.external_sensors import ExternalSensorSample

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

Resource = Literal["source", "mlg", "trc", "excerpt", "settings", "external", "protocol"]
Offer = Literal["accepted", "frame_limit", "sealed"]
PullKind = Literal["item", "empty", "busy"]
WriterStage = Literal["open", "append", "backlog", "finalize", "publish", "close"]
NoticeKind = Literal[
    "source",
    "control",
    "recording",
    "export",
    "settings",
    "application",
    "protocol",
]
NoticeSeverity = Literal["info", "warning", "error"]

DEFAULT_FRAME_LIMIT = 20_000
DEFAULT_DRAIN_LIMIT = 4_000
DEFAULT_POP_BATCH_SIZE = 64


@runtime_checkable
class _MonotonicClock(Protocol):
    def monotonic(self) -> float: ...


@dataclass(frozen=True, slots=True)
class WorkerExited:
    at: float
    detail: str | None = None
    error_kind: str = field(default="", compare=False)


@dataclass(frozen=True, slots=True)
class ProtocolTargetReady:
    generation: int
    session_id: str
    target_id: str
    display_name: str
    protocol_id: str
    transport_hint: str
    connection: object
    session: object
    stop_event: threading.Event
    worker: threading.Thread
    port: ProducerPort
    ecu_info: object | None
    poll_interval_s: float
    sync: object
    channel_defs: tuple[ProtocolParameter, ...] = ()
    uses_controller_logger_def: bool = True


@dataclass(frozen=True, slots=True)
class ProtocolNotice:
    severity: NoticeSeverity
    detail: str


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


InboxEvent = (
    FrameRecord
    | SnapshotRecord
    | ExternalSensorSample
    | ProtocolSample
    | ProtocolTargetReady
    | ProtocolNotice
    | SourceStatus
    | ControlStatus
    | EcuIdentity
    | ReplayProgress
    | ReplayLoaded
    | WorkerExited
    | WriterReady
    | WriterSaved
    | WriterFailed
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
class PullBatch:
    kind: PullKind
    envelopes: tuple[Envelope, ...] = ()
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
        "_frame_limit_drops",
        "_inbox",
        "_sealed",
        "_sealed_frame_drops",
        "origin",
    )

    def __init__(self, inbox: Inbox, origin: Origin) -> None:
        self._inbox = inbox
        self.origin = origin
        self._sealed = False
        self._frame_limit_drops = 0
        self._sealed_frame_drops = 0

    def is_sealed(self) -> bool:
        return self._sealed

    @property
    def frame_limit_drops(self) -> int:
        return self._frame_limit_drops

    def record_sealed_drop(self, count: int = 1) -> None:
        self._sealed_frame_drops += count

    def record_limit_drop(self, count: int = 1) -> None:
        self._frame_limit_drops += count

    def seal_frames(self) -> None:
        """Stop admitting new FrameRecord events while keeping reliable events open."""
        self._sealed = True

    def post(
        self,
        event: InboxEvent,
        *,
        recording_id: int | None = None,
    ) -> Offer:
        return self._inbox.post_from_port(self, event, recording_id=recording_id)

    def post_frames(self, frames: list[FrameRecord] | tuple[FrameRecord, ...]) -> int:
        """Append a burst of FrameRecord items under a single inbox lock acquisition."""
        if not frames:
            return 0
        return self._inbox.post_frames_from_port(self, frames)

    def __call__(self, event: InboxEvent) -> Offer:
        return self.post(event)


class Inbox:
    """Single sequenced FIFO across all producers with frame-only backpressure.

    Only FrameRecord traffic is bounded by ``frame_limit`` or blocked by
    ``ProducerPort.seal_frames()``. Status, control, identity, replay-load,
    writer and exit events are always admitted in strict FIFO order.
    """

    def __init__(
        self,
        clock: Callable[[], float] | _MonotonicClock | None = None,
        *,
        frame_limit: int = DEFAULT_FRAME_LIMIT,
    ) -> None:
        if frame_limit < 0:
            raise ValueError("frame_limit must be non-negative")
        if clock is None:
            self._monotonic: Callable[[], float] = time.monotonic
        elif callable(clock):
            self._monotonic = cast("Callable[[], float]", clock)
        elif isinstance(clock, _MonotonicClock):
            self._monotonic = clock.monotonic
        else:
            raise TypeError("clock must be callable or provide a monotonic() method")
        self._frame_limit = frame_limit
        self._lock = threading.Lock()
        self._queue: deque[Envelope] = deque()
        self._consumer_front: deque[Envelope] = deque()
        self._sequence = 0
        self._pending_frames = 0
        self._pending_reliable = 0
        self._consumer_front_frames = 0
        self._consumer_front_reliable = 0
        self._frame_limit_drops = 0
        self._sealed_frame_drops = 0

    @property
    def frame_limit(self) -> int:
        return self._frame_limit

    def producer(self, origin: Origin) -> ProducerPort:
        return ProducerPort(self, origin)

    def post_from_port(
        self,
        port: ProducerPort,
        event: InboxEvent,
        *,
        recording_id: int | None = None,
    ) -> Offer:
        is_frame = isinstance(event, (FrameRecord, ExternalSensorSample, ProtocolSample))
        if is_frame and port.is_sealed():
            with self._lock:
                port.record_sealed_drop()
                self._sealed_frame_drops += 1
            return "sealed"
        with self._lock:
            if is_frame:
                if port.is_sealed():
                    port.record_sealed_drop()
                    self._sealed_frame_drops += 1
                    return "sealed"
                if self._pending_frames + self._consumer_front_frames >= self._frame_limit:
                    port.record_limit_drop()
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

    def post_frames_from_port(
        self,
        port: ProducerPort,
        frames: list[FrameRecord] | tuple[FrameRecord, ...],
    ) -> int:
        count = len(frames)
        if not count:
            return 0
        if port.is_sealed():
            with self._lock:
                port.record_sealed_drop(count)
                self._sealed_frame_drops += count
            return 0
        accepted = 0
        with self._lock:
            if port.is_sealed():
                port.record_sealed_drop(count)
                self._sealed_frame_drops += count
                return 0
            available = self._frame_limit - (self._pending_frames + self._consumer_front_frames)
            if available <= 0:
                port.record_limit_drop(count)
                self._frame_limit_drops += count
                return 0
            now = self._monotonic()
            origin = port.origin
            seq = self._sequence
            q_append = self._queue.append
            take = min(count, available)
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
                port.record_limit_drop(dropped)
                self._frame_limit_drops += dropped
        return accepted

    @staticmethod
    def _pop_batch_from_deque(
        queue: deque[Envelope],
        max_items: int,
    ) -> tuple[tuple[Envelope, ...], int, int]:
        first = queue.popleft()
        if isinstance(first.event, FrameRecord):
            batch: list[Envelope] = [first]
            while len(batch) < max_items and queue and isinstance(queue[0].event, FrameRecord):
                batch.append(queue.popleft())
            return tuple(batch), len(batch), 0
        if isinstance(first.event, (ExternalSensorSample, ProtocolSample)):
            return (first,), 1, 0
        return (first,), 0, 1

    def try_pop(self) -> Pull:
        """Nonblocking pop of one envelope, returning ``busy`` on lock contention."""
        if self._consumer_front:
            envelope = self._consumer_front.popleft()
            if isinstance(envelope.event, (FrameRecord, ExternalSensorSample, ProtocolSample)):
                self._consumer_front_frames -= 1
            else:
                self._consumer_front_reliable -= 1
            return Pull("item", envelope, None)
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

    def try_pop_batch(self, max_items: int = DEFAULT_POP_BATCH_SIZE) -> PullBatch:
        """Nonblocking pop of a leading FrameRecord prefix or one non-frame event.

        Never crosses a reliable control/lifecycle event boundary so strict FIFO
        ordering, ``_pending_frames``, ``_pending_reliable``, and ``close_ready``
        invariants remain exact.
        """
        if max_items <= 0:
            raise ValueError("max_items must be positive")
        if self._consumer_front:
            batch, frames, reliable = self._pop_batch_from_deque(self._consumer_front, max_items)
            self._consumer_front_frames -= frames
            self._consumer_front_reliable -= reliable
            return PullBatch("item", batch, None)
        if not self._lock.acquire(blocking=False):
            return PullBatch("busy")
        try:
            if not self._queue:
                return PullBatch("empty", (), self._monotonic())
            batch, frames, reliable = self._pop_batch_from_deque(self._queue, max_items)
            self._pending_frames -= frames
            self._pending_reliable -= reliable
            return PullBatch("item", batch, None)
        finally:
            self._lock.release()

    def requeue_front(self, envelopes: Sequence[Envelope]) -> None:
        """Return an unconsumed popped tail to the consumer front without locking.

        Consumer-thread only: matches the single-consumer contract of ``try_pop*``
        so the GUI pump loop never blocks on producer lock contention.
        """
        if not envelopes:
            return
        frames = 0
        reliable = 0
        for env in envelopes:
            if isinstance(env.event, (FrameRecord, ExternalSensorSample, ProtocolSample)):
                frames += 1
            else:
                reliable += 1
        self._consumer_front.extendleft(reversed(envelopes))
        self._consumer_front_frames += frames
        self._consumer_front_reliable += reliable

    def try_stats(self, port: ProducerPort | None = None) -> InboxStats | None:
        """Nonblocking snapshot of queue depth and drop counters."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return InboxStats(
                pending_frames=self._pending_frames + self._consumer_front_frames,
                pending_reliable=self._pending_reliable + self._consumer_front_reliable,
                frame_limit_drops=self._frame_limit_drops,
                sealed_frame_drops=self._sealed_frame_drops,
                last_sequence=self._sequence,
                port_frame_limit_drops=(None if port is None else port.frame_limit_drops),
            )
        finally:
            self._lock.release()
