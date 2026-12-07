"""Project-native JSON ROM definition loader and safe scaling expression evaluator.

Consumes the project-native ``vq-rom-defs.json`` contract (``schema_version = 1``)
directly from a ``.json`` file, a release ``.zip`` archive, or a directory without
depending on XML parsing or any GUI toolkit.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import operator
from pathlib import Path
from typing import Any, Callable
import zipfile

SCHEMA_VERSION = 1
DEFAULT_PACK_NAME = "vq-rom-defs.json"

STORAGE_WIDTHS: dict[str, int] = {
    "uint8": 1,
    "int8": 1,
    "uint16": 2,
    "int16": 2,
    "uint32": 4,
    "int32": 4,
}

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


@lru_cache(maxsize=512)
def _compile_expr(expr: str) -> ast.Expression:
    text = (expr or "x").strip()
    if not text:
        text = "x"
    tree = ast.parse(text, mode="eval")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Load)):
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            continue
        if isinstance(node, ast.Name) and node.id in ("x", "X"):
            continue
        if isinstance(node, tuple(_BIN_OPS)) or isinstance(node, tuple(_UNARY_OPS)):
            continue
        raise ValueError(f"unsupported scaling expression node {type(node).__name__} in {expr!r}")
    return tree


def _eval_ast(node: ast.AST, x_val: float) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, x_val)
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        return float(x_val)
    if isinstance(node, ast.UnaryOp):
        return float(_UNARY_OPS[type(node.op)](_eval_ast(node.operand, x_val)))
    if isinstance(node, ast.BinOp):
        left = _eval_ast(node.left, x_val)
        right = _eval_ast(node.right, x_val)
        return float(_BIN_OPS[type(node.op)](left, right))
    raise ValueError(f"unexpected AST node {type(node).__name__}")


@lru_cache(maxsize=512)
def _compile_callable(expr: str) -> Callable[[float], float]:
    """Validate and compile a scaling expression into a fast Python callable."""
    tree = _compile_expr(expr)
    # Build an independent validated AST with 'X' normalized to 'x'.
    text = (expr or "x").strip() or "x"
    norm_tree = ast.parse(text, mode="eval")
    for node in ast.walk(norm_tree):
        if isinstance(node, ast.Name) and node.id == "X":
            node.id = "x"
    fn_tree = ast.Expression(
        body=ast.Lambda(
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg="x")],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=norm_tree.body,
        )
    )
    ast.fix_missing_locations(fn_tree)
    code = compile(fn_tree, "<scaling_expr>", "eval")
    return eval(code, {"__builtins__": {}}, {})


def eval_scaling_expr(expr: str, x: float) -> float:
    """Safely evaluate a scaling expression ``expr`` at variable ``x``."""
    fx = float(x)
    if expr == "x" or not expr:
        return fx
    return float(_compile_callable(expr)(fx))


@dataclass(frozen=True)
class ScalingDef:
    units: str = "raw"
    expression: str = "x"
    to_raw: str = "x"
    format: str = "0"
    fine: float | None = None
    coarse: float | None = None

    def raw_to_eng(self, raw: int | float) -> float:
        return eval_scaling_expr(self.expression, float(raw))

    def eng_to_raw(self, eng: float) -> float:
        return eval_scaling_expr(self.to_raw, float(eng))

    def decimals(self) -> int:
        fmt = (self.format or "0").strip()
        if "." in fmt:
            return len(fmt.rsplit(".", 1)[1])
        return 0

    def format_value(self, value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "--"
        dec = self.decimals()
        if dec <= 0:
            return f"{round(value):.0f}"
        return f"{value:.{dec}f}"

    def fine_step(self) -> float:
        if self.fine is not None and self.fine > 0:
            return float(self.fine)
        # Estimate one LSB step from expression(1) - expression(0).
        step = abs(self.raw_to_eng(1.0) - self.raw_to_eng(0.0))
        return step if step > 0 else 1.0

    def coarse_step(self) -> float:
        if self.coarse is not None and self.coarse > 0:
            return float(self.coarse)
        return self.fine_step() * 5.0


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
    mirrors: tuple[int, ...] = ()
    description: str = ""

    @property
    def is_editable(self) -> bool:
        return (
            self.kind == "rom"
            and self.address is not None
            and self.storage_type in STORAGE_WIDTHS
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
    data: bytes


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

    @property
    def element_width(self) -> int:
        return STORAGE_WIDTHS[self.storage_type]

    @property
    def byte_length(self) -> int:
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

    def mirror_summary_lines(self) -> list[str]:
        """Return concise human-readable lines listing every synchronized ROM address."""
        lines: list[str] = []
        if self.mirrors:
            addrs = ", ".join(f"0x{a:05X}" for a in self.all_addresses)
            lines.append(f"Table ({self.copy_count}x synced): {addrs}")
        if self.x_axis is not None and self.x_axis.mirrors:
            addrs = ", ".join(f"0x{a:05X}" for a in self.x_axis.all_addresses)
            lines.append(
                f"X Axis ({len(self.x_axis.all_addresses)}x synced): {addrs}"
            )
        if self.y_axis is not None and self.y_axis.mirrors:
            addrs = ", ".join(f"0x{a:05X}" for a in self.y_axis.all_addresses)
            lines.append(
                f"Y Axis ({len(self.y_axis.all_addresses)}x synced): {addrs}"
            )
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


@dataclass(frozen=True)
class RomDefinition:
    rom_id: RomIdDef
    checksum_layout: ChecksumLayoutDef | None
    tables: tuple[TableDef, ...]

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
        if len(data) != self.rom_id.file_size:
            return False
        needle = self.rom_id.internal_id_string.encode("ascii")
        addr = self.rom_id.internal_id_address
        if addr < 0 or addr + len(needle) > len(data):
            return False
        return bytes(data[addr : addr + len(needle)]) == needle


@dataclass(frozen=True)
class RomDefinitionPack:
    schema_version: int
    source_path: Path | None
    roms: tuple[RomDefinition, ...]

    def by_id(self, xmlid: str) -> RomDefinition | None:
        target = xmlid.strip().upper()
        for rom in self.roms:
            if rom.rom_id.xmlid.upper() == target:
                return rom
        return None

    def match_image(self, data: bytes | bytearray) -> RomDefinition | None:
        for rom in self.roms:
            if rom.match_image(data):
                return rom
        return None

    def rom_ids(self) -> tuple[str, ...]:
        return tuple(rom.rom_id.xmlid for rom in self.roms)


def _parse_scaling_dict(raw: dict[str, Any] | None) -> ScalingDef | None:
    if raw is None:
        return None
    scaling = ScalingDef(
        units=str(raw.get("units", "raw")),
        expression=str(raw.get("expression", "x")),
        to_raw=str(raw.get("to_raw", "x")),
        format=str(raw.get("format", "0")),
        fine=float(raw["fine"]) if raw.get("fine") is not None else None,
        coarse=float(raw["coarse"]) if raw.get("coarse") is not None else None,
    )
    # Validate expressions eagerly at load time.
    _compile_expr(scaling.expression)
    _compile_expr(scaling.to_raw)
    return scaling


def _parse_mirrors(raw: Any, primary_address: int | None) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"mirrors must be a list of integer addresses, got {type(raw).__name__}")
    seen: list[int] = []
    seen_set: set[int] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"mirror address must be an integer, got {item!r}")
        if item < 0:
            raise ValueError(f"mirror address must be non-negative, got {item!r}")
        if item == primary_address or item in seen_set:
            continue
        seen_set.add(item)
        seen.append(item)
    return tuple(seen)


def _parse_axis_dict(raw: dict[str, Any] | None) -> AxisDef | None:
    if raw is None:
        return None
    kind = str(raw["kind"])
    if kind not in ("rom", "static"):
        raise ValueError(f"invalid axis kind: {kind!r}")
    storage_type = raw.get("storage_type")
    if storage_type is not None and storage_type not in STORAGE_WIDTHS:
        raise ValueError(f"unsupported axis storage_type: {storage_type!r}")
    static_raw = raw.get("static_values")
    static_values = tuple(static_raw) if static_raw is not None else None
    scaling = _parse_scaling_dict(raw.get("scaling")) or ScalingDef()
    address = int(raw["address"]) if raw.get("address") is not None else None
    mirrors = _parse_mirrors(raw.get("mirrors"), address) if kind == "rom" else ()
    return AxisDef(
        kind=kind,
        name=str(raw.get("name", "Axis")),
        address=address,
        storage_type=storage_type,
        endian=str(raw.get("endian", "big")),
        length=int(raw.get("length", 0)),
        scaling=scaling,
        static_values=static_values,
        logparam=raw.get("logparam"),
        channel_key=raw.get("channel_key"),
        mirrors=mirrors,
        description=str(raw.get("description") or ""),
    )


def _parse_checksum_layout_dict(
    raw: dict[str, Any] | None,
) -> ChecksumLayoutDef | None:
    if raw is None:
        return None
    sum16 = tuple(
        Sum16DomainDef(
            key=str(item["key"]),
            field=int(item["field"]),
            start=int(item["start"]),
            end=int(item["end"]),
            exclusions=frozenset(int(x) for x in item.get("exclusions", ())),
        )
        for item in raw.get("sum16", ())
    )
    runtime32 = tuple(
        Runtime32DomainDef(
            key=str(item["key"]),
            xor_field=int(item["xor_field"]),
            sum_field=int(item["sum_field"]),
            start=int(item["start"]),
            end=int(item["end"]),
            exclusions=frozenset(int(x) for x in item.get("exclusions", ())),
        )
        for item in raw.get("runtime32", ())
    )
    prefix_raw = raw.get("build_stock_prefix")
    prefix = (
        StockPrefixDef(
            end=int(prefix_raw["end"]),
            sha256=str(prefix_raw["sha256"]),
            retained_sum16=str(prefix_raw["retained_sum16"]),
        )
        if prefix_raw is not None
        else None
    )
    return ChecksumLayoutDef(
        key=str(raw["key"]),
        rom_size=int(raw["rom_size"]),
        recalculation_order=tuple(str(k) for k in raw.get("recalculation_order", ())),
        sum16_domains=sum16,
        runtime32_domains=runtime32,
        build_stock_prefix=prefix,
    )


def _parse_table_dict(raw: dict[str, Any]) -> TableDef:
    table_type = str(raw["type"])
    if table_type not in ("3D", "2D", "1D", "Switch", "BitwiseSwitch"):
        raise ValueError(f"unsupported table type: {table_type!r}")
    storage_type = str(raw["storage_type"])
    if storage_type not in STORAGE_WIDTHS:
        raise ValueError(f"unsupported storage_type: {storage_type!r}")
    states_raw = raw.get("states")
    states = (
        tuple(
            SwitchStateDef(
                name=str(item["name"]),
                data=bytes.fromhex(str(item["data_hex"])),
            )
            for item in states_raw
        )
        if states_raw is not None
        else None
    )
    bits_raw = raw.get("bits")
    bits = (
        tuple(
            BitDef(name=str(item["name"]), position=int(item["position"]))
            for item in bits_raw
        )
        if bits_raw is not None
        else None
    )
    address = int(raw["address"])
    return TableDef(
        id=str(raw["id"]),
        type=table_type,
        name=str(raw["name"]),
        category=str(raw.get("category", "General")),
        description=str(raw.get("description", "")),
        address=address,
        storage_type=storage_type,
        endian=str(raw.get("endian", "big")),
        size_x=int(raw.get("size_x", 1)),
        size_y=int(raw.get("size_y", 1)),
        bit_mask=int(raw["bit_mask"]) if raw.get("bit_mask") is not None else None,
        scaling=_parse_scaling_dict(raw.get("scaling")),
        x_axis=_parse_axis_dict(raw.get("x_axis")),
        y_axis=_parse_axis_dict(raw.get("y_axis")),
        states=states,
        bits=bits,
        mirrors=_parse_mirrors(raw.get("mirrors"), address),
    )


def parse_rom_definition_dict(raw: dict[str, Any]) -> RomDefinition:
    rid = raw["rom_id"]
    rom_id = RomIdDef(
        xmlid=str(rid["xmlid"]),
        internal_id_address=int(rid["internal_id_address"]),
        internal_id_string=str(rid["internal_id_string"]),
        ecu_id=str(rid.get("ecu_id", "")),
        case_id=str(rid.get("case_id", "")),
        make=str(rid.get("make", "")),
        model=str(rid.get("model", "")),
        submodel=str(rid.get("submodel", "")),
        market=str(rid.get("market", "")),
        transmission=str(rid.get("transmission", "")),
        memmodel=str(rid.get("memmodel", "")),
        endian=str(rid.get("endian", "big")),
        file_size=int(rid["file_size"]),
    )
    checksum_layout = _parse_checksum_layout_dict(raw.get("checksum_layout"))
    tables = tuple(_parse_table_dict(item) for item in raw.get("tables", ()))
    return RomDefinition(
        rom_id=rom_id,
        checksum_layout=checksum_layout,
        tables=tables,
    )


def parse_definition_pack_document(
    document: dict[str, Any], *, source_path: Path | None = None
) -> RomDefinitionPack:
    if not isinstance(document, dict):
        raise ValueError("definition pack root must be a JSON object")
    version = document.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported definition pack schema_version {version!r}, expected {SCHEMA_VERSION}"
        )
    raw_roms = document.get("roms")
    if not isinstance(raw_roms, list) or not raw_roms:
        raise ValueError("definition pack must contain a non-empty 'roms' array")
    roms = tuple(parse_rom_definition_dict(entry) for entry in raw_roms)
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source_path,
        roms=roms,
    )


def load_definition_pack(path: Path | str) -> RomDefinitionPack:
    """Load a project-native JSON ROM definition pack from a file, ZIP, or directory."""
    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(f"definition pack not found: {source}")
    if source.is_dir():
        candidate = source / DEFAULT_PACK_NAME
        if candidate.is_file():
            return load_definition_pack(candidate)
        json_files = sorted(source.glob("*.romdef.json"))
        if not json_files:
            raise FileNotFoundError(
                f"no {DEFAULT_PACK_NAME} or *.romdef.json found in {source}"
            )
        merged: list[RomDefinition] = []
        for file_path in json_files:
            sub = load_definition_pack(file_path)
            merged.extend(sub.roms)
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=tuple(merged),
        )
    if source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as archive:
            candidates = [
                name
                for name in archive.namelist()
                if name.endswith(f"/{DEFAULT_PACK_NAME}") or name == DEFAULT_PACK_NAME
            ]
            if not candidates:
                candidates = [
                    name
                    for name in sorted(archive.namelist())
                    if name.endswith(".romdef.json")
                ]
            if not candidates:
                raise ValueError(
                    f"archive {source.name} does not contain {DEFAULT_PACK_NAME}"
                )
            merged_roms: list[RomDefinition] = []
            for member in candidates:
                doc = json.loads(archive.read(member).decode("utf-8"))
                pack = parse_definition_pack_document(doc, source_path=source)
                merged_roms.extend(pack.roms)
            return RomDefinitionPack(
                schema_version=SCHEMA_VERSION,
                source_path=source,
                roms=tuple(merged_roms),
            )
    doc = json.loads(source.read_text(encoding="utf-8"))
    return parse_definition_pack_document(doc, source_path=source)


def default_definition_pack_path() -> Path | None:
    """Locate ``defs/vq-rom-defs.json`` when running from a repository checkout."""
    repo_root = Path(__file__).resolve().parents[3]
    candidate = repo_root / "defs" / DEFAULT_PACK_NAME
    if candidate.is_file():
        return candidate
    return None
