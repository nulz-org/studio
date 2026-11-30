"""Transactional binary ROM image session, cell/axis I/O, undo/redo, and export."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import struct
import tempfile
from typing import Iterable, Literal

from tools.can_dashboard.rom.checksums import (
    ChecksumReport,
    recalculate_checksums as recalc_rom_checksums,
    verify_checksums as verify_rom_checksums,
)
from tools.can_dashboard.rom.defs import (
    AxisDef,
    RomDefinition,
    RomDefinitionPack,
    ScalingDef,
    TableDef,
)

MAX_UNDO_HISTORY = 200

_STRUCT_SPEC: dict[tuple[str, str], tuple[str, int, int]] = {
    ("uint8", "big"): (">B", 0, 0xFF),
    ("uint8", "little"): ("<B", 0, 0xFF),
    ("int8", "big"): (">b", -0x80, 0x7F),
    ("int8", "little"): ("<b", -0x80, 0x7F),
    ("uint16", "big"): (">H", 0, 0xFFFF),
    ("uint16", "little"): ("<H", 0, 0xFFFF),
    ("int16", "big"): (">h", -0x8000, 0x7FFF),
    ("int16", "little"): ("<h", -0x8000, 0x7FFF),
    ("uint32", "big"): (">I", 0, 0xFFFFFFFF),
    ("uint32", "little"): ("<I", 0, 0xFFFFFFFF),
    ("int32", "big"): (">i", -0x80000000, 0x7FFFFFFF),
    ("int32", "little"): ("<i", -0x80000000, 0x7FFFFFFF),
}

ImageSource = Literal["current", "stock", "compare"]


@dataclass(frozen=True)
class ByteChange:
    """One contiguous byte-range change recorded in a transaction."""

    offset: int
    before: bytes
    after: bytes


@dataclass(frozen=True)
class Transaction:
    """One atomic user edit affecting one or more byte ranges."""

    label: str
    table_id: str | None
    changes: tuple[ByteChange, ...]


def _unpack_scalar(
    buf: bytes | bytearray,
    offset: int,
    storage_type: str,
    endian: str,
    bit_mask: int | None = None,
) -> int:
    fmt, _lo, _hi = _STRUCT_SPEC[(storage_type, endian)]
    width = struct.calcsize(fmt)
    raw = struct.unpack_from(fmt, buf, offset)[0]
    if bit_mask is not None:
        return int(raw) & bit_mask
    return int(raw)


def _pack_scalar(
    existing_buf: bytes | bytearray,
    offset: int,
    storage_type: str,
    endian: str,
    value: float,
    bit_mask: int | None = None,
) -> bytes:
    fmt, lo, hi = _STRUCT_SPEC[(storage_type, endian)]
    rounded = int(round(value))
    if bit_mask is not None:
        existing_raw = int(struct.unpack_from(fmt, existing_buf, offset)[0])
        clamped = max(0, min(bit_mask, rounded))
        combined = (existing_raw & ~bit_mask) | (clamped & bit_mask)
        return struct.pack(fmt, combined)
    clamped = max(lo, min(hi, rounded))
    return struct.pack(fmt, clamped)


def _merge_byte_edits(
    buf: bytearray, edits: dict[int, bytes]
) -> tuple[ByteChange, ...]:
    """Collapse per-offset edits into sorted non-overlapping ByteChange records."""
    byte_map: dict[int, int] = {}
    for offset, payload in edits.items():
        for idx, b in enumerate(payload):
            pos = offset + idx
            if 0 <= pos < len(buf) and buf[pos] != b:
                byte_map[pos] = b
    if not byte_map:
        return ()
    offsets = sorted(byte_map)
    changes: list[ByteChange] = []
    run_start = offsets[0]
    run_after = bytearray([byte_map[run_start]])
    prev = run_start
    for pos in offsets[1:]:
        if pos == prev + 1:
            run_after.append(byte_map[pos])
        else:
            before = bytes(buf[run_start : run_start + len(run_after)])
            changes.append(ByteChange(run_start, before, bytes(run_after)))
            run_start = pos
            run_after = bytearray([byte_map[pos]])
        prev = pos
    before = bytes(buf[run_start : run_start + len(run_after)])
    changes.append(ByteChange(run_start, before, bytes(run_after)))
    return tuple(changes)


class RomSession:
    """Offline calibration editing session bound to one ROM image and definition."""

    def __init__(
        self,
        definition: RomDefinition,
        image_bytes: bytes,
        *,
        source_path: Path | None = None,
        warnings: Iterable[str] = (),
    ) -> None:
        self.definition = definition
        self.stock_bytes = bytes(image_bytes)
        self.working = bytearray(image_bytes)
        self.source_path = Path(source_path) if source_path is not None else None
        self.compare_bytes: bytes | None = None
        self.compare_path: Path | None = None
        self.warnings: list[str] = list(warnings)

        self._undo_stack: list[Transaction] = []
        self._redo_stack: list[Transaction] = []
        # Per-table baseline byte snapshots for "Undo Short Term Changes".
        self._short_term: dict[str, bytes] = {}
        self._table_index: dict[str, TableDef] = {
            table.id: table for table in definition.tables
        }

    @classmethod
    def open_image(
        cls,
        image_path: Path | str,
        pack: RomDefinitionPack,
        *,
        definition: RomDefinition | None = None,
    ) -> RomSession:
        path = Path(image_path)
        data = path.read_bytes()
        warnings: list[str] = []
        matched = pack.match_image(data)
        if definition is None:
            if matched is None:
                # Best-effort fallback: look for ASCII ID string at any known address.
                for candidate in pack.roms:
                    addr = candidate.rom_id.internal_id_address
                    needle = candidate.rom_id.internal_id_string.encode("ascii")
                    if addr + len(needle) <= len(data) and data[addr : addr + len(needle)] == needle:
                        matched = candidate
                        warnings.append(
                            f"Image size {len(data)} bytes differs from expected "
                            f"{candidate.rom_id.file_size} bytes for {candidate.rom_id.xmlid}"
                        )
                        break
            if matched is None:
                raise ValueError(
                    f"Could not auto-detect ROM identity for {path.name} "
                    f"({len(data)} bytes) in definition pack ({len(pack.roms)} ROMs)"
                )
            chosen = matched
        else:
            chosen = definition
            if not chosen.match_image(data):
                addr = chosen.rom_id.internal_id_address
                needle = chosen.rom_id.internal_id_string
                actual = ""
                if addr + len(needle) <= len(data):
                    actual = data[addr : addr + len(needle)].decode("ascii", errors="replace")
                warnings.append(
                    f"ROM ID mismatch: selected {chosen.rom_id.xmlid} "
                    f"(expects {needle!r} at 0x{addr:X}, size {chosen.rom_id.file_size}), "
                    f"image has {actual!r} (size {len(data)})"
                )
        return cls(chosen, data, source_path=path, warnings=warnings)

    def load_compare(self, compare_path: Path | str) -> list[str]:
        path = Path(compare_path)
        data = path.read_bytes()
        notes: list[str] = []
        if len(data) != len(self.stock_bytes):
            notes.append(
                f"Compare image size {len(data)} differs from primary {len(self.stock_bytes)}"
            )
        if not self.definition.match_image(data):
            notes.append(
                f"Compare image {path.name} does not match primary ROM ID "
                f"{self.definition.rom_id.xmlid}"
            )
        self.compare_bytes = data
        self.compare_path = path
        return notes

    def clear_compare(self) -> None:
        self.compare_bytes = None
        self.compare_path = None

    def table(self, table_id: str) -> TableDef:
        tbl = self._table_index.get(table_id)
        if tbl is None:
            raise KeyError(f"unknown table_id: {table_id!r}")
        return tbl

    def _buffer(self, source: ImageSource) -> bytes | bytearray:
        if source == "current":
            return self.working
        if source == "stock":
            return self.stock_bytes
        if source == "compare":
            if self.compare_bytes is None:
                raise ValueError("no compare image is loaded")
            return self.compare_bytes
        raise ValueError(f"unknown source: {source!r}")

    def _cell_offset(self, tbl: TableDef, row: int, col: int) -> int:
        if not (0 <= row < tbl.rows and 0 <= col < tbl.cols):
            raise IndexError(
                f"cell ({row}, {col}) out of bounds for {tbl.name} ({tbl.rows}x{tbl.cols})"
            )
        return tbl.address + (row * tbl.cols + col) * tbl.element_width

    def read_cell_raw(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> int:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        offset = self._cell_offset(tbl, row, col)
        return _unpack_scalar(buf, offset, tbl.storage_type, tbl.endian, tbl.bit_mask)

    def read_cell(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> float:
        tbl = self.table(table_id)
        raw = self.read_cell_raw(table_id, row, col, source=source)
        scaling = tbl.scaling or ScalingDef()
        return scaling.raw_to_eng(raw)

    def read_table_matrix(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> list[list[float]]:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        scaling = tbl.scaling or ScalingDef()
        width = tbl.element_width
        matrix: list[list[float]] = []
        for r in range(tbl.rows):
            row_vals: list[float] = []
            base = tbl.address + r * tbl.cols * width
            for c in range(tbl.cols):
                raw = _unpack_scalar(
                    buf, base + c * width, tbl.storage_type, tbl.endian, tbl.bit_mask
                )
                row_vals.append(scaling.raw_to_eng(raw))
            matrix.append(row_vals)
        return matrix

    def read_axis_values(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        *,
        source: ImageSource = "current",
    ) -> list[float | str]:
        tbl = self.table(table_id)
        ax = tbl.x_axis if axis == "x" else tbl.y_axis
        if ax is None:
            length = tbl.cols if axis == "x" else tbl.rows
            return [float(i) for i in range(length)]
        return self.read_axis_def(ax, source=source)

    def read_axis_def(
        self, ax: AxisDef, *, source: ImageSource = "current"
    ) -> list[float | str]:
        if ax.kind == "static":
            if ax.static_values is not None:
                return list(ax.static_values)
            return [float(i) for i in range(ax.length)]
        if ax.address is None or ax.storage_type is None:
            return [float(i) for i in range(ax.length)]
        buf = self._buffer(source)
        width = ax.element_width
        out: list[float | str] = []
        for idx in range(ax.length):
            raw = _unpack_scalar(
                buf, ax.address + idx * width, ax.storage_type, ax.endian
            )
            out.append(ax.scaling.raw_to_eng(raw))
        return out

    def read_switch_state(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> tuple[str | None, bytes]:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        raw = bytes(buf[tbl.address : tbl.address + tbl.byte_length])
        if tbl.states:
            for st in tbl.states:
                if st.data == raw:
                    return st.name, raw
        return None, raw

    def read_bitwise_state(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> dict[str, bool]:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        raw = _unpack_scalar(buf, tbl.address, tbl.storage_type, tbl.endian)
        result: dict[str, bool] = {}
        for bit in tbl.bits or ():
            result[bit.name] = bool((raw >> bit.position) & 1)
        return result

    def _commit(
        self,
        edits: dict[int, bytes],
        *,
        label: str,
        table_id: str | None = None,
    ) -> bool:
        changes = _merge_byte_edits(self.working, edits)
        if not changes:
            return False
        if table_id is not None and table_id not in self._short_term:
            self.capture_short_term_baseline(table_id)
        for ch in changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
        self._undo_stack.append(Transaction(label=label, table_id=table_id, changes=changes))
        if len(self._undo_stack) > MAX_UNDO_HISTORY:
            del self._undo_stack[: len(self._undo_stack) - MAX_UNDO_HISTORY]
        self._redo_stack.clear()
        return True

    def capture_short_term_baseline(self, table_id: str) -> None:
        """Snapshot current table bytes as the baseline for Undo Short Term Changes."""
        tbl = self.table(table_id)
        self._short_term[table_id] = bytes(
            self.working[tbl.address : tbl.address + tbl.byte_length]
        )

    def write_table_cells(
        self,
        table_id: str,
        updates: dict[tuple[int, int], float],
        *,
        label: str = "Edit cells",
    ) -> bool:
        tbl = self.table(table_id)
        scaling = tbl.scaling or ScalingDef()
        edits: dict[int, bytes] = {}
        for (row, col), eng_val in updates.items():
            offset = self._cell_offset(tbl, row, col)
            raw_val = scaling.eng_to_raw(float(eng_val))
            edits[offset] = _pack_scalar(
                self.working,
                offset,
                tbl.storage_type,
                tbl.endian,
                raw_val,
                tbl.bit_mask,
            )
        return self._commit(edits, label=label, table_id=table_id)

    def write_axis_values(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        updates: dict[int, float],
        *,
        label: str = "Edit axis",
    ) -> bool:
        tbl = self.table(table_id)
        ax = tbl.x_axis if axis == "x" else tbl.y_axis
        if ax is None or not ax.is_editable or ax.address is None or ax.storage_type is None:
            raise ValueError(f"table {tbl.name!r} {axis}-axis is not editable in ROM")
        width = ax.element_width
        edits: dict[int, bytes] = {}
        for idx, eng_val in updates.items():
            if not (0 <= idx < ax.length):
                raise IndexError(f"axis index {idx} out of range 0..{ax.length - 1}")
            offset = ax.address + idx * width
            raw_val = ax.scaling.eng_to_raw(float(eng_val))
            edits[offset] = _pack_scalar(
                self.working, offset, ax.storage_type, ax.endian, raw_val
            )
        return self._commit(edits, label=label, table_id=table_id)

    def write_switch_state(self, table_id: str, state_name: str) -> bool:
        tbl = self.table(table_id)
        if not tbl.is_switch or not tbl.states:
            raise ValueError(f"table {tbl.name!r} is not a Switch")
        for st in tbl.states:
            if st.name == state_name:
                if len(st.data) != tbl.byte_length:
                    raise ValueError(
                        f"switch state {state_name!r} length {len(st.data)} != {tbl.byte_length}"
                    )
                return self._commit(
                    {tbl.address: st.data},
                    label=f"Set {tbl.name} = {state_name}",
                    table_id=table_id,
                )
        raise KeyError(f"unknown switch state {state_name!r} for {tbl.name!r}")

    def write_bitwise_bit(
        self, table_id: str, bit_name: str, enabled: bool
    ) -> bool:
        tbl = self.table(table_id)
        if not tbl.is_bitwise or not tbl.bits:
            raise ValueError(f"table {tbl.name!r} is not a BitwiseSwitch")
        target = None
        for bit in tbl.bits:
            if bit.name == bit_name:
                target = bit
                break
        if target is None:
            raise KeyError(f"unknown bit {bit_name!r} for {tbl.name!r}")
        cur = _unpack_scalar(self.working, tbl.address, tbl.storage_type, tbl.endian)
        mask = 1 << target.position
        updated = (cur | mask) if enabled else (cur & ~mask)
        packed = _pack_scalar(
            self.working, tbl.address, tbl.storage_type, tbl.endian, float(updated)
        )
        return self._commit(
            {tbl.address: packed},
            label=f"Toggle {bit_name} = {'ON' if enabled else 'OFF'}",
            table_id=table_id,
        )

    @property
    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    @property
    def undo_depth(self) -> int:
        return len(self._undo_stack)

    @property
    def redo_depth(self) -> int:
        return len(self._redo_stack)

    def undo(self) -> Transaction | None:
        if not self._undo_stack:
            return None
        tx = self._undo_stack.pop()
        for ch in reversed(tx.changes):
            self.working[ch.offset : ch.offset + len(ch.before)] = ch.before
        self._redo_stack.append(tx)
        return tx

    def redo(self) -> Transaction | None:
        if not self._redo_stack:
            return None
        tx = self._redo_stack.pop()
        for ch in tx.changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
        self._undo_stack.append(tx)
        return tx

    def undo_short_term(self, table_id: str) -> bool:
        """Revert table bytes to the per-table short-term baseline."""
        tbl = self.table(table_id)
        baseline = self._short_term.get(table_id)
        if baseline is None:
            return False
        return self._commit(
            {tbl.address: baseline},
            label=f"Undo short-term changes ({tbl.name})",
            table_id=table_id,
        )

    def revert_selection(
        self, table_id: str, cells: Iterable[tuple[int, int]]
    ) -> bool:
        tbl = self.table(table_id)
        edits: dict[int, bytes] = {}
        width = tbl.element_width
        for row, col in cells:
            offset = self._cell_offset(tbl, row, col)
            if tbl.bit_mask is not None:
                stock_masked = _unpack_scalar(
                    self.stock_bytes,
                    offset,
                    tbl.storage_type,
                    tbl.endian,
                    tbl.bit_mask,
                )
                edits[offset] = _pack_scalar(
                    self.working,
                    offset,
                    tbl.storage_type,
                    tbl.endian,
                    float(stock_masked),
                    tbl.bit_mask,
                )
            else:
                edits[offset] = self.stock_bytes[offset : offset + width]
        return self._commit(edits, label="Revert selection to stock", table_id=table_id)

    def revert_table(self, table_id: str) -> bool:
        tbl = self.table(table_id)
        if tbl.bit_mask is not None:
            all_cells = [(r, c) for r in range(tbl.rows) for c in range(tbl.cols)]
            return self.revert_selection(table_id, all_cells)
        stock_slice = self.stock_bytes[tbl.address : tbl.address + tbl.byte_length]
        return self._commit(
            {tbl.address: stock_slice},
            label=f"Revert {tbl.name} to stock",
            table_id=table_id,
        )

    def revert_all(self) -> bool:
        edits: dict[int, bytes] = {}
        for pos in range(len(self.working)):
            if self.working[pos] != self.stock_bytes[pos]:
                edits[pos] = bytes([self.stock_bytes[pos]])
        return self._commit(edits, label="Revert all changes to stock", table_id=None)

    def modified_cells(self, table_id: str) -> set[tuple[int, int]]:
        tbl = self.table(table_id)
        if tbl.is_switch:
            cur = self.working[tbl.address : tbl.address + tbl.byte_length]
            stk = self.stock_bytes[tbl.address : tbl.address + tbl.byte_length]
            return {(0, 0)} if bytes(cur) != stk else set()
        if tbl.is_bitwise:
            cur_raw = _unpack_scalar(self.working, tbl.address, tbl.storage_type, tbl.endian)
            stk_raw = _unpack_scalar(self.stock_bytes, tbl.address, tbl.storage_type, tbl.endian)
            return {(0, 0)} if cur_raw != stk_raw else set()
        changed: set[tuple[int, int]] = set()
        width = tbl.element_width
        for r in range(tbl.rows):
            base = tbl.address + r * tbl.cols * width
            for c in range(tbl.cols):
                off = base + c * width
                cur_val = _unpack_scalar(
                    self.working, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                )
                stk_val = _unpack_scalar(
                    self.stock_bytes, off, tbl.storage_type, tbl.endian, tbl.bit_mask
                )
                if cur_val != stk_val:
                    changed.add((r, c))
        return changed

    def is_table_modified(self, table_id: str) -> bool:
        return bool(self.modified_cells(table_id))

    def modified_table_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for tbl in self.definition.tables:
            n = len(self.modified_cells(tbl.id))
            if n > 0:
                counts[tbl.id] = n
        return counts

    def total_modified_cells(self) -> int:
        return sum(self.modified_table_counts().values())

    def modified_byte_count(self) -> int:
        return sum(
            1
            for a, b in zip(self.working, self.stock_bytes)
            if a != b
        )

    def verify_checksums(self, *, source: ImageSource = "current") -> ChecksumReport | None:
        layout = self.definition.checksum_layout
        if layout is None:
            return None
        return verify_rom_checksums(self._buffer(source), layout)

    def export_bytes(self, *, recalculate_checksums: bool = True) -> bytes:
        raw = bytes(self.working)
        layout = self.definition.checksum_layout
        if recalculate_checksums and layout is not None:
            return recalc_rom_checksums(raw, layout)
        return raw

    def export_file(
        self, output_path: Path | str, *, recalculate_checksums: bool = True
    ) -> Path:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = self.export_bytes(recalculate_checksums=recalculate_checksums)
        with tempfile.NamedTemporaryFile(
            prefix=dest.name + ".",
            suffix=".tmp",
            dir=dest.parent,
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return dest
