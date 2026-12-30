"""Replay timeline containers, checkpoint indexing, and sidecar marker mutations."""

from __future__ import annotations

import contextlib
import math
from array import array
from bisect import bisect_left, bisect_right
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import units as dashboard_units
from nulz.acceleration import DEFAULT_RANGES
from nulz.channels import UNIVERSAL_SEMANTIC_PRIORITY, ChannelCatalog, ChannelSpec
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
    from collections.abc import Iterable, Mapping, Sequence

    from nulz._csv_log_parser import CsvColumnMapping
    from nulz._replay_series import ReplaySeries, _ProgressReporter
    from nulz.model import TelemetryModel

CHECKPOINT_SECONDS = 1.0
FLAG_ERROR = 0x01
FLAG_EXTENDED = 0x02
FLAG_TX = 0x04
FLAG_REMOTE = 0x08
FLAG_RTR_DLC_SHIFT = 4


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


_CSV_TARGET_SEMANTICS: dict[str, tuple[str, ...]] = {
    "engine_rpm": ("engine_speed",),
    "vehicle_speed_kmh": ("vehicle_speed",),
    "throttle_pct": ("throttle_pos",),
    "coolant_temp_c": ("coolant_temp",),
    "intake_air_temp_c": ("intake_air_temp",),
    "engine_load_pct": ("engine_load",),
    "ignition_timing_deg": ("ignition_timing",),
    "afr": ("afr_b1",),
    "stft_pct": ("stft_b1",),
    "ltft_pct": ("ltft_b1",),
    "stft_b2": ("stft_b2",),
    "ltft_b2": ("ltft_b2",),
    "battery_v": ("battery_voltage",),
    "manifold_kpa": ("manifold_pressure",),
    "maf": ("maf",),
    "accel_pedal_pct": ("accel_pedal_pos",),
    "boost_kpa": ("boost_pressure",),
    "gear": ("gear",),
}


def resolve_speed_candidates(
    channel_specs: Iterable[ChannelSpec],
) -> tuple[tuple[str, float], ...]:
    """Resolve priority-ordered ``(key, kmh_factor)`` speed candidates from ``channel_specs``."""
    specs = tuple(channel_specs)
    if not specs:
        return ()
    semantic_matches: list[tuple[int, int, ChannelSpec]] = []
    for idx, spec in enumerate(specs):
        if any(str(tag).strip().lower() == "vehicle_speed" for tag in spec.semantics):
            semantic_matches.append((int(spec.semantic_priority), idx, spec))
    ordered: list[ChannelSpec] = []
    if semantic_matches:
        semantic_matches.sort(key=lambda item: (item[0], item[1]))
        ordered.extend(spec for _prio, _idx, spec in semantic_matches)
    by_key = {spec.key: spec for spec in specs}
    for fallback_key in ("vehicle_speed_kmh", "speed_kmh"):
        fb = by_key.get(fallback_key)
        if fb is not None:
            ordered.append(fb)
    candidates: list[tuple[str, float]] = []
    seen: set[str] = set()
    for spec in ordered:
        if spec.key in seen:
            continue
        seen.add(spec.key)
        base_u = dashboard_units.normalize_unit_key(spec.base_unit or spec.unit)
        candidates.append((spec.key, 1.609344 if base_u == "mph" else 1.0))
    return tuple(candidates)


def resolve_speed_spec(channel_specs: Iterable[ChannelSpec]) -> tuple[str | None, float]:
    """Resolve the primary vehicle-speed channel key and km/h conversion factor."""
    candidates = resolve_speed_candidates(channel_specs)
    return candidates[0] if candidates else (None, 1.0)


def _resolve_timeline_speed(
    columns: Mapping[str, array[float]],
    channel_specs: tuple[ChannelSpec, ...],
) -> tuple[array[float] | None, float]:
    for speed_key, speed_factor in resolve_speed_candidates(channel_specs):
        if speed_key in columns:
            return columns[speed_key], speed_factor
    if "vehicle_speed_kmh" in columns:
        return columns["vehicle_speed_kmh"], 1.0
    if "speed_kmh" in columns:
        return columns["speed_kmh"], 1.0
    return None, 1.0


