"""Toolkit-free event detection, manual markers, and sidecar persistence.

Events capture both user-triggered manual markers (``Manual``) and
deterministic transitions detected from decoded telemetry streams (``Knock``,
``MAP``, ``Launch Control``). Manual markers written during live capture are
stored natively inside ``.mlg`` files as MLVLG v2 type-1 marker blocks.
A ``<stem>.events.json`` sidecar is created lazily only for replay-time manual
annotations and marker renames, keeping raw log files immutable.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Mapping, Sequence


SIDECAR_VERSION = 1
EVENT_KINDS: tuple[str, ...] = ("Manual", "Knock", "MAP", "Launch Control")
KNOCK_RETARD_THRESHOLD_DEG = 1e-4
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

    times: tuple[float, ...]
    series: dict[str, tuple[float | None, ...]]
    gaps: tuple[tuple[float, float], ...]
    t_start: float
    t_end: float
    decimate_provider: object = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class SparklineData:
    """World-time-anchored sparkline samples over ``[t_start, t_end]``."""

    times: tuple[float, ...]
    values: tuple[float | None, ...]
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
    inf = math.inf
    neg_inf = -math.inf
    minimum = inf
    maximum = neg_inf
    total = 0.0
    count = 0
    for item in values:
        if item is None or item != item or item == inf or item == neg_inf:
            continue
        if item < minimum:
            minimum = item
        if item > maximum:
            maximum = item
        total += item
        count += 1
    if count == 0:
        return ChannelStats(None, None, None, 0)
    return ChannelStats(minimum, maximum, total / count, count)


def decimate_minmax_values(
    values: Sequence[float | None],
    max_points: int,
) -> tuple[float | None, ...]:
    """Bucket min/max decimation for sparklines preserving sharp peaks and missing gaps."""
    n = len(values)
    if max_points <= 0 or n <= max_points:
        return tuple(None if (v is None or v != v) else float(v) for v in values)
    buckets = max(1, max_points // 2)
    out_v: list[float | None] = []
    out_v_append = out_v.append
    inf = math.inf
    neg_inf = -math.inf
    for bucket in range(buckets):
        start = (bucket * n) // buckets
        end = ((bucket + 1) * n) // buckets
        if start >= end:
            continue
        min_idx = -1
        max_idx = -1
        min_val = inf
        max_val = neg_inf
        for idx in range(start, end):
            val = values[idx]
            if val is None or val != val:
                continue
            if val < min_val and val != neg_inf:
                min_val = val
                min_idx = idx
            if val > max_val and val != inf:
                max_val = val
                max_idx = idx
        if min_idx < 0:
            out_v_append(None)
        elif min_idx == max_idx:
            out_v_append(min_val)
        elif min_idx < max_idx:
            out_v_append(min_val)
            out_v_append(max_val)
        else:
            out_v_append(max_val)
            out_v_append(min_val)
    return tuple(out_v)


def _snap_bin_dt(raw_dt: float) -> float:
    """Round a target time-bin width up to a stable 1/2/2.5/5 * 10^k step."""
    if not math.isfinite(raw_dt) or raw_dt <= 0.0:
        return 0.01
    exp = math.floor(math.log10(raw_dt))
    base = 10.0 ** exp
    scaled = raw_dt / base
    for mult in (1.0, 2.0, 2.5, 5.0, 10.0):
        if scaled <= mult + 1e-12:
            return mult * base
    return 10.0 * base


def decimate_minmax_by_bin(
    times: Sequence[float],
    values: Sequence[float | None],
    bin_dt: float,
) -> tuple[array, tuple[float | None, ...]]:
    """Precompute world-time-anchored min/max buckets across an entire series."""
    n = len(times)
    if n == 0:
        return array("d"), ()
    inv_bin = 1.0 / bin_dt
    out_t = array("d")
    out_v: list[float | None] = []
    out_t_append = out_t.append
    out_v_append = out_v.append
    inf = math.inf
    neg_inf = -math.inf
    non_neg = times[0] >= 0.0
    floor = math.floor

    cur_bin = int(times[0] * inv_bin) if non_neg else floor(times[0] * inv_bin)
    bin_first_idx = 0
    min_idx = -1
    max_idx = -1
    min_val = inf
    max_val = neg_inf

    for idx in range(n):
        t_val = times[idx]
        b = int(t_val * inv_bin) if non_neg else floor(t_val * inv_bin)
        if b != cur_bin:
            if min_idx < 0:
                out_t_append(times[bin_first_idx])
                out_v_append(None)
            elif min_idx == max_idx:
                out_t_append(times[min_idx])
                out_v_append(min_val)
            elif min_idx < max_idx:
                out_t_append(times[min_idx])
                out_v_append(min_val)
                out_t_append(times[max_idx])
                out_v_append(max_val)
            else:
                out_t_append(times[max_idx])
                out_v_append(max_val)
                out_t_append(times[min_idx])
                out_v_append(min_val)
            cur_bin = b
            bin_first_idx = idx
            min_idx = -1
            max_idx = -1
            min_val = inf
            max_val = neg_inf
        val = values[idx]
        if val is None or val != val:
            continue
        if val < min_val and val != neg_inf:
            min_val = val
            min_idx = idx
        if val > max_val and val != inf:
            max_val = val
            max_idx = idx
    if min_idx < 0:
        out_t_append(times[bin_first_idx])
        out_v_append(None)
    elif min_idx == max_idx:
        out_t_append(times[min_idx])
        out_v_append(min_val)
    elif min_idx < max_idx:
        out_t_append(times[min_idx])
        out_v_append(min_val)
        out_t_append(times[max_idx])
        out_v_append(max_val)
    else:
        out_t_append(times[max_idx])
        out_v_append(max_val)
        out_t_append(times[min_idx])
        out_v_append(min_val)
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
    inv_bin = 1.0 / bin_dt

    out_t: list[float] = []
    out_v: list[float | None] = []
    out_t_append = out_t.append
    out_v_append = out_v.append
    inf = math.inf
    neg_inf = -math.inf
    non_neg = times[0] >= 0.0
    floor = math.floor

    cur_bin = int(times[0] * inv_bin) if non_neg else floor(times[0] * inv_bin)
    bin_first_idx = 0
    min_idx = -1
    max_idx = -1
    min_val = inf
    max_val = neg_inf

    for idx in range(n):
        t_val = times[idx]
        b = int(t_val * inv_bin) if non_neg else floor(t_val * inv_bin)
        if b != cur_bin:
            if min_idx < 0:
                out_t_append(times[bin_first_idx])
                out_v_append(None)
            elif min_idx == max_idx:
                out_t_append(times[min_idx])
                out_v_append(min_val)
            elif min_idx < max_idx:
                out_t_append(times[min_idx])
                out_v_append(min_val)
                out_t_append(times[max_idx])
                out_v_append(max_val)
            else:
                out_t_append(times[max_idx])
                out_v_append(max_val)
                out_t_append(times[min_idx])
                out_v_append(min_val)
            cur_bin = b
            bin_first_idx = idx
            min_idx = -1
            max_idx = -1
            min_val = inf
            max_val = neg_inf
        val = values[idx]
        if val is None or val != val:
            continue
        if val < min_val and val != neg_inf:
            min_val = val
            min_idx = idx
        if val > max_val and val != inf:
            max_val = val
            max_idx = idx
    if min_idx < 0:
        out_t_append(times[bin_first_idx])
        out_v_append(None)
    elif min_idx == max_idx:
        out_t_append(times[min_idx])
        out_v_append(min_val)
    elif min_idx < max_idx:
        out_t_append(times[min_idx])
        out_v_append(min_val)
        out_t_append(times[max_idx])
        out_v_append(max_val)
    else:
        out_t_append(times[max_idx])
        out_v_append(max_val)
        out_t_append(times[min_idx])
        out_v_append(min_val)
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
    out_t_append = out_t.append
    out_v_append = out_v.append
    inf = math.inf
    neg_inf = -math.inf
    for bucket in range(buckets):
        start = (bucket * n) // buckets
        end = ((bucket + 1) * n) // buckets
        if start >= end:
            continue
        min_idx = -1
        max_idx = -1
        min_val = inf
        max_val = neg_inf
        for idx in range(start, end):
            val = values[idx]
            if val is None or val != val:
                continue
            if val < min_val and val != neg_inf:
                min_val = val
                min_idx = idx
            if val > max_val and val != inf:
                max_val = val
                max_idx = idx
        if min_idx < 0:
            out_t_append(times[start])
            out_v_append(None)
        elif min_idx == max_idx:
            out_t_append(times[min_idx])
            out_v_append(min_val)
        elif min_idx < max_idx:
            out_t_append(times[min_idx])
            out_v_append(min_val)
            out_t_append(times[max_idx])
            out_v_append(max_val)
        else:
            out_t_append(times[max_idx])
            out_v_append(max_val)
            out_t_append(times[min_idx])
            out_v_append(min_val)
    return tuple(out_t), tuple(out_v)


def detect_gaps(
    times: Sequence[float],
    threshold: float = GAP_THRESHOLD_SECONDS,
) -> tuple[tuple[float, float], ...]:
    """Return ``(t0, t1)`` intervals where consecutive samples are separated by more than ``threshold``."""
    gaps: list[tuple[float, float]] = []
    for index in range(1, len(times)):
        t0 = times[index - 1]
        t1 = times[index]
        if t1 - t0 > threshold:
            gaps.append((t0, t1))
    return tuple(gaps)


class TimeSeriesBuffer:
    """Bounded columnar rolling time-series ring buffer for live telemetry plots and stats."""

    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_HISTORY_WINDOW_SECONDS,
        max_samples: int = DEFAULT_HISTORY_MAX_SAMPLES,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.max_samples = int(max_samples)
        self._times: deque[float] = deque()
        self._columns: dict[str, deque[float | None]] = {}
        self._gaps: deque[tuple[float, float]] = deque()
        self._version: int = 0
        self._cache_version: int = -1
        self._cached_times: list[float] = []
        self._cached_cols: dict[str, list[float | None]] = {}
        self._cached_gaps: tuple[tuple[float, float], ...] = ()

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

    def append(self, time_s: float, values: Mapping[str, float]) -> None:
        if not math.isfinite(time_s):
            return
        t = float(time_s)
        times = self._times
        if times:
            prev_t = times[-1]
            if t < prev_t:
                # Clock moved backwards (new session); start cleanly.
                self.clear()
            elif t - prev_t > GAP_THRESHOLD_SECONDS:
                self._gaps.append((prev_t, t))
        prev_len = len(times)
        times.append(t)

        cols = self._columns
        isfinite = math.isfinite
        val_get = values.get
        matched = 0
        for key, col in cols.items():
            val = val_get(key)
            if val is None:
                col.append(None)
                continue
            vt = type(val)
            if vt is float:
                if isfinite(val):
                    col.append(val)
                    matched += 1
                else:
                    col.append(None)
            elif vt is int:
                col.append(float(val))
                matched += 1
            else:
                col.append(None)

        if matched < len(values):
            for key, val in values.items():
                if key in cols:
                    continue
                vt = type(val)
                if vt is float:
                    if not isfinite(val):
                        continue
                    clean_v = val
                elif vt is int:
                    clean_v = float(val)
                else:
                    continue
                new_col: deque[float | None] = deque([None] * prev_len)
                new_col.append(clean_v)
                cols[key] = new_col

        cutoff = t - self.window_seconds
        max_samples = self.max_samples
        pop_count = 0
        while len(times) > max_samples or (len(times) > 1 and times[0] < cutoff):
            times.popleft()
            pop_count += 1
        if pop_count:
            if pop_count == 1:
                for col in cols.values():
                    col.popleft()
            else:
                for col in cols.values():
                    for _ in range(pop_count):
                        col.popleft()
            gaps = self._gaps
            if gaps:
                if len(times) < 2:
                    gaps.clear()
                else:
                    first_t = times[0]
                    while gaps and gaps[0][0] < first_t:
                        gaps.popleft()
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
                series={key: () for key in channel_keys},
                gaps=(),
                t_start=t_start,
                t_end=t_end,
            )
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        win_times = tuple(times_list[lo:hi])
        gaps = (
            tuple(
                (max(g0, t_start), min(g1, t_end))
                for g0, g1 in self._cached_gaps
                if g1 >= t_start and g0 <= t_end
            )
            if self._cached_gaps
            else ()
        )
        n = hi - lo
        if max_points is not None and n > max_points > 0:
            if len(channel_keys) == 1:
                key = channel_keys[0]
                col_list = self._col_list(key)
                raw_vals = col_list[lo:hi] if col_list is not None else [None] * n
                dec_t, dec_v = decimate_minmax(win_times, raw_vals, max_points)
                return SeriesWindow(
                    times=dec_t,
                    series={key: dec_v},
                    gaps=gaps,
                    t_start=t_start,
                    t_end=t_end,
                )
            if max_points == 1:
                sample_idxs = (lo,)
            else:
                step = (n - 1) / (max_points - 1)
                sample_idxs = tuple(lo + int(round(i * step)) for i in range(max_points))
            dec_times = tuple(times_list[idx] for idx in sample_idxs)
            dec_series: dict[str, tuple[float | None, ...]] = {}
            empty_dec: tuple[float | None, ...] | None = None
            for key in channel_keys:
                col_list = self._col_list(key)
                if col_list is not None:
                    dec_series[key] = tuple(col_list[idx] for idx in sample_idxs)
                else:
                    if empty_dec is None:
                        empty_dec = (None,) * len(sample_idxs)
                    dec_series[key] = empty_dec
            return SeriesWindow(
                times=dec_times,
                series=dec_series,
                gaps=gaps,
                t_start=t_start,
                t_end=t_end,
            )
        series: dict[str, tuple[float | None, ...]] = {}
        empty_tuple: tuple[float | None, ...] | None = None
        for key in channel_keys:
            col_list = self._col_list(key)
            if col_list is not None:
                series[key] = tuple(col_list[lo:hi])
            else:
                if empty_tuple is None:
                    empty_tuple = (None,) * n
                series[key] = empty_tuple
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
            return {key: () for key in channel_keys}
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        if lo >= hi:
            return {key: () for key in channel_keys}
        out: dict[str, tuple[float | None, ...]] = {}
        for key in channel_keys:
            col_list = self._col_list(key)
            if col_list is None:
                out[key] = ()
            else:
                out[key] = decimate_minmax_values(col_list[lo:hi], max_points)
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
            return {key: empty for key in channel_keys}
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        if lo >= hi:
            return {key: empty for key in channel_keys}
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
        if not self._times or t_end < t_start:
            return {key: ChannelStats(None, None, None, 0) for key in channel_keys}
        self._ensure_times_cache()
        times_list = self._cached_times
        lo = bisect_left(times_list, t_start)
        hi = bisect_right(times_list, t_end)
        if lo >= hi:
            return {key: ChannelStats(None, None, None, 0) for key in channel_keys}
        out: dict[str, ChannelStats] = {}
        for key in channel_keys:
            col_list = self._col_list(key)
            if col_list is None:
                out[key] = ChannelStats(None, None, None, 0)
            else:
                out[key] = compute_stats(col_list[lo:hi])
        return out


@dataclass(frozen=True, slots=True)
class EventRecord:
    """One timestamped event or manual marker on a recording timeline."""

    time: float
    kind: str
    label: str
    source: str = "auto"
    original_label: str | None = None

    @property
    def is_manual(self) -> bool:
        return self.kind == "Manual"

    @property
    def rename_key(self) -> str:
        base = self.original_label if self.original_label is not None else self.label
        return marker_key(self.time, base)


def marker_key(time_s: float, label: str) -> str:
    """Deterministic key identifying an MLG or sidecar marker for renames."""
    return f"{round(float(time_s), 3):.3f}:{label}"


def sidecar_path(recording_path: Path) -> Path:
    """Return ``<stem>.events.json`` beside a recording path."""
    path = Path(recording_path)
    return path.with_suffix(".events.json")


def _finite_nonneg(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        return None
    return numeric


def load_sidecar(path: Path) -> tuple[tuple[EventRecord, ...], dict[str, str]]:
    """Read manual markers and marker renames from ``<stem>.events.json``.

    Missing or unreadable sidecars return empty structures so replay never
    fails because of optional metadata.
    """
    sidecar = sidecar_path(path) if Path(path).suffix.lower() != ".json" else Path(path)
    if not sidecar.is_file():
        return (), {}
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return (), {}
    if not isinstance(raw, dict):
        return (), {}
    markers: list[EventRecord] = []
    raw_markers = raw.get("markers", ())
    if isinstance(raw_markers, list):
        for entry in raw_markers:
            if not isinstance(entry, dict):
                continue
            timestamp = _finite_nonneg(entry.get("time"))
            label = entry.get("label")
            if timestamp is None or not isinstance(label, str) or not label.strip():
                continue
            markers.append(
                EventRecord(
                    time=timestamp,
                    kind="Manual",
                    label=label.strip(),
                    source="sidecar",
                    original_label=label.strip(),
                )
            )
    renames: dict[str, str] = {}
    raw_renames = raw.get("renames", {})
    if isinstance(raw_renames, dict):
        for key, value in raw_renames.items():
            if isinstance(key, str) and isinstance(value, str) and value.strip():
                renames[key] = value.strip()
    markers.sort(key=lambda item: item.time)
    return tuple(markers), renames


def save_sidecar(
    path: Path,
    markers: Sequence[EventRecord],
    renames: Mapping[str, str] | None = None,
) -> Path:
    """Atomically write ``<stem>.events.json`` beside ``path``."""
    sidecar = sidecar_path(path) if Path(path).suffix.lower() != ".json" else Path(path)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    manual_rows = [
        {"time": round(float(item.time), 6), "label": item.label}
        for item in sorted(markers, key=lambda record: record.time)
        if item.kind == "Manual"
    ]
    clean_renames = {
        str(k): str(v).strip()
        for k, v in (renames or {}).items()
        if str(k) and str(v).strip()
    }
    payload = {
        "version": SIDECAR_VERSION,
        "markers": manual_rows,
        "renames": clean_renames,
    }
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{sidecar.name}.",
        suffix=".tmp",
        dir=sidecar.parent,
    )
    temporary = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, sidecar)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return sidecar


def merge_events(
    *,
    mlg_markers: Sequence[EventRecord] = (),
    sidecar_markers: Sequence[EventRecord] = (),
    auto_events: Sequence[EventRecord] = (),
    renames: Mapping[str, str] | None = None,
) -> tuple[EventRecord, ...]:
    """Combine MLG markers, sidecar markers, and auto-events with renames applied.

    Duplicate manual markers (same rounded time within 10 ms and same label,
    e.g. when a recording wrote both an MLG marker and a paired sidecar) are
    deduplicated in favor of the native MLG marker.
    """
    rename_map = dict(renames or {})
    merged: list[EventRecord] = []
    seen_manual: list[tuple[float, str]] = []

    for item in mlg_markers:
        base = item.original_label if item.original_label is not None else item.label
        key = marker_key(item.time, base)
        label = rename_map.get(key, item.label)
        merged.append(
            EventRecord(
                time=item.time,
                kind="Manual",
                label=label,
                source="mlg",
                original_label=base,
            )
        )
        seen_manual.append((item.time, base))

    for item in sidecar_markers:
        base = item.original_label if item.original_label is not None else item.label
        duplicate = any(
            abs(existing_t - item.time) <= 0.015 and existing_label == base
            for existing_t, existing_label in seen_manual
        )
        if duplicate:
            continue
        key = marker_key(item.time, base)
        label = rename_map.get(key, item.label)
        merged.append(
            EventRecord(
                time=item.time,
                kind="Manual",
                label=label,
                source="sidecar",
                original_label=base,
            )
        )
        seen_manual.append((item.time, base))

    merged.extend(auto_events)
    merged.sort(key=lambda item: (item.time, 0 if item.is_manual else 1, item.kind, item.label))
    return tuple(merged)


class EventDetector:
    """Deterministic detector for Knock, MAP, and Launch Control transitions."""

    def __init__(self) -> None:
        self._knock_active: bool | None = None
        self._selected_map: int | None = None
        self._launch_phase: str | None = None

    def reset(self) -> None:
        self._knock_active = None
        self._selected_map = None
        self._launch_phase = None

    def observe(self, time_s: float, model) -> tuple[EventRecord, ...]:
        """Inspect current decoded model state at ``time_s`` and return new events."""
        if not math.isfinite(time_s) or time_s < 0.0 or not hasattr(model, "value"):
            return ()
        produced: list[EventRecord] = []

        # 1. Knock retard / knock exceedance transition.
        knock_count = model.value("knock_count_latched")
        knock_timing = model.value("knock_timing_state")
        has_knock_signal = (
            isinstance(knock_count, (int, float)) and math.isfinite(knock_count)
        ) or (
            isinstance(knock_timing, (int, float)) and math.isfinite(knock_timing)
        )
        if has_knock_signal:
            active = (
                isinstance(knock_count, (int, float))
                and math.isfinite(knock_count)
                and knock_count > 0
            ) or (
                isinstance(knock_timing, (int, float))
                and math.isfinite(knock_timing)
                and knock_timing < -KNOCK_RETARD_THRESHOLD_DEG
            )
            if self._knock_active is None:
                self._knock_active = active
            elif active != self._knock_active:
                self._knock_active = active
                produced.append(
                    EventRecord(
                        time=time_s,
                        kind="Knock",
                        label="Knock retard begins" if active else "Knock retard ends",
                        source="auto",
                    )
                )

        # 2. Selected map change.
        selected_map = getattr(model, "selected_map", None)
        if isinstance(selected_map, int):
            if self._selected_map is None:
                self._selected_map = selected_map
            elif selected_map != self._selected_map:
                previous = self._selected_map
                self._selected_map = selected_map
                produced.append(
                    EventRecord(
                        time=time_s,
                        kind="MAP",
                        label=f"MAP {previous} to MAP {selected_map}",
                        source="auto",
                    )
                )

        # 3. Launch Control phase change (IDLE / ACTIVE / COOLDOWN).
        phase = model.value("rolling_launch_phase")
        if isinstance(phase, str) and phase:
            normalized = phase.strip().upper()
            if self._launch_phase is None:
                self._launch_phase = normalized
            elif normalized != self._launch_phase:
                self._launch_phase = normalized
                produced.append(
                    EventRecord(
                        time=time_s,
                        kind="Launch Control",
                        label=f"Launch Control {normalized.lower()}",
                        source="auto",
                    )
                )

        return tuple(produced)
