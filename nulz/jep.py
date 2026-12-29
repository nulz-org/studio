"""Shared toolkit-free sandboxed JEP expression preprocessor and AST compiler."""

from __future__ import annotations

import ast
import math
import re
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_JEP_EXPR_LEN = 512
MAX_JEP_AST_NODES = 128
MAX_POW_EXPONENT = 1000.0
MAX_BIT_SHIFT = 64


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
        raise ValueError("complex result in JEP expression")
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


SAFE_FUNC_TABLE: dict[str, tuple[str, Callable[..., float], int, int]] = {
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

SAFE_CONSTANTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}

SAFE_ENV: dict[str, object] = {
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
    **{entry[0]: entry[1] for entry in SAFE_FUNC_TABLE.values()},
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


def preprocess_jep_expr(
    expr: str,
    *,
    default_expr: str | None = "x",
    max_len: int = MAX_JEP_EXPR_LEN,
    kind: str = "expression",
) -> str:
    """Normalize a RomRaider JEP expression string before AST parsing."""
    text = (expr or "").strip()
    if not text:
        if default_expr is None:
            raise ValueError(f"{kind} cannot be empty")
        return default_expr
    if len(text) > max_len:
        raise ValueError(f"{kind} length {len(text)} exceeds limit {max_len}")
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


class _SafeJepRewriter:
    """Validate and rewrite a parsed JEP AST subtree into strictly sandboxed nodes."""

    def __init__(
        self,
        raw_expr: str,
        resolve_name: Callable[[str], ast.expr],
        *,
        kind: str = "expression",
    ) -> None:
        self._expr = raw_expr
        self._resolve_name = resolve_name
        self._kind = kind

    def _rewrite_constant(self, node: ast.Constant) -> ast.expr:
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(f"unsupported constant {node.value!r} in {self._kind} {self._expr!r}")
        try:
            fval = float(node.value)
        except OverflowError as exc:
            raise ValueError(f"numeric constant overflow in {self._kind} {self._expr!r}") from exc
        if not math.isfinite(fval):
            raise ValueError(f"non-finite numeric constant in {self._kind} {self._expr!r}")
        return ast.Constant(value=fval)

    def _rewrite_unary(self, node: ast.UnaryOp) -> ast.expr:
        operand = self.rewrite(node.operand)
        if isinstance(node.op, ast.Invert):
            return ast.Call(
                func=ast.Name(id="__op_inv", ctx=ast.Load()), args=[operand], keywords=[]
            )
        if isinstance(node.op, ast.Not):
            return ast.Call(
                func=ast.Name(id="__op_not", ctx=ast.Load()), args=[operand], keywords=[]
            )
        if isinstance(node.op, (ast.UAdd, ast.USub)):
            return ast.UnaryOp(op=node.op, operand=operand)
        raise ValueError(f"unsupported unary operator {type(node.op).__name__} in {self._expr!r}")

    def _rewrite_binop(self, node: ast.BinOp) -> ast.expr:
        left = self.rewrite(node.left)
        right = self.rewrite(node.right)
        helper = _BINOP_CALL_MAP.get(type(node.op))
        if helper is not None:
            return ast.Call(
                func=ast.Name(id=helper, ctx=ast.Load()),
                args=[left, right],
                keywords=[],
            )
        if isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv)):
            return ast.BinOp(left=left, op=node.op, right=right)
        raise ValueError(f"unsupported binary operator {type(node.op).__name__} in {self._expr!r}")

    def _rewrite_compare(self, node: ast.Compare) -> ast.expr:
        for op in node.ops:
            if not isinstance(op, _ALLOWED_CMP_OPS):
                raise ValueError(
                    f"unsupported comparison operator {type(op).__name__} in {self._expr!r}"
                )
        cmp_node = ast.Compare(
            left=self.rewrite(node.left),
            ops=list(node.ops),
            comparators=[self.rewrite(c) for c in node.comparators],
        )
        return ast.Call(func=ast.Name(id="__op_bool", ctx=ast.Load()), args=[cmp_node], keywords=[])

    def _rewrite_boolop(self, node: ast.BoolOp) -> ast.expr:
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise ValueError(
                f"unsupported boolean operator {type(node.op).__name__} in {self._expr!r}"
            )
        bool_node = ast.BoolOp(
            op=node.op,
            values=[self.rewrite(v) for v in node.values],
        )
        return ast.Call(
            func=ast.Name(id="__op_bool", ctx=ast.Load()), args=[bool_node], keywords=[]
        )

    def _rewrite_call(self, node: ast.Call) -> ast.expr:
        if node.keywords:
            raise ValueError(f"keyword arguments are not allowed in {self._kind} {self._expr!r}")
        if not isinstance(node.func, ast.Name):
            raise ValueError(
                f"only direct function calls are allowed in {self._kind} {self._expr!r}"
            )
        fname = node.func.id.lower()
        if fname == "__jep_not":
            if len(node.args) != 1:
                raise ValueError(
                    f"operator '!' expects 1 operand, got {len(node.args)} in {self._expr!r}"
                )
            return ast.Call(
                func=ast.Name(id="__op_not", ctx=ast.Load()),
                args=[self.rewrite(node.args[0])],
                keywords=[],
            )
        if fname == "__jep_if":
            if len(node.args) != 3:
                raise ValueError(
                    f"function 'if' expects 3 arguments, got {len(node.args)} in {self._expr!r}"
                )
            return ast.IfExp(
                test=self.rewrite(node.args[0]),
                body=self.rewrite(node.args[1]),
                orelse=self.rewrite(node.args[2]),
            )
        spec = SAFE_FUNC_TABLE.get(fname)
        if spec is None:
            raise ValueError(
                f"unsupported function {node.func.id!r} in {self._kind} {self._expr!r}"
            )
        helper_key, _fn, min_arity, max_arity = spec
        if not (min_arity <= len(node.args) <= max_arity):
            raise ValueError(
                f"function {fname!r} expects {min_arity}..{max_arity} argument(s), "
                f"got {len(node.args)} in {self._expr!r}"
            )
        return ast.Call(
            func=ast.Name(id=helper_key, ctx=ast.Load()),
            args=[self.rewrite(arg) for arg in node.args],
            keywords=[],
        )

    def rewrite(self, node: ast.AST) -> ast.expr:
        rewritten: ast.expr | None = None
        if isinstance(node, ast.Constant):
            rewritten = self._rewrite_constant(node)
        elif isinstance(node, ast.Name):
            rewritten = self._resolve_name(node.id)
        elif isinstance(node, ast.UnaryOp):
            rewritten = self._rewrite_unary(node)
        elif isinstance(node, ast.BinOp):
            rewritten = self._rewrite_binop(node)
        elif isinstance(node, ast.Compare):
            rewritten = self._rewrite_compare(node)
        elif isinstance(node, ast.BoolOp):
            rewritten = self._rewrite_boolop(node)
        elif isinstance(node, ast.IfExp):
            rewritten = ast.IfExp(
                test=self.rewrite(node.test),
                body=self.rewrite(node.body),
                orelse=self.rewrite(node.orelse),
            )
        elif isinstance(node, ast.Call):
            rewritten = self._rewrite_call(node)
        if rewritten is None:
            raise ValueError(
                f"unsupported {self._kind} node {type(node).__name__} in {self._expr!r}"
            )
        return rewritten


