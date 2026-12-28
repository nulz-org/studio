"""Replay timeline containers, checkpoint indexing, and sidecar marker mutations."""

from __future__ import annotations

import math
from array import array
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import TYPE_CHECKING

from nulz.acceleration import DEFAULT_RANGES
from nulz.events import (
    EventRecord,
    merge_events,
    save_sidecar,
    sidecar_path,
)
from nulz.model import (
    DriveObserver,
    FrameRecord,
    SnapshotRecord,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from nulz._replay_series import ReplaySeries, _ProgressReporter

CHECKPOINT_SECONDS = 1.0
FLAG_ERROR = 0x01
FLAG_EXTENDED = 0x02
FLAG_TX = 0x04
FLAG_REMOTE = 0x08
FLAG_RTR_DLC_SHIFT = 4


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Timeline:
    """Replay items of one file in non-decreasing source-time order."""

    kind = ""
    incomplete_tail: object = None

    def __init__(self, path: Path | str, times: array[float]) -> None:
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
        self.events_revision: int = 0
        self.series: ReplaySeries | None = None
        self.channel_defs: tuple[object, ...] = ()
        self.logparam_to_key: dict[str, str] = {}

    def __len__(self) -> int:
        return len(self.times)

    @property
    def timer_ranges(self) -> tuple[tuple[float, float], ...]:
        return self._timer_ranges

    @property
    def duration(self) -> float:
        return float(self.times[-1]) if len(self.times) else 0.0

    def index_after(self, time_s: float) -> int:
        """Index of the first item later than ``time_s``."""
        return bisect_right(self.times, time_s)

    def index_at(self, time_s: float) -> int:
        """Index of the first item at or after ``time_s``."""
        return bisect_left(self.times, time_s)

    def observe(self, drive: DriveObserver, index: int) -> None:
        del drive, index

    def item(self, index: int, received: float | None = None) -> FrameRecord | SnapshotRecord:
        raise NotImplementedError(f"{type(self).__name__} must implement item()")

    def build_checkpoints(
        self,
        timer_ranges: Iterable[tuple[float, float]] | None = None,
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

    def ensure_timer_ranges(self, ranges: Iterable[tuple[float, float]]) -> bool:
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
        self.events_revision += 1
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

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        path: Path | str,
        kind: str,
        times: array[float],
        ids: array[int],
        flags: array[int],
        payloads: list[bytes],
    ) -> None:
        super().__init__(path, times)
        self.kind = kind
        self.ids = ids
        self.flags = flags
        self.payloads = payloads

    def item(self, index: int, received: float | None = None) -> FrameRecord:
        flag = self.flags[index]
        is_rtr = bool(flag & FLAG_REMOTE)
        return FrameRecord(
            arbitration_id=self.ids[index],
            data=self.payloads[index],
            timestamp=self.times[index],
            received_monotonic=received,
            is_extended_id=bool(flag & FLAG_EXTENDED),
            is_remote_frame=is_rtr,
            is_error_frame=bool(flag & FLAG_ERROR),
            dlc=(flag >> FLAG_RTR_DLC_SHIFT) if is_rtr else None,
            is_tx=bool(flag & FLAG_TX),
        )


class _FrameColumns:
    def __init__(self) -> None:
        self.times: array[float] = array("d")
        self.ids: array[int] = array("I")
        self.flags: array[int] = array("B")
        self.payloads: list[bytes] = []

    def append(self, time_s: float, can_id: int, flags: int, payload: bytes) -> None:
        if self.times and time_s < self.times[-1]:
            time_s = self.times[-1]
        self.times.append(time_s)
        self.ids.append(can_id & 0x1FFFFFFF)
        self.flags.append(flags)
        self.payloads.append(payload)

    def timeline(self, path: Path | str, kind: str) -> FrameTimeline:
        return FrameTimeline(path, kind, self.times, self.ids, self.flags, self.payloads)


class RecordTimeline(Timeline):
    """Decoded snapshot records of an MLVLG v2 recording."""

    kind = "MLG"

    def __init__(
        self,
        path: Path | str,
        times: array[float],
        columns: dict[str, array[float]],
        *,
        channel_defs: Iterable[object] = (),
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
            if _is_finite_number(speed):
                drive.update_speed(self.times[index], float(speed))


class CsvTimeline(Timeline):
    """Seekable decoded timeline loaded from a CSV or TSV telemetry log."""

    kind = "CSV"

    def __init__(  # noqa: PLR0913
        self,
        path: Path | str,
        times: array[float],
        columns: dict[str, array[float]],
        *,
        channel_defs: Iterable[object] = (),
        logparam_to_key: dict[str, str] | None = None,
        mappings: Iterable[object] = (),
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
            if _is_finite_number(speed):
                drive.update_speed(self.times[index], float(speed))
