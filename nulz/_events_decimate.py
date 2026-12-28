"""World-time-anchored and peak-preserving min/max decimation for time-series plots."""

from __future__ import annotations

import math
from array import array
from bisect import bisect_left
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def convert_series_values(
    vals: tuple[float | None, ...] | array[float],
    apply_fn: Callable[[float], float],
) -> tuple[float | None, ...] | array[float]:
    """Apply a scalar conversion while preserving ``array('d')`` storage for fast paths."""
    if isinstance(vals, array):
        return array("d", (apply_fn(v) for v in vals))
    return tuple(None if v is None else apply_fn(v) for v in vals)


def series_minmax(vals: Sequence[float | None]) -> tuple[float, float]:
    """Return finite ``(min, max)`` for ``vals`` using C-level fast path on ``array``."""
    lo = math.inf
    hi = -math.inf
    if not vals:
        return lo, hi
    if isinstance(vals, array):
        c_min = min(vals)
        c_max = max(vals)
        if math.isfinite(c_min) and math.isfinite(c_max):
            return c_min, c_max
    for v in vals:
        if v is not None and math.isfinite(v):
            lo = min(lo, v)
            hi = max(hi, v)
    return lo, hi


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


def _bin_of(t_val: float, inv_bin: float, *, non_neg: bool) -> int:
    return int(t_val * inv_bin) if non_neg else math.floor(t_val * inv_bin)


def _align_bin_edge(
    times: Sequence[float],
    target_bin: int,
    bin_dt: float,
    *,
    non_neg: bool,
    hi: int | None = None,
) -> int:
    total_n = len(times) if hi is None else hi
    inv_bin = 1.0 / bin_dt
    idx = bisect_left(times, target_bin * bin_dt, 0, total_n)
    while idx > 0 and _bin_of(times[idx - 1], inv_bin, non_neg=non_neg) >= target_bin:
        idx -= 1
    while idx < total_n and _bin_of(times[idx], inv_bin, non_neg=non_neg) < target_bin:
        idx += 1
    return idx


def _decimate_by_bin_into(  # noqa: PLR0913
    times: Sequence[float],
    values: Sequence[float | None],
    bin_dt: float,
    out_t: list[float] | array[float],
    out_v: list[float | None],
    *,
    start: int = 0,
    non_neg: bool | None = None,
) -> None:
    n = len(times)
    if start >= n:
        return
    inv_bin = 1.0 / bin_dt
    use_non_neg = (times[start] >= 0.0) if non_neg is None else non_neg
    floor = math.floor

    cur_bin = int(times[start] * inv_bin) if use_non_neg else floor(times[start] * inv_bin)
    bin_first_idx = start
    min_idx = -1
    max_idx = -1
    min_val = math.inf
    max_val = -math.inf

    for idx in range(start, n):
        t_val = times[idx]
        b = int(t_val * inv_bin) if use_non_neg else floor(t_val * inv_bin)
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


def decimate_minmax_anchored_tail(  # noqa: PLR0913
    times: Sequence[float],
    values: Sequence[float | None],
    max_points: int,
    t_start: float,
    t_end: float,
    *,
    dirty_t_start: float,
) -> tuple[Sequence[float], Sequence[float | None]]:
    """Decimate only the bucket-aligned tail needed to paint ``>= dirty_t_start``.

    Aligns the slice start to complete world-time bins covering ``dirty_t_start``
    plus up to two preceding non-empty bins so ``bisect_left(dec_t, dirty_t_start) - 2``
    matches full-window ``decimate_minmax_anchored`` identically.
    """
    n = len(times)
    if n == 0:
        return (), ()
    if max_points <= 0 or n <= max_points:
        start_i = max(0, bisect_left(times, dirty_t_start) - 2)
        return (times, values) if start_i == 0 else (times[start_i:], values[start_i:])
    dt_win = float(t_end) - float(t_start)
    if not math.isfinite(dt_win) or dt_win <= 0.0:
        return decimate_minmax(times, values, max_points)
    buckets = max(1, max_points // 2)
    bin_dt = _snap_bin_dt(dt_win / buckets)
    inv_bin = 1.0 / bin_dt
    non_neg = times[0] >= 0.0

    s_lo = bisect_left(times, dirty_t_start)
    if s_lo < n:
        cur_bin = _bin_of(times[s_lo], inv_bin, non_neg=non_neg)
        s_lo = _align_bin_edge(times, cur_bin, bin_dt, non_neg=non_neg, hi=s_lo + 1)
    for _ in range(2):
        if s_lo <= 0:
            break
        prev_bin = _bin_of(times[s_lo - 1], inv_bin, non_neg=non_neg)
        s_lo = _align_bin_edge(times, prev_bin, bin_dt, non_neg=non_neg, hi=s_lo)

    out_t: list[float] = []
    out_v: list[float | None] = []
    _decimate_by_bin_into(
        times,
        values,
        bin_dt,
        out_t,
        out_v,
        start=s_lo,
        non_neg=non_neg,
    )
    return out_t, out_v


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


__all__ = [
    "_align_bin_edge",
    "_bin_of",
    "_snap_bin_dt",
    "decimate_minmax",
    "decimate_minmax_anchored",
    "decimate_minmax_anchored_tail",
    "decimate_minmax_by_bin",
    "decimate_minmax_values",
    "series_minmax",
]
