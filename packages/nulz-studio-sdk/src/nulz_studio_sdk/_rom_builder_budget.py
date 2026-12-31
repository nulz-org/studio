"""Internal memory window and resource budget models for ``nulz_studio_sdk.rom_builder``."""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from nulz_studio_sdk._rom_builder_errors import (
    VALID_MEMORY_SPACE_KINDS,
    MemorySpaceKind,
    _require_non_empty_str,
    _validate_bool,
    _validate_non_negative_int,
    _validate_str,
)

_EMPTY_INT_MAP: Mapping[str, int] = MappingProxyType({})


@dataclass(frozen=True)
class ExcludedAddressRange:
    """Half-open address range ``[start, end)`` excluded inside a memory window."""

    start: int
    end: int
    reason: str = ""

    def __post_init__(self) -> None:
        start = _validate_non_negative_int(self.start, "ExcludedAddressRange.start")
        end = _validate_non_negative_int(self.end, "ExcludedAddressRange.end")
        if end <= start:
            raise ValueError(f"ExcludedAddressRange.end ({end:#x}) must be > start ({start:#x})")
        object.__setattr__(
            self, "reason", _validate_str(self.reason, "ExcludedAddressRange.reason")
        )

    @property
    def size(self) -> int:
        return self.end - self.start

    def overlaps(self, range_start: int, range_end: int) -> bool:
        start = _validate_non_negative_int(range_start, "range_start")
        end = _validate_non_negative_int(range_end, "range_end")
        if end <= start:
            return False
        return self.start < end and start < self.end


def _merged_range_bytes(ranges: Sequence[ExcludedAddressRange]) -> int:
    if not ranges:
        return 0
    ordered = sorted((r.start, r.end) for r in ranges)
    total = 0
    cur_start, cur_end = ordered[0]
    for nxt_start, nxt_end in ordered[1:]:
        if nxt_start <= cur_end:
            cur_end = max(cur_end, nxt_end)
        else:
            total += cur_end - cur_start
            cur_start, cur_end = nxt_start, nxt_end
    return total + (cur_end - cur_start)


