"""Asynchronous PCAN-View TRC 1.1 recording before display filtering."""

from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from nulz.model import FrameClock, FrameRecord

if TYPE_CHECKING:
    from collections.abc import Callable


class _MonotonicClockLike(Protocol):
    def monotonic(self) -> float: ...


LOG = logging.getLogger(__name__)
# This bounds pending memory, not the length of a capture. Exhaustion ends the
# raw recording visibly rather than dropping an old or new frame silently.
BACKLOG_FRAMES = 65536
BATCH_LIMIT = 512
NOTIFY_BATCH = 64
IO_BUFFER_BYTES = 65536
_TRC_EPOCH_UNIX_DAYS = 25569.0


def header(start_epoch: float, *, timestamp_source: str | None = None) -> str:
    local = datetime.fromtimestamp(start_epoch, tz=UTC).astimezone()
    offset_s = (local.utcoffset() or timedelta()).total_seconds()
    days = (start_epoch + offset_s) / 86400.0 + _TRC_EPOCH_UNIX_DAYS
    local_str = local.replace(tzinfo=None).isoformat(timespec="microseconds")
    ts_line = (
        f"; Timestamp source: {timestamp_source}\n"
        if timestamp_source is not None and timestamp_source != ""
        else ""
    )
    return (
        ";$FILEVERSION=1.1\n"
        f";$STARTTIME={days:.12f}\n"
        f"; Start time: {local_str} (local time)\n"
        f"; Unix start seconds: {start_epoch:.9f}\n"
        f"{ts_line}"
        "; Offset milliseconds / 1000 equals the paired MLG Elapsed channel.\n"
        "; Number) Offset(ms) Type ID DLC Data\n"
    )


def row(number: int, elapsed: float, frame: FrameRecord) -> str:
    prefix = f"{number:8d}) {elapsed * 1000:.6f}"
    raw_data = frame.data
    data = raw_data if type(raw_data) is bytes else bytes(raw_data)
    dlc = frame.dlc if frame.dlc is not None else len(data)
    if frame.is_error_frame:
        status = data[:4].ljust(4, b"\x00").hex(" ").upper()
        return (
            f"{prefix} Error {frame.arbitration_id:08X} 4 {status} "
            f"CAN error dlc={dlc} data={data.hex().upper()}\n"
        )
    direction = "Tx" if frame.is_tx else "Rx"
    width = 8 if frame.is_extended_id else 4
    payload = "RTR" if frame.is_remote_frame else data.hex(" ").upper()
    return f"{prefix} {direction} {frame.arbitration_id:0{width}X} {dlc} {payload}\n"


class RawLogWriter:
    """One disk worker, with nonblocking submission and stop requests."""

    def __init__(
        self,
        output: Path | str,
        start_epoch: float,
        *,
        backlog: int = BACKLOG_FRAMES,
        timestamp_source: str | None = None,
        on_complete: Callable[[RawLogWriter], object] | None = None,
    ) -> None:
        self.output = Path(output)
        self.start_epoch = start_epoch
        self._timestamp_source = timestamp_source
        self._backlog = backlog
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._pending: deque[tuple[FrameRecord, float]] = deque()
        self.finishing = threading.Event()
        self.done = threading.Event()
        self.error: str | None = None
        self.frames = 0
        self._on_complete = on_complete
        self.thread = threading.Thread(target=self._run, name="raw-trc-writer", daemon=False)
        self.thread.start()

    def append(self, frame: FrameRecord, elapsed: float) -> None:
        if self.finishing.is_set():
            return
        with self._lock:
            if self.finishing.is_set():
                return
            size = len(self._pending)
            if size >= self._backlog:
                self.error = "raw log backlog exhausted; capture is incomplete"
                self.finishing.set()
                self._wakeup.notify_all()
                return
            self._pending.append((frame, elapsed))
            if size == 0 or (size + 1) % NOTIFY_BATCH == 0:
                self._wakeup.notify()

    def finish(self) -> None:
        with self._lock:
            self.finishing.set()
            self._wakeup.notify_all()

    def _fail(self, error: BaseException | str) -> None:
        with self._lock:
            self.error = str(error)
            self.finishing.set()
            self._wakeup.notify_all()

    def status(self) -> str:
        if self.error is not None:
            return f"TRC incomplete: {self.output}: {self.error}"
        if self.done.is_set():
            state = "saved"
        elif self.finishing.is_set():
            state = "saving"
        else:
            state = "recording"
        return f"TRC: {state} {self.output.name}, {self.frames} frames"

    def _take_batch(self) -> list[tuple[FrameRecord, float]] | None:
        with self._lock:
            while not self._pending and not self.finishing.is_set():
                self._wakeup.wait(timeout=0.1)
                if not self._pending:
                    return None
            if not self._pending:
                return []
            take = min(len(self._pending), BATCH_LIMIT)
            pop = self._pending.popleft
            return [pop() for _ in range(take)]

    def _run(self) -> None:
        try:
            with self.output.open(
                "x",
                encoding="ascii",
                newline="",
                buffering=IO_BUFFER_BYTES,
            ) as stream:
                stream.write(header(self.start_epoch, timestamp_source=self._timestamp_source))
                stream.flush()
                since_flush = 0
                while True:
                    batch = self._take_batch()
                    if batch is None:
                        if since_flush:
                            stream.flush()
                            since_flush = 0
                        continue
                    if not batch:
                        break
                    base = self.frames
                    lines = [
                        row(base + idx, elapsed, frame)
                        for idx, (frame, elapsed) in enumerate(batch, 1)
                    ]
                    stream.write("".join(lines))
                    count = len(batch)
                    self.frames = base + count
                    since_flush += count
                    if since_flush >= 1024:
                        stream.flush()
                        since_flush = 0
                stream.flush()
        except (OSError, ValueError) as error:
            self._fail(error)
        finally:
            self.finishing.set()
            if self.error is not None:
                LOG.error("raw log incomplete at %s: %s", self.output, self.error)
            self.done.set()
            if self._on_complete is not None:
                self._on_complete(self)


