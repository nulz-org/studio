"""Classify ROM transactions into non-PII analytics ``(widget_type, op, cells_count)``."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nulz.rom.codec import ByteChange, Transaction
    from nulz.rom.models import AxisDef, TableDef

_LABEL_OP_PREFIXES: tuple[tuple[str, str], ...] = (
    ("undo short-term", "undo_short_term"),
    ("revert", "revert"),
    ("resync", "resync_mirrors"),
    ("math", "math"),
    ("fill", "fill"),
    ("nudge", "nudge"),
    ("interpolate x", "axis_edit"),
    ("interpolate y", "axis_edit"),
    ("interpolate", "interpolate"),
    ("extrapolate", "extrapolate"),
    ("smooth", "smooth"),
    ("paste", "paste"),
    ("3d surface drag", "surface_drag"),
    ("2d curve drag", "curve_drag"),
    ("edit x axis", "axis_edit"),
    ("edit y axis", "axis_edit"),
    ("edit axis", "axis_edit"),
    ("toggle ", "bitwise"),
    ("update ", "bitwise"),
    ("set ", "switch"),
    ("copy ", "copy_table"),
)


def classify_widget_type(table: TableDef | None) -> str:
    """Return closed widget category for ``table``."""
    if table is None:
        return "rom"
    if table.is_3d:
        return "rom3d"
    if table.is_2d:
        return "rom2d"
    if table.is_param:
        return "romparams"
    return "rom"


def classify_edit_op(label: str, *, kind: str, explicit_op: str | None = None) -> str:
    """Map a transaction kind/label to a closed non-PII operation category."""
    if kind in {"undo", "redo"}:
        return kind
    if explicit_op is not None and bool(explicit_op):
        return explicit_op
    low = (label or "").strip().lower()
    for prefix, op in _LABEL_OP_PREFIXES:
        if low.startswith(prefix):
            return op
    return "cell_edit"


def _count_range_elements(
    changes: tuple[ByteChange, ...],
    base_addr: int,
    byte_length: int,
    width: int,
) -> int:
    if width <= 0 or byte_length <= 0:
        return 0
    end_addr = base_addr + byte_length
    touched: set[int] = set()
    for ch in changes:
        lo = max(ch.offset, base_addr)
        hi = min(ch.offset + len(ch.after), end_addr)
        if hi <= lo:
            continue
        first_idx = (lo - base_addr) // width
        last_idx = (hi - 1 - base_addr) // width
        touched.update(range(first_idx, last_idx + 1))
    return len(touched)


def _count_axis_points(changes: tuple[ByteChange, ...], axis: AxisDef | None) -> int:
    if axis is None or axis.address is None or axis.element_width <= 0:
        return 0
    return _count_range_elements(changes, axis.address, axis.byte_length, axis.element_width)


def _count_bitwise_bits(changes: tuple[ByteChange, ...], table: TableDef) -> int:
    width = table.element_width
    if width <= 0:
        return 1
    bits_changed = 0
    endian = "little" if table.endian == "little" else "big"
    for addr, mask in table.bitwise_address_masks:
        end_addr = addr + width
        before_word = bytearray(width)
        after_word = bytearray(width)
        touched = False
        for ch in changes:
            lo = max(ch.offset, addr)
            hi = min(ch.offset + len(ch.after), end_addr)
            if hi <= lo:
                continue
            touched = True
            for pos in range(lo, hi):
                rel_ch = pos - ch.offset
                rel_w = pos - addr
                before_word[rel_w] = ch.before[rel_ch]
                after_word[rel_w] = ch.after[rel_ch]
        if touched:
            diff = (int.from_bytes(before_word, endian) ^ int.from_bytes(after_word, endian)) & mask
            bits_changed += diff.bit_count()
    return max(1, bits_changed)


def count_edited_cells(
    changes: tuple[ByteChange, ...],
    table: TableDef | None,
    *,
    explicit_cells: int | None = None,
) -> int:
    """Count primary cells/bits/axis points modified by ``changes`` without mirror double-count."""
    if explicit_cells is not None and explicit_cells > 0:
        return int(explicit_cells)
    if not changes or table is None:
        return max(1, len(changes))
    if table.is_switch or table.storage_type == "bloblist":
        return 1
    if table.is_bitwise:
        return _count_bitwise_bits(changes, table)
    total = (
        _count_range_elements(changes, table.address, table.byte_length, table.element_width)
        + _count_axis_points(changes, table.x_axis)
        + _count_axis_points(changes, table.y_axis)
    )
    return total if total > 0 else max(1, len(changes))


def classify_rom_edit(
    tx: Transaction,
    kind: str,
    table: TableDef | None,
    *,
    explicit_op: str | None = None,
    explicit_cells: int | None = None,
) -> tuple[str, str, int]:
    """Return ``(widget_type, op, cells_count)`` for ``record_rom_table_edit``."""
    widget_type = classify_widget_type(table)
    op = classify_edit_op(tx.label, kind=kind, explicit_op=explicit_op)
    cells_count = count_edited_cells(tx.changes, table, explicit_cells=explicit_cells)
    return widget_type, op, cells_count


__all__ = [
    "classify_edit_op",
    "classify_rom_edit",
    "classify_widget_type",
    "count_edited_cells",
]
