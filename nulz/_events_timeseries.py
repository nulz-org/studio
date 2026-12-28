"""Time-series decimation, gap detection, and rolling ring buffer for events and plots."""

from __future__ import annotations

import math
from array import array
from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DEFAULT_HISTORY_WINDOW_SECONDS = 35.0
DEFAULT_HISTORY_MAX_SAMPLES = 4096
GAP_THRESHOLD_SECONDS = 0.5


@dataclass(frozen=True, slots=True)
class ChannelStats:
    """Window summary statistics for one numeric channel."""

    minimum: float | None
    maximum: float | None
    mean: float | None
    count: int


@dataclass(frozen=True, slots=True)
class SeriesWindow:
    """Time-aligned multi-channel window returned by live or replay history."""

    times: tuple[float, ...] | array[float]
    series: Mapping[str, tuple[float | None, ...] | array[float]]
    gaps: tuple[tuple[float, float], ...]
    t_start: float
    t_end: float
    decimate_provider: object = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class SparklineData:
    """World-time-anchored sparkline samples over ``[t_start, t_end]``."""

    times: tuple[float, ...] | array[float]
    values: tuple[float | None, ...] | array[float]
    t_start: float
    t_end: float


def compute_stats(values: Sequence[float | None]) -> ChannelStats:
    """Compute min, max, and mean over finite values in ``values``."""
    n = len(values)
    if n == 0:
        return ChannelStats(None, None, None, 0)
    if isinstance(values, array):
        total = sum(values)
        if math.isfinite(total):
            return ChannelStats(min(values), max(values), total / n, n)
    minimum = math.inf
    maximum = -math.inf
    total = 0.0
    count = 0
    for item in values:
        if item is None or not math.isfinite(item):
            continue
        minimum = min(minimum, item)
        maximum = max(maximum, item)
        total += item
        count += 1
    if count == 0:
        return ChannelStats(None, None, None, 0)
    return ChannelStats(minimum, maximum, total / count, count)


def _scan_bucket_extrema(
    values: Sequence[float | None],
    start: int,
    end: int,
) -> tuple[int, float, int, float]:
    min_idx = -1
    max_idx = -1
    min_val = math.inf
    max_val = -math.inf
    for idx in range(start, end):
        val = values[idx]
        if val is None or not math.isfinite(val):
            continue
        if val < min_val:
            min_val = val
            min_idx = idx
        if val > max_val:
            max_val = val
            max_idx = idx
    return min_idx, min_val, max_idx, max_val


def _append_bucket_points(
    out_t: list[float] | array[float],
    out_v: list[float | None],
    times: Sequence[float],
    fallback_idx: int,
    extrema: tuple[int, float, int, float],
) -> None:
    min_idx, min_val, max_idx, max_val = extrema
    if min_idx < 0:
        out_t.append(times[fallback_idx])
        out_v.append(None)
    elif min_idx == max_idx:
        out_t.append(times[min_idx])
        out_v.append(min_val)
    elif min_idx < max_idx:
        out_t.append(times[min_idx])
        out_v.append(min_val)
        out_t.append(times[max_idx])
        out_v.append(max_val)
    else:
        out_t.append(times[max_idx])
        out_v.append(max_val)
        out_t.append(times[min_idx])
        out_v.append(min_val)


