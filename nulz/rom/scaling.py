"""Safe JEP-compatible scaling expression evaluator, storage helpers, and ``ScalingDef``."""

from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable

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
    for raw_tok in tokens:
        tok = raw_tok[2:] if raw_tok.lower().startswith("0x") else raw_tok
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
    res = fa**fb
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


def _op_bool(v: object) -> float:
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

_SAFE_ENV: dict[str, object] = {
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

_BINOP_CALL_MAP: dict[type[ast.operator], str] = {
    ast.Pow: "__op_pow",
    ast.Mod: "__op_mod",
    ast.BitAnd: "__op_and",
    ast.BitOr: "__op_or",
    ast.LShift: "__op_lshift",
    ast.RShift: "__op_rshift",
}

_ALLOWED_CMP_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)

_JEP_IF_RE = re.compile(r"\bif\s*\(", re.IGNORECASE)
_JEP_ELSE_RE = re.compile(r"\s*else\b", re.IGNORECASE)
_JEP_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_JEP_NUM_RE = re.compile(r"0[xX][0-9a-fA-F]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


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


def _has_top_level_comma(inner: str) -> bool:
    depth = 0
    for ch in inner:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            return True
    return False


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
            out.append("__jep_if(")
            pos = match.end()
            continue
        inner = text[open_idx + 1 : close_idx]
        after = text[close_idx + 1 :]
        is_python_ternary = (not _has_top_level_comma(inner)) and (
            _JEP_ELSE_RE.match(after) is not None
        )
        rewritten_inner = _rewrite_jep_if(inner)
        prefix = text[match.start() : open_idx + 1] if is_python_ternary else "__jep_if("
        out.append(f"{prefix}{rewritten_inner})")
        pos = close_idx + 1
    return "".join(out)


def _scan_ident_end(text: str, end: int) -> int:
    n = len(text)
    ws = end
    while ws < n and text[ws].isspace():
        ws += 1
    if ws < n and text[ws] == "(":
        close_idx = _find_matching_paren(text, ws)
        if close_idx >= 0:
            return close_idx + 1
    return end


def _scan_unary_operand_end(text: str, start: int) -> int:
    """Return end index of one JEP unary operand starting at ``start`` (or ``start`` if invalid)."""
    n = len(text)
    idx = start
    while idx < n and text[idx].isspace():
        idx += 1
    if idx >= n:
        return start
    ch = text[idx]
    result = start
    if ch in ("+", "-", "~") or (ch == "!" and (idx + 1 >= n or text[idx + 1] != "=")):
        end = _scan_unary_operand_end(text, idx + 1)
        result = end if end > idx + 1 else start
    elif ch == "(":
        close_idx = _find_matching_paren(text, idx)
        result = close_idx + 1 if close_idx >= 0 else start
    elif (m_num := _JEP_NUM_RE.match(text, idx)) is not None:
        result = m_num.end()
    elif (m_id := _JEP_IDENT_RE.match(text, idx)) is not None:
        result = _scan_ident_end(text, m_id.end())
    return result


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


def _rewrite_constant(node: ast.Constant, expr: str) -> ast.expr:
    if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
        raise ValueError(f"unsupported constant {node.value!r} in scaling expression {expr!r}")
    try:
        fval = float(node.value)
    except OverflowError as exc:
        raise ValueError(f"numeric constant overflow in scaling expression {expr!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"non-finite numeric constant in scaling expression {expr!r}")
    return ast.Constant(value=fval)


def _rewrite_name(node: ast.Name, expr: str) -> ast.expr:
    ident = node.id
    if ident.startswith("_"):
        raise ValueError(f"disallowed identifier {ident!r} in scaling expression {expr!r}")
    low = ident.lower()
    if low == "x":
        return ast.Name(id="x", ctx=ast.Load())
    if low in _SAFE_CONSTANTS:
        return ast.Constant(value=_SAFE_CONSTANTS[low])
    raise ValueError(f"unsupported identifier {ident!r} in scaling expression {expr!r}")


def _rewrite_unary(node: ast.UnaryOp, expr: str) -> ast.expr:
    operand = _rewrite_safe_node(node.operand, expr)
    if isinstance(node.op, ast.Invert):
        return ast.Call(func=ast.Name(id="__op_inv", ctx=ast.Load()), args=[operand], keywords=[])
    if isinstance(node.op, ast.Not):
        return ast.Call(func=ast.Name(id="__op_not", ctx=ast.Load()), args=[operand], keywords=[])
    if isinstance(node.op, (ast.UAdd, ast.USub)):
        return ast.UnaryOp(op=node.op, operand=operand)
    raise ValueError(f"unsupported unary operator {type(node.op).__name__} in {expr!r}")


def _rewrite_binop(node: ast.BinOp, expr: str) -> ast.expr:
    left = _rewrite_safe_node(node.left, expr)
    right = _rewrite_safe_node(node.right, expr)
    helper = _BINOP_CALL_MAP.get(type(node.op))
    if helper is not None:
        return ast.Call(
            func=ast.Name(id=helper, ctx=ast.Load()),
            args=[left, right],
            keywords=[],
        )
    if isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv)):
        return ast.BinOp(left=left, op=node.op, right=right)
    raise ValueError(f"unsupported binary operator {type(node.op).__name__} in {expr!r}")