@dataclass(frozen=True)
class MemoryWindowSpec:
    """One allocatable Flash or RAM window ``[start, end)`` with optional excluded ranges."""

    window_id: str
    start: int
    end: int
    label: str = ""
    space: MemorySpaceKind = "flash"
    in_cal_region: bool = False
    audited: bool = True
    excluded_ranges: tuple[ExcludedAddressRange, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        wid = _require_non_empty_str(self.window_id, "MemoryWindowSpec.window_id")
        start = _validate_non_negative_int(self.start, f"window {wid!r}.start")
        end = _validate_non_negative_int(self.end, f"window {wid!r}.end")
        if end <= start:
            raise ValueError(f"window {wid!r}.end ({end:#x}) must be > start ({start:#x})")
        if not isinstance(self.space, str) or self.space not in VALID_MEMORY_SPACE_KINDS:
            raise ValueError(
                f"window {wid!r}.space={self.space!r} is invalid; "
                f"expected one of {sorted(VALID_MEMORY_SPACE_KINDS)}"
            )
        _validate_bool(self.in_cal_region, f"window {wid!r}.in_cal_region")
        _validate_bool(self.audited, f"window {wid!r}.audited")
        raw_excluded: object = self.excluded_ranges
        if isinstance(raw_excluded, (str, bytes)) or not isinstance(raw_excluded, Sequence):
            raise TypeError(
                f"window {wid!r}.excluded_ranges must be a sequence of ExcludedAddressRange, "
                f"got {type(raw_excluded).__name__}"
            )
        excluded: list[ExcludedAddressRange] = []
        for idx, item in enumerate(raw_excluded):
            if not isinstance(item, ExcludedAddressRange):
                raise TypeError(
                    f"window {wid!r}.excluded_ranges[{idx}] must be ExcludedAddressRange, "
                    f"got {type(item).__name__}"
                )
            if item.start < start or item.end > end:
                raise ValueError(
                    f"window {wid!r}.excluded_ranges[{idx}] "
                    f"[{item.start:#x}, {item.end:#x}) falls outside window "
                    f"[{start:#x}, {end:#x})"
                )
            excluded.append(item)
        object.__setattr__(self, "window_id", wid)
        object.__setattr__(self, "label", _validate_str(self.label, f"window {wid!r}.label"))
        object.__setattr__(self, "excluded_ranges", tuple(excluded))
        object.__setattr__(self, "notes", _validate_str(self.notes, f"window {wid!r}.notes"))

    @property
    def display_label(self) -> str:
        return self.label or self.window_id

    @property
    def total_bytes(self) -> int:
        return self.end - self.start

    @property
    def excluded_bytes(self) -> int:
        return _merged_range_bytes(self.excluded_ranges)

    @property
    def usable_bytes(self) -> int:
        return self.total_bytes - self.excluded_bytes


@dataclass(frozen=True)
class MemoryAllocationSpan:
    """One placed Flash or RAM span ``[start, end)`` inside a declared ``MemoryWindowSpec``."""

    window_id: str
    start: int
    end: int
    feature_id: str
    label: str = ""
    kind: str = "code"
    atomic_group: str = ""

    def __post_init__(self) -> None:
        wid = _require_non_empty_str(self.window_id, "MemoryAllocationSpan.window_id")
        start = _validate_non_negative_int(self.start, "MemoryAllocationSpan.start")
        end = _validate_non_negative_int(self.end, "MemoryAllocationSpan.end")
        if end <= start:
            raise ValueError(f"MemoryAllocationSpan.end ({end:#x}) must be > start ({start:#x})")
        fid = _require_non_empty_str(self.feature_id, "MemoryAllocationSpan.feature_id")
        kind = _require_non_empty_str(self.kind, "MemoryAllocationSpan.kind")
        object.__setattr__(self, "window_id", wid)
        object.__setattr__(self, "feature_id", fid)
        object.__setattr__(self, "label", _validate_str(self.label, "MemoryAllocationSpan.label"))
        object.__setattr__(self, "kind", kind)
        object.__setattr__(
            self,
            "atomic_group",
            _validate_str(self.atomic_group, "MemoryAllocationSpan.atomic_group"),
        )

    @property
    def size(self) -> int:
        return self.end - self.start

    @property
    def display_label(self) -> str:
        return self.label or self.feature_id


def _validate_windows_for_space(
    raw_windows: object,
    space: MemorySpaceKind,
    field_name: str,
) -> tuple[MemoryWindowSpec, ...]:
    if isinstance(raw_windows, (str, bytes)) or not isinstance(raw_windows, Sequence):
        raise TypeError(
            f"{field_name} must be a sequence of MemoryWindowSpec, got {type(raw_windows).__name__}"
        )
    out: list[MemoryWindowSpec] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_windows):
        if not isinstance(item, MemoryWindowSpec):
            raise TypeError(
                f"{field_name}[{idx}] must be MemoryWindowSpec, got {type(item).__name__}"
            )
        if item.space != space:
            raise ValueError(
                f"{field_name}[{idx}] ({item.window_id!r}) has space={item.space!r}, "
                f"expected {space!r}"
            )
        if item.window_id in seen_ids:
            raise ValueError(f"{field_name}: duplicate window_id {item.window_id!r}")
        seen_ids.add(item.window_id)
        out.append(item)
    ordered = sorted(out, key=lambda w: (w.start, w.end))
    for prev, curr in itertools.pairwise(ordered):
        if curr.start < prev.end:
            raise ValueError(
                f"{field_name}: overlapping windows {prev.window_id!r} "
                f"[{prev.start:#x}, {prev.end:#x}) and {curr.window_id!r} "
                f"[{curr.start:#x}, {curr.end:#x})"
            )
    return tuple(out)


