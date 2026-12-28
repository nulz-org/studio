"""Background spool drainer and bounded PostHog SDK shutdown helpers."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz._analytics_http import BatchSendOutcome
from nulz._analytics_spool import (
    DEFAULT_MAX_BATCH_BYTES,
    DiskEventSpool,
    SpoolBusyError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_FLUSH_AT = 50
DEFAULT_FLUSH_INTERVAL_SECONDS = 10.0
DEFAULT_STARTUP_DRAIN_DELAY_SECONDS = 2.0
DEFAULT_BACKOFF_INITIAL_SECONDS = 30.0
DEFAULT_BACKOFF_MAX_SECONDS = 300.0
DEFAULT_BATCH_PACING_SECONDS = 1.0  # <= 60 req/min, aligned with ingest.nulz.org

_BUSY_RETRY_BASE_SECONDS = 0.25
_BUSY_RETRY_MAX_SECONDS = 5.0
_MAX_CONSECUTIVE_CLIENT_DROPS = 3

__all__ = [
    "DEFAULT_BACKOFF_INITIAL_SECONDS",
    "DEFAULT_BACKOFF_MAX_SECONDS",
    "DEFAULT_BATCH_PACING_SECONDS",
    "DEFAULT_FLUSH_AT",
    "DEFAULT_FLUSH_INTERVAL_SECONDS",
    "DEFAULT_STARTUP_DRAIN_DELAY_SECONDS",
    "SpoolWorker",
    "ignore_posthog_error",
    "silence_posthog_logger",
    "stop_posthog_client",
]


def ignore_posthog_error(*_args: object, **_kwargs: object) -> None:
    return


def _discard_lane_queue(lane: object) -> None:
    queue = getattr(lane, "queue", None)
    if queue is None:
        return
    get_nowait = getattr(queue, "get_nowait", None)
    task_done = getattr(queue, "task_done", None)
    if not callable(get_nowait):
        return
    while True:
        try:
            get_nowait()
        except Exception:  # noqa: BLE001
            break
        if callable(task_done):
            with contextlib.suppress(Exception):
                task_done()


def _pause_and_discard_lanes(client: object) -> None:
    lanes = getattr(client, "_lanes", ())
    if not isinstance(lanes, (list, tuple)):
        return
    for lane in lanes:
        close_fn = getattr(lane, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
        consumers = getattr(lane, "consumers", ())
        if isinstance(consumers, (list, tuple)):
            for consumer in consumers:
                pause_fn = getattr(consumer, "pause", None)
                if callable(pause_fn):
                    with contextlib.suppress(Exception):
                        pause_fn()
        _discard_lane_queue(lane)


def _quiet_shutdown(client: object) -> None:
    shutdown_fn = getattr(client, "shutdown", None)
    if callable(shutdown_fn):
        with contextlib.suppress(Exception):
            shutdown_fn()


def stop_posthog_client(
    client: object,
    *,
    drain: bool,
    timeout_seconds: float = 1.5,
) -> None:
    """Stop a PostHog SDK client without blocking indefinitely on dead networks."""
    if not drain:
        with contextlib.suppress(Exception):
            setattr(client, "disabled", True)  # noqa: B010
        _pause_and_discard_lanes(client)
        threading.Thread(
            target=_quiet_shutdown,
            args=(client,),
            name="nulz-analytics-optout",
            daemon=True,
        ).start()
        return

    worker = threading.Thread(
        target=_quiet_shutdown,
        args=(client,),
        name="nulz-analytics-shutdown",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=max(0.0, float(timeout_seconds)))
    if worker.is_alive():
        _pause_and_discard_lanes(client)


def silence_posthog_logger() -> None:
    ph_log = logging.getLogger("posthog")
    ph_log.propagate = False
    ph_log.setLevel(logging.CRITICAL + 1)
    if not ph_log.handlers:
        ph_log.addHandler(logging.NullHandler())


@dataclass
class _DrainState:
    batch_limit: int
    consecutive_client_drops: int = 0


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
        max_consecutive_client_drops: int = _MAX_CONSECUTIVE_CLIENT_DROPS,
        clock: Callable[[], float] = time.monotonic,
        on_exit: Callable[[], None] | None = None,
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
        self._max_consecutive_client_drops = max(1, int(max_consecutive_client_drops))
        self._clock = clock
        self._on_exit = on_exit

        self._cond = threading.Condition()
        self._stop_event = threading.Event()
        self._discard_event = threading.Event()
        self._draining_for_stop = False
        self._stop_deadline: float | None = None
        self._since_last_drain = 0
        self._enqueue_gen = 0
        self._consecutive_failures = 0
        self._busy_retries = 0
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

    def is_alive(self) -> bool:
        return self._thread.is_alive()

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
            self._busy_retries = 0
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
            if timeout <= 0.0:
                self._stop_event.set()
                self._cond.notify_all()
            else:
                self._draining_for_stop = True
                self._stop_deadline = self._clock() + timeout
                self._consecutive_failures = 0
                self._busy_retries = 0
                self._next_drain_at = self._clock()
                self._cond.notify_all()
        if timeout <= 0.0:
            self._thread.join(timeout=0.05)
            return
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

    def _wait_for_trigger_locked(self) -> tuple[int, bool] | None:
        while True:
            if self._stop_event.is_set() or self._discard_event.is_set():
                return None
            if self._draining_for_stop or self._flush_completed_gen < self._flush_requested_gen:
                return self._flush_requested_gen, self._draining_for_stop
            if self._next_drain_at is None:
                self._cond.wait()
                continue
            wait_sec = self._next_drain_at - self._clock()
            if wait_sec <= 0:
                return self._flush_requested_gen, self._draining_for_stop
            self._cond.wait(timeout=wait_sec)

    def _run(self) -> None:
        try:
            while True:
                with self._cond:
                    trigger = self._wait_for_trigger_locked()
                if trigger is None:
                    return
                flush_gen, draining_for_stop_started = trigger
                drain_ok, drained_gen = self._drain_loop()

                with self._cond:
                    self._flush_completed_gen = max(self._flush_completed_gen, flush_gen)
                    self._cond.notify_all()
                    if self._stop_event.is_set() or self._discard_event.is_set():
                        return
                    if self._draining_for_stop:
                        deadline_expired = (
                            self._stop_deadline is not None and self._clock() >= self._stop_deadline
                        )
                        needs_final_pass = not deadline_expired and (
                            not draining_for_stop_started
                            or (drain_ok and self._enqueue_gen != drained_gen)
                        )
                        if needs_final_pass:
                            continue
                        self._stop_event.set()
                        self._cond.notify_all()
                        return
        finally:
            if self._on_exit is not None:
                with contextlib.suppress(Exception):
                    self._on_exit()

    def _record_failure(self, retry_after: float | None) -> None:
        with self._cond:
            self._consecutive_failures += 1
            delay = self._next_backoff_delay(retry_after)
            self._next_drain_at = self._clock() + delay

    def _record_busy_retry(self) -> None:
        with self._cond:
            self._busy_retries += 1
            factor = float(1 << min(6, max(0, self._busy_retries - 1)))
            delay = min(
                self._backoff_max,
                _BUSY_RETRY_MAX_SECONDS,
                _BUSY_RETRY_BASE_SECONDS * factor,
            )
            self._next_drain_at = self._clock() + delay

    def _send_and_ack(self, batch: list[dict[str, Any]]) -> tuple[BatchSendOutcome, int]:
        try:
            outcome = self._send_batch(batch)
        except Exception:  # noqa: BLE001
            outcome = BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)
        if self._discard_event.is_set():
            return outcome, 0
        to_remove = outcome.acked_uuids | outcome.dropped_uuids
        if to_remove:
            remaining = self._spool.acknowledge(to_remove)
        elif outcome.split_batch or outcome.retryable_failure:
            remaining = 1
        else:
            remaining = self._spool.pending_count()
        return outcome, remaining

    def _finish_empty_locked(self, seen_gen: int) -> bool:
        if self._enqueue_gen != seen_gen:
            return False
        self._since_last_drain = 0
        self._consecutive_failures = 0
        self._busy_retries = 0
        self._next_drain_at = None
        return True

    def _continue_after_success(self, *, seen_gen: int, remaining: int) -> bool:
        with self._cond:
            self._consecutive_failures = 0
            self._busy_retries = 0
            self._since_last_drain = 0
            if remaining <= 0:
                return not self._finish_empty_locked(seen_gen)
            return self._pace_next_batch_locked()

    def _apply_batch_outcome(
        self,
        state: _DrainState,
        outcome: BatchSendOutcome,
        *,
        batch_len: int,
        seen_gen: int,
        remaining: int,
    ) -> tuple[bool, bool]:
        """Return ``(keep_draining, drain_ok)`` and update ``state`` in place."""
        if outcome.acked_uuids:
            state.batch_limit = self._flush_at
            state.consecutive_client_drops = 0
        elif outcome.dropped_uuids:
            state.consecutive_client_drops += 1
            if state.consecutive_client_drops >= self._max_consecutive_client_drops:
                self._record_failure(None)
                return False, False

        if outcome.split_batch and batch_len > 1:
            state.batch_limit = max(1, batch_len // 2)
            return True, True
        if outcome.retryable_failure:
            self._record_failure(outcome.retry_after_seconds)
            return False, False
        keep_going = self._continue_after_success(seen_gen=seen_gen, remaining=remaining)
        return keep_going, remaining <= 0

    def _drain_loop(self) -> tuple[bool, int]:
        state = _DrainState(batch_limit=self._flush_at)
        last_seen_gen = 0
        while True:
            with self._cond:
                if self._should_abort():
                    return False, last_seen_gen
                seen_gen = self._enqueue_gen
                last_seen_gen = seen_gen
            try:
                batch = self._spool.peek_batch(
                    max_events=state.batch_limit,
                    max_bytes=self._max_batch_bytes,
                )
            except SpoolBusyError:
                self._record_busy_retry()
                return False, seen_gen
            if not batch:
                with self._cond:
                    if self._finish_empty_locked(seen_gen):
                        return True, seen_gen
                continue

            try:
                outcome, remaining = self._send_and_ack(batch)
            except SpoolBusyError:
                self._record_busy_retry()
                return False, seen_gen
            if self._discard_event.is_set():
                return False, seen_gen

            keep_draining, drain_ok = self._apply_batch_outcome(
                state,
                outcome,
                batch_len=len(batch),
                seen_gen=seen_gen,
                remaining=remaining,
            )
            if not keep_draining:
                return drain_ok, seen_gen
