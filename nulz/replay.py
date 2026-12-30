"""Seekable replay of PEAK TRC 1.1, SocketCAN candump, CSV, and MLVLG v2 recordings.

A replay loads the file into a time-ordered timeline before playback. The
player maps host wall/monotonic time onto source time so playback can pause,
seek, change speed, and loop a region. On seek, a checkpoint copy of the
acceleration/drive observer restores history up to the warm-up boundary and
replays the preceding window so derived state is current when playback resumes.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import csv_log
from nulz._replay_loaders import (
    MLG_HEADER,
    _FrameColumns,
    _load_candump,
    _load_csv,
    _load_mlg,
    _load_trc,
    build_analysis,
    load_candump,
    load_csv,
    load_mlg,
    load_trc,
    parse_candump_line,
)
from nulz._replay_series import (
    AdvancePlan,
    ReplayError,
    ReplayLoaded,
    ReplayProgress,
    ReplaySeries,
    _ProgressReporter,
    _ReplayCancelled,
    _ReplayCancelledError,
)
from nulz._replay_timelines import (
    CHECKPOINT_SECONDS,
    FLAG_ERROR,
    FLAG_EXTENDED,
    FLAG_REMOTE,
    FLAG_TX,
    CsvTimeline,
    FrameTimeline,
    RecordTimeline,
    Timeline,
)
from nulz.events import load_sidecar
from nulz.formats import mlvlg
from nulz.formats import trc as peak_trc_audit
from nulz.sources import SourceStatus

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable

    from nulz import channels as dashboard_channels
    from nulz.plugins.api import EventRuleRegistry

SPEEDS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
WARMUP_SECONDS = 3.0
MAX_ITEMS_PER_STEP = 8000

__all__ = [
    "CHECKPOINT_SECONDS",
    "FLAG_ERROR",
    "FLAG_EXTENDED",
    "FLAG_REMOTE",
    "FLAG_TX",
    "MAX_ITEMS_PER_STEP",
    "MLG_HEADER",
    "SPEEDS",
    "WARMUP_SECONDS",
    "AdvancePlan",
    "CsvTimeline",
    "FrameTimeline",
    "RecordTimeline",
    "ReplayError",
    "ReplayLoaded",
    "ReplayPlayer",
    "ReplayProgress",
    "ReplaySeries",
    "Timeline",
    "_FrameColumns",
    "_ProgressReporter",
    "_ReplayCancelled",
    "_ReplayCancelledError",
    "_load_candump",
    "_load_csv",
    "_load_mlg",
    "_load_trc",
    "build_analysis",
    "load_candump",
    "load_csv",
    "load_mlg",
    "load_replay",
    "load_timeline",
    "load_trc",
    "next_speed",
    "parse_candump_line",
]


def load_timeline(  # noqa: PLR0913
    path: Path | str,
    *,
    catalog: dashboard_channels.ChannelCatalog | None = None,
    candidate_catalogs: tuple[dashboard_channels.ChannelCatalog, ...] | None = None,
    can_decoders: object = None,
    rule_registry: EventRuleRegistry | None = None,
    progress: _ProgressReporter | None = None,
) -> Timeline:
    """Load one replay file; the suffix selects TRC, MLG, CSV, or candump."""
    replay_path = Path(path)
    suffix = replay_path.suffix.lower()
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
            timeline: Timeline = load_trc(replay_path, progress=progress, progress_range=read_range)
        elif suffix == ".mlg":
            timeline = load_mlg(
                replay_path,
                catalog=catalog,
                candidate_catalogs=candidate_catalogs,
                progress=progress,
                progress_range=read_range,
            )
        elif suffix in (".csv", ".tsv"):
            timeline = load_csv(
                replay_path,
                catalog=catalog,
                candidate_catalogs=candidate_catalogs,
                progress=progress,
                progress_range=read_range,
            )
        else:
            timeline = load_candump(replay_path, progress=progress, progress_range=read_range)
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
        raise ReplayError(f"{replay_path.name} holds nothing to replay")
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
    sidecar_markers, sidecar_renames = load_sidecar(replay_path)
    timeline.sidecar_markers = sidecar_markers
    timeline.sidecar_renames = sidecar_renames
    timeline.rebuild_events()
    return timeline


def load_replay(  # noqa: PLR0913
    path: Path | str,
    emit: Callable[[object], object],
    stop_event: threading.Event | None = None,
    *,
    catalog: dashboard_channels.ChannelCatalog | None = None,
    candidate_catalogs: tuple[dashboard_channels.ChannelCatalog, ...] | None = None,
    can_decoders: object = None,
    rule_registry: EventRuleRegistry | None = None,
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
            candidate_catalogs=candidate_catalogs,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
            progress=reporter,
        )
    except _ReplayCancelledError:
        emit(SourceStatus("stopped", f"cancelled loading {replay_path.name}"))
        return
    except ReplayError as error:
        emit(SourceStatus("error", f"replay failed: {error}"))
        return
    except Exception as error:  # noqa: BLE001
        emit(SourceStatus("error", f"replay failed: {type(error).__name__}: {error}"))
        return
    emit(ReplayLoaded(timeline))


class ReplayPlayer:
    """Position, speed, and loop region of one loaded timeline."""

    def __init__(
        self,
        timeline: Timeline,
        speed: float = 1.0,
        loop: bool = False,  # noqa: FBT001, FBT002
    ) -> None:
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
        self,
        plan: AdvancePlan,
        consumed_end: int,
        host_now: float,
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
