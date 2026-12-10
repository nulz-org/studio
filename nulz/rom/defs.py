"""ROM definition data models, JSON pack loader, and safe JEP-compatible scaling evaluator.

Defines the canonical toolkit-free ROM data structures (``RomDefinitionPack``,
``RomDefinition``, ``TableDef``, ``AxisDef``, ``ScalingDef``), the safe AST
scaling expression evaluator, and the JSON definition loader (``schema_version = 1``).
Multi-format loading (including RomRaider ECU XML) is dispatched through
``tools.can_dashboard.rom.providers``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import operator
from pathlib import Path
import re
from typing import Any, Callable
import zipfile

SCHEMA_VERSION = 1
DEFAULT_PACK_NAME = "vq-rom-defs.json"

MAX_SCALING_EXPR_LEN = 512
MAX_SCALING_AST_NODES = 128
MAX_POW_EXPONENT = 1000.0
MAX_BIT_SHIFT = 64

STORAGE_WIDTHS: dict[str, int] = {
    "uint8": 1,
    "int8": 1,
    "uint16": 2,
    "int16": 2,
    "uint32": 4,
    "int32": 4,
    "float": 4,
    "bloblist": 1,
    "hex": 1,
}

STORAGE_TYPE_ALIASES: dict[str, str] = {
    "uint8": "uint8",
    "ubyte": "uint8",
    "int8": "int8",
    "byte": "int8",
    "sbyte": "int8",
    "uint16": "uint16",
    "ushort": "uint16",
    "int16": "int16",
    "short": "int16",
    "uint32": "uint32",
    "ulong": "uint32",
    "int32": "int32",
    "long": "int32",
    "float": "float",
    "float32": "float",
    "ieee754": "float",
    "bloblist": "bloblist",
    "hex": "hex",
}


def normalize_storage_type(raw: str) -> str:
    """Normalize a ROM storage type (including RomRaider aliases) to a canonical key."""
    key = str(raw).strip().lower()
    mapped = STORAGE_TYPE_ALIASES.get(key)
    if mapped is None:
        raise ValueError(f"unsupported storage_type: {raw!r}")
    return mapped


def _safe_pow(a: float, b: float) -> float:
    fa = float(a)
    fb = float(b)
    if not (math.isfinite(fa) and math.isfinite(fb)):
        raise ValueError("non-finite operand in power expression")
    if abs(fb) > MAX_POW_EXPONENT:
        raise ValueError(f"exponent {fb} exceeds safe limit {MAX_POW_EXPONENT}")
    if abs(fa) > 1e100 and fb > 10.0:
        raise OverflowError("power expression overflow")
    res = fa ** fb
    if isinstance(res, complex):
        raise ValueError("complex result in scaling expression")
    return float(res)


def _safe_exp(v: float) -> float:
    fv = float(v)
    if not math.isfinite(fv) or fv > 700.0:
        raise ValueError(f"exp argument out of safe range: {fv}")
    return float(math.exp(fv))


def _bit_and(a: float, b: float) -> float:
    return float(int(a) & int(b))


def _bit_or(a: float, b: float) -> float:
    return float(int(a) | int(b))


def _bit_xor(a: float, b: float) -> float:
    return float(int(a) ^ int(b))


def _bit_lshift(a: float, b: float) -> float:
    shift = int(b)
    if not (0 <= shift <= MAX_BIT_SHIFT):
        raise ValueError(f"bit shift {shift} out of safe range 0..{MAX_BIT_SHIFT}")
    return float(int(a) << shift)


def _bit_rshift(a: float, b: float) -> float:
    shift = int(b)
    if not (0 <= shift <= MAX_BIT_SHIFT):
        raise ValueError(f"bit shift {shift} out of safe range 0..{MAX_BIT_SHIFT}")
    return float(int(a) >> shift)


def _bit_invert(a: float) -> float:
    return float(~int(a))


def _safe_min(*args: float) -> float:
    return float(min(args))


def _safe_max(*args: float) -> float:
    return float(max(args))


# Mapping: lowercase function name -> (helper_key, callable, min_arity, max_arity)
_SAFE_FUNC_TABLE: dict[str, tuple[str, Callable[..., float], int, int]] = {
    "abs": ("__fn_abs", lambda v: float(abs(float(v))), 1, 1),
    "min": ("__fn_min", _safe_min, 2, 16),
    "max": ("__fn_max", _safe_max, 2, 16),
    "pow": ("__fn_pow", _safe_pow, 2, 2),
    "xor": ("__fn_xor", _bit_xor, 2, 2),
    "bitxor": ("__fn_xor", _bit_xor, 2, 2),
    "bitand": ("__fn_bitand", _bit_and, 2, 2),
    "bitor": ("__fn_bitor", _bit_or, 2, 2),
    "round": ("__fn_round", lambda v: float(round(float(v))), 1, 1),
    "floor": ("__fn_floor", lambda v: float(math.floor(float(v))), 1, 1),
    "ceil": ("__fn_ceil", lambda v: float(math.ceil(float(v))), 1, 1),
    "sqrt": ("__fn_sqrt", lambda v: float(math.sqrt(float(v))), 1, 1),
    "exp": ("__fn_exp", _safe_exp, 1, 1),
    "log": ("__fn_log", lambda v: float(math.log(float(v))), 1, 1),
    "ln": ("__fn_log", lambda v: float(math.log(float(v))), 1, 1),
    "log10": ("__fn_log10", lambda v: float(math.log10(float(v))), 1, 1),
    "sin": ("__fn_sin", lambda v: float(math.sin(float(v))), 1, 1),
    "cos": ("__fn_cos", lambda v: float(math.cos(float(v))), 1, 1),
    "tan": ("__fn_tan", lambda v: float(math.tan(float(v))), 1, 1),
}

_SAFE_CONSTANTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}

_SAFE_ENV: dict[str, Any] = {
    "__builtins__": {},
    "__op_pow": _safe_pow,
    "__op_and": _bit_and,
    "__op_or": _bit_or,
    "__op_lshift": _bit_lshift,
    "__op_rshift": _bit_rshift,
    "__op_inv": _bit_invert,
    **{entry[0]: entry[1] for entry in _SAFE_FUNC_TABLE.values()},
}

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: _safe_pow,
    ast.BitAnd: _bit_and,
    ast.BitOr: _bit_or,
    ast.LShift: _bit_lshift,
    ast.RShift: _bit_rshift,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Invert: _bit_invert,
}


def _preprocess_jep_expr(expr: str) -> str:
    """Normalize a RomRaider JEP expression string before AST parsing.

    In RomRaider/JEP, ``^`` is exponentiation (higher precedence than ``*``/``/``),
    so translating ``^`` -> ``**`` preserves both semantics and math precedence.
    """
    text = (expr or "x").strip()
    if not text:
        return "x"
    if len(text) > MAX_SCALING_EXPR_LEN:
        raise ValueError(
            f"scaling expression length {len(text)} exceeds limit {MAX_SCALING_EXPR_LEN}"
        )
    if "^" in text:
        text = text.replace("^", "**")
    return text


def _rewrite_safe_node(node: ast.AST, expr: str) -> ast.expr:
    """Validate and rewrite an AST subtree into strictly sandboxed expression nodes."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(
                f"unsupported constant {node.value!r} in scaling expression {expr!r}"
            )
        return ast.Constant(value=float(node.value))
    if isinstance(node, ast.Name):
        ident = node.id
        if ident.startswith("_"):
            raise ValueError(
                f"disallowed identifier {ident!r} in scaling expression {expr!r}"
            )
        low = ident.lower()
        if low == "x":
            return ast.Name(id="x", ctx=ast.Load())
        if low in _SAFE_CONSTANTS:
            return ast.Constant(value=_SAFE_CONSTANTS[low])
        raise ValueError(
            f"unsupported identifier {ident!r} in scaling expression {expr!r}"
        )
    if isinstance(node, ast.UnaryOp):
        operand = _rewrite_safe_node(node.operand, expr)
        if isinstance(node.op, ast.Invert):
            return ast.Call(
                func=ast.Name(id="__op_inv", ctx=ast.Load()),
                args=[operand],
                keywords=[],
            )
        if isinstance(node.op, (ast.UAdd, ast.USub)):
            return ast.UnaryOp(op=node.op, operand=operand)
        raise ValueError(
            f"unsupported unary operator {type(node.op).__name__} in {expr!r}"
        )
    if isinstance(node, ast.BinOp):
        left = _rewrite_safe_node(node.left, expr)
        right = _rewrite_safe_node(node.right, expr)
        op_call_map: dict[type[ast.operator], str] = {
            ast.Pow: "__op_pow",
            ast.BitAnd: "__op_and",
            ast.BitOr: "__op_or",
            ast.LShift: "__op_lshift",
            ast.RShift: "__op_rshift",
        }
        helper = op_call_map.get(type(node.op))
        if helper is not None:
            return ast.Call(
                func=ast.Name(id=helper, ctx=ast.Load()),
                args=[left, right],
                keywords=[],
            )
        if isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod)
        ):
            return ast.BinOp(left=left, op=node.op, right=right)
        raise ValueError(
            f"unsupported binary operator {type(node.op).__name__} in {expr!r}"
        )
    if isinstance(node, ast.Call):
        if node.keywords:
            raise ValueError(
                f"keyword arguments are not allowed in scaling expression {expr!r}"
            )
        if not isinstance(node.func, ast.Name):
            raise ValueError(
                f"only direct function calls are allowed in scaling expression {expr!r}"
            )
        fname = node.func.id.lower()
        spec = _SAFE_FUNC_TABLE.get(fname)
        if spec is None:
            raise ValueError(
                f"unsupported function {node.func.id!r} in scaling expression {expr!r}"
            )
        helper_key, _fn, min_arity, max_arity = spec
        if not (min_arity <= len(node.args) <= max_arity):
            raise ValueError(
                f"function {fname!r} expects {min_arity}..{max_arity} argument(s), "
                f"got {len(node.args)} in {expr!r}"
            )
        rewritten_args = [_rewrite_safe_node(arg, expr) for arg in node.args]
        return ast.Call(
            func=ast.Name(id=helper_key, ctx=ast.Load()),
            args=rewritten_args,
            keywords=[],
        )
    raise ValueError(
        f"unsupported scaling expression node {type(node).__name__} in {expr!r}"
    )


