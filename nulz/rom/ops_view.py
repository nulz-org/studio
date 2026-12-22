"""View-mode matrices (current/compare/delta/pct_diff) and table diff summaries."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import (
    _UNSIGNED_SPEC,
    _table_effective_bit_mask,
    _unpack_scalar,
    match_compatible_scaling,
)

if TYPE_CHECKING:
    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef

TableViewMode = Literal["current", "compare", "delta", "pct_diff"]


def _resolve_cross_rom_baseline(
    session: RomSession,
    table_id: str,
    current: list[list[float]],
) -> list[list[float | None]] | None:
    matched = session.find_compare_table(table_id)
    if matched is None:
        return None
    other_sess, other_tbl = matched
    if other_tbl.is_switch or other_tbl.is_bitwise or other_tbl.storage_type == "bloblist":
        return None
    target_sc = session.active_scaling(table_id)
    other_sc = match_compatible_scaling(
        other_tbl.available_scalings,
        other_sess.active_scaling(other_tbl.id),
        target_sc,
    )
    if other_sc is None:
        return None
    try:
        other_mat = other_sess.read_table_matrix(other_tbl.id, source="current", scaling=other_sc)
    except (IndexError, ValueError):
        return None
    baseline: list[list[float | None]] = []
    for r, cur_row in enumerate(current):
        brow: list[float | None] = []
        for c in range(len(cur_row)):
            if r < len(other_mat) and c < len(other_mat[r]):
                val = other_mat[r][c]
                brow.append(val if math.isfinite(val) else None)
            else:
                brow.append(None)
        baseline.append(brow)
    return baseline


def _resolve_view_baseline(
    session: RomSession,
    table_id: str,
    current: list[list[float]],
    *,
    compare_fallback_stock: bool,
) -> list[list[float | None]] | None:
    if session.compare_session is not None:
        return _resolve_cross_rom_baseline(session, table_id, current)
    if session.compare_bytes is not None:
        try:
            raw_base = session.read_table_matrix(table_id, source="compare")
            return [list(row) for row in raw_base]
        except (IndexError, ValueError):
            return None
    if compare_fallback_stock:
        raw_base = session.read_table_matrix(table_id, source="stock")
        return [list(row) for row in raw_base]
    return None


def _compute_cell_view_value(
    cur_v: float, base_v: float | None, mode: TableViewMode
) -> float | None:
    if base_v is None or not (math.isfinite(cur_v) and math.isfinite(base_v)):
        return None
    delta = cur_v - base_v
    if mode == "delta":
        return delta if math.isfinite(delta) else None
    if mode == "pct_diff":
        if abs(base_v) < 1e-12:
            return 0.0 if abs(delta) < 1e-12 else None
        pct = (delta / abs(base_v)) * 100.0
        return pct if math.isfinite(pct) else None
    raise ValueError(f"unsupported view mode: {mode!r}")


def compute_view_matrix(
    session: RomSession,
    table_id: str,
    mode: TableViewMode,
    *,
    compare_fallback_stock: bool = True,
) -> list[list[float | None]]:
    """Return cell values for ``current``, ``compare``, ``delta``, or ``pct_diff`` view."""
    tbl = session.table(table_id)
    if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
        return [[None for _ in range(tbl.cols)] for _ in range(tbl.rows)]
    current = session.read_table_matrix(table_id, source="current")
    if mode == "current":
        return [list(row) for row in current]
    baseline = _resolve_view_baseline(
        session, table_id, current, compare_fallback_stock=compare_fallback_stock
    )
    if baseline is None:
        return [[None for _ in row] for row in current]
    if mode == "compare":
        return [list(row) for row in baseline]
    return [
        [
            _compute_cell_view_value(cur_v, base_v, mode)
            for cur_v, base_v in zip(cur_row, base_row, strict=True)
        ]
        for cur_row, base_row in zip(current, baseline, strict=True)
    ]


@dataclass(frozen=True)
class TableDiffSummary:
    table_id: str
    name: str
    category: str
    type: str
    changed_cells: int
    total_cells: int
    min_delta: float | None
    max_delta: float | None
    mean_delta: float | None


def _binary_summary(tbl: TableDef, *, changed: int = 1, total: int = 1) -> TableDiffSummary:
    return TableDiffSummary(
        table_id=tbl.id,
        name=tbl.name,
        category=tbl.category,
        type=tbl.type,
        changed_cells=changed,
        total_cells=total,
        min_delta=None,
        max_delta=None,
        mean_delta=None,
    )


def _cross_rom_switch_diff(
    session: RomSession, tbl: TableDef, other_sess: RomSession, other_tbl: TableDef
) -> TableDiffSummary | None:
    try:
        cur_name, cur_raw = session.read_switch_state(tbl.id)
        oth_name, oth_raw = other_sess.read_switch_state(other_tbl.id)
    except (IndexError, ValueError):
        return None
    if cur_name is not None and oth_name is not None:
        differs = cur_name.casefold() != oth_name.casefold()
    elif (cur_name is None) != (oth_name is None):
        differs = True
    else:
        differs = cur_raw != oth_raw
    return _binary_summary(tbl) if differs else None


def _cross_rom_bitwise_diff(
    session: RomSession, tbl: TableDef, other_sess: RomSession, other_tbl: TableDef
) -> TableDiffSummary | None:
    try:
        cur_bits = session.read_bitwise_state(tbl.id)
        oth_bits = other_sess.read_bitwise_state(other_tbl.id)
    except (IndexError, ValueError):
        return None
    cur_cf = {k.casefold(): v for k, v in cur_bits.items()}
    oth_cf = {k.casefold(): v for k, v in oth_bits.items()}
    common_keys = set(cur_cf) & set(oth_cf)
    changed_n = sum(1 for k in common_keys if cur_cf[k] != oth_cf[k])
    if not changed_n:
        return None
    return _binary_summary(tbl, changed=changed_n, total=max(1, len(common_keys)))


def _cross_rom_bloblist_diff(
    session: RomSession, tbl: TableDef, other_sess: RomSession, other_tbl: TableDef
) -> TableDiffSummary | None:
    try:
        cur_raw = session.read_table_raw_bytes(tbl.id, source="current")
        oth_raw = other_sess.read_table_raw_bytes(other_tbl.id, source="current")
    except (IndexError, ValueError):
        return None
    return _binary_summary(tbl) if cur_raw != oth_raw else None


def _cross_rom_numeric_diff(
    session: RomSession, tbl: TableDef, other_sess: RomSession, other_tbl: TableDef
) -> TableDiffSummary | None:
    target_sc = session.active_scaling(tbl.id)
    other_sc = match_compatible_scaling(
        other_tbl.available_scalings,
        other_sess.active_scaling(other_tbl.id),
        target_sc,
    )
    if other_sc is None:
        return None
    try:
        cur_mat = session.read_table_matrix(tbl.id, source="current")
        oth_mat = other_sess.read_table_matrix(other_tbl.id, source="current", scaling=other_sc)
    except (IndexError, ValueError):
        return None
    rows = min(len(cur_mat), len(oth_mat))
    cols = min(len(cur_mat[0]) if cur_mat else 0, len(oth_mat[0]) if oth_mat else 0)
    deltas: list[float] = []
    changed_n = 0
    for r in range(rows):
        for c in range(cols):
            cv = cur_mat[r][c]
            ov = oth_mat[r][c]
            c_fin = math.isfinite(cv)
            o_fin = math.isfinite(ov)
            if not (c_fin and o_fin):
                if c_fin != o_fin or (not (math.isnan(cv) and math.isnan(ov)) and cv != ov):
                    changed_n += 1
                continue
            d = cv - ov
            if abs(d) > 1e-9:
                changed_n += 1
                deltas.append(d)
    total_cur = tbl.rows * tbl.cols
    total_oth = other_tbl.rows * other_tbl.cols
    overlap = rows * cols
    changed_n += (total_cur - overlap) + (total_oth - overlap)
    union_cells = total_cur + total_oth - overlap
    if not changed_n:
        return None
    return TableDiffSummary(
        table_id=tbl.id,
        name=tbl.name,
        category=tbl.category,
        type=tbl.type,
        changed_cells=changed_n,
        total_cells=max(1, union_cells),
        min_delta=min(deltas) if deltas else None,
        max_delta=max(deltas) if deltas else None,
        mean_delta=(sum(deltas) / len(deltas)) if deltas else None,
    )


def _compute_cross_rom_diff_summary(session: RomSession) -> list[TableDiffSummary]:
    """Compare every table in ``session`` against its counterpart in ``compare_session``."""
    summaries: list[TableDiffSummary] = []
    for tbl in session.definition.tables:
        matched = session.find_compare_table(tbl.id)
        if matched is None:
            continue
        other_sess, other_tbl = matched
        summary: TableDiffSummary | None = None
        if tbl.is_switch and other_tbl.is_switch:
            summary = _cross_rom_switch_diff(session, tbl, other_sess, other_tbl)
        elif tbl.is_bitwise and other_tbl.is_bitwise:
            summary = _cross_rom_bitwise_diff(session, tbl, other_sess, other_tbl)
        elif (
            not tbl.is_switch
            and not tbl.is_bitwise
            and not other_tbl.is_switch
            and not other_tbl.is_bitwise
            and tbl.storage_type == "bloblist"
            and other_tbl.storage_type == "bloblist"
        ):
            summary = _cross_rom_bloblist_diff(session, tbl, other_sess, other_tbl)
        elif not (
            tbl.is_switch
            or tbl.is_bitwise
            or tbl.storage_type == "bloblist"
            or other_tbl.is_switch
            or other_tbl.is_bitwise
            or other_tbl.storage_type == "bloblist"
        ):
            summary = _cross_rom_numeric_diff(session, tbl, other_sess, other_tbl)
        if summary is not None:
            summaries.append(summary)
    return summaries


def _same_rom_cell_diff_addr(
    working: bytearray,
    base_buf: bytes,
    tbl: TableDef,
    valid_addrs: list[int],
    idx: int,
) -> int | None:
    width = tbl.element_width
    for addr in valid_addrs:
        off = addr + idx * width
        if tbl.bit_mask is not None:
            if _unpack_scalar(
                working, off, tbl.storage_type, tbl.endian, tbl.bit_mask
            ) != _unpack_scalar(base_buf, off, tbl.storage_type, tbl.endian, tbl.bit_mask):
                return addr
        elif working[off : off + width] != base_buf[off : off + width]:
            return addr
    return None


def _same_rom_numeric_table_diff(
    session: RomSession,
    base_buf: bytes,
    tbl: TableDef,
    valid_addrs: list[int],
) -> TableDiffSummary | None:
    byte_len = tbl.byte_length
    if all(
        session.working[addr : addr + byte_len] == base_buf[addr : addr + byte_len]
        for addr in valid_addrs
    ):
        return None
    scaling = session.active_scaling(tbl.id)
    deltas: list[float] = []
    changed_coords: set[tuple[int, int]] = set()
    width = tbl.element_width
    for r in range(tbl.rows):
        for c in range(tbl.cols):
            idx = tbl.storage_index(r, c)
            diff_addr = _same_rom_cell_diff_addr(session.working, base_buf, tbl, valid_addrs, idx)
            if diff_addr is None:
                continue
            changed_coords.add((r, c))
            off = diff_addr + idx * width
            try:
                cur_raw = _unpack_scalar(
                    session.working, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                )
                base_raw = _unpack_scalar(base_buf, off, tbl.storage_type, tbl.endian, tbl.bit_mask)
                d = scaling.raw_to_eng(cur_raw) - scaling.raw_to_eng(base_raw)
                if math.isfinite(d):
                    deltas.append(d)
            except (ZeroDivisionError, ValueError, OverflowError, IndexError):
                pass
    if not changed_coords:
        return None
    return TableDiffSummary(
        table_id=tbl.id,
        name=tbl.name,
        category=tbl.category,
        type=tbl.type,
        changed_cells=len(changed_coords),
        total_cells=tbl.rows * tbl.cols,
        min_delta=min(deltas) if deltas else None,
        max_delta=max(deltas) if deltas else None,
        mean_delta=(sum(deltas) / len(deltas)) if deltas else None,
    )


def _same_rom_table_diff(
    session: RomSession,
    base_buf: bytes,
    tbl: TableDef,
) -> TableDiffSummary | None:
    cur_len = len(session.working)
    base_len = len(base_buf)
    if tbl.is_multi_segment_switch:
        valid_regions = [
            (addr, seg_len)
            for addr, seg_len in tbl.switch_regions
            if addr >= 0 and addr + seg_len <= cur_len and addr + seg_len <= base_len
        ]
        if valid_regions and any(
            session.working[addr : addr + seg_len] != base_buf[addr : addr + seg_len]
            for addr, seg_len in valid_regions
        ):
            return _binary_summary(tbl)
        return None

    byte_len = tbl.byte_length
    valid_addrs = [
        addr
        for addr in tbl.all_addresses
        if addr >= 0 and addr + byte_len <= cur_len and addr + byte_len <= base_len
    ]
    if not valid_addrs:
        return None

    eff_mask = _table_effective_bit_mask(tbl)
    if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
        if eff_mask is not None:
            u_fmt = _UNSIGNED_SPEC[(tbl.element_width, tbl.endian)]
            differs_any = any(
                (int(struct.unpack_from(u_fmt, session.working, addr)[0]) & eff_mask)
                != (int(struct.unpack_from(u_fmt, base_buf, addr)[0]) & eff_mask)
                for addr in valid_addrs
            )
        else:
            differs_any = any(
                session.working[addr : addr + byte_len] != base_buf[addr : addr + byte_len]
                for addr in valid_addrs
            )
        return _binary_summary(tbl) if differs_any else None

    return _same_rom_numeric_table_diff(session, base_buf, tbl, valid_addrs)


def compute_diff_summary(
    session: RomSession,
    *,
    against: Literal["stock", "compare"] = "stock",
) -> list[TableDiffSummary]:
    """Summarize every table whose current values differ from ``stock`` or ``compare``."""
    if against == "compare":
        if session.compare_session is not None:
            return _compute_cross_rom_diff_summary(session)
        if session.compare_bytes is None:
            return []
        base_buf = session.compare_bytes
    else:
        base_buf = session.stock_bytes
    summaries: list[TableDiffSummary] = []
    for tbl in session.definition.tables:
        summary = _same_rom_table_diff(session, base_buf, tbl)
        if summary is not None:
            summaries.append(summary)
    return summaries
