"""Table/axis read, write, scaling selection, and mirror parity helpers for ``RomSession``."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING, Literal

from nulz.rom.codec import (
    _UNSIGNED_SPEC,
    MirrorMismatch,
    _eval_eng_safe,
    _is_raw_scaling,
    _pack_masked_from_source,
    _pack_scalar,
    _table_effective_bit_mask,
    _unpack_array,
)
from nulz.rom.def_parsing import MAX_STATIC_AXIS_LENGTH
from nulz.rom.scaling import ScalingDef, _compile_callable, _compile_expr

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.rom.models import AxisDef, TableDef


def _raw_scaling_for(storage_type: str | None) -> ScalingDef:
    if storage_type == "float":
        fmt = "0.000"
    elif storage_type == "hex":
        fmt = "hex"
    else:
        fmt = "0"
    return ScalingDef(units="raw", expression="x", to_raw="x", format=fmt, name="raw")


def _resolve_scaling_selector(
    selector: int | str | ScalingDef,
    available: tuple[ScalingDef, ...],
    storage_type: str | None,
    *,
    owner_name: str,
    kind_label: str,
) -> ScalingDef:
    if isinstance(selector, ScalingDef):
        _compile_expr(selector.expression)
        _compile_expr(selector.to_raw)
        return selector
    if isinstance(selector, int) and not isinstance(selector, bool):
        if not (0 <= selector < len(available)):
            raise IndexError(
                f"{kind_label} index {selector} out of range for {owner_name!r} "
                f"({len(available)} available)"
            )
        return available[selector]
    if isinstance(selector, str):
        target = selector.strip().lower()
        if target == "raw":
            found = next((item for item in available if _is_raw_scaling(item)), None)
            return found if found is not None else _raw_scaling_for(storage_type)
        found = next(
            (
                item
                for item in available
                if item.units.strip().lower() == target
                or (item.name and item.name.strip().lower() == target)
            ),
            None,
        )
        if found is None:
            raise KeyError(f"unknown {kind_label} {selector!r} for {owner_name!r}")
        return found
    raise TypeError(f"unsupported scaling selector type: {type(selector).__name__}")


def _check_table_mirrors(
    buf: bytes | bytearray,
    mv: memoryview,
    tbl: TableDef,
) -> list[MirrorMismatch]:
    if not tbl.mirrors:
        return []
    byte_len = tbl.byte_length
    p_start = tbl.address
    p_end = p_start + byte_len
    if p_start < 0 or p_end > len(buf):
        return []
    mismatches: list[MirrorMismatch] = []
    eff_mask = _table_effective_bit_mask(tbl)
    for m_addr in tbl.mirrors:
        m_end = m_addr + byte_len
        if m_addr < 0 or m_end > len(buf):
            continue
        if eff_mask is not None:
            total = tbl.rows * tbl.cols
            p_vals = _unpack_array(buf, p_start, total, tbl.storage_type, tbl.endian, eff_mask)
            m_vals = _unpack_array(buf, m_addr, total, tbl.storage_type, tbl.endian, eff_mask)
            diff_cells = sum(1 for a, b in zip(p_vals, m_vals, strict=True) if a != b)
            if diff_cells:
                mismatches.append(
                    MirrorMismatch(
                        table_id=tbl.id,
                        table_name=tbl.name,
                        target="table",
                        primary_address=p_start,
                        mirror_address=m_addr,
                        differing_bytes=diff_cells * tbl.element_width,
                        total_bytes=byte_len,
                    )
                )
        elif mv[p_start:p_end] != mv[m_addr:m_end]:
            diff = sum(
                1 for a, b in zip(mv[p_start:p_end], mv[m_addr:m_end], strict=True) if a != b
            )
            mismatches.append(
                MirrorMismatch(
                    table_id=tbl.id,
                    table_name=tbl.name,
                    target="table",
                    primary_address=p_start,
                    mirror_address=m_addr,
                    differing_bytes=diff,
                    total_bytes=byte_len,
                )
            )
    return mismatches


def _check_axis_mirrors(
    buf: bytes | bytearray,
    mv: memoryview,
    tbl: TableDef,
    axis_key: Literal["x_axis", "y_axis"],
    ax: AxisDef | None,
) -> list[MirrorMismatch]:
    if ax is None or not ax.is_editable or ax.address is None or not ax.mirrors:
        return []
    ax_len = ax.byte_length
    p_start = ax.address
    p_end = p_start + ax_len
    if p_start < 0 or p_end > len(buf):
        return []
    mismatches: list[MirrorMismatch] = []
    for m_addr in ax.mirrors:
        m_end = m_addr + ax_len
        if m_addr < 0 or m_end > len(buf):
            continue
        if mv[p_start:p_end] != mv[m_addr:m_end]:
            diff = sum(
                1 for a, b in zip(mv[p_start:p_end], mv[m_addr:m_end], strict=True) if a != b
            )
            mismatches.append(
                MirrorMismatch(
                    table_id=tbl.id,
                    table_name=tbl.name,
                    target=axis_key,
                    primary_address=p_start,
                    mirror_address=m_addr,
                    differing_bytes=diff,
                    total_bytes=ax_len,
                )
            )
    return mismatches


def _check_mirror_parity_for_tables(
    buf: bytes | bytearray, tables: Sequence[TableDef]
) -> list[MirrorMismatch]:
    mismatches: list[MirrorMismatch] = []
    mv = memoryview(buf)
    for tbl in tables:
        mismatches.extend(_check_table_mirrors(buf, mv, tbl))
        mismatches.extend(_check_axis_mirrors(buf, mv, tbl, "x_axis", tbl.x_axis))
        mismatches.extend(_check_axis_mirrors(buf, mv, tbl, "y_axis", tbl.y_axis))
    return mismatches


def _stage_mirror_resync_edits(
    working: bytearray,
    mismatches: Sequence[MirrorMismatch],
    table_lookup: dict[str, TableDef],
) -> tuple[dict[int, bytes], int]:
    staged = bytearray(working)
    touched_ranges: list[tuple[int, int]] = []
    synced_regions = 0
    for item in mismatches:
        tbl = table_lookup[item.table_id]
        eff_mask = _table_effective_bit_mask(tbl) if item.target == "table" else None
        if eff_mask is not None:
            total = tbl.rows * tbl.cols
            width = tbl.element_width
            for idx in range(total):
                p_off = item.primary_address + idx * width
                m_off = item.mirror_address + idx * width
                packed = _pack_masked_from_source(
                    staged, m_off, staged, p_off, width, tbl.endian, eff_mask
                )
                staged[m_off : m_off + width] = packed
            touched_ranges.append((item.mirror_address, item.mirror_address + total * width))
        else:
            primary_bytes = bytes(
                staged[item.primary_address : item.primary_address + item.total_bytes]
            )
            staged[item.mirror_address : item.mirror_address + item.total_bytes] = primary_bytes
            touched_ranges.append((item.mirror_address, item.mirror_address + item.total_bytes))
        synced_regions += 1
    edits: dict[int, bytes] = {}
    for start, end in touched_ranges:
        for pos in range(start, end):
            if staged[pos] != working[pos]:
                edits[pos] = bytes([staged[pos]])
    return edits, synced_regions


def _read_matrix_values(
    buf: bytes | bytearray, tbl: TableDef, scaling: ScalingDef
) -> list[list[float]]:
    total = tbl.rows * tbl.cols
    raws = _unpack_array(buf, tbl.address, total, tbl.storage_type, tbl.endian, tbl.bit_mask)
    expr = scaling.expression
    if expr == "x" or not expr:
        engs = [float(v) for v in raws]
    else:
        fn = _compile_callable(expr)
        engs = [_eval_eng_safe(fn, v) for v in raws]
    rows = tbl.rows
    cols = tbl.cols
    if tbl.swap_xy or tbl.flip_x or tbl.flip_y:
        return [[engs[tbl.storage_index(r, c)] for c in range(cols)] for r in range(rows)]
    return [engs[r * cols : (r + 1) * cols] for r in range(rows)]


def _read_axis_def_values(
    buf: bytes | bytearray | None,
    ax: AxisDef,
    scaling: ScalingDef | None,
) -> list[float | str]:
    if ax.kind == "static":
        if ax.static_values is not None:
            return list(ax.static_values)
        if ax.length > MAX_STATIC_AXIS_LENGTH:
            raise ValueError(
                f"static axis {ax.name!r} length {ax.length} exceeds limit {MAX_STATIC_AXIS_LENGTH}"
            )
        return [float(i) for i in range(ax.length)]
    if ax.address is None or ax.storage_type is None or buf is None:
        if ax.length > MAX_STATIC_AXIS_LENGTH:
            raise ValueError(
                f"axis {ax.name!r} length {ax.length} exceeds limit {MAX_STATIC_AXIS_LENGTH}"
            )
        return [float(i) for i in range(ax.length)]
    raws = _unpack_array(buf, ax.address, ax.length, ax.storage_type, ax.endian)
    active = scaling or ax.scaling
    expr = active.expression
    if expr == "x" or not expr:
        return [float(v) for v in raws]
    fn = _compile_callable(expr)
    return [_eval_eng_safe(fn, v) for v in raws]


def _read_switch_state_from_buf(buf: bytes | bytearray, tbl: TableDef) -> tuple[str | None, bytes]:
    if tbl.is_multi_segment_switch and tbl.states is not None:
        seg_chunks: list[bytes] = []
        for addr, seg_len in tbl.switch_regions:
            if addr < 0 or addr + seg_len > len(buf):
                raise IndexError(
                    f"switch {tbl.name!r} segment at 0x{addr:X} out of bounds "
                    f"for buffer ({len(buf)} bytes)"
                )
            seg_chunks.append(bytes(buf[addr : addr + seg_len]))
        raw = b"".join(seg_chunks)
        for st in tbl.states:
            if st.is_multi_segment and all(
                bytes(buf[addr : addr + len(seg_data)]) == seg_data
                for addr, seg_data in st.segments
            ):
                return st.name, raw
        return None, raw
    if tbl.address < 0 or tbl.address + tbl.byte_length > len(buf):
        raise IndexError(
            f"switch {tbl.name!r} at 0x{tbl.address:X} out of bounds for buffer ({len(buf)} bytes)"
        )
    raw = bytes(buf[tbl.address : tbl.address + tbl.byte_length])
    if tbl.states is not None:
        for st in tbl.states:
            if st.data == raw:
                return st.name, raw
    return None, raw


def _read_bitwise_state_from_buf(buf: bytes | bytearray, tbl: TableDef) -> dict[str, bool]:
    if tbl.storage_type in ("float", "bloblist"):
        raise ValueError(
            f"BitwiseSwitch {tbl.name!r} does not support storage_type {tbl.storage_type!r}"
        )
    width = tbl.element_width
    max_bits = width * 8
    u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
    unpacked: dict[int, int] = {}
    if not tbl.is_multi_address_bitwise:
        if tbl.address < 0 or tbl.address + width > len(buf):
            raise IndexError(
                f"BitwiseSwitch {tbl.name!r} at 0x{tbl.address:X} out of bounds "
                f"for buffer ({len(buf)} bytes)"
            )
        unpacked[tbl.address] = int(struct.unpack_from(u_fmt, buf, tbl.address)[0])
    result: dict[str, bool] = {}
    for bit in tbl.bits or ():
        if not (0 <= bit.position < max_bits):
            raise ValueError(
                f"bit {bit.name!r} position {bit.position} out of range 0..{max_bits - 1}"
            )
        addr = bit.address if bit.address is not None else tbl.address
        raw_u = unpacked.get(addr)
        if raw_u is None:
            if addr < 0 or addr + width > len(buf):
                raise IndexError(
                    f"BitwiseSwitch {tbl.name!r} bit {bit.name!r} at 0x{addr:X} out of bounds "
                    f"for buffer ({len(buf)} bytes)"
                )
            raw_u = int(struct.unpack_from(u_fmt, buf, addr)[0])
            unpacked[addr] = raw_u
        result[bit.name] = bool((raw_u >> bit.position) & 1)
    return result


def _build_switch_edits(working: bytearray, tbl: TableDef, state_name: str) -> dict[int, bytes]:
    if not tbl.is_switch or tbl.states is None or not tbl.states:
        raise ValueError(f"table {tbl.name!r} is not a Switch")
    target_state = next((st for st in tbl.states if st.name == state_name), None)
    if target_state is None:
        raise KeyError(f"unknown switch state {state_name!r} for {tbl.name!r}")
    if not target_state.is_multi_segment:
        if len(target_state.data) != tbl.byte_length:
            raise ValueError(
                f"switch state {state_name!r} length {len(target_state.data)} != {tbl.byte_length}"
            )
        return dict.fromkeys(tbl.all_addresses, target_state.data)

    edits: dict[int, bytes] = {}
    covered: list[tuple[int, int]] = []
    for addr, seg_data in target_state.segments:
        seg_len = len(seg_data)
        if seg_len <= 0:
            raise ValueError(
                f"switch {tbl.name!r} state {state_name!r} has empty segment at 0x{addr:X}"
            )
        seg_end = addr + seg_len
        if addr < 0 or seg_end > len(working):
            raise IndexError(
                f"switch {tbl.name!r} segment [0x{addr:X}, 0x{seg_end:X}) "
                f"out of bounds for ROM image ({len(working)} bytes)"
            )
        for prev_start, prev_end in covered:
            if addr < prev_end and prev_start < seg_end:
                raise ValueError(
                    f"switch {tbl.name!r} state {state_name!r} has overlapping segments "
                    f"[0x{addr:X}, 0x{seg_end:X}) and [0x{prev_start:X}, 0x{prev_end:X})"
                )
        covered.append((addr, seg_end))
        edits[addr] = seg_data
    return edits


def _collect_bitwise_addr_updates(
    tbl: TableDef, bit_updates: dict[str, bool], max_bits: int
) -> dict[int, tuple[int, int, list[tuple[int, bool]]]]:
    bit_map = {b.name: b for b in (tbl.bits or ())}
    by_addr: dict[int, tuple[int, int, list[tuple[int, bool]]]] = {}
    for bit_name, enabled in bit_updates.items():
        target = bit_map.get(bit_name)
        if target is None:
            raise KeyError(f"unknown bit {bit_name!r} for {tbl.name!r}")
        if not (0 <= target.position < max_bits):
            raise ValueError(
                f"bit {bit_name!r} position {target.position} out of range 0..{max_bits - 1}"
            )
        addr = target.address if target.address is not None else tbl.address
        set_mask, clear_mask, positions = by_addr.get(addr, (0, 0, []))
        bit_mask = 1 << target.position
        if enabled:
            set_mask |= bit_mask
        else:
            clear_mask |= bit_mask
        positions.append((target.position, enabled))
        by_addr[addr] = (set_mask, clear_mask, positions)
    return by_addr


def _build_bitwise_bits_edits(
    working: bytearray,
    tbl: TableDef,
    bit_updates: dict[str, bool],
) -> tuple[dict[int, bytes], int]:
    if not tbl.is_bitwise or tbl.bits is None or not tbl.bits:
        raise ValueError(f"table {tbl.name!r} is not a BitwiseSwitch")
    if tbl.storage_type in ("float", "bloblist"):
        raise ValueError(
            f"BitwiseSwitch {tbl.name!r} does not support storage_type {tbl.storage_type!r}"
        )
    if not bit_updates:
        return {}, 0
    width = tbl.element_width
    max_bits = width * 8
    by_addr = _collect_bitwise_addr_updates(tbl, bit_updates, max_bits)

    word_mask = (1 << max_bits) - 1
    u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
    edits: dict[int, bytes] = {}
    changed_coords: set[tuple[int, int]] = set()
    multi_addr = tbl.is_multi_address_bitwise
    for base_addr, (set_mask, clear_mask, positions) in by_addr.items():
        target_addrs = (base_addr,) if multi_addr else tbl.all_addresses
        for addr in target_addrs:
            if addr < 0 or addr + width > len(working):
                raise IndexError(
                    f"BitwiseSwitch {tbl.name!r} at 0x{addr:X} out of bounds "
                    f"for ROM ({len(working)} bytes)"
                )
            cur_u = int(struct.unpack_from(u_fmt, working, addr)[0])
            for pos, en in positions:
                if bool((cur_u >> pos) & 1) != bool(en):
                    changed_coords.add((base_addr, pos))
            updated_u = ((cur_u | set_mask) & ~clear_mask) & word_mask
            edits[addr] = struct.pack(u_fmt, updated_u)
    return edits, len(changed_coords)


def _pack_axis_updates(
    working: bytearray,
    ax: AxisDef,
    updates: dict[int, float],
    scaling: ScalingDef,
    *,
    flipped: bool,
) -> tuple[dict[int, bytes], bool]:
    if ax.storage_type is None:
        raise ValueError(f"axis {ax.name!r} has no storage type")
    width = ax.element_width
    edits: dict[int, bytes] = {}
    changed = False
    for idx, eng_val in updates.items():
        if not (0 <= idx < ax.length):
            raise IndexError(f"axis index {idx} out of range 0..{ax.length - 1}")
        storage_idx = (ax.length - 1 - idx) if flipped else idx
        raw_val = scaling.eng_to_raw(float(eng_val))
        for base_addr in ax.all_addresses:
            offset = base_addr + storage_idx * width
            packed = _pack_scalar(working, offset, ax.storage_type, ax.endian, raw_val)
            if bytes(working[offset : offset + len(packed)]) != packed:
                changed = True
            edits[offset] = packed
    return edits, changed


def _build_revert_switch_or_whole_edits(
    working: bytearray, stock_bytes: bytes, tbl: TableDef, eff_mask: int | None
) -> dict[int, bytes]:
    edits: dict[int, bytes] = {}
    if tbl.is_multi_segment_switch:
        for addr, seg_len in tbl.switch_regions:
            if addr < 0 or addr + seg_len > len(stock_bytes):
                raise IndexError(
                    f"switch segment range [0x{addr:X}, 0x{addr + seg_len:X}) "
                    "out of bounds for stock image"
                )
            edits[addr] = stock_bytes[addr : addr + seg_len]
        return edits
    if tbl.is_multi_address_bitwise:
        width = tbl.element_width
        for addr, mask in tbl.bitwise_address_masks:
            if addr < 0 or addr + width > len(stock_bytes):
                raise IndexError(
                    f"bitwise range [0x{addr:X}, 0x{addr + width:X}) out of bounds for stock image"
                )
            edits[addr] = _pack_masked_from_source(
                working, addr, stock_bytes, addr, width, tbl.endian, mask
            )
        return edits
    byte_len = tbl.byte_length
    for addr in tbl.all_addresses:
        if addr < 0 or addr + byte_len > len(stock_bytes):
            raise IndexError(
                f"table range [0x{addr:X}, 0x{addr + byte_len:X}) out of bounds for stock image"
            )
        if eff_mask is not None:
            edits[addr] = _pack_masked_from_source(
                working, addr, stock_bytes, addr, tbl.element_width, tbl.endian, eff_mask
            )
        else:
            edits[addr] = stock_bytes[addr : addr + byte_len]
    return edits


def _build_revert_cells_edits(
    working: bytearray,
    stock_bytes: bytes,
    tbl: TableDef,
    cell_list: Sequence[tuple[int, int]],
    cell_offset_fn: Callable[[TableDef, int, int, int], int],
) -> dict[int, bytes]:
    eff_mask = _table_effective_bit_mask(tbl)
    if (
        tbl.is_multi_segment_switch
        or tbl.is_switch
        or tbl.is_bitwise
        or tbl.storage_type == "bloblist"
    ):
        return _build_revert_switch_or_whole_edits(working, stock_bytes, tbl, eff_mask)
    edits: dict[int, bytes] = {}
    width = tbl.element_width
    for row, col in cell_list:
        for base_addr in tbl.all_addresses:
            offset = cell_offset_fn(tbl, row, col, base_addr)
            if offset < 0 or offset + width > len(stock_bytes):
                raise IndexError(
                    f"cell range [0x{offset:X}, 0x{offset + width:X}) out of bounds for stock image"
                )
            if eff_mask is not None:
                edits[offset] = _pack_masked_from_source(
                    working, offset, stock_bytes, offset, width, tbl.endian, eff_mask
                )
            else:
                edits[offset] = stock_bytes[offset : offset + width]
    return edits


def _read_table_raw_bytes_from_buf(buf: bytes | bytearray, tbl: TableDef) -> bytes:
    if tbl.is_multi_segment_switch:
        chunks: list[bytes] = []
        for addr, seg_len in tbl.switch_regions:
            if addr < 0 or addr + seg_len > len(buf):
                raise IndexError(
                    f"switch segment range [0x{addr:X}, 0x{addr + seg_len:X}) "
                    f"out of bounds for buffer of length {len(buf)}"
                )
            chunks.append(bytes(buf[addr : addr + seg_len]))
        return b"".join(chunks)
    if tbl.is_multi_address_bitwise:
        chunks = []
        for addr, seg_len in tbl.bitwise_regions:
            if addr < 0 or addr + seg_len > len(buf):
                raise IndexError(
                    f"bitwise range [0x{addr:X}, 0x{addr + seg_len:X}) "
                    f"out of bounds for buffer of length {len(buf)}"
                )
            chunks.append(bytes(buf[addr : addr + seg_len]))
        return b"".join(chunks)
    byte_len = tbl.byte_length
    if tbl.address < 0 or tbl.address + byte_len > len(buf):
        raise IndexError(
            f"table range [0x{tbl.address:X}, 0x{tbl.address + byte_len:X}) "
            f"out of bounds for buffer of length {len(buf)}"
        )
    return bytes(buf[tbl.address : tbl.address + byte_len])
