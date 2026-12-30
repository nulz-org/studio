"""Toolkit-free raw and unmapped ROM byte-diff scanner against stock or compare images."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import _table_effective_bit_mask

if TYPE_CHECKING:
    from nulz.rom.engine import RomSession
    from nulz.rom.models import RomDefinition, TableDef

_SCAN_CHUNK_BYTES = 16_384
DEFAULT_MAX_RUNS = 200
DEFAULT_MAX_BYTES_PER_RUN = 256


@dataclass(frozen=True)
class ByteDiffOptions:
    """Configuration options for scanning raw/unmapped ROM byte differences."""

    against: Literal["stock", "compare"] = "stock"
    unmapped_only: bool = True
    include_checksums: bool = False
    start_address: int | None = None
    end_address: int | None = None
    context_bytes: int = 0
    max_runs: int = DEFAULT_MAX_RUNS
    max_bytes_per_run: int = DEFAULT_MAX_BYTES_PER_RUN


@dataclass(frozen=True)
class ByteDiffRun:
    """One contiguous run of differing bytes with uniform mapped/checksum classification."""

    start: int
    end: int
    before_bytes: bytes
    after_bytes: bytes
    mapped: bool
    in_checksum: bool
    truncated: bool = False
    table_ids: tuple[str, ...] = ()
    leading_context: bytes = b""
    trailing_context: bytes = b""

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class ByteDiffSnapshot:
    """Immutable ROM byte snapshot safe to diff on a worker thread outside UI locks."""

    rom_id: str
    revision: int
    against: Literal["stock", "compare"]
    working: bytes
    baseline: bytes
    definition: RomDefinition
    checksum_offsets: frozenset[int]
    cross_rom: bool
    compare_rom_id: str | None
    address_space_aligned: bool = True
    compare_definition: RomDefinition | None = None


@dataclass(frozen=True)
class _ResolvedBaseline:
    baseline: bytes
    cross_rom: bool
    address_space_aligned: bool
    compare_rom_id: str | None
    compare_definition: RomDefinition | None
    checksum_offsets: frozenset[int]


@dataclass(frozen=True)
class RomByteDiffResult:
    """Complete byte-diff report for a ROM session against stock or compare baseline."""

    against: Literal["stock", "compare"]
    working_size: int
    baseline_size: int
    scan_start: int
    scan_end: int
    cross_rom: bool
    compare_rom_id: str | None
    total_changed_bytes: int
    matched_changed_bytes: int
    mapped_changed_bytes: int
    unmapped_changed_bytes: int
    checksum_changed_bytes: int
    total_runs: int
    truncated_runs: bool
    runs: tuple[ByteDiffRun, ...]
    address_space_aligned: bool = True

    @property
    def size_mismatch(self) -> bool:
        return self.working_size != self.baseline_size

    @property
    def uncompared_tail_bytes(self) -> int:
        return abs(self.working_size - self.baseline_size)


@dataclass(frozen=True)
class _CoverageIndex:
    """Disjoint full-byte intervals, partial bit masks, and table spans for one ROM definition."""

    full_starts: tuple[int, ...]
    full_ends: tuple[int, ...]
    partial_masks: dict[int, int]
    span_starts: tuple[int, ...]
    table_spans: tuple[tuple[int, int, str, int], ...]


@dataclass
class _CoverageBuilder:
    full_intervals: list[tuple[int, int]] = field(default_factory=list)
    partial_masks: dict[int, int] = field(default_factory=dict)
    raw_spans: list[tuple[int, int, str, int]] = field(default_factory=list)

    def add_full(self, start: int, length: int, table_id: str) -> None:
        if length <= 0:
            return
        end = start + length
        self.full_intervals.append((start, end))
        self.raw_spans.append((start, end, table_id, 0xFF))

    def add_masked_word(self, tbl: TableDef, addr: int, word_mask: int) -> None:
        width = tbl.element_width
        full_word = (1 << (width * 8)) - 1
        eff_mask = word_mask & full_word
        if eff_mask <= 0:
            return
        if eff_mask == full_word:
            self.add_full(addr, width, tbl.id)
            return
        byteorder: Literal["big", "little"] = "big" if tbl.endian == "big" else "little"
        for offset_idx, byte_mask in enumerate(eff_mask.to_bytes(width, byteorder)):
            if byte_mask == 0xFF:
                self.add_full(addr + offset_idx, 1, tbl.id)
            elif byte_mask > 0:
                pos = addr + offset_idx
                self.partial_masks[pos] = self.partial_masks.get(pos, 0) | byte_mask
                self.raw_spans.append((pos, pos + 1, tbl.id, byte_mask))


def _collect_masked_table_coverage(tbl: TableDef, eff_mask: int, builder: _CoverageBuilder) -> None:
    width = tbl.element_width
    total_elems = tbl.rows * tbl.cols
    byte_len = total_elems * width
    full_word = (1 << (width * 8)) - 1
    for base_addr in tbl.all_addresses:
        if eff_mask == full_word and byte_len > 0:
            builder.add_full(base_addr, byte_len, tbl.id)
        elif eff_mask > 0:
            for elem_idx in range(total_elems):
                builder.add_masked_word(tbl, base_addr + elem_idx * width, eff_mask)


def _collect_table_body_coverage(tbl: TableDef, builder: _CoverageBuilder) -> None:
    if tbl.is_multi_segment_switch:
        for addr, seg_len in tbl.switch_regions:
            builder.add_full(addr, seg_len, tbl.id)
        return

    if tbl.is_multi_address_bitwise:
        for addr, word_mask in tbl.bitwise_address_masks:
            builder.add_masked_word(tbl, addr, word_mask)
        return

    eff_mask = _table_effective_bit_mask(tbl)
    if eff_mask is not None:
        _collect_masked_table_coverage(tbl, eff_mask, builder)
        return

    byte_len = tbl.byte_length
    for base_addr in tbl.all_addresses:
        builder.add_full(base_addr, byte_len, tbl.id)


def _collect_axis_coverage(tbl: TableDef, builder: _CoverageBuilder) -> None:
    for ax in (tbl.x_axis, tbl.y_axis):
        if ax is None or ax.kind != "rom" or ax.address is None or ax.byte_length <= 0:
            continue
        ax_len = ax.byte_length
        for addr in ax.all_addresses:
            builder.add_full(addr, ax_len, tbl.id)


def _merge_intervals(
    intervals: list[tuple[int, int]], rom_len: int
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    clamped = [(max(0, s), min(rom_len, e)) for s, e in intervals if s < rom_len and e > 0]
    clamped = [(s, e) for s, e in clamped if s < e]
    if not clamped:
        return (), ()
    clamped.sort()
    merged_starts: list[int] = [clamped[0][0]]
    merged_ends: list[int] = [clamped[0][1]]
    for start, end in clamped[1:]:
        if start <= merged_ends[-1]:
            merged_ends[-1] = max(merged_ends[-1], end)
        else:
            merged_starts.append(start)
            merged_ends.append(end)
    return tuple(merged_starts), tuple(merged_ends)


def _is_in_full_intervals(starts: tuple[int, ...], ends: tuple[int, ...], pos: int) -> bool:
    idx = bisect_right(starts, pos) - 1
    return idx >= 0 and pos < ends[idx]


def _build_coverage_index(
    definition: RomDefinition,
    rom_len: int,
    *,
    extra_definition: RomDefinition | None = None,
) -> _CoverageIndex:
    builder = _CoverageBuilder()
    seen_ids: set[str] = set()
    for tbl in definition.tables:
        seen_ids.add(tbl.id)
        _collect_table_body_coverage(tbl, builder)
        _collect_axis_coverage(tbl, builder)
    if extra_definition is not None and extra_definition is not definition:
        for tbl in extra_definition.tables:
            if tbl.id in seen_ids:
                continue
            seen_ids.add(tbl.id)
            _collect_table_body_coverage(tbl, builder)
            _collect_axis_coverage(tbl, builder)

    for pos, mask in list(builder.partial_masks.items()):
        if mask >= 0xFF:
            builder.full_intervals.append((pos, pos + 1))
            del builder.partial_masks[pos]

    full_starts, full_ends = _merge_intervals(builder.full_intervals, rom_len)
    filtered_partial = {
        pos: mask
        for pos, mask in builder.partial_masks.items()
        if 0 <= pos < rom_len and not _is_in_full_intervals(full_starts, full_ends, pos)
    }
    clamped_spans = sorted(
        (max(0, s), min(rom_len, e), tid, mask)
        for s, e, tid, mask in builder.raw_spans
        if s < rom_len and e > 0 and max(0, s) < min(rom_len, e)
    )
    span_starts = tuple(item[0] for item in clamped_spans)
    return _CoverageIndex(
        full_starts=full_starts,
        full_ends=full_ends,
        partial_masks=filtered_partial,
        span_starts=span_starts,
        table_spans=tuple(clamped_spans),
    )


def _is_mapped_change(cov: _CoverageIndex, pos: int, xor_byte: int) -> bool:
    if _is_in_full_intervals(cov.full_starts, cov.full_ends, pos):
        return True
    owned = cov.partial_masks.get(pos, 0)
    return bool(owned and (xor_byte & ~owned) == 0)


def _resolve_baseline(
    session: RomSession, against: Literal["stock", "compare"]
) -> _ResolvedBaseline:
    if against == "stock":
        baseline = bytes(session.stock_bytes)
        return _ResolvedBaseline(
            baseline=baseline,
            cross_rom=False,
            address_space_aligned=len(session.working) == len(baseline),
            compare_rom_id=None,
            compare_definition=None,
            checksum_offsets=session.checksum_offsets(),
        )
    if session.compare_session is not None:
        cmp_sess = session.compare_session
        baseline = bytes(cmp_sess.working)
        same_base_rom = (
            session.base_definition.rom_id.xmlid.strip().upper()
            == cmp_sess.base_definition.rom_id.xmlid.strip().upper()
        )
        same_code_layout = (
            session.definition.code_layout_id.strip() == cmp_sess.definition.code_layout_id.strip()
        )
        same_size = len(session.working) == len(baseline)
        cross_rom = not same_base_rom
        aligned = same_base_rom and same_code_layout and same_size
        return _ResolvedBaseline(
            baseline=baseline,
            cross_rom=cross_rom,
            address_space_aligned=aligned,
            compare_rom_id=cmp_sess.definition.rom_id.xmlid,
            compare_definition=cmp_sess.definition if aligned else None,
            checksum_offsets=session.checksum_offsets() | cmp_sess.checksum_offsets(),
        )
    if session.compare_bytes is not None:
        baseline = bytes(session.compare_bytes)
        return _ResolvedBaseline(
            baseline=baseline,
            cross_rom=False,
            address_space_aligned=len(session.working) == len(baseline),
            compare_rom_id=None,
            compare_definition=None,
            checksum_offsets=session.checksum_offsets(),
        )
    raise ValueError("No compare ROM is loaded.")


def snapshot_rom_byte_diff(
    session: RomSession,
    *,
    against: Literal["stock", "compare"] = "stock",
) -> ByteDiffSnapshot:
    """Capture an immutable byte snapshot suitable for scanning off the UI thread."""
    resolved = _resolve_baseline(session, against)
    return ByteDiffSnapshot(
        rom_id=session.definition.rom_id.xmlid,
        revision=session.revision,
        against=against,
        working=bytes(session.working),
        baseline=resolved.baseline,
        definition=session.definition,
        checksum_offsets=resolved.checksum_offsets,
        cross_rom=resolved.cross_rom,
        compare_rom_id=resolved.compare_rom_id,
        address_space_aligned=resolved.address_space_aligned,
        compare_definition=resolved.compare_definition,
    )


def _resolve_scan_bounds(
    common_len: int,
    start_address: int | None,
    end_address: int | None,
) -> tuple[int, int]:
    start = 0 if start_address is None else start_address
    end = common_len if end_address is None else end_address
    if start < 0:
        raise ValueError(f"start_address must be non-negative, got {start}")
    if end < 0:
        raise ValueError(f"end_address must be non-negative, got {end}")
    if start > end:
        raise ValueError(f"start_address (0x{start:X}) must be <= end_address (0x{end:X})")
    return min(start, common_len), min(end, common_len)


@dataclass
class _RunAccumulator:
    working: bytes | bytearray
    baseline: bytes | bytearray
    cov: _CoverageIndex
    options: ByteDiffOptions
    cur_start: int | None = None
    cur_end: int = 0
    cur_mapped: bool = False
    cur_checksum: bool = False
    matched_changed_bytes: int = 0
    mapped_changed_bytes: int = 0
    unmapped_changed_bytes: int = 0
    checksum_changed_bytes: int = 0
    total_runs: int = 0
    truncated_runs: bool = False
    runs: list[ByteDiffRun] = field(default_factory=list)

    def _overlapping_table_ids(self, start: int, end: int) -> tuple[str, ...]:
        limit = bisect_left(self.cov.span_starts, end)
        seen: set[str] = set()
        result: list[str] = []
        for idx in range(limit):
            span_start, span_end, tid, byte_mask = self.cov.table_spans[idx]
            if span_end <= start or tid in seen:
                continue
            if byte_mask != 0xFF:
                ov_start = max(start, span_start)
                ov_end = min(end, span_end)
                if not any(
                    ((self.working[pos] ^ self.baseline[pos]) & byte_mask) != 0
                    for pos in range(ov_start, ov_end)
                ):
                    continue
            seen.add(tid)
            result.append(tid)
        return tuple(result)

    def flush(self) -> None:
        if self.cur_start is None:
            return
        start = self.cur_start
        end = self.cur_end
        self.cur_start = None
        self.total_runs += 1
        if len(self.runs) >= self.options.max_runs:
            self.truncated_runs = True
            return
        max_bytes = self.options.max_bytes_per_run
        length = end - start
        preview_end = min(end, start + max_bytes)
        ctx = self.options.context_bytes
        lead = bytes(self.working[max(0, start - ctx) : start]) if ctx > 0 else b""
        trail = bytes(self.working[end : min(len(self.working), end + ctx)]) if ctx > 0 else b""
        table_ids = self._overlapping_table_ids(start, end) if self.cur_mapped else ()
        self.runs.append(
            ByteDiffRun(
                start=start,
                end=end,
                before_bytes=bytes(self.baseline[start:preview_end]),
                after_bytes=bytes(self.working[start:preview_end]),
                mapped=self.cur_mapped,
                in_checksum=self.cur_checksum,
                truncated=length > max_bytes,
                table_ids=table_ids,
                leading_context=lead,
                trailing_context=trail,
            )
        )

    def push_diff(self, pos: int, *, is_mapped: bool, in_checksum: bool) -> None:
        if in_checksum:
            self.checksum_changed_bytes += 1
        elif is_mapped:
            self.mapped_changed_bytes += 1
        else:
            self.unmapped_changed_bytes += 1

        include = (not in_checksum or self.options.include_checksums) and (
            not is_mapped or not self.options.unmapped_only
        )
        if not include:
            self.flush()
            return

        self.matched_changed_bytes += 1
        if (
            self.cur_start is not None
            and pos == self.cur_end
            and is_mapped == self.cur_mapped
            and in_checksum == self.cur_checksum
        ):
            self.cur_end = pos + 1
            return
        self.flush()
        self.cur_start = pos
        self.cur_end = pos + 1
        self.cur_mapped = is_mapped
        self.cur_checksum = in_checksum


def compute_rom_byte_diff_from_snapshot(
    snapshot: ByteDiffSnapshot,
    *,
    options: ByteDiffOptions | None = None,
) -> RomByteDiffResult:
    """Compute contiguous raw or unmapped byte-diff runs from an immutable snapshot."""
    opts = options if options is not None else ByteDiffOptions(against=snapshot.against)
    if opts.against != snapshot.against:
        raise ValueError(
            f"options.against ({opts.against!r}) does not match snapshot.against "
            f"({snapshot.against!r})"
        )
    if opts.max_runs < 1:
        raise ValueError(f"max_runs must be >= 1, got {opts.max_runs}")
    if opts.max_bytes_per_run < 1:
        raise ValueError(f"max_bytes_per_run must be >= 1, got {opts.max_bytes_per_run}")
    if opts.context_bytes < 0:
        raise ValueError(f"context_bytes must be >= 0, got {opts.context_bytes}")

    working = snapshot.working
    baseline = snapshot.baseline
    common_len = min(len(working), len(baseline))
    scan_start, scan_end = _resolve_scan_bounds(common_len, opts.start_address, opts.end_address)

    aligned = snapshot.address_space_aligned and len(working) == len(baseline)
    extra_def = snapshot.compare_definition if aligned else None
    cov = _build_coverage_index(snapshot.definition, common_len, extra_definition=extra_def)
    checksum_offsets = snapshot.checksum_offsets
    acc = _RunAccumulator(working=working, baseline=baseline, cov=cov, options=opts)

    mv_work = memoryview(working)
    mv_base = memoryview(baseline)
    for chunk_start in range(scan_start, scan_end, _SCAN_CHUNK_BYTES):
        chunk_end = min(scan_end, chunk_start + _SCAN_CHUNK_BYTES)
        if mv_work[chunk_start:chunk_end] == mv_base[chunk_start:chunk_end]:
            acc.flush()
            continue
        for pos in range(chunk_start, chunk_end):
            wb = working[pos]
            bb = baseline[pos]
            if wb == bb:
                acc.flush()
                continue
            in_cs = pos in checksum_offsets
            is_mapped = False if in_cs else _is_mapped_change(cov, pos, wb ^ bb)
            acc.push_diff(pos, is_mapped=is_mapped, in_checksum=in_cs)
    acc.flush()

    total_changed = (
        acc.mapped_changed_bytes + acc.unmapped_changed_bytes + acc.checksum_changed_bytes
    )
    return RomByteDiffResult(
        against=snapshot.against,
        working_size=len(working),
        baseline_size=len(baseline),
        scan_start=scan_start,
        scan_end=scan_end,
        cross_rom=snapshot.cross_rom,
        compare_rom_id=snapshot.compare_rom_id,
        total_changed_bytes=total_changed,
        matched_changed_bytes=acc.matched_changed_bytes,
        mapped_changed_bytes=acc.mapped_changed_bytes,
        unmapped_changed_bytes=acc.unmapped_changed_bytes,
        checksum_changed_bytes=acc.checksum_changed_bytes,
        total_runs=acc.total_runs,
        truncated_runs=acc.truncated_runs,
        runs=tuple(acc.runs),
        address_space_aligned=aligned,
    )


def compute_rom_byte_diff(
    session: RomSession,
    *,
    options: ByteDiffOptions | None = None,
) -> RomByteDiffResult:
    """Compute contiguous raw or unmapped byte-diff runs against stock or compare ROM."""
    opts = options if options is not None else ByteDiffOptions()
    snapshot = snapshot_rom_byte_diff(session, against=opts.against)
    return compute_rom_byte_diff_from_snapshot(snapshot, options=opts)


__all__ = [
    "DEFAULT_MAX_BYTES_PER_RUN",
    "DEFAULT_MAX_RUNS",
    "ByteDiffOptions",
    "ByteDiffRun",
    "ByteDiffSnapshot",
    "RomByteDiffResult",
    "compute_rom_byte_diff",
    "compute_rom_byte_diff_from_snapshot",
    "snapshot_rom_byte_diff",
]