class BusRecording:
    """The shared clock and raw CAN RX/TX sink of the current recording."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.clock: FrameClock | None = None
        self.writer: RawLogWriter | None = None
        self.retiring: list[RawLogWriter] = []
        self._timestamp_source: str | None = None
        self._timestamp_source_owner: object | None = None
        self._monotonic_clock: Callable[[], float] | None = None

    def set_timestamp_source(
        self,
        source: str | None,
        *,
        owner: object | None = None,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        """Record active transport timestamp-source metadata and optional monotonic clock."""
        with self._lock:
            cleaned = str(source).strip() if source is not None else ""
            if cleaned or monotonic_clock is not None:
                self._timestamp_source = cleaned or None
                self._monotonic_clock = monotonic_clock
                self._timestamp_source_owner = owner
            elif owner is None:
                self._timestamp_source = None
                self._monotonic_clock = None
                self._timestamp_source_owner = None
            else:
                # Claiming ownership for a transport with no custom source/clock clears
                # stale metadata left by a retiring transport while keeping owner fenced.
                self._timestamp_source = None
                self._monotonic_clock = None
                self._timestamp_source_owner = owner

    def clear_timestamp_source(self, *, owner: object | None = None) -> None:
        """Clear timestamp metadata if unowned or still owned by ``owner``."""
        with self._lock:
            if owner is None or owner is self._timestamp_source_owner:
                self._timestamp_source = None
                self._monotonic_clock = None
                self._timestamp_source_owner = None

    def monotonic_now(self, clock: _MonotonicClockLike) -> float:
        """Sample the active transport clock for a live SystemClock, else ``clock.monotonic()``."""
        if getattr(clock, "is_system_clock", False):
            with self._lock:
                active_clock = self._monotonic_clock
            if active_clock is not None:
                return float(active_clock())
        return float(clock.monotonic())

    def start(
        self,
        output: Path | str,
        start_epoch: float,
        started: float,
        *,
        timestamp_source: str | None = None,
        on_complete: Callable[[RawLogWriter], object] | None = None,
    ) -> FrameClock:
        with self._lock:
            if self.writer is not None:
                self.retiring.append(self.writer)
                if len(self.retiring) > 2:
                    self.retiring = [w for w in self.retiring if not w.done.is_set()] + [
                        w for w in self.retiring if w.done.is_set()
                    ][-2:]
            eff_source = self._timestamp_source if timestamp_source is None else timestamp_source
            self.clock = FrameClock(started)
            self.writer = RawLogWriter(
                output,
                start_epoch,
                timestamp_source=eff_source,
                on_complete=on_complete,
            )
            return self.clock

    def capture(self, frame: FrameRecord, *, stamp: bool = True) -> FrameRecord:
        if not self._has_clock():
            return frame
        with self._lock:
            clock = self.clock
            writer = self.writer
            if clock is None or writer is None:
                return frame
            elapsed = clock.elapsed(frame, frame.received_monotonic)
            if elapsed is None:
                return frame
            writer.append(frame, elapsed)
            if not stamp:
                return frame
            started = clock.started
        return FrameRecord(
            arbitration_id=frame.arbitration_id,
            data=frame.data,
            timestamp=frame.timestamp,
            received_monotonic=frame.received_monotonic,
            is_extended_id=frame.is_extended_id,
            is_remote_frame=frame.is_remote_frame,
            is_error_frame=frame.is_error_frame,
            dlc=frame.dlc,
            recording_started=started,
            recording_elapsed=elapsed,
            is_tx=frame.is_tx,
        )

    def _has_clock(self) -> bool:
        return self.clock is not None

    def stop(self) -> None:
        with self._lock:
            self.clock = None
            if self.writer is not None:
                self.writer.finish()

    def is_active(self) -> bool:
        """Return True while capturing frames or any TRC writer is still flushing to disk."""
        with self._lock:
            if self.clock is not None:
                return True
            if self.writer is not None and not self.writer.done.is_set():
                return True
            return any(not writer.done.is_set() for writer in self.retiring)

    def status(self) -> str:
        with self._lock:
            self.retiring = [
                writer
                for writer in self.retiring
                if not writer.done.is_set() or writer.error is not None
            ]
            writers = [*self.retiring, *([self.writer] if self.writer else [])]
            return " | ".join(writer.status() for writer in writers)