def _validate_span_against_window(
    span: MemoryAllocationSpan,
    idx: int,
    windows_by_id: dict[str, MemoryWindowSpec],
) -> None:
    if not windows_by_id:
        raise ValueError(
            f"allocation[{idx}] references window_id {span.window_id!r}, "
            "but ResourceBudgetSummary.windows is empty"
        )
    win = windows_by_id.get(span.window_id)
    if win is None:
        raise ValueError(f"allocation[{idx}] references unknown window_id {span.window_id!r}")
    if span.start < win.start or span.end > win.end:
        raise ValueError(
            f"allocation[{idx}] [{span.start:#x}, {span.end:#x}) falls outside window "
            f"{win.window_id!r} [{win.start:#x}, {win.end:#x})"
        )
    for excl in win.excluded_ranges:
        if excl.overlaps(span.start, span.end):
            raise ValueError(
                f"allocation[{idx}] [{span.start:#x}, {span.end:#x}) overlaps excluded "
                f"range [{excl.start:#x}, {excl.end:#x}) in window {win.window_id!r}"
            )


def _validate_budget_allocations(
    raw_allocations: object,
    windows: tuple[MemoryWindowSpec, ...],
) -> tuple[MemoryAllocationSpan, ...]:
    if isinstance(raw_allocations, (str, bytes)) or not isinstance(raw_allocations, Sequence):
        raise TypeError(
            "ResourceBudgetSummary.allocations must be a sequence of MemoryAllocationSpan, "
            f"got {type(raw_allocations).__name__}"
        )
    windows_by_id = {w.window_id: w for w in windows}
    per_window: dict[str, list[MemoryAllocationSpan]] = {}
    out: list[MemoryAllocationSpan] = []
    for idx, span in enumerate(raw_allocations):
        if not isinstance(span, MemoryAllocationSpan):
            raise TypeError(
                f"ResourceBudgetSummary.allocations[{idx}] must be MemoryAllocationSpan, "
                f"got {type(span).__name__}"
            )
        _validate_span_against_window(span, idx, windows_by_id)
        per_window.setdefault(span.window_id, []).append(span)
        out.append(span)
    for wid, spans in per_window.items():
        ordered = sorted(spans, key=lambda s: (s.start, s.end))
        for prev, curr in itertools.pairwise(ordered):
            if curr.start < prev.end:
                raise ValueError(
                    f"overlapping allocations in window {wid!r}: "
                    f"[{prev.start:#x}, {prev.end:#x}) and [{curr.start:#x}, {curr.end:#x})"
                )
    return tuple(out)


def _validate_by_feature_bytes(raw: object) -> Mapping[str, int]:
    if raw is None:
        return _EMPTY_INT_MAP
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"ResourceBudgetSummary.by_feature_bytes must be a mapping, got {type(raw).__name__}"
        )
    if not raw:
        return _EMPTY_INT_MAP
    out: dict[str, int] = {}
    for key, val in raw.items():
        fid = _require_non_empty_str(key, "ResourceBudgetSummary.by_feature_bytes key")
        out[fid] = _validate_non_negative_int(
            val, f"ResourceBudgetSummary.by_feature_bytes[{fid!r}]"
        )
    return MappingProxyType(out)


