"""Core telemetry data records, frame clock, rate windows, and drive observer."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz_studio_sdk.records import (
    DEFAULT_BITRATE,  # noqa: F401
    FrameRecord,  # noqa: TC002
    SnapshotRecord,  # noqa: F401
)

from nulz.acceleration import AccelerationTimer

if TYPE_CHECKING:
    from collections import deque
    from collections.abc import Sequence

MIN_CAN_BITRATE = 20_000
MAX_CAN_BITRATE = 8_000_000
LEGACY_KLINE_BAUDRATES: frozenset[int] = frozenset({4_800, 9_600, 10_400, 19_200, 38_400, 57_600})
FRAME_CLOCK_TOLERANCE_SECONDS = 1.0
RATE_WINDOW_SECONDS = 2.0
BASE_TICK_SECONDS = 0.01
DEFAULT_CAN_SNAPSHOT_INTERVAL_S = 0.010


def is_valid_live_can_bitrate(rate: int) -> bool:
    """Return True when ``rate`` is a valid live CAN bitrate (excluding legacy K-Line bauds)."""
    return MIN_CAN_BITRATE <= rate <= MAX_CAN_BITRATE and rate not in LEGACY_KLINE_BAUDRATES


def format_bitrate_label(rate: int, *, can_unit: str = "kbit/s") -> str:
    """Format a CAN or K-Line bus rate without truncating non-multiple-of-1000 values."""
    if is_valid_live_can_bitrate(rate):
        if rate % 1000 == 0:
            return f"{rate // 1000} {can_unit}"
        khz = f"{rate / 1000:.3f}".rstrip("0").rstrip(".")
        return f"{khz} {can_unit}"
    return f"{rate} baud"


def _finite(value: object) -> bool:
    """Return True if ``value`` is a finite int or float (excluding bool)."""
    if isinstance(value, float):
        return math.isfinite(value)
    if type(value) is int:
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, int)


def _trim_window(
    times: deque[float],
    now: float,
    window: float = RATE_WINDOW_SECONDS,
) -> None:
    """Drop timestamps older than ``now - window`` from the left of ``times``."""
    cutoff = float(now) - float(window)
    while times and times[0] < cutoff:
        times.popleft()


def _window_rate(
    times: deque[float],
    now: float,
    window: float = RATE_WINDOW_SECONDS,
) -> float:
    """Return the rolling event frequency in Hz over ``window`` seconds."""
    _trim_window(times, now, window)
    count = len(times)
    if count <= 0:
        return 0.0
    if count == 1:
        span = max(0.25, min(float(window), float(now) - times[0]))
        return 1.0 / span if span > 0.0 else 0.0
    span = float(now) - times[0]
    effective = max(span, min(float(window), 0.25))
    return (count - 1) / effective if effective > 0.0 else 0.0


class FrameClock:
    """Monotonic recording clock that preserves driver timestamps when consistent.

    Adapters without hardware CAN timestamps (such as Scanmatik 2 / 2 Pro over
    ``0x1C``) supply monotonic host-paced sub-batch timestamps; ``FrameClock``
    anchors them to ``started`` while enforcing non-decreasing elapsed time and
    guarding against clock steps beyond ``FRAME_CLOCK_TOLERANCE_SECONDS``.
    """

    def __init__(self, started: float) -> None:
        self.started = float(started)
        self._source_origin: float | None = None
        self._source_mono_offset: float = 0.0
        self._last_elapsed: float = 0.0

    def _source_elapsed(self, ts_val: float, mono_elapsed: float | None) -> float:
        if self._source_origin is None:
            self._source_origin = ts_val - mono_elapsed if mono_elapsed is not None else ts_val
        src_elapsed = ts_val - self._source_origin
        if mono_elapsed is None:
            return max(0.0, src_elapsed)
        offset = src_elapsed - mono_elapsed
        if abs(offset) <= FRAME_CLOCK_TOLERANCE_SECONDS:
            self._source_mono_offset = offset
            return max(0.0, src_elapsed)
        self._source_origin = ts_val - mono_elapsed
        self._source_mono_offset = 0.0
        return max(0.0, mono_elapsed)

    def elapsed(
        self,
        frame: FrameRecord,
        received_monotonic: float | None = None,
    ) -> float | None:
        """Return non-decreasing elapsed seconds since ``started``, or None if prior."""
        recv = (
            float(received_monotonic)
            if received_monotonic is not None
            else (float(frame.received_monotonic) if frame.received_monotonic is not None else None)
        )
        mono_elapsed: float | None = None
        if recv is not None:
            mono_elapsed = recv - self.started
            if mono_elapsed < 0.0:
                return None

        src_ts = frame.timestamp
        if src_ts is not None and _finite(src_ts):
            chosen = self._source_elapsed(float(src_ts), mono_elapsed)
        elif mono_elapsed is not None:
            chosen = max(0.0, mono_elapsed + self._source_mono_offset)
        else:
            chosen = self._last_elapsed

        if chosen < self._last_elapsed:
            chosen = self._last_elapsed
        else:
            self._last_elapsed = chosen
        return chosen


CanTimeDomain = Literal["recording_elapsed", "hw_ts", "mono"]


@dataclass(frozen=True, slots=True)
class PendingCanSnapshot:
    """Deferred CAN frame state awaiting emission on the domain snapshot cadence."""

    frame: FrameRecord
    frame_now: float
    sample_ts: float
    domain_time: float
    time_domain: CanTimeDomain
    decoded: bool


class CanSnapshotCoalescer:
    """Coalesce frame-by-frame CAN updates onto a trailing-edge accumulation window.

    Decoded CAN frames arriving within ``min_interval_s`` of the first frame in
    the current window accumulate in ``TelemetryModel`` before any snapshot is
    emitted, keeping multi-frame ECU bursts and USB RX batches coherent across
    both batched and per-frame adapters regardless of inbox drain slice boundaries.
    """

    def __init__(self, min_interval_s: float = DEFAULT_CAN_SNAPSHOT_INTERVAL_S) -> None:
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._pending: PendingCanSnapshot | None = None
        self._window_start_time: float | None = None
        self._window_start_mono: float | None = None
        self._window_time_domain: CanTimeDomain | None = None
        self._last_emit_time: float | None = None
        self._last_emit_mono: float | None = None
        self._last_emit_time_domain: CanTimeDomain | None = None
        self._seen_nonzero_ts: bool = False

    @property
    def min_interval_s(self) -> float:
        return self._min_interval_s

    @min_interval_s.setter
    def min_interval_s(self, value: float) -> None:
        self._min_interval_s = max(0.0, float(value))

    @property
    def has_pending(self) -> bool:
        return self._pending is not None

    def _discard_pending(self) -> None:
        self._pending = None
        self._window_start_time = None
        self._window_start_mono = None
        self._window_time_domain = None

    def reset(self) -> None:
        """Clear pending state, cadence anchors, and clock source tracking."""
        self.reset_cadence_anchor()
        self._seen_nonzero_ts = False

    def reset_cadence_anchor(self) -> None:
        """Clear pending frame, active window, and last-emit anchor."""
        self._discard_pending()
        self._last_emit_time = None
        self._last_emit_mono = None
        self._last_emit_time_domain = None

    def _resolve_frame_time(
        self,
        frame: FrameRecord,
        frame_now: float,
    ) -> tuple[float, float, CanTimeDomain]:
        mono = float(frame_now)
        if frame.recording_elapsed is not None and _finite(frame.recording_elapsed):
            rec_t = float(frame.recording_elapsed)
            return rec_t, rec_t, "recording_elapsed"
        ts = frame.timestamp
        if ts is not None and _finite(ts):
            ts_f = float(ts)
            if ts_f != 0.0:
                self._seen_nonzero_ts = True
                return ts_f, ts_f, "hw_ts"
            if self._seen_nonzero_ts:
                return ts_f, ts_f, "hw_ts"
            return mono, mono, "mono"
        return mono, mono, "mono"

    def _window_threshold(self) -> float:
        eps = min(1e-6, self._min_interval_s * 1e-3)
        return self._min_interval_s - eps

    def _is_due_since_last_emit(self, candidate: PendingCanSnapshot) -> bool:
        if self._min_interval_s <= 0.0 or self._last_emit_time is None:
            return True
        threshold = self._window_threshold()
        if candidate.time_domain != self._last_emit_time_domain:
            if self._last_emit_mono is None:
                return True
            dt_mono = candidate.frame_now - self._last_emit_mono
            return dt_mono < 0.0 or dt_mono >= threshold
        dt = candidate.domain_time - self._last_emit_time
        return dt < 0.0 or dt >= threshold

    def _consume_pending(self) -> PendingCanSnapshot | None:
        pending = self._pending
        if pending is None:
            return None
        self._discard_pending()
        self._last_emit_time = pending.domain_time
        self._last_emit_mono = pending.frame_now
        self._last_emit_time_domain = pending.time_domain
        return pending

    def before_frame(
        self,
        frame: FrameRecord,
        frame_now: float,
    ) -> PendingCanSnapshot | None:
        """Flush the pending window before mutating the model when the next frame exits it."""
        pending = self._pending
        if pending is None:
            return None
        if self._min_interval_s <= 0.0:
            return self._consume_pending()
        domain_time, _sample_ts, time_domain = self._resolve_frame_time(frame, frame_now)
        if time_domain != self._window_time_domain or self._window_start_time is None:
            return self._consume_pending()
        dt = domain_time - self._window_start_time
        if dt < 0.0 or dt >= self._window_threshold():
            return self._consume_pending()
        return None

    def record_frame(
        self,
        frame: FrameRecord,
        frame_now: float,
        *,
        decoded: bool,
    ) -> None:
        """Record a decoded CAN frame into the active trailing-edge coalescing window."""
        mono = float(frame_now)
        domain_time, sample_ts, time_domain = self._resolve_frame_time(frame, mono)
        prev = self._pending
        if prev is None:
            self._window_start_time = domain_time
            self._window_start_mono = mono
            self._window_time_domain = time_domain
        self._pending = PendingCanSnapshot(
            frame=frame,
            frame_now=mono,
            sample_ts=sample_ts,
            domain_time=domain_time,
            time_domain=time_domain,
            decoded=decoded or (prev.decoded if prev is not None else False),
        )

    def flush_if_due(self, *, now: float | None = None) -> PendingCanSnapshot | None:
        """Emit the pending snapshot once the accumulation window or fallback cadence elapses."""
        pending = self._pending
        if pending is None:
            return None
        if self._min_interval_s <= 0.0:
            return self._consume_pending()
        if now is None:
            return self._consume_pending() if self._is_due_since_last_emit(pending) else None
        now_f = float(now)
        if not math.isfinite(now_f):
            return None
        due = (
            self._window_start_mono is None
            or (now_f - self._window_start_mono) >= self._window_threshold()
        )
        return self._consume_pending() if due else None

    def flush_for_stop(self) -> PendingCanSnapshot | None:
        """Flush trailing state on recording stop without emitting a dt = 0 duplicate."""
        pending = self._pending
        if pending is None:
            return None
        if self._last_emit_time is None:
            return self._consume_pending()
        if pending.time_domain != self._last_emit_time_domain:
            if self._last_emit_mono is None or (pending.frame_now - self._last_emit_mono) > 1e-6:
                return self._consume_pending()
            self._discard_pending()
            return None
        if (pending.domain_time - self._last_emit_time) > 1e-6:
            return self._consume_pending()
        self._discard_pending()
        return None


@dataclass(frozen=True)
class LiveStats:
    """Rolling telemetry throughput and stream health counters."""

    snapshot_hz: float = 0.0
    telemetry_frame_hz: float = 0.0
    completed_groups: int = 0
    missed_snapshots: int = 0
    unexpected_tick_steps: int = 0
    producer_restarts: int = 0
    incomplete_groups: int = 0
    malformed_frames: int = 0
    schema_mismatches: int = 0
    error_frames: int = 0
    last_snapshot_age: float | None = None


class DriveObserver:
    """Universal drive-metrics observer wrapping ``AccelerationTimer``."""

    def __init__(
        self,
        ranges: Sequence[tuple[float, float]] | None = None,
    ) -> None:
        self.acceleration = AccelerationTimer(ranges)

    def clone(self) -> DriveObserver:
        copy_obj = DriveObserver.__new__(DriveObserver)
        copy_obj.acceleration = self.acceleration.clone()
        return copy_obj

    def reset(self) -> None:
        self.acceleration = AccelerationTimer(self.acceleration.ranges)

    def update_speed(self, time_s: float, speed_kmh: float) -> None:
        if _finite(time_s) and _finite(speed_kmh):
            self.acceleration.speed(float(time_s), float(speed_kmh))

    def derived_values(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for run in self.acceleration.runs:
            result = run.last
            if result is None:
                continue
            if run.name == "0-100":
                out["zero_to_100_s"] = result.seconds
            elif run.name == "100-200":
                out["hundred_to_200_s"] = result.seconds
        return out
