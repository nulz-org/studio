"""Seekable replay of PEAK TRC 1.1, SocketCAN candump, CSV, and MLVLG v2 recordings.

A replay loads the file into a time-ordered timeline before playback. The
player maps host wall/monotonic time onto source time so playback can pause,
seek, change speed, and loop a region. On seek, a checkpoint copy of the
acceleration/drive observer restores history up to the warm-up boundary and
replays the preceding window so derived state is current when playback resumes.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
import math
from pathlib import Path
import re
import struct
import time
import warnings

from nulz import channels as dashboard_channels
from nulz import csv_log
from nulz.acceleration import DEFAULT_RANGES
from nulz.events import (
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
from nulz.formats import mlvlg, trc as peak_trc_audit
from nulz.model import (
    DriveObserver,
    FrameRecord,
    SnapshotRecord,
    TelemetryModel,
    _finite,
)
from nulz.sources import SourceStatus


SPEEDS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
WARMUP_SECONDS = 3.0
CHECKPOINT_SECONDS = 1.0
MAX_ITEMS_PER_STEP = 8000
FLAG_ERROR = 0x01
FLAG_EXTENDED = 0x02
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

_CANDUMP_HASH_RE = re.compile(
    r"^\s*(?:\((?P<ts>\d+(?:\.\d+)?)\)\s+)?(?P<iface>\S+)\s+"
    r"(?P<id>[0-9A-Fa-f]{1,8})#(?P<data>[0-9A-Fa-f]*)\s*$"
)
_CANDUMP_SPACED_RE = re.compile(
    r"^\s*(?:\((?P<ts>\d+(?:\.\d+)?)\)\s+)?(?P<iface>\S+)\s+"
    r"(?P<id>[0-9A-Fa-f]{1,8})\s+\[(?P<dlc>\d+)\]"
    r"(?P<data>(?:\s+[0-9A-Fa-f]{2})*)\s*$"
)


def parse_candump_line(line: str) -> tuple[int, bytes, float | None, bool] | None:
    """Parse one SocketCAN candump log line into ``(can_id, payload, timestamp, is_extended)``."""
    if not line or line.lstrip().startswith("#"):
        return None
    match = _CANDUMP_HASH_RE.match(line)
    if match is not None:
        id_hex = match.group("id")
        data_hex = match.group("data")
        if len(data_hex) % 2 != 0:
            return None
        try:
            can_id = int(id_hex, 16)
            payload = bytes.fromhex(data_hex)
            ts_raw = match.group("ts")
            ts = float(ts_raw) if ts_raw is not None else None
        except ValueError:
            return None
        is_ext = len(id_hex) > 3 or can_id > 0x7FF
        return can_id, payload, ts, is_ext

    match = _CANDUMP_SPACED_RE.match(line)
    if match is not None:
        id_hex = match.group("id")
        try:
            can_id = int(id_hex, 16)
            payload = bytes.fromhex(match.group("data").strip())
            ts_raw = match.group("ts")
            ts = float(ts_raw) if ts_raw is not None else None
        except ValueError:
            return None
        is_ext = len(id_hex) > 3 or can_id > 0x7FF
        return can_id, payload, ts, is_ext
    return None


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

    __slots__ = (
        "_filename",
        "_emit",
        "_stop_event",
        "_started_at",
        "_last_emit",
        "_last_stage",
    )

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

    def report(
        self, stage: str, fraction: float, detail: str, *, force: bool = False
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
        clamped = (
            0.0 if fraction < 0.0 else (1.0 if fraction > 1.0 else float(fraction))
        )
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
        b_lo_idx = (
            int(self.times[lo] * inv_bin)
            if non_neg
            else math.floor(self.times[lo] * inv_bin)
        )
        b_hi_idx = (
            int(self.times[hi - 1] * inv_bin)
            if non_neg
            else math.floor(self.times[hi - 1] * inv_bin)
        )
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
    """Replay items of one file in non-decreasing source-time order."""

    kind = ""
    incomplete_tail = None

    def __init__(self, path: Path | str, times: array) -> None:
        self.path = Path(path)
        self.times = times
        self._checkpoints: list[tuple[int, DriveObserver]] = []
        self._checkpoint_indices: list[int] = []
        self._timer_ranges: tuple[tuple[float, float], ...] = DEFAULT_RANGES
        self.mlg_markers: tuple[EventRecord, ...] = ()
        self.sidecar_markers: tuple[EventRecord, ...] = ()
        self.sidecar_renames: dict[str, str] = {}
        self.auto_events: tuple[EventRecord, ...] = ()
        self.events: tuple[EventRecord, ...] = ()
        self.series: ReplaySeries | None = None
        self.channel_defs: tuple = ()
        self.logparam_to_key: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self.times)

    @property
    def duration(self) -> float:
        return self.times[-1] if len(self.times) else 0.0

    def index_after(self, time_s: float) -> int:
        """Index of the first item later than ``time_s``."""
        return bisect_right(self.times, time_s)

    def index_at(self, time_s: float) -> int:
        """Index of the first item at or after ``time_s``."""
        return bisect_left(self.times, time_s)

    def observe(self, drive: DriveObserver, index: int) -> None:
        del drive, index

    def build_checkpoints(
        self,
        timer_ranges=None,
        *,
        progress: _ProgressReporter | None = None,
        progress_range: tuple[float, float] = (0.0, 1.0),
    ) -> None:
        if timer_ranges is not None:
            merged_ranges: list[tuple[float, float]] = list(DEFAULT_RANGES)
            for pair in timer_ranges:
                normalized = (float(pair[0]), float(pair[1]))
                if normalized not in merged_ranges:
                    merged_ranges.append(normalized)
            self._timer_ranges = tuple(merged_ranges)
        drive = DriveObserver(self._timer_ranges)
        checkpoints: list[tuple[int, DriveObserver]] = []
        due = -math.inf
        times = self.times
        total = len(times)
        observe = self.observe
        p_lo, p_hi = progress_range
        p_span = p_hi - p_lo
        if progress is not None:
            progress.report("checkpoints", p_lo, "Building seek index...", force=True)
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

    def checkpoint_before(self, index: int) -> tuple[int, DriveObserver]:
        """Return the checkpoint index and DriveObserver copy at or before ``index``."""
        position = bisect_right(self._checkpoint_indices, index) - 1
        if position < 0:
            return 0, DriveObserver(self._timer_ranges)
        start, saved = self._checkpoints[position]
        return start, saved.clone()

    def drive_at(self, index: int) -> DriveObserver:
        """Return a drive observer that has seen every item before ``index``."""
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
            if (
                item.is_manual
                and abs(item.time - event.time) <= 1e-6
                and item.label == cleaned
            ):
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
        cleaned = str(label).strip() if label is not None else ""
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
                    if (
                        label is None
                        or item.label == str(label)
                        or item.original_label == str(label)
                    ):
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
    """Raw CAN frames (11-bit and 29-bit) and error records for TRC/candump replay."""

    def __init__(
        self,
        path: Path | str,
        kind: str,
        times: array,
        ids: array,
        flags: array,
        payloads: list[bytes],
    ) -> None:
        super().__init__(path, times)
        self.kind = kind
        self.ids = ids
        self.flags = flags
        self.payloads = payloads

    def item(self, index: int, received: float | None = None) -> FrameRecord:
        flag = self.flags[index]
        return FrameRecord(
            arbitration_id=self.ids[index],
            data=self.payloads[index],
            timestamp=self.times[index],
            received_monotonic=received,
            is_extended_id=bool(flag & FLAG_EXTENDED),
            is_error_frame=bool(flag & FLAG_ERROR),
        )


class RecordTimeline(Timeline):
    """Decoded snapshot records of an MLVLG v2 recording."""

    kind = "MLG"

    def __init__(
        self,
        path: Path | str,
        times: array,
        columns: dict[str, array],
        *,
        channel_defs=(),
    ) -> None:
        super().__init__(path, times)
        self.columns = columns
        self.channel_defs = tuple(channel_defs)
        self._speed_col = columns.get("vehicle_speed_kmh") or columns.get("speed_kmh")

    def item(self, index: int, received: float | None = None) -> SnapshotRecord:
        return SnapshotRecord(
            timestamp=self.times[index],
            values={name: column[index] for name, column in self.columns.items()},
            received_monotonic=received,
            decoded=True,
        )

    def observe(self, drive: DriveObserver, index: int) -> None:
        if self._speed_col is not None:
            speed = self._speed_col[index]
            if _finite(speed):
                drive.update_speed(self.times[index], float(speed))


class CsvTimeline(Timeline):
    """Seekable decoded timeline loaded from a CSV or TSV telemetry log."""

    kind = "CSV"

    def __init__(
        self,
        path: Path | str,
        times: array,
        columns: dict[str, array],
        *,
        channel_defs=(),
        logparam_to_key: dict[str, str] | None = None,
        mappings=(),
        delimiter: str = ",",
    ) -> None:
        super().__init__(path, times)
        self.columns = columns
        self.channel_defs = tuple(channel_defs)
        self.logparam_to_key = dict(logparam_to_key or {})
        self.mappings = tuple(mappings)
        self.delimiter = delimiter
        self._speed_col = columns.get("vehicle_speed_kmh") or columns.get("speed_kmh")

    def item(self, index: int, received: float | None = None) -> SnapshotRecord:
        row = {name: column[index] for name, column in self.columns.items()}
        lp_vals = None
        if self.logparam_to_key:
            lp_vals = {
                lp: self.columns[key][index]
                for lp, key in self.logparam_to_key.items()
                if key in self.columns
            }
        return SnapshotRecord(
            timestamp=self.times[index],
            values=row,
            received_monotonic=received,
            logparam_values=lp_vals,
            decoded=True,
        )

    def observe(self, drive: DriveObserver, index: int) -> None:
        if self._speed_col is not None:
            speed = self._speed_col[index]
            if _finite(speed):
                drive.update_speed(self.times[index], float(speed))


class _FrameColumns:
    def __init__(self) -> None:
        self.times = array("d")
        self.ids = array("I")
        self.flags = array("B")
        self.payloads: list[bytes] = []

    def append(self, time_s: float, can_id: int, flags: int, payload: bytes) -> None:
        if self.times and time_s < self.times[-1]:
            time_s = self.times[-1]
        self.times.append(time_s)
        self.ids.append(can_id & 0x1FFFFFFF)
        self.flags.append(flags)
        self.payloads.append(payload)

    def timeline(self, path: Path | str, kind: str) -> FrameTimeline:
        return FrameTimeline(
            path,
            kind,
            self.times,
            self.ids,
            self.flags,
            self.payloads,
        )


def _load_trc(
    path: Path | str,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> FrameTimeline:
    path = Path(path)
    columns = _FrameColumns()
    times_append = columns.times.append
    ids_append = columns.ids.append
    flags_append = columns.flags.append
    payloads_append = columns.payloads.append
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
        progress.report(
            "reading", p_lo, f"Reading TRC (0.0 / {size_mb:.1f} MB)...", force=True
        )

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
                    raise peak_trc_audit.TraceError(
                        f"{path}:{line_number}: invalid Unix start seconds"
                    )
                if unix_start_seconds is not None and value != unix_start_seconds:
                    raise peak_trc_audit.TraceError(
                        f"{path}:{line_number}: conflicting Unix start seconds"
                    )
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
                        f"{path}: excluded incomplete last row {lno} "
                        f"({len(stripped_row)} bytes): {err}",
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
            if rec.remote:
                return True
            if t_s < last_time:
                t_s = last_time
            else:
                last_time = t_s
            times_append(t_s)
            ids_append(rec.can_id & 0x1FFFFFFF)
            flags_append(FLAG_EXTENDED if rec.extended else 0)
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
            if (
                n_parts >= 5
                and (parts[2] == rx_tok or parts[2] == tx_tok)
                and parts[0][-1] == 41
            ):
                dlc = valid_dlc.get(parts[4])
                if dlc is not None and n_parts == 5 + dlc:
                    id_tok = parts[3]
                    if len(id_tok) in (4, 8):
                        try:
                            cid = int(id_tok, 16)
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
                        ids_append(cid & 0x1FFFFFFF)
                        flags_append(FLAG_EXTENDED if len(id_tok) == 8 else 0)
                        payloads_append(payload)
                        continue
            _append_fallback(line_number, raw, True)

    timeline = columns.timeline(path, "TRC")
    timeline.incomplete_tail = incomplete_tail
    return timeline


def _load_candump(
    path: Path | str,
    *,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> FrameTimeline:
    path = Path(path)
    columns = _FrameColumns()
    first = None
    last = 0.0
    file_size = path.stat().st_size
    size_mb = file_size / (1024 * 1024)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report(
            "reading", p_lo, f"Reading candump (0.0 / {size_mb:.1f} MB)...", force=True
        )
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
            parsed = parse_candump_line(line)
            if parsed is None:
                continue
            frame_id, payload, timestamp, is_ext = parsed
            if timestamp is not None:
                if first is None:
                    first = timestamp
                last = max(last, timestamp - first)
            columns.append(last, frame_id, FLAG_EXTENDED if is_ext else 0, payload)
    return columns.timeline(path, "candump")


def _load_mlg(
    path: Path | str,
    *,
    catalog=None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> RecordTimeline:
    path = Path(path)
    eff_catalog = (
        catalog if catalog is not None else dashboard_channels.ChannelCatalog.default()
    )
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("reading", p_lo, f"Reading {path.name}...", force=True)
    data = path.read_bytes()
    total_bytes = len(data)
    size_mb = total_bytes / (1024 * 1024)
    data_begin, record_length, fields = mlvlg.parse_header_and_fields(path, data)

    elapsed_position: int | None = None
    date_position: int | None = None
    column_keys: list[str | None] = []
    extra_channel_defs = []
    used_keys: set[str] = set()

    for idx, fld in enumerate(fields):
        raw_name = (fld.name or "").strip()
        low = raw_name.lower()
        if low in ("elapsed", "time", "time_s", "timestamp") and elapsed_position is None:
            elapsed_position = idx
            column_keys.append(None)
            continue
        if low == "date" and date_position is None:
            date_position = idx
            column_keys.append(None)
            continue
        if not raw_name:
            column_keys.append(None)
            continue

        resolved = eff_catalog.resolve_key(raw_name, prefer_exact=True)
        if resolved is not None and resolved not in used_keys:
            key = resolved
        else:
            slug = csv_log._slugify(raw_name)
            cat_low = (fld.category or "").strip().lower()
            if slug in eff_catalog and slug not in used_keys:
                key = slug
            else:
                prefix = "ext:" if "external" in cat_low else ""
                base_cand = f"{prefix}{slug}" if prefix else slug
                key = base_cand
                suffix = 2
                while key in used_keys:
                    key = f"{base_cand}_{suffix}"
                    suffix += 1
                if key not in eff_catalog:
                    extra_channel_defs.append(
                        csv_log.ProtocolParameter(
                            key=key,
                            param_id=slug,
                            label=raw_name,
                            group=fld.category or "MLG Channels",
                            unit=fld.units or "",
                            digits=max(0, int(fld.digits)),
                            numeric=True,
                            description=f"MLG recorded channel {raw_name!r}",
                        )
                    )
        used_keys.add(key)
        column_keys.append(key)

    columns: dict[str, array] = {}
    kept_appends = []
    for position, key in enumerate(column_keys):
        if key is None:
            continue
        column = columns.setdefault(key, array("f"))
        fld = fields[position]
        scale = float(getattr(fld, "scale", 1.0))
        transform = float(getattr(fld, "transform", 0.0))
        needs_scale = (
            (math.isfinite(scale) and scale != 1.0)
            or (math.isfinite(transform) and transform != 0.0)
        )
        kept_appends.append((position, column.append, needs_scale, scale, transform))

    record = struct.Struct(
        ">" + "".join(mlvlg.FIELD_STRUCTS[fld.field_type][1:] for fld in fields)
    )
    unpack_from = record.unpack_from
    u16_unpack_from = struct.Struct(">H").unpack_from
    mv = memoryview(data)
    times = array("d")
    times_append = times.append
    mlg_markers: list[EventRecord] = []
    offset = data_begin
    last_data_elapsed: float | None = None
    last_data_ticks: int | None = None
    cumulative_tick_s: float = 0.0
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
                marker_time = (
                    last_data_elapsed
                    + delta_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND
                )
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

        if elapsed_position is not None:
            t_val = float(values[elapsed_position])
            if not math.isfinite(t_val) or t_val < 0.0:
                t_val = last_data_elapsed if last_data_elapsed is not None else 0.0
        else:
            if last_data_ticks is not None:
                delta_ticks = (data_ticks - last_data_ticks) & 0xFFFF
                cumulative_tick_s += delta_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND
            t_val = cumulative_tick_s

        if last_data_elapsed is not None and t_val < last_data_elapsed:
            t_val = last_data_elapsed

        if pending_early_markers:
            for marker_ticks, message in pending_early_markers:
                marker_time = min(
                    t_val, marker_ticks / mlvlg.TIMESTAMP_TICKS_PER_SECOND
                )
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
        if times and t_val < times[-1]:
            t_val = times[-1]
        times_append(t_val)
        for position, append_fn, needs_scale, scale, transform in kept_appends:
            raw_v = values[position]
            if needs_scale and _finite(raw_v):
                append_fn((float(raw_v) + transform) * scale)
            else:
                append_fn(float(raw_v) if _finite(raw_v) else math.nan)

    if data_records == 0:
        raise mlvlg.MlvlgError(f"{path}: MLVLG contains no data records")
    timeline = RecordTimeline(path, times, columns, channel_defs=extra_channel_defs)
    timeline.mlg_markers = tuple(mlg_markers)
    return timeline


def _load_csv(
    path: Path | str,
    *,
    catalog=None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> CsvTimeline:
    eff_catalog = (
        catalog if catalog is not None else dashboard_channels.ChannelCatalog.default()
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
        channel_defs=parsed.channel_defs,
        logparam_to_key=parsed.logparam_to_key,
        mappings=parsed.mappings,
        delimiter=parsed.delimiter,
    )


def build_analysis(
    timeline: Timeline,
    *,
    can_decoders=None,
    rule_registry=None,
    progress: _ProgressReporter | None = None,
    progress_range: tuple[float, float] = (0.0, 1.0),
) -> tuple[tuple[EventRecord, ...], ReplaySeries]:
    """Single linear pass producing deterministic plugin auto-events and ``ReplaySeries``."""
    replay_model = TelemetryModel(
        can_decoders=can_decoders,
        acceleration_ranges=timeline._timer_ranges,
    )
    detector = EventDetector(rule_registry=rule_registry)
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

    times = timeline.times
    total = len(times)
    p_lo, p_hi = progress_range
    p_span = p_hi - p_lo
    if progress is not None:
        progress.report("analyzing", p_lo, f"Analyzing 0 / {total:,}...", force=True)

    det_obs = detector.observe
    if isinstance(timeline, (RecordTimeline, CsvTimeline)):
        for index in range(total):
            if progress is not None and (index & 0x07FF) == 0:
                frac = p_lo + (p_span * index / total if total else 0.0)
                progress.report(
                    "analyzing",
                    frac,
                    f"Analyzing {index:,} / {total:,} records...",
                )
            t = times[index]
            snap = timeline.item(index, t)
            if replay_model.ingest_snapshot(snap, now=t):
                ev = det_obs(t, replay_model)
                if ev:
                    auto_events.extend(ev)
                _record_row(t)
    elif isinstance(timeline, FrameTimeline):
        for index in range(total):
            if progress is not None and (index & 0x1FFF) == 0:
                frac = p_lo + (p_span * index / total if total else 0.0)
                progress.report(
                    "analyzing",
                    frac,
                    f"Analyzing {index:,} / {total:,} frames...",
                )
            t = times[index]
            frame = timeline.item(index, t)
            if replay_model.ingest_frame(frame, now=t):
                ev = det_obs(t, replay_model)
                if ev:
                    auto_events.extend(ev)
                _record_row(t)

    gaps = detect_gaps(series_times)
    return tuple(auto_events), ReplaySeries(series_times, columns, gaps)


def load_timeline(
    path: Path | str,
    *,
    catalog=None,
    can_decoders=None,
    rule_registry=None,
    progress: _ProgressReporter | None = None,
) -> Timeline:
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
            timeline: Timeline = _load_trc(
                path, progress=progress, progress_range=read_range
            )
        elif suffix == ".mlg":
            timeline = _load_mlg(
                path, catalog=catalog, progress=progress, progress_range=read_range
            )
        elif suffix in (".csv", ".tsv"):
            timeline = _load_csv(
                path, catalog=catalog, progress=progress, progress_range=read_range
            )
        else:
            timeline = _load_candump(
                path, progress=progress, progress_range=read_range
            )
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
    timeline.auto_events, timeline.series = build_analysis(
        timeline,
        can_decoders=can_decoders,
        rule_registry=rule_registry,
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
    path: Path | str,
    emit,
    stop_event=None,
    *,
    catalog=None,
    can_decoders=None,
    rule_registry=None,
    emit_progress: bool = False,
) -> None:
    """Load one replay file on a worker thread and emit its outcome."""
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
        timeline = load_timeline(
            path,
            catalog=catalog,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
            progress=reporter,
        )
    except _ReplayCancelled:
        emit(SourceStatus("stopped", f"cancelled loading {replay_path.name}"))
        return
    except ReplayError as error:
        emit(SourceStatus("error", f"replay failed: {error}"))
        return
    except Exception as error:
        emit(
            SourceStatus("error", f"replay failed: {type(error).__name__}: {error}")
        )
        return
    emit(ReplayLoaded(timeline))


class ReplayPlayer:
    """Position, speed, and loop region of one loaded timeline."""

    def __init__(self, timeline: Timeline, speed: float = 1.0, loop: bool = False) -> None:
        self.timeline = timeline
        self.speed = speed
        self.loop = loop
        self.loop_in: float | None = None
        self.loop_out: float | None = None
        self.position: float = 0.0
        self.index: int = 0
        self.playing: bool = False
        self._anchor_host: float | None = None
        self._anchor_position: float = 0.0

    @property
    def duration(self) -> float:
        return self.timeline.duration

    def region(self) -> tuple[float, float]:
        start = 0.0 if self.loop_in is None else self.loop_in
        stop = self.duration if self.loop_out is None else self.loop_out
        return start, stop

    def _stop(self) -> float:
        stop = self.region()[1]
        if not self.loop or self.position >= stop:
            return self.duration
        return stop

    def at_stop(self) -> bool:
        return self.position >= self._stop()

    def past_region(self) -> bool:
        return self.position >= self.region()[1]

    def _anchor(self, host_now: float) -> None:
        self._anchor_host = host_now
        self._anchor_position = self.position

    def host_time(self, time_s: float, host_now: float) -> float:
        if self._anchor_host is None:
            return host_now
        return min(
            host_now,
            self._anchor_host + (time_s - self._anchor_position) / self.speed,
        )

    def seek_bounds(self, target: float) -> tuple[float, int, int]:
        clamped = min(max(target, 0.0), self.duration)
        last = self.timeline.index_after(clamped)
        first = self.timeline.index_at(clamped - WARMUP_SECONDS)
        return clamped, first, last

    def apply_seek(self, target: float, host_now: float) -> None:
        clamped = min(max(target, 0.0), self.duration)
        self.position = clamped
        self.index = self.timeline.index_after(clamped)
        self._anchor(host_now)

    def seek(self, target: float, host_now: float) -> tuple[int, int]:
        clamped, first, last = self.seek_bounds(target)
        self.position = clamped
        self.index = last
        self._anchor(host_now)
        return first, last

    def play(self, host_now: float) -> None:
        self.playing = True
        self._anchor(host_now)

    def pause(self) -> None:
        self.playing = False

    def set_speed(self, speed: float, host_now: float) -> None:
        self.speed = speed
        self._anchor(host_now)

    def set_loop_in(self) -> None:
        self.loop_in = self.position
        if self.loop_out is not None and self.loop_out <= self.loop_in:
            self.loop_out = None

    def set_loop_out(self) -> None:
        self.loop_out = self.position
        if self.loop_in is not None and self.loop_in >= self.loop_out:
            self.loop_in = None

    def plan_advance(self, host_now: float) -> AdvancePlan:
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
        target = self._anchor_position + (host_now - self._anchor_host) * self.speed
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

    def commit_advance(
        self, plan: AdvancePlan, consumed_end: int, host_now: float
    ) -> bool:
        consumed = max(plan.first, min(consumed_end, plan.due_end))
        if consumed < plan.due_end:
            self.index = consumed
            if consumed > plan.first:
                last_time = self.timeline.times[consumed - 1]
                self.position = max(self.position, last_time)
                self._anchor_host = host_now
                self._anchor_position = last_time
            return False
        self.index = plan.due_end
        self.position = max(self.position, plan.target_s)
        return plan.at_stop

    def advance(self, host_now: float) -> tuple[int, int, bool]:
        plan = self.plan_advance(host_now)
        if not self.playing or self._anchor_host is None:
            return plan.first, plan.first, False
        consumed_end = min(plan.due_end, plan.first + MAX_ITEMS_PER_STEP)
        ended = self.commit_advance(plan, consumed_end, host_now)
        return plan.first, consumed_end, ended


def next_speed(speed: float) -> float:
    """The replay speed after ``speed`` in ``SPEEDS``, wrapping to the slowest."""
    for candidate in SPEEDS:
        if candidate > speed + 1e-9:
            return candidate
    return SPEEDS[0]