def parse_and_rewrite_jep(
    preprocessed: str,
    raw_expr: str,
    resolve_name: Callable[[str], ast.expr],
    *,
    max_nodes: int = MAX_JEP_AST_NODES,
    kind: str = "expression",
) -> ast.Expression:
    """Parse ``preprocessed`` JEP text and rewrite it into a strictly sandboxed AST."""
    try:
        tree = ast.parse(preprocessed, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid {kind} {raw_expr!r}: {exc}") from exc
    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > max_nodes:
        raise ValueError(f"{kind} complexity ({node_count} AST nodes) exceeds limit {max_nodes}")
    rewritten_body = _SafeJepRewriter(raw_expr, resolve_name, kind=kind).rewrite(tree.body)
    out = ast.Expression(body=rewritten_body)
    ast.fix_missing_locations(out)
    return out


def compile_safe_jep_lambda(
    body: ast.expr,
    arg_name: str,
    *,
    filename: str = "<jep_expr>",
) -> Callable[..., float]:
    """Compile a rewritten sandboxed AST body into a fast single-argument lambda."""
    fn_tree = ast.Expression(
        body=ast.Lambda(
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg=arg_name)],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=body,
        )
    )
    ast.fix_missing_locations(fn_tree)
    code = compile(fn_tree, filename, "eval")
    return cast("Callable[..., float]", eval(code, SAFE_ENV, {}))  # noqa: S307


__all__ = [
    "MAX_BIT_SHIFT",
    "MAX_JEP_AST_NODES",
    "MAX_JEP_EXPR_LEN",
    "MAX_POW_EXPONENT",
    "SAFE_CONSTANTS",
    "SAFE_ENV",
    "SAFE_FUNC_TABLE",
    "compile_safe_jep_lambda",
    "parse_and_rewrite_jep",
    "preprocess_jep_expr",
]