def build_mlg_channel_spec(
    key: str,
    raw_name: str,
    fld: object,
    eff_catalog: ChannelCatalog,
) -> ChannelSpec:
    """Build a self-contained ``ChannelSpec`` for one recorded MLG column."""
    matched = eff_catalog.get(key)
    fld_unit = str(getattr(fld, "units", "") or "")
    fld_digits = max(0, int(getattr(fld, "digits", 2)))
    if matched is not None:
        pref_alias = eff_catalog.preferred_alias_for(matched.key)
        if fld_unit:
            norm_fld = dashboard_units.normalize_unit_key(fld_unit)
            norm_matched = dashboard_units.normalize_unit_key(matched.base_unit or matched.unit)
            if norm_fld and norm_matched and norm_fld != norm_matched:
                return replace(
                    matched,
                    alias=pref_alias,
                    unit=fld_unit,
                    base_unit=fld_unit,
                    unit_choices=dashboard_units.unit_choices_for(fld_unit),
                )
        unit = matched.unit or fld_unit
        base_unit = matched.base_unit or unit
        choices = (
            dashboard_units.unit_choices_for(base_unit)
            if base_unit != matched.base_unit
            else matched.unit_choices
        )
        if unit != matched.unit or base_unit != matched.base_unit or pref_alias != matched.alias:
            return replace(
                matched,
                alias=pref_alias,
                unit=unit,
                base_unit=base_unit,
                unit_choices=choices,
            )
        return matched
    category = str(getattr(fld, "category", "") or "").strip() or "MLG Channels"
    label = raw_name or key
    return ChannelSpec(
        key=key,
        label=label,
        group=category,
        unit=fld_unit,
        base_unit=fld_unit,
        digits=fld_digits,
        numeric=True,
        description=f"MLG recorded channel {label!r}",
        source="replay",
        raw_name=raw_name,
    )


def build_csv_channel_specs(
    mappings: Sequence[CsvColumnMapping],
    *,
    catalog: ChannelCatalog | None = None,
) -> tuple[ChannelSpec, ...]:
    """Build a self-contained ``ChannelSpec`` tuple covering every mapped CSV column."""
    specs: list[ChannelSpec] = []
    for mapping in mappings:
        matched = (
            catalog.get(mapping.channel_key)
            if (not mapping.is_synthetic_csv_channel and catalog is not None)
            else None
        )
        if matched is not None:
            pref_alias = (
                catalog.preferred_alias_for(matched.key) if catalog is not None else matched.alias
            )
            new_lp = (
                mapping.logparam
                if (
                    mapping.logparam is not None
                    and mapping.logparam
                    and (matched.logparam is None or not matched.logparam)
                )
                else matched.logparam
            )
            if pref_alias != matched.alias or new_lp != matched.logparam:
                matched = replace(matched, alias=pref_alias, logparam=new_lp)
            specs.append(matched)
            continue
        sem = _CSV_TARGET_SEMANTICS.get(mapping.channel_key, ())
        specs.append(
            ChannelSpec(
                key=mapping.channel_key,
                label=mapping.base_name,
                group="CSV Import",
                unit=mapping.target_unit,
                base_unit=mapping.target_unit,
                digits=mapping.digits,
                numeric=True,
                description=f"Imported CSV column {mapping.raw_header!r}",
                source="replay",
                raw_name=mapping.raw_header,
                semantics=sem,
                semantic_priority=UNIVERSAL_SEMANTIC_PRIORITY if sem else 100,
                logparam=mapping.logparam,
            )
        )
    return tuple(specs)


def _slug_candidate(text: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in text.strip().lower()).strip("_")


def _mlg_field_probes(
    fields: Sequence[object],
    channel_map: Mapping[str, str] | None,
) -> list[str]:
    probes: list[str] = []
    seen_elapsed = False
    seen_date = False
    for fld in fields:
        raw_name = str(getattr(fld, "name", "") or "").strip()
        low = raw_name.lower()
        if low in ("elapsed", "time", "time_s", "timestamp") and not seen_elapsed:
            seen_elapsed = True
            continue
        if low == "date" and not seen_date:
            seen_date = True
            continue
        if raw_name:
            mapped = channel_map.get(raw_name, "").strip() if channel_map is not None else ""
            probes.append(mapped or raw_name)
    return probes


def _score_mlg_candidate(cand: ChannelCatalog, probes: Sequence[str]) -> tuple[int, int]:
    exact = 0
    total = 0
    for probe in probes:
        if probe in cand:
            exact += 1
            total += 1
        elif (
            cand.resolve_key(probe, prefer_exact=True) is not None or _slug_candidate(probe) in cand
        ):
            total += 1
    return exact, total


def select_mlg_candidate_catalog(
    fields: Sequence[object],
    candidates: Sequence[ChannelCatalog],
    *,
    channel_map: Mapping[str, str] | None = None,
) -> ChannelCatalog:
    """Deterministically choose the best-matching candidate catalog for an MLG header."""
    if not candidates:
        return ChannelCatalog.default()
    probes = _mlg_field_probes(fields, channel_map)
    best = candidates[0]
    best_score = (-1, -1)
    for cand in candidates:
        score = _score_mlg_candidate(cand, probes)
        if score > best_score:
            best_score = score
            best = cand
    return best