def _rewrite_compare(node: ast.Compare, expr: str) -> ast.expr:
    for op in node.ops:
        if not isinstance(op, _ALLOWED_CMP_OPS):
            raise ValueError(f"unsupported comparison operator {type(op).__name__} in {expr!r}")
    cmp_node = ast.Compare(
        left=_rewrite_safe_node(node.left, expr),
        ops=list(node.ops),
        comparators=[_rewrite_safe_node(c, expr) for c in node.comparators],
    )
    return ast.Call(func=ast.Name(id="__op_bool", ctx=ast.Load()), args=[cmp_node], keywords=[])


def _rewrite_boolop(node: ast.BoolOp, expr: str) -> ast.expr:
    if not isinstance(node.op, (ast.And, ast.Or)):
        raise ValueError(f"unsupported boolean operator {type(node.op).__name__} in {expr!r}")
    bool_node = ast.BoolOp(
        op=node.op,
        values=[_rewrite_safe_node(v, expr) for v in node.values],
    )
    return ast.Call(func=ast.Name(id="__op_bool", ctx=ast.Load()), args=[bool_node], keywords=[])


def _rewrite_call(node: ast.Call, expr: str) -> ast.expr:
    if node.keywords:
        raise ValueError(f"keyword arguments are not allowed in scaling expression {expr!r}")
    if not isinstance(node.func, ast.Name):
        raise ValueError(f"only direct function calls are allowed in scaling expression {expr!r}")
    fname = node.func.id.lower()
    if fname == "__jep_not":
        if len(node.args) != 1:
            raise ValueError(f"operator '!' expects 1 operand, got {len(node.args)} in {expr!r}")
        return ast.Call(
            func=ast.Name(id="__op_not", ctx=ast.Load()),
            args=[_rewrite_safe_node(node.args[0], expr)],
            keywords=[],
        )
    if fname == "__jep_if":
        if len(node.args) != 3:
            raise ValueError(f"function 'if' expects 3 arguments, got {len(node.args)} in {expr!r}")
        return ast.IfExp(
            test=_rewrite_safe_node(node.args[0], expr),
            body=_rewrite_safe_node(node.args[1], expr),
            orelse=_rewrite_safe_node(node.args[2], expr),
        )
    spec = _SAFE_FUNC_TABLE.get(fname)
    if spec is None:
        raise ValueError(f"unsupported function {node.func.id!r} in scaling expression {expr!r}")
    helper_key, _fn, min_arity, max_arity = spec
    if not (min_arity <= len(node.args) <= max_arity):
        raise ValueError(
            f"function {fname!r} expects {min_arity}..{max_arity} argument(s), "
            f"got {len(node.args)} in {expr!r}"
        )
    rewritten_args = [_rewrite_safe_node(arg, expr) for arg in node.args]
    return ast.Call(func=ast.Name(id=helper_key, ctx=ast.Load()), args=rewritten_args, keywords=[])


def _rewrite_ifexp(node: ast.IfExp, expr: str) -> ast.expr:
    return ast.IfExp(
        test=_rewrite_safe_node(node.test, expr),
        body=_rewrite_safe_node(node.body, expr),
        orelse=_rewrite_safe_node(node.orelse, expr),
    )