@lru_cache(maxsize=512)
def _compile_expr(expr: str) -> ast.Expression:
    text = _preprocess_jep_expr(expr)
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid scaling expression {expr!r}: {exc}") from exc
    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > MAX_SCALING_AST_NODES:
        raise ValueError(
            f"scaling expression complexity ({node_count} AST nodes) exceeds limit "
            f"{MAX_SCALING_AST_NODES}"
        )
    rewritten_body = _rewrite_safe_node(tree.body, expr)
    out = ast.Expression(body=rewritten_body)
    ast.fix_missing_locations(out)
    return out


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
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        fn = _SAFE_ENV.get(node.func.id)
        if callable(fn):
            args = [_eval_ast(arg, x_val) for arg in node.args]
            return float(fn(*args))
    raise ValueError(f"unexpected AST node {type(node).__name__}")


@lru_cache(maxsize=512)
def _compile_callable(expr: str) -> Callable[[float], float]:
    """Validate and compile a JEP-compatible scaling expression into a fast callable."""
    rewritten = _compile_expr(expr)
    fn_tree = ast.Expression(
        body=ast.Lambda(
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg="x")],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=rewritten.body,
        )
    )
    ast.fix_missing_locations(fn_tree)
    code = compile(fn_tree, "<scaling_expr>", "eval")
    return eval(code, _SAFE_ENV, {})


