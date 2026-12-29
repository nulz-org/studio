"""View-mode matrices (current/compare/delta/pct_diff) and table diff summaries."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import (
    _UNSIGNED_SPEC,
    _table_effective_bit_mask,
    _unpack_scalar,
    match_bitwise_bit_names,
    match_compatible_scaling,
)
from nulz.rom.session_rw import _read_bitwise_state_from_buf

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
    changed_axes: tuple[str, ...] = ()
    feature_id: str | None = None
    via_base_fallback: bool = False
    compare_table_id: str | None = None
    compare_table_name: str | None = None


def _binary_summary(
    tbl: TableDef,
    *,
    changed: int = 1,
    total: int = 1,
    changed_axes: tuple[str, ...] = (),
) -> TableDiffSummary:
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
        changed_axes=changed_axes,
        feature_id=tbl.feature_id,
    )


def _axis_only_summary(tbl: TableDef, changed_axes: tuple[str, ...]) -> TableDiffSummary:
    return TableDiffSummary(
        table_id=tbl.id,
        name=tbl.name,
        category=tbl.category,
        type=tbl.type,
        changed_cells=0,
        total_cells=max(1, tbl.rows * tbl.cols),
        min_delta=None,
        max_delta=None,
        mean_delta=None,
        changed_axes=changed_axes,
        feature_id=tbl.feature_id,
    )


def _same_rom_changed_axes(
    session: RomSession,
    base_buf: bytes,
    tbl: TableDef,
) -> tuple[str, ...]:
    cur_len = len(session.working)
    base_len = len(base_buf)
    changed: list[str] = []
    for ax_key, ax in (("x", tbl.x_axis), ("y", tbl.y_axis)):
        if ax is None or not ax.is_editable or ax.address is None:
            continue
        ax_len = ax.byte_length
        valid_addrs = [
            addr
            for addr in ax.all_addresses
            if addr >= 0 and addr + ax_len <= cur_len and addr + ax_len <= base_len
        ]
        if any(
            session.working[addr : addr + ax_len] != base_buf[addr : addr + ax_len]
            for addr in valid_addrs
        ):
            changed.append(ax_key)
    return tuple(changed)


def _axis_values_differ(
    vals_a: list[float | str],
    vals_b: list[float | str],
) -> bool:
    if len(vals_a) != len(vals_b):
        return True
    for a, b in zip(vals_a, vals_b, strict=True):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            fa, fb = float(a), float(b)
            a_fin, b_fin = math.isfinite(fa), math.isfinite(fb)
            if not (a_fin and b_fin):
                if a_fin != b_fin or (not (math.isnan(fa) and math.isnan(fb)) and fa != fb):
                    return True
            elif abs(fa - fb) > 1e-9:
                return True
        elif str(a) != str(b):
            return True
    return False


def _cross_rom_changed_axes(
    session: RomSession,
    tbl: TableDef,
    other_sess: RomSession,
    other_tbl: TableDef,
) -> tuple[str, ...]:
    changed: list[str] = []
    for ax_key in ("x", "y"):
        ax_lit: Literal["x", "y"] = "x" if ax_key == "x" else "y"
        ax = tbl.x_axis if ax_lit == "x" else tbl.y_axis
        other_ax = other_tbl.x_axis if ax_lit == "x" else other_tbl.y_axis
        if ax is None or other_ax is None:
            continue
        target_sc = session.active_axis_scaling(tbl.id, ax_lit)
        other_cur = (
            other_ax.scaling
            if other_ax.kind == "static"
            else other_sess.active_axis_scaling(other_tbl.id, ax_lit)
        )
        other_avail = (
            (other_ax.scaling,) if other_ax.kind == "static" else other_ax.available_scalings
        )
        compat_sc = match_compatible_scaling(other_avail, other_cur, target_sc)
        if compat_sc is None:
            continue
        try:
            cur_vals = session.read_axis_values(tbl.id, ax_lit, source="current")
            oth_vals = other_sess.read_axis_values(
                other_tbl.id, ax_lit, source="current", scaling=compat_sc
            )
        except (IndexError, ValueError):
            continue
        if _axis_values_differ(cur_vals, oth_vals):
            changed.append(ax_key)
    return tuple(changed)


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
    matched = match_bitwise_bit_names(cur_bits, oth_bits)
    changed_n = sum(
        1 for cur_name, oth_name in matched.items() if cur_bits[cur_name] != oth_bits[oth_name]
    )
    if not changed_n:
        return None
    return _binary_summary(tbl, changed=changed_n, total=max(1, len(matched)))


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
    session: RomSession,
    tbl: TableDef,
    other_sess: RomSession,
    other_tbl: TableDef,
    changed_axes: tuple[str, ...] = (),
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
        return _axis_only_summary(tbl, changed_axes) if changed_axes else None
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
    if not changed_n and not changed_axes:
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
        changed_axes=changed_axes,
        feature_id=tbl.feature_id,
    )


def _compute_cross_rom_diff_summary(session: RomSession) -> list[TableDiffSummary]:
    """Compare every table in ``session`` against its counterpart in ``compare_session``."""
    summaries: list[TableDiffSummary] = []
    for tbl in session.definition.tables:
        resolved = session.resolve_compare_table(tbl.id)
        if resolved is None:
            continue
        other_sess = resolved.session
        other_tbl = resolved.table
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
            changed_axes = _cross_rom_changed_axes(session, tbl, other_sess, other_tbl)
            summary = _cross_rom_numeric_diff(session, tbl, other_sess, other_tbl, changed_axes)
        if summary is not None:
            summaries.append(
                replace(
                    summary,
                    feature_id=tbl.feature_id,
                    via_base_fallback=resolved.via_base_fallback,
                    compare_table_id=other_tbl.id,
                    compare_table_name=other_tbl.name,
                )
            )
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
    changed_axes: tuple[str, ...] = (),
) -> TableDiffSummary | None:
    byte_len = tbl.byte_length
    if all(
        session.working[addr : addr + byte_len] == base_buf[addr : addr + byte_len]
        for addr in valid_addrs
    ):
        return _axis_only_summary(tbl, changed_axes) if changed_axes else None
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
    if not changed_coords and not changed_axes:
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
        changed_axes=changed_axes,
        feature_id=tbl.feature_id,
    )


def _same_rom_masked_bytes_differ(
    working: bytearray,
    base_buf: bytes,
    tbl: TableDef,
    valid_addrs: list[int],
    eff_mask: int | None,
) -> bool:
    if eff_mask is not None:
        u_fmt = _UNSIGNED_SPEC[(tbl.element_width, tbl.endian)]
        return any(
            (int(struct.unpack_from(u_fmt, working, addr)[0]) & eff_mask)
            != (int(struct.unpack_from(u_fmt, base_buf, addr)[0]) & eff_mask)
            for addr in valid_addrs
        )
    byte_len = tbl.byte_length
    return any(
        working[addr : addr + byte_len] != base_buf[addr : addr + byte_len] for addr in valid_addrs
    )


def _multi_address_bitwise_diff_count(
    working: bytearray,
    base_buf: bytes,
    tbl: TableDef,
) -> int:
    cur_len = len(working)
    base_len = len(base_buf)
    width = tbl.element_width
    u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
    changed_bits = 0
    for addr, mask in tbl.bitwise_address_masks:
        if addr < 0 or addr + width > cur_len or addr + width > base_len:
            continue
        diff_mask = (
            int(struct.unpack_from(u_fmt, working, addr)[0])
            ^ int(struct.unpack_from(u_fmt, base_buf, addr)[0])
        ) & mask
        changed_bits += diff_mask.bit_count()
    return changed_bits


def same_rom_bitwise_bytes_differ(
    session: RomSession,
    base_buf: bytes,
    tbl: TableDef,
) -> bool:
    """Return True when any valid primary/mirror copy differs under ``tbl``'s effective mask."""
    if tbl.is_multi_address_bitwise:
        return _multi_address_bitwise_diff_count(session.working, base_buf, tbl) > 0
    cur_len = len(session.working)
    base_len = len(base_buf)
    byte_len = tbl.byte_length
    valid_addrs = [
        addr
        for addr in tbl.all_addresses
        if addr >= 0 and addr + byte_len <= cur_len and addr + byte_len <= base_len
    ]
    if not valid_addrs:
        return False
    return _same_rom_masked_bytes_differ(
        session.working, base_buf, tbl, valid_addrs, _table_effective_bit_mask(tbl)
    )


