"""Replay progress reporting, error types, and columnar ``ReplaySeries`` queries."""

from __future__ import annotations

import math
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from nulz.events import (
    ChannelStats,
    SeriesWindow,
    SparklineData,
    _snap_bin_dt,
    compute_stats,
    decimate_minmax,
    decimate_minmax_by_bin,
    decimate_minmax_values,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Mapping, Sequence

_PROGRESS_INTERVAL_SECONDS = 0.08


class _VirtualEngineLike(Protocol):
    def evaluate_column(
        self,
        key: str,
        columns: Mapping[str, Sequence[float]],
        length: int,
        *,
        _memo: dict[str, array[float]] | None = None,
    ) -> array[float]: ...

    def evaluate_column_slice(
        self,
        key: str,
        columns: Mapping[str, Sequence[float]],
        start: int,
        stop: int,
        *,
        _memo: dict[str, array[float]] | None = None,
    ) -> array[float]: ...


class ReplayError(ValueError):
    """Raised when a replay file cannot be loaded."""


class _ReplayCancelledError(Exception):
    """Internal signal raised when a background replay load is cancelled."""


_ReplayCancelled = _ReplayCancelledError


@dataclass(frozen=True, slots=True)
class ReplayProgress:
    """Throttled progress snapshot emitted while loading a replay file."""

    filename: str
    stage: str
    fraction: float
    detail: str
    started_at: float


@dataclass(frozen=True)
class ReplayLoaded:
    """Source event of a timeline that finished loading."""

    timeline: object


class _ProgressReporter:
    """Rate-limited progress publisher with cooperative stop_event checks."""

    __slots__ = (
        "_emit",
        "_filename",
        "_last_emit",
        "_last_stage",
        "_started_at",
        "_stop_event",
    )

    def __init__(
        self,
        filename: str,
        emit: Callable[[object], object] | None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._filename = filename
        self._emit = emit
        self._stop_event = stop_event
        self._started_at = time.monotonic()
        self._last_emit = -1.0
        self._last_stage = ""

    def check_cancelled(self) -> None:
        if self._stop_event is not None and self._stop_event.is_set():
            raise _ReplayCancelledError

    def report(
        self,
        stage: str,
        fraction: float,
        message: str,
        *,
        force: bool = False,
    ) -> None:
        self.check_cancelled()
        if self._emit is None:
            return
        now = time.monotonic()
        if (
            not force
            and stage == self._last_stage
            and self._last_emit >= 0.0
            and (now - self._last_emit) < _PROGRESS_INTERVAL_SECONDS
        ):
            return
        self._last_emit = now
        self._last_stage = stage
        clamped = 0.0 if fraction < 0.0 else min(1.0, float(fraction))
        self._emit(
            ReplayProgress(
                filename=self._filename,
                stage=stage,
                fraction=clamped,
                detail=message,
                started_at=self._started_at,
            )
        )


@dataclass(frozen=True, slots=True)
class AdvancePlan:
    """Non-mutating range of replay items due at a given host time."""

    first: int
    due_end: int
    target_s: float
    stop_s: float
    at_stop: bool


def _bin_of(t_val: float, inv_bin: float, *, non_neg: bool) -> int:
    return int(t_val * inv_bin) if non_neg else math.floor(t_val * inv_bin)


def _align_bin_edge(
    times: array[float],
    target_bin: int,
    bin_dt: float,
    *,
    non_neg: bool,
) -> int:
    total_n = len(times)
    inv_bin = 1.0 / bin_dt
    idx = bisect_left(times, target_bin * bin_dt)
    while idx > 0 and _bin_of(times[idx - 1], inv_bin, non_neg=non_neg) >= target_bin:
        idx -= 1
    while idx < total_n and _bin_of(times[idx], inv_bin, non_neg=non_neg) < target_bin:
        idx += 1
    return idx


class ReplaySeries:
    """Compact decoded numeric columns of one loaded timeline for fast window queries."""

    _FX_PAGE_SAMPLES = 4096
    _FX_PAGE_CACHE_MAX = 512
    _DEC_BINS_PER_PAGE = 512
    _DEC_PAGE_CACHE_MAX = 2048

    def __init__(
        self,
        times: array[float],
        columns: dict[str, array[float]],
        gaps: tuple[tuple[float, float], ...],
    ) -> None:
        self.times = times
        self.columns = columns
        self.gaps = gaps
        self._fx_cache: dict[str, array[float]] = {}
        self._fx_page_cache: OrderedDict[tuple[str, int], array[float]] = OrderedDict()
        self._fx_engine_ref: object = None
        self._dec_page_cache: OrderedDict[
            tuple[str, float, int], tuple[array[float], tuple[float | None, ...]]
        ] = OrderedDict()

    def __len__(self) -> int:
        return len(self.times)

    @property
    def channel_keys(self) -> tuple[str, ...]:
        return tuple(self.columns.keys())

    def _sync_fx_engine(self, virtual_engine: _VirtualEngineLike | None) -> None:
        if self._fx_engine_ref is not virtual_engine:
            self._fx_cache.clear()
            self._fx_page_cache.clear()
            stale = [ck for ck in self._dec_page_cache if ck[0].startswith("fx:")]
            for ck in stale:
                self._dec_page_cache.pop(ck, None)
            self._fx_engine_ref = virtual_engine

    def _column_for(
        self,
        key: str,
        virtual_engine: _VirtualEngineLike | None = None,
    ) -> array[float] | None:
        if virtual_engine is not None and key.startswith("fx:"):
            self._sync_fx_engine(virtual_engine)
            cached = self._fx_cache.get(key)
            if cached is not None:
                return cached
            computed = virtual_engine.evaluate_column(
                key,
                self.columns,
                len(self.times),
                _memo=self._fx_cache,
            )
            self._fx_cache[key] = computed
            return computed
        return self.columns.get(key)

    def _column_slice_for(
        self,
        key: str,
        lo: int,
        hi: int,
        virtual_engine: _VirtualEngineLike | None = None,
    ) -> array[float] | None:
        """Return ``col[lo:hi]`` using lazy 4096-sample pages for virtual channels."""
        total_n = len(self.times)
        s0 = max(0, int(lo))
        s1 = min(total_n, max(s0, int(hi)))
        if virtual_engine is not None and key.startswith("fx:"):
            self._sync_fx_engine(virtual_engine)
            full = self._fx_cache.get(key)
            if full is not None:
                return full[s0:s1]
            if s0 >= s1:
                return array("f")
            page_sz = self._FX_PAGE_SAMPLES
            p0 = s0 // page_sz
            p1 = (s1 - 1) // page_sz
            if p0 == p1:
                page = self._get_fx_page(key, p0, virtual_engine)
                base = p0 * page_sz
                return page[s0 - base : s1 - base]
            out: array[float] = array("f")
            for p in range(p0, p1 + 1):
                page = self._get_fx_page(key, p, virtual_engine)
                base = p * page_sz
                a = max(0, s0 - base)
                b = min(len(page), s1 - base)
                if b > a:
                    out.extend(page[a:b])
            return out
        col = self.columns.get(key)
        return None if col is None else col[s0:s1]

    def _get_fx_page(
        self,
        key: str,
        page_idx: int,
        virtual_engine: _VirtualEngineLike,
    ) -> array[float]:
        cache_key = (key, page_idx)
        cached = self._fx_page_cache.get(cache_key)
        if cached is not None:
            self._fx_page_cache.move_to_end(cache_key)
            return cached
        page_sz = self._FX_PAGE_SAMPLES
        p_lo = page_idx * page_sz
        p_hi = min(len(self.times), p_lo + page_sz)
        page_memo: dict[str, array[float]] = {}
        computed = virtual_engine.evaluate_column_slice(
            key,
            self.columns,
            p_lo,
            p_hi,
            _memo=page_memo,
        )
        for dep_key, dep_arr in page_memo.items():
            dk = (dep_key, page_idx)
            self._fx_page_cache[dk] = dep_arr
            self._fx_page_cache.move_to_end(dk)
        while len(self._fx_page_cache) > self._FX_PAGE_CACHE_MAX:
            self._fx_page_cache.popitem(last=False)
        return computed

    def _get_dec_page(
        self,
        key: str,
        bin_dt: float,
        page_idx: int,
        virtual_engine: _VirtualEngineLike | None,
    ) -> tuple[array[float], tuple[float | None, ...]]:
        cache_key = (key, bin_dt, page_idx)
        entry = self._dec_page_cache.get(cache_key)
        if entry is not None:
            self._dec_page_cache.move_to_end(cache_key)
            return entry
        times = self.times
        non_neg = times[0] >= 0.0
        b_start = page_idx * self._DEC_BINS_PER_PAGE
        b_end = b_start + self._DEC_BINS_PER_PAGE
        s_lo = _align_bin_edge(times, b_start, bin_dt, non_neg=non_neg)
        s_hi = _align_bin_edge(times, b_end, bin_dt, non_neg=non_neg)

        if s_lo >= s_hi:
            entry = (array("d"), ())
        else:
            col_slice = self._column_slice_for(key, s_lo, s_hi, virtual_engine)
            if col_slice is None:
                entry = (array("d"), ())
            else:
                entry = decimate_minmax_by_bin(times[s_lo:s_hi], col_slice, bin_dt)
        self._dec_page_cache[cache_key] = entry
        while len(self._dec_page_cache) > self._DEC_PAGE_CACHE_MAX:
            self._dec_page_cache.popitem(last=False)
        return entry

    def _collect_dec_pages(
        self,
        key: str,
        bin_dt: float,
        page_range: tuple[int, int],
        bounds: tuple[float, float],
        virtual_engine: _VirtualEngineLike | None,
    ) -> tuple[array[float], tuple[float | None, ...]]:
        p0, p1 = page_range
        t_start, t_end = bounds
        if p0 == p1:
            bin_t, bin_v = self._get_dec_page(key, bin_dt, p0, virtual_engine)
            b_lo = bisect_left(bin_t, t_start)
            b_hi = bisect_right(bin_t, t_end)
            return bin_t[b_lo:b_hi], bin_v[b_lo:b_hi]
        out_t: array[float] = array("d")
        out_v: list[float | None] = []
        for p in range(p0, p1 + 1):
            bin_t, bin_v = self._get_dec_page(key, bin_dt, p, virtual_engine)
            if not bin_t:
                continue
            b_lo = bisect_left(bin_t, t_start) if p == p0 else 0
            b_hi = bisect_right(bin_t, t_end) if p == p1 else len(bin_t)
            if b_hi > b_lo:
                out_t.extend(bin_t[b_lo:b_hi])
                out_v.extend(bin_v[b_lo:b_hi])
        return out_t, tuple(out_v)

    def decimate_anchored(
        self,
        key: str,
        t_start: float,
        t_end: float,
        max_points: int,
        *,
        virtual_engine: _VirtualEngineLike | None = None,
    ) -> tuple[tuple[float, ...] | array[float], tuple[float | None, ...] | array[float]]:
        """Return cached world-time-anchored min/max points for ``[t_start, t_end]``."""
        if not len(self.times) or t_end < t_start:
            return (), ()
        if virtual_engine is not None and key.startswith("fx:"):
            self._sync_fx_engine(virtual_engine)
        elif key not in self.columns:
            return (), ()
        lo = bisect_left(self.times, t_start)
        hi = bisect_right(self.times, t_end)
        n = hi - lo
        if n <= 0:
            return (), ()
        dt_win = float(t_end) - float(t_start)
        if max_points <= 0 or n <= max_points or not math.isfinite(dt_win) or dt_win <= 0.0:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            if col_slice is None:
                return (), ()
            return (
                (self.times[lo:hi], col_slice)
                if (max_points <= 0 or n <= max_points)
                else decimate_minmax(self.times[lo:hi], col_slice, max_points)
            )
        bin_dt = _snap_bin_dt(dt_win / max(1, max_points // 2))
        inv_bin = 1.0 / bin_dt
        non_neg = self.times[0] >= 0.0
        p0 = _bin_of(self.times[lo], inv_bin, non_neg=non_neg) // self._DEC_BINS_PER_PAGE
        p1 = _bin_of(self.times[hi - 1], inv_bin, non_neg=non_neg) // self._DEC_BINS_PER_PAGE
        return self._collect_dec_pages(key, bin_dt, (p0, p1), (t_start, t_end), virtual_engine)

    def query(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        virtual_engine: _VirtualEngineLike | None = None,
        max_points: int | None = None,
    ) -> SeriesWindow:
        keys = tuple(channel_keys)
        if not len(self.times) or t_end < t_start:
            return SeriesWindow(
                times=(),
                series=dict.fromkeys(keys, ()),
                gaps=(),
                t_start=t_start,
                t_end=t_end,
            )
        lo = bisect_left(self.times, t_start)
        hi = bisect_right(self.times, t_end)
        win_gaps = tuple(
            (max(g0, t_start), min(g1, t_end))
            for g0, g1 in self.gaps
            if g1 >= t_start and g0 <= t_end
        )
        n = hi - lo
        if n <= 0:
            return SeriesWindow(
                times=(),
                series=dict.fromkeys(keys, ()),
                gaps=win_gaps,
                t_start=t_start,
                t_end=t_end,
            )

        if max_points is not None and n > max_points > 0 and len(keys) == 1:
            only = keys[0]
            col_slice = self._column_slice_for(only, lo, hi, virtual_engine)
            t_slice = self.times[lo:hi]
            v_slice: tuple[float | None, ...] | array[float] = (
                (None,) * n if col_slice is None else col_slice
            )
            dec_t, dec_v = decimate_minmax(t_slice, v_slice, max_points)
            return SeriesWindow(
                times=dec_t,
                series={only: dec_v},
                gaps=win_gaps,
                t_start=t_start,
                t_end=t_end,
            )

        sample_idxs: list[int] | None = None
        if max_points is not None and n > max_points > 0 and len(keys) > 1:
            if max_points == 1:
                sample_idxs = [lo]
            else:
                step = (n - 1) / (max_points - 1)
                sample_idxs = [lo + round(i * step) for i in range(max_points)]
            times_arr = self.times
            win_times: array[float] = array("d", (times_arr[idx] for idx in sample_idxs))
            out_n = len(sample_idxs)
        else:
            win_times = self.times[lo:hi]
            out_n = n

        series: dict[str, tuple[float | None, ...] | array[float]] = {}
        empty_missing: tuple[None, ...] | None = None
        for key in keys:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            if col_slice is None:
                if empty_missing is None:
                    empty_missing = (None,) * out_n
                series[key] = empty_missing
            elif sample_idxs is not None:
                series[key] = array("f", (col_slice[idx - lo] for idx in sample_idxs))
            else:
                series[key] = col_slice

        return SeriesWindow(
            times=win_times,
            series=series,
            gaps=win_gaps,
            t_start=t_start,
            t_end=t_end,
            decimate_provider=(self, virtual_engine) if sample_idxs is None else None,
        )

    def sparklines(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        virtual_engine: _VirtualEngineLike | None = None,
        max_points: int = 48,
    ) -> dict[str, tuple[float | None, ...]]:
        """Return peak-preserving decimated sparklines directly from columnar arrays."""
        keys = tuple(channel_keys)
        if not len(self.times) or t_end < t_start:
            return dict.fromkeys(keys, ())
        lo = bisect_left(self.times, t_start)
        hi = bisect_right(self.times, t_end)
        if lo >= hi:
            return dict.fromkeys(keys, ())
        out: dict[str, tuple[float | None, ...]] = {}
        for key in keys:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            out[key] = () if col_slice is None else decimate_minmax_values(col_slice, max_points)
        return out

    def sparkline_windows(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        virtual_engine: _VirtualEngineLike | None = None,
        max_points: int = 64,
    ) -> dict[str, SparklineData]:
        """Return world-time-anchored sparklines using cached bin decimation."""
        keys = tuple(channel_keys)
        empty = SparklineData((), (), t_start, t_end)
        if not len(self.times) or t_end <= t_start:
            return dict.fromkeys(keys, empty)
        out: dict[str, SparklineData] = {}
        for key in keys:
            dt, dv = self.decimate_anchored(
                key, t_start, t_end, max_points, virtual_engine=virtual_engine
            )
            out[key] = SparklineData(dt, dv, t_start, t_end)
        return out

    def stats(
        self,
        channel_keys: Sequence[str],
        t_start: float,
        t_end: float,
        *,
        virtual_engine: _VirtualEngineLike | None = None,
    ) -> dict[str, ChannelStats]:
        keys = tuple(channel_keys)
        empty_stat = ChannelStats(None, None, None, 0)
        if not len(self.times) or t_end < t_start:
            return dict.fromkeys(keys, empty_stat)
        lo = bisect_left(self.times, t_start)
        hi = bisect_right(self.times, t_end)
        if lo >= hi:
            return dict.fromkeys(keys, empty_stat)
        out: dict[str, ChannelStats] = {}
        for key in keys:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            out[key] = empty_stat if col_slice is None else compute_stats(col_slice)
        return out