def eval_scaling_expr(expr: str, x: float) -> float:
    """Safely evaluate a JEP-compatible scaling expression ``expr`` at variable ``x``."""
    fx = float(x)
    if expr == "x" or not expr:
        return fx
    return float(_compile_callable(expr)(fx))


_FORMAT_FRAC_RE = re.compile(r"[0#]+")


@dataclass(frozen=True)
class ScalingDef:
    units: str = "raw"
    expression: str = "x"
    to_raw: str = "x"
    format: str = "0"
    fine: float | None = None
    coarse: float | None = None
    name: str = ""

    def raw_to_eng(self, raw: int | float) -> float:
        return eval_scaling_expr(self.expression, float(raw))

    def eng_to_raw(self, eng: float) -> float:
        return eval_scaling_expr(self.to_raw, float(eng))

    def decimals(self) -> int:
        fmt = (self.format or "0").strip()
        if "." in fmt:
            after = fmt.rsplit(".", 1)[1]
            match = _FORMAT_FRAC_RE.match(after)
            if match is not None:
                return len(match.group(0))
            return len(after)
        return 0

    def format_value(self, value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "--"
        fmt = (self.format or "0").strip().lower()
        if fmt in ("hex", "0x"):
            return f"0x{int(round(value)):02X}"
        dec = self.decimals()
        if dec <= 0:
            return f"{round(value):.0f}"
        return f"{value:.{dec}f}"

    def fine_step(self) -> float:
        if self.fine is not None and self.fine > 0:
            return float(self.fine)
        # Estimate one LSB step from expression(1) - expression(0), guarding 1/x formulas.
        for a, b in ((1.0, 0.0), (2.0, 1.0)):
            try:
                step = abs(self.raw_to_eng(a) - self.raw_to_eng(b))
                if math.isfinite(step) and step > 0:
                    return step
            except (ZeroDivisionError, ValueError, OverflowError):
                continue
        return 1.0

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
    scalings: tuple[ScalingDef, ...] = ()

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
    swap_xy: bool = False
    flip_x: bool = False
    flip_y: bool = False
    userlevel: int = 1
    scalings: tuple[ScalingDef, ...] = ()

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
    def byte_length(self) -> int:
        if self.storage_type == "bloblist" and self.states:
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
        sr = (rows - 1 - row) if self.flip_y else row
        sc = (cols - 1 - col) if self.flip_x else col
        if self.swap_xy and self.type == "3D":
            return sc * rows + sr
        return sr * cols + sc

    def logical_coords(self, linear_idx: int) -> tuple[int, int]:
        """Inverse of ``storage_index``: map linear ROM element index to ``(row, col)``."""
        rows = self.rows
        cols = self.cols
        if self.swap_xy and self.type == "3D":
            sc = linear_idx // rows
            sr = linear_idx % rows
        else:
            sr = linear_idx // cols
            sc = linear_idx % cols
        row = (rows - 1 - sr) if self.flip_y else sr
        col = (cols - 1 - sc) if self.flip_x else sc
        return row, col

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


@dataclass(frozen=True)
class RomDefinition:
    rom_id: RomIdDef
    checksum_layout: ChecksumLayoutDef | None
    tables: tuple[TableDef, ...]
    xml_checksums: tuple[XmlChecksumDef, ...] = ()
    source_path: Path | None = None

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
        if not self.rom_id.internal_id_string:
            return False
        if self.rom_id.file_size > 0 and len(data) != self.rom_id.file_size:
            return False
        needle = self.rom_id.internal_id_string.encode("latin-1")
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
        name=str(raw.get("name", "")),
    )
    # Validate expressions eagerly at load time.
    _compile_expr(scaling.expression)
    _compile_expr(scaling.to_raw)
    return scaling