def _same_rom_bitwise_diff(
    session: RomSession,
    base_buf: bytes,
    tbl: TableDef,
    valid_addrs: list[int],
    eff_mask: int | None,
) -> TableDiffSummary | None:
    if tbl.bits is not None and len(tbl.bits) > 0:
        try:
            cur_bits = session.read_bitwise_state(tbl.id, source="current")
            base_bits = _read_bitwise_state_from_buf(base_buf, tbl)
        except (IndexError, ValueError):
            pass
        else:
            changed_n = sum(1 for k, v in cur_bits.items() if base_bits.get(k) != v)
            if changed_n > 0:
                return _binary_summary(tbl, changed=changed_n, total=max(1, len(cur_bits)))
    if not _same_rom_masked_bytes_differ(session.working, base_buf, tbl, valid_addrs, eff_mask):
        return None
    total = max(1, len(tbl.bits)) if tbl.bits is not None else 1
    return _binary_summary(tbl, changed=1, total=total)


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
        differs = bool(valid_regions) and any(
            session.working[addr : addr + seg_len] != base_buf[addr : addr + seg_len]
            for addr, seg_len in valid_regions
        )
        return _binary_summary(tbl) if differs else None

    if tbl.is_multi_address_bitwise:
        changed_bits = _multi_address_bitwise_diff_count(session.working, base_buf, tbl)
        return (
            _binary_summary(tbl, changed=changed_bits, total=max(1, len(tbl.bits or ())))
            if changed_bits > 0
            else None
        )

    changed_axes = _same_rom_changed_axes(session, base_buf, tbl)
    byte_len = tbl.byte_length
    valid_addrs = [
        addr
        for addr in tbl.all_addresses
        if addr >= 0 and addr + byte_len <= cur_len and addr + byte_len <= base_len
    ]
    if not valid_addrs:
        return _axis_only_summary(tbl, changed_axes) if changed_axes else None

    eff_mask = _table_effective_bit_mask(tbl)
    if tbl.is_bitwise:
        return _same_rom_bitwise_diff(session, base_buf, tbl, valid_addrs, eff_mask)
    if tbl.is_switch or tbl.storage_type == "bloblist":
        differs_any = _same_rom_masked_bytes_differ(
            session.working, base_buf, tbl, valid_addrs, eff_mask
        )
        return _binary_summary(tbl) if differs_any else None

    return _same_rom_numeric_table_diff(session, base_buf, tbl, valid_addrs, changed_axes)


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


def compute_stock_diff_table_count(session: RomSession) -> int:
    """Return cached count of tables differing from stock, keyed by ``session.revision``."""
    rev = session.revision
    cached = session._stock_diff_table_count_cache  # noqa: SLF001
    if cached is not None and cached[0] == rev:
        return cached[1]
    count = (
        0
        if session.working == session.stock_bytes
        else len(compute_diff_summary(session, against="stock"))
    )
    session._stock_diff_table_count_cache = (rev, count)  # noqa: SLF001
    return count
