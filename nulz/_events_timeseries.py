"""Time-series decimation, gap detection, and rolling ring buffer for events and plots."""

from __future__ import annotations

import math
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from nulz._events_decimate import (
    _snap_bin_dt,
    convert_series_values,
    decimate_minmax,
    decimate_minmax_anchored,
    decimate_minmax_anchored_tail,
    decimate_minmax_by_bin,
    decimate_minmax_values,
    series_minmax,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

DEFAULT_HISTORY_WINDOW_SECONDS = 35.0
DEFAULT_HISTORY_MAX_SAMPLES = 4096
GAP_THRESHOLD_SECONDS = 0.5
_NAN = math.nan
_COMPACT_MIN_HEAD = 512
_BIN_CACHE_MAX_ENTRIES = 128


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


def convert_series_window(
    win: SeriesWindow,
    conversions: Mapping[str, Callable[[float], float]],
) -> SeriesWindow:
    """Apply per-channel scalar conversions without copying unconverted columns."""
    if not conversions:
        return win
    converted_series: dict[str, tuple[float | None, ...] | array[float]] = {
        key: (
            vals
            if (apply_fn := conversions.get(key)) is None
            else convert_series_values(vals, apply_fn)
        )
        for key, vals in win.series.items()
    }
    return SeriesWindow(
        times=win.times,
        series=converted_series,
        gaps=win.gaps,
        t_start=win.t_start,
        t_end=win.t_end,
    )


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


def _clean_numeric_float(val: object) -> float:
    if isinstance(val, bool):
        return _NAN
    if isinstance(val, float):
        return val if math.isfinite(val) else _NAN
    if isinstance(val, int):
        return float(val)
    return _NAN


class _BinBucket:
    __slots__ = (
        "bin_id",
        "end_abs",
        "first_t",
        "max_abs",
        "max_t",
        "max_v",
        "min_abs",
        "min_t",
        "min_v",
        "start_abs",
    )

    def __init__(self, bin_id: int, abs_idx: int, t_val: float, val: float) -> None:
        self.bin_id = bin_id
        self.start_abs = abs_idx
        self.end_abs = abs_idx + 1
        self.first_t = t_val
        if math.isfinite(val):
            self.min_abs = abs_idx
            self.min_t = t_val
            self.min_v = val
            self.max_abs = abs_idx
            self.max_t = t_val
            self.max_v = val
        else:
            self.min_abs = -1
            self.min_t = t_val
            self.min_v = math.inf
            self.max_abs = -1
            self.max_t = t_val
            self.max_v = -math.inf

    def observe(self, abs_idx: int, t_val: float, val: float) -> None:
        self.end_abs = abs_idx + 1
        if not math.isfinite(val):
            return
        if val < self.min_v:
            self.min_v = val
            self.min_t = t_val
            self.min_abs = abs_idx
        if val > self.max_v:
            self.max_v = val
            self.max_t = t_val
            self.max_abs = abs_idx

    def append_into(self, out_t: array[float], out_v: list[float | None]) -> None:
        if self.min_abs < 0:
            out_t.append(self.first_t)
            out_v.append(None)
        elif self.min_abs == self.max_abs:
            out_t.append(self.min_t)
            out_v.append(self.min_v)
        elif self.min_abs < self.max_abs:
            out_t.append(self.min_t)
            out_v.append(self.min_v)
            out_t.append(self.max_t)
            out_v.append(self.max_v)
        else:
            out_t.append(self.max_t)
            out_v.append(self.max_v)
            out_t.append(self.min_t)
            out_v.append(self.min_v)


class _BinCacheEntry:
    __slots__ = ("bins", "next_abs", "non_neg")

    def __init__(self, *, non_neg: bool, next_abs: int) -> None:
        self.bins: deque[_BinBucket] = deque()
        self.next_abs = next_abs
        self.non_neg = non_neg


def _build_single_bucket(
    times: array[float],
    col: array[float],
    bin_id: int,
    sample_range: tuple[int, int],
    base_idx: int,
) -> _BinBucket:
    s0, s1 = sample_range
    bucket = _BinBucket(bin_id, base_idx + s0, times[s0], col[s0])
    for idx in range(s0 + 1, s1):
        bucket.observe(base_idx + idx, times[idx], col[idx])
    return bucket


class TimeSeriesBuffer:
    """Bounded columnar rolling time-series ring buffer backed by contiguous ``array('d')``."""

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
        self._times: array[float] = array("d")
        self._columns: dict[str, array[float]] = {}
        self._head: int = 0
        self._base_idx: int = 0
        self._gaps: deque[tuple[float, float]] = deque()
        self._cached_gaps: tuple[tuple[float, float], ...] = ()
        self._bin_cache: OrderedDict[tuple[str, float], _BinCacheEntry] = OrderedDict()
        self._version: int = 0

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
        times = self._times
        n_total = len(times)
        head = self._head
        if n_total - head >= 2:
            prev_t = times[head]
            for idx in range(head + 1, n_total):
                t = times[idx]
                if t - prev_t > new_thr:
                    rebuilt.append((prev_t, t))
                prev_t = t
        self._gaps = rebuilt
        self._cached_gaps = tuple(rebuilt)
        self._version += 1

    @property
    def version(self) -> int:
        """Monotonic counter incremented on every append or clear."""
        return self._version

    def clear(self) -> None:
        self._times = array("d")
        self._columns.clear()
        self._head = 0
        self._base_idx = 0
        self._gaps.clear()
        self._cached_gaps = ()
        self._bin_cache.clear()
        self._version += 1

    def __len__(self) -> int:
        return len(self._times) - self._head

    @property
    def latest_time(self) -> float | None:
        return self._times[-1] if len(self._times) > self._head else None

    @property
    def earliest_time(self) -> float | None:
        return self._times[self._head] if len(self._times) > self._head else None

    def _append_columns(self, values: Mapping[str, float], prev_len: int) -> None:
        cols = self._columns
        val_get = values.get
        matched = 0
        isfinite = math.isfinite
        nan = _NAN
        for key, col in cols.items():
            raw = val_get(key)
            if isinstance(raw, float) and isfinite(raw):
                col.append(raw)
                matched += 1
            elif isinstance(raw, int) and not isinstance(raw, bool):
                col.append(float(raw))
                matched += 1
            else:
                col.append(nan)

        if matched >= len(values):
            return
        for key, val in values.items():
            if key in cols:
                continue
            clean = _clean_numeric_float(val)
            if math.isnan(clean):
                continue
            new_col = array("d", (nan,)) * prev_len
            new_col.append(clean)
            cols[key] = new_col

    def _prune_gaps(self, first_t: float, n_active: int) -> None:
        gaps = self._gaps
        if not gaps:
            return
        if n_active < 2:
            gaps.clear()
            self._cached_gaps = ()
            return
        removed = False
        while gaps and gaps[0][0] < first_t:
            gaps.popleft()
            removed = True
        if removed:
            self._cached_gaps = tuple(gaps)

    def _prune_window(self, latest_t: float) -> None:
        times = self._times
        n_total = len(times)
        head = self._head
        if n_total - head <= 1:
            return
        cutoff = latest_t - self.window_seconds
        new_head = max(head, n_total - self.max_samples)
        if n_total - new_head > 1 and times[new_head] < cutoff:
            new_head = bisect_left(times, cutoff, new_head, n_total - 1)
        if new_head == head:
            return
        self._head = new_head
        self._prune_gaps(times[new_head], n_total - new_head)
        if new_head >= _COMPACT_MIN_HEAD and new_head * 2 >= n_total:
            del times[:new_head]
            for col in self._columns.values():
                del col[:new_head]
            self._base_idx += new_head
            self._head = 0

    def append(self, time_s: float, values: Mapping[str, float]) -> None:
        if not math.isfinite(time_s):
            return
        t = float(time_s)
        times = self._times
        if len(times) > self._head:
            prev_t = times[-1]
            if t < prev_t:
                self.clear()
                times = self._times
            elif t - prev_t > self._gap_threshold:
                self._gaps.append((prev_t, t))
                self._cached_gaps = tuple(self._gaps)
        prev_len = len(times)
        times.append(t)
        self._append_columns(values, prev_len)
        self._prune_window(t)
        self._version += 1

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
        times = self._times
        cols = self._columns
        n = hi - lo
        if len(channel_keys) == 1:
            key = channel_keys[0]
            col = cols.get(key)
            raw_vals: tuple[float | None, ...] | array[float] = (
                col[lo:hi] if col is not None else (None,) * n
            )
            dec_t, dec_v = decimate_minmax(times[lo:hi], raw_vals, max_points)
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
        dec_times = array("d", (times[idx] for idx in sample_idxs))
        dec_series: dict[str, tuple[float | None, ...] | array[float]] = {}
        empty_dec = (None,) * len(sample_idxs)
        for key in channel_keys:
            col = cols.get(key)
            dec_series[key] = (
                array("d", (col[idx] for idx in sample_idxs)) if col is not None else empty_dec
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
        if len(self._times) <= self._head or t_end < t_start:
            return SeriesWindow(
                times=(),
                series=dict.fromkeys(channel_keys, ()),
                gaps=(),
                t_start=t_start,
                t_end=t_end,
            )
        times = self._times
        lo = bisect_left(times, t_start, self._head)
        hi = bisect_right(times, t_end, self._head)
        gaps = self._window_gaps(t_start, t_end)
        n = hi - lo
        if max_points is not None and n > max_points > 0:
            return self._query_decimated(channel_keys, (lo, hi), max_points, gaps, (t_start, t_end))
        win_times = times[lo:hi]
        series: dict[str, tuple[float | None, ...] | array[float]] = {}
        empty_tuple: tuple[None, ...] | None = None
        cols = self._columns
        for key in channel_keys:
            col = cols.get(key)
            if col is None:
                if empty_tuple is None:
                    empty_tuple = (None,) * n
                series[key] = empty_tuple
            else:
                series[key] = col[lo:hi]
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
        if len(self._times) <= self._head or t_end < t_start:
            return dict.fromkeys(channel_keys, ())
        times = self._times
        lo = bisect_left(times, t_start, self._head)
        hi = bisect_right(times, t_end, self._head)
        if lo >= hi:
            return dict.fromkeys(channel_keys, ())
        cols = self._columns
        out: dict[str, tuple[float | None, ...]] = {}
        for key in channel_keys:
            col = cols.get(key)
            out[key] = () if col is None else decimate_minmax_values(col[lo:hi], max_points)
        return out

    def _sync_bin_entry(
        self,
        key: str,
        col: array[float],
        bin_dt: float,
        *,
        non_neg: bool,
    ) -> _BinCacheEntry:
        times = self._times
        base = self._base_idx
        head = self._head
        n_total = len(times)
        head_abs = base + head
        end_abs = base + n_total
        cache_key = (key, bin_dt)
        entry = self._bin_cache.get(cache_key)
        if (
            entry is None
            or entry.non_neg != non_neg
            or entry.next_abs < head_abs
            or entry.next_abs > end_abs
        ):
            entry = _BinCacheEntry(non_neg=non_neg, next_abs=head_abs)
            self._bin_cache[cache_key] = entry
        else:
            self._bin_cache.move_to_end(cache_key)
            bins = entry.bins
            while bins and bins[0].end_abs <= head_abs:
                bins.popleft()
            if bins and bins[0].start_abs < head_abs:
                first = bins[0]
                bins[0] = _build_single_bucket(
                    times, col, first.bin_id, (head, first.end_abs - base), base
                )
        if entry.next_abs < end_abs:
            inv_bin = 1.0 / bin_dt
            floor = math.floor
            bins = entry.bins
            start_buf = entry.next_abs - base
            for idx in range(start_buf, n_total):
                t_val = times[idx]
                b = int(t_val * inv_bin) if non_neg else floor(t_val * inv_bin)
                abs_idx = base + idx
                if bins and bins[-1].bin_id == b:
                    bins[-1].observe(abs_idx, t_val, col[idx])
                else:
                    bins.append(_BinBucket(b, abs_idx, t_val, col[idx]))
            entry.next_abs = end_abs
        while len(self._bin_cache) > _BIN_CACHE_MAX_ENTRIES:
            self._bin_cache.popitem(last=False)
        return entry

    def _sparkline_binned(
        self,
        key: str,
        col: array[float],
        index_range: tuple[int, int],
        bin_dt: float,
    ) -> tuple[array[float], tuple[float | None, ...]]:
        lo, hi = index_range
        times = self._times
        base = self._base_idx
        non_neg = times[self._head] >= 0.0
        entry = self._sync_bin_entry(key, col, bin_dt, non_neg=non_neg)
        lo_abs = base + lo
        hi_abs = base + hi
        out_t: array[float] = array("d")
        out_v: list[float | None] = []
        for bucket in entry.bins:
            if bucket.end_abs <= lo_abs:
                continue
            if bucket.start_abs >= hi_abs:
                break
            if bucket.start_abs >= lo_abs and bucket.end_abs <= hi_abs:
                bucket.append_into(out_t, out_v)
            else:
                s0 = max(lo, bucket.start_abs - base)
                s1 = min(hi, bucket.end_abs - base)
                _build_single_bucket(times, col, bucket.bin_id, (s0, s1), base).append_into(
                    out_t, out_v
                )
        return out_t, tuple(out_v)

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
        if len(self._times) <= self._head or t_end <= t_start:
            return dict.fromkeys(channel_keys, empty)
        times = self._times
        lo = bisect_left(times, t_start, self._head)
        hi = bisect_right(times, t_end, self._head)
        if lo >= hi:
            return dict.fromkeys(channel_keys, empty)
        n = hi - lo
        cols = self._columns
        out: dict[str, SparklineData] = {}
        dt_win = float(t_end) - float(t_start)
        if max_points <= 0 or n <= max_points:
            times_slice = times[lo:hi]
            for key in channel_keys:
                col = cols.get(key)
                out[key] = (
                    empty if col is None else SparklineData(times_slice, col[lo:hi], t_start, t_end)
                )
            return out
        if not math.isfinite(dt_win) or dt_win <= 0.0:
            times_slice = times[lo:hi]
            for key in channel_keys:
                col = cols.get(key)
                if col is None:
                    out[key] = empty
                else:
                    dt, dv = decimate_minmax(times_slice, col[lo:hi], max_points)
                    out[key] = SparklineData(dt, dv, t_start, t_end)
            return out
        bin_dt = _snap_bin_dt(dt_win / max(1, max_points // 2))
        for key in channel_keys:
            col = cols.get(key)
            if col is None:
                out[key] = empty
            else:
                dt, dv = self._sparkline_binned(key, col, (lo, hi), bin_dt)
                out[key] = SparklineData(dt, dv, t_start, t_end)
        return out

    def stats(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
    ) -> dict[str, ChannelStats]:
        empty_stat = ChannelStats(None, None, None, 0)
        if len(self._times) <= self._head or t_end < t_start:
            return dict.fromkeys(channel_keys, empty_stat)
        times = self._times
        lo = bisect_left(times, t_start, self._head)
        hi = bisect_right(times, t_end, self._head)
        if lo >= hi:
            return dict.fromkeys(channel_keys, empty_stat)
        cols = self._columns
        out: dict[str, ChannelStats] = {}
        for key in channel_keys:
            col = cols.get(key)
            out[key] = empty_stat if col is None else compute_stats(col[lo:hi])
        return out


__all__ = [
    "DEFAULT_HISTORY_MAX_SAMPLES",
    "DEFAULT_HISTORY_WINDOW_SECONDS",
    "GAP_THRESHOLD_SECONDS",
    "ChannelStats",
    "SeriesWindow",
    "SparklineData",
    "TimeSeriesBuffer",
    "_snap_bin_dt",
    "adaptive_gap_threshold",
    "compute_stats",
    "decimate_minmax",
    "decimate_minmax_anchored",
    "decimate_minmax_anchored_tail",
    "decimate_minmax_by_bin",
    "decimate_minmax_values",
    "detect_gaps",
    "series_minmax",
]
