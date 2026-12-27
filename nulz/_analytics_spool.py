"""Durable disk-backed offline spool and background batch drainer for analytics.

Events built and scrubbed by the PostHog SDK are persisted to a bounded JSONL
spool file before network transmission so telemetry and crash reports survive
offline sessions, abrupt shutdowns, and hung/blackhole sockets. Events are
removed from disk only after server acknowledgement (or terminal single-event
rejection), and the spool file is deleted immediately on telemetry opt-out.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz._analytics_http import (
    BatchSendOutcome,
    canonical_uuid,
    parse_timestamp_epoch,
    repair_lone_surrogate_escapes,
    send_v1_batch,
    to_v1_wire_event,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Mapping

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

SPOOL_FILE_NAME = "telemetry_spool.jsonl"

DEFAULT_MAX_SPOOL_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap on disk
DEFAULT_MAX_SPOOL_EVENTS = 5_000
DEFAULT_MAX_EVENT_AGE_SECONDS = 30 * 24 * 3600  # 30 days TTL
MAX_SINGLE_EVENT_BYTES = 128 * 1024  # well below proxy 512 KiB limit
DEFAULT_FLUSH_AT = 20
DEFAULT_MAX_BATCH_BYTES = 256 * 1024
DEFAULT_FLUSH_INTERVAL_SECONDS = 10.0
DEFAULT_STARTUP_DRAIN_DELAY_SECONDS = 2.0
DEFAULT_BACKOFF_INITIAL_SECONDS = 30.0
DEFAULT_BACKOFF_MAX_SECONDS = 300.0
DEFAULT_BATCH_PACING_SECONDS = 0.1

_LOCK_ACQUIRE_TIMEOUT_SECONDS = 0.25
_LOCK_RETRY_STEP_SECONDS = 0.01
_REPLACE_RETRY_ATTEMPTS = 5
_REPLACE_RETRY_DELAY_SECONDS = 0.01

__all__ = [
    "DEFAULT_MAX_EVENT_AGE_SECONDS",
    "DEFAULT_MAX_SPOOL_BYTES",
    "DEFAULT_MAX_SPOOL_EVENTS",
    "MAX_SINGLE_EVENT_BYTES",
    "SPOOL_FILE_NAME",
    "BatchSendOutcome",
    "DiskEventSpool",
    "SpoolWorker",
    "send_v1_batch",
    "to_v1_wire_event",
]


def _serialize_event_line(event: Mapping[str, Any]) -> bytes | None:
    try:
        raw = json.dumps(event, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    return (repair_lone_surrogate_escapes(raw) + "\n").encode("utf-8")


def _chmod_private(path: Path) -> None:
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            path.chmod(0o600)


def _atomic_replace(src: Path, dst: Path) -> None:
    for attempt in range(_REPLACE_RETRY_ATTEMPTS):
        try:
            src.replace(dst)
        except PermissionError:
            if attempt + 1 >= _REPLACE_RETRY_ATTEMPTS:
                raise
            time.sleep(_REPLACE_RETRY_DELAY_SECONDS)
        else:
            return


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Generator[bool, None, None]:
    """Acquire a short-lived cross-process exclusive file lock, failing silently."""
    fd: int | None = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + _LOCK_ACQUIRE_TIMEOUT_SECONDS
        while True:
            try:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(_LOCK_RETRY_STEP_SECONDS)
    except OSError:
        locked = False
    try:
        yield locked
    finally:
        if fd is not None:
            if locked:
                with contextlib.suppress(OSError):
                    if sys.platform == "win32":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _parse_spool_line(
    raw_line: bytes,
    *,
    max_single_event_bytes: int,
    cutoff: float | None,
    seen_uuids: set[str],
) -> tuple[dict[str, Any], bytes] | None:
    stripped = raw_line.strip()
    if not stripped or len(stripped) + 1 > max_single_event_bytes:
        return None
    try:
        parsed = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    ev_uuid = canonical_uuid(parsed.get("uuid"))
    ev_name = parsed.get("event")
    distinct_id = parsed.get("distinct_id")
    if (
        ev_uuid is None
        or ev_uuid in seen_uuids
        or not isinstance(ev_name, str)
        or not ev_name
        or not isinstance(distinct_id, str)
        or not distinct_id
    ):
        return None
    ts_epoch = parse_timestamp_epoch(parsed.get("timestamp"))
    if cutoff is not None and ts_epoch is not None and ts_epoch < cutoff:
        return None
    seen_uuids.add(ev_uuid)
    return parsed, stripped + b"\n"


class DiskEventSpool:
    """Bounded, multi-process-safe JSONL event spool on local disk."""

    def __init__(  # noqa: PLR0913
        self,
        path: Path,
        *,
        max_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
        max_events: int = DEFAULT_MAX_SPOOL_EVENTS,
        max_event_age_seconds: float = DEFAULT_MAX_EVENT_AGE_SECONDS,
        max_single_event_bytes: int = MAX_SINGLE_EVENT_BYTES,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path)
        self._lock_path = self._path.with_name(self._path.name + ".lock")
        self._max_bytes = max(1024, int(max_bytes))
        self._max_events = max(1, int(max_events))
        self._max_event_age_seconds = max(0.0, float(max_event_age_seconds))
        self._max_single_event_bytes = max(512, int(max_single_event_bytes))
        self._wall_clock = wall_clock
        self._mem_lock = threading.Lock()
        self._approx_lines: int | None = None

    @property
    def path(self) -> Path:
        return self._path

    def _parse_valid_entries_locked(
        self,
        now_epoch: float,
    ) -> tuple[list[tuple[dict[str, Any], bytes]], bool]:
        if not self._path.is_file():
            self._approx_lines = 0
            return [], False
        try:
            raw_bytes = self._path.read_bytes()
        except OSError:
            return [], False

        entries: list[tuple[dict[str, Any], bytes]] = []
        dirty = False
        seen_uuids: set[str] = set()
        cutoff = (
            now_epoch - self._max_event_age_seconds if self._max_event_age_seconds > 0 else None
        )
        for raw_line in raw_bytes.splitlines():
            entry = _parse_spool_line(
                raw_line,
                max_single_event_bytes=self._max_single_event_bytes,
                cutoff=cutoff,
                seen_uuids=seen_uuids,
            )
            if entry is None:
                dirty = True
            else:
                entries.append(entry)
        return entries, dirty

    def _trim_to_limits(
        self,
        entries: list[tuple[dict[str, Any], bytes]],
    ) -> tuple[list[tuple[dict[str, Any], bytes]], bool]:
        trimmed = False
        if len(entries) > self._max_events:
            entries = entries[-self._max_events :]
            trimmed = True
        total_bytes = sum(len(line) for _, line in entries)
        if total_bytes > self._max_bytes:
            kept_rev: list[tuple[dict[str, Any], bytes]] = []
            running = 0
            for item in reversed(entries):
                line_len = len(item[1])
                if kept_rev and running + line_len > self._max_bytes:
                    break
                if line_len <= self._max_bytes:
                    kept_rev.append(item)
                    running += line_len
            kept_rev.reverse()
            entries = kept_rev
            trimmed = True
        return entries, trimmed

    def _rewrite_locked(self, entries: list[tuple[dict[str, Any], bytes]]) -> None:
        if not entries:
            with contextlib.suppress(OSError):
                if self._path.is_file():
                    self._path.unlink()
            self._approx_lines = 0
            return
        tmp_path = self._path.with_name(
            f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tmp_path.open("wb") as handle:
                for _, line in entries:
                    handle.write(line)
                handle.flush()
            _chmod_private(tmp_path)
            _atomic_replace(tmp_path, self._path)
            self._approx_lines = len(entries)
        except OSError:
            with contextlib.suppress(OSError):
                if tmp_path.is_file():
                    tmp_path.unlink()

    def append(self, event: Mapping[str, Any]) -> bool:
        """Persist a single event to the spool, enforcing size and count limits."""
        wire = to_v1_wire_event(event)
        if wire is None:
            return False
        line = _serialize_event_line(wire)
        if line is None or len(line) > self._max_single_event_bytes or len(line) > self._max_bytes:
            return False

        with self._mem_lock, _exclusive_file_lock(self._lock_path) as locked:
            if not locked:
                return False
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                created = not self._path.exists()
                with self._path.open("ab") as handle:
                    handle.write(line)
                    handle.flush()
                if created:
                    _chmod_private(self._path)
                    self._approx_lines = 1
                elif self._approx_lines is not None:
                    self._approx_lines += 1
                else:
                    self._approx_lines = self._path.read_bytes().count(b"\n")
                file_size = self._path.stat().st_size
            except OSError:
                return False

            needs_compact = file_size > self._max_bytes or (
                self._approx_lines is not None and self._approx_lines > self._max_events
            )
            if needs_compact:
                entries, dirty = self._parse_valid_entries_locked(self._wall_clock())
                entries, trimmed = self._trim_to_limits(entries)
                if dirty or trimmed:
                    self._rewrite_locked(entries)
                else:
                    self._approx_lines = len(entries)
            return True

    def peek_batch(
        self,
        *,
        max_events: int = DEFAULT_FLUSH_AT,
        max_bytes: int = DEFAULT_MAX_BATCH_BYTES,
    ) -> list[dict[str, Any]]:
        """Return the oldest valid batch without removing it from disk."""
        limit_events = max(1, int(max_events))
        limit_bytes = max(1024, int(max_bytes))
        with self._mem_lock, _exclusive_file_lock(self._lock_path) as locked:
            if not locked or not self._path.is_file():
                return []
            entries, dirty = self._parse_valid_entries_locked(self._wall_clock())
            entries, trimmed = self._trim_to_limits(entries)
            if dirty or trimmed:
                self._rewrite_locked(entries)
            else:
                self._approx_lines = len(entries)
            if not entries:
                return []

            batch: list[dict[str, Any]] = []
            running_bytes = 0
            for item, line in entries:
                if len(batch) >= limit_events:
                    break
                if batch and running_bytes + len(line) > limit_bytes:
                    break
                batch.append(item)
                running_bytes += len(line)
            return batch

    def acknowledge(self, uuids: Collection[str]) -> int:
        """Remove acknowledged event UUIDs from disk and return remaining event count."""
        ack_set = {canonical for u in uuids if (canonical := canonical_uuid(u)) is not None}
        if not ack_set:
            return self.pending_count()
        with self._mem_lock, _exclusive_file_lock(self._lock_path) as locked:
            if not locked or not self._path.is_file():
                return 0
            entries, _dirty = self._parse_valid_entries_locked(self._wall_clock())
            remaining = [
                (item, line)
                for item, line in entries
                if canonical_uuid(item.get("uuid")) not in ack_set
            ]
            remaining, _trimmed = self._trim_to_limits(remaining)
            self._rewrite_locked(remaining)
            return len(remaining)

    def has_pending(self) -> bool:
        with self._mem_lock:
            try:
                return self._path.is_file() and self._path.stat().st_size > 0
            except OSError:
                return False

    def pending_count(self) -> int:
        with self._mem_lock, _exclusive_file_lock(self._lock_path) as locked:
            if not locked or not self._path.is_file():
                return 0
            entries, dirty = self._parse_valid_entries_locked(self._wall_clock())
            entries, trimmed = self._trim_to_limits(entries)
            if dirty or trimmed:
                self._rewrite_locked(entries)
            else:
                self._approx_lines = len(entries)
            return len(entries)

    def clear(self) -> None:
        """Delete the spool file immediately (used on telemetry opt-out)."""
        with self._mem_lock:
            if not self._path.exists():
                self._approx_lines = 0
                return
            with _exclusive_file_lock(self._lock_path):
                with contextlib.suppress(OSError):
                    if self._path.is_file():
                        self._path.unlink()
                self._approx_lines = 0


class SpoolWorker:
    """Single daemon thread draining ``DiskEventSpool`` with backoff and bounded stop."""

    def __init__(  # noqa: PLR0913
        self,
        spool: DiskEventSpool,
        send_batch: Callable[[list[dict[str, Any]]], BatchSendOutcome],
        *,
        flush_at: int = DEFAULT_FLUSH_AT,
        max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL_SECONDS,
        startup_drain_delay: float = DEFAULT_STARTUP_DRAIN_DELAY_SECONDS,
        backoff_initial: float = DEFAULT_BACKOFF_INITIAL_SECONDS,
        backoff_max: float = DEFAULT_BACKOFF_MAX_SECONDS,
        batch_pacing: float = DEFAULT_BATCH_PACING_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._spool = spool
        self._send_batch = send_batch
        self._flush_at = max(1, int(flush_at))
        self._max_batch_bytes = max(1024, int(max_batch_bytes))
        self._flush_interval = max(0.05, float(flush_interval))
        self._startup_drain_delay = max(0.0, float(startup_drain_delay))
        self._backoff_initial = max(0.05, float(backoff_initial))
        self._backoff_max = max(self._backoff_initial, float(backoff_max))
        self._batch_pacing = max(0.0, float(batch_pacing))
        self._clock = clock

        self._cond = threading.Condition()
        self._stop_event = threading.Event()
        self._discard_event = threading.Event()
        self._draining_for_stop = False
        self._stop_deadline: float | None = None
        self._since_last_drain = 0
        self._enqueue_gen = 0
        self._consecutive_failures = 0
        self._next_drain_at: float | None = None
        self._flush_requested_gen = 0
        self._flush_completed_gen = 0
        self._thread = threading.Thread(
            target=self._run,
            name="nulz-analytics-spool",
            daemon=True,
        )

    def start(self) -> None:
        with self._cond:
            if self._spool.has_pending():
                self._next_drain_at = self._clock() + self._startup_drain_delay
        self._thread.start()

    def notify_enqueued(self) -> None:
        now = self._clock()
        with self._cond:
            if self._stop_event.is_set() or self._discard_event.is_set():
                return
            self._enqueue_gen += 1
            self._since_last_drain += 1
            if self._consecutive_failures == 0:
                if self._since_last_drain >= self._flush_at:
                    self._next_drain_at = now
                elif self._next_drain_at is None:
                    self._next_drain_at = now + self._flush_interval
            self._cond.notify_all()

    def flush(self, timeout_seconds: float = 1.5) -> None:
        deadline = self._clock() + max(0.0, float(timeout_seconds))
        with self._cond:
            if self._stop_event.is_set() or self._discard_event.is_set():
                return
            self._flush_requested_gen += 1
            target = self._flush_requested_gen
            self._consecutive_failures = 0
            self._next_drain_at = self._clock()
            self._cond.notify_all()
            while self._flush_completed_gen < target and not self._stop_event.is_set():
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

    def stop(self, *, drain: bool, timeout_seconds: float = 1.5) -> None:
        timeout = max(0.0, float(timeout_seconds))
        with self._cond:
            if not drain:
                self._stop_event.set()
                self._discard_event.set()
                self._cond.notify_all()
                return
            self._draining_for_stop = True
            self._stop_deadline = self._clock() + timeout
            self._consecutive_failures = 0
            self._next_drain_at = self._clock()
            self._cond.notify_all()
        self._thread.join(timeout=timeout)
        with self._cond:
            self._stop_event.set()
            self._cond.notify_all()

    def _next_backoff_delay(self, retry_after: float | None) -> float:
        factor = float(1 << min(16, max(0, self._consecutive_failures - 1)))
        delay = min(self._backoff_max, self._backoff_initial * factor)
        if retry_after is not None:
            delay = min(self._backoff_max, max(delay, retry_after))
        return delay

    def _should_abort(self) -> bool:
        if self._stop_event.is_set() or self._discard_event.is_set():
            return True
        return (
            self._draining_for_stop
            and self._stop_deadline is not None
            and self._clock() >= self._stop_deadline
        )

    def _pace_next_batch_locked(self) -> bool:
        if self._should_abort():
            return False
        if self._batch_pacing > 0:
            pace = self._batch_pacing
            if self._draining_for_stop and self._stop_deadline is not None:
                pace = min(pace, max(0.0, self._stop_deadline - self._clock()))
            if pace > 0:
                self._cond.wait(timeout=pace)
        return not self._should_abort()

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._stop_event.is_set() or self._discard_event.is_set():
                        return
                    if (
                        self._draining_for_stop
                        or self._flush_completed_gen < self._flush_requested_gen
                    ):
                        flush_gen = self._flush_requested_gen
                        break
                    if self._next_drain_at is None:
                        self._cond.wait()
                        continue
                    wait_sec = self._next_drain_at - self._clock()
                    if wait_sec <= 0:
                        flush_gen = self._flush_requested_gen
                        break
                    self._cond.wait(timeout=wait_sec)

            self._drain_loop()

            with self._cond:
                self._flush_completed_gen = max(self._flush_completed_gen, flush_gen)
                self._cond.notify_all()
                if (
                    self._draining_for_stop
                    or self._stop_event.is_set()
                    or self._discard_event.is_set()
                ):
                    self._stop_event.set()
                    self._cond.notify_all()
                    return

    def _record_failure(self, retry_after: float | None) -> None:
        with self._cond:
            self._consecutive_failures += 1
            delay = self._next_backoff_delay(retry_after)
            self._next_drain_at = self._clock() + delay

    def _send_and_ack(self, batch: list[dict[str, Any]]) -> tuple[BatchSendOutcome, int]:
        try:
            outcome = self._send_batch(batch)
        except Exception:  # noqa: BLE001
            outcome = BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)
        if self._discard_event.is_set():
            return outcome, 0
        remaining = (
            self._spool.acknowledge(outcome.acked_uuids)
            if outcome.acked_uuids
            else self._spool.pending_count()
        )
        return outcome, remaining

    def _finish_empty_locked(self, seen_gen: int) -> bool:
        if self._enqueue_gen != seen_gen:
            return False
        self._since_last_drain = 0
        self._consecutive_failures = 0
        self._next_drain_at = None
        return True

    def _continue_after_success(self, *, seen_gen: int, remaining: int) -> bool:
        with self._cond:
            self._consecutive_failures = 0
            self._since_last_drain = 0
            if remaining <= 0:
                return not self._finish_empty_locked(seen_gen)
            return self._pace_next_batch_locked()

    def _drain_loop(self) -> None:
        batch_limit = self._flush_at
        while True:
            with self._cond:
                if self._should_abort():
                    return
                seen_gen = self._enqueue_gen
            batch = self._spool.peek_batch(
                max_events=batch_limit,
                max_bytes=self._max_batch_bytes,
            )
            if not batch:
                with self._cond:
                    if self._finish_empty_locked(seen_gen):
                        return
                continue

            outcome, remaining = self._send_and_ack(batch)
            if self._discard_event.is_set():
                return
            if outcome.acked_uuids:
                batch_limit = self._flush_at
            if outcome.split_batch and len(batch) > 1:
                batch_limit = max(1, len(batch) // 2)
                continue
            if outcome.retryable_failure:
                self._record_failure(outcome.retry_after_seconds)
                return
            if not self._continue_after_success(seen_gen=seen_gen, remaining=remaining):
                return
