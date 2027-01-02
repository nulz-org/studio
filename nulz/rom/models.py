"""Canonical toolkit-free ROM definition data models and supersession rules."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.rom_supersession import (
    LiveTuningRomMeta,
    LiveTuningTableMeta,
    RomSupersession,
    _freeze_meta,  # noqa: F401
    _normalize_rom_id_token,  # noqa: F401
    _validate_supersession_map,  # noqa: F401
    find_supersession,
    merge_supersessions,
    rom_ids_compatible,  # noqa: F401
)

from nulz.rom.scaling import STORAGE_WIDTHS, ScalingDef, parse_hex_bytes

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from nulz_studio_sdk.rom_overlays import RomFeatureInfo

SCHEMA_VERSION = 1
DEFAULT_PACK_NAME = "rom-defs.json"
DEFAULT_INDEX_NAME = "index.json"
SHARDED_PACK_FORMAT = "sharded-v1"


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
    address: int | None = None
    description: str = ""

    def matches_query(self, query_lower: str) -> bool:
        if not query_lower:
            return True
        if query_lower in self.name.lower():
            return True
        return bool(self.description and query_lower in self.description.lower())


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
    feature_id: str | None = None
    compare_base_table_id: str | None = None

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
    def is_multi_address_bitwise(self) -> bool:
        return bool(
            self.is_bitwise
            and self.bits is not None
            and any(b.address is not None and b.address != self.address for b in self.bits)
        )

    @property
    def bitwise_address_masks(self) -> tuple[tuple[int, int], ...]:
        """Return distinct ``(address, bit_mask)`` pairs owned by a BitwiseSwitch table."""
        if (
            not self.is_bitwise
            or self.bits is None
            or len(self.bits) == 0
            or self.storage_type in ("float", "bloblist")
        ):
            return ()
        width = self.element_width
        max_bits = width * 8
        word_mask = (1 << max_bits) - 1
        masks: dict[int, int] = {}
        for bit in self.bits:
            if 0 <= bit.position < max_bits:
                addr = bit.address if bit.address is not None else self.address
                masks[addr] = (masks.get(addr, 0) | (1 << bit.position)) & word_mask
        return tuple(masks.items())

    @property
    def bitwise_regions(self) -> tuple[tuple[int, int], ...]:
        """Return ``((address, element_width), ...)`` storage regions owned by a BitwiseSwitch."""
        width = self.element_width
        return tuple((addr, width) for addr, _mask in self.bitwise_address_masks)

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
        if self.is_multi_address_bitwise:
            return len(self.bitwise_address_masks) * self.element_width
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

    def matches_query(self, query: str) -> bool:
        """Return True when ``query`` matches table id, name, category, or any BitwiseSwitch bit."""
        q = query.strip().lower()
        if not q:
            return True
        if q in self.id.lower() or q in self.name.lower() or q in self.category.lower():
            return True
        if self.is_bitwise and self.bits is not None and bool(self.bits):
            return any(bit.matches_query(q) for bit in self.bits)
        return False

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


def _freeze_option_value(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_option_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_option_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_option_value(item) for item in value)
    if isinstance(value, bytearray):
        return bytes(value)
    return value


def _freeze_rom_options(raw: object) -> Mapping[str, Any]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise TypeError(f"RomIdDef.factory_options must be a mapping, got {type(raw).__name__}")
    if not raw:
        return MappingProxyType({})
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(
                f"RomIdDef.factory_options keys must be non-empty strings, got {key!r}"
            )
        out[key.strip()] = _freeze_option_value(val)
    return MappingProxyType(out)


def _parse_rom_id_year(raw: Mapping[str, object]) -> str:
    raw_year: object = raw.get("year")
    if raw_year is None or (isinstance(raw_year, str) and not raw_year.strip()):
        year_src: object = raw.get("years")
    else:
        year_src = raw_year
    if year_src is None:
        return ""
    if isinstance(year_src, str):
        return year_src.strip()
    if isinstance(year_src, int) and not isinstance(year_src, bool):
        return str(year_src)
    raise ValueError(f"rom_id.year must be a string or integer, got {year_src!r}")


def _parse_rom_id_opt_str(raw: Mapping[str, object], key: str) -> str:
    val: object = raw.get(key)
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    raise ValueError(f"rom_id.{key} must be a string or null, got {val!r}")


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
    engine: str = ""
    trim: str = ""
    family: str = ""
    drivetrain: str = ""
    transmission_gears: str = ""
    cruise: str = ""
    factory_options: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}),
        hash=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "factory_options", _freeze_rom_options(self.factory_options))

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RomIdDef:
        """Parse a canonical ``rom_id`` JSON object into a ``RomIdDef``."""
        if not isinstance(raw, Mapping):
            raise ValueError(f"rom_id must be a JSON object, got {type(raw).__name__}")
        internal_id_address = int(raw["internal_id_address"])
        if internal_id_address < 0:
            raise ValueError(
                f"internal_id_address must be non-negative, got {internal_id_address!r}"
            )
        file_size = int(raw["file_size"])
        if file_size < 0:
            raise ValueError(f"file_size must be non-negative, got {file_size!r}")
        year_val = _parse_rom_id_year(raw)
        raw_opts = raw.get("factory_options")
        if raw_opts is not None and not isinstance(raw_opts, Mapping):
            raise ValueError(
                f"rom_id.factory_options must be an object, got {type(raw_opts).__name__}"
            )
        opt_keys = ("engine", "trim", "family", "drivetrain", "transmission_gears", "cruise")
        opt_strs = {key: _parse_rom_id_opt_str(raw, key) for key in opt_keys}
        return cls(
            xmlid=str(raw["xmlid"]),
            internal_id_address=internal_id_address,
            internal_id_string=str(raw.get("internal_id_string", "")),
            ecu_id=str(raw.get("ecu_id", "")),
            case_id=str(raw.get("case_id", "")),
            make=str(raw.get("make", "")),
            model=str(raw.get("model", "")),
            submodel=str(raw.get("submodel", "")),
            market=str(raw.get("market", "")),
            transmission=str(raw.get("transmission", "")),
            memmodel=str(raw.get("memmodel", "")),
            endian=str(raw.get("endian", "big")),
            file_size=file_size,
            year=year_val,
            flash_method=str(raw.get("flash_method", "")),
            checksum_module=str(raw.get("checksum_module", "")),
            offset=int(raw.get("offset", 0)),
            internal_id_hex=str(raw.get("internal_id_hex", "")),
            engine=opt_strs["engine"],
            trim=opt_strs["trim"],
            family=opt_strs["family"],
            drivetrain=opt_strs["drivetrain"],
            transmission_gears=opt_strs["transmission_gears"],
            cruise=opt_strs["cruise"],
            factory_options=raw_opts or {},
        )


@dataclass(frozen=True)
class RomDefinition:
    rom_id: RomIdDef
    checksum_layout: ChecksumLayoutDef | None
    tables: tuple[TableDef, ...]
    xml_checksums: tuple[XmlChecksumDef, ...] = ()
    source_path: Path | None = None
    live_tuning: LiveTuningRomMeta | None = None
    format_id: str = ""
    detected_features: tuple[RomFeatureInfo, ...] = ()
    match_kind: str = "known_stock"
    code_layout_id: str = ""
    checksum_layout_id: str = ""

    def feature_by_id(self, feature_id: str) -> RomFeatureInfo | None:
        for feat in self.detected_features:
            if feat.id == feature_id:
                return feat
        return None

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
