"""Binary ROM scalar/array packing, scaling/table matching, and transaction models."""

from __future__ import annotations

import contextlib
import math
import os
import re
import stat
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from nulz_studio_sdk.rom import (
    ByteChange,
    Transaction,  # noqa: F401
    TransactionListener,  # noqa: F401
)

from nulz.rom.scaling import STORAGE_WIDTHS, ScalingDef, parse_hex_bytes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from nulz.rom.models import RomDefinition, RomDefinitionPack, TableDef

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

_UNSIGNED_SPEC: dict[tuple[int, str], str] = {
    (1, "big"): ">B",
    (1, "little"): "<B",
    (2, "big"): ">H",
    (2, "little"): "<H",
    (4, "big"): ">I",
    (4, "little"): "<I",
}

ImageSource = Literal["current", "stock", "compare"]

_BIT_ADVISORY_TAG_RE = re.compile(r"(?:\s+\[(?:CAUTION|NOTE):[^\]]*\])+$", re.IGNORECASE)


def normalize_bitwise_bit_name(name: str) -> str:
    """Casefold ``name`` after stripping trailing ``[CAUTION: ...]`` / ``[NOTE: ...]`` tags."""
    return _BIT_ADVISORY_TAG_RE.sub("", name.strip()).casefold()


def match_bitwise_bit_names(
    source_names: Iterable[str],
    target_names: Iterable[str],
) -> dict[str, str]:
    """Match source bit names to target bit names for cross-ROM diff and copy.

    Prioritizes exact casefolded matches, then falls back to advisory-tag-stripped
    base names only when the stripped key is unique on both sides.
    """
    src_list = list(source_names)
    dst_list = list(target_names)
    dst_exact = {name.casefold(): name for name in dst_list}
    matched: dict[str, str] = {}
    used_dst: set[str] = set()
    unmatched_src: list[str] = []
    for sname in src_list:
        hit = dst_exact.get(sname.casefold())
        if hit is not None:
            matched[sname] = hit
            used_dst.add(hit)
        else:
            unmatched_src.append(sname)
    if not unmatched_src:
        return matched

    src_norm_counts: dict[str, int] = {}
    for sname in src_list:
        key = normalize_bitwise_bit_name(sname)
        src_norm_counts[key] = src_norm_counts.get(key, 0) + 1

    dst_by_norm: dict[str, str | None] = {}
    for dname in dst_list:
        key = normalize_bitwise_bit_name(dname)
        dst_by_norm[key] = None if key in dst_by_norm else dname

    for sname in unmatched_src:
        key = normalize_bitwise_bit_name(sname)
        if src_norm_counts.get(key) != 1:
            continue
        hit = dst_by_norm.get(key)
        if hit is not None and hit not in used_dst:
            matched[sname] = hit
            used_dst.add(hit)
    return matched


_UNIT_QUALIFIER_RE = re.compile(
    r"\s*\[(?:cand|candidate|est|estimated|draft|approx|unverified|beta)\]\s*$",
    re.IGNORECASE,
)


def _norm_unit(scaling: ScalingDef) -> str:
    return (scaling.units or "").strip().casefold()