def _parse_scalings_list(
    raw_list: Any, primary: ScalingDef | None
) -> tuple[ScalingDef, ...]:
    items: list[ScalingDef] = []
    if isinstance(raw_list, list):
        for entry in raw_list:
            parsed = _parse_scaling_dict(entry)
            if parsed is not None:
                items.append(parsed)
    if primary is not None and not items:
        items.append(primary)
    elif primary is not None and items and items[0] != primary:
        items.insert(0, primary)
    return tuple(items)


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
    storage_type_raw = raw.get("storage_type")
    storage_type = (
        normalize_storage_type(storage_type_raw) if storage_type_raw is not None else None
    )
    static_raw = raw.get("static_values")
    static_values = tuple(static_raw) if static_raw is not None else None
    scaling = _parse_scaling_dict(raw.get("scaling")) or ScalingDef()
    scalings = _parse_scalings_list(raw.get("scalings"), scaling)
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
        scalings=scalings,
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


def _clamp_userlevel(raw: Any) -> int:
    if raw is None:
        return 1
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, min(5, val))


def _parse_table_dict(raw: dict[str, Any]) -> TableDef:
    table_type = str(raw["type"])
    if table_type not in ("3D", "2D", "1D", "Switch", "BitwiseSwitch"):
        raise ValueError(f"unsupported table type: {table_type!r}")
    storage_type = normalize_storage_type(raw["storage_type"])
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
    primary_scaling = _parse_scaling_dict(raw.get("scaling"))
    scalings = _parse_scalings_list(raw.get("scalings"), primary_scaling)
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
        scaling=primary_scaling,
        x_axis=_parse_axis_dict(raw.get("x_axis")),
        y_axis=_parse_axis_dict(raw.get("y_axis")),
        states=states,
        bits=bits,
        mirrors=_parse_mirrors(raw.get("mirrors"), address),
        swap_xy=bool(raw.get("swap_xy", False)),
        flip_x=bool(raw.get("flip_x", False)),
        flip_y=bool(raw.get("flip_y", False)),
        userlevel=_clamp_userlevel(raw.get("userlevel")),
        scalings=scalings,
    )