@dataclass(frozen=True)
class ResourceBudgetSummary:
    """Per-space (Flash or RAM) window layout, allocations, and fit summary."""

    space: MemorySpaceKind
    windows: tuple[MemoryWindowSpec, ...] = ()
    allocations: tuple[MemoryAllocationSpan, ...] = ()
    total_bytes: int = 0
    used_bytes: int = 0
    fits: bool = True
    overflow_bytes: int = 0
    fragmentation_blocked: bool = False
    largest_free_gap_bytes: int = 0
    unplaced_unit_label: str = ""
    unplaced_unit_bytes: int = 0
    by_feature_bytes: Mapping[str, int] = field(default_factory=lambda: _EMPTY_INT_MAP)
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.space, str) or self.space not in VALID_MEMORY_SPACE_KINDS:
            raise ValueError(
                f"ResourceBudgetSummary.space={self.space!r} is invalid; "
                f"expected one of {sorted(VALID_MEMORY_SPACE_KINDS)}"
            )
        windows = _validate_windows_for_space(
            self.windows, self.space, "ResourceBudgetSummary.windows"
        )
        allocations = _validate_budget_allocations(self.allocations, windows)
        total_bytes = _validate_non_negative_int(
            self.total_bytes, "ResourceBudgetSummary.total_bytes"
        )
        used_bytes = _validate_non_negative_int(self.used_bytes, "ResourceBudgetSummary.used_bytes")
        if total_bytes == 0 and windows:
            total_bytes = sum(w.usable_bytes for w in windows)
        if used_bytes == 0 and allocations:
            used_bytes = sum(a.size for a in allocations)
        fits = _validate_bool(self.fits, "ResourceBudgetSummary.fits")
        overflow = _validate_non_negative_int(
            self.overflow_bytes, "ResourceBudgetSummary.overflow_bytes"
        )
        frag = _validate_bool(
            self.fragmentation_blocked, "ResourceBudgetSummary.fragmentation_blocked"
        )
        gap = _validate_non_negative_int(
            self.largest_free_gap_bytes, "ResourceBudgetSummary.largest_free_gap_bytes"
        )
        unplaced_bytes = _validate_non_negative_int(
            self.unplaced_unit_bytes, "ResourceBudgetSummary.unplaced_unit_bytes"
        )
        if fits and (overflow > 0 or frag or unplaced_bytes > 0):
            raise ValueError(
                "ResourceBudgetSummary with fits=True cannot report overflow_bytes, "
                "fragmentation_blocked, or unplaced_unit_bytes"
            )
        if fits and used_bytes > total_bytes:
            raise ValueError(
                f"ResourceBudgetSummary with fits=True cannot have used_bytes ({used_bytes}) "
                f"> total_bytes ({total_bytes})"
            )
        object.__setattr__(self, "windows", windows)
        object.__setattr__(self, "allocations", allocations)
        object.__setattr__(self, "total_bytes", total_bytes)
        object.__setattr__(self, "used_bytes", used_bytes)
        object.__setattr__(self, "largest_free_gap_bytes", gap)
        object.__setattr__(
            self,
            "unplaced_unit_label",
            _validate_str(self.unplaced_unit_label, "ResourceBudgetSummary.unplaced_unit_label"),
        )
        object.__setattr__(
            self, "by_feature_bytes", _validate_by_feature_bytes(self.by_feature_bytes)
        )
        object.__setattr__(self, "notes", _validate_str(self.notes, "ResourceBudgetSummary.notes"))

    @property
    def free_bytes(self) -> int:
        return max(0, self.total_bytes - self.used_bytes)

    @property
    def has_unaudited_windows(self) -> bool:
        return any(not w.audited for w in self.windows)

    @property
    def has_cal_region_allocations(self) -> bool:
        cal_window_ids = {w.window_id for w in self.windows if w.in_cal_region}
        return any(span.window_id in cal_window_ids for span in self.allocations)

    def allocations_for_window(self, window_id: str) -> tuple[MemoryAllocationSpan, ...]:
        return tuple(span for span in self.allocations if span.window_id == window_id)


def _validate_budget_optional(
    budget: object,
    *,
    expected_space: MemorySpaceKind,
    field_name: str,
) -> ResourceBudgetSummary | None:
    if budget is None:
        return None
    if not isinstance(budget, ResourceBudgetSummary):
        raise TypeError(
            f"{field_name} must be ResourceBudgetSummary or None, got {type(budget).__name__}"
        )
    if budget.space != expected_space:
        raise ValueError(f"{field_name}.space must be {expected_space!r}, got {budget.space!r}")
    return budget


__all__ = [
    "ExcludedAddressRange",
    "MemoryAllocationSpan",
    "MemoryWindowSpec",
    "ResourceBudgetSummary",
]