def decimate_minmax_values(
    values: Sequence[float | None],
    max_points: int,
) -> tuple[float | None, ...]:
    """Bucket min/max decimation for sparklines preserving sharp peaks and missing gaps."""
    n = len(values)
    if max_points <= 0 or n <= max_points:
        return tuple(None if (v is None or math.isnan(v)) else float(v) for v in values)
    buckets = max(1, max_points // 2)
    out_v: list[float | None] = []
    for bucket in range(buckets):
        start = (bucket * n) // buckets
        end = ((bucket + 1) * n) // buckets
        if start >= end:
            continue
        min_idx, min_val, max_idx, max_val = _scan_bucket_extrema(values, start, end)
        if min_idx < 0:
            out_v.append(None)
        elif min_idx == max_idx:
            out_v.append(min_val)
        elif min_idx < max_idx:
            out_v.append(min_val)
            out_v.append(max_val)
        else:
            out_v.append(max_val)
            out_v.append(min_val)
    return tuple(out_v)


def _snap_bin_dt(raw_dt: float) -> float:
    """Round a target time-bin width up to a stable 1/2/2.5/5 * 10^k step."""
    if not math.isfinite(raw_dt) or raw_dt <= 0.0:
        return 0.01
    exp = math.floor(math.log10(raw_dt))
    base = 10.0**exp
    scaled = raw_dt / base
    for mult in (1.0, 2.0, 2.5, 5.0, 10.0):
        if scaled <= mult + 1e-12:
            return mult * base
    return 10.0 * base


def _decimate_by_bin_into(
    times: Sequence[float],
    values: Sequence[float | None],
    bin_dt: float,
    out_t: list[float] | array[float],
    out_v: list[float | None],
) -> None:
    n = len(times)
    if n == 0:
        return
    inv_bin = 1.0 / bin_dt
    non_neg = times[0] >= 0.0
    floor = math.floor

    cur_bin = int(times[0] * inv_bin) if non_neg else floor(times[0] * inv_bin)
    bin_first_idx = 0
    min_idx = -1
    max_idx = -1
    min_val = math.inf
    max_val = -math.inf

    for idx in range(n):
        t_val = times[idx]
        b = int(t_val * inv_bin) if non_neg else floor(t_val * inv_bin)
        if b != cur_bin:
            _append_bucket_points(
                out_t,
                out_v,
                times,
                bin_first_idx,
                (min_idx, min_val, max_idx, max_val),
            )
            cur_bin = b
            bin_first_idx = idx
            min_idx = -1
            max_idx = -1
            min_val = math.inf
            max_val = -math.inf
        val = values[idx]
        if val is None or not math.isfinite(val):
            continue
        if val < min_val:
            min_val = val
            min_idx = idx
        if val > max_val:
            max_val = val
            max_idx = idx
    _append_bucket_points(
        out_t,
        out_v,
        times,
        bin_first_idx,
        (min_idx, min_val, max_idx, max_val),
    )


def decimate_minmax_by_bin(
    times: Sequence[float],
    values: Sequence[float | None],
    bin_dt: float,
) -> tuple[array[float], tuple[float | None, ...]]:
    """Precompute world-time-anchored min/max buckets across an entire series."""
    out_t: array[float] = array("d")
    out_v: list[float | None] = []
    _decimate_by_bin_into(times, values, bin_dt, out_t, out_v)
    return out_t, tuple(out_v)


def decimate_minmax_anchored(
    times: Sequence[float],
    values: Sequence[float | None],
    max_points: int,
    t_start: float,
    t_end: float,
) -> tuple[tuple[float, ...], tuple[float | None, ...]]:
    """World-time-anchored min/max decimation that never phase-shifts as a window scrolls.

    Buckets are aligned to ``floor(t / bin_dt)`` where ``bin_dt`` is a stable
    1/2/2.5/5 * 10^k step derived from ``(t_end - t_start) / (max_points // 2)``.
    Each historical sample stays in the exact same bucket as the window advances,
    eliminating waveform boiling and peak aliasing.
    """
    n = len(times)
    if max_points <= 0 or n <= max_points:
        return tuple(times), tuple(values)
    dt_win = float(t_end) - float(t_start)
    if not math.isfinite(dt_win) or dt_win <= 0.0:
        return decimate_minmax(times, values, max_points)
    buckets = max(1, max_points // 2)
    bin_dt = _snap_bin_dt(dt_win / buckets)
    out_t: list[float] = []
    out_v: list[float | None] = []
    _decimate_by_bin_into(times, values, bin_dt, out_t, out_v)
    return tuple(out_t), tuple(out_v)


def decimate_minmax(
    times: Sequence[float],
    values: Sequence[float | None],
    max_points: int,
) -> tuple[tuple[float, ...], tuple[float | None, ...]]:
    """Bucket min/max decimation preserving sharp peaks and missing gaps.

    When ``len(times) <= max_points``, returns the samples unchanged.
    Otherwise partitions the sequence into ``buckets = max(1, max_points // 2)``
    bins and emits the chronological ``(min, max)`` pair for each non-empty bin
    (or a single ``None`` break when a bin has only missing values).
    """
    n = len(times)
    if max_points <= 0 or n <= max_points:
        return tuple(times), tuple(values)
    buckets = max(1, max_points // 2)
    out_t: list[float] = []
    out_v: list[float | None] = []
    for bucket in range(buckets):
        start = (bucket * n) // buckets
        end = ((bucket + 1) * n) // buckets
        if start >= end:
            continue
        extrema = _scan_bucket_extrema(values, start, end)
        _append_bucket_points(out_t, out_v, times, start, extrema)
    return tuple(out_t), tuple(out_v)


def adaptive_gap_threshold(
    times: Sequence[float],
    base_threshold: float = GAP_THRESHOLD_SECONDS,
) -> float:
    """Scale gap threshold above the nominal cadence for sparse (< 2 Hz) streams."""
    base = max(GAP_THRESHOLD_SECONDS, float(base_threshold))
    n = len(times)
    if n < 3:
        return base
    deltas: list[float] = []
    limit = min(n, 513)
    for index in range(1, limit):
        dt = times[index] - times[index - 1]
        if math.isfinite(dt) and dt > 0.0:
            deltas.append(dt)
    if len(deltas) < 2:
        return base
    deltas.sort()
    median_dt = deltas[len(deltas) // 2]
    if median_dt > base * 0.4:
        return max(base, median_dt * 3.0)
    return base


def detect_gaps(
    times: Sequence[float],
    threshold: float = GAP_THRESHOLD_SECONDS,
) -> tuple[tuple[float, float], ...]:
    """Return ``(t0, t1)`` intervals where consecutive samples exceed ``threshold``."""
    gaps: list[tuple[float, float]] = []
    for index in range(1, len(times)):
        t0 = times[index - 1]
        t1 = times[index]
        if t1 - t0 > threshold:
            gaps.append((t0, t1))
    return tuple(gaps)


def _clean_numeric(val: object) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, int):
        return float(val)
    return None


class TimeSeriesBuffer:
    """Bounded columnar rolling time-series ring buffer for live telemetry plots and stats."""

    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_HISTORY_WINDOW_SECONDS,
        max_samples: int = DEFAULT_HISTORY_MAX_SAMPLES,
        gap_threshold: float = GAP_THRESHOLD_SECONDS,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.max_samples = int(max_samples)
        self._gap_threshold = max(GAP_THRESHOLD_SECONDS, float(gap_threshold))
        self._times: deque[float] = deque()
        self._columns: dict[str, deque[float | None]] = {}
        self._gaps: deque[tuple[float, float]] = deque()
        self._version: int = 0
        self._cache_version: int = -1
        self._cached_times: list[float] = []
        self._cached_cols: dict[str, list[float | None]] = {}
        self._cached_gaps: tuple[tuple[float, float], ...] = ()

    @property
    def gap_threshold(self) -> float:
        return self._gap_threshold

    def set_gap_threshold(self, threshold: float) -> None:
        """Update live gap-detection threshold and recompute buffered gap bands if changed."""
        new_thr = max(GAP_THRESHOLD_SECONDS, float(threshold))
        if abs(new_thr - self._gap_threshold) < 1e-6:
            return
        self._gap_threshold = new_thr
        rebuilt: deque[tuple[float, float]] = deque()
        prev_t: float | None = None
        for t in self._times:
            if prev_t is not None and t - prev_t > new_thr:
                rebuilt.append((prev_t, t))
            prev_t = t
        self._gaps = rebuilt
        self._version += 1
        self._cache_version = -1

    @property
    def version(self) -> int:
        """Monotonic counter incremented on every append or clear."""
        return self._version

    def clear(self) -> None:
        self._times.clear()
        self._columns.clear()
        self._gaps.clear()
        self._version += 1
        self._cache_version = -1
        self._cached_times = []
        self._cached_cols = {}
        self._cached_gaps = ()

    def __len__(self) -> int:
        return len(self._times)

    @property
    def latest_time(self) -> float | None:
        return self._times[-1] if self._times else None

    @property
    def earliest_time(self) -> float | None:
        return self._times[0] if self._times else None

    def _append_columns(self, values: Mapping[str, float], prev_len: int) -> None:
        cols = self._columns
        val_get = values.get
        matched = 0
        for key, col in cols.items():
            clean = _clean_numeric(val_get(key))
            col.append(clean)
            if clean is not None:
                matched += 1

        if matched >= len(values):
            return
        for key, val in values.items():
            if key in cols:
                continue
            clean = _clean_numeric(val)
            if clean is None:
                continue
            new_col: deque[float | None] = deque([None] * prev_len)
            new_col.append(clean)
            cols[key] = new_col

    def _prune_window(self, latest_t: float) -> None:
        times = self._times
        cutoff = latest_t - self.window_seconds
        max_samples = self.max_samples
        pop_count = 0
        while len(times) > max_samples or (len(times) > 1 and times[0] < cutoff):
            times.popleft()
            pop_count += 1
        if not pop_count:
            return
        for col in self._columns.values():
            for _ in range(pop_count):
                col.popleft()
        gaps = self._gaps
        if not gaps:
            return
        if len(times) < 2:
            gaps.clear()
            return
        first_t = times[0]
        while gaps and gaps[0][0] < first_t:
            gaps.popleft()

    def append(self, time_s: float, values: Mapping[str, float]) -> None:
        if not math.isfinite(time_s):
            return
        t = float(time_s)
        times = self._times
        if times:
            prev_t = times[-1]
            if t < prev_t:
                self.clear()
            elif t - prev_t > self._gap_threshold:
                self._gaps.append((prev_t, t))
        prev_len = len(times)
        times.append(t)
        self._append_columns(values, prev_len)
        self._prune_window(t)
        self._version += 1

    def _ensure_times_cache(self) -> None:
        if self._cache_version == self._version:
            return
        self._cached_times = list(self._times)
        self._cached_cols.clear()
        self._cached_gaps = tuple(self._gaps)
        self._cache_version = self._version

    def _col_list(self, key: str) -> list[float | None] | None:
        cached = self._cached_cols.get(key)
        if cached is not None:
            return cached
        col = self._columns.get(key)
        if col is None:
            return None
        as_list = list(col)
        self._cached_cols[key] = as_list
        return as_list

    def _window_gaps(self, t_start: float, t_end: float) -> tuple[tuple[float, float], ...]:
        if not self._cached_gaps:
            return ()
        return tuple(
            (max(g0, t_start), min(g1, t_end))
            for g0, g1 in self._cached_gaps
            if g1 >= t_start and g0 <= t_end
        )

    def _query_decimated(
        self,
        channel_keys: Sequence[str],
        index_range: tuple[int, int],
        max_points: int,
        gaps: tuple[tuple[float, float], ...],
        bounds: tuple[float, float],
    ) -> SeriesWindow:
        lo, hi = index_range
        t_start, t_end = bounds
        times_list = self._cached_times
        n = hi - lo
        if len(channel_keys) == 1:
            key = channel_keys[0]
            col_list = self._col_list(key)
            raw_vals = col_list[lo:hi] if col_list is not None else [None] * n
            dec_t, dec_v = decimate_minmax(tuple(times_list[lo:hi]), raw_vals, max_points)
            return SeriesWindow(
                times=dec_t,
                series={key: dec_v},
                gaps=gaps,
                t_start=t_start,
                t_end=t_end,
            )
        if max_points == 1:
            sample_idxs: tuple[int, ...] = (lo,)
        else:
            step = (n - 1) / (max_points - 1)
            sample_idxs = tuple(lo + round(i * step) for i in range(max_points))
        dec_times = tuple(times_list[idx] for idx in sample_idxs)
        dec_series: dict[str, tuple[float | None, ...]] = {}
        empty_dec = (None,) * len(sample_idxs)
        for key in channel_keys:
            col_list = self._col_list(key)
            dec_series[key] = (
                tuple(col_list[idx] for idx in sample_idxs) if col_list is not None else empty_dec
            )
        return SeriesWindow(
            times=dec_times,
            series=dec_series,
            gaps=gaps,
            t_start=t_start,
            t_end=t_end,
        )

    def query(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        max_points: int | None = None,
    ) -> SeriesWindow:
        if not self._times or t_end < t_start:
            return SeriesWindow(
                times=(),
                series=dict.fromkeys(channel_keys, ()),
                gaps=(),
                t_start=t_start,
                t_end=t_end,
            )
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        gaps = self._window_gaps(t_start, t_end)
        n = hi - lo
        if max_points is not None and n > max_points > 0:
            return self._query_decimated(channel_keys, (lo, hi), max_points, gaps, (t_start, t_end))
        win_times = tuple(times_list[lo:hi])
        series: dict[str, tuple[float | None, ...]] = {}
        empty_tuple = (None,) * n
        for key in channel_keys:
            col_list = self._col_list(key)
            series[key] = tuple(col_list[lo:hi]) if col_list is not None else empty_tuple
        return SeriesWindow(
            times=win_times,
            series=series,
            gaps=gaps,
            t_start=t_start,
            t_end=t_end,
        )

    def sparklines(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        max_points: int = 48,
    ) -> dict[str, tuple[float | None, ...]]:
        """Return peak-preserving decimated sparkline sequences for ``channel_keys``."""
        if not self._times or t_end < t_start:
            return dict.fromkeys(channel_keys, ())
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        if lo >= hi:
            return dict.fromkeys(channel_keys, ())
        out: dict[str, tuple[float | None, ...]] = {}
        for key in channel_keys:
            col_list = self._col_list(key)
            out[key] = (
                () if col_list is None else decimate_minmax_values(col_list[lo:hi], max_points)
            )
        return out

    def sparkline_windows(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        max_points: int = 64,
    ) -> dict[str, SparklineData]:
        """Return world-time-anchored sparklines over ``[t_start, t_end]``."""
        empty = SparklineData((), (), t_start, t_end)
        if not self._times or t_end <= t_start:
            return dict.fromkeys(channel_keys, empty)
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        if lo >= hi:
            return dict.fromkeys(channel_keys, empty)
        times_slice = times_list[lo:hi]
        out: dict[str, SparklineData] = {}
        for key in channel_keys:
            col_list = self._col_list(key)
            if col_list is None:
                out[key] = empty
            else:
                dt, dv = decimate_minmax_anchored(
                    times_slice, col_list[lo:hi], max_points, t_start, t_end
                )
                out[key] = SparklineData(dt, dv, t_start, t_end)
        return out

    def stats(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
    ) -> dict[str, ChannelStats]:
        empty_stat = ChannelStats(None, None, None, 0)
        if not self._times or t_end < t_start:
            return dict.fromkeys(channel_keys, empty_stat)
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        if lo >= hi:
            return dict.fromkeys(channel_keys, empty_stat)
        out: dict[str, ChannelStats] = {}
        for key in channel_keys:
            col_list = self._col_list(key)
            out[key] = empty_stat if col_list is None else compute_stats(col_list[lo:hi])
        return out