def _spec_from_decoder_channel(item: object) -> ChannelSpec | None:
    if isinstance(item, ChannelSpec):
        return item
    key = str(getattr(item, "key", "") or "").strip()
    if not key:
        return None
    raw_sem = getattr(item, "semantics", ()) or ()
    base_u = str(getattr(item, "unit", "") or "")
    return ChannelSpec(
        key=key,
        label=str(getattr(item, "label", key) or key),
        group=str(getattr(item, "group", "Telemetry") or "Telemetry"),
        unit=base_u,
        base_unit=base_u,
        semantics=tuple(str(s).strip() for s in raw_sem if str(s).strip()),
        semantic_priority=int(getattr(item, "semantic_priority", 100)),
    )


def _specs_from_can_decoders(can_decoders: object) -> tuple[ChannelSpec, ...]:
    if can_decoders is None:
        return ()
    providers_fn = getattr(can_decoders, "providers", None)
    providers = tuple(providers_fn()) if callable(providers_fn) else (can_decoders,)
    specs: list[ChannelSpec] = []
    for dec in providers:
        tdef = getattr(dec, "telemetry_def", None)
        if tdef is not None and hasattr(tdef, "all_channel_defs"):
            from nulz.telemetry import telemetry_def_channel_specs  # noqa: PLC0415

            with contextlib.suppress(Exception):
                specs.extend(telemetry_def_channel_specs(tdef, source="telemetry"))
                continue
        for attr in ("channel_defs", "supported_parameters"):
            hook = getattr(dec, attr, None)
            if callable(hook):
                with contextlib.suppress(Exception):
                    specs.extend(
                        spec
                        for item in hook() or ()
                        if (spec := _spec_from_decoder_channel(item)) is not None
                    )
                break
    return tuple(specs)


def configure_replay_model_speed(
    replay_model: TelemetryModel,
    timeline: Timeline,
    can_decoders: object = None,
) -> None:
    """Configure semantic vehicle speed candidates on ``replay_model`` for analysis."""
    specs = (
        _specs_from_can_decoders(can_decoders)
        if isinstance(timeline, FrameTimeline)
        else timeline.channel_specs
    )
    candidates = resolve_speed_candidates(specs)
    if candidates:
        replay_model.set_speed_candidates(candidates)


def build_csv_export_catalog(
    source_tl: object,
    fallback_catalog: ChannelCatalog | None = None,
) -> ChannelCatalog:
    """Build a self-contained catalog for CSV excerpt export from ``source_tl``."""
    from nulz.channels import ChannelCatalog as _Catalog  # noqa: PLC0415

    tl_specs = tuple(getattr(source_tl, "channel_specs", ()) or ())
    if tl_specs:
        base_catalog = _Catalog(tl_specs)
        if fallback_catalog is not None:
            base_catalog = base_catalog.with_channels(
                spec for spec in fallback_catalog if not spec.is_virtual
            )
    else:
        base_catalog = fallback_catalog if fallback_catalog is not None else _Catalog.default()
    extra_defs = getattr(source_tl, "channel_defs", ())
    if extra_defs:
        base_catalog = base_catalog.with_protocol_channels(extra_defs)
    lp_aliases = getattr(source_tl, "logparam_to_key", None)
    if lp_aliases:
        base_catalog = base_catalog.with_logparam_aliases(lp_aliases)
    return base_catalog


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
        self.channel_specs: tuple[ChannelSpec, ...] = ()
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
        self.matched_decoder_ids: tuple[str, ...] | None = None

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
        channel_specs: Iterable[ChannelSpec] = (),
    ) -> None:
        super().__init__(path, times)
        self.columns = columns
        self.channel_defs = tuple(channel_defs)
        self.channel_specs = tuple(channel_specs)
        self._speed_col, self._speed_to_kmh = _resolve_timeline_speed(columns, self.channel_specs)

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
                drive.update_speed(self.times[index], float(speed) * self._speed_to_kmh)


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
        channel_specs: Iterable[ChannelSpec] = (),
        logparam_to_key: dict[str, str] | None = None,
        mappings: Iterable[object] = (),
        delimiter: str = ",",
    ) -> None:
        super().__init__(path, times)
        self.columns = columns
        self.channel_defs = tuple(channel_defs)
        self.channel_specs = tuple(channel_specs)
        self.logparam_to_key = dict(logparam_to_key or {})
        self.mappings = tuple(mappings)
        self.delimiter = delimiter
        self._speed_col, self._speed_to_kmh = _resolve_timeline_speed(columns, self.channel_specs)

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
                drive.update_speed(self.times[index], float(speed) * self._speed_to_kmh)