def _rewrite_safe_node(node: ast.AST, expr: str) -> ast.expr:
    """Validate and rewrite an AST subtree into strictly sandboxed expression nodes."""
    rewriter: ast.expr | None = None
    if isinstance(node, ast.Constant):
        rewriter = _rewrite_constant(node, expr)
    elif isinstance(node, ast.Name):
        rewriter = _rewrite_name(node, expr)
    elif isinstance(node, ast.UnaryOp):
        rewriter = _rewrite_unary(node, expr)
    elif isinstance(node, ast.BinOp):
        rewriter = _rewrite_binop(node, expr)
    elif isinstance(node, ast.Compare):
        rewriter = _rewrite_compare(node, expr)
    elif isinstance(node, ast.BoolOp):
        rewriter = _rewrite_boolop(node, expr)
    elif isinstance(node, ast.IfExp):
        rewriter = _rewrite_ifexp(node, expr)
    elif isinstance(node, ast.Call):
        rewriter = _rewrite_call(node, expr)
    if rewriter is None:
        raise ValueError(f"unsupported scaling expression node {type(node).__name__} in {expr!r}")
    return rewriter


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
    return cast("Callable[[float], float]", eval(code, _SAFE_ENV, {}))  # noqa: S307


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


def _format_hex_value(fmt: str, value: float) -> str | None:
    low = fmt.lower()
    if low in ("hex", "0x"):
        iv = round(value)
        sign = "-" if iv < 0 else ""
        return f"{sign}0x{abs(iv):02X}"
    m_phex = _PREFIX_HEX_RE.match(fmt)
    if m_phex is not None:
        width = max(1, min(MAX_FORMAT_HEX_WIDTH, len(m_phex.group(1))))
        iv = round(value)
        sign = "-" if iv < 0 else ""
        return f"{sign}0x{abs(iv):0{width}X}"
    m_chex = _PRINTF_HEX_RE.match(fmt)
    if m_chex is not None:
        w1 = int(m_chex.group(1)) if m_chex.group(1) else 0
        w2 = int(m_chex.group(2)) if m_chex.group(2) else 0
        width = max(1, min(MAX_FORMAT_HEX_WIDTH, max(w1, w2) or 2))
        spec = m_chex.group(3)
        iv = round(value)
        sign = "-" if iv < 0 else ""
        return f"{sign}0x{abs(iv):0{width}{spec}}"
    return None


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

    def raw_to_eng(self, raw: float) -> float:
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
        """True when formatted values end with ``%`` (DecimalFormat or literal printf ``%%``)."""
        return self._is_percent_format() or self._has_literal_percent_suffix()

    def parse_display_value(self, text: str) -> float:
        """Parse a user-facing formatted value back into engineering units."""
        raw = str(text).strip()
        if not raw:
            raise ValueError("empty numeric value")
        if raw.endswith("%"):
            if not self.has_percent_suffix:
                raise ValueError(f"unexpected '%' suffix in numeric value {text!r}")
            raw = raw[:-1].strip()
            if not raw:
                raise ValueError(f"empty numeric value in {text!r}")
        low = raw.lower()
        val = float(int(low, 16)) if low.startswith(("0x", "+0x", "-0x")) else float(raw)
        if not math.isfinite(val):
            raise ValueError(f"non-finite numeric value: {text!r}")
        if self.is_percent_scaled:
            val = val / 100.0
        return val

    def format_edit_value(self, value: float | None) -> str:
        """Format an engineering value for numeric/PCLink editors without ``%`` suffixes."""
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
        hex_out = _format_hex_value(fmt, value)
        if hex_out is not None:
            return hex_out
        is_pct = self._is_percent_format()
        literal_pct = self._has_literal_percent_suffix()
        display_val = value * 100.0 if is_pct else value
        if not math.isfinite(display_val):
            return "--"
        suffix = "%" if (is_pct or literal_pct) else ""
        dec = self.decimals()
        if dec <= 0:
            rounded = round(display_val)
            return f"0{suffix}" if rounded == 0 else f"{rounded:.0f}{suffix}"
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
