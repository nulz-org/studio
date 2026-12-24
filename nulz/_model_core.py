"""Core telemetry data records, frame clock, rate windows, and drive observer."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.acceleration import AccelerationTimer

if TYPE_CHECKING:
    from collections import deque
    from collections.abc import Mapping, Sequence

DEFAULT_BITRATE = 500_000
MIN_CAN_BITRATE = 20_000
MAX_CAN_BITRATE = 8_000_000
LEGACY_KLINE_BAUDRATES: frozenset[int] = frozenset({4_800, 9_600, 10_400, 19_200, 38_400, 57_600})
FRAME_CLOCK_TOLERANCE_SECONDS = 1.0
RATE_WINDOW_SECONDS = 2.0
BASE_TICK_SECONDS = 0.01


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
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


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


@dataclass(frozen=True, slots=True)
class FrameRecord:
    """One captured or replayed CAN frame."""

    arbitration_id: int
    data: bytes
    timestamp: float | None = None
    received_monotonic: float | None = None
    is_extended_id: bool = False
    is_remote_frame: bool = False
    is_error_frame: bool = False
    dlc: int | None = None
    recording_started: float | None = None
    recording_elapsed: float | None = None


@dataclass(frozen=True, slots=True)
class SnapshotRecord:
    """One decoded telemetry snapshot row (from replay, demo, or protocol poll)."""

    timestamp: float
    values: Mapping[str, Any]
    received_monotonic: float | None = None
    logparam_values: Mapping[str, Any] | None = None
    decoded: bool = False


class FrameClock:
    """Monotonic recording clock that preserves driver timestamps when consistent."""

    def __init__(self, started: float) -> None:
        self.started = float(started)
        self._source_origin: float | None = None
        self._last_elapsed: float = 0.0

    def _source_elapsed(self, ts_val: float, mono_elapsed: float | None) -> float:
        if self._source_origin is None:
            self._source_origin = ts_val - mono_elapsed if mono_elapsed is not None else ts_val
        src_elapsed = ts_val - self._source_origin
        if mono_elapsed is None or abs(src_elapsed - mono_elapsed) <= FRAME_CLOCK_TOLERANCE_SECONDS:
            return max(0.0, src_elapsed)
        self._source_origin = ts_val - mono_elapsed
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
            chosen = max(0.0, mono_elapsed)
        else:
            chosen = self._last_elapsed

        if chosen < self._last_elapsed:
            chosen = self._last_elapsed
        else:
            self._last_elapsed = chosen
        return chosen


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
