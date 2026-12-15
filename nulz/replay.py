"""Seekable replay of PEAK TRC 1.1, candump, and dashboard MLG recordings.

A replay loads the whole file into a timeline of source times before it
plays. The player feeds the model on the window clock, so playback can pause,
seek, change speed, and loop a region. A seek rebuilds the model: the map
tracker and the acceleration timer resume from a checkpoint copy advanced to
the warm-up start, and the model replays the seconds before the target so
every rotating context and stock frame is current when playback continues.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
import copy
from dataclasses import dataclass
import math
from pathlib import Path
import struct
import time
import warnings

from tools.can_dashboard import csv_log
from tools.can_dashboard import events as dashboard_events
from tools.can_dashboard import recording
from tools.can_dashboard.acceleration import DEFAULT_RANGES
from tools.can_dashboard.events import (
    ChannelStats,
    EventDetector,
    EventRecord,
    SeriesWindow,
    SparklineData,
    _snap_bin_dt,
    compute_stats,
    decimate_minmax,
    decimate_minmax_by_bin,
    decimate_minmax_values,
    detect_gaps,
    load_sidecar,
    merge_events,
    save_sidecar,
    sidecar_path,
)
from tools.can_dashboard.sources import SourceStatus
from tools.can_dashboard.model import (
    OBSERVED_IDS,
    _STOCK_FIELD_KEYS,
    DashboardModel,
    DriveObserver,
    FrameRecord,
    SnapshotRecord,
)
from tools.can_dashboard.formats import mlvlg, trc as peak_trc_audit
from tools.logs import can_telemetry, can_telemetry_schema


SPEEDS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
WARMUP_SECONDS = 3.0
CHECKPOINT_SECONDS = 1.0
MAX_ITEMS_PER_STEP = 8000
FLAG_ERROR = 0x01
DRIVE_SOURCES = (
    "seq8",
    "vehicle_speed_kmh",
    "ascd_button_raw",
    "dashboard_state_raw",
)
MLG_HEADER = struct.Struct(">6sHIIIHH")
_VALID_DLC_BYTES: dict[bytes, int] = {str(d).encode("ascii"): d for d in range(9)}
_HEX_BYTE_MAP: dict[bytes, int] = {}
for _v in range(256):
    _hi_u, _lo_u = f"{_v:02X}".encode("ascii"), f"{_v:02x}".encode("ascii")
    _HEX_BYTE_MAP[_hi_u] = _v
    _HEX_BYTE_MAP[_lo_u] = _v
    _HEX_BYTE_MAP[bytes((_hi_u[0], _lo_u[1]))] = _v
    _HEX_BYTE_MAP[bytes((_lo_u[0], _hi_u[1]))] = _v
_PROGRESS_INTERVAL_SECONDS = 0.08


class ReplayError(ValueError):
    """Raised when a replay file cannot be loaded."""


class _ReplayCancelled(Exception):
    """Internal signal raised when a background replay load is cancelled."""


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

    __slots__ = ("_filename", "_emit", "_stop_event", "_started_at", "_last_emit", "_last_stage")

    def __init__(self, filename: str, emit, stop_event=None) -> None:
        self._filename = filename
        self._emit = emit
        self._stop_event = stop_event
        self._started_at = time.monotonic()
        self._last_emit = -1.0
        self._last_stage = ""

    def check_cancelled(self) -> None:
        if self._stop_event is not None and self._stop_event.is_set():
            raise _ReplayCancelled()

    def report(self, stage: str, fraction: float, detail: str, *, force: bool = False) -> None:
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
        clamped = 0.0 if fraction < 0.0 else (1.0 if fraction > 1.0 else float(fraction))
        self._emit(
            ReplayProgress(
                filename=self._filename,
                stage=stage,
                fraction=clamped,
                detail=detail,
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


class ReplaySeries:
    """Compact decoded numeric columns of one loaded timeline for fast window queries."""

    _FX_PAGE_SAMPLES = 4096
    _FX_PAGE_CACHE_MAX = 512
    _DEC_BINS_PER_PAGE = 512
    _DEC_PAGE_CACHE_MAX = 2048

    def __init__(
        self,
        times: array,
        columns: dict[str, array],
        gaps: tuple[tuple[float, float], ...],
    ) -> None:
        self.times = times
        self.columns = columns
        self.gaps = gaps
        self._fx_cache: dict[str, array] = {}
        self._fx_page_cache: OrderedDict[tuple[str, int], array] = OrderedDict()
        self._fx_engine_ref: object = None
        self._dec_page_cache: OrderedDict[
            tuple[str, float, int], tuple[array, tuple[float | None, ...]]
        ] = OrderedDict()

    def __len__(self) -> int:
        return len(self.times)

    @property
    def channel_keys(self) -> tuple[str, ...]:
        return tuple(self.columns.keys())

    def _sync_fx_engine(self, virtual_engine) -> None:
        if self._fx_engine_ref is not virtual_engine:
            self._fx_cache.clear()
            self._fx_page_cache.clear()
            stale = [ck for ck in self._dec_page_cache if ck[0].startswith("fx:")]
            for ck in stale:
                self._dec_page_cache.pop(ck, None)
            self._fx_engine_ref = virtual_engine

    def _column_for(self, key: str, virtual_engine=None) -> array | None:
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
        virtual_engine=None,
    ) -> array | None:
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
            out = array("f")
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

    def _get_fx_page(self, key: str, page_idx: int, virtual_engine) -> array:
        cache_key = (key, page_idx)
        cached = self._fx_page_cache.get(cache_key)
        if cached is not None:
            self._fx_page_cache.move_to_end(cache_key)
            return cached
        page_sz = self._FX_PAGE_SAMPLES
        p_lo = page_idx * page_sz
        p_hi = min(len(self.times), p_lo + page_sz)
        page_memo: dict[str, array] = {}
        # Pre-seed memo with any already-cached dependency pages at this page_idx.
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
        virtual_engine,
    ) -> tuple[array, tuple[float | None, ...]]:
        cache_key = (key, bin_dt, page_idx)
        entry = self._dec_page_cache.get(cache_key)
        if entry is not None:
            self._dec_page_cache.move_to_end(cache_key)
            return entry
        times = self.times
        total_n = len(times)
        inv_bin = 1.0 / bin_dt
        non_neg = times[0] >= 0.0
        b_start = page_idx * self._DEC_BINS_PER_PAGE
        b_end = b_start + self._DEC_BINS_PER_PAGE

        s_lo = bisect_left(times, b_start * bin_dt)
        if non_neg:
            while s_lo > 0 and int(times[s_lo - 1] * inv_bin) >= b_start:
                s_lo -= 1
            while s_lo < total_n and int(times[s_lo] * inv_bin) < b_start:
                s_lo += 1
        else:
            floor = math.floor
            while s_lo > 0 and floor(times[s_lo - 1] * inv_bin) >= b_start:
                s_lo -= 1
            while s_lo < total_n and floor(times[s_lo] * inv_bin) < b_start:
                s_lo += 1

        s_hi = bisect_left(times, b_end * bin_dt)
        if non_neg:
            while s_hi > 0 and int(times[s_hi - 1] * inv_bin) >= b_end:
                s_hi -= 1
            while s_hi < total_n and int(times[s_hi] * inv_bin) < b_end:
                s_hi += 1
        else:
            floor = math.floor
            while s_hi > 0 and floor(times[s_hi - 1] * inv_bin) >= b_end:
                s_hi -= 1
            while s_hi < total_n and floor(times[s_hi] * inv_bin) < b_end:
                s_hi += 1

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

    def decimate_anchored(
        self,
        key: str,
        t_start: float,
        t_end: float,
        max_points: int,
        *,
        virtual_engine=None,
    ) -> tuple[object, object]:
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
        if max_points <= 0 or n <= max_points:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            if col_slice is None:
                return (), ()
            return self.times[lo:hi], col_slice
        dt_win = float(t_end) - float(t_start)
        if not math.isfinite(dt_win) or dt_win <= 0.0:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            if col_slice is None:
                return (), ()
            return decimate_minmax(self.times[lo:hi], col_slice, max_points)
        buckets = max(1, max_points // 2)
        bin_dt = _snap_bin_dt(dt_win / buckets)
        inv_bin = 1.0 / bin_dt
        non_neg = self.times[0] >= 0.0
        b_lo_idx = int(self.times[lo] * inv_bin) if non_neg else math.floor(self.times[lo] * inv_bin)
        b_hi_idx = int(self.times[hi - 1] * inv_bin) if non_neg else math.floor(self.times[hi - 1] * inv_bin)
        p0 = b_lo_idx // self._DEC_BINS_PER_PAGE
        p1 = b_hi_idx // self._DEC_BINS_PER_PAGE
        if p0 == p1:
            bin_t, bin_v = self._get_dec_page(key, bin_dt, p0, virtual_engine)
            b_lo = bisect_left(bin_t, t_start)
            b_hi = bisect_right(bin_t, t_end)
            return bin_t[b_lo:b_hi], bin_v[b_lo:b_hi]
        out_t = array("d")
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

    def query(
        self,
        channel_keys,
        t_start: float,
        t_end: float,
        *,
        virtual_engine=None,
        max_points: int | None = None,
    ) -> SeriesWindow:
        keys = tuple(channel_keys)
        if not len(self.times) or t_end < t_start:
            return SeriesWindow(
                times=(),
                series={key: () for key in keys},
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
                series={key: () for key in keys},
                gaps=win_gaps,
                t_start=t_start,
                t_end=t_end,
            )

        if max_points is not None and n > max_points > 0 and len(keys) == 1:
            only = keys[0]
            col_slice = self._column_slice_for(only, lo, hi, virtual_engine)
            t_slice = self.times[lo:hi]
            v_slice = (None,) * n if col_slice is None else col_slice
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
                sample_idxs = [lo + int(round(i * step)) for i in range(max_points)]
            times_arr = self.times
            win_times = array("d", (times_arr[idx] for idx in sample_idxs))
            out_n = len(sample_idxs)
        else:
            win_times = self.times[lo:hi]
            out_n = n

        series: dict[str, object] = {}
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
        channel_keys,
        t_start: float,
        t_end: float,
        *,
        virtual_engine=None,
        max_points: int = 48,
    ) -> dict[str, tuple[float | None, ...]]:
        """Return peak-preserving decimated sparklines directly from columnar arrays."""
        keys = tuple(channel_keys)
        if not len(self.times) or t_end < t_start:
            return {key: () for key in keys}
        lo = bisect_left(self.times, t_start)
        hi = bisect_right(self.times, t_end)
        if lo >= hi:
            return {key: () for key in keys}
        out: dict[str, tuple[float | None, ...]] = {}
        for key in keys:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            if col_slice is None:
                out[key] = ()
            else:
                out[key] = decimate_minmax_values(col_slice, max_points)
        return out

    def sparkline_windows(
        self,
        channel_keys,
        t_start: float,
        t_end: float,
        *,
        virtual_engine=None,
        max_points: int = 64,
    ) -> dict[str, SparklineData]:
        """Return world-time-anchored sparklines using cached bin decimation."""
        keys = tuple(channel_keys)
        empty = SparklineData((), (), t_start, t_end)
        if not len(self.times) or t_end <= t_start:
            return {key: empty for key in keys}
        out: dict[str, SparklineData] = {}
        for key in keys:
            dt, dv = self.decimate_anchored(
                key, t_start, t_end, max_points, virtual_engine=virtual_engine
            )
            out[key] = SparklineData(dt, dv, t_start, t_end)
        return out

    def stats(
        self,
        channel_keys,
        t_start: float,
        t_end: float,
        *,
        virtual_engine=None,
    ) -> dict[str, ChannelStats]:
        keys = tuple(channel_keys)
        if not len(self.times) or t_end < t_start:
            return {key: ChannelStats(None, None, None, 0) for key in keys}
        lo = bisect_left(self.times, t_start)
        hi = bisect_right(self.times, t_end)
        if lo >= hi:
            return {key: ChannelStats(None, None, None, 0) for key in keys}
        out: dict[str, ChannelStats] = {}
        for key in keys:
            col_slice = self._column_slice_for(key, lo, hi, virtual_engine)
            if col_slice is None:
                out[key] = ChannelStats(None, None, None, 0)
            else:
                out[key] = compute_stats(col_slice)
        return out


class Timeline:
    """Replay items of one file in non-decreasing source-time order.

    Times are seconds from the start of the capture: the TRC offset, the MLG
    elapsed time, or the candump time since the first line.
    """

    kind = ""
    # The cut last row that a TRC reader excluded, if any.
    incomplete_tail = None

    def __init__(self, path, times, can_id):
        self.path = Path(path)
        self.times = times
        self.can_id = can_id
        self._checkpoints = []
        self._checkpoint_indices = []
        self._timer_ranges: tuple[tuple[float, float], ...] = DEFAULT_RANGES
        self.mlg_markers: tuple[EventRecord, ...] = ()
        self.sidecar_markers: tuple[EventRecord, ...] = ()
        self.sidecar_renames: dict[str, str] = {}
        self.auto_events: tuple[EventRecord, ...] = ()
        self.events: tuple[EventRecord, ...] = ()
        self.series: ReplaySeries | None = None
        self.watch_session = None

    def __len__(self):
        return len(self.times)

    @property
    def duration(self):
        return self.times[-1] if len(self.times) else 0.0

    def index_after(self, time):
        """Index of the first item later than time."""
        return bisect_right(self.times, time)

    def index_at(self, time):
        """Index of the first item at or after time."""
        return bisect_left(self.times, time)

    def observe(self, drive, index):
        raise NotImplementedError

    def build_checkpoints(
        self,
        timer_ranges=None,
        *,
        progress: _ProgressReporter | None = None,
        progress_range: tuple[float, float] = (0.0, 1.0),
    ):
        if timer_ranges is not None:
            merged_ranges: list[tuple[float, float]] = list(DEFAULT_RANGES)
            for pair in timer_ranges:
                normalized = (float(pair[0]), float(pair[1]))
                if normalized not in merged_ranges:
                    merged_ranges.append(normalized)
            self._timer_ranges = tuple(merged_ranges)
        drive = DriveObserver(self.can_id, timer_ranges=self._timer_ranges)
        checkpoints = []
        due = -math.inf
        times = self.times
        total = len(times)
        observe = self.observe
        p_lo, p_hi = progress_range
        p_span = p_hi - p_lo
        if progress is not None:
            progress.report("checkpoints", p_lo, "Building seek index...", force=True)
        if isinstance(self, FrameTimeline):
            ids_arr = self.ids
            flags_arr = self.flags
            payloads_list = self.payloads
            drive_frame = drive.frame
            if progress is None:
                for index in range(total):
                    t = times[index]
                    if t >= due:
                        checkpoints.append((index, drive.clone()))
                        due = t + CHECKPOINT_SECONDS
                    if not flags_arr[index]:
                        drive_frame(t, ids_arr[index], payloads_list[index])
            else:
                for index in range(total):
                    if (index & 0x7FFF) == 0:
                        frac = p_lo + (p_span * index / total if total else 0.0)
                        progress.report("checkpoints", frac, f"Indexing {index:,} / {total:,}...")
                    t = times[index]
                    if t >= due:
                        checkpoints.append((index, drive.clone()))
                        due = t + CHECKPOINT_SECONDS
                    if not flags_arr[index]:
                        drive_frame(t, ids_arr[index], payloads_list[index])
        else:
            for index in range(total):
                if progress is not None and (index & 0x7FFF) == 0:
                    frac = p_lo + (p_span * index / total if total else 0.0)
                    progress.report("checkpoints", frac, f"Indexing {index:,} / {total:,}...")
                t = times[index]
                if t >= due:
                    checkpoints.append((index, drive.clone()))
                    due = t + CHECKPOINT_SECONDS
                observe(drive, index)
        self._checkpoints = checkpoints
        self._checkpoint_indices = [index for index, _drive in checkpoints]

    def ensure_timer_ranges(self, ranges) -> bool:
        """Rebuild checkpoints when new acceleration timer ranges are requested."""
        existing = set(self._timer_ranges)
        additions = [
            (float(start), float(end))
            for start, end in ranges
            if (float(start), float(end)) not in existing
        ]
        if not additions:
            return False
        self.build_checkpoints(timer_ranges=(*self._timer_ranges, *additions))
        return True

    def checkpoint_before(self, index):
        """Return the checkpoint index and DriveObserver copy at or before index."""
        position = bisect_right(self._checkpoint_indices, index) - 1
        if position < 0:
            return 0, DriveObserver(self.can_id, timer_ranges=self._timer_ranges)
        start, saved = self._checkpoints[position]
        return start, saved.clone()

    def drive_at(self, index):
        """Return a drive observer that has seen every item before index."""
        start, drive = self.checkpoint_before(index)
        for item in range(start, index):
            self.observe(drive, item)
        return drive

    def rebuild_events(self) -> tuple[EventRecord, ...]:
        self.events = merge_events(
            mlg_markers=self.mlg_markers,
            sidecar_markers=self.sidecar_markers,
            auto_events=self.auto_events,
            renames=self.sidecar_renames,
        )
        return self.events

    def _persist_sidecar(self) -> None:
        if not self.path.parent.exists():
            return
        if self.sidecar_markers or self.sidecar_renames:
            save_sidecar(self.path, self.sidecar_markers, self.sidecar_renames)
        else:
            sidecar_path(self.path).unlink(missing_ok=True)

    def rename_marker(
        self,
        event: EventRecord,
        new_label: str,
        *,
        persist: bool = True,
    ) -> EventRecord | None:
        cleaned = str(new_label).strip()
        if not event.is_manual or not cleaned:
            return None
        if event.source == "sidecar":
            updated: list[EventRecord] = []
            matched = False
            for item in self.sidecar_markers:
                if (
                    not matched
                    and abs(item.time - event.time) <= 1e-6
                    and item.rename_key == event.rename_key
                ):
                    updated.append(
                        EventRecord(
                            time=item.time,
                            kind="Manual",
                            label=cleaned,
                            source="sidecar",
                            original_label=cleaned,
                        )
                    )
                    matched = True
                else:
                    updated.append(item)
            if not matched:
                return None
            self.sidecar_markers = tuple(updated)
            self.sidecar_renames.pop(event.rename_key, None)
        else:
            self.sidecar_renames[event.rename_key] = cleaned
        if persist:
            self._persist_sidecar()
        self.rebuild_events()
        for item in self.events:
            if item.is_manual and abs(item.time - event.time) <= 1e-6 and item.label == cleaned:
                return item
        return None

    def add_marker(
        self,
        time_s: float,
        label: str | None = None,
        *,
        persist: bool = True,
    ) -> EventRecord:
        """Append a manual sidecar marker on this timeline without mutating raw logs."""
        clamped = max(0.0, min(float(self.duration), float(time_s)))
        cleaned = (str(label).strip() if label is not None else "")
        if not cleaned:
            manual_count = sum(1 for ev in self.events if ev.is_manual)
            cleaned = f"Marker {manual_count + 1}"
        record = EventRecord(
            time=clamped,
            kind="Manual",
            label=cleaned,
            source="sidecar",
            original_label=cleaned,
        )
        self.sidecar_markers = (*self.sidecar_markers, record)
        if persist:
            self._persist_sidecar()
        self.rebuild_events()
        return record

    def remove_marker(
        self,
        *,
        time_s: float | None = None,
        label: str | None = None,
        persist: bool = True,
    ) -> EventRecord | None:
        """Remove the first matching manual sidecar marker and persist sidecar JSON."""
        removed: EventRecord | None = None
        kept: list[EventRecord] = []
        for item in self.sidecar_markers:
            match = False
            if removed is None:
                if time_s is not None and abs(item.time - float(time_s)) <= 1e-3:
                    if label is None or item.label == str(label) or item.original_label == str(label):
                        match = True
                elif time_s is None and label is not None and item.label == str(label):
                    match = True
            if match:
                removed = item
            else:
                kept.append(item)
        if removed is None:
            return None
        self.sidecar_markers = tuple(kept)
        self.sidecar_renames.pop(removed.rename_key, None)
        if persist:
            self._persist_sidecar()
        self.rebuild_events()
        return removed

    def clear_sidecar_markers(self, *, persist: bool = True) -> int:
        """Remove all manual sidecar markers from this timeline."""
        count = len(self.sidecar_markers)
        if count == 0:
            return 0
        self.sidecar_markers = ()
        if persist:
            self._persist_sidecar()
        self.rebuild_events()
        return count


class FrameTimeline(Timeline):
    """Standard frames that the dashboard consumes, and error records."""

    def __init__(self, path, kind, times, ids, flags, payloads, can_id):
        super().__init__(path, times, can_id)
        self.kind = kind
        self.ids = ids
        self.flags = flags
        self.payloads = payloads

    def item(self, index, received=None):
        return FrameRecord(
            arbitration_id=self.ids[index],
            data=self.payloads[index],
            timestamp=self.times[index],
            received_monotonic=received,
            is_error_frame=bool(self.flags[index] & FLAG_ERROR),
        )

    def observe(self, drive, index):
        if not self.flags[index]:
            drive.frame(self.times[index], self.ids[index], self.payloads[index])


class RecordTimeline(Timeline):
    """Snapshot records of a dashboard MLG recording, raw values by source."""

    kind = "MLG"

    def __init__(self, path, times, columns, can_id, *, channel_defs=()):
        super().__init__(path, times, can_id)
        self.columns = columns
        self.channel_defs = tuple(channel_defs)
        self._drive_columns = tuple(
            (name, columns[name]) for name in DRIVE_SOURCES if name in columns
        )

    def item(self, index, received=None):
        return SnapshotRecord(
            self.times[index],
            {name: column[index] for name, column in self.columns.items()},
            received,
        )

    def observe(self, drive, index):
        drive.record(
            self.times[index],
            {name: column[index] for name, column in self._drive_columns},
        )


class CsvTimeline(Timeline):
    """Seekable decoded timeline loaded from a native or RomRaider Logger CSV file."""

    kind = "CSV"

    def __init__(
        self,
        path,
        times,
        columns,
        can_id,
        *,
        channel_defs=(),
        logparam_to_key: dict[str, str] | None = None,
        mappings=(),
        delimiter: str = ",",
    ):
        super().__init__(path, times, can_id)
        self.columns = columns
        self.channel_defs = tuple(channel_defs)
        self.logparam_to_key = dict(logparam_to_key or {})
        self.mappings = tuple(mappings)
        self.delimiter = delimiter
        self._drive_columns = tuple(
            (name, columns[name]) for name in DRIVE_SOURCES if name in columns
        )

    def item(self, index, received=None):
        row = {name: column[index] for name, column in self.columns.items()}
        lp_vals = None
        if self.logparam_to_key:
            lp_vals = {
                lp: self.columns[key][index]
                for lp, key in self.logparam_to_key.items()
                if key in self.columns
            }
        return SnapshotRecord(
            self.times[index],
            row,
            received,
            logparam_values=lp_vals,
            decoded=True,
        )

    def observe(self, drive, index):
        if self._drive_columns:
            drive.record(
                self.times[index],
                {name: column[index] for name, column in self._drive_columns},
            )


class _FrameColumns:
    def __init__(self):
        self.times = array("d")
        self.ids = array("H")
        self.flags = array("B")
        self.payloads = []

    def append(self, time, can_id, flags, payload):
        if self.times and time < self.times[-1]:
            time = self.times[-1]
        self.times.append(time)
        self.ids.append(can_id)
        self.flags.append(flags)
        self.payloads.append(payload)

    def timeline(self, path, kind, can_id):
        return FrameTimeline(
            path,
            kind,
            self.times,
            self.ids,
            self.flags,
            self.payloads,
            can_id,
        )


def _telemetry_ids(can_id: int) -> set[int]:
    return set(range(can_id, can_id + can_telemetry_schema.WATCH_FRAME_OFFSET + 1))


def _load_trc(
    path,
    can_id,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
):
    path = Path(path)
    kept = _telemetry_ids(can_id) | set(OBSERVED_IDS)
    kept_id_bytes: dict[bytes, int] = {}
    for cid in kept:
        kept_id_bytes[f"{cid:04X}".encode("ascii")] = cid
        kept_id_bytes[f"{cid:04x}".encode("ascii")] = cid

    columns = _FrameColumns()
    times_arr = columns.times
    ids_arr = columns.ids
    flags_arr = columns.flags
    payloads_list = columns.payloads
    times_append = times_arr.append
    ids_append = ids_arr.append
    flags_append = flags_arr.append
    payloads_append = payloads_list.append
    last_time = -math.inf

    hex_byte = _HEX_BYTE_MAP
    valid_dlc = _VALID_DLC_BYTES
    parse_record = peak_trc_audit._parse_record
    status_cls = peak_trc_audit.StatusRecord
    rx_tok = b"Rx"
    tx_tok = b"Tx"

    file_size = path.stat().st_size
    size_mb = file_size / (1024 * 1024)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading TRC (0.0 / {size_mb:.1f} MB)...", force=True)

    incomplete_tail = None
    bytes_read = 0
    with path.open("rb", buffering=262144) as stream:
        line_number = 0
        pending = None
        headers: dict[str, str] = {}
        unix_start_seconds = None
        for raw in stream:
            line_number += 1
            bytes_read += len(raw)
            stripped = raw.rstrip(b"\r\n")
            if not stripped.strip():
                continue
            if not stripped.startswith(b";"):
                pending = (line_number, raw, raw.endswith(b"\n"))
                break
            line = peak_trc_audit._comment_text(stripped)
            unix_start = peak_trc_audit.UNIX_START_RE.match(line)
            if unix_start:
                try:
                    value = float(unix_start.group("value").strip())
                except ValueError:
                    value = math.nan
                if not math.isfinite(value) or not 0 <= value <= 0xFFFFFFFF:
                    raise peak_trc_audit.TraceError(f"{path}:{line_number}: invalid Unix start seconds")
                if unix_start_seconds is not None and value != unix_start_seconds:
                    raise peak_trc_audit.TraceError(f"{path}:{line_number}: conflicting Unix start seconds")
                unix_start_seconds = value
                continue
            header = peak_trc_audit.HEADER_RE.match(line)
            if header:
                headers[header.group("key")] = header.group("value").strip()
                continue
        if headers.get("FILEVERSION") != "1.1":
            raise peak_trc_audit.TraceError(
                f"{path}: expected PEAK TRC file version 1.1, got "
                f"{headers.get('FILEVERSION')!r}"
            )

        def _append_fallback(lno: int, raw_bytes: bytes, terminated: bool) -> bool:
            nonlocal incomplete_tail, last_time
            stripped_row = raw_bytes.rstrip(b"\r\n")
            if not stripped_row.strip() or stripped_row.startswith(b";"):
                return True
            try:
                rec = parse_record(path, lno, stripped_row)
            except peak_trc_audit.TraceError as err:
                if not terminated:
                    incomplete_tail = peak_trc_audit.IncompleteTail(
                        line_number=lno,
                        size=len(stripped_row),
                        reason=str(err),
                    )
                    warnings.warn(
                        f"{path}: excluded incomplete last row {lno} ({len(stripped_row)} bytes): {err}",
                        peak_trc_audit.IncompleteTailWarning,
                        stacklevel=2,
                    )
                    return False
                raise
            t_s = rec.offset_ms / 1000.0
            if isinstance(rec, status_cls):
                if rec.kind == "Error":
                    if t_s < last_time:
                        t_s = last_time
                    else:
                        last_time = t_s
                    times_append(t_s)
                    ids_append(0)
                    flags_append(FLAG_ERROR)
                    payloads_append(b"")
                return True
            if rec.extended or rec.remote or rec.can_id not in kept:
                return True
            if t_s < last_time:
                t_s = last_time
            else:
                last_time = t_s
            times_append(t_s)
            ids_append(rec.can_id)
            flags_append(0)
            payloads_append(rec.data if type(rec.data) is bytes else bytes(rec.data))
            return True

        if pending is not None:
            _append_fallback(pending[0], pending[1], pending[2])

        row_count = 0
        for raw in stream:
            line_number += 1
            bytes_read += len(raw)
            row_count += 1
            if progress is not None and (row_count & 0x3FFF) == 0:
                frac = p_lo + (p_span * bytes_read / file_size if file_size else 0.0)
                progress.report(
                    "reading",
                    frac,
                    f"Reading TRC ({bytes_read / (1024 * 1024):.1f} / {size_mb:.1f} MB)...",
                )
            if not raw or raw[-1] != 10:
                _append_fallback(line_number, raw, False)
                continue
            parts = raw.split()
            n_parts = len(parts)
            if n_parts == 0 or parts[0][0] == 59:  # b';'
                continue
            if n_parts >= 5 and (parts[2] == rx_tok or parts[2] == tx_tok) and parts[0][-1] == 41:
                dlc = valid_dlc.get(parts[4])
                if dlc is not None and n_parts == 5 + dlc:
                    id_tok = parts[3]
                    cid = kept_id_bytes.get(id_tok)
                    if cid is None:
                        if len(id_tok) in (4, 8):
                            continue
                    else:
                        try:
                            t_s = float(parts[1]) / 1000.0
                            if dlc == 8:
                                payload = bytes((
                                    hex_byte[parts[5]],
                                    hex_byte[parts[6]],
                                    hex_byte[parts[7]],
                                    hex_byte[parts[8]],
                                    hex_byte[parts[9]],
                                    hex_byte[parts[10]],
                                    hex_byte[parts[11]],
                                    hex_byte[parts[12]],
                                ))
                            elif dlc == 0:
                                payload = b""
                            else:
                                payload = bytes(hex_byte[tok] for tok in parts[5:])
                        except (KeyError, ValueError):
                            _append_fallback(line_number, raw, True)
                            continue
                        if t_s < last_time:
                            t_s = last_time
                        else:
                            last_time = t_s
                        times_append(t_s)
                        ids_append(cid)
                        flags_append(0)
                        payloads_append(payload)
                        continue
            _append_fallback(line_number, raw, True)

    timeline = columns.timeline(path, "TRC", can_id)
    timeline.incomplete_tail = incomplete_tail
    return timeline


def _load_candump(
    path,
    can_id,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
):
    path = Path(path)
    kept = _telemetry_ids(can_id) | set(OBSERVED_IDS)
    columns = _FrameColumns()
    first = None
    last = 0.0
    file_size = path.stat().st_size
    size_mb = file_size / (1024 * 1024)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading candump (0.0 / {size_mb:.1f} MB)...", force=True)
    bytes_read = 0
    with path.open("r", encoding="utf-8", buffering=262144) as source:
        for idx, line in enumerate(source):
            bytes_read += len(line)
            if progress is not None and (idx & 0x3FFF) == 0:
                frac = p_lo + (p_span * bytes_read / file_size if file_size else 0.0)
                progress.report(
                    "reading",
                    frac,
                    f"Reading candump ({bytes_read / (1024 * 1024):.1f} / {size_mb:.1f} MB)...",
                )
            parsed = can_telemetry.parse_candump_line(line)
            if parsed is None:
                continue
            frame_id, payload, timestamp = parsed
            if timestamp is not None:
                if first is None:
                    first = timestamp
                last = max(last, timestamp - first)
            if frame_id in kept:
                columns.append(last, frame_id, 0, payload)
    return columns.timeline(path, "candump", can_id)


def _channel_key(name):
    return recording.current_channel_name(name).lower()


def _load_mlg(
    path,
    can_id,
    schema_path,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
):
    path = Path(path)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading {path.name}...", force=True)
    data = path.read_bytes()
    total_bytes = len(data)
    size_mb = total_bytes / (1024 * 1024)
    data_begin, record_length, fields = mlvlg.parse_header_and_fields(path, data)
    watch_session = recording.load_watch_sidecar(path)
    sources_by_name = {
        _channel_key(binding.spec.name): binding.source
        for binding in recording.build_bindings(schema_path, watch_session=watch_session)
    }
    sources: list[str | None] = []
    extra_channel_defs = []
    used_extra_keys: set[str] = set()
    for field in fields:
        src = sources_by_name.get(_channel_key(field.name))
        if src is None:
            raw_name = (field.name or "").strip()
            if raw_name:
                slug = csv_log._slugify(raw_name)
                cat_low = (field.category or "").strip().lower()
                prefix = "ext:" if "external" in cat_low else "mlg:"
                cand = f"{prefix}{slug}"
                suffix = 2
                while cand in used_extra_keys:
                    cand = f"{prefix}{slug}_{suffix}"
                    suffix += 1
                used_extra_keys.add(cand)
                src = cand
                extra_channel_defs.append(
                    csv_log.ProtocolParameter(
                        key=cand,
                        param_id=slug,
                        label=raw_name,
                        group=field.category or "MLG Extra",
                        unit=field.units or "",
                        digits=max(0, int(field.digits)),
                        numeric=True,
                        description=f"MLG recorded channel {raw_name!r}",
                    )
                )
        sources.append(src)
    if "elapsed" not in sources or "seq8" not in sources:
        raise ReplayError(
            f"{path.name} is not a v3 dashboard MLG recording: it has no "
            "Elapsed or Telemetry seq channel"
        )
    elapsed_position = sources.index("elapsed")
    seq_position = sources.index("seq8")
    columns = {}
    kept_appends = []
    for position, source in enumerate(sources):
        if source is None or source in {"date", "elapsed"}:
            continue
        column = columns.setdefault(source, array("f"))
        fld = fields[position]
        scale = float(getattr(fld, "scale", 1.0))
        transform = float(getattr(fld, "transform", 0.0))
        is_extra = source in used_extra_keys
        needs_scale = is_extra and (
            (math.isfinite(scale) and scale != 1.0)
            or (math.isfinite(transform) and transform != 0.0)
        )
        kept_appends.append((position, column.append, needs_scale, scale, transform))
    record = struct.Struct(
        ">" + "".join(mlvlg.FIELD_STRUCTS[field.field_type][1:] for field in fields)
    )
    unpack_from = record.unpack_from
    u16_unpack_from = struct.Struct(">H").unpack_from
    mv = memoryview(data)
    times = array("d")
    times_append = times.append
    mlg_markers: list[EventRecord] = []
    offset = data_begin
    last_tick = None
    last_data_elapsed: float | None = None
    last_data_ticks: int | None = None
    pending_early_markers: list[tuple[int, str]] = []
    block_counter = 0
    data_records = 0
    marker_size = mlvlg.MLG_MARKER_MESSAGE_SIZE
    data_block_size = 4 + record_length + 1
    marker_block_size = 4 + marker_size
    while offset < total_bytes:
        if progress is not None and (block_counter & 0x1FFF) == 0:
            frac = p_lo + (p_span * offset / total_bytes if total_bytes else 0.0)
            progress.report(
                "reading",
                frac,
                f"Reading MLG ({offset / (1024 * 1024):.1f} / {size_mb:.1f} MB)...",
            )
        if offset + 4 > total_bytes:
            raise mlvlg.MlvlgError(f"{path}: truncated MLVLG block header")
        block_type = data[offset]
        counter = data[offset + 1]
        if counter != (block_counter & 0xFF):
            raise mlvlg.MlvlgError(
                f"{path}: invalid block counter at block {block_counter}"
            )
        block_counter += 1
        if block_type == 1:
            if offset + marker_block_size > total_bytes:
                raise mlvlg.MlvlgError(f"{path}: truncated MLVLG marker block")
            _counter, marker_ticks, message = mlvlg.decode_marker_block(
                data[offset : offset + marker_block_size]
            )
            offset += marker_block_size
            if last_data_elapsed is None or last_data_ticks is None:
                pending_early_markers.append((marker_ticks, message))
            else:
                delta_ticks = (marker_ticks - last_data_ticks) & 0xFFFF
                marker_time = last_data_elapsed + delta_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND
                mlg_markers.append(
                    EventRecord(
                        time=marker_time,
                        kind="Manual",
                        label=message or "Marker",
                        source="mlg",
                        original_label=message or "Marker",
                    )
                )
            continue
        if block_type != 0:
            raise mlvlg.MlvlgError(f"{path}: unsupported MLVLG block type {block_type}")
        if offset + data_block_size > total_bytes:
            raise mlvlg.MlvlgError(f"{path}: truncated MLVLG data block")
        payload_start = offset + 4
        payload_end = payload_start + record_length
        if (sum(mv[payload_start:payload_end]) & 0xFF) != data[payload_end]:
            raise mlvlg.MlvlgError(
                f"{path}: CRC mismatch at data record {data_records}"
            )
        data_records += 1
        data_ticks = u16_unpack_from(data, offset + 2)[0]
        values = unpack_from(data, payload_start)
        offset += data_block_size
        t_val = float(values[elapsed_position])
        if last_data_elapsed is not None and t_val < last_data_elapsed:
            t_val = last_data_elapsed
        if pending_early_markers:
            for marker_ticks, message in pending_early_markers:
                marker_time = min(t_val, marker_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND)
                mlg_markers.append(
                    EventRecord(
                        time=marker_time,
                        kind="Manual",
                        label=message or "Marker",
                        source="mlg",
                        original_label=message or "Marker",
                    )
                )
            pending_early_markers.clear()
        # Clamp any marker recorded right before this data block so timestamp
        # wrap over a long silent gap cannot place a marker past the next block.
        if mlg_markers and mlg_markers[-1].time > t_val:
            clamped_t = last_data_elapsed if last_data_elapsed is not None else t_val
            prev = mlg_markers[-1]
            mlg_markers[-1] = EventRecord(
                time=clamped_t,
                kind=prev.kind,
                label=prev.label,
                source=prev.source,
                original_label=prev.original_label,
            )
        last_data_elapsed = t_val
        last_data_ticks = data_ticks
        seq = values[seq_position]
        if seq == last_tick:
            # A bridge record repeats the last snapshot across a gap.
            continue
        last_tick = seq
        if times and t_val < times[-1]:
            t_val = times[-1]
        times_append(t_val)
        for position, append_fn, needs_scale, scale, transform in kept_appends:
            raw_v = values[position]
            if needs_scale and math.isfinite(raw_v):
                append_fn((float(raw_v) + transform) * scale)
            else:
                append_fn(raw_v)
    if data_records == 0:
        raise mlvlg.MlvlgError(f"{path}: MLVLG contains no data records")
    timeline = RecordTimeline(path, times, columns, can_id, channel_defs=extra_channel_defs)
    timeline.watch_session = watch_session
    timeline.mlg_markers = tuple(mlg_markers)
    return timeline


def _load_csv(
    path,
    can_id,
    schema_path,
    *,
    catalog=None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> CsvTimeline:
    eff_catalog = catalog
    if eff_catalog is None and schema_path is not None and Path(schema_path).is_file():
        from tools.can_dashboard import channels as dashboard_channels

        eff_catalog = dashboard_channels.ChannelCatalog.from_schema(
            can_telemetry.load_schema(schema_path)
        )
    parsed = csv_log.parse_csv_log(
        path,
        catalog=eff_catalog,
        progress=progress,
        progress_range=progress_range,
    )
    return CsvTimeline(
        parsed.path,
        parsed.times,
        parsed.columns,
        can_id,
        channel_defs=parsed.channel_defs,
        logparam_to_key=parsed.logparam_to_key,
        mappings=parsed.mappings,
        delimiter=parsed.delimiter,
    )


def build_analysis(
    timeline: Timeline,
    *,
    schema_path: Path = can_telemetry.DEFAULT_SCHEMA,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> tuple[tuple[EventRecord, ...], ReplaySeries]:
    """Single linear pass producing deterministic auto-events and ReplaySeries."""
    replay_model = DashboardModel(
        timeline.can_id,
        1,
        schema_path,
        timer_ranges=timeline._timer_ranges,
    )
    if timeline.watch_session is not None:
        replay_model.set_watch_session(timeline.watch_session)
    detector = EventDetector()
    auto_events: list[EventRecord] = []
    series_times = array("d")
    series_times_append = series_times.append
    columns: dict[str, array] = {}
    col_items: list[tuple[str, object]] = []
    nan = math.nan
    model_numeric = replay_model.numeric_values

    def _record_row(sample_time: float) -> None:
        numeric = model_numeric()
        sample_index = len(series_times)
        series_times_append(sample_time)
        num_get = numeric.get
        matched = 0
        for key, col_append in col_items:
            val = num_get(key)
            if val is None:
                col_append(nan)
            else:
                col_append(val)
                matched += 1
        if matched < len(numeric):
            for key, val in numeric.items():
                if key not in columns:
                    col = array("f", [nan] * sample_index)
                    col.append(val)
                    columns[key] = col
                    col_items.append((key, col.append))

    is_record = isinstance(timeline, RecordTimeline)
    last_stock_sample = -math.inf
    saw_snapshot = False
    times = timeline.times
    total = len(times)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("analyzing", p_lo, f"Analyzing 0 / {total:,}...", force=True)
    if is_record:
        tl_cols = timeline.columns
        seq_col = tl_cols.get("seq8")
        verified_col = tl_cols.get("schema_verified")
        speed_col = tl_cols.get("vehicle_speed_kmh")
        rpm_col = tl_cols.get("stock_rpm")
        gear_col = tl_cols.get("gear_raw")
        tcm_gear_col = tl_cols.get("tcm_gear")
        ascd_col = tl_cols.get("ascd_button_raw")
        dash_col = tl_cols.get("dashboard_state_raw")
        stock_cols = tuple(
            (key, tl_cols[key])
            for key in _STOCK_FIELD_KEYS
            if key in tl_cols
        )
        field_cols = tuple(
            (name, tl_cols[name])
            for name in replay_model._field_names
            if name in tl_cols
        )
        watch_cols = ()
        if timeline.watch_session is not None:
            watch_cols = tuple(
                (
                    slot.name,
                    tl_cols[f"watch:{slot.name}"]
                    if f"watch:{slot.name}" in tl_cols
                    else tl_cols[slot.name],
                )
                for group in timeline.watch_session.groups
                for slot in group
                if f"watch:{slot.name}" in tl_cols or slot.name in tl_cols
            )
        extra_ext_cols = tuple(
            (k, col) for k, col in tl_cols.items() if k.startswith("ext:")
        )
        extra_proto_cols = tuple(
            (k, col)
            for k, col in tl_cols.items()
            if k.startswith(("obd:", "uds:", "ncs:", "ssm:", "csv:", "mlg:"))
        )
        proc_cols = replay_model.process_record_columns
        det_obs = detector.observe
        for index in range(total):
            if progress is not None and (index & 0x07FF) == 0:
                frac = p_lo + (p_span * index / total if total else 0.0)
                progress.report("analyzing", frac, f"Analyzing {index:,} / {total:,} records...")
            t = times[index]
            if extra_ext_cols:
                replay_model.update_external_values(
                    {k: col[index] for k, col in extra_ext_cols}, now=t
                )
            if extra_proto_cols:
                replay_model.update_protocol_values(
                    {k: col[index] for k, col in extra_proto_cols}, now=t
                )
            snap = proc_cols(
                t,
                index,
                seq_col=seq_col,
                verified_col=verified_col,
                speed_col=speed_col,
                rpm_col=rpm_col,
                gear_col=gear_col,
                tcm_gear_col=tcm_gear_col,
                ascd_col=ascd_col,
                dash_col=dash_col,
                stock_cols=stock_cols,
                field_cols=field_cols,
                watch_cols=watch_cols,
                now=t,
            )
            if snap is not None:
                saw_snapshot = True
                ev = det_obs(t, replay_model)
                if ev:
                    auto_events.extend(ev)
                _record_row(t)
            elif not saw_snapshot and (t - last_stock_sample) >= 0.02:
                numeric = model_numeric()
                if numeric:
                    last_stock_sample = t
                    ev = det_obs(t, replay_model)
                    if ev:
                        auto_events.extend(ev)
                    _record_row(t)
    elif isinstance(timeline, CsvTimeline):
        det_obs = detector.observe
        for index in range(total):
            if progress is not None and (index & 0x07FF) == 0:
                frac = p_lo + (p_span * index / total if total else 0.0)
                progress.report("analyzing", frac, f"Analyzing {index:,} / {total:,} CSV rows...")
            t = times[index]
            replay_model.process_record(timeline.item(index, t), t)
            ev = det_obs(t, replay_model)
            if ev:
                auto_events.extend(ev)
            _record_row(t)
    elif isinstance(timeline, FrameTimeline):
        ids_arr = timeline.ids
        flags_arr = timeline.flags
        payloads_list = timeline.payloads
        proc_raw = replay_model.process_frame_raw
        det_obs = detector.observe
        for index in range(total):
            if progress is not None and (index & 0x1FFF) == 0:
                frac = p_lo + (p_span * index / total if total else 0.0)
                progress.report("analyzing", frac, f"Analyzing {index:,} / {total:,} frames...")
            t = times[index]
            snap = proc_raw(
                ids_arr[index],
                payloads_list[index],
                t,
                bool(flags_arr[index] & FLAG_ERROR),
                t,
            )
            if snap is not None:
                saw_snapshot = True
                ev = det_obs(t, replay_model)
                if ev:
                    auto_events.extend(ev)
                _record_row(t)
            elif not saw_snapshot and (t - last_stock_sample) >= 0.02:
                # Capture stock-only traces (e.g. TRC without telemetry frames).
                numeric = model_numeric()
                if numeric:
                    last_stock_sample = t
                    ev = det_obs(t, replay_model)
                    if ev:
                        auto_events.extend(ev)
                    _record_row(t)
    else:
        det_obs = detector.observe
        for index in range(total):
            if progress is not None and (index & 0x1FFF) == 0:
                frac = p_lo + (p_span * index / total if total else 0.0)
                progress.report("analyzing", frac, f"Analyzing {index:,} / {total:,}...")
            t = times[index]
            item = timeline.item(index, t)
            snap = replay_model.process_frame(item, t)
            if snap is not None:
                saw_snapshot = True
                ev = det_obs(t, replay_model)
                if ev:
                    auto_events.extend(ev)
                _record_row(t)
            elif not saw_snapshot and (t - last_stock_sample) >= 0.02:
                numeric = model_numeric()
                if numeric:
                    last_stock_sample = t
                    ev = det_obs(t, replay_model)
                    if ev:
                        auto_events.extend(ev)
                    _record_row(t)

    gaps = detect_gaps(series_times)
    return tuple(auto_events), ReplaySeries(series_times, columns, gaps)


def load_timeline(
    path,
    can_id,
    schema_path=can_telemetry.DEFAULT_SCHEMA,
    *,
    catalog=None,
    progress: _ProgressReporter | None = None,
):
    """Load one replay file; the suffix selects TRC, MLG, CSV, or candump."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".mlg":
        read_range = (0.0, 0.25)
        ckpt_range = (0.25, 0.35)
        ana_range = (0.35, 0.99)
    else:
        read_range = (0.0, 0.50)
        ckpt_range = (0.50, 0.60)
        ana_range = (0.60, 0.99)
    try:
        if suffix == ".trc":
            timeline = _load_trc(path, can_id, progress=progress, progress_range=read_range)
        elif suffix == ".mlg":
            timeline = _load_mlg(
                path, can_id, schema_path, progress=progress, progress_range=read_range
            )
        elif suffix in (".csv", ".tsv"):
            timeline = _load_csv(
                path,
                can_id,
                schema_path,
                catalog=catalog,
                progress=progress,
                progress_range=read_range,
            )
        else:
            timeline = _load_candump(path, can_id, progress=progress, progress_range=read_range)
    except (
        OSError,
        UnicodeError,
        struct.error,
        peak_trc_audit.TraceError,
        mlvlg.MlvlgError,
        csv_log.LogFormatError,
    ) as error:
        raise ReplayError(str(error)) from error
    if not len(timeline):
        raise ReplayError(f"{path.name} holds nothing to replay")
    timeline.build_checkpoints(progress=progress, progress_range=ckpt_range)
    if schema_path is not None and Path(schema_path).is_file():
        timeline.auto_events, timeline.series = build_analysis(
            timeline,
            schema_path=schema_path,
            progress=progress,
            progress_range=ana_range,
        )
    if progress is not None:
        progress.report("finalizing", 1.0, "Finalizing timeline...", force=True)
    sidecar_markers, sidecar_renames = load_sidecar(path)
    timeline.sidecar_markers = sidecar_markers
    timeline.sidecar_renames = sidecar_renames
    timeline.rebuild_events()
    return timeline