def _strip_unit_qualifier(unit: str) -> str:
    return _UNIT_QUALIFIER_RE.sub("", unit).strip()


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

    Exact normalized unit matches take priority. When no exact match exists, known
    provenance qualifiers (such as ``[cand]``, ``[est]``, ``[draft]``) are stripped before
    comparing non-empty engineering units, preferring an unqualified base unit over another
    qualified variant. Semantic qualifiers (such as ``[abs]`` vs ``[gauge]`` or ``[bank1]``
    vs ``[bank2]``) are preserved and never conflated. Returns ``None`` if no compatible
    scaling exists.
    """
    target_unit = _norm_unit(target)
    target_base = _strip_unit_qualifier(target_unit)
    target_raw = _is_raw_scaling(target)
    target_pct = target.is_percent_scaled
    candidates = (current, *available)

    def _matches_exact(cand: ScalingDef) -> bool:
        if target_raw:
            return _is_raw_scaling(cand)
        return (
            _norm_unit(cand) == target_unit
            and not _is_raw_scaling(cand)
            and cand.is_percent_scaled == target_pct
        )

    exact = next((cand for cand in candidates if _matches_exact(cand)), None)
    if exact is not None or target_raw or not target_base:
        return exact

    def _matches_unqualified_base(cand: ScalingDef) -> bool:
        return (
            not _is_raw_scaling(cand)
            and cand.is_percent_scaled == target_pct
            and _norm_unit(cand) == target_base
        )

    unqualified = next((cand for cand in candidates if _matches_unqualified_base(cand)), None)
    if unqualified is not None:
        return unqualified

    def _matches_base(cand: ScalingDef) -> bool:
        if _is_raw_scaling(cand) or cand.is_percent_scaled != target_pct:
            return False
        cand_base = _strip_unit_qualifier(_norm_unit(cand))
        return bool(cand_base) and cand_base == target_base

    return next((cand for cand in candidates if _matches_base(cand)), None)


def _tables_type_compatible(source_tbl: TableDef, target_tbl: TableDef) -> bool:
    return source_tbl.type == target_tbl.type and (source_tbl.storage_type == "bloblist") == (
        target_tbl.storage_type == "bloblist"
    )


def _match_table_by_name_sets(
    source_tbl: TableDef,
    target_def: RomDefinition,
    *,
    src_names: frozenset[str],
    dst_names_for: Callable[[TableDef], frozenset[str]],
) -> TableDef | None:
    src_cat = (source_tbl.category or "").strip().casefold()
    src_cf = frozenset(n.casefold() for n in src_names)
    src_has_feature = source_tbl.feature_id is not None

    def _feature_ok(cand: TableDef) -> bool:
        if src_has_feature:
            return cand.feature_id == source_tbl.feature_id
        return cand.feature_id is None

    def _exact(cand: TableDef) -> bool:
        return bool(src_names & dst_names_for(cand))

    def _cf(cand: TableDef) -> bool:
        return bool(src_cf & frozenset(n.casefold() for n in dst_names_for(cand)))

    predicates: tuple[Callable[[TableDef], bool], ...] = (
        lambda c: (
            _feature_ok(c)
            and _exact(c)
            and (c.category or "").strip().casefold() == src_cat
            and c.type == source_tbl.type
        ),
        lambda c: _feature_ok(c) and _exact(c) and (c.category or "").strip().casefold() == src_cat,
        lambda c: _feature_ok(c) and _exact(c) and c.type == source_tbl.type,
        lambda c: _feature_ok(c) and _exact(c),
        lambda c: _feature_ok(c) and _cf(c) and c.type == source_tbl.type,
        lambda c: _feature_ok(c) and _cf(c),
    )
    for pred in predicates:
        found = next((cand for cand in target_def.tables if pred(cand)), None)
        if found is not None:
            return found
    return None


def match_table_in_definition(
    source_tbl: TableDef,
    target_def: RomDefinition,
    *,
    source_base_def: RomDefinition | None = None,
    target_base_def: RomDefinition | None = None,
) -> TableDef | None:
    """Match ``source_tbl`` in ``target_def`` by stable ID/type first, then name/category."""
    by_id = target_def.table_by_id(source_tbl.id)
    if by_id is not None and _tables_type_compatible(source_tbl, by_id):
        return by_id
    direct = _match_table_by_name_sets(
        source_tbl,
        target_def,
        src_names=frozenset((source_tbl.name,)),
        dst_names_for=lambda c: frozenset((c.name,)),
    )
    if direct is not None or (source_base_def is None and target_base_def is None):
        return direct

    src_names: set[str] = {source_tbl.name}
    if source_base_def is not None:
        src_base = source_base_def.table_by_id(source_tbl.id)
        if src_base is not None and src_base.name:
            src_names.add(src_base.name)

    def _dst_names(cand: TableDef) -> frozenset[str]:
        if target_base_def is None:
            return frozenset((cand.name,))
        dst_base = target_base_def.table_by_id(cand.id)
        if dst_base is not None and dst_base.name and dst_base.name != cand.name:
            return frozenset((cand.name, dst_base.name))
        return frozenset((cand.name,))

    return _match_table_by_name_sets(
        source_tbl,
        target_def,
        src_names=frozenset(src_names),
        dst_names_for=_dst_names,
    )


def match_table_with_fallback(
    source_tbl: TableDef,
    target_def: RomDefinition,
    *,
    source_base_def: RomDefinition | None = None,
    target_base_def: RomDefinition | None = None,
) -> tuple[TableDef, bool] | None:
    """Match ``source_tbl`` directly, or via ``compare_base_table_id`` fallback."""
    direct = match_table_in_definition(
        source_tbl,
        target_def,
        source_base_def=source_base_def,
        target_base_def=target_base_def,
    )
    if direct is not None:
        return (direct, False)
    base_id = source_tbl.compare_base_table_id
    if base_id is None or not base_id:
        return None
    by_base_id = target_def.table_by_id(base_id)
    if by_base_id is not None and _tables_type_compatible(source_tbl, by_base_id):
        return (by_base_id, True)
    if source_base_def is not None:
        local_base = source_base_def.table_by_id(base_id)
        if local_base is not None:
            fallback = match_table_in_definition(
                local_base,
                target_def,
                source_base_def=source_base_def,
                target_base_def=target_base_def,
            )
            if fallback is not None and _tables_type_compatible(source_tbl, fallback):
                return (fallback, True)
    return None


def _eval_eng_safe(fn: Callable[[float], float], raw_val: float) -> float:
    try:
        return float(fn(float(raw_val)))
    except (ZeroDivisionError, ValueError, OverflowError):
        return math.nan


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
            f"mirror 0x{self.mirror_address:05X} "
            f"({self.differing_bytes}/{self.total_bytes} bytes differ)"
        )


class MirrorParityError(ValueError):
    """Raised when exporting a ROM image whose synchronized mirrors are diverged."""

    def __init__(self, mismatches: Iterable[MirrorMismatch]) -> None:
        self.mismatches: tuple[MirrorMismatch, ...] = tuple(mismatches)
        lines = [
            (
                f"Cannot export ROM: {len(self.mismatches)} synchronized mirror region(s) "
                "are out of sync:"
            )
        ]
        lines.extend(f"  - {item.describe()}" for item in self.mismatches[:8])
        if len(self.mismatches) > 8:
            lines.append(f"  ... and {len(self.mismatches) - 8} more")
        super().__init__("\n".join(lines))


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
        raise IndexError(f"offset 0x{offset:X} out of bounds for buffer of length {len(buf)}")
    raw = _STRUCT_OBJ[(storage_type, endian)].unpack_from(buf, offset)[0]
    if storage_type == "float":
        if bit_mask is not None:
            raise ValueError("bit_mask is not supported on float storage")
        return float(raw)
    if bit_mask is not None:
        eff_mask = bit_mask & ((1 << (width * 8)) - 1)
        return int(raw) & eff_mask
    return int(raw)


def _unpack_array(  # noqa: PLR0913, PLR0917
    buf: bytes | bytearray,
    offset: int,
    count: int,
    storage_type: str,
    endian: str,
    bit_mask: int | None = None,
) -> tuple[float, ...]:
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
    raws = cast("tuple[float, ...]", struct.unpack_from(f"{endian_ch}{count}{code}", buf, offset))
    if storage_type == "float":
        if bit_mask is not None:
            raise ValueError("bit_mask is not supported on float storage")
        return raws
    if bit_mask is not None:
        eff_mask = bit_mask & ((1 << (width * 8)) - 1)
        return tuple(int(v) & eff_mask for v in raws)
    return raws


def _pack_scalar(  # noqa: PLR0913, PLR0917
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
        return struct.pack(fmt, max(lo, min(hi, fv)))
    if not math.isfinite(float(value)):
        raise ValueError(f"cannot pack non-finite value: {value!r}")
    rounded = round(value)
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
    """Return the bit mask owned by ``tbl`` for masked tables or single-address BitwiseSwitch."""
    if tbl.is_bitwise and tbl.storage_type not in ("float", "bloblist"):
        if tbl.is_multi_address_bitwise:
            return None
        width = tbl.element_width
        word_mask = (1 << (width * 8)) - 1
        owned = 0
        for bit in tbl.bits or ():
            if 0 <= bit.position < width * 8:
                owned |= 1 << bit.position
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


def _pack_masked_from_source(  # noqa: PLR0913, PLR0917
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
        raise IndexError(f"offset 0x{src_off:X} out of bounds for buffer of length {len(src_buf)}")
    u_fmt = _UNSIGNED_SPEC[(width, endian)]
    word_mask = (1 << (width * 8)) - 1
    mask = eff_mask & word_mask
    src_u = int(struct.unpack_from(u_fmt, src_buf, src_off)[0])
    dst_u = int(struct.unpack_from(u_fmt, dest_buf, dest_off)[0])
    combined = ((dst_u & ~mask) | (src_u & mask)) & word_mask
    return struct.pack(u_fmt, combined)


def _merge_byte_edits(buf: bytearray, edits: dict[int, bytes]) -> tuple[ByteChange, ...]:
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


def _rom_id_needle(rom_def: RomDefinition) -> bytes | None:
    if rom_def.rom_id.internal_id_hex:
        try:
            return parse_hex_bytes(rom_def.rom_id.internal_id_hex, strict_single_token=True)
        except ValueError:
            return None
    if rom_def.rom_id.internal_id_string:
        try:
            return rom_def.rom_id.internal_id_string.encode("latin-1")
        except UnicodeEncodeError:
            return None
    return None


def _match_image_fallback(
    data: bytes, pack: RomDefinitionPack, warnings: list[str]
) -> RomDefinition | None:
    for candidate in pack.roms:
        needle = _rom_id_needle(candidate)
        if needle is None or not needle:
            continue
        addr = candidate.rom_id.internal_id_address
        if (
            addr >= 0
            and addr + len(needle) <= len(data)
            and data[addr : addr + len(needle)] == needle
        ):
            if candidate.rom_id.file_size > 0 and len(data) != candidate.rom_id.file_size:
                warnings.append(
                    f"Image size {len(data)} bytes differs from expected "
                    f"{candidate.rom_id.file_size} bytes for {candidate.rom_id.xmlid}"
                )
            return candidate
    return None


def _format_id_mismatch_warning(chosen: RomDefinition, data: bytes) -> str:
    addr = chosen.rom_id.internal_id_address
    actual = ""
    if chosen.rom_id.internal_id_hex:
        needle_str = chosen.rom_id.internal_id_hex
        try:
            expected_bytes = parse_hex_bytes(needle_str, strict_single_token=True)
        except ValueError:
            expected_bytes = b""
        if expected_bytes and addr >= 0 and addr + len(expected_bytes) <= len(data):
            actual = data[addr : addr + len(expected_bytes)].hex().upper()
    else:
        needle_str = chosen.rom_id.internal_id_string
        if needle_str and addr >= 0 and addr + len(needle_str) <= len(data):
            actual = data[addr : addr + len(needle_str)].decode("ascii", errors="replace")
    return (
        f"ROM ID mismatch: selected {chosen.rom_id.xmlid} "
        f"(expects {needle_str!r} at 0x{addr:X}, size {chosen.rom_id.file_size}), "
        f"image has {actual!r} (size {len(data)})"
    )


def _write_bytes_atomic(output_path: Path | str, payload: bytes) -> Path:
    dest = Path(output_path)
    target = dest.resolve() if dest.is_symlink() else dest
    orig_mode: int | None = None
    if target.exists():
        with contextlib.suppress(OSError):
            orig_mode = stat.S_IMODE(target.stat().st_mode)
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
        with contextlib.suppress(OSError):
            tmp_path.chmod(orig_mode if orig_mode is not None else 0o644)
        tmp_path.replace(target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return target
