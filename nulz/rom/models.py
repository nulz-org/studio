"""Canonical toolkit-free ROM definition data models and supersession rules."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nulz.rom.scaling import STORAGE_WIDTHS, ScalingDef, parse_hex_bytes

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_PACK_NAME = "rom-defs.json"
DEFAULT_INDEX_NAME = "index.json"
SHARDED_PACK_FORMAT = "sharded-v1"


def _freeze_meta(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if raw is None or not raw:
        return MappingProxyType({})
    return MappingProxyType(dict(raw))


@dataclass(frozen=True)
class LiveTuningTableMeta:
    """Vendor-neutral live-tuning capability and binding metadata for one table or axis."""

    live_tunable: bool = False
    mode: str = "flash_only"
    axis_mono: str | None = None
    context_selector: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    protocol_meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "context_selector", _freeze_meta(self.context_selector))
        object.__setattr__(self, "protocol_meta", _freeze_meta(self.protocol_meta))

    @property
    def is_live_tunable(self) -> bool:
        return bool(self.live_tunable and self.mode != "flash_only")


@dataclass(frozen=True)
class LiveTuningRomMeta:
    """Vendor-neutral ROM-level live-tuning capabilities, windows, and protocol metadata."""

    protocol: str = ""
    allowed_windows: tuple[tuple[int, int], ...] = ()
    capabilities: frozenset[str] = field(default_factory=frozenset)
    bus_coexistence: str = "shared_can_control"
    safety_semantics: tuple[str, ...] = ()
    protocol_meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "protocol_meta", _freeze_meta(self.protocol_meta))

    def contains_rom_range(self, address: int, length: int) -> bool:
        return length > 0 and any(
            start <= address and address + length <= end for start, end in self.allowed_windows
        )


@dataclass(frozen=True)
class AxisDef:
    kind: str  # "rom" | "static"
    name: str
    address: int | None
    storage_type: str | None
    endian: str
    length: int
    scaling: ScalingDef
    static_values: tuple[float | str, ...] | None
    logparam: str | None = None
    channel_key: str | None = None
    semantics: tuple[str, ...] = ()
    scale_expr: str | None = None
    mirrors: tuple[int, ...] = ()
    description: str = ""
    scalings: tuple[ScalingDef, ...] = ()
    flip: bool = False
    live_tuning: LiveTuningTableMeta | None = None

    @property
    def available_scalings(self) -> tuple[ScalingDef, ...]:
        if self.scalings:
            return self.scalings
        return (self.scaling,)

    @property
    def is_editable(self) -> bool:
        return (
            self.kind == "rom"
            and self.address is not None
            and self.storage_type in STORAGE_WIDTHS
            and self.storage_type != "bloblist"
        )

    @property
    def element_width(self) -> int:
        if self.storage_type is None:
            return 0
        return STORAGE_WIDTHS[self.storage_type]

    @property
    def byte_length(self) -> int:
        return self.element_width * self.length

    @property
    def all_addresses(self) -> tuple[int, ...]:
        if self.address is None:
            return ()
        return (self.address, *self.mirrors)


@dataclass(frozen=True)
class SwitchStateDef:
    name: str
    data: bytes = b""
    segments: tuple[tuple[int, bytes], ...] = ()

    @property
    def is_multi_segment(self) -> bool:
        return bool(self.segments)

    @property
    def total_bytes(self) -> int:
        if self.segments:
            return sum(len(seg_data) for _addr, seg_data in self.segments)
        return len(self.data)

    def resolved_segments(self, base_address: int) -> tuple[tuple[int, bytes], ...]:
        """Return ``((address, bytes), ...)`` covering every byte patched by this state."""
        if self.segments:
            return self.segments
        return ((base_address, self.data),)


@dataclass(frozen=True)
class BitDef:
    name: str
    position: int


@dataclass(frozen=True)
class TableDef:
    id: str
    type: str  # "3D" | "2D" | "1D" | "Switch" | "BitwiseSwitch"
    name: str
    category: str
    description: str
    address: int
    storage_type: str
    endian: str
    size_x: int
    size_y: int
    bit_mask: int | None = None
    scaling: ScalingDef | None = None
    x_axis: AxisDef | None = None
    y_axis: AxisDef | None = None
    states: tuple[SwitchStateDef, ...] | None = None
    bits: tuple[BitDef, ...] | None = None
    mirrors: tuple[int, ...] = ()
    swap_xy: bool = False
    flip_x: bool = False
    flip_y: bool = False
    userlevel: int = 1
    scalings: tuple[ScalingDef, ...] = ()
    live_tuning: LiveTuningTableMeta | None = None

    @property
    def available_scalings(self) -> tuple[ScalingDef, ...]:
        if self.scalings:
            return self.scalings
        if self.scaling is not None:
            return (self.scaling,)
        return ()

    @property
    def element_width(self) -> int:
        return STORAGE_WIDTHS[self.storage_type]

    @property
    def is_multi_segment_switch(self) -> bool:
        return bool(
            self.is_switch and self.states and any(st.is_multi_segment for st in self.states)
        )

    @property
    def switch_regions(self) -> tuple[tuple[int, int], ...]:
        """Return ``((address, length), ...)`` regions owned by a Switch table."""
        if self.is_multi_segment_switch and self.states is not None and self.states:
            return tuple((addr, len(seg_data)) for addr, seg_data in self.states[0].segments)
        return tuple((addr, self.byte_length) for addr in self.all_addresses)

    @property
    def byte_length(self) -> int:
        if self.is_multi_segment_switch and self.states is not None and self.states:
            return sum(len(seg_data) for _addr, seg_data in self.states[0].segments)
        if self.storage_type == "bloblist" and self.states is not None and self.states:
            return len(self.states[0].data)
        return self.element_width * self.size_x * self.size_y

    @property
    def all_addresses(self) -> tuple[int, ...]:
        return (self.address, *self.mirrors)

    @property
    def copy_count(self) -> int:
        return 1 + len(self.mirrors)

    @property
    def has_mirrors(self) -> bool:
        return bool(
            self.mirrors
            or (self.x_axis is not None and self.x_axis.mirrors)
            or (self.y_axis is not None and self.y_axis.mirrors)
        )

    def storage_index(self, row: int, col: int) -> int:
        """Map logical display ``(row, col)`` to linear ROM element index.

        Applies ``flip_y``, ``flip_x``, and ``swap_xy`` (column-major storage)
        as an exact bijection over ``0 .. rows * cols - 1``.
        """
        rows = self.rows
        cols = self.cols
        eff_flip_x = (self.flip_x or self.flip_y) if self.type == "2D" else self.flip_x
        eff_flip_y = False if self.type == "2D" else self.flip_y
        sr = (rows - 1 - row) if eff_flip_y else row
        sc = (cols - 1 - col) if eff_flip_x else col
        if self.swap_xy and self.type == "3D":
            return sc * rows + sr
        return sr * cols + sc

    def logical_coords(self, linear_idx: int) -> tuple[int, int]:
        """Inverse of ``storage_index``: map linear ROM element index to ``(row, col)``."""
        rows = self.rows
        cols = self.cols
        eff_flip_x = (self.flip_x or self.flip_y) if self.type == "2D" else self.flip_x
        eff_flip_y = False if self.type == "2D" else self.flip_y
        if self.swap_xy and self.type == "3D":
            sc = linear_idx // rows
            sr = linear_idx % rows
        else:
            sr = linear_idx // cols
            sc = linear_idx % cols
        row = (rows - 1 - sr) if eff_flip_y else sr
        col = (cols - 1 - sc) if eff_flip_x else sc
        return row, col

    def mirror_summary_lines(self) -> list[str]:
        """Return concise human-readable lines listing every synchronized ROM address."""
        lines: list[str] = []
        if self.mirrors:
            addrs = ", ".join(f"0x{a:05X}" for a in self.all_addresses)
            lines.append(f"Table ({self.copy_count}x synced): {addrs}")
        if self.x_axis is not None and self.x_axis.mirrors:
            addrs = ", ".join(f"0x{a:05X}" for a in self.x_axis.all_addresses)
            lines.append(f"X Axis ({len(self.x_axis.all_addresses)}x synced): {addrs}")
        if self.y_axis is not None and self.y_axis.mirrors:
            addrs = ", ".join(f"0x{a:05X}" for a in self.y_axis.all_addresses)
            lines.append(f"Y Axis ({len(self.y_axis.all_addresses)}x synced): {addrs}")
        return lines

    @property
    def is_3d(self) -> bool:
        return self.type == "3D"

    @property
    def is_2d(self) -> bool:
        return self.type == "2D"

    @property
    def is_1d(self) -> bool:
        return self.type == "1D"

    @property
    def is_switch(self) -> bool:
        return self.type == "Switch"

    @property
    def is_bitwise(self) -> bool:
        return self.type == "BitwiseSwitch"

    @property
    def is_param(self) -> bool:
        return self.type in ("1D", "Switch", "BitwiseSwitch")

    @property
    def rows(self) -> int:
        return self.size_y if self.type == "3D" else 1

    @property
    def cols(self) -> int:
        return self.size_x


@dataclass(frozen=True)
class Sum16DomainDef:
    key: str
    field: int
    start: int
    end: int
    exclusions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Runtime32DomainDef:
    key: str
    xor_field: int
    sum_field: int
    start: int
    end: int
    exclusions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class StockPrefixDef:
    end: int
    sha256: str
    retained_sum16: str


@dataclass(frozen=True)
class ChecksumLayoutDef:
    key: str
    rom_size: int
    recalculation_order: tuple[str, ...]
    sum16_domains: tuple[Sum16DomainDef, ...]
    runtime32_domains: tuple[Runtime32DomainDef, ...]
    build_stock_prefix: StockPrefixDef | None = None


@dataclass(frozen=True)
class XmlChecksumDef:
    """Checksum metadata parsed from a RomRaider XML ``<checksum>`` element."""

    type: str
    start: int | None = None
    end: int | None = None
    sum_loc: int | None = None
    xor_loc: int | None = None
    skip_loc: int | None = None
    extra: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RomIdDef:
    xmlid: str
    internal_id_address: int
    internal_id_string: str
    ecu_id: str = ""
    case_id: str = ""
    make: str = ""
    model: str = ""
    submodel: str = ""
    market: str = ""
    transmission: str = ""
    memmodel: str = ""
    endian: str = "big"
    file_size: int = 1048576
    year: str = ""
    flash_method: str = ""
    checksum_module: str = ""
    offset: int = 0
    internal_id_hex: str = ""


@dataclass(frozen=True)
class RomDefinition:
    rom_id: RomIdDef
    checksum_layout: ChecksumLayoutDef | None
    tables: tuple[TableDef, ...]
    xml_checksums: tuple[XmlChecksumDef, ...] = ()
    source_path: Path | None = None
    live_tuning: LiveTuningRomMeta | None = None

    def table_by_id(self, table_id: str) -> TableDef | None:
        for table in self.tables:
            if table.id == table_id:
                return table
        return None

    def table_by_name(self, name: str) -> TableDef | None:
        for table in self.tables:
            if table.name == name:
                return table
        return None

    def categories(self) -> tuple[str, ...]:
        seen: list[str] = []
        seen_set: set[str] = set()
        for table in self.tables:
            if table.category not in seen_set:
                seen_set.add(table.category)
                seen.append(table.category)
        return tuple(seen)

    def match_image(self, data: bytes | bytearray) -> bool:
        if self.rom_id.file_size > 0 and len(data) != self.rom_id.file_size:
            return False
        needle: bytes | None = None
        if self.rom_id.internal_id_hex:
            try:
                needle = parse_hex_bytes(self.rom_id.internal_id_hex, strict_single_token=True)
            except ValueError:
                return False
        elif self.rom_id.internal_id_string:
            try:
                needle = self.rom_id.internal_id_string.encode("latin-1")
            except UnicodeEncodeError:
                return False
        if needle is None or not needle:
            return False
        addr = self.rom_id.internal_id_address
        if addr < 0 or addr + len(needle) > len(data):
            return False
        return bytes(data[addr : addr + len(needle)]) == needle


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ROM_ID_TOKEN_RE = re.compile(r"[^A-Za-z0-9]")


def _normalize_rom_id_token(value: str) -> str:
    return _ROM_ID_TOKEN_RE.sub("", (value or "").strip().upper())


def rom_ids_compatible(
    left: str,
    right: str,
    *,
    part_prefixes: Sequence[str] = (),
) -> bool:
    """Return True when two ROM/ECU identifiers match directly or via an explicit part prefix."""
    a = _normalize_rom_id_token(left)
    b = _normalize_rom_id_token(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if part_prefixes:
        norm_prefixes = tuple(_normalize_rom_id_token(p) for p in part_prefixes if p)
        for full, short in ((a, b), (b, a)):
            if len(short) >= 5:
                for prefix in norm_prefixes:
                    if prefix and full == f"{prefix}{short}":
                        return True
    return False


def _validate_sup_endpoints(source: object, target: object) -> tuple[str, str]:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("RomSupersession.source must be a non-empty string")
    if not isinstance(target, str) or not target.strip():
        raise ValueError("RomSupersession.target must be a non-empty string")
    norm_source = source.strip().upper()
    norm_target = target.strip().upper()
    norm_source_tok = _normalize_rom_id_token(norm_source)
    norm_target_tok = _normalize_rom_id_token(norm_target)
    if not norm_source_tok:
        raise ValueError(
            f"RomSupersession.source must contain alphanumeric characters, got {source!r}"
        )
    if not norm_target_tok:
        raise ValueError(
            f"RomSupersession.target must contain alphanumeric characters, got {target!r}"
        )
    if norm_source == norm_target or norm_source_tok == norm_target_tok:
        raise ValueError(f"RomSupersession source and target cannot be identical ({norm_source!r})")
    return norm_source, norm_target


def _validate_sup_keys(
    raw_keys: Sequence[object], norm_source: str, norm_target: str
) -> tuple[int, ...]:
    norm_keys: list[int] = []
    seen_keys: set[int] = set()
    for key in raw_keys:
        if isinstance(key, bool) or not isinstance(key, int):
            raise ValueError(
                f"RomSupersession.required_key32 entries must be integers, got {key!r}"
            )
        if not (0 <= key <= 0xFFFFFFFF):
            raise ValueError(
                f"RomSupersession.required_key32 value {key!r} out of 32-bit unsigned range"
            )
        if key in (0x00000000, 0xFFFFFFFF):
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: "
                f"required_key32 sentinel value {key:#010x} is not allowed"
            )
        if key not in seen_keys:
            seen_keys.add(key)
            norm_keys.append(key)
    return tuple(norm_keys)


def _validate_sup_hashes(
    raw_hashes: Sequence[object], norm_source: str, norm_target: str
) -> tuple[str, ...]:
    norm_hashes: list[str] = []
    seen_hashes: set[str] = set()
    for digest in raw_hashes:
        if not isinstance(digest, str):
            raise ValueError(
                "RomSupersession.allowed_bootloader_sha256 entries must be hex strings, "
                f"got {digest!r}"
            )
        cleaned = digest.strip().lower()
        if _SHA256_HEX_RE.fullmatch(cleaned) is None:
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: invalid SHA-256 digest {digest!r}"
            )
        if cleaned in ("0" * 64, "f" * 64):
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: "
                f"allowed_bootloader_sha256 sentinel digest {cleaned!r} is not allowed"
            )
        if cleaned not in seen_hashes:
            seen_hashes.add(cleaned)
            norm_hashes.append(cleaned)
    return tuple(norm_hashes)


def _validate_sup_hash_bounds(
    sup: RomSupersession,
    norm_source: str,
    norm_target: str,
    *,
    has_hashes: bool,
) -> None:
    if not has_hashes and sup.bootloader_hash_start == 0 and sup.bootloader_hash_end == 0:
        return
    if sup.bootloader_hash_end <= sup.bootloader_hash_start:
        suffix = " when allowed_bootloader_sha256 is set" if has_hashes else ""
        raise ValueError(
            f"RomSupersession {norm_source}->{norm_target}: "
            f"bootloader_hash_end ({sup.bootloader_hash_end:#x}) must be > "
            f"bootloader_hash_start ({sup.bootloader_hash_start:#x}){suffix}"
        )
    if sup.flash_size > 0 and sup.bootloader_hash_end > sup.flash_size:
        raise ValueError(
            f"RomSupersession {norm_source}->{norm_target}: "
            f"bootloader_hash_end ({sup.bootloader_hash_end:#x}) exceeds "
            f"flash_size ({sup.flash_size:#x})"
        )


@dataclass(frozen=True)
class RomSupersession:
    """Advisory ROM compatibility / supersession metadata entry (source -> target)."""

    source: str
    target: str
    kind: str = "factory-update"
    mcu: str = ""
    flash_size: int = 0
    splice_offset: int = 0
    bootloader_hash_start: int = 0
    bootloader_hash_end: int = 0
    required_key32: tuple[int, ...] = ()
    allowed_bootloader_sha256: tuple[str, ...] = ()
    requires_full_write: bool = True
    trim_scope: str = ""
    tcm_pairing_note: str = ""
    evidence: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        norm_source, norm_target = _validate_sup_endpoints(self.source, self.target)
        object.__setattr__(self, "source", norm_source)
        object.__setattr__(self, "target", norm_target)
        self._normalize_str_fields()
        self._validate_int_fields(norm_source, norm_target)
        if not isinstance(self.requires_full_write, bool):
            raise ValueError(
                "RomSupersession.requires_full_write must be a bool, "
                f"got {self.requires_full_write!r}"
            )
        norm_keys = _validate_sup_keys(self.required_key32, norm_source, norm_target)
        object.__setattr__(self, "required_key32", norm_keys)
        norm_hashes = _validate_sup_hashes(self.allowed_bootloader_sha256, norm_source, norm_target)
        object.__setattr__(self, "allowed_bootloader_sha256", norm_hashes)
        _validate_sup_hash_bounds(self, norm_source, norm_target, has_hashes=bool(norm_hashes))

    def _normalize_str_fields(self) -> None:
        for str_attr, default_val in (
            ("kind", "factory-update"),
            ("mcu", ""),
            ("trim_scope", ""),
            ("tcm_pairing_note", ""),
            ("evidence", ""),
            ("notes", ""),
        ):
            raw_str: object = getattr(self, str_attr)
            if raw_str is None:
                cleaned_str = default_val
            elif isinstance(raw_str, str):
                cleaned_str = raw_str.strip() or default_val
            else:
                raise ValueError(f"RomSupersession.{str_attr} must be a string, got {raw_str!r}")
            object.__setattr__(self, str_attr, cleaned_str)

    def _validate_int_fields(self, norm_source: str, norm_target: str) -> None:
        for attr_name in (
            "flash_size",
            "splice_offset",
            "bootloader_hash_start",
            "bootloader_hash_end",
        ):
            val: object = getattr(self, attr_name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"RomSupersession.{attr_name} must be an integer, got {val!r}")
            if val < 0:
                raise ValueError(f"RomSupersession.{attr_name} must be non-negative, got {val!r}")
        if self.flash_size > 0 and self.splice_offset > self.flash_size:
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: "
                f"splice_offset ({self.splice_offset:#x}) exceeds flash_size ({self.flash_size:#x})"
            )
        if (
            self.splice_offset > 0
            and self.bootloader_hash_end > 0
            and self.bootloader_hash_end > self.splice_offset
        ):
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: "
                f"bootloader_hash_end ({self.bootloader_hash_end:#x}) exceeds "
                f"splice_offset ({self.splice_offset:#x})"
            )


def _validate_supersession_map(entries: Mapping[str, RomSupersession]) -> None:
    """Reject multi-hop supersession chains (A->B and B->C) or cycles inside a pack."""
    if not entries:
        return
    norm_sources = {_normalize_rom_id_token(k): k for k in entries}
    for source_key, entry in entries.items():
        if source_key != entry.source:
            raise ValueError(
                f"supersession map key {source_key!r} does not match entry.source {entry.source!r}"
            )
        target_tok = _normalize_rom_id_token(entry.target)
        if entry.target in entries or target_tok in norm_sources:
            next_key = entry.target if entry.target in entries else norm_sources[target_tok]
            next_entry = entries[next_key]
            raise ValueError(
                f"multi-hop supersession chain is not allowed: "
                f"{entry.source} -> {entry.target} -> {next_entry.target}"
            )


def merge_supersessions(
    *maps: Mapping[str, RomSupersession],
) -> dict[str, RomSupersession]:
    """Merge supersession maps fail-closed (reject conflicting duplicates and multi-hop chains)."""
    merged: dict[str, RomSupersession] = {}
    by_norm_source: dict[str, str] = {}
    for mapping in maps:
        for entry in mapping.values():
            if not isinstance(entry, RomSupersession):
                raise ValueError(
                    f"supersession entry must be RomSupersession, got {type(entry).__name__}"
                )
            src = entry.source
            norm_src = _normalize_rom_id_token(src)
            existing_key = src if src in merged else by_norm_source.get(norm_src)
            if existing_key is not None:
                existing = merged[existing_key]
                if existing != entry:
                    raise ValueError(
                        f"conflicting duplicate supersession for source {src!r}: "
                        f"{existing.source}->{existing.target} vs {entry.source}->{entry.target}"
                    )
                continue
            merged[src] = entry
            by_norm_source[norm_src] = src
    _validate_supersession_map(merged)
    return merged


def find_supersession(
    supersessions: Mapping[str, RomSupersession] | None,
    source_rom_id: str,
    target_rom_id: str,
    *,
    part_prefixes: Sequence[str] = (),
) -> RomSupersession | None:
    """Resolve a unique declared ``RomSupersession`` matching ``source_rom_id -> target_rom_id``."""
    if supersessions is None or not supersessions or not source_rom_id or not target_rom_id:
        return None
    matches = [
        entry
        for entry in supersessions.values()
        if rom_ids_compatible(entry.source, source_rom_id, part_prefixes=part_prefixes)
        and rom_ids_compatible(entry.target, target_rom_id, part_prefixes=part_prefixes)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


@dataclass(frozen=True)
class RomDefinitionPack:
    schema_version: int
    source_path: Path | None
    roms: tuple[RomDefinition, ...]
    supersessions: Mapping[str, RomSupersession] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if self.supersessions:
            normalized = merge_supersessions(self.supersessions)
            object.__setattr__(self, "supersessions", MappingProxyType(normalized))
        else:
            object.__setattr__(self, "supersessions", MappingProxyType({}))

    def by_id(self, xmlid: str) -> RomDefinition | None:
        target = xmlid.strip().upper()
        for rom in self.roms:
            if rom.rom_id.xmlid.strip().upper() == target:
                return rom
        return None

    def find_supersession(
        self,
        source_rom_id: str,
        target_rom_id: str,
        *,
        part_prefixes: Sequence[str] = (),
    ) -> RomSupersession | None:
        return find_supersession(
            self.supersessions,
            source_rom_id,
            target_rom_id,
            part_prefixes=part_prefixes,
        )

    def match_image(self, data: bytes | bytearray) -> RomDefinition | None:
        # Prefer exact file_size matches over wildcard (file_size == 0) definitions.
        wildcard_match: RomDefinition | None = None
        for rom in self.roms:
            if rom.match_image(data):
                if rom.rom_id.file_size > 0:
                    return rom
                if wildcard_match is None:
                    wildcard_match = rom
        return wildcard_match

    def rom_ids(self) -> tuple[str, ...]:
        return tuple(rom.rom_id.xmlid for rom in self.roms)
