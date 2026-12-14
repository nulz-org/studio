"""Asynchronous PCAN-View TRC 1.1 recording before display filtering."""

from __future__ import annotations

from collections import deque
from datetime import datetime
import logging
from pathlib import Path
import threading

from tools.can_dashboard.model import FrameClock, FrameRecord


LOG = logging.getLogger(__name__)
# This bounds pending memory, not the length of a capture. Exhaustion ends the
# raw recording visibly rather than dropping an old or new frame silently.
BACKLOG_FRAMES = 65536
BATCH_LIMIT = 512
NOTIFY_BATCH = 64
IO_BUFFER_BYTES = 65536


def header(start_epoch):
    local = datetime.fromtimestamp(start_epoch)
    days = (local - datetime(1899, 12, 30)).total_seconds() / 86400
    return (
        ";$FILEVERSION=1.1\n"
        f";$STARTTIME={days:.12f}\n"
        f"; Start time: {local.isoformat(timespec='microseconds')} (local time)\n"
        f"; Unix start seconds: {start_epoch:.9f}\n"
        "; Offset milliseconds / 1000 equals the paired MLG Elapsed channel.\n"
        "; Number) Offset(ms) Type ID DLC Data\n"
    )


def row(number, elapsed, frame):
    prefix = f"{number:8d}) {elapsed * 1000:.6f}"
    raw_data = frame.data
    data = raw_data if type(raw_data) is bytes else bytes(raw_data)
    dlc = frame.dlc if frame.dlc is not None else len(data)
    if frame.is_error_frame:
        # TRC 1.1 status rows require exactly four status bytes. Preserve the
        # original python-can payload and DLC in the description as well.
        status = data[:4].ljust(4, b"\x00").hex(" ").upper()
        return (
            f"{prefix} Error {frame.arbitration_id:08X} 4 {status} "
            f"CAN error dlc={dlc} data={data.hex().upper()}\n"
        )
    width = 8 if frame.is_extended_id else 4
    payload = "RTR" if frame.is_remote_frame else data.hex(" ").upper()
    return f"{prefix} Rx {frame.arbitration_id:0{width}X} {dlc} {payload}\n"


class RawLogWriter:
    """One disk worker, with nonblocking submission and stop requests.

    The final path is created exclusively by the worker and stays readable
    after a crash or error. The worker drains accepted frames in batches on
    normal stop; a non-daemon thread also drains them when the window closes.
    """

    def __init__(self, output, start_epoch, *, backlog=BACKLOG_FRAMES, on_complete=None):
        self.output = Path(output)
        self.start_epoch = start_epoch
        self._backlog = backlog
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._pending: deque[tuple[FrameRecord, float]] = deque()
        self.finishing = threading.Event()
        self.done = threading.Event()
        self.error = None
        self.frames = 0
        self._on_complete = on_complete
        self.thread = threading.Thread(target=self._run, name="raw-trc-writer", daemon=False)
        self.thread.start()

    def append(self, frame, elapsed):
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

    def finish(self):
        with self._lock:
            self.finishing.set()
            self._wakeup.notify_all()

    def _fail(self, error):
        with self._lock:
            self.error = str(error)
            self.finishing.set()
            self._wakeup.notify_all()

    def status(self):
        if self.error is not None:
            return f"TRC incomplete: {self.output}: {self.error}"
        state = "saved" if self.done.is_set() else "saving" if self.finishing.is_set() else "recording"
        return f"TRC: {state} {self.output.name}, {self.frames} frames"

    def _take_batch(self):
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

    def _run(self):
        try:
            with self.output.open("x", encoding="ascii", newline="", buffering=IO_BUFFER_BYTES) as stream:
                stream.write(header(self.start_epoch))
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
    """The receive-side clock and raw sink of the current MLG recording."""

    def __init__(self):
        self._lock = threading.Lock()
        self.clock = None
        self.writer = None
        self.retiring = []

    def start(self, output, start_epoch, started, *, on_complete=None):
        with self._lock:
            if self.writer is not None:
                self.retiring.append(self.writer)
                if len(self.retiring) > 2:
                    # Keep only the most recent retiring writers so old failures do not leak.
                    self.retiring = [
                        w for w in self.retiring if not w.done.is_set()
                    ] + [w for w in self.retiring if w.done.is_set()][-2:]
            self.clock = FrameClock(started)
            self.writer = RawLogWriter(output, start_epoch, on_complete=on_complete)
            return self.clock

    def capture(self, frame, *, stamp: bool = True):
        # No disk operation or UI call occurs under this lock or in recv.
        if self.clock is None:
            return frame
        with self._lock:
            clock = self.clock
            if clock is None:
                return frame
            elapsed = clock.elapsed(frame, frame.received_monotonic)
            if elapsed is None:
                return frame
            self.writer.append(frame, elapsed)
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
        )

    def stop(self):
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

    def status(self):
        # A previous recording can still be draining when the next one starts.
        # Keep its failure visible alongside the current recording's state.
        with self._lock:
            self.retiring = [writer for writer in self.retiring
                             if not writer.done.is_set() or writer.error is not None]
            writers = [*self.retiring, *([self.writer] if self.writer else [])]
            return " | ".join(writer.status() for writer in writers)
