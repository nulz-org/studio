"""Generation-scoped inbound event queue for the CAN dashboard."""

from __future__ import annotations

from dataclasses import dataclass
import queue
from typing import Callable

from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.replay import ReplayLoaded
from tools.can_dashboard.sources import ControlStatus, EcuIdentity, SourceStatus

InboxEvent = SourceStatus | ControlStatus | EcuIdentity | FrameRecord | ReplayLoaded
DEFAULT_MAXSIZE = 20_000
DEFAULT_DRAIN_LIMIT = 4_000


@dataclass(frozen=True)
class SourceEnvelope:
    generation: int
    event: InboxEvent


class LegacyInbox:
    """Parity inbound queue preserving generation gating and legacy eviction."""

    def __init__(
        self,
        *,
        maxsize: int = DEFAULT_MAXSIZE,
        queue_instance: queue.Queue | None = None,
        generation: int = 0,
    ) -> None:
        self.queue: queue.Queue = (
            queue.Queue(maxsize=maxsize)
            if queue_instance is None
            else queue_instance
        )
        self.generation = generation
        self.source_drops = 0

    def reset_drops(self) -> None:
        self.source_drops = 0

    def advance_generation(self) -> int:
        self.generation += 1
        return self.generation

    def discard_pending(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break

    def emitter(self, generation: int | None = None) -> Callable[[InboxEvent], None]:
        target_generation = self.generation if generation is None else generation

        def emit(event: InboxEvent) -> None:
            if target_generation != self.generation:
                return
            envelope = SourceEnvelope(target_generation, event)
            try:
                self.queue.put_nowait(envelope)
            except queue.Full:
                self.source_drops += 1
                if isinstance(event, (SourceStatus, EcuIdentity)):
                    try:
                        self.queue.get_nowait()
                        self.queue.put_nowait(envelope)
                    except (queue.Empty, queue.Full):
                        pass

        return emit

    def pop_next(self) -> tuple[bool, InboxEvent | None]:
        """Pop one entry from the queue; filter invalid or stale generations."""
        try:
            envelope = self.queue.get_nowait()
        except queue.Empty:
            return False, None
        if not isinstance(envelope, SourceEnvelope):
            return True, None
        if envelope.generation != self.generation:
            return True, None
        return True, envelope.event

    def drain(
        self,
        handler: Callable[[InboxEvent], None],
        *,
        limit: int = DEFAULT_DRAIN_LIMIT,
    ) -> int:
        """Pop and dispatch entries one at a time up to `limit`."""
        processed = 0
        while processed < limit:
            has_item, event = self.pop_next()
            if not has_item:
                break
            processed += 1
            if event is not None:
                handler(event)
        return processed
