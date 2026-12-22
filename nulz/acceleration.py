"""Time speed-interval acceleration runs (such as 0-100 and 100-200 km/h) from vehicle speed.

A 0-N run is armed at standstill and starts at the first sample above zero;
a rolling run is armed below its arm threshold and starts where speed crosses
its start speed. Each run ends where speed crosses its end speed, with both
crossings interpolated linearly between adjacent samples. A run that returns
to standstill, loses more than DROP_KMH from its peak, stalls for STALL_SECONDS,
exceeds its time limit, or encounters a sample gap is discarded.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

DROP_KMH = 2.0
STALL_SECONDS = 2.0
MAX_SAMPLE_GAP_SECONDS = 0.5
DEFAULT_RANGES: tuple[tuple[float, float], ...] = ((0.0, 100.0), (100.0, 200.0))


def _format_speed(value: float) -> str:
    numeric = float(value)
    if numeric.is_integer():
        return str(int(numeric))
    return f"{numeric:g}"


def range_name(from_kmh: float, to_kmh: float) -> str:
    """Canonical timer range label, e.g. ``0-100`` or ``60-130``."""
    return f"{_format_speed(from_kmh)}-{_format_speed(to_kmh)}"


def make_speed_run(
    from_kmh: float,
    to_kmh: float,
    *,
    name: str | None = None,
    arm_below_kmh: float | None = None,
    max_seconds: float | None = None,
) -> SpeedRun:
    """Construct a SpeedRun for an arbitrary ``from_kmh < to_kmh`` interval."""
    start = float(from_kmh)
    end = float(to_kmh)
    if not (math.isfinite(start) and math.isfinite(end)) or start < 0.0 or end <= start:
        raise ValueError(f"invalid speed range: {from_kmh!r}..{to_kmh!r}")
    label = range_name(start, end) if name is None else str(name)
    if arm_below_kmh is None:
        arm_below = 0.0 if start == 0.0 else max(0.0, start - 3.0)
    else:
        arm_below = float(arm_below_kmh)
    if max_seconds is None:
        if start == 0.0 and end == 100.0:
            limit = 30.0
        elif start == 100.0 and end == 200.0:
            limit = 60.0
        else:
            limit = max(30.0, (end - start) * 0.6)
    else:
        limit = float(max_seconds)
    return SpeedRun(label, start, end, arm_below, limit)


@dataclass(frozen=True)
class RunResult:
    seconds: float
    finished_at: float


def _crossing(
    previous: tuple[float, float],
    current: tuple[float, float],
    speed: float,
) -> float:
    (time0, speed0), (time1, speed1) = previous, current
    if speed1 == speed0:
        return time1
    return time0 + (speed - speed0) * (time1 - time0) / (speed1 - speed0)


class SpeedRun:
    """Time one speed interval, keeping the last and the best result."""

    def __init__(
        self,
        name: str,
        start_kmh: float,
        end_kmh: float,
        arm_below_kmh: float,
        max_seconds: float,
    ) -> None:
        self.name = name
        self.start_kmh = start_kmh
        self.end_kmh = end_kmh
        self.arm_below_kmh = arm_below_kmh
        self.max_seconds = max_seconds
        self.state = "idle"
        self.started_at: float | None = None
        self.now: float | None = None
        self.last: RunResult | None = None
        self.best: RunResult | None = None
        self._sample: tuple[float, float] | None = None
        self._peak: float | None = None
        self._peak_at: float | None = None

    def _copy_state_from(self, other: SpeedRun) -> None:
        self.state = other.state
        self.started_at = other.started_at
        self.now = other.now
        self.last = other.last
        self.best = other.best
        self._sample = other._sample
        self._peak = other._peak
        self._peak_at = other._peak_at

    def clone(self) -> SpeedRun:
        """Return a fast copy of run state for replay checkpoints."""
        copy_obj = SpeedRun(
            self.name,
            self.start_kmh,
            self.end_kmh,
            self.arm_below_kmh,
            self.max_seconds,
        )
        copy_obj._copy_state_from(self)
        return copy_obj

    def _armed_by(self, kmh: float) -> bool:
        if self.start_kmh == 0:
            return kmh <= 0
        return kmh < self.arm_below_kmh

    def _idle(self, kmh: float) -> None:
        self.started_at = None
        self.state = "armed" if self._armed_by(kmh) else "idle"

    def _start(self, time: float, started_at: float, kmh: float) -> None:
        self.state = "running"
        self.started_at = started_at
        self._peak = kmh
        self._peak_at = time

    def elapsed(self) -> float | None:
        """Seconds of the running run up to its latest sample, else None."""
        if self.state != "running" or self.now is None or self.started_at is None:
            return None
        return max(0.0, self.now - self.started_at)

    def reset_results(self) -> None:
        self.last = None
        self.best = None

    def _update_running(
        self,
        time: float,
        kmh: float,
        previous: tuple[float, float] | None,
        current: tuple[float, float],
    ) -> None:
        if self.start_kmh == 0 and kmh <= 0:
            self._idle(kmh)
            return
        if self._peak is None or self._peak_at is None or self.started_at is None:
            self._idle(kmh)
            return
        if kmh > self._peak:
            self._peak = kmh
            self._peak_at = time
        elif self._peak - kmh > DROP_KMH or time - self._peak_at > STALL_SECONDS:
            self._idle(kmh)
            return
        if time - self.started_at > self.max_seconds:
            self._idle(kmh)
            return
        if previous is not None and previous[1] < self.end_kmh <= kmh:
            finished = _crossing(previous, current, self.end_kmh)
            result = RunResult(finished - self.started_at, finished)
            self.last = result
            if self.best is None or result.seconds < self.best.seconds:
                self.best = result
            self._idle(kmh)

    def update(self, time: float, kmh: float) -> None:
        previous = self._sample
        current = (time, kmh)
        self._sample = current
        self.now = time
        if previous is not None and not (0.0 <= time - previous[0] <= MAX_SAMPLE_GAP_SECONDS):
            self._idle(kmh)
            return
        if self.state == "running":
            self._update_running(time, kmh, previous, current)
            return
        if self.state == "idle":
            self._idle(kmh)
            return
        if self.start_kmh == 0:
            if kmh > 0:
                self._start(time, time, kmh)
        elif previous is not None and previous[1] < self.start_kmh <= kmh:
            self._start(time, _crossing(previous, current, self.start_kmh), kmh)


class AccelerationTimer:
    """Run arbitrary speed-interval timers on one speed stream."""

    def __init__(self, ranges: Sequence[tuple[float, float]] | None = None) -> None:
        specs = DEFAULT_RANGES if ranges is None else tuple(ranges)
        seen: set[str] = set()
        runs: list[SpeedRun] = []
        for start_kmh, end_kmh in specs:
            item = make_speed_run(start_kmh, end_kmh)
            if item.name in seen:
                continue
            seen.add(item.name)
            runs.append(item)
        self.runs: tuple[SpeedRun, ...] = tuple(runs)

    def clone(self) -> AccelerationTimer:
        """Return a fast copy of all run states for replay checkpoints."""
        copy_obj = AccelerationTimer.__new__(AccelerationTimer)
        copy_obj.runs = tuple(run.clone() for run in self.runs)
        return copy_obj

    @property
    def ranges(self) -> tuple[tuple[float, float], ...]:
        return tuple((run.start_kmh, run.end_kmh) for run in self.runs)

    def ensure_ranges(self, ranges: Iterable[tuple[float, float]]) -> bool:
        """Add any missing ``(from_kmh, to_kmh)`` intervals without resetting existing runs."""
        existing = {run.name for run in self.runs}
        added: list[SpeedRun] = []
        for start_kmh, end_kmh in ranges:
            item = make_speed_run(start_kmh, end_kmh)
            if item.name in existing:
                continue
            existing.add(item.name)
            added.append(item)
        if not added:
            return False
        self.runs = (*self.runs, *added)
        return True

    def speed(self, time: float, kmh: float) -> None:
        for run in self.runs:
            run.update(time, kmh)

    def reset_results(self, names: Iterable[str] | None = None) -> None:
        selected = None if names is None else set(names)
        for run in self.runs:
            if selected is None or run.name in selected:
                run.reset_results()

    def run(self, name: str) -> SpeedRun:
        for run in self.runs:
            if run.name == name:
                return run
        raise KeyError(name)