def parse_rom_definition_dict(
    raw: dict[str, Any], *, source_path: Path | None = None
) -> RomDefinition:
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
        year=str(rid.get("year", "")),
        flash_method=str(rid.get("flash_method", "")),
        checksum_module=str(rid.get("checksum_module", "")),
        offset=int(rid.get("offset", 0)),
    )
    checksum_layout = _parse_checksum_layout_dict(raw.get("checksum_layout"))
    tables = tuple(_parse_table_dict(item) for item in raw.get("tables", ()))
    return RomDefinition(
        rom_id=rom_id,
        checksum_layout=checksum_layout,
        tables=tables,
        source_path=source_path,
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
    roms = tuple(
        parse_rom_definition_dict(entry, source_path=source_path) for entry in raw_roms
    )
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source_path,
        roms=roms,
    )


def load_json_definition_pack(path: Path | str) -> RomDefinitionPack:
    """Load a project-native JSON ROM definition pack from a file, ZIP, or directory."""
    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(f"definition pack not found: {source}")
    if source.is_dir():
        candidate = source / DEFAULT_PACK_NAME
        if candidate.is_file():
            return load_json_definition_pack(candidate)
        json_files = sorted(source.glob("*.romdef.json"))
        if not json_files:
            raise FileNotFoundError(
                f"no {DEFAULT_PACK_NAME} or *.romdef.json found in {source}"
            )
        merged: list[RomDefinition] = []
        for file_path in json_files:
            sub = load_json_definition_pack(file_path)
            merged.extend(sub.roms)
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=tuple(merged),
        )
    if source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as archive:
            members = [
                name
                for name in archive.namelist()
                if not name.endswith("/")
                and not name.startswith("__MACOSX/")
                and "/__MACOSX/" not in name
                and not Path(name).name.startswith("._")
            ]
            candidates = [
                name
                for name in members
                if name.endswith(f"/{DEFAULT_PACK_NAME}") or name == DEFAULT_PACK_NAME
            ]
            if not candidates:
                candidates = [
                    name
                    for name in sorted(members)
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


def load_definition_pack(path: Path | str) -> RomDefinitionPack:
    """Load a ROM definition pack from JSON, RomRaider XML, ZIP, or directory."""
    from tools.can_dashboard.rom.providers import default_format_registry

    return default_format_registry().load(Path(path))


def default_definition_pack_path() -> Path | None:
    """Locate ``defs/vq-rom-defs.json`` when running from a repository checkout."""
    repo_root = Path(__file__).resolve().parents[3]
    candidate = repo_root / "defs" / DEFAULT_PACK_NAME
    if candidate.is_file():
        return candidate
    return None