def load_replay(
    path,
    can_id,
    schema_path,
    emit,
    stop_event=None,
    *,
    catalog=None,
    emit_progress: bool = False,
):
    """Load one replay file on a worker thread and emit its outcome.

    An exception would end the worker without a status and leave the source
    loading, so every failure becomes a terminal error status.
    """
    replay_path = Path(path)
    reporter = (
        _ProgressReporter(
            replay_path.name,
            emit if emit_progress else None,
            stop_event=stop_event,
        )
        if (emit_progress or stop_event is not None)
        else None
    )
    try:
        if reporter is not None:
            timeline = load_timeline(
                path, can_id, schema_path, catalog=catalog, progress=reporter
            )
        else:
            timeline = load_timeline(path, can_id, schema_path, catalog=catalog)
    except _ReplayCancelled:
        emit(SourceStatus("stopped", f"cancelled loading {replay_path.name}"))
        return
    except ReplayError as error:
        emit(SourceStatus("error", f"replay failed: {error}"))
        return
    except Exception as error:
        emit(SourceStatus(
            "error", f"replay failed: {type(error).__name__}: {error}"
        ))
        return
    emit(ReplayLoaded(timeline))


class ReplayPlayer:
    """Position, speed, and loop region of one loaded timeline.

    The player maps the window clock onto source time from an anchor that
    every play, seek, and speed change resets. It hands out index ranges;
    the caller feeds them to the model and rebuilds the model on a seek.
    """

    def __init__(self, timeline, speed=1.0, loop=False):
        self.timeline = timeline
        self.speed = speed
        self.loop = loop
        self.loop_in = None
        self.loop_out = None
        self.position = 0.0
        self.index = 0
        self.playing = False
        self._anchor_host = None
        self._anchor_position = 0.0

    @property
    def duration(self):
        return self.timeline.duration

    def region(self):
        """Source-time bounds of the loop region."""
        start = 0.0 if self.loop_in is None else self.loop_in
        stop = self.duration if self.loop_out is None else self.loop_out
        return start, stop

    def _stop(self):
        stop = self.region()[1]
        if not self.loop or self.position >= stop:
            return self.duration
        return stop

    def at_stop(self):
        return self.position >= self._stop()

    def past_region(self):
        """Whether the position lies at or after the end of the loop region."""
        return self.position >= self.region()[1]

    def _anchor(self, host_now):
        self._anchor_host = host_now
        self._anchor_position = self.position

    def host_time(self, time, host_now):
        """Window-clock time at which a source time plays, capped at now."""
        if self._anchor_host is None:
            return host_now
        return min(
            host_now,
            self._anchor_host + (time - self._anchor_position) / self.speed,
        )

    def seek_bounds(self, target):
        """Clamped target and (warmup_first, warmup_last) indices without mutating cursor."""
        clamped = min(max(target, 0.0), self.duration)
        last = self.timeline.index_after(clamped)
        first = self.timeline.index_at(clamped - WARMUP_SECONDS)
        return clamped, first, last

    def apply_seek(self, target, host_now):
        """Atomically commit a seek position, index, and host anchor."""
        clamped = min(max(target, 0.0), self.duration)
        self.position = clamped
        self.index = self.timeline.index_after(clamped)
        self._anchor(host_now)

    def seek(self, target, host_now):
        """Move to target and return the index range that warms a new model."""
        clamped, first, last = self.seek_bounds(target)
        self.position = clamped
        self.index = last
        self._anchor(host_now)
        return first, last

    def play(self, host_now):
        self.playing = True
        self._anchor(host_now)

    def pause(self):
        self.playing = False

    def set_speed(self, speed, host_now):
        self.speed = speed
        self._anchor(host_now)

    def set_loop_in(self):
        self.loop_in = self.position
        if self.loop_out is not None and self.loop_out <= self.loop_in:
            self.loop_out = None

    def set_loop_out(self):
        self.loop_out = self.position
        if self.loop_in is not None and self.loop_in >= self.loop_out:
            self.loop_in = None

    def plan_advance(self, host_now):
        """Return the due item range at host_now without mutating the cursor."""
        first = self.index
        stop = self._stop()
        if not self.playing or self._anchor_host is None:
            return AdvancePlan(
                first=first,
                due_end=first,
                target_s=self.position,
                stop_s=stop,
                at_stop=False,
            )
        target = (
            self._anchor_position
            + (host_now - self._anchor_host) * self.speed
        )
        at_stop = target >= stop
        if at_stop:
            target = stop
        due_end = self.timeline.index_after(target)
        return AdvancePlan(
            first=first,
            due_end=due_end,
            target_s=target,
            stop_s=stop,
            at_stop=at_stop,
        )

    def commit_advance(self, plan, consumed_end, host_now):
        """Commit the consumed prefix of plan and return whether stop was reached."""
        consumed = max(plan.first, min(consumed_end, plan.due_end))
        if consumed < plan.due_end:
            self.index = consumed
            if consumed > plan.first:
                # Fall behind the window clock rather than skipping items.
                last_time = self.timeline.times[consumed - 1]
                self.position = max(self.position, last_time)
                self._anchor_host = host_now
                self._anchor_position = last_time
            return False
        self.index = plan.due_end
        self.position = max(self.position, plan.target_s)
        return plan.at_stop

    def advance(self, host_now):
        """Return the item range due now and whether playback hit its stop."""
        plan = self.plan_advance(host_now)
        if not self.playing or self._anchor_host is None:
            return plan.first, plan.first, False
        consumed_end = min(plan.due_end, plan.first + MAX_ITEMS_PER_STEP)
        ended = self.commit_advance(plan, consumed_end, host_now)
        return plan.first, consumed_end, ended


def next_speed(speed):
    """The replay speed after speed in SPEEDS, wrapping to the slowest."""
    for candidate in SPEEDS:
        if candidate > speed + 1e-9:
            return candidate
    return SPEEDS[0]
