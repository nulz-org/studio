"""ROM definition data models, JSON pack loader, and safe JEP-compatible scaling evaluator.

Defines the canonical toolkit-free ROM data structures (``RomDefinitionPack``,
``RomDefinition``, ``TableDef``, ``AxisDef``, ``ScalingDef``), the safe AST
scaling expression evaluator, and the JSON definition loader (``schema_version = 1``).
Multi-format loading (including RomRaider ECU XML) is dispatched through
``nulz.rom.providers``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field, replace
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence
import zipfile

SCHEMA_VERSION = 1
DEFAULT_PACK_NAME = "rom-defs.json"
DEFAULT_INDEX_NAME = "index.json"
SHARDED_PACK_FORMAT = "sharded-v1"

MAX_SCALING_EXPR_LEN = 512
MAX_SCALING_AST_NODES = 128
MAX_POW_EXPONENT = 1000.0
MAX_BIT_SHIFT = 64
MAX_DEF_FILE_BYTES = 32 * 1024 * 1024
MAX_DEF_ZIP_TOTAL_BYTES = 128 * 1024 * 1024
MAX_DEF_ZIP_ENTRIES = 2048
MAX_STATIC_AXIS_LENGTH = 65536


def safe_read_file_bytes(path: Path, *, max_bytes: int = MAX_DEF_FILE_BYTES) -> bytes:
    """Read a regular file up to ``max_bytes``, rejecting special files and oversized inputs."""
    if not path.is_file():
        raise ValueError(f"definition source is not a regular file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(
            f"definition file {path.name!r} ({size} bytes) exceeds size limit ({max_bytes} bytes)"
        )
    with path.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(
            f"definition file {path.name!r} exceeds size limit ({max_bytes} bytes)"
        )
    return data


def safe_read_zip_member(
    archive: zipfile.ZipFile,
    member: str,
    *,
    max_file_bytes: int = MAX_DEF_FILE_BYTES,
    remaining_total_bytes: int = MAX_DEF_ZIP_TOTAL_BYTES,
) -> bytes:
    """Read one ZIP entry with streaming uncompressed byte limits to guard against ZIP bombs."""
    limit = min(max_file_bytes, remaining_total_bytes)
    if limit <= 0:
        raise ValueError(
            f"archive uncompressed size exceeds safety limit ({MAX_DEF_ZIP_TOTAL_BYTES} bytes)"
        )
    info = archive.getinfo(member)
    if info.file_size > limit:
        raise ValueError(
            f"archive member {member!r} ({info.file_size} bytes) exceeds safety limit ({limit} bytes)"
        )
    with archive.open(info, "r") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise ValueError(
            f"archive member {member!r} exceeds uncompressed size limit ({limit} bytes)"
        )
    return data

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


def normalize_endian(raw: str | None, *, default: str = "big") -> str:
    """Normalize endianness names to ``'big'`` or ``'little'``."""
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in ("big", "be", "big-endian"):
        return "big"
    if text in ("little", "le", "little-endian"):
        return "little"
    raise ValueError(f"unsupported endian: {raw!r}")


def parse_hex_bytes(raw: str, *, strict_single_token: bool = False) -> bytes:
    """Parse space-separated or contiguous hex byte strings (optional ``0x`` prefixes)."""
    tokens = raw.strip().split()
    if not tokens:
        return b""
    cleaned: list[str] = []
    for tok in tokens:
        if tok.lower().startswith("0x"):
            tok = tok[2:]
        if not tok:
            raise ValueError(f"empty hex token in {raw!r}")
        if len(tok) % 2 == 1:
            if strict_single_token and len(tokens) == 1 and len(tok) > 1:
                raise ValueError(f"odd-length hex string: {raw!r}")
            tok = "0" + tok
        cleaned.append(tok)
    return bytes.fromhex("".join(cleaned))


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


def _to_safe_bit_int(v: float) -> int:
    fv = float(v)
    if not math.isfinite(fv):
        raise ValueError(f"non-finite operand in bitwise expression: {fv}")
    if abs(fv) >= float(1 << 63):
        raise ValueError(f"bitwise operand {fv} out of safe 64-bit range")
    return int(fv)


def _bit_and(a: float, b: float) -> float:
    return float(_to_safe_bit_int(a) & _to_safe_bit_int(b))


def _bit_or(a: float, b: float) -> float:
    return float(_to_safe_bit_int(a) | _to_safe_bit_int(b))


def _bit_xor(a: float, b: float) -> float:
    return float(_to_safe_bit_int(a) ^ _to_safe_bit_int(b))


def _bit_lshift(a: float, b: float) -> float:
    shift = _to_safe_bit_int(b)
    if not (0 <= shift <= MAX_BIT_SHIFT):
        raise ValueError(f"bit shift {shift} out of safe range 0..{MAX_BIT_SHIFT}")
    return float(_to_safe_bit_int(a) << shift)


def _bit_rshift(a: float, b: float) -> float:
    shift = _to_safe_bit_int(b)
    if not (0 <= shift <= MAX_BIT_SHIFT):
        raise ValueError(f"bit shift {shift} out of safe range 0..{MAX_BIT_SHIFT}")
    return float(_to_safe_bit_int(a) >> shift)


def _bit_invert(a: float) -> float:
    return float(~_to_safe_bit_int(a))


def _safe_mod(a: float, b: float) -> float:
    fa = float(a)
    fb = float(b)
    if fb == 0.0:
        raise ZeroDivisionError("float modulo by zero")
    return float(math.fmod(fa, fb))


def _op_not(v: float) -> float:
    return 0.0 if float(v) else 1.0


def _op_bool(v: Any) -> float:
    return 1.0 if bool(v) else 0.0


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
    "log": ("__fn_log10", lambda v: float(math.log10(float(v))), 1, 1),
    "ln": ("__fn_ln", lambda v: float(math.log(float(v))), 1, 1),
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
    "__op_mod": _safe_mod,
    "__op_and": _bit_and,
    "__op_or": _bit_or,
    "__op_lshift": _bit_lshift,
    "__op_rshift": _bit_rshift,
    "__op_inv": _bit_invert,
    "__op_not": _op_not,
    "__op_bool": _op_bool,
    **{entry[0]: entry[1] for entry in _SAFE_FUNC_TABLE.values()},
}

_JEP_IF_RE = re.compile(r"\bif\s*\(", re.IGNORECASE)
_JEP_ELSE_RE = re.compile(r"\s*else\b", re.IGNORECASE)
_JEP_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_JEP_NUM_RE = re.compile(
    r"0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
)


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Return index of matching ``)`` for ``text[open_idx] == '('``, or -1."""
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _rewrite_jep_if(text: str) -> str:
    """Rewrite JEP ``if(cond, a, b)`` calls while preserving Python ``a if (cond) else b``."""
    out: list[str] = []
    pos = 0
    while pos < len(text):
        match = _JEP_IF_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        out.append(text[pos : match.start()])
        open_idx = match.end() - 1
        close_idx = _find_matching_paren(text, open_idx)
        if close_idx < 0:
            # Unmatched paren: rewrite so AST parse reports syntax error cleanly.
            out.append("__jep_if(")
            pos = match.end()
            continue
        inner = text[open_idx + 1 : close_idx]
        after = text[close_idx + 1 :]
        # Check for top-level comma inside (...) or absence of trailing `else`.
        has_top_comma = False
        depth = 0
        for ch in inner:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                has_top_comma = True
                break
        is_python_ternary = (not has_top_comma) and (_JEP_ELSE_RE.match(after) is not None)
        rewritten_inner = _rewrite_jep_if(inner)
        if is_python_ternary:
            out.append(text[match.start() : open_idx + 1])
            out.append(rewritten_inner)
            out.append(")")
        else:
            out.append("__jep_if(")
            out.append(rewritten_inner)
            out.append(")")
        pos = close_idx + 1
    return "".join(out)


def _scan_unary_operand_end(text: str, start: int) -> int:
    """Return end index of one JEP unary operand starting at ``start`` (or ``start`` if invalid)."""
    n = len(text)
    idx = start
    while idx < n and text[idx].isspace():
        idx += 1
    if idx >= n:
        return start
    ch = text[idx]
    if ch in ("+", "-", "~") or (ch == "!" and (idx + 1 >= n or text[idx + 1] != "=")):
        end = _scan_unary_operand_end(text, idx + 1)
        return end if end > idx + 1 else start
    if ch == "(":
        close_idx = _find_matching_paren(text, idx)
        return close_idx + 1 if close_idx >= 0 else start
    m_num = _JEP_NUM_RE.match(text, idx)
    if m_num is not None:
        return m_num.end()
    m_id = _JEP_IDENT_RE.match(text, idx)
    if m_id is not None:
        end = m_id.end()
        ws = end
        while ws < n and text[ws].isspace():
            ws += 1
        if ws < n and text[ws] == "(":
            close_idx = _find_matching_paren(text, ws)
            if close_idx >= 0:
                return close_idx + 1
        return end
    return start


