"""Transactional binary ROM image session, cell/axis I/O, undo/redo, and export."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import stat
import struct
import tempfile
from typing import Callable, Iterable, Literal

from nulz.rom.checksums import (
    ChecksumProvider,
    ChecksumReport,
    recalculate_checksums as recalc_rom_checksums,
    resolve_checksum_provider,
    verify_checksums as verify_rom_checksums,
)
from nulz.rom.defs import (
    MAX_STATIC_AXIS_LENGTH,
    STORAGE_WIDTHS,
    AxisDef,
    RomDefinition,
    RomDefinitionPack,
    ScalingDef,
    TableDef,
    _compile_expr,
    parse_hex_bytes,
    safe_read_file_bytes,
)

def _norm_unit(scaling: ScalingDef) -> str:
    return (scaling.units or "").strip().casefold()


def _is_raw_scaling(scaling: ScalingDef) -> bool:
    if (scaling.expression or "").strip().lower() not in ("", "x"):
        return False
    unit = _norm_unit(scaling)
    if unit == "raw":
        return True
    return unit == "" and (scaling.name or "").strip().casefold() == "raw"


def match_compatible_scaling(
    available: tuple[ScalingDef, ...],
    current: ScalingDef,
    target: ScalingDef,
) -> ScalingDef | None:
    """Resolve a scaling from ``available``/``current`` whose units match ``target``.

    Returns ``None`` if no compatible scaling exists (e.g., ``psi`` vs ``kPa`` without
    a matching scaling, ``0.0%`` vs non-percent-scaled ``%``, or ``raw`` vs an
    engineering-unit scaling).
    """
    target_unit = _norm_unit(target)
    cur_unit = _norm_unit(current)
    target_raw = _is_raw_scaling(target)
    cur_raw = _is_raw_scaling(current)
    target_pct = target.is_percent_scaled

    if target_raw:
        if cur_raw:
            return current
        for cand in available:
            if _is_raw_scaling(cand):
                return cand
        return None

    if target_unit == "":
        if cur_unit == "" and not cur_raw and current.is_percent_scaled == target_pct:
            return current
        for cand in available:
            if (
                _norm_unit(cand) == ""
                and not _is_raw_scaling(cand)
                and cand.is_percent_scaled == target_pct
            ):
                return cand
        return None

    if cur_unit == target_unit and not cur_raw and current.is_percent_scaled == target_pct:
        return current
    for cand in available:
        if (
            _norm_unit(cand) == target_unit
            and not _is_raw_scaling(cand)
            and cand.is_percent_scaled == target_pct
        ):
            return cand
    return None


def match_table_in_definition(
    source_tbl: TableDef, target_def: RomDefinition
) -> TableDef | None:
    """Match ``source_tbl`` in ``target_def`` prioritizing exact ID/category before bare name."""
    by_id = target_def.table_by_id(source_tbl.id)
    if by_id is not None and by_id.name.casefold() == source_tbl.name.casefold():
        return by_id
    src_cat = (source_tbl.category or "").strip().casefold()
    for cand in target_def.tables:
        if (
            cand.name == source_tbl.name
            and (cand.category or "").strip().casefold() == src_cat
            and cand.type == source_tbl.type
        ):
            return cand
    for cand in target_def.tables:
        if (
            cand.name == source_tbl.name
            and (cand.category or "").strip().casefold() == src_cat
        ):
            return cand
    for cand in target_def.tables:
        if cand.name == source_tbl.name and cand.type == source_tbl.type:
            return cand
    for cand in target_def.tables:
        if cand.name == source_tbl.name:
            return cand
    cf = source_tbl.name.casefold()
    for cand in target_def.tables:
        if cand.name.casefold() == cf and cand.type == source_tbl.type:
            return cand
    for cand in target_def.tables:
        if cand.name.casefold() == cf:
            return cand
    return None


MAX_UNDO_HISTORY = 200
MAX_ROM_IMAGE_BYTES = 64 * 1024 * 1024
_FLOAT32_MAX = 3.4028234663852886e38

_STRUCT_SPEC: dict[tuple[str, str], tuple[str, float, float]] = {
    ("uint8", "big"): (">B", 0, 0xFF),
    ("uint8", "little"): ("<B", 0, 0xFF),
    ("hex", "big"): (">B", 0, 0xFF),
    ("hex", "little"): ("<B", 0, 0xFF),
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
    ("float", "big"): (">f", -_FLOAT32_MAX, _FLOAT32_MAX),
    ("float", "little"): ("<f", -_FLOAT32_MAX, _FLOAT32_MAX),
}

_STRUCT_OBJ: dict[tuple[str, str], struct.Struct] = {
    key: struct.Struct(spec[0]) for key, spec in _STRUCT_SPEC.items()
}

_RAW_EQ_CODE: dict[int, str] = {1: "B", 2: "H", 4: "I"}


def _eval_eng_safe(fn: Callable[[float], float], raw_val: int | float) -> float:
    try:
        return float(fn(float(raw_val)))
    except (ZeroDivisionError, ValueError, OverflowError):
        return math.nan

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


TransactionListener = Callable[[Transaction, str], None]


@dataclass(frozen=True)
class MirrorMismatch:
    """One diverged synchronized mirror region detected in a ROM buffer."""

    table_id: str
    table_name: str
    target: Literal["table", "x_axis", "y_axis"]
    primary_address: int
    mirror_address: int
    differing_bytes: int
    total_bytes: int

    def describe(self) -> str:
        scope = (
            "table"
            if self.target == "table"
            else ("X axis" if self.target == "x_axis" else "Y axis")
        )
        return (
            f"{self.table_name} ({scope}): primary 0x{self.primary_address:05X} != "
            f"mirror 0x{self.mirror_address:05X} ({self.differing_bytes}/{self.total_bytes} bytes differ)"
        )


class MirrorParityError(ValueError):
    """Raised when exporting a ROM image whose synchronized mirrors are diverged."""

    def __init__(self, mismatches: Iterable[MirrorMismatch]) -> None:
        self.mismatches: tuple[MirrorMismatch, ...] = tuple(mismatches)
        lines = [
            f"Cannot export ROM: {len(self.mismatches)} synchronized mirror region(s) are out of sync:"
        ]
        lines.extend(f"  - {item.describe()}" for item in self.mismatches[:8])
        if len(self.mismatches) > 8:
            lines.append(f"  ... and {len(self.mismatches) - 8} more")
        super().__init__("\n".join(lines))


_UNSIGNED_SPEC: dict[tuple[int, str], str] = {
    (1, "big"): ">B",
    (1, "little"): "<B",
    (2, "big"): ">H",
    (2, "little"): "<H",
    (4, "big"): ">I",
    (4, "little"): "<I",
}


def _unpack_scalar(
    buf: bytes | bytearray,
    offset: int,
    storage_type: str,
    endian: str,
    bit_mask: int | None = None,
) -> int | float:
    if storage_type == "bloblist":
        raise ValueError("bloblist storage only supports raw/Switch byte access")
    width = STORAGE_WIDTHS[storage_type]
    if offset < 0 or offset + width > len(buf):
        raise IndexError(
            f"offset 0x{offset:X} out of bounds for buffer of length {len(buf)}"
        )
    raw = _STRUCT_OBJ[(storage_type, endian)].unpack_from(buf, offset)[0]
    if storage_type == "float":
        if bit_mask is not None:
            raise ValueError("bit_mask is not supported on float storage")
        return float(raw)
    if bit_mask is not None:
        eff_mask = bit_mask & ((1 << (width * 8)) - 1)
        return int(raw) & eff_mask
    return int(raw)


def _unpack_array(
    buf: bytes | bytearray,
    offset: int,
    count: int,
    storage_type: str,
    endian: str,
    bit_mask: int | None = None,
) -> tuple[int | float, ...]:
    if storage_type == "bloblist":
        raise ValueError("bloblist storage only supports raw/Switch byte access")
    width = STORAGE_WIDTHS[storage_type]
    if offset < 0 or count < 0 or offset + count * width > len(buf):
        raise IndexError(
            f"array range [0x{offset:X}, 0x{offset + count * width:X}) "
            f"out of bounds for buffer of length {len(buf)}"
        )
    fmt, _lo, _hi = _STRUCT_SPEC[(storage_type, endian)]
    endian_ch, code = fmt[0], fmt[1]
    raws = struct.unpack_from(f"{endian_ch}{count}{code}", buf, offset)
    if storage_type == "float":
        if bit_mask is not None:
            raise ValueError("bit_mask is not supported on float storage")
        return raws
    if bit_mask is not None:
        eff_mask = bit_mask & ((1 << (width * 8)) - 1)
        return tuple(int(v) & eff_mask for v in raws)
    return raws


def _pack_scalar(
    existing_buf: bytes | bytearray,
    offset: int,
    storage_type: str,
    endian: str,
    value: float,
    bit_mask: int | None = None,
) -> bytes:
    if storage_type == "bloblist":
        raise ValueError("bloblist storage only supports raw/Switch byte access")
    width = STORAGE_WIDTHS[storage_type]
    if offset < 0 or offset + width > len(existing_buf):
        raise IndexError(
            f"offset 0x{offset:X} out of bounds for buffer of length {len(existing_buf)}"
        )
    fmt, lo, hi = _STRUCT_SPEC[(storage_type, endian)]
    if storage_type == "float":
        if bit_mask is not None:
            raise ValueError("bit_mask is not supported on float storage")
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"cannot pack non-finite float value: {value!r}")
        clamped_f = max(lo, min(hi, fv))
        return struct.pack(fmt, clamped_f)
    if not math.isfinite(float(value)):
        raise ValueError(f"cannot pack non-finite value: {value!r}")
    rounded = int(round(value))
    if bit_mask is not None:
        word_mask = (1 << (width * 8)) - 1
        eff_mask = bit_mask & word_mask
        u_fmt = _UNSIGNED_SPEC[(width, endian)]
        existing_u = int(struct.unpack_from(u_fmt, existing_buf, offset)[0])
        clamped = max(0, min(eff_mask, rounded))
        combined = ((existing_u & ~eff_mask) | (clamped & eff_mask)) & word_mask
        return struct.pack(u_fmt, combined)
    clamped = max(int(lo), min(int(hi), rounded))
    return struct.pack(fmt, clamped)


def _table_effective_bit_mask(tbl: TableDef) -> int | None:
    """Return the bit mask owned by ``tbl`` for masked tables or BitwiseSwitch tables."""
    if tbl.is_bitwise and tbl.storage_type not in ("float", "bloblist"):
        width = tbl.element_width
        word_mask = (1 << (width * 8)) - 1
        owned = 0
        for b in (tbl.bits or ()):
            if 0 <= b.position < width * 8:
                owned |= 1 << b.position
        return owned & word_mask
    if (
        tbl.bit_mask is not None
        and not tbl.is_switch
        and not tbl.is_bitwise
        and tbl.storage_type not in ("float", "bloblist")
    ):
        width = tbl.element_width
        return tbl.bit_mask & ((1 << (width * 8)) - 1)
    return None


def _pack_masked_from_source(
    dest_buf: bytes | bytearray,
    dest_off: int,
    src_buf: bytes | bytearray,
    src_off: int,
    width: int,
    endian: str,
    eff_mask: int,
) -> bytes:
    """Copy only ``eff_mask`` bits from ``src_buf[src_off]`` into ``dest_buf[dest_off]``."""
    if dest_off < 0 or dest_off + width > len(dest_buf):
        raise IndexError(
            f"offset 0x{dest_off:X} out of bounds for buffer of length {len(dest_buf)}"
        )
    if src_off < 0 or src_off + width > len(src_buf):
        raise IndexError(
            f"offset 0x{src_off:X} out of bounds for buffer of length {len(src_buf)}"
        )
    u_fmt = _UNSIGNED_SPEC[(width, endian)]
    word_mask = (1 << (width * 8)) - 1
    mask = eff_mask & word_mask
    src_u = int(struct.unpack_from(u_fmt, src_buf, src_off)[0])
    dst_u = int(struct.unpack_from(u_fmt, dest_buf, dest_off)[0])
    combined = ((dst_u & ~mask) | (src_u & mask)) & word_mask
    return struct.pack(u_fmt, combined)


def _merge_byte_edits(
    buf: bytearray, edits: dict[int, bytes]
) -> tuple[ByteChange, ...]:
    """Collapse per-offset edits into sorted non-overlapping ByteChange records."""
    byte_map: dict[int, int] = {}
    buf_len = len(buf)
    for offset, payload in edits.items():
        if offset < 0 or offset + len(payload) > buf_len:
            raise IndexError(
                f"edit range [0x{offset:X}, 0x{offset + len(payload):X}) "
                f"out of bounds for ROM image of {buf_len} bytes"
            )
        for idx, b in enumerate(payload):
            pos = offset + idx
            if buf[pos] != b:
                byte_map[pos] = b
            else:
                byte_map.pop(pos, None)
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
        checksum_registry=None,
    ) -> None:
        self.definition = definition
        self.stock_bytes = bytes(image_bytes)
        self._saved_bytes = bytes(image_bytes)
        self.working = bytearray(image_bytes)
        self.source_path = Path(source_path) if source_path is not None else None
        self.compare_bytes: bytes | None = None
        self.compare_path: Path | None = None
        self.compare_session: RomSession | None = None
        self.compare_label: str = ""
        self.warnings: list[str] = list(warnings)
        self._explicit_checksum_registry = checksum_registry is not None
        self.checksum_provider: ChecksumProvider | None = resolve_checksum_provider(
            definition, registry=checksum_registry
        )
        if self.checksum_provider is None:
            self.warnings.append(
                f"No checksum provider registered for {definition.rom_id.xmlid}; "
                "manual-override mode (checksums will not be verified or recalculated on save/export)."
            )

        self._undo_stack: list[Transaction] = []
        self._redo_stack: list[Transaction] = []
        self._synced_checksum_offsets: set[int] = set()
        # Per-table baseline byte snapshots for "Undo Short Term Changes" (primary + mirrors).
        self._short_term: dict[str, dict[int, bytes]] = {}
        self._table_index: dict[str, TableDef] = {
            table.id: table for table in definition.tables
        }
        self._revision: int = 0
        self._matrix_cache: dict[tuple[str, ImageSource], tuple[tuple[float, ...], ...]] = {}
        self._axis_cache: dict[tuple[str, str, ImageSource], tuple[float | str, ...]] = {}
        self._modified_cells_cache: dict[str, frozenset[tuple[int, int]]] = {}
        self._modified_counts_cache: dict[str, int] | None = None
        self._active_table_scalings: dict[str, ScalingDef] = {}
        self._active_axis_scalings: dict[tuple[str, str], ScalingDef] = {}
        self._transaction_listeners: list[TransactionListener] = []

        for mismatch in self.check_mirror_parity(source="current"):
            self.warnings.append(f"Mirrored copy mismatch: {mismatch.describe()}")

    @property
    def revision(self) -> int:
        """Monotonic counter incremented on every edit, undo, redo, or compare change."""
        return self._revision

    @property
    def is_dirty(self) -> bool:
        """True when working image bytes differ from the last opened or saved snapshot."""
        return bytes(self.working) != self._saved_bytes

    @property
    def has_compare(self) -> bool:
        """True when either a raw compare image or a cross-ROM compare session is attached."""
        return self.compare_bytes is not None or self.compare_session is not None

    @property
    def has_checksum_provider(self) -> bool:
        return self.checksum_provider is not None

    def checksum_provider_info(self) -> tuple[str, str] | None:
        if self.checksum_provider is None:
            return None
        return (self.checksum_provider.provider_id, self.checksum_provider.display_name)

    def checksum_offsets(self) -> frozenset[int]:
        """Return every ROM byte offset occupied by checksum fields or save-synced checksums."""
        offsets: set[int] = set(self._synced_checksum_offsets)
        layout = self.definition.checksum_layout
        if layout is not None:
            for domain in layout.sum16_domains:
                offsets.update(range(domain.field, domain.field + 2))
            for domain in layout.runtime32_domains:
                offsets.update(range(domain.sum_field, domain.sum_field + 4))
                offsets.update(range(domain.xor_field, domain.xor_field + 4))
        for cs in self.definition.xml_checksums:
            width = 2 if "16" in (cs.type or "").lower() else 4
            if cs.sum_loc is not None and cs.sum_loc >= 0:
                offsets.update(range(cs.sum_loc, cs.sum_loc + width))
            if cs.xor_loc is not None and cs.xor_loc >= 0:
                offsets.update(range(cs.xor_loc, cs.xor_loc + width))
        return frozenset(offsets)

    def add_transaction_listener(self, listener: TransactionListener) -> None:
        """Subscribe to committed, undone, and redone ``Transaction`` events."""
        if listener not in self._transaction_listeners:
            self._transaction_listeners.append(listener)

    def remove_transaction_listener(self, listener: TransactionListener) -> None:
        """Unsubscribe a previously registered ``TransactionListener``."""
        try:
            self._transaction_listeners.remove(listener)
        except ValueError:
            pass

    def _notify_transaction_listeners(self, tx: Transaction, kind: str) -> None:
        for listener in tuple(self._transaction_listeners):
            listener(tx, kind)

    def _bump_revision(self, *, clear_compare_only: bool = False) -> None:
        self._revision += 1
        if clear_compare_only:
            for key in [k for k in self._matrix_cache if k[1] == "compare"]:
                del self._matrix_cache[key]
            for key in [k for k in self._axis_cache if k[2] == "compare"]:
                del self._axis_cache[key]
            return
        self._matrix_cache.clear()
        self._axis_cache.clear()
        self._modified_cells_cache.clear()
        self._modified_counts_cache = None

    def has_short_term_baseline(self, table_id: str) -> bool:
        return table_id in self._short_term

    @classmethod
    def open_image(
        cls,
        image_path: Path | str,
        pack: RomDefinitionPack,
        *,
        definition: RomDefinition | None = None,
        checksum_registry=None,
    ) -> RomSession:
        path = Path(image_path)
        data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
        warnings: list[str] = []
        matched = pack.match_image(data)
        if definition is None:
            if matched is None:
                # Best-effort fallback: look for ID string at any known address.
                for candidate in pack.roms:
                    needle: bytes | None = None
                    if candidate.rom_id.internal_id_hex:
                        try:
                            needle = parse_hex_bytes(
                                candidate.rom_id.internal_id_hex,
                                strict_single_token=True,
                            )
                        except ValueError:
                            continue
                    elif candidate.rom_id.internal_id_string:
                        try:
                            needle = candidate.rom_id.internal_id_string.encode("latin-1")
                        except UnicodeEncodeError:
                            continue
                    if not needle:
                        continue
                    addr = candidate.rom_id.internal_id_address
                    if (
                        addr >= 0
                        and addr + len(needle) <= len(data)
                        and data[addr : addr + len(needle)] == needle
                    ):
                        matched = candidate
                        if candidate.rom_id.file_size > 0 and len(data) != candidate.rom_id.file_size:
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
                actual = ""
                if chosen.rom_id.internal_id_hex:
                    needle_str = chosen.rom_id.internal_id_hex
                    try:
                        expected_bytes = parse_hex_bytes(
                            needle_str, strict_single_token=True
                        )
                    except ValueError:
                        expected_bytes = b""
                    if expected_bytes and addr >= 0 and addr + len(expected_bytes) <= len(data):
                        actual = data[addr : addr + len(expected_bytes)].hex().upper()
                else:
                    needle_str = chosen.rom_id.internal_id_string
                    if needle_str and addr >= 0 and addr + len(needle_str) <= len(data):
                        actual = data[addr : addr + len(needle_str)].decode("ascii", errors="replace")
                warnings.append(
                    f"ROM ID mismatch: selected {chosen.rom_id.xmlid} "
                    f"(expects {needle_str!r} at 0x{addr:X}, size {chosen.rom_id.file_size}), "
                    f"image has {actual!r} (size {len(data)})"
                )
        return cls(
            chosen,
            data,
            source_path=path,
            warnings=warnings,
            checksum_registry=checksum_registry,
        )

    def load_compare(self, compare_path: Path | str) -> list[str]:
        path = Path(compare_path)
        data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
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
        self.compare_session = None
        self.compare_label = path.name
        self._bump_revision(clear_compare_only=True)
        return notes

    def set_compare_session(
        self, other: RomSession | None, *, label: str = ""
    ) -> None:
        """Attach another open ``RomSession`` for cross-ROM comparison by table name."""
        if other is self:
            raise ValueError("Cannot compare a ROM session against itself.")
        if other is None:
            self.clear_compare()
            return
        self.compare_session = other
        self.compare_bytes = None
        self.compare_path = other.source_path
        self.compare_label = (
            label.strip()
            or (other.source_path.name if other.source_path else other.definition.rom_id.xmlid)
        )
        self._bump_revision(clear_compare_only=True)

    def find_compare_table(
        self, table_id: str
    ) -> tuple[RomSession, TableDef] | None:
        """Locate the matching table in ``compare_session`` (ID/category/type/name priority)."""
        other = self.compare_session
        if other is None:
            return None
        tbl = self.table(table_id)
        matched = match_table_in_definition(tbl, other.definition)
        if matched is not None:
            return (other, matched)
        return None

    def clear_compare(self) -> None:
        self.compare_bytes = None
        self.compare_path = None
        self.compare_session = None
        self.compare_label = ""
        self._bump_revision(clear_compare_only=True)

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

    def active_scaling(self, table_id: str) -> ScalingDef:
        """Return the currently active unit scaling for ``table_id``."""
        selected = self._active_table_scalings.get(table_id)
        if selected is not None:
            return selected
        tbl = self.table(table_id)
        if tbl.scaling is not None:
            return tbl.scaling
        if tbl.scalings:
            return tbl.scalings[0]
        return ScalingDef()

    @staticmethod
    def _validate_axis_name(axis: str) -> Literal["x", "y"]:
        if axis not in ("x", "y"):
            raise ValueError(f"axis must be 'x' or 'y', got {axis!r}")
        return axis  # type: ignore[return-value]

    @staticmethod
    def _axis_is_flipped(tbl: TableDef, axis: Literal["x", "y"], ax: AxisDef | None) -> bool:
        if ax is not None and ax.kind == "static":
            return bool(ax.flip)
        if axis == "x":
            tbl_flip = (tbl.flip_x or tbl.flip_y) if tbl.type == "2D" else tbl.flip_x
        else:
            tbl_flip = False if tbl.type == "2D" else tbl.flip_y
        ax_flip = bool(ax.flip) if ax is not None else False
        return bool(tbl_flip ^ ax_flip)

    @staticmethod
    def _raw_scaling_for(storage_type: str | None) -> ScalingDef:
        if storage_type == "float":
            fmt = "0.000"
        elif storage_type == "hex":
            fmt = "hex"
        else:
            fmt = "0"
        return ScalingDef(
            units="raw", expression="x", to_raw="x", format=fmt, name="raw"
        )

    def set_table_scaling(
        self, table_id: str, selector: int | str | ScalingDef
    ) -> ScalingDef:
        """Select active display/edit scaling for ``table_id`` (index, unit/name, ``"raw"``, or ``ScalingDef``)."""
        tbl = self.table(table_id)
        chosen: ScalingDef | None = None
        if isinstance(selector, ScalingDef):
            _compile_expr(selector.expression)
            _compile_expr(selector.to_raw)
            chosen = selector
        elif isinstance(selector, int) and not isinstance(selector, bool):
            avail = tbl.available_scalings
            if not (0 <= selector < len(avail)):
                raise IndexError(
                    f"scaling index {selector} out of range for {tbl.name!r} ({len(avail)} available)"
                )
            chosen = avail[selector]
        elif isinstance(selector, str):
            target = selector.strip().lower()
            if target == "raw":
                for item in tbl.available_scalings:
                    if _is_raw_scaling(item):
                        chosen = item
                        break
                if chosen is None:
                    chosen = self._raw_scaling_for(tbl.storage_type)
            else:
                for item in tbl.available_scalings:
                    if item.units.strip().lower() == target or (
                        item.name and item.name.strip().lower() == target
                    ):
                        chosen = item
                        break
            if chosen is None:
                raise KeyError(f"unknown scaling {selector!r} for table {tbl.name!r}")
        else:
            raise TypeError(f"unsupported scaling selector type: {type(selector).__name__}")

        self._active_table_scalings[table_id] = chosen
        for key in [k for k in self._matrix_cache if k[0] == table_id]:
            del self._matrix_cache[key]
        self._revision += 1
        return chosen

    def active_axis_scaling(
        self, table_id: str, axis: Literal["x", "y"]
    ) -> ScalingDef:
        """Return the currently active unit scaling for an axis of ``table_id``."""
        ax_key = self._validate_axis_name(axis)
        selected = self._active_axis_scalings.get((table_id, ax_key))
        if selected is not None:
            return selected
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            return ScalingDef()
        return ax.scaling

    def set_axis_scaling(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        selector: int | str | ScalingDef,
    ) -> ScalingDef:
        """Select active display/edit scaling for an axis of ``table_id``."""
        ax_key = self._validate_axis_name(axis)
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            raise ValueError(f"table {tbl.name!r} has no {ax_key}-axis")
        chosen: ScalingDef | None = None
        if isinstance(selector, ScalingDef):
            _compile_expr(selector.expression)
            _compile_expr(selector.to_raw)
            chosen = selector
        elif isinstance(selector, int) and not isinstance(selector, bool):
            avail = ax.available_scalings
            if not (0 <= selector < len(avail)):
                raise IndexError(
                    f"axis scaling index {selector} out of range for {ax.name!r}"
                )
            chosen = avail[selector]
        elif isinstance(selector, str):
            target = selector.strip().lower()
            if target == "raw":
                for item in ax.available_scalings:
                    if _is_raw_scaling(item):
                        chosen = item
                        break
                if chosen is None:
                    chosen = self._raw_scaling_for(ax.storage_type)
            else:
                for item in ax.available_scalings:
                    if item.units.strip().lower() == target or (
                        item.name and item.name.strip().lower() == target
                    ):
                        chosen = item
                        break
            if chosen is None:
                raise KeyError(f"unknown axis scaling {selector!r} for {ax.name!r}")
        else:
            raise TypeError(f"unsupported scaling selector type: {type(selector).__name__}")

        self._active_axis_scalings[(table_id, ax_key)] = chosen
        for key in [k for k in self._axis_cache if k[0] == table_id and k[1] == ax_key]:
            del self._axis_cache[key]
        self._revision += 1
        return chosen

    def _cell_offset(
        self, tbl: TableDef, row: int, col: int, *, base_address: int | None = None
    ) -> int:
        if not (0 <= row < tbl.rows and 0 <= col < tbl.cols):
            raise IndexError(
                f"cell ({row}, {col}) out of bounds for {tbl.name} ({tbl.rows}x{tbl.cols})"
            )
        base = tbl.address if base_address is None else base_address
        return base + tbl.storage_index(row, col) * tbl.element_width

    def check_mirror_parity(
        self,
        *,
        source: ImageSource = "current",
        table_id: str | None = None,
    ) -> list[MirrorMismatch]:
        """Return every synchronized table or axis mirror whose bytes diverge from primary."""
        buf = self._buffer(source)
        tables = (self.table(table_id),) if table_id is not None else self.definition.tables
        mismatches: list[MirrorMismatch] = []
        mv = memoryview(buf)

        for tbl in tables:
            if tbl.mirrors:
                byte_len = tbl.byte_length
                p_start = tbl.address
                p_end = p_start + byte_len
                if 0 <= p_start and p_end <= len(buf):
                    eff_mask = _table_effective_bit_mask(tbl)
                    for m_addr in tbl.mirrors:
                        m_end = m_addr + byte_len
                        if m_addr < 0 or m_end > len(buf):
                            continue
                        if eff_mask is not None:
                            total = tbl.rows * tbl.cols
                            p_vals = _unpack_array(
                                buf, p_start, total, tbl.storage_type, tbl.endian, eff_mask
                            )
                            m_vals = _unpack_array(
                                buf, m_addr, total, tbl.storage_type, tbl.endian, eff_mask
                            )
                            diff_cells = sum(1 for a, b in zip(p_vals, m_vals) if a != b)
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
                                1 for a, b in zip(mv[p_start:p_end], mv[m_addr:m_end]) if a != b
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

            for axis_key, ax in (("x_axis", tbl.x_axis), ("y_axis", tbl.y_axis)):
                if (
                    ax is None
                    or not ax.is_editable
                    or ax.address is None
                    or not ax.mirrors
                ):
                    continue
                ax_len = ax.byte_length
                p_start = ax.address
                p_end = p_start + ax_len
                if p_start < 0 or p_end > len(buf):
                    continue
                for m_addr in ax.mirrors:
                    m_end = m_addr + ax_len
                    if m_addr < 0 or m_end > len(buf):
                        continue
                    if mv[p_start:p_end] != mv[m_addr:m_end]:
                        diff = sum(
                            1 for a, b in zip(mv[p_start:p_end], mv[m_addr:m_end]) if a != b
                        )
                        mismatches.append(
                            MirrorMismatch(
                                table_id=tbl.id,
                                table_name=tbl.name,
                                target=axis_key,  # type: ignore[arg-type]
                                primary_address=p_start,
                                mirror_address=m_addr,
                                differing_bytes=diff,
                                total_bytes=ax_len,
                            )
                        )
        return mismatches

    def resync_mirrors(self, table_id: str | None = None) -> int:
        """Copy primary bytes into every diverged mirror copy in one atomic transaction."""
        mismatches = self.check_mirror_parity(source="current", table_id=table_id)
        if not mismatches:
            return 0
        staged = bytearray(self.working)
        touched_ranges: list[tuple[int, int]] = []
        synced_regions = 0
        for item in mismatches:
            tbl = self.table(item.table_id)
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
        # Build final edits from staged buffer so overlapping bit-masked mirrors never clobber each other.
        edits: dict[int, bytes] = {}
        for start, end in touched_ranges:
            for pos in range(start, end):
                if staged[pos] != self.working[pos]:
                    edits[pos] = bytes([staged[pos]])
        label = (
            f"Resync mirrors ({self.table(table_id).name})"
            if table_id is not None
            else f"Resync {synced_regions} mirrored region(s)"
        )
        committed = self._commit(
            edits, label=label, table_id=table_id, capture_short_term=False
        )
        return synced_regions if committed else 0

    def read_cell_raw(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> int | float:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        offset = self._cell_offset(tbl, row, col)
        return _unpack_scalar(buf, offset, tbl.storage_type, tbl.endian, tbl.bit_mask)

    def read_cell_bytes(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> bytes:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        offset = self._cell_offset(tbl, row, col)
        width = tbl.element_width
        if offset < 0 or offset + width > len(buf):
            raise IndexError(
                f"cell range [0x{offset:X}, 0x{offset + width:X}) out of bounds for buffer of length {len(buf)}"
            )
        return bytes(buf[offset : offset + width])

    def read_table_raw_bytes(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> bytes:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        if tbl.is_multi_segment_switch:
            chunks: list[bytes] = []
            for addr, seg_len in tbl.switch_regions:
                if addr < 0 or addr + seg_len > len(buf):
                    raise IndexError(
                        f"switch segment range [0x{addr:X}, 0x{addr + seg_len:X}) out of bounds for buffer of length {len(buf)}"
                    )
                chunks.append(bytes(buf[addr : addr + seg_len]))
            return b"".join(chunks)
        byte_len = tbl.byte_length
        if tbl.address < 0 or tbl.address + byte_len > len(buf):
            raise IndexError(
                f"table range [0x{tbl.address:X}, 0x{tbl.address + byte_len:X}) out of bounds for buffer of length {len(buf)}"
            )
        return bytes(buf[tbl.address : tbl.address + byte_len])

    def read_cell(
        self, table_id: str, row: int, col: int, *, source: ImageSource = "current"
    ) -> float:
        raw = self.read_cell_raw(table_id, row, col, source=source)
        scaling = self.active_scaling(table_id)
        try:
            return scaling.raw_to_eng(raw)
        except (ZeroDivisionError, ValueError, OverflowError):
            return math.nan

    def read_table_matrix_cached(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> tuple[tuple[float, ...], ...]:
        """Return a cached immutable engineering-unit matrix for ``table_id``."""
        cache_key = (table_id, source)
        cached = self._matrix_cache.get(cache_key)
        if cached is not None:
            return cached
        tbl = self.table(table_id)
        buf = self._buffer(source)
        scaling = self.active_scaling(table_id)
        total = tbl.rows * tbl.cols
        raws = _unpack_array(
            buf, tbl.address, total, tbl.storage_type, tbl.endian, tbl.bit_mask
        )
        expr = scaling.expression
        if expr == "x" or not expr:
            engs = [float(v) for v in raws]
        else:
            from nulz.rom.defs import _compile_callable

            fn = _compile_callable(expr)
            engs = [_eval_eng_safe(fn, v) for v in raws]
        rows = tbl.rows
        cols = tbl.cols
        if tbl.swap_xy or tbl.flip_x or tbl.flip_y:
            matrix = tuple(
                tuple(engs[tbl.storage_index(r, c)] for c in range(cols))
                for r in range(rows)
            )
        else:
            matrix = tuple(
                tuple(engs[r * cols : (r + 1) * cols]) for r in range(rows)
            )
        self._matrix_cache[cache_key] = matrix
        return matrix

    def read_table_matrix(
        self,
        table_id: str,
        *,
        source: ImageSource = "current",
        scaling: ScalingDef | None = None,
    ) -> list[list[float]]:
        if scaling is None:
            return [
                list(row)
                for row in self.read_table_matrix_cached(table_id, source=source)
            ]
        tbl = self.table(table_id)
        buf = self._buffer(source)
        total = tbl.rows * tbl.cols
        raws = _unpack_array(
            buf, tbl.address, total, tbl.storage_type, tbl.endian, tbl.bit_mask
        )
        expr = scaling.expression
        if expr == "x" or not expr:
            engs = [float(v) for v in raws]
        else:
            from nulz.rom.defs import _compile_callable

            fn = _compile_callable(expr)
            engs = [_eval_eng_safe(fn, v) for v in raws]
        rows = tbl.rows
        cols = tbl.cols
        if tbl.swap_xy or tbl.flip_x or tbl.flip_y:
            return [
                [engs[tbl.storage_index(r, c)] for c in range(cols)]
                for r in range(rows)
            ]
        return [engs[r * cols : (r + 1) * cols] for r in range(rows)]

    def read_axis_values_cached(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        *,
        source: ImageSource = "current",
    ) -> tuple[float | str, ...]:
        """Return cached immutable axis breakpoints for ``table_id``."""
        ax_key = self._validate_axis_name(axis)
        cache_key = (table_id, ax_key, source)
        cached = self._axis_cache.get(cache_key)
        if cached is not None:
            return cached
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            length = tbl.cols if ax_key == "x" else tbl.rows
            vals: list[float | str] = [float(i) for i in range(length)]
        else:
            scaling = self.active_axis_scaling(table_id, ax_key)
            vals = self.read_axis_def(ax, source=source, scaling=scaling)
        if self._axis_is_flipped(tbl, ax_key, ax):
            vals = list(reversed(vals))
        result = tuple(vals)
        self._axis_cache[cache_key] = result
        return result

    def read_axis_values(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        *,
        source: ImageSource = "current",
        scaling: ScalingDef | None = None,
    ) -> list[float | str]:
        if scaling is None:
            return list(self.read_axis_values_cached(table_id, axis, source=source))
        ax_key = self._validate_axis_name(axis)
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None:
            length = tbl.cols if ax_key == "x" else tbl.rows
            vals: list[float | str] = [float(i) for i in range(length)]
        else:
            vals = self.read_axis_def(ax, source=source, scaling=scaling)
        if self._axis_is_flipped(tbl, ax_key, ax):
            vals = list(reversed(vals))
        return vals

    def read_axis_def(
        self,
        ax: AxisDef,
        *,
        source: ImageSource = "current",
        scaling: ScalingDef | None = None,
    ) -> list[float | str]:
        if ax.kind == "static":
            if ax.static_values is not None:
                return list(ax.static_values)
            if ax.length > MAX_STATIC_AXIS_LENGTH:
                raise ValueError(
                    f"static axis {ax.name!r} length {ax.length} exceeds limit {MAX_STATIC_AXIS_LENGTH}"
                )
            return [float(i) for i in range(ax.length)]
        if ax.address is None or ax.storage_type is None:
            if ax.length > MAX_STATIC_AXIS_LENGTH:
                raise ValueError(
                    f"axis {ax.name!r} length {ax.length} exceeds limit {MAX_STATIC_AXIS_LENGTH}"
                )
            return [float(i) for i in range(ax.length)]
        buf = self._buffer(source)
        raws = _unpack_array(buf, ax.address, ax.length, ax.storage_type, ax.endian)
        active = scaling or ax.scaling
        expr = active.expression
        if expr == "x" or not expr:
            return [float(v) for v in raws]
        from nulz.rom.defs import _compile_callable

        fn = _compile_callable(expr)
        return [_eval_eng_safe(fn, v) for v in raws]

    def read_switch_state(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> tuple[str | None, bytes]:
        tbl = self.table(table_id)
        buf = self._buffer(source)
        if tbl.is_multi_segment_switch and tbl.states:
            regions = tbl.switch_regions
            seg_chunks: list[bytes] = []
            for addr, seg_len in regions:
                if addr < 0 or addr + seg_len > len(buf):
                    raise IndexError(
                        f"switch {tbl.name!r} segment at 0x{addr:X} out of bounds for buffer ({len(buf)} bytes)"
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
        if tbl.states:
            for st in tbl.states:
                if st.data == raw:
                    return st.name, raw
        return None, raw

    def read_bitwise_state(
        self, table_id: str, *, source: ImageSource = "current"
    ) -> dict[str, bool]:
        tbl = self.table(table_id)
        if tbl.storage_type in ("float", "bloblist"):
            raise ValueError(
                f"BitwiseSwitch {tbl.name!r} does not support storage_type {tbl.storage_type!r}"
            )
        width = tbl.element_width
        max_bits = width * 8
        buf = self._buffer(source)
        if tbl.address < 0 or tbl.address + width > len(buf):
            raise IndexError(
                f"BitwiseSwitch {tbl.name!r} at 0x{tbl.address:X} out of bounds for buffer ({len(buf)} bytes)"
            )
        u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
        raw_u = int(struct.unpack_from(u_fmt, buf, tbl.address)[0])
        result: dict[str, bool] = {}
        for bit in tbl.bits or ():
            if not (0 <= bit.position < max_bits):
                raise ValueError(
                    f"bit {bit.name!r} position {bit.position} out of range 0..{max_bits - 1}"
                )
            result[bit.name] = bool((raw_u >> bit.position) & 1)
        return result

    def _commit(
        self,
        edits: dict[int, bytes],
        *,
        label: str,
        table_id: str | None = None,
        capture_short_term: bool = True,
    ) -> bool:
        changes = _merge_byte_edits(self.working, edits)
        if not changes:
            return False
        if capture_short_term and table_id is not None and table_id not in self._short_term:
            self.capture_short_term_baseline(table_id)
        for ch in changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
        tx = Transaction(label=label, table_id=table_id, changes=changes)
        self._undo_stack.append(tx)
        if len(self._undo_stack) > MAX_UNDO_HISTORY:
            del self._undo_stack[: len(self._undo_stack) - MAX_UNDO_HISTORY]
        self._redo_stack.clear()
        self._bump_revision()
        self._notify_transaction_listeners(tx, "commit")
        return True

    def capture_short_term_baseline(self, table_id: str) -> None:
        """Snapshot current table bytes (primary + mirrors or switch segments) for Undo Short Term Changes."""
        tbl = self.table(table_id)
        buf_len = len(self.working)
        if tbl.is_multi_segment_switch:
            snap: dict[int, bytes] = {}
            for addr, seg_len in tbl.switch_regions:
                if addr < 0 or addr + seg_len > buf_len:
                    raise IndexError(
                        f"switch {tbl.name!r} segment [0x{addr:X}, 0x{addr + seg_len:X}) "
                        f"out of bounds for ROM image ({buf_len} bytes)"
                    )
                snap[addr] = bytes(self.working[addr : addr + seg_len])
            self._short_term[table_id] = snap
            return
        byte_len = tbl.byte_length
        snap = {}
        for addr in tbl.all_addresses:
            if addr < 0 or addr + byte_len > buf_len:
                raise IndexError(
                    f"table {tbl.name!r} range [0x{addr:X}, 0x{addr + byte_len:X}) "
                    f"out of bounds for ROM image ({buf_len} bytes)"
                )
            snap[addr] = bytes(self.working[addr : addr + byte_len])
        self._short_term[table_id] = snap

    def write_table_cells(
        self,
        table_id: str,
        updates: dict[tuple[int, int], float],
        *,
        label: str = "Edit cells",
    ) -> bool:
        tbl = self.table(table_id)
        if tbl.is_switch or tbl.is_bitwise:
            raise ValueError(
                f"table {tbl.name!r} ({tbl.type}) does not support numeric cell writes; "
                f"use write_switch_state/write_bitwise_bit"
            )
        scaling = self.active_scaling(table_id)
        edits: dict[int, bytes] = {}
        for (row, col), eng_val in updates.items():
            raw_val = scaling.eng_to_raw(float(eng_val))
            for base_addr in tbl.all_addresses:
                offset = self._cell_offset(tbl, row, col, base_address=base_addr)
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
        ax_key = self._validate_axis_name(axis)
        tbl = self.table(table_id)
        ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
        if ax is None or not ax.is_editable or ax.address is None or ax.storage_type is None:
            raise ValueError(f"table {tbl.name!r} {ax_key}-axis is not editable in ROM")
        width = ax.element_width
        flipped = self._axis_is_flipped(tbl, ax_key, ax)
        scaling = self.active_axis_scaling(table_id, ax_key)
        edits: dict[int, bytes] = {}
        for idx, eng_val in updates.items():
            if not (0 <= idx < ax.length):
                raise IndexError(f"axis index {idx} out of range 0..{ax.length - 1}")
            storage_idx = (ax.length - 1 - idx) if flipped else idx
            raw_val = scaling.eng_to_raw(float(eng_val))
            for base_addr in ax.all_addresses:
                offset = base_addr + storage_idx * width
                edits[offset] = _pack_scalar(
                    self.working, offset, ax.storage_type, ax.endian, raw_val
                )
        return self._commit(
            edits, label=label, table_id=table_id, capture_short_term=False
        )

    def write_switch_state(self, table_id: str, state_name: str) -> bool:
        tbl = self.table(table_id)
        if not tbl.is_switch or not tbl.states:
            raise ValueError(f"table {tbl.name!r} is not a Switch")
        for st in tbl.states:
            if st.name == state_name:
                if st.is_multi_segment:
                    edits: dict[int, bytes] = {}
                    covered: list[tuple[int, int]] = []
                    for addr, seg_data in st.segments:
                        seg_len = len(seg_data)
                        if seg_len <= 0:
                            raise ValueError(
                                f"switch {tbl.name!r} state {state_name!r} has empty segment at 0x{addr:X}"
                            )
                        seg_end = addr + seg_len
                        if addr < 0 or seg_end > len(self.working):
                            raise IndexError(
                                f"switch {tbl.name!r} segment [0x{addr:X}, 0x{seg_end:X}) "
                                f"out of bounds for ROM image ({len(self.working)} bytes)"
                            )
                        for prev_start, prev_end in covered:
                            if addr < prev_end and prev_start < seg_end:
                                raise ValueError(
                                    f"switch {tbl.name!r} state {state_name!r} has overlapping segments "
                                    f"[0x{addr:X}, 0x{seg_end:X}) and [0x{prev_start:X}, 0x{prev_end:X})"
                                )
                        covered.append((addr, seg_end))
                        edits[addr] = seg_data
                    return self._commit(
                        edits,
                        label=f"Set {tbl.name} = {state_name}",
                        table_id=table_id,
                    )
                if len(st.data) != tbl.byte_length:
                    raise ValueError(
                        f"switch state {state_name!r} length {len(st.data)} != {tbl.byte_length}"
                    )
                return self._commit(
                    {addr: st.data for addr in tbl.all_addresses},
                    label=f"Set {tbl.name} = {state_name}",
                    table_id=table_id,
                )
        raise KeyError(f"unknown switch state {state_name!r} for {tbl.name!r}")

    def write_table_and_axes(
        self,
        table_id: str,
        cell_updates: dict[tuple[int, int], float],
        axis_updates: dict[Literal["x", "y"], dict[int, float]] | None = None,
        *,
        label: str = "Edit table",
    ) -> tuple[bool, tuple[str, ...]]:
        """Atomically write table cells and optional editable axes in a single Undo transaction."""
        tbl = self.table(table_id)
        if tbl.is_switch or tbl.is_bitwise:
            raise ValueError(
                f"table {tbl.name!r} ({tbl.type}) does not support numeric cell writes"
            )
        edits: dict[int, bytes] = {}
        if cell_updates:
            scaling = self.active_scaling(table_id)
            for (row, col), eng_val in cell_updates.items():
                raw_val = scaling.eng_to_raw(float(eng_val))
                for base_addr in tbl.all_addresses:
                    offset = self._cell_offset(tbl, row, col, base_address=base_addr)
                    edits[offset] = _pack_scalar(
                        self.working,
                        offset,
                        tbl.storage_type,
                        tbl.endian,
                        raw_val,
                        tbl.bit_mask,
                    )
        copied_axes: list[str] = []
        for axis_name, updates in (axis_updates or {}).items():
            if not updates:
                continue
            ax_key = self._validate_axis_name(axis_name)
            ax = tbl.x_axis if ax_key == "x" else tbl.y_axis
            if ax is None or not ax.is_editable or ax.address is None or ax.storage_type is None:
                raise ValueError(f"table {tbl.name!r} {ax_key}-axis is not editable in ROM")
            width = ax.element_width
            flipped = self._axis_is_flipped(tbl, ax_key, ax)
            ax_scaling = self.active_axis_scaling(table_id, ax_key)
            ax_changed = False
            for idx, eng_val in updates.items():
                if not (0 <= idx < ax.length):
                    raise IndexError(f"axis index {idx} out of range 0..{ax.length - 1}")
                storage_idx = (ax.length - 1 - idx) if flipped else idx
                raw_val = ax_scaling.eng_to_raw(float(eng_val))
                for base_addr in ax.all_addresses:
                    offset = base_addr + storage_idx * width
                    packed = _pack_scalar(
                        self.working, offset, ax.storage_type, ax.endian, raw_val
                    )
                    if bytes(self.working[offset : offset + len(packed)]) != packed:
                        ax_changed = True
                    edits[offset] = packed
            if ax_changed:
                copied_axes.append(ax_key)
        changed = self._commit(
            edits, label=label, table_id=table_id, capture_short_term=bool(cell_updates)
        )
        return changed, tuple(copied_axes) if changed else ()

    def write_bitwise_bits(
        self,
        table_id: str,
        bit_updates: dict[str, bool],
        *,
        label: str | None = None,
    ) -> int:
        """Atomically update multiple bits of a ``BitwiseSwitch`` in one Undo transaction."""
        tbl = self.table(table_id)
        if not tbl.is_bitwise or not tbl.bits:
            raise ValueError(f"table {tbl.name!r} is not a BitwiseSwitch")
        if tbl.storage_type in ("float", "bloblist"):
            raise ValueError(
                f"BitwiseSwitch {tbl.name!r} does not support storage_type {tbl.storage_type!r}"
            )
        if not bit_updates:
            return 0
        width = tbl.element_width
        max_bits = width * 8
        bit_map = {b.name: b for b in tbl.bits}
        set_mask = 0
        clear_mask = 0
        positions: list[tuple[int, bool]] = []
        for bit_name, enabled in bit_updates.items():
            target = bit_map.get(bit_name)
            if target is None:
                raise KeyError(f"unknown bit {bit_name!r} for {tbl.name!r}")
            if not (0 <= target.position < max_bits):
                raise ValueError(
                    f"bit {bit_name!r} position {target.position} out of range 0..{max_bits - 1}"
                )
            bit_mask = 1 << target.position
            if enabled:
                set_mask |= bit_mask
            else:
                clear_mask |= bit_mask
            positions.append((target.position, enabled))
        word_mask = (1 << max_bits) - 1
        u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
        edits: dict[int, bytes] = {}
        changed_positions: set[int] = set()
        for addr in tbl.all_addresses:
            if addr < 0 or addr + width > len(self.working):
                raise IndexError(
                    f"BitwiseSwitch {tbl.name!r} at 0x{addr:X} out of bounds for ROM ({len(self.working)} bytes)"
                )
            cur_u = int(struct.unpack_from(u_fmt, self.working, addr)[0])
            for pos, en in positions:
                if bool((cur_u >> pos) & 1) != bool(en):
                    changed_positions.add(pos)
            updated_u = ((cur_u | set_mask) & ~clear_mask) & word_mask
            edits[addr] = struct.pack(u_fmt, updated_u)
        committed = self._commit(
            edits,
            label=label or f"Update {tbl.name} bits",
            table_id=table_id,
        )
        return len(changed_positions) if committed else 0

    def write_bitwise_bit(
        self, table_id: str, bit_name: str, enabled: bool
    ) -> bool:
        tbl = self.table(table_id)
        if not tbl.is_bitwise or not tbl.bits:
            raise ValueError(f"table {tbl.name!r} is not a BitwiseSwitch")
        if tbl.storage_type in ("float", "bloblist"):
            raise ValueError(
                f"BitwiseSwitch {tbl.name!r} does not support storage_type {tbl.storage_type!r}"
            )
        target = None
        for bit in tbl.bits:
            if bit.name == bit_name:
                target = bit
                break
        if target is None:
            raise KeyError(f"unknown bit {bit_name!r} for {tbl.name!r}")
        width = tbl.element_width
        max_bits = width * 8
        if not (0 <= target.position < max_bits):
            raise ValueError(
                f"bit {bit_name!r} position {target.position} out of range 0..{max_bits - 1}"
            )
        word_mask = (1 << max_bits) - 1
        mask = 1 << target.position
        u_fmt = _UNSIGNED_SPEC[(width, tbl.endian)]
        edits: dict[int, bytes] = {}
        for addr in tbl.all_addresses:
            if addr < 0 or addr + width > len(self.working):
                raise IndexError(
                    f"BitwiseSwitch {tbl.name!r} at 0x{addr:X} out of bounds for ROM ({len(self.working)} bytes)"
                )
            cur_u = int(struct.unpack_from(u_fmt, self.working, addr)[0])
            updated_u = ((cur_u | mask) if enabled else (cur_u & ~mask)) & word_mask
            edits[addr] = struct.pack(u_fmt, updated_u)
        return self._commit(
            edits,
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
        self._bump_revision()
        self._notify_transaction_listeners(tx, "undo")
        return tx

    def redo(self) -> Transaction | None:
        if not self._redo_stack:
            return None
        tx = self._redo_stack.pop()
        for ch in tx.changes:
            self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
        self._undo_stack.append(tx)
        self._bump_revision()
        self._notify_transaction_listeners(tx, "redo")
        return tx

    def undo_short_term(self, table_id: str) -> bool:
        """Revert table bytes (primary + mirrors) to the per-table short-term baseline."""
        tbl = self.table(table_id)
        baseline = self._short_term.get(table_id)
        if baseline is None:
            return False
        eff_mask = _table_effective_bit_mask(tbl)
        if eff_mask is not None:
            edits: dict[int, bytes] = {}
            total = tbl.rows * tbl.cols
            width = tbl.element_width
            for base_addr, snap in baseline.items():
                if len(snap) < total * width:
                    continue
                for idx in range(total):
                    off = base_addr + idx * width
                    edits[off] = _pack_masked_from_source(
                        self.working, off, snap, idx * width, width, tbl.endian, eff_mask
                    )
            self._append_stale_checksum_revert_if_stock(edits)
            return self._commit(
                edits,
                label=f"Undo short-term changes ({tbl.name})",
                table_id=table_id,
            )
        edits = dict(baseline)
        self._append_stale_checksum_revert_if_stock(edits)
        return self._commit(
            edits,
            label=f"Undo short-term changes ({tbl.name})",
            table_id=table_id,
        )

    def _append_stale_checksum_revert_if_stock(self, edits: dict[int, bytes]) -> None:
        """Restore save-synced checksum bytes to stock when a revert leaves no other diffs."""
        if not self._synced_checksum_offsets or not edits:
            return
        tmp = bytearray(self.working)
        buf_len = len(tmp)
        for off, data in edits.items():
            if 0 <= off and off + len(data) <= buf_len:
                tmp[off : off + len(data)] = data
        restored: dict[int, bytes] = {}
        for off in self._synced_checksum_offsets:
            if 0 <= off < buf_len and tmp[off] != self.stock_bytes[off]:
                tmp[off] = self.stock_bytes[off]
                restored[off] = bytes([self.stock_bytes[off]])
        if restored and bytes(tmp) == self.stock_bytes:
            for off, val in restored.items():
                edits.setdefault(off, val)

    def revert_selection(
        self, table_id: str, cells: Iterable[tuple[int, int]]
    ) -> bool:
        tbl = self.table(table_id)
        cell_list = list(cells)
        if not cell_list:
            return False
        eff_mask = _table_effective_bit_mask(tbl)
        if tbl.is_multi_segment_switch:
            edits: dict[int, bytes] = {}
            for addr, seg_len in tbl.switch_regions:
                if addr < 0 or addr + seg_len > len(self.stock_bytes):
                    raise IndexError(
                        f"switch segment range [0x{addr:X}, 0x{addr + seg_len:X}) out of bounds for stock image"
                    )
                edits[addr] = self.stock_bytes[addr : addr + seg_len]
            self._append_stale_checksum_revert_if_stock(edits)
            return self._commit(
                edits, label="Revert selection to stock", table_id=table_id
            )
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            edits: dict[int, bytes] = {}
            byte_len = tbl.byte_length
            for addr in tbl.all_addresses:
                if addr < 0 or addr + byte_len > len(self.stock_bytes):
                    raise IndexError(
                        f"table range [0x{addr:X}, 0x{addr + byte_len:X}) out of bounds for stock image"
                    )
                if eff_mask is not None:
                    edits[addr] = _pack_masked_from_source(
                        self.working, addr, self.stock_bytes, addr, tbl.element_width, tbl.endian, eff_mask
                    )
                else:
                    edits[addr] = self.stock_bytes[addr : addr + byte_len]
            self._append_stale_checksum_revert_if_stock(edits)
            return self._commit(
                edits, label="Revert selection to stock", table_id=table_id
            )
        edits = {}
        width = tbl.element_width
        for row, col in cell_list:
            for base_addr in tbl.all_addresses:
                offset = self._cell_offset(tbl, row, col, base_address=base_addr)
                if offset < 0 or offset + width > len(self.stock_bytes):
                    raise IndexError(
                        f"cell range [0x{offset:X}, 0x{offset + width:X}) out of bounds for stock image"
                    )
                if eff_mask is not None:
                    edits[offset] = _pack_masked_from_source(
                        self.working, offset, self.stock_bytes, offset, width, tbl.endian, eff_mask
                    )
                else:
                    edits[offset] = self.stock_bytes[offset : offset + width]
        self._append_stale_checksum_revert_if_stock(edits)
        return self._commit(edits, label="Revert selection to stock", table_id=table_id)

    def revert_table(self, table_id: str) -> bool:
        tbl = self.table(table_id)
        if tbl.is_multi_segment_switch:
            edits: dict[int, bytes] = {}
            for addr, seg_len in tbl.switch_regions:
                if addr < 0 or addr + seg_len > len(self.stock_bytes):
                    raise IndexError(
                        f"switch segment range [0x{addr:X}, 0x{addr + seg_len:X}) out of bounds for stock image"
                    )
                edits[addr] = self.stock_bytes[addr : addr + seg_len]
            self._append_stale_checksum_revert_if_stock(edits)
            return self._commit(
                edits,
                label=f"Revert {tbl.name} to stock",
                table_id=table_id,
            )
        eff_mask = _table_effective_bit_mask(tbl)
        if eff_mask is not None:
            all_cells = [(r, c) for r in range(tbl.rows) for c in range(tbl.cols)]
            return self.revert_selection(table_id, all_cells)
        edits: dict[int, bytes] = {}
        byte_len = tbl.byte_length
        for addr in tbl.all_addresses:
            if addr < 0 or addr + byte_len > len(self.stock_bytes):
                raise IndexError(
                    f"table range [0x{addr:X}, 0x{addr + byte_len:X}) out of bounds for stock image"
                )
            edits[addr] = self.stock_bytes[addr : addr + byte_len]
        self._append_stale_checksum_revert_if_stock(edits)
        return self._commit(
            edits,
            label=f"Revert {tbl.name} to stock",
            table_id=table_id,
        )

    def revert_all(self) -> bool:
        edits: dict[int, bytes] = {}
        for pos in range(len(self.working)):
            if self.working[pos] != self.stock_bytes[pos]:
                edits[pos] = bytes([self.stock_bytes[pos]])
        return self._commit(edits, label="Revert all changes to stock", table_id=None)

    def _modified_cells_cached(self, table_id: str) -> frozenset[tuple[int, int]]:
        cached = self._modified_cells_cache.get(table_id)
        if cached is not None:
            return cached
        tbl = self.table(table_id)
        mv_work = memoryview(self.working)
        mv_stock = memoryview(self.stock_bytes)
        max_len = min(len(self.working), len(self.stock_bytes))
        if tbl.is_multi_segment_switch:
            valid_regions = [
                (addr, seg_len)
                for addr, seg_len in tbl.switch_regions
                if 0 <= addr and addr + seg_len <= max_len
            ]
            is_diff = any(
                mv_work[addr : addr + seg_len] != mv_stock[addr : addr + seg_len]
                for addr, seg_len in valid_regions
            )
            res: frozenset[tuple[int, int]] = frozenset({(0, 0)}) if is_diff else frozenset()
            self._modified_cells_cache[table_id] = res
            return res
        byte_len = tbl.byte_length
        valid_addrs = [
            addr for addr in tbl.all_addresses if 0 <= addr and addr + byte_len <= max_len
        ]
        # Fast zero-copy byte comparison skips unmodified tables (primary + mirrors) in C speed.
        if not valid_addrs or all(
            mv_work[addr : addr + byte_len] == mv_stock[addr : addr + byte_len]
            for addr in valid_addrs
        ):
            empty: frozenset[tuple[int, int]] = frozenset()
            self._modified_cells_cache[table_id] = empty
            return empty
        eff_mask = _table_effective_bit_mask(tbl)
        if tbl.is_switch or tbl.is_bitwise or tbl.storage_type == "bloblist":
            if eff_mask is not None:
                u_fmt = _UNSIGNED_SPEC[(tbl.element_width, tbl.endian)]
                is_diff = any(
                    (int(struct.unpack_from(u_fmt, self.working, addr)[0]) & eff_mask)
                    != (int(struct.unpack_from(u_fmt, self.stock_bytes, addr)[0]) & eff_mask)
                    for addr in valid_addrs
                )
                res = frozenset({(0, 0)}) if is_diff else frozenset()
            else:
                res = frozenset({(0, 0)})
            self._modified_cells_cache[table_id] = res
            return res
        changed: set[tuple[int, int]] = set()
        total = tbl.rows * tbl.cols
        width = tbl.element_width
        eq_code = _RAW_EQ_CODE.get(width)
        for addr in valid_addrs:
            if mv_work[addr : addr + byte_len] == mv_stock[addr : addr + byte_len]:
                continue
            if tbl.bit_mask is not None or eq_code is None:
                cur_vals = _unpack_array(
                    self.working, addr, total, tbl.storage_type, tbl.endian, tbl.bit_mask
                )
                stk_vals = _unpack_array(
                    self.stock_bytes, addr, total, tbl.storage_type, tbl.endian, tbl.bit_mask
                )
            else:
                fmt = f">{total}{eq_code}"
                cur_vals = struct.unpack_from(fmt, self.working, addr)
                stk_vals = struct.unpack_from(fmt, self.stock_bytes, addr)
            for idx in range(total):
                if cur_vals[idx] != stk_vals[idx]:
                    changed.add(tbl.logical_coords(idx))
        frozen = frozenset(changed)
        self._modified_cells_cache[table_id] = frozen
        return frozen

    def modified_cells(self, table_id: str) -> set[tuple[int, int]]:
        return set(self._modified_cells_cached(table_id))

    def is_table_modified(self, table_id: str) -> bool:
        return bool(self._modified_cells_cached(table_id))

    def modified_table_counts(self) -> dict[str, int]:
        if self._modified_counts_cache is None:
            counts: dict[str, int] = {}
            for tbl in self.definition.tables:
                n = len(self._modified_cells_cached(tbl.id))
                if n > 0:
                    counts[tbl.id] = n
            self._modified_counts_cache = counts
        return dict(self._modified_counts_cache)

    def total_modified_cells(self) -> int:
        if self._modified_counts_cache is None:
            self.modified_table_counts()
        assert self._modified_counts_cache is not None
        return sum(self._modified_counts_cache.values())

    def modified_byte_count(self) -> int:
        return sum(
            1
            for a, b in zip(self.working, self.stock_bytes)
            if a != b
        )

    def verify_checksums(self, *, source: ImageSource = "current") -> ChecksumReport | None:
        if self.checksum_provider is not None:
            return self.checksum_provider.verify(self._buffer(source), self.definition)
        if self._explicit_checksum_registry:
            return None
        layout = self.definition.checksum_layout
        if layout is None:
            return None
        return verify_rom_checksums(self._buffer(source), layout)

    def export_bytes(
        self, *, recalculate_checksums: bool = True, verify_mirrors: bool = True
    ) -> bytes:
        if verify_mirrors:
            mismatches = self.check_mirror_parity(source="current")
            if mismatches:
                raise MirrorParityError(mismatches)
        raw = bytes(self.working)
        if recalculate_checksums and self.checksum_provider is not None:
            return self.checksum_provider.recalculate(raw, self.definition)
        if self._explicit_checksum_registry:
            return raw
        layout = self.definition.checksum_layout
        if recalculate_checksums and layout is not None:
            return recalc_rom_checksums(raw, layout)
        return raw

    def mark_saved(self) -> None:
        """Record the current working buffer as saved so ``is_dirty`` resets to ``False``."""
        self._saved_bytes = bytes(self.working)

    def save(
        self,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> Path:
        """Atomically save working image back to ``source_path`` and clear dirty flag."""
        if self.source_path is None:
            raise ValueError("ROM session has no source path; use save_as().")
        return self.save_as(
            self.source_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )

    def save_as(
        self,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> Path:
        """Atomically write working image to ``output_path``, bind ``source_path``, and sync checksums/dirty state."""
        dest, payload = self._write_payload_atomic(
            output_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )
        if payload != bytes(self.working):
            cs_edits = {
                pos: bytes([b])
                for pos, (a, b) in enumerate(zip(self.working, payload))
                if a != b
            }
            cs_changes = _merge_byte_edits(self.working, cs_edits)
            for ch in cs_changes:
                self.working[ch.offset : ch.offset + len(ch.after)] = ch.after
                for off in range(ch.offset, ch.offset + len(ch.after)):
                    self._synced_checksum_offsets.add(off)
            if cs_changes:
                if self._undo_stack:
                    top = self._undo_stack[-1]
                    self._undo_stack[-1] = Transaction(
                        label=top.label,
                        table_id=top.table_id,
                        changes=top.changes + cs_changes,
                    )
                else:
                    self._undo_stack.append(
                        Transaction(
                            label="Recalculate checksums",
                            table_id=None,
                            changes=cs_changes,
                        )
                    )
                    if len(self._undo_stack) > MAX_UNDO_HISTORY:
                        del self._undo_stack[: len(self._undo_stack) - MAX_UNDO_HISTORY]
                self._redo_stack.clear()
                self._bump_revision()
        self.source_path = dest.resolve()
        self._saved_bytes = payload
        return dest

    def export_file(
        self,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> Path:
        dest, _payload = self._write_payload_atomic(
            output_path,
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )
        return dest

    def _write_payload_atomic(
        self,
        output_path: Path | str,
        *,
        recalculate_checksums: bool = True,
        verify_mirrors: bool = True,
    ) -> tuple[Path, bytes]:
        payload = self.export_bytes(
            recalculate_checksums=recalculate_checksums,
            verify_mirrors=verify_mirrors,
        )
        dest = Path(output_path)
        target = dest.resolve() if dest.is_symlink() else dest
        orig_mode: int | None = None
        if target.exists():
            try:
                orig_mode = stat.S_IMODE(target.stat().st_mode)
            except OSError:
                orig_mode = None
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=target.name + ".",
                suffix=".tmp",
                dir=target.parent,
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, orig_mode if orig_mode is not None else 0o644)
            except OSError:
                pass
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        return target, payload