def _rewrite_jep_not(text: str) -> str:
    """Rewrite JEP unary ``!expr`` to ``__jep_not(expr)`` preserving high unary precedence."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == "!" and (pos + 1 >= n or text[pos + 1] != "="):
            end = _scan_unary_operand_end(text, pos + 1)
            if end > pos + 1:
                operand = text[pos + 1 : end].strip()
                out.append(f"__jep_not({_rewrite_jep_not(operand)})")
                pos = end
                continue
        out.append(ch)
        pos += 1
    return "".join(out)


def _preprocess_jep_expr(expr: str) -> str:
    """Normalize a RomRaider JEP expression string before AST parsing.

    In RomRaider/JEP, ``^`` is exponentiation (higher precedence than ``*``/``/``),
    ``if(cond, a, b)`` is conditional selection, and ``&&``/``||``/``!`` are logical ops.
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
    if "&&" in text:
        text = text.replace("&&", " and ")
    if "||" in text:
        text = text.replace("||", " or ")
    if _JEP_IF_RE.search(text):
        text = _rewrite_jep_if(text)
    if "!" in text:
        text = _rewrite_jep_not(text)
    return text.strip()


def _rewrite_safe_node(node: ast.AST, expr: str) -> ast.expr:
    """Validate and rewrite an AST subtree into strictly sandboxed expression nodes."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(
                f"unsupported constant {node.value!r} in scaling expression {expr!r}"
            )
        try:
            fval = float(node.value)
        except OverflowError as exc:
            raise ValueError(
                f"numeric constant overflow in scaling expression {expr!r}"
            ) from exc
        if not math.isfinite(fval):
            raise ValueError(
                f"non-finite numeric constant in scaling expression {expr!r}"
            )
        return ast.Constant(value=fval)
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
        if isinstance(node.op, ast.Not):
            return ast.Call(
                func=ast.Name(id="__op_not", ctx=ast.Load()),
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
            ast.Mod: "__op_mod",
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
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv)
        ):
            return ast.BinOp(left=left, op=node.op, right=right)
        raise ValueError(
            f"unsupported binary operator {type(node.op).__name__} in {expr!r}"
        )
    if isinstance(node, ast.Compare):
        allowed_cmp = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)
        for op in node.ops:
            if not isinstance(op, allowed_cmp):
                raise ValueError(
                    f"unsupported comparison operator {type(op).__name__} in {expr!r}"
                )
        cmp_node = ast.Compare(
            left=_rewrite_safe_node(node.left, expr),
            ops=list(node.ops),
            comparators=[_rewrite_safe_node(c, expr) for c in node.comparators],
        )
        return ast.Call(
            func=ast.Name(id="__op_bool", ctx=ast.Load()),
            args=[cmp_node],
            keywords=[],
        )
    if isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise ValueError(
                f"unsupported boolean operator {type(node.op).__name__} in {expr!r}"
            )
        bool_node = ast.BoolOp(
            op=node.op,
            values=[_rewrite_safe_node(v, expr) for v in node.values],
        )
        return ast.Call(
            func=ast.Name(id="__op_bool", ctx=ast.Load()),
            args=[bool_node],
            keywords=[],
        )
    if isinstance(node, ast.IfExp):
        return ast.IfExp(
            test=_rewrite_safe_node(node.test, expr),
            body=_rewrite_safe_node(node.body, expr),
            orelse=_rewrite_safe_node(node.orelse, expr),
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
        if fname == "__jep_not":
            if len(node.args) != 1:
                raise ValueError(
                    f"operator '!' expects 1 operand, got {len(node.args)} in {expr!r}"
                )
            return ast.Call(
                func=ast.Name(id="__op_not", ctx=ast.Load()),
                args=[_rewrite_safe_node(node.args[0], expr)],
                keywords=[],
            )
        if fname == "__jep_if":
            if len(node.args) != 3:
                raise ValueError(
                    f"function 'if' expects 3 arguments, got {len(node.args)} in {expr!r}"
                )
            return ast.IfExp(
                test=_rewrite_safe_node(node.args[0], expr),
                body=_rewrite_safe_node(node.args[1], expr),
                orelse=_rewrite_safe_node(node.args[2], expr),
            )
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


_DECIMAL_FRAC_RE = re.compile(r"[0#,]*\.([0#]+)")
_PRINTF_FLOAT_RE = re.compile(r"^%[#0\-+ ]*\d*(?:\.(\d+))?[fFgGeE](%%?)?$")
_PRINTF_HEX_RE = re.compile(r"^(?:0[xX])?%[#0\-+ ]*(\d*)(?:\.(\d+))?([xX])$")
_PREFIX_HEX_RE = re.compile(r"^0[xX]([0#]+)$")
MAX_FORMAT_DECIMALS = 15
MAX_FORMAT_HEX_WIDTH = 32


@dataclass(frozen=True)
class ScalingDef:
    units: str = "raw"
    expression: str = "x"
    to_raw: str = "x"
    format: str = "0"
    fine: float | None = None
    coarse: float | None = None
    name: str = ""
    to_raw_defined: bool = True

    @property
    def is_writable(self) -> bool:
        return self.to_raw_defined or (self.expression or "").strip().lower() in ("", "x")

    def raw_to_eng(self, raw: int | float) -> float:
        return eval_scaling_expr(self.expression, float(raw))

    def eng_to_raw(self, eng: float) -> float:
        if not self.is_writable:
            raise ValueError(
                f"scaling {self.units!r} ({self.expression!r}) has no inverse "
                f"expression (to_byte/to_raw) and is read-only"
            )
        return eval_scaling_expr(self.to_raw, float(eng))

    def is_hex_format(self) -> bool:
        fmt = (self.format or "0").strip()
        low = fmt.lower()
        if low in ("hex", "0x"):
            return True
        return bool(_PREFIX_HEX_RE.match(fmt) or _PRINTF_HEX_RE.match(fmt))

    def _is_percent_format(self) -> bool:
        fmt = (self.format or "0").strip()
        if not fmt or fmt.startswith("%"):
            return False
        pos_fmt = fmt.split(";", 1)[0].rstrip()
        return pos_fmt.endswith("%")

    @property
    def is_percent_scaled(self) -> bool:
        """True when display multiplies by 100 and appends ``%`` (Java DecimalFormat ``0.0%``)."""
        return self._is_percent_format()

    def _has_literal_percent_suffix(self) -> bool:
        fmt = (self.format or "0").strip()
        m_printf = _PRINTF_FLOAT_RE.match(fmt)
        return bool(m_printf is not None and m_printf.group(2))

    @property
    def has_percent_suffix(self) -> bool:
        """True when formatted values end with ``%`` (scaled DecimalFormat or literal printf ``%%``)."""
        return self._is_percent_format() or self._has_literal_percent_suffix()

    def parse_display_value(self, text: str) -> float:
        """Parse a user-facing formatted value back into engineering units."""
        raw = str(text).strip()
        if not raw:
            raise ValueError("empty numeric value")
        has_pct = raw.endswith("%")
        if has_pct:
            if not self.has_percent_suffix:
                raise ValueError(f"unexpected '%' suffix in numeric value {text!r}")
            raw = raw[:-1].strip()
            if not raw:
                raise ValueError(f"empty numeric value in {text!r}")
        low = raw.lower()
        if low.startswith(("0x", "+0x", "-0x")):
            val = float(int(low, 16))
        else:
            val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"non-finite numeric value: {text!r}")
        if self.is_percent_scaled:
            val = val / 100.0
        return val

    def format_edit_value(self, value: float | None) -> str:
        """Format an engineering value for numeric/PCLink editors without ambiguous ``%`` suffixes."""
        if value is None or not math.isfinite(value):
            return ""
        if self.is_hex_format():
            return self.format_value(value)
        dec = self.decimals()
        if self.is_percent_scaled:
            dec = min(MAX_FORMAT_DECIMALS, dec + 2)
        if dec <= 0:
            rounded = round(value)
            return "0" if rounded == 0 else f"{rounded:.0f}"
        rounded_f = round(value, dec)
        if rounded_f == 0.0:
            rounded_f = 0.0
        return f"{rounded_f:.{dec}f}"

    def decimals(self) -> int:
        fmt = (self.format or "0").strip()
        m_printf = _PRINTF_FLOAT_RE.match(fmt)
        if m_printf is not None:
            prec = int(m_printf.group(1)) if m_printf.group(1) is not None else 6
            return max(0, min(MAX_FORMAT_DECIMALS, prec))
        if self.is_hex_format():
            return 0
        pos_fmt = fmt.split(";", 1)[0]
        match = _DECIMAL_FRAC_RE.search(pos_fmt)
        if match is not None:
            return max(0, min(MAX_FORMAT_DECIMALS, len(match.group(1))))
        return 0

    def format_value(self, value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "--"
        fmt = (self.format or "0").strip()
        low = fmt.lower()
        if low in ("hex", "0x"):
            iv = int(round(value))
            sign = "-" if iv < 0 else ""
            return f"{sign}0x{abs(iv):02X}"
        m_phex = _PREFIX_HEX_RE.match(fmt)
        if m_phex is not None:
            width = max(1, min(MAX_FORMAT_HEX_WIDTH, len(m_phex.group(1))))
            iv = int(round(value))
            sign = "-" if iv < 0 else ""
            return f"{sign}0x{abs(iv):0{width}X}"
        m_chex = _PRINTF_HEX_RE.match(fmt)
        if m_chex is not None:
            w1 = int(m_chex.group(1)) if m_chex.group(1) else 0
            w2 = int(m_chex.group(2)) if m_chex.group(2) else 0
            width = max(1, min(MAX_FORMAT_HEX_WIDTH, max(w1, w2) or 2))
            spec = m_chex.group(3)
            iv = int(round(value))
            sign = "-" if iv < 0 else ""
            return f"{sign}0x{abs(iv):0{width}{spec}}"
        is_pct = self._is_percent_format()
        literal_pct = self._has_literal_percent_suffix()
        display_val = value * 100.0 if is_pct else value
        if not math.isfinite(display_val):
            return "--"
        suffix = "%" if (is_pct or literal_pct) else ""
        dec = self.decimals()
        if dec <= 0:
            rounded = round(display_val)
            if rounded == 0:
                return f"0{suffix}"
            return f"{rounded:.0f}{suffix}"
        rounded_f = round(display_val, dec)
        if rounded_f == 0.0:
            rounded_f = 0.0
        return f"{rounded_f:.{dec}f}{suffix}"

    def fine_step(self) -> float:
        if self.fine is not None and math.isfinite(self.fine) and self.fine > 0:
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
        if self.coarse is not None and math.isfinite(self.coarse) and self.coarse > 0:
            return float(self.coarse)
        fine = self.fine_step()
        coarse = fine * 5.0
        return coarse if math.isfinite(coarse) and coarse > 0 else fine


@dataclass(frozen=True)
class LiveTuningTableMeta:
    """Live-tuning capability and binding metadata for one table, parameter, or axis."""

    capability: str = "flash_only"
    scalar_id: int | None = None
    sub_off: int | None = None
    linked_addresses: tuple[int, ...] = ()
    axis_mono: str | None = None
    map_slot: int | None = None

    @property
    def is_live_tunable(self) -> bool:
        return self.capability != "flash_only"


@dataclass(frozen=True)
class LiveTuningDirectScalarMeta:
    """Direct scalar or map-switching limiter shadow descriptor in ROM metadata."""

    scalar_id: int
    name: str
    rom_addr: int | None
    shadow_off: int
    width: int
    total_bytes: int
    allowed_sub_offs: tuple[int, ...] = (0,)
    reject_zero: bool = False
    requires_mscf: bool = False


@dataclass(frozen=True)
class LiveTuningRomMeta:
    """ROM-level live-tuning capabilities, pool bounds, and allowed calibration windows."""

    protocol: str = ""
    pool_size: int = 0
    max_slots: int = 0
    max_slot_length: int = 0
    staging_size: int = 0
    allowed_windows: tuple[tuple[int, int], ...] = ()
    direct_scalars: tuple[LiveTuningDirectScalarMeta, ...] = ()
    pool_base: int = 0
    config_addr: int | None = None

    def scalar_by_id(self, scalar_id: int) -> LiveTuningDirectScalarMeta | None:
        for spec in self.direct_scalars:
            if spec.scalar_id == scalar_id:
                return spec
        return None

    def contains_rom_range(self, address: int, length: int) -> bool:
        return length > 0 and any(
            start <= address and address + length <= end
            for start, end in self.allowed_windows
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
            self.is_switch
            and self.states
            and any(st.is_multi_segment for st in self.states)
        )

    @property
    def switch_regions(self) -> tuple[tuple[int, int], ...]:
        """Return ``((address, length), ...)`` regions owned by a Switch table."""
        if self.is_multi_segment_switch and self.states:
            return tuple(
                (addr, len(seg_data)) for addr, seg_data in self.states[0].segments
            )
        return tuple((addr, self.byte_length) for addr in self.all_addresses)

    @property
    def byte_length(self) -> int:
        if self.is_multi_segment_switch and self.states:
            return sum(len(seg_data) for _addr, seg_data in self.states[0].segments)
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
                needle = parse_hex_bytes(
                    self.rom_id.internal_id_hex, strict_single_token=True
                )
            except ValueError:
                return False
        elif self.rom_id.internal_id_string:
            try:
                needle = self.rom_id.internal_id_string.encode("latin-1")
            except UnicodeEncodeError:
                return False
        if not needle:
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


@dataclass(frozen=True)
class RomSupersession:
    """Declared fail-closed ROM supersession rule (source -> target)."""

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

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("RomSupersession.source must be a non-empty string")
        if not isinstance(self.target, str) or not self.target.strip():
            raise ValueError("RomSupersession.target must be a non-empty string")
        norm_source = self.source.strip().upper()
        norm_target = self.target.strip().upper()
        norm_source_tok = _normalize_rom_id_token(norm_source)
        norm_target_tok = _normalize_rom_id_token(norm_target)
        if not norm_source_tok:
            raise ValueError(
                f"RomSupersession.source must contain alphanumeric characters, got {self.source!r}"
            )
        if not norm_target_tok:
            raise ValueError(
                f"RomSupersession.target must contain alphanumeric characters, got {self.target!r}"
            )
        if norm_source == norm_target or norm_source_tok == norm_target_tok:
            raise ValueError(
                f"RomSupersession source and target cannot be identical ({norm_source!r})"
            )
        object.__setattr__(self, "source", norm_source)
        object.__setattr__(self, "target", norm_target)

        for str_attr, default_val in (
            ("kind", "factory-update"),
            ("mcu", ""),
            ("trim_scope", ""),
            ("tcm_pairing_note", ""),
            ("evidence", ""),
        ):
            raw_str = getattr(self, str_attr)
            if raw_str is None:
                cleaned_str = default_val
            elif isinstance(raw_str, str):
                cleaned_str = raw_str.strip() or default_val
            else:
                raise ValueError(
                    f"RomSupersession.{str_attr} must be a string, got {raw_str!r}"
                )
            object.__setattr__(self, str_attr, cleaned_str)

        for attr_name in ("flash_size", "splice_offset", "bootloader_hash_start", "bootloader_hash_end"):
            val = getattr(self, attr_name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(
                    f"RomSupersession.{attr_name} must be an integer, got {val!r}"
                )
            if val < 0:
                raise ValueError(
                    f"RomSupersession.{attr_name} must be non-negative, got {val!r}"
                )

        if self.flash_size > 0 and self.splice_offset > self.flash_size:
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: "
                f"splice_offset ({self.splice_offset:#x}) exceeds flash_size ({self.flash_size:#x})"
            )
        if self.splice_offset > 0 and self.bootloader_hash_end > 0 and self.bootloader_hash_end > self.splice_offset:
            raise ValueError(
                f"RomSupersession {norm_source}->{norm_target}: "
                f"bootloader_hash_end ({self.bootloader_hash_end:#x}) exceeds splice_offset ({self.splice_offset:#x})"
            )

        if not isinstance(self.requires_full_write, bool):
            raise ValueError(
                f"RomSupersession.requires_full_write must be a bool, got {self.requires_full_write!r}"
            )

        norm_keys: list[int] = []
        seen_keys: set[int] = set()
        for key in self.required_key32:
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
        object.__setattr__(self, "required_key32", tuple(norm_keys))

        norm_hashes: list[str] = []
        seen_hashes: set[str] = set()
        for digest in self.allowed_bootloader_sha256:
            if not isinstance(digest, str):
                raise ValueError(
                    f"RomSupersession.allowed_bootloader_sha256 entries must be hex strings, got {digest!r}"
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
        object.__setattr__(self, "allowed_bootloader_sha256", tuple(norm_hashes))

        if norm_hashes:
            if self.bootloader_hash_end <= self.bootloader_hash_start:
                raise ValueError(
                    f"RomSupersession {norm_source}->{norm_target}: "
                    f"bootloader_hash_end ({self.bootloader_hash_end:#x}) must be > "
                    f"bootloader_hash_start ({self.bootloader_hash_start:#x}) when allowed_bootloader_sha256 is set"
                )
            if self.flash_size > 0 and self.bootloader_hash_end > self.flash_size:
                raise ValueError(
                    f"RomSupersession {norm_source}->{norm_target}: "
                    f"bootloader_hash_end ({self.bootloader_hash_end:#x}) exceeds flash_size ({self.flash_size:#x})"
                )
        elif self.bootloader_hash_start > 0 or self.bootloader_hash_end > 0:
            if self.bootloader_hash_end <= self.bootloader_hash_start:
                raise ValueError(
                    f"RomSupersession {norm_source}->{norm_target}: "
                    f"bootloader_hash_end ({self.bootloader_hash_end:#x}) must be > "
                    f"bootloader_hash_start ({self.bootloader_hash_start:#x})"
                )
            if self.flash_size > 0 and self.bootloader_hash_end > self.flash_size:
                raise ValueError(
                    f"RomSupersession {norm_source}->{norm_target}: "
                    f"bootloader_hash_end ({self.bootloader_hash_end:#x}) exceeds flash_size ({self.flash_size:#x})"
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
        for _key, entry in mapping.items():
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
    if not supersessions or not source_rom_id or not target_rom_id:
        return None
    matches: list[RomSupersession] = []
    for entry in supersessions.values():
        if rom_ids_compatible(
            entry.source, source_rom_id, part_prefixes=part_prefixes
        ) and rom_ids_compatible(
            entry.target, target_rom_id, part_prefixes=part_prefixes
        ):
            matches.append(entry)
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


def _parse_scaling_dict(raw: dict[str, Any] | None) -> ScalingDef | None:
    if raw is None:
        return None
    expr = str(raw.get("expression", "x"))
    raw_to_raw = raw.get("to_raw")
    to_raw_present = raw_to_raw is not None and str(raw_to_raw).strip() != ""
    to_raw = str(raw_to_raw) if to_raw_present else "x"
    fine_raw = raw.get("fine")
    coarse_raw = raw.get("coarse")
    fine = float(fine_raw) if fine_raw is not None else None
    coarse = float(coarse_raw) if coarse_raw is not None else None
    if fine is not None and not math.isfinite(fine):
        fine = None
    if coarse is not None and not math.isfinite(coarse):
        coarse = None
    scaling = ScalingDef(
        units=str(raw.get("units", "raw")),
        expression=expr,
        to_raw=to_raw,
        format=str(raw.get("format", "0")),
        fine=fine,
        coarse=coarse,
        name=str(raw.get("name", "")),
        to_raw_defined=to_raw_present or expr.strip().lower() in ("", "x"),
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
    if primary is not None:
        if not items:
            items.append(primary)
        elif items[0] != primary:
            items = [primary, *[s for s in items if s != primary]]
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


def _parse_live_tuning_table_meta(
    raw: dict[str, Any] | None,
) -> LiveTuningTableMeta | None:
    if raw is None or not isinstance(raw, dict):
        return None
    linked_raw = raw.get("linked_addresses") or ()
    linked = tuple(int(addr) for addr in linked_raw)
    scalar_id_raw = raw.get("scalar_id")
    sub_off_raw = raw.get("sub_off")
    axis_mono_raw = raw.get("axis_mono")
    map_slot_raw = raw.get("map_slot")
    return LiveTuningTableMeta(
        capability=str(raw.get("capability", "flash_only")),
        scalar_id=int(scalar_id_raw) if scalar_id_raw is not None else None,
        sub_off=int(sub_off_raw) if sub_off_raw is not None else None,
        linked_addresses=linked,
        axis_mono=str(axis_mono_raw) if axis_mono_raw is not None else None,
        map_slot=int(map_slot_raw) if map_slot_raw is not None else None,
    )


def _parse_live_tuning_rom_meta(
    raw: dict[str, Any] | None,
) -> LiveTuningRomMeta | None:
    if raw is None or not isinstance(raw, dict):
        return None
    windows_raw = raw.get("allowed_windows") or ()
    windows = tuple((int(pair[0]), int(pair[1])) for pair in windows_raw)
    scalars: list[LiveTuningDirectScalarMeta] = []
    for item in raw.get("direct_scalars") or ():
        if not isinstance(item, dict):
            continue
        rom_addr_raw = item.get("rom_addr")
        width = int(item.get("width", 1))
        total_raw = item.get("total_bytes")
        allowed_raw = item.get("allowed_sub_offs")
        scalars.append(
            LiveTuningDirectScalarMeta(
                scalar_id=int(item["scalar_id"]),
                name=str(item.get("name", "")),
                rom_addr=int(rom_addr_raw) if rom_addr_raw is not None else None,
                shadow_off=int(item.get("shadow_off", 0)),
                width=width,
                total_bytes=int(total_raw) if total_raw is not None else width,
                allowed_sub_offs=(
                    tuple(int(off) for off in allowed_raw)
                    if allowed_raw is not None
                    else (0,)
                ),
                reject_zero=bool(item.get("reject_zero", False)),
                requires_mscf=bool(item.get("requires_mscf", False)),
            )
        )
    pool_base_raw = raw.get("pool_base")
    config_addr_raw = raw.get("config_addr")
    if config_addr_raw is None:
        config_addr: int | None = None
    elif isinstance(config_addr_raw, bool):
        raise ValueError(
            f"live_tuning.config_addr must be an integer, got {config_addr_raw!r}"
        )
    elif isinstance(config_addr_raw, str):
        config_addr = int(config_addr_raw.strip(), 0)
    else:
        config_addr = int(config_addr_raw)
    if config_addr is not None and config_addr < 0:
        raise ValueError(
            f"live_tuning.config_addr must be non-negative, got {config_addr!r}"
        )
    return LiveTuningRomMeta(
        protocol=str(raw.get("protocol", "")),
        pool_size=int(raw.get("pool_size", 0)),
        max_slots=int(raw.get("max_slots", 0)),
        max_slot_length=int(raw.get("max_slot_length", 0)),
        staging_size=int(raw.get("staging_size", 0)),
        allowed_windows=windows,
        direct_scalars=tuple(scalars),
        pool_base=int(pool_base_raw) if pool_base_raw is not None else 0,
        config_addr=config_addr,
    )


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
    if static_values is not None and len(static_values) > MAX_STATIC_AXIS_LENGTH:
        raise ValueError(
            f"static axis values length {len(static_values)} exceeds safety limit "
            f"{MAX_STATIC_AXIS_LENGTH}"
        )
    scaling = _parse_scaling_dict(raw.get("scaling")) or ScalingDef()
    scalings = _parse_scalings_list(raw.get("scalings"), scaling)
    address = int(raw["address"]) if raw.get("address") is not None else None
    if address is not None and address < 0:
        raise ValueError(f"axis address must be non-negative, got {address!r}")
    length = int(raw.get("length", 0))
    if length < 0:
        raise ValueError(f"axis length must be non-negative, got {length!r}")
    if kind == "static" and length > MAX_STATIC_AXIS_LENGTH:
        raise ValueError(
            f"static axis length {length} exceeds safety limit {MAX_STATIC_AXIS_LENGTH}"
        )
    endian = normalize_endian(raw.get("endian"), default="big")
    mirrors = _parse_mirrors(raw.get("mirrors"), address) if kind == "rom" else ()
    return AxisDef(
        kind=kind,
        name=str(raw.get("name", "Axis")),
        address=address,
        storage_type=storage_type,
        endian=endian,
        length=length,
        scaling=scaling,
        static_values=static_values,
        logparam=raw.get("logparam"),
        channel_key=raw.get("channel_key"),
        mirrors=mirrors,
        description=str(raw.get("description") or ""),
        scalings=scalings,
        flip=bool(raw.get("flip", False)),
        live_tuning=_parse_live_tuning_table_meta(raw.get("live_tuning")),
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
    states: tuple[SwitchStateDef, ...] | None = None
    if states_raw is not None:
        parsed_states: list[SwitchStateDef] = []
        for item in states_raw:
            sname = str(item["name"])
            segs_raw = item.get("segments")
            if segs_raw is not None:
                if table_type != "Switch":
                    raise ValueError(
                        f"table {raw.get('name')!r} ({table_type}) cannot define state segments; "
                        f"multi-segment states are only supported on Switch tables"
                    )
                if not isinstance(segs_raw, list) or not segs_raw:
                    raise ValueError(
                        f"switch table {raw.get('name')!r} state {sname!r} segments must be a non-empty list"
                    )
                segs: list[tuple[int, bytes]] = []
                covered: list[tuple[int, int]] = []
                for seg in segs_raw:
                    if not isinstance(seg, dict):
                        raise ValueError(
                            f"switch table {raw.get('name')!r} state {sname!r} segment must be an object"
                        )
                    seg_addr_raw = seg.get("address")
                    if seg_addr_raw is None or isinstance(seg_addr_raw, bool):
                        raise ValueError(
                            f"switch table {raw.get('name')!r} state {sname!r} segment has invalid address {seg_addr_raw!r}"
                        )
                    seg_addr = (
                        int(seg_addr_raw.strip(), 0)
                        if isinstance(seg_addr_raw, str)
                        else int(seg_addr_raw)
                    )
                    if seg_addr < 0:
                        raise ValueError(
                            f"switch table {raw.get('name')!r} state {sname!r} segment address must be non-negative, got {seg_addr!r}"
                        )
                    raw_hex = (
                        seg["data_hex"]
                        if "data_hex" in seg and seg["data_hex"] is not None
                        else seg.get("data")
                    )
                    if raw_hex is None:
                        raise ValueError(
                            f"switch table {raw.get('name')!r} state {sname!r} segment missing data"
                        )
                    seg_bytes = parse_hex_bytes(str(raw_hex), strict_single_token=True)
                    if not seg_bytes:
                        raise ValueError(
                            f"switch table {raw.get('name')!r} state {sname!r} has empty segment data"
                        )
                    seg_end = seg_addr + len(seg_bytes)
                    for prev_start, prev_end in covered:
                        if seg_addr < prev_end and prev_start < seg_end:
                            raise ValueError(
                                f"switch table {raw.get('name')!r} state {sname!r} has overlapping segments "
                                f"[0x{seg_addr:X}, 0x{seg_end:X}) and [0x{prev_start:X}, 0x{prev_end:X})"
                            )
                    covered.append((seg_addr, seg_end))
                    segs.append((seg_addr, seg_bytes))
                parsed_states.append(
                    SwitchStateDef(
                        name=sname,
                        data=b"".join(sb for _sa, sb in segs),
                        segments=tuple(segs),
                    )
                )
            else:
                raw_hex = (
                    item["data_hex"]
                    if "data_hex" in item and item["data_hex"] is not None
                    else item.get("data", "")
                )
                parsed_states.append(
                    SwitchStateDef(
                        name=sname,
                        data=parse_hex_bytes(str(raw_hex), strict_single_token=True),
                    )
                )
        states = tuple(parsed_states)
    if states is not None and states:
        has_multi = any(st.is_multi_segment for st in states)
        has_single = any(not st.is_multi_segment for st in states)
        if has_multi and has_single:
            raise ValueError(
                f"switch table {raw.get('name')!r} cannot mix single-region and multi-segment states"
            )
        if has_multi:
            expected_layout = tuple(
                (addr, len(sb)) for addr, sb in states[0].segments
            )
            for st in states[1:]:
                layout = tuple((addr, len(sb)) for addr, sb in st.segments)
                if layout != expected_layout:
                    raise ValueError(
                        f"switch table {raw.get('name')!r} state {st.name!r} has mismatched "
                        f"segment layout {layout!r} != {expected_layout!r}"
                    )
        else:
            expected_len = len(states[0].data)
            if expected_len <= 0:
                raise ValueError(f"switch table {raw.get('name')!r} has empty state data")
            for st in states[1:]:
                if len(st.data) != expected_len:
                    raise ValueError(
                        f"switch table {raw.get('name')!r} has inconsistent state lengths "
                        f"({len(st.data)} != {expected_len})"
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
    if bits is not None:
        max_bits = STORAGE_WIDTHS[storage_type] * 8
        for b in bits:
            if not (0 <= b.position < max_bits):
                raise ValueError(
                    f"bit position {b.position} out of range 0..{max_bits - 1} for {storage_type!r}"
                )
    raw_address = raw.get("address")
    if raw_address is None and states and states[0].is_multi_segment:
        address = states[0].segments[0][0]
    else:
        address = int(raw_address)
    if address < 0:
        raise ValueError(f"table address must be non-negative, got {address!r}")
    size_x = int(raw.get("size_x", 1))
    size_y = int(raw.get("size_y", 1))
    if size_x <= 0 or size_y <= 0:
        raise ValueError(f"table dimensions must be positive, got {size_x}x{size_y}")
    if table_type in ("1D", "2D", "BitwiseSwitch") and size_y != 1:
        raise ValueError(
            f"{table_type} table {raw.get('name')!r} must have size_y == 1, got {size_y}"
        )
    endian = normalize_endian(raw.get("endian"), default="big")
    primary_scaling = _parse_scaling_dict(raw.get("scaling"))
    scalings = _parse_scalings_list(raw.get("scalings"), primary_scaling)
    mirrors = _parse_mirrors(raw.get("mirrors"), address)
    if states and any(st.is_multi_segment for st in states) and raw.get("mirrors"):
        raise ValueError(
            f"multi-segment switch table {raw.get('name')!r} cannot define mirrors"
        )
    return TableDef(
        id=str(raw["id"]),
        type=table_type,
        name=str(raw["name"]),
        category=str(raw.get("category", "General")),
        description=str(raw.get("description", "")),
        address=address,
        storage_type=storage_type,
        endian=endian,
        size_x=size_x,
        size_y=size_y,
        bit_mask=int(raw["bit_mask"]) if raw.get("bit_mask") is not None else None,
        scaling=primary_scaling,
        x_axis=_parse_axis_dict(raw.get("x_axis")),
        y_axis=_parse_axis_dict(raw.get("y_axis")),
        states=states,
        bits=bits,
        mirrors=mirrors,
        swap_xy=bool(raw.get("swap_xy", False)),
        flip_x=bool(raw.get("flip_x", False)),
        flip_y=bool(raw.get("flip_y", False)),
        userlevel=_clamp_userlevel(raw.get("userlevel")),
        scalings=scalings,
        live_tuning=_parse_live_tuning_table_meta(raw.get("live_tuning")),
    )


def _parse_int_or_hex(raw: Any, field_name: str, *, default: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be an integer, got {raw!r}")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{field_name} must be an integer, got {raw!r}")
        try:
            return int(text, 0)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be an integer, got {raw!r}") from exc
    raise ValueError(f"{field_name} must be an integer, got {raw!r}")


def _parse_optional_str_field(
    raw: Any, field_name: str, *, default: str = ""
) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a string or null, got {raw!r}")
    return raw.strip() or default


def _parse_supersession_dict(raw: Any, *, key_source: str | None = None) -> RomSupersession:
    if not isinstance(raw, dict):
        raise ValueError(f"supersession entry must be a JSON object, got {type(raw).__name__}")
    raw_source = raw.get("source")
    if key_source is not None:
        if raw_source is not None:
            if not isinstance(raw_source, str) or raw_source.strip().upper() != key_source.strip().upper():
                raise ValueError(
                    f"supersession object source {raw_source!r} does not match key {key_source!r}"
                )
        source_val = key_source
    else:
        source_val = raw_source
    if not isinstance(source_val, str) or not source_val.strip():
        raise ValueError("supersession entry missing non-empty 'source'")
    target_val = raw.get("target")
    if not isinstance(target_val, str) or not target_val.strip():
        raise ValueError(f"supersession entry {source_val!r} missing non-empty 'target'")

    kind_val = _parse_optional_str_field(
        raw.get("kind"), f"supersession[{source_val}].kind", default="factory-update"
    )
    mcu_val = _parse_optional_str_field(
        raw.get("mcu"), f"supersession[{source_val}].mcu", default=""
    )
    trim_scope_val = _parse_optional_str_field(
        raw.get("trim_scope"), f"supersession[{source_val}].trim_scope", default=""
    )
    tcm_note_val = _parse_optional_str_field(
        raw.get("tcm_pairing_note"), f"supersession[{source_val}].tcm_pairing_note", default=""
    )
    evidence_val = _parse_optional_str_field(
        raw.get("evidence"), f"supersession[{source_val}].evidence", default=""
    )

    req_keys_raw = raw.get("required_key32", ())
    if req_keys_raw is None:
        req_keys_raw = ()
    if not isinstance(req_keys_raw, (list, tuple)):
        raise ValueError(
            f"supersession {source_val!r} 'required_key32' must be a list of 32-bit integers"
        )
    required_key32 = tuple(
        _parse_int_or_hex(k, f"supersession[{source_val}].required_key32")
        for k in req_keys_raw
    )

    hashes_raw = raw.get("allowed_bootloader_sha256", ())
    if hashes_raw is None:
        hashes_raw = ()
    if not isinstance(hashes_raw, (list, tuple)):
        raise ValueError(
            f"supersession {source_val!r} 'allowed_bootloader_sha256' must be a list of SHA-256 hex strings"
        )
    allowed_hashes = tuple(hashes_raw)

    req_full = raw.get("requires_full_write", True)
    if not isinstance(req_full, bool):
        raise ValueError(
            f"supersession {source_val!r} 'requires_full_write' must be a boolean, got {req_full!r}"
        )

    return RomSupersession(
        source=source_val,
        target=target_val,
        kind=kind_val,
        mcu=mcu_val,
        flash_size=_parse_int_or_hex(raw.get("flash_size"), f"supersession[{source_val}].flash_size", default=0),
        splice_offset=_parse_int_or_hex(raw.get("splice_offset"), f"supersession[{source_val}].splice_offset", default=0),
        bootloader_hash_start=_parse_int_or_hex(
            raw.get("bootloader_hash_start"),
            f"supersession[{source_val}].bootloader_hash_start",
            default=0,
        ),
        bootloader_hash_end=_parse_int_or_hex(
            raw.get("bootloader_hash_end"),
            f"supersession[{source_val}].bootloader_hash_end",
            default=0,
        ),
        required_key32=required_key32,
        allowed_bootloader_sha256=allowed_hashes,
        requires_full_write=req_full,
        trim_scope=trim_scope_val,
        tcm_pairing_note=tcm_note_val,
        evidence=evidence_val,
    )


def _parse_supersessions_section(raw: Any) -> dict[str, RomSupersession]:
    if raw is None:
        return {}
    entries: list[RomSupersession] = []
    if isinstance(raw, list):
        for item in raw:
            entries.append(_parse_supersession_dict(item))
    elif isinstance(raw, dict):
        for key, item in raw.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"supersessions object key must be a non-empty string, got {key!r}")
            entries.append(_parse_supersession_dict(item, key_source=key))
    else:
        raise ValueError(
            f"'supersessions' must be a list or object, got {type(raw).__name__}"
        )
    merged: dict[str, RomSupersession] = {}
    for entry in entries:
        merged = merge_supersessions(merged, {entry.source: entry})
    return merged


def _parse_rom_definition_raw(
    raw: dict[str, Any], *, source_path: Path | None = None
) -> tuple[RomDefinition, str | None]:
    if not isinstance(raw, dict):
        raise ValueError(f"ROM definition entry must be a JSON object, got {type(raw).__name__}")
    rid = raw["rom_id"]
    internal_id_address = int(rid["internal_id_address"])
    if internal_id_address < 0:
        raise ValueError(
            f"internal_id_address must be non-negative, got {internal_id_address!r}"
        )
    file_size = int(rid["file_size"])
    if file_size < 0:
        raise ValueError(f"file_size must be non-negative, got {file_size!r}")
    rom_id = RomIdDef(
        xmlid=str(rid["xmlid"]),
        internal_id_address=internal_id_address,
        internal_id_string=str(rid.get("internal_id_string", "")),
        ecu_id=str(rid.get("ecu_id", "")),
        case_id=str(rid.get("case_id", "")),
        make=str(rid.get("make", "")),
        model=str(rid.get("model", "")),
        submodel=str(rid.get("submodel", "")),
        market=str(rid.get("market", "")),
        transmission=str(rid.get("transmission", "")),
        memmodel=str(rid.get("memmodel", "")),
        endian=str(rid.get("endian", "big")),
        file_size=file_size,
        year=str(rid.get("year", "")),
        flash_method=str(rid.get("flash_method", "")),
        checksum_module=str(rid.get("checksum_module", "")),
        offset=int(rid.get("offset", 0)),
        internal_id_hex=str(rid.get("internal_id_hex", "")),
    )
    inherits_raw = raw.get("inherits_tables_from")
    inherits_from: str | None = None
    if inherits_raw is not None:
        if not isinstance(inherits_raw, str) or not inherits_raw.strip():
            raise ValueError(
                f"ROM {rom_id.xmlid!r} 'inherits_tables_from' must be a non-empty string, got {inherits_raw!r}"
            )
        inherits_from = inherits_raw.strip()

    raw_tables = raw.get("tables")
    if raw_tables is not None and not isinstance(raw_tables, list):
        raise ValueError(
            f"ROM {rom_id.xmlid!r} 'tables' must be a list, got {type(raw_tables).__name__}"
        )
    if inherits_from is not None and raw_tables:
        raise ValueError(
            f"ROM {rom_id.xmlid!r} cannot specify both 'inherits_tables_from' "
            f"({inherits_from!r}) and non-empty 'tables'"
        )

    checksum_layout = _parse_checksum_layout_dict(raw.get("checksum_layout"))
    tables = tuple(_parse_table_dict(item) for item in (raw_tables or ()))
    live_tuning = _parse_live_tuning_rom_meta(raw.get("live_tuning"))
    return (
        RomDefinition(
            rom_id=rom_id,
            checksum_layout=checksum_layout,
            tables=tables,
            source_path=source_path,
            live_tuning=live_tuning,
        ),
        inherits_from,
    )


def _resolve_inherited_tables(
    raw_entries: Sequence[tuple[RomDefinition, str | None]],
) -> tuple[RomDefinition, ...]:
    """Resolve ``inherits_tables_from`` references across a merged set of ROM definitions."""
    by_xmlid: dict[str, tuple[RomDefinition, str | None]] = {}
    for rom, inherits_from in raw_entries:
        key = rom.rom_id.xmlid.strip().upper()
        if not key:
            raise ValueError("ROM definition entry has empty rom_id.xmlid")
        if key in by_xmlid:
            raise ValueError(
                f"duplicate ROM xmlid {rom.rom_id.xmlid!r} in definition pack"
            )
        by_xmlid[key] = (rom, inherits_from)

    resolved: list[RomDefinition] = []
    for rom, inherits_from in raw_entries:
        if inherits_from is None:
            resolved.append(rom)
            continue
        self_key = rom.rom_id.xmlid.strip().upper()
        base_key = inherits_from.strip().upper()
        if base_key == self_key:
            raise ValueError(
                f"ROM {rom.rom_id.xmlid!r} cannot inherit tables from itself"
            )
        base_entry = by_xmlid.get(base_key)
        if base_entry is None:
            raise ValueError(
                f"ROM {rom.rom_id.xmlid!r} inherits tables from unknown base {inherits_from!r}"
            )
        base_rom, base_inherits_from = base_entry
        if base_inherits_from is not None:
            raise ValueError(
                f"ROM {rom.rom_id.xmlid!r} cannot inherit tables from {inherits_from!r}, "
                f"which itself declares 'inherits_tables_from' ({base_inherits_from!r}); "
                f"cycles and multi-hop table inheritance are not allowed"
            )
        resolved.append(replace(rom, tables=base_rom.tables))
    return tuple(resolved)


def parse_rom_definition_dict(
    raw: dict[str, Any], *, source_path: Path | None = None
) -> RomDefinition:
    rom, inherits_from = _parse_rom_definition_raw(raw, source_path=source_path)
    if inherits_from is not None:
        raise ValueError(
            f"ROM {rom.rom_id.xmlid!r} uses 'inherits_tables_from' ({inherits_from!r}) "
            f"and must be parsed via parse_definition_pack_document or load_json_definition_pack"
        )
    return rom


def _parse_pack_document_raw(
    document: dict[str, Any], *, source_path: Path | None = None
) -> tuple[list[tuple[RomDefinition, str | None]], dict[str, RomSupersession]]:
    if not isinstance(document, dict):
        raise ValueError("definition pack root must be a JSON object")
    version = document.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported definition pack schema_version {version!r}, expected {SCHEMA_VERSION}"
        )
    raw_roms = document.get("roms")
    if raw_roms is not None and not isinstance(raw_roms, list):
        raise ValueError("definition pack 'roms' must be an array")
    supersessions = _parse_supersessions_section(document.get("supersessions"))
    if (not raw_roms) and (not supersessions):
        raise ValueError(
            "definition pack must contain a non-empty 'roms' array or 'supersessions'"
        )
    entries = [
        _parse_rom_definition_raw(entry, source_path=source_path)
        for entry in (raw_roms or ())
    ]
    return entries, supersessions


def _is_sharded_index_doc(document: Any) -> bool:
    return isinstance(document, dict) and document.get("pack_format") == SHARDED_PACK_FORMAT


def is_sharded_index_file(path: Path) -> bool:
    """Return True when ``path`` is a readable ``sharded-v1`` ROM definition pack index."""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        raw = safe_read_file_bytes(path)
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return False
    return _is_sharded_index_doc(doc)


def is_sharded_index_zip_member(archive: zipfile.ZipFile, member: str) -> bool:
    """Return True when ZIP ``member`` decodes as a ``sharded-v1`` index document."""
    try:
        raw = safe_read_zip_member(archive, member)
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, KeyError, UnicodeError, ValueError, json.JSONDecodeError, zipfile.BadZipFile):
        return False
    return _is_sharded_index_doc(doc)


def _validate_shard_filename(raw: Any, *, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"sharded index {field_name} must be a non-empty filename string")
    name = raw.strip()
    if (
        "/" in name
        or "\\" in name
        or name in (".", "..")
        or ".." in name
        or name.startswith("._")
        or not name.endswith(".json")
    ):
        raise ValueError(
            f"sharded index {field_name} must be a plain .json filename without path traversal, got {raw!r}"
        )
    return name


def _parse_sharded_index(
    document: dict[str, Any], *, source_label: str
) -> tuple[list[tuple[str, tuple[str, ...]]], str | None, dict[str, str]]:
    """Validate a ``sharded-v1`` index document.

    Returns ``(shards, supersessions_file, rom_to_shard)`` where ``shards`` is
    a list of ``(filename, rom_xmlids)`` tuples in manifest order and
    ``rom_to_shard`` maps uppercase ROM xmlid to its shard filename.
    """
    version = document.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ValueError(
            f"{source_label}: unsupported definition pack schema_version {version!r}, "
            f"expected {SCHEMA_VERSION}"
        )
    if document.get("pack_format") != SHARDED_PACK_FORMAT:
        raise ValueError(
            f"{source_label}: unsupported pack_format {document.get('pack_format')!r}, "
            f"expected {SHARDED_PACK_FORMAT!r}"
        )
    raw_shards = document.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise ValueError(f"{source_label}: sharded index must contain a non-empty 'shards' array")

    shards: list[tuple[str, tuple[str, ...]]] = []
    seen_files: set[str] = set()
    rom_to_shard: dict[str, str] = {}
    for idx, entry in enumerate(raw_shards):
        if not isinstance(entry, dict):
            raise ValueError(f"{source_label}: shards[{idx}] must be an object")
        filename = _validate_shard_filename(entry.get("file"), field_name=f"shards[{idx}].file")
        if filename in seen_files:
            raise ValueError(f"{source_label}: duplicate shard file {filename!r}")
        seen_files.add(filename)
        raw_roms = entry.get("roms")
        if not isinstance(raw_roms, list) or not raw_roms:
            raise ValueError(
                f"{source_label}: shards[{idx}] ({filename}) must list a non-empty 'roms' array"
            )
        shard_roms: list[str] = []
        for rom_item in raw_roms:
            if not isinstance(rom_item, str) or not rom_item.strip():
                raise ValueError(
                    f"{source_label}: shards[{idx}] ({filename}) contains invalid ROM id {rom_item!r}"
                )
            xmlid = rom_item.strip()
            norm = xmlid.upper()
            if norm in rom_to_shard:
                raise ValueError(
                    f"{source_label}: duplicate ROM {xmlid!r} across shards "
                    f"({rom_to_shard[norm]!r} and {filename!r})"
                )
            rom_to_shard[norm] = filename
            shard_roms.append(xmlid)
        shards.append((filename, tuple(shard_roms)))

    sup_raw = document.get("supersessions_file")
    sup_file: str | None = None
    if sup_raw is not None:
        sup_file = _validate_shard_filename(sup_raw, field_name="supersessions_file")
        if sup_file in seen_files:
            raise ValueError(
                f"{source_label}: supersessions_file {sup_file!r} collides with a ROM shard"
            )

    return shards, sup_file, rom_to_shard


def _verify_shard_rom_ids(
    filename: str,
    expected_roms: tuple[str, ...],
    entries: list[tuple[RomDefinition, str | None]],
) -> None:
    actual = tuple(rom.rom_id.xmlid.strip() for rom, _ in entries)
    if {r.upper() for r in actual} != {r.upper() for r in expected_roms}:
        raise ValueError(
            f"shard {filename!r} ROM set {list(actual)!r} differs from index declaration "
            f"{list(expected_roms)!r}"
        )


def _load_sharded_pack(
    document: dict[str, Any],
    *,
    source_label: str,
    pack_source_path: Path,
    read_member: Callable[[str, str], tuple[dict[str, Any], Path]],
) -> RomDefinitionPack:
    shards, sup_file, _rom_to_shard = _parse_sharded_index(
        document, source_label=source_label
    )
    raw_entries: list[tuple[RomDefinition, str | None]] = []
    merged_supersessions: dict[str, RomSupersession] = {}
    for filename, expected_roms in shards:
        doc, member_source = read_member(filename, "shard")
        sub_entries, sub_sup = _parse_pack_document_raw(doc, source_path=member_source)
        _verify_shard_rom_ids(filename, expected_roms, sub_entries)
        raw_entries.extend(sub_entries)
        if sub_sup:
            merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
    if sup_file is not None:
        sup_doc, sup_source = read_member(sup_file, "supersessions file")
        sup_entries, sub_sup = _parse_pack_document_raw(sup_doc, source_path=sup_source)
        if sup_entries:
            raise ValueError(
                f"supersessions file {sup_file!r} must not declare 'roms' entries"
            )
        if sub_sup:
            merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
    roms = _resolve_inherited_tables(raw_entries)
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=pack_source_path,
        roms=roms,
        supersessions=merged_supersessions,
    )


def _load_sharded_from_dir(
    index_path: Path, document: dict[str, Any]
) -> RomDefinitionPack:
    base_dir = index_path if index_path.is_dir() else index_path.parent
    label = DEFAULT_INDEX_NAME if index_path.is_dir() else index_path.name

    def _read_dir_member(filename: str, kind: str) -> tuple[dict[str, Any], Path]:
        member_path = base_dir / filename
        if member_path.is_symlink() or not member_path.is_file():
            raise FileNotFoundError(
                f"sharded definition pack missing {kind} {filename!r} referenced by {index_path}"
            )
        return json.loads(safe_read_file_bytes(member_path).decode("utf-8")), member_path

    return _load_sharded_pack(
        document,
        source_label=label,
        pack_source_path=base_dir,
        read_member=_read_dir_member,
    )


def _load_sharded_from_zip(
    archive: zipfile.ZipFile,
    index_member: str,
    document: dict[str, Any],
    *,
    source_path: Path,
    remaining: int,
) -> RomDefinitionPack:
    norm_index = index_member.replace("\\", "/")
    prefix = f"{norm_index.rsplit('/', 1)[0]}/" if "/" in norm_index else ""
    member_by_norm = {
        norm: name
        for name in archive.namelist()
        if not (norm := name.replace("\\", "/")).endswith("/")
        and not norm.startswith("__MACOSX/")
        and "/__MACOSX/" not in norm
        and not Path(norm).name.startswith("._")
    }
    budget = [remaining]

    def _read_zip_member(filename: str, kind: str) -> tuple[dict[str, Any], Path]:
        target_norm = f"{prefix}{filename}"
        actual_name = member_by_norm.get(target_norm)
        if actual_name is None:
            raise ValueError(
                f"archive {source_path.name} is missing {kind} {target_norm!r} "
                f"referenced by {norm_index}"
            )
        raw_bytes = safe_read_zip_member(
            archive, actual_name, remaining_total_bytes=budget[0]
        )
        budget[0] -= len(raw_bytes)
        return json.loads(raw_bytes.decode("utf-8")), source_path

    return _load_sharded_pack(
        document,
        source_label=norm_index,
        pack_source_path=source_path,
        read_member=_read_zip_member,
    )


def load_sharded_rom_definition(
    path: Path | str, xmlid: str
) -> RomDefinition | None:
    """Lazily load one ROM definition from a sharded pack directory or ``index.json``.

    Reads only ``index.json`` plus the shard containing ``xmlid`` (and, when
    ``inherits_tables_from`` points to a base in another shard, that base shard).
    """
    source = Path(path)
    index_path = source / DEFAULT_INDEX_NAME if source.is_dir() else source
    if index_path.is_symlink() or not index_path.is_file():
        raise FileNotFoundError(f"sharded definition pack index not found: {index_path}")
    doc = json.loads(safe_read_file_bytes(index_path).decode("utf-8"))
    if not _is_sharded_index_doc(doc):
        raise ValueError(
            f"{index_path}: expected pack_format {SHARDED_PACK_FORMAT!r}"
        )
    shards, _sup_file, rom_to_shard = _parse_sharded_index(
        doc, source_label=index_path.name
    )
    shard_expected = dict(shards)
    target_key = xmlid.strip().upper()
    shard_name = rom_to_shard.get(target_key)
    if shard_name is None:
        return None

    base_dir = index_path.parent

    def _load_one_shard(filename: str) -> dict[str, tuple[RomDefinition, str | None]]:
        shard_path = base_dir / filename
        if shard_path.is_symlink() or not shard_path.is_file():
            raise FileNotFoundError(
                f"sharded definition pack missing shard {filename!r} referenced by {index_path}"
            )
        shard_doc = json.loads(safe_read_file_bytes(shard_path).decode("utf-8"))
        entries, _sup = _parse_pack_document_raw(shard_doc, source_path=shard_path)
        _verify_shard_rom_ids(filename, shard_expected[filename], entries)
        return {rom_def.rom_id.xmlid.strip().upper(): (rom_def, inh) for rom_def, inh in entries}

    primary_by_key = _load_one_shard(shard_name)
    target_pair = primary_by_key.get(target_key)
    if target_pair is None:
        return None

    _target_rom, inherits_from = target_pair
    needed: list[tuple[RomDefinition, str | None]] = [target_pair]
    if inherits_from:
        base_key = inherits_from.strip().upper()
        if base_key != target_key:
            base_shard = rom_to_shard.get(base_key)
            if base_shard is not None:
                base_map = primary_by_key if base_shard == shard_name else _load_one_shard(base_shard)
                base_pair = base_map.get(base_key)
                if base_pair is not None:
                    needed.insert(0, base_pair)

    resolved = _resolve_inherited_tables(needed)
    for rom_def in resolved:
        if rom_def.rom_id.xmlid.strip().upper() == target_key:
            return rom_def
    return None


def parse_definition_pack_document(
    document: dict[str, Any], *, source_path: Path | None = None
) -> RomDefinitionPack:
    if _is_sharded_index_doc(document):
        if source_path is None:
            raise ValueError(
                "sharded definition pack index requires a filesystem source_path"
            )
        return _load_sharded_from_dir(source_path, document)
    raw_entries, supersessions = _parse_pack_document_raw(
        document, source_path=source_path
    )
    roms = _resolve_inherited_tables(raw_entries)
    return RomDefinitionPack(
        schema_version=SCHEMA_VERSION,
        source_path=source_path,
        roms=roms,
        supersessions=supersessions,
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
        index_candidate = source / DEFAULT_INDEX_NAME
        if is_sharded_index_file(index_candidate):
            doc = json.loads(safe_read_file_bytes(index_candidate).decode("utf-8"))
            return _load_sharded_from_dir(index_candidate, doc)
        json_files = sorted(
            p for p in source.glob("*.romdef.json") if p.is_file()
        )
        if not json_files:
            raise FileNotFoundError(
                f"no {DEFAULT_PACK_NAME}, {DEFAULT_INDEX_NAME}, or *.romdef.json found in {source}"
            )
        raw_entries: list[tuple[RomDefinition, str | None]] = []
        merged_supersessions: dict[str, RomSupersession] = {}
        for file_path in json_files:
            doc = json.loads(safe_read_file_bytes(file_path).decode("utf-8"))
            sub_entries, sub_sup = _parse_pack_document_raw(doc, source_path=file_path)
            raw_entries.extend(sub_entries)
            if sub_sup:
                merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
        roms = _resolve_inherited_tables(raw_entries)
        return RomDefinitionPack(
            schema_version=SCHEMA_VERSION,
            source_path=source,
            roms=roms,
            supersessions=merged_supersessions,
        )
    if source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as archive:
            all_names = archive.namelist()
            if len(all_names) > MAX_DEF_ZIP_ENTRIES:
                raise ValueError(
                    f"archive {source.name} has {len(all_names)} entries "
                    f"(limit {MAX_DEF_ZIP_ENTRIES})"
                )
            members = [
                name
                for name in all_names
                if not name.replace("\\", "/").endswith("/")
                and not name.replace("\\", "/").startswith("__MACOSX/")
                and "/__MACOSX/" not in name.replace("\\", "/")
                and not Path(name.replace("\\", "/")).name.startswith("._")
            ]
            candidates = [
                name
                for name in sorted(members)
                if (norm := name.replace("\\", "/")) == DEFAULT_PACK_NAME
                or norm.endswith(f"/{DEFAULT_PACK_NAME}")
            ]
            remaining = MAX_DEF_ZIP_TOTAL_BYTES
            if not candidates:
                index_members = [
                    name
                    for name in sorted(members)
                    if (norm := name.replace("\\", "/")) == DEFAULT_INDEX_NAME
                    or norm.endswith(f"/{DEFAULT_INDEX_NAME}")
                ]
                for index_member in index_members:
                    raw_index = safe_read_zip_member(
                        archive, index_member, remaining_total_bytes=remaining
                    )
                    remaining -= len(raw_index)
                    try:
                        index_doc = json.loads(raw_index.decode("utf-8"))
                    except (UnicodeError, json.JSONDecodeError):
                        continue
                    if _is_sharded_index_doc(index_doc):
                        return _load_sharded_from_zip(
                            archive,
                            index_member,
                            index_doc,
                            source_path=source,
                            remaining=remaining,
                        )
                candidates = [
                    name
                    for name in sorted(members)
                    if name.replace("\\", "/").endswith(".romdef.json")
                ]
            if not candidates:
                raise ValueError(
                    f"archive {source.name} does not contain {DEFAULT_PACK_NAME}"
                )
            raw_entries = []
            merged_supersessions = {}
            for member in candidates:
                raw_bytes = safe_read_zip_member(
                    archive, member, remaining_total_bytes=remaining
                )
                remaining -= len(raw_bytes)
                doc = json.loads(raw_bytes.decode("utf-8"))
                sub_entries, sub_sup = _parse_pack_document_raw(doc, source_path=source)
                raw_entries.extend(sub_entries)
                if sub_sup:
                    merged_supersessions = merge_supersessions(merged_supersessions, sub_sup)
            roms = _resolve_inherited_tables(raw_entries)
            return RomDefinitionPack(
                schema_version=SCHEMA_VERSION,
                source_path=source,
                roms=roms,
                supersessions=merged_supersessions,
            )
    doc = json.loads(safe_read_file_bytes(source).decode("utf-8"))
    return parse_definition_pack_document(doc, source_path=source)


def load_definition_pack(path: Path | str) -> RomDefinitionPack:
    """Load a ROM definition pack from JSON, RomRaider XML, ZIP, or directory."""
    from nulz.rom.providers import default_format_registry

    return default_format_registry().load_mixed(Path(path))


def default_definition_pack_path(
    search_dirs: Sequence[Path | str] | None = None,
) -> Path | None:
    """Locate a default ROM definition pack via ``NULZ_ROM_DEFS_PATH`` or explicit search dirs.

    Returns ``None`` when no explicit environment override or search directory contains
    a definition pack.
    """
    env_override = os.environ.get("NULZ_ROM_DEFS_PATH", "").strip()
    if env_override:
        candidate = Path(env_override).expanduser()
        if candidate.is_file() or candidate.is_dir():
            return candidate
    if search_dirs:
        for base in search_dirs:
            base_path = Path(base)
            candidate = base_path / DEFAULT_PACK_NAME
            if candidate.is_file():
                return candidate
            sharded_here = base_path / DEFAULT_INDEX_NAME
            if is_sharded_index_file(sharded_here):
                return base_path
            sharded_sub = base_path / "rom-defs" / DEFAULT_INDEX_NAME
            if is_sharded_index_file(sharded_sub):
                return sharded_sub.parent
    return None
