"""Safe virtual parameter (fx) formula parser, validator, and evaluator.

Formulas are preprocessed to support ``[Full Name]`` channel references,
``^`` exponentiation, ``&&`` / ``||`` / ``!`` logical operators, and
``if(cond, a, b)``, then parsed with ``ast.parse(..., mode="eval")`` and
checked against an explicit AST node and function whitelist.
"""

from __future__ import annotations

from array import array
import ast
from collections import deque
from dataclasses import dataclass
from itertools import repeat
import math
import operator
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from nulz.channels import (
    ChannelCatalog,
    ChannelSpec,
    parse_numeric,
    sanitize_alias,
)


MAX_FORMULA_LENGTH = 500
MAX_AST_NODES = 256
MAX_AST_DEPTH = 32
MAX_POWER_EXPONENT = 100.0
MAX_VIRTUAL_PARAMS = 100

_ID_RE = re.compile(r"^[\w-]{1,80}$")
_IF_PLACEHOLDER = "__nulz_if__"
_NULL_PLACEHOLDER = "__nulz_null__"
_REF_PREFIX = "__nulz_ref_"
_STATEFUL_FUNCTIONS: dict[str, tuple[int, int]] = {
    "deriv": (2, 2),
    "ema": (2, 2),
}
MAX_STATEFUL_HISTORY = 256


class StatefulEvalContext:
    """Bounded per-callsite state for time-series formula primitives (deriv, ema)."""

    def __init__(self) -> None:
        self._deriv_hist: dict[int, deque[tuple[float, float]]] = {}
        self._ema_state: dict[int, tuple[float, float]] = {}

    def reset(self) -> None:
        self._deriv_hist.clear()
        self._ema_state.clear()

    def step_deriv(
        self,
        slot_id: int,
        value: float,
        window_s: float,
        timestamp: float | None,
    ) -> float | None:
        if (
            timestamp is None
            or not (math.isfinite(timestamp) and math.isfinite(value) and math.isfinite(window_s))
            or window_s <= 0.0
        ):
            return None
        hist = self._deriv_hist.get(slot_id)
        if hist is None:
            hist = deque(maxlen=MAX_STATEFUL_HISTORY)
            self._deriv_hist[slot_id] = hist
        elif hist and timestamp < hist[-1][0]:
            hist.clear()
        if hist and timestamp == hist[-1][0]:
            hist[-1] = (timestamp, value)
        else:
            hist.append((timestamp, value))
        cutoff = timestamp - window_s
        while len(hist) > 2 and hist[1][0] <= cutoff:
            hist.popleft()
        t0, v0 = hist[0]
        dt = timestamp - t0
        if dt <= 1e-6:
            return None
        rate = (value - v0) / dt
        return rate if math.isfinite(rate) else None

    def step_ema(
        self,
        slot_id: int,
        value: float,
        tau_s: float,
        timestamp: float | None,
    ) -> float | None:
        if not (math.isfinite(value) and math.isfinite(tau_s)) or tau_s < 0.0:
            return None
        if tau_s == 0.0 or timestamp is None or not math.isfinite(timestamp):
            if timestamp is not None and math.isfinite(timestamp):
                self._ema_state[slot_id] = (timestamp, value)
            return value
        prev = self._ema_state.get(slot_id)
        if prev is None or timestamp < prev[0]:
            self._ema_state[slot_id] = (timestamp, value)
            return value
        dt = timestamp - prev[0]
        if dt <= 0.0:
            return prev[1]
        alpha = 1.0 - math.exp(-dt / tau_s)
        smoothed = prev[1] + alpha * (value - prev[1])
        if not math.isfinite(smoothed):
            return None
        self._ema_state[slot_id] = (timestamp, smoothed)
        return smoothed


class FormulaError(ValueError):
    """Raised when a virtual parameter formula has invalid syntax or references."""

    def __init__(self, message: str, position: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.position = position


@dataclass(frozen=True)
class VirtualParam:
    """User-defined or built-in virtual telemetry channel (fx)."""

    id: str
    name: str
    formula: str
    alias: str = ""
    unit: str = ""
    digits: int = 2
    description: str = ""

    @property
    def effective_alias(self) -> str:
        return sanitize_alias(self.alias or self.name)

    @property
    def key(self) -> str:
        return f"fx:{self.effective_alias}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "alias": self.effective_alias,
            "formula": self.formula,
            "unit": self.unit,
            "digits": self.digits,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VirtualParam:
        if not isinstance(data, Mapping):
            raise ValueError("virtual parameter must be an object")
        raw_id = data.get("id")
        raw_name = data.get("name")
        raw_formula = data.get("formula")
        raw_alias = data.get("alias", "")
        raw_unit = data.get("unit", "")
        raw_digits = data.get("digits", 2)
        raw_desc = data.get("description", "")
        if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 64:
            raise ValueError("virtual parameter name must be 1..64 characters")
        name = raw_name.strip()
        if raw_id is None:
            param_id = f"vp-{sanitize_alias(name)}"
        elif isinstance(raw_id, str) and _ID_RE.fullmatch(raw_id):
            param_id = raw_id
        else:
            raise ValueError(f"invalid virtual parameter id {raw_id!r}")
        if not isinstance(raw_formula, str) or len(raw_formula) > MAX_FORMULA_LENGTH:
            raise ValueError("virtual parameter formula must be a string <= 500 chars")
        if not isinstance(raw_alias, str) or len(raw_alias) > 32:
            raise ValueError("virtual parameter alias must be <= 32 characters")
        if not isinstance(raw_unit, str) or len(raw_unit) > 16:
            raise ValueError("virtual parameter unit must be <= 16 characters")
        if type(raw_digits) is not int or not 0 <= raw_digits <= 6:
            raise ValueError("virtual parameter digits must be an integer in 0..6")
        if not isinstance(raw_desc, str) or len(raw_desc) > 256:
            raise ValueError("virtual parameter description must be <= 256 characters")
        alias = sanitize_alias(raw_alias.strip() or name)
        return cls(
            id=param_id,
            name=name,
            formula=raw_formula,
            alias=alias,
            unit=raw_unit.strip(),
            digits=raw_digits,
            description=raw_desc.strip(),
        )


@dataclass(frozen=True)
class FormulaValidation:
    """Outcome of parsing, binding, and cycle-checking a formula."""

    ok: bool
    dependencies: tuple[str, ...] = ()
    error: str = ""
    compiled: CompiledFormula | None = None


@dataclass(frozen=True)
class CompiledFormula:
    """Validated AST bound to canonical channel keys."""

    source: str
    tree: ast.Expression
    bindings: dict[str, str]
    dependencies: tuple[str, ...]
    fast_eval: Callable[[Callable[[str], Any]], float | None] | None = None
    col_eval: Callable[[list[float]], float | None] | None = None
    col_deps: tuple[str, ...] = ()
    is_stateful: bool = False


def _fn_abs(args: list[float]) -> float:
    return abs(args[0])


def _fn_min(args: list[float]) -> float:
    return min(args)


def _fn_max(args: list[float]) -> float:
    return max(args)


def _fn_avg(args: list[float]) -> float:
    return sum(args) / len(args)


def _fn_clamp(args: list[float]) -> float:
    x, lo, hi = args
    return min(hi, max(lo, x))


def _fn_sqrt(args: list[float]) -> float | None:
    if args[0] < 0.0:
        return None
    return math.sqrt(args[0])


def _safe_pow(base: float, exp: float) -> float | None:
    if not (math.isfinite(base) and math.isfinite(exp)):
        return None
    if abs(exp) > MAX_POWER_EXPONENT:
        return None
    if base == 0.0 and exp < 0.0:
        return None
    if base < 0.0 and exp != math.trunc(exp):
        return None
    try:
        value = math.pow(base, exp)
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _fn_pow(args: list[float]) -> float | None:
    return _safe_pow(args[0], args[1])


def _fn_round(args: list[float]) -> float:
    x = args[0]
    digits = 0 if len(args) == 1 else int(max(0, min(6, round(args[1]))))
    return round(x, digits)


_ALLOWED_FUNCTIONS: dict[str, tuple[int, int, Callable[[list[float]], float | None]]] = {
    "abs": (1, 1, _fn_abs),
    "min": (2, 16, _fn_min),
    "max": (2, 16, _fn_max),
    "avg": (1, 16, _fn_avg),
    "clamp": (3, 3, _fn_clamp),
    "sqrt": (1, 1, _fn_sqrt),
    "pow": (2, 2, _fn_pow),
    "round": (1, 2, _fn_round),
}


def _preprocess_formula(source: str) -> tuple[str, dict[str, tuple[str, bool]]]:
    """Translate user formula syntax into a restricted Python expression string.

    Returns ``(expr_text, placeholder_map)`` where ``placeholder_map`` maps
    each synthetic ``__nulz_ref_N__`` identifier to ``(raw_token, bracketed)``.
    """
    if not isinstance(source, str):
        raise FormulaError("Formula must be a string.", 0)
    trimmed = source.strip()
    if not trimmed:
        raise FormulaError("Enter a formula expression.", 0)
    if len(trimmed) > MAX_FORMULA_LENGTH:
        raise FormulaError(
            f"Formula exceeds maximum length of {MAX_FORMULA_LENGTH} characters.",
            MAX_FORMULA_LENGTH,
        )

    out: list[str] = []
    placeholders: dict[str, tuple[str, bool]] = {}
    i = 0
    n = len(trimmed)

    while i < n:
        ch = trimmed[i]
        if ch.isspace():
            out.append(" ")
            i += 1
            continue

        if ch == "[":
            start = i
            i += 1
            buf: list[str] = []
            while i < n and trimmed[i] != "]":
                if trimmed[i] == "[":
                    raise FormulaError('Nested "[" in channel reference.', i)
                buf.append(trimmed[i])
                i += 1
            if i >= n or trimmed[i] != "]":
                raise FormulaError('Unclosed "[" channel reference.', start)
            i += 1
            raw_ref = "".join(buf).strip()
            if not raw_ref:
                raise FormulaError("Empty channel reference [].", start)
            placeholder = f"{_REF_PREFIX}{len(placeholders)}__"
            placeholders[placeholder] = (raw_ref, True)
            out.append(placeholder)
            continue

        if ch.isdigit() or (ch == "." and i + 1 < n and trimmed[i + 1].isdigit()):
            start = i
            has_dot = False
            while i < n and (trimmed[i].isdigit() or trimmed[i] == "."):
                if trimmed[i] == ".":
                    if has_dot:
                        raise FormulaError("Invalid number literal.", i)
                    has_dot = True
                i += 1
            if i < n and trimmed[i] in ("e", "E"):
                exp_pos = i
                i += 1
                if i < n and trimmed[i] in ("+", "-"):
                    i += 1
                digits_start = i
                while i < n and trimmed[i].isdigit():
                    i += 1
                if i == digits_start:
                    raise FormulaError("Invalid exponent in number literal.", exp_pos)
            raw_num = trimmed[start:i]
            try:
                val = float(raw_num)
            except ValueError as error:
                raise FormulaError(f'Invalid number "{raw_num}".', start) from error
            if not math.isfinite(val):
                raise FormulaError(f'Invalid number "{raw_num}".', start)
            out.append(raw_num)
            continue

        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (trimmed[i].isalnum() or trimmed[i] == "_"):
                i += 1
            ident = trimmed[start:i]
            if ident.startswith("__"):
                raise FormulaError(f'Disallowed identifier "{ident}".', start)
            lower = ident.lower()
            if lower in ("and", "or", "not"):
                out.append(f" {lower} ")
            elif lower == "null":
                out.append(_NULL_PLACEHOLDER)
            elif lower == "if":
                # Peek past whitespace to see if this is an if(...) call.
                j = i
                while j < n and trimmed[j].isspace():
                    j += 1
                if j < n and trimmed[j] == "(":
                    out.append(_IF_PLACEHOLDER)
                else:
                    raise FormulaError('Unexpected keyword "if" without "(".', start)
            else:
                out.append(ident)
            continue

        two = trimmed[i : i + 2]
        if two in ("<=", ">=", "==", "!=", "**"):
            out.append(two)
            i += 2
            continue
        if two == "&&":
            out.append(" and ")
            i += 2
            continue
        if two == "||":
            out.append(" or ")
            i += 2
            continue

        if ch == "^":
            out.append(" ** ")
            i += 1
            continue
        if ch == "!":
            out.append(" not ")
            i += 1
            continue
        if ch in "+-*/%<>(),":
            out.append(ch)
            i += 1
            continue

        raise FormulaError(f'Unexpected character "{ch}".', i)

    return "".join(out).strip(), placeholders


def _check_ast_and_bind(
    tree: ast.Expression,
    placeholders: Mapping[str, tuple[str, bool]],
    resolver: Callable[[str, bool], str | None],
    *,
    allow_stateful: bool = False,
) -> tuple[dict[str, str], tuple[str, ...], bool]:
    """Validate AST against the strict whitelist and bind all channel names."""
    bindings: dict[str, str] = {}
    deps: list[str] = []
    seen_deps: set[str] = set()
    unknown: list[str] = []
    node_count = 0
    is_stateful = False

    def walk(node: ast.AST, depth: int) -> None:
        nonlocal node_count, is_stateful
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise FormulaError("Formula is too complex.")
        if depth > MAX_AST_DEPTH:
            raise FormulaError("Formula nesting depth is too deep.")

        if isinstance(node, ast.Expression):
            walk(node.body, depth + 1)
            return

        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float) or not math.isfinite(
                float(node.value)
            ):
                raise FormulaError("Only finite numeric literals are allowed.")
            return

        if isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                raise FormulaError("Invalid reference context.")
            if node.id == _IF_PLACEHOLDER:
                raise FormulaError('Unexpected use of "if".')
            if node.id == _NULL_PLACEHOLDER:
                return
            if node.id in placeholders:
                raw_ref, bracketed = placeholders[node.id]
            else:
                raw_ref, bracketed = node.id, False
            target = resolver(raw_ref, bracketed)
            if target is None:
                unknown.append(f"[{raw_ref}]" if bracketed else raw_ref)
            else:
                bindings[node.id] = target
                if target not in seen_deps:
                    seen_deps.add(target)
                    deps.append(target)
            return

        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
                raise FormulaError("Unsupported unary operator.")
            walk(node.operand, depth + 1)
            return

        if isinstance(node, ast.BinOp):
            if not isinstance(
                node.op,
                (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow),
            ):
                raise FormulaError("Unsupported binary operator.")
            walk(node.left, depth + 1)
            walk(node.right, depth + 1)
            return

        if isinstance(node, ast.BoolOp):
            if not isinstance(node.op, (ast.And, ast.Or)):
                raise FormulaError("Unsupported boolean operator.")
            for value in node.values:
                walk(value, depth + 1)
            return

        if isinstance(node, ast.Compare):
            for op in node.ops:
                if not isinstance(
                    op,
                    (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq),
                ):
                    raise FormulaError("Unsupported comparison operator.")
            walk(node.left, depth + 1)
            for comparator in node.comparators:
                walk(comparator, depth + 1)
            return

        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise FormulaError("Only direct function calls are allowed.")
            if node.keywords:
                raise FormulaError("Keyword arguments are not supported in formulas.")
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    raise FormulaError("Starred arguments are not supported.")
            raw_fn = node.func.id
            if raw_fn == _IF_PLACEHOLDER:
                if len(node.args) != 3:
                    raise FormulaError("if() expects 3 arguments.")
            else:
                fn_name = raw_fn.lower()
                if fn_name in _STATEFUL_FUNCTIONS:
                    if not allow_stateful:
                        raise FormulaError(
                            f'"{fn_name}()" is only supported in stateful derived channels.'
                        )
                    is_stateful = True
                    min_args, max_args = _STATEFUL_FUNCTIONS[fn_name]
                elif fn_name in _ALLOWED_FUNCTIONS:
                    min_args, max_args, _fn = _ALLOWED_FUNCTIONS[fn_name]
                else:
                    raise FormulaError(f'Unknown function "{raw_fn}()".')
                if not min_args <= len(node.args) <= max_args:
                    expected = (
                        str(min_args)
                        if min_args == max_args
                        else f"{min_args}..{max_args}"
                    )
                    raise FormulaError(
                        f"{fn_name}() expects {expected} arguments."
                    )
            for arg in node.args:
                walk(arg, depth + 1)
            return

        raise FormulaError(f"Unsupported expression construct: {type(node).__name__}.")

    walk(tree, 0)
    if unknown:
        formatted = ", ".join(f'"{item}"' for item in unknown)
        raise FormulaError(f"Unknown channel {formatted}.")
    return bindings, tuple(deps), is_stateful


def _eval_node(
    node: ast.AST,
    bindings: Mapping[str, str],
    read_value: Callable[[str], Any],
    *,
    timestamp: float | None = None,
    state: StatefulEvalContext | None = None,
) -> float | None:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, bindings, read_value, timestamp=timestamp, state=state)

    if isinstance(node, ast.Constant):
        return float(node.value)

    if isinstance(node, ast.Name):
        if node.id == _NULL_PLACEHOLDER:
            return None
        channel_key = bindings.get(node.id)
        if channel_key is None:
            return None
        return parse_numeric(read_value(channel_key))

    if isinstance(node, ast.UnaryOp):
        val = _eval_node(node.operand, bindings, read_value, timestamp=timestamp, state=state)
        if val is None:
            return None
        if isinstance(node.op, ast.UAdd):
            return +val
        if isinstance(node.op, ast.USub):
            return -val
        if isinstance(node.op, ast.Not):
            return 0.0 if val != 0.0 else 1.0
        return None

    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, bindings, read_value, timestamp=timestamp, state=state)
        right = _eval_node(node.right, bindings, read_value, timestamp=timestamp, state=state)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Add):
            out = left + right
        elif isinstance(node.op, ast.Sub):
            out = left - right
        elif isinstance(node.op, ast.Mult):
            out = left * right
        elif isinstance(node.op, ast.Div):
            if right == 0.0:
                return None
            out = left / right
        elif isinstance(node.op, ast.Mod):
            if right == 0.0:
                return None
            out = left % right
        elif isinstance(node.op, ast.Pow):
            return _safe_pow(left, right)
        else:
            return None
        return out if math.isfinite(out) else None

    if isinstance(node, ast.BoolOp):
        # Match strict missing-value propagation across operands.
        values: list[float] = []
        for item in node.values:
            val = _eval_node(item, bindings, read_value, timestamp=timestamp, state=state)
            if val is None:
                return None
            values.append(val)
        if isinstance(node.op, ast.And):
            return 1.0 if all(v != 0.0 for v in values) else 0.0
        if isinstance(node.op, ast.Or):
            return 1.0 if any(v != 0.0 for v in values) else 0.0
        return None

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, bindings, read_value, timestamp=timestamp, state=state)
        if left is None:
            return None
        current = left
        all_true = True
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_node(comparator, bindings, read_value, timestamp=timestamp, state=state)
            if right is None:
                return None
            if all_true:
                if isinstance(op, ast.Lt):
                    all_true = current < right
                elif isinstance(op, ast.LtE):
                    all_true = current <= right
                elif isinstance(op, ast.Gt):
                    all_true = current > right
                elif isinstance(op, ast.GtE):
                    all_true = current >= right
                elif isinstance(op, ast.Eq):
                    all_true = current == right
                elif isinstance(op, ast.NotEq):
                    all_true = current != right
                else:
                    return None
            current = right
        return 1.0 if all_true else 0.0

    if isinstance(node, ast.Call):
        raw_fn = node.func.id  # validated to be ast.Name
        if raw_fn == _IF_PLACEHOLDER:
            cond = _eval_node(node.args[0], bindings, read_value, timestamp=timestamp, state=state)
            if cond is None:
                return None
            branch = node.args[1] if cond != 0.0 else node.args[2]
            return _eval_node(branch, bindings, read_value, timestamp=timestamp, state=state)
        fn_name = raw_fn.lower()
        if fn_name in _STATEFUL_FUNCTIONS:
            if state is None:
                return None
            x_val = _eval_node(node.args[0], bindings, read_value, timestamp=timestamp, state=state)
            p_val = _eval_node(node.args[1], bindings, read_value, timestamp=timestamp, state=state)
            if x_val is None or p_val is None:
                return None
            if fn_name == "deriv":
                return state.step_deriv(id(node), x_val, p_val, timestamp)
            if fn_name == "ema":
                return state.step_ema(id(node), x_val, p_val, timestamp)
            return None
        _min_a, _max_a, impl = _ALLOWED_FUNCTIONS[fn_name]
        args: list[float] = []
        for arg in node.args:
            val = _eval_node(arg, bindings, read_value, timestamp=timestamp, state=state)
            if val is None:
                return None
            args.append(val)
        out = impl(args)
        if out is None or not math.isfinite(out):
            return None
        return float(out)

    return None


def _sanitize_vec_infinities(buf: array) -> array:
    """Replace any +-inf entries with NaN to match scalar isfinite semantics."""
    inf = math.inf
    neg_inf = -math.inf
    if inf not in buf and neg_inf not in buf:
        return buf
    nan = math.nan
    isfinite = math.isfinite
    return array("f", (v if isfinite(v) else nan for v in buf))


def _eval_vec_ast(
    node: ast.AST,
    bindings: Mapping[str, str],
    cols_by_key: Mapping[str, Sequence[float]],
    length: int,
) -> array | None:
    """Fast C-loop vector evaluation for pure arithmetic ASTs over aligned slices.

    Returns ``None`` if the AST contains constructs requiring per-sample
    evaluation (conditionals, comparisons, variable division, function calls).
    """
    if isinstance(node, ast.Expression):
        return _eval_vec_ast(node.body, bindings, cols_by_key, length)
    if isinstance(node, ast.Constant):
        cval = float(node.value)
        if not math.isfinite(cval):
            return None
        return array("f", repeat(cval, length))
    if isinstance(node, ast.Name):
        if node.id == _NULL_PLACEHOLDER:
            return array("f", repeat(math.nan, length))
        channel_key = bindings.get(node.id)
        if channel_key is None:
            return array("f", repeat(math.nan, length))
        col = cols_by_key.get(channel_key)
        if col is None:
            return array("f", repeat(math.nan, length))
        if isinstance(col, array) and col.typecode == "f":
            return _sanitize_vec_infinities(col)
        nan = math.nan
        isfinite = math.isfinite
        return array("f", (float(v) if (v is not None and isfinite(v)) else nan for v in col))
    if isinstance(node, ast.UnaryOp):
        sub = _eval_vec_ast(node.operand, bindings, cols_by_key, length)
        if sub is None:
            return None
        if isinstance(node.op, ast.UAdd):
            return sub
        if isinstance(node.op, ast.USub):
            return array("f", map(operator.neg, sub))
        return None
    if isinstance(node, ast.BinOp):
        op = node.op
        if isinstance(op, ast.Div) and isinstance(node.right, ast.Constant):
            denom = float(node.right.value)
            if denom == 0.0 or not math.isfinite(denom):
                return array("f", repeat(math.nan, length))
            left = _eval_vec_ast(node.left, bindings, cols_by_key, length)
            if left is None:
                return None
            return _sanitize_vec_infinities(array("f", map(operator.mul, left, repeat(1.0 / denom, length))))
        op_fn = (
            operator.add
            if isinstance(op, ast.Add)
            else (
                operator.sub
                if isinstance(op, ast.Sub)
                else (operator.mul if isinstance(op, ast.Mult) else None)
            )
        )
        if op_fn is None:
            return None
        left = _eval_vec_ast(node.left, bindings, cols_by_key, length)
        if left is None:
            return None
        right = _eval_vec_ast(node.right, bindings, cols_by_key, length)
        if right is None:
            return None
        return _sanitize_vec_infinities(array("f", map(op_fn, left, right)))
    return None


def _build_fast_evaluator(
    node: ast.AST,
    bindings: Mapping[str, str],
    *,
    col_index: Mapping[str, int] | None = None,
) -> Callable[[Any], float | None]:
    """Compile a validated AST into direct Python closures without per-call AST dispatch."""
    isfinite = math.isfinite

    if isinstance(node, ast.Expression):
        return _build_fast_evaluator(node.body, bindings, col_index=col_index)

    if isinstance(node, ast.Constant):
        cval = float(node.value)
        return lambda _src, _c=cval: _c

    if isinstance(node, ast.Name):
        if node.id == _NULL_PLACEHOLDER:
            return lambda _src: None
        channel_key = bindings.get(node.id)
        if channel_key is None:
            return lambda _src: None
        if col_index is not None:
            idx = col_index[channel_key]
            def _read_col(row, _i=idx):
                v = row[_i]
                return v if v == v and isfinite(v) else None
            return _read_col
        return lambda read_value, _k=channel_key: parse_numeric(read_value(_k))

    if isinstance(node, ast.UnaryOp):
        sub = _build_fast_evaluator(node.operand, bindings, col_index=col_index)
        if isinstance(node.op, ast.UAdd):
            return lambda src, _s=sub: _s(src)
        if isinstance(node.op, ast.USub):
            def _neg(src, _s=sub):
                v = _s(src)
                return None if v is None else -v
            return _neg
        if isinstance(node.op, ast.Not):
            def _not(src, _s=sub):
                v = _s(src)
                return None if v is None else (0.0 if v != 0.0 else 1.0)
            return _not
        return lambda _src: None

    if isinstance(node, ast.BinOp):
        lf = _build_fast_evaluator(node.left, bindings, col_index=col_index)
        rf = _build_fast_evaluator(node.right, bindings, col_index=col_index)
        op = node.op
        if isinstance(op, ast.Add):
            def _add(src, _l=lf, _r=rf):
                a = _l(src)
                if a is None:
                    return None
                b = _r(src)
                if b is None:
                    return None
                out = a + b
                return out if isfinite(out) else None
            return _add
        if isinstance(op, ast.Sub):
            def _sub(src, _l=lf, _r=rf):
                a = _l(src)
                if a is None:
                    return None
                b = _r(src)
                if b is None:
                    return None
                out = a - b
                return out if isfinite(out) else None
            return _sub
        if isinstance(op, ast.Mult):
            def _mul(src, _l=lf, _r=rf):
                a = _l(src)
                if a is None:
                    return None
                b = _r(src)
                if b is None:
                    return None
                out = a * b
                return out if isfinite(out) else None
            return _mul
        if isinstance(op, ast.Div):
            def _div(src, _l=lf, _r=rf):
                a = _l(src)
                if a is None:
                    return None
                b = _r(src)
                if b is None or b == 0.0:
                    return None
                out = a / b
                return out if isfinite(out) else None
            return _div
        if isinstance(op, ast.Mod):
            def _mod(src, _l=lf, _r=rf):
                a = _l(src)
                if a is None:
                    return None
                b = _r(src)
                if b is None or b == 0.0:
                    return None
                out = a % b
                return out if isfinite(out) else None
            return _mod
        if isinstance(op, ast.Pow):
            def _pow(src, _l=lf, _r=rf):
                a = _l(src)
                if a is None:
                    return None
                b = _r(src)
                if b is None:
                    return None
                return _safe_pow(a, b)
            return _pow
        return lambda _src: None

    if isinstance(node, ast.BoolOp):
        subs = tuple(_build_fast_evaluator(it, bindings, col_index=col_index) for it in node.values)
        is_and = isinstance(node.op, ast.And)
        def _bool(src, _subs=subs, _and=is_and):
            vals = []
            for fn in _subs:
                v = fn(src)
                if v is None:
                    return None
                vals.append(v)
            if _and:
                return 1.0 if all(v != 0.0 for v in vals) else 0.0
            return 1.0 if any(v != 0.0 for v in vals) else 0.0
        return _bool

    if isinstance(node, ast.Compare):
        lf = _build_fast_evaluator(node.left, bindings, col_index=col_index)
        comp_fns = tuple(_build_fast_evaluator(c, bindings, col_index=col_index) for c in node.comparators)
        ops = tuple(node.ops)
        def _cmp(src, _l=lf, _ops=ops, _comps=comp_fns):
            cur = _l(src)
            if cur is None:
                return None
            all_true = True
            for op_i, cfn in zip(_ops, _comps):
                nxt = cfn(src)
                if nxt is None:
                    return None
                if all_true:
                    if isinstance(op_i, ast.Lt):
                        all_true = cur < nxt
                    elif isinstance(op_i, ast.LtE):
                        all_true = cur <= nxt
                    elif isinstance(op_i, ast.Gt):
                        all_true = cur > nxt
                    elif isinstance(op_i, ast.GtE):
                        all_true = cur >= nxt
                    elif isinstance(op_i, ast.Eq):
                        all_true = cur == nxt
                    elif isinstance(op_i, ast.NotEq):
                        all_true = cur != nxt
                    else:
                        return None
                cur = nxt
            return 1.0 if all_true else 0.0
        return _cmp

    if isinstance(node, ast.Call):
        raw_fn = node.func.id
        arg_fns = tuple(_build_fast_evaluator(a, bindings, col_index=col_index) for a in node.args)
        if raw_fn == _IF_PLACEHOLDER:
            c_fn, t_fn, f_fn = arg_fns
            def _if(src, _c=c_fn, _t=t_fn, _f=f_fn):
                cond = _c(src)
                if cond is None:
                    return None
                return _t(src) if cond != 0.0 else _f(src)
            return _if
        _min_a, _max_a, impl = _ALLOWED_FUNCTIONS[raw_fn.lower()]
        def _call(src, _args=arg_fns, _impl=impl):
            vals = []
            for fn in _args:
                v = fn(src)
                if v is None:
                    return None
                vals.append(v)
            out = _impl(vals)
            if out is None or not isfinite(out):
                return None
            return float(out)
        return _call

    return lambda _src: None


def compile_formula(
    source: str,
    catalog: ChannelCatalog,
    *,
    allow_stateful: bool = False,
) -> CompiledFormula:
    """Parse, validate, and bind one formula against ``catalog``."""
    expr_text, placeholders = _preprocess_formula(source)
    try:
        tree = ast.parse(expr_text, mode="eval")
    except SyntaxError as error:
        raise FormulaError(
            f"Syntax error in formula: {error.msg}.",
            error.offset,
        ) from error

    def resolver(token: str, bracketed: bool) -> str | None:
        return catalog.resolve_key(token, prefer_exact=bracketed)

    bindings, deps, is_stateful = _check_ast_and_bind(
        tree,
        placeholders,
        resolver,
        allow_stateful=allow_stateful,
    )
    col_index = {dep: idx for idx, dep in enumerate(deps)}
    fast_eval = None if is_stateful else _build_fast_evaluator(tree, bindings)
    col_eval = None if is_stateful else _build_fast_evaluator(tree, bindings, col_index=col_index)
    return CompiledFormula(
        source=source.strip(),
        tree=tree,
        bindings=bindings,
        dependencies=deps,
        fast_eval=fast_eval,
        col_eval=col_eval,
        col_deps=deps,
        is_stateful=is_stateful,
    )


def evaluate_compiled(
    compiled: CompiledFormula,
    read_value: Callable[[str], Any],
    *,
    timestamp: float | None = None,
    state: StatefulEvalContext | None = None,
) -> float | None:
    """Evaluate a pre-compiled formula using ``read_value(channel_key)``."""
    if not compiled.is_stateful and compiled.fast_eval is not None:
        result = compiled.fast_eval(read_value)
    else:
        result = _eval_node(
            compiled.tree,
            compiled.bindings,
            read_value,
            timestamp=timestamp,
            state=state,
        )
    if result is None or not math.isfinite(result):
        return None
    return result


def detect_cycle(
    target_key: str,
    direct_deps: Iterable[str],
    dependency_graph: Mapping[str, Iterable[str]],
) -> tuple[str, ...] | None:
    """Return the cycle path starting at target_key, or None if acyclic."""
    graph: dict[str, tuple[str, ...]] = {
        key: tuple(deps) for key, deps in dependency_graph.items()
    }
    graph[target_key] = tuple(direct_deps)

    visiting: set[str] = set()
    visited: set[str] = set()
    path: list[str] = []

    def dfs(node: str) -> tuple[str, ...] | None:
        if node in visiting:
            idx = path.index(node)
            return tuple([*path[idx:], node])
        if node in visited or node not in graph:
            return None
        visiting.add(node)
        path.append(node)
        for nxt in graph[node]:
            cyc = dfs(nxt)
            if cyc is not None:
                return cyc
        path.pop()
        visiting.remove(node)
        visited.add(node)
        return None

    return dfs(target_key)


class VirtualEngine:
    """Compiled collection of virtual parameters bound to a channel catalog."""

    def __init__(
        self,
        base_catalog: ChannelCatalog,
        params: Iterable[VirtualParam] = (),
    ) -> None:
        self._base_catalog = base_catalog
        self._params: tuple[VirtualParam, ...] = tuple(params)
        self._by_key: dict[str, VirtualParam] = {}
        self._compiled: dict[str, CompiledFormula] = {}
        self._errors: dict[str, str] = {}

        # First pass: register virtual channel specs so cross-virtual refs resolve.
        initial_specs: list[ChannelSpec] = []
        for param in self._params:
            key = param.key
            if key in self._by_key:
                continue
            self._by_key[key] = param
            initial_specs.append(
                ChannelSpec(
                    key=key,
                    label=param.name,
                    group="Virtual (fx)",
                    unit=param.unit,
                    digits=param.digits,
                    alias=param.effective_alias,
                    numeric=True,
                    description=param.description,
                    source="virtual",
                    is_virtual=True,
                    formula=param.formula,
                )
            )
        prelim_catalog = base_catalog.with_virtuals(initial_specs)

        # Second pass: compile every formula and gather raw dependency graph.
        raw_compiled: dict[str, CompiledFormula] = {}
        dep_graph: dict[str, tuple[str, ...]] = {}
        for key, param in self._by_key.items():
            try:
                compiled = compile_formula(param.formula, prelim_catalog)
            except FormulaError as error:
                self._errors[key] = error.message
                dep_graph[key] = ()
            else:
                raw_compiled[key] = compiled
                dep_graph[key] = compiled.dependencies

        # Third pass: reject cycles and finalize catalog with exact depends_on.
        final_specs: list[ChannelSpec] = []
        for spec in initial_specs:
            key = spec.key
            compiled = raw_compiled.get(key)
            if compiled is not None:
                cycle = detect_cycle(key, compiled.dependencies, dep_graph)
                if cycle is not None:
                    self._errors[key] = (
                        "Circular reference: " + " -> ".join(cycle) + "."
                    )
                    deps: tuple[str, ...] = ()
                else:
                    self._compiled[key] = compiled
                    deps = compiled.dependencies
            else:
                deps = ()
            final_specs.append(
                ChannelSpec(
                    key=spec.key,
                    label=spec.label,
                    group="Virtual (fx)",
                    unit=spec.unit,
                    digits=spec.digits,
                    alias=spec.alias,
                    numeric=True,
                    description=spec.description,
                    source="virtual",
                    is_virtual=True,
                    formula=spec.formula,
                    depends_on=deps,
                )
            )
        self._catalog = base_catalog.with_virtuals(final_specs)

    @property
    def catalog(self) -> ChannelCatalog:
        return self._catalog

    @property
    def params(self) -> tuple[VirtualParam, ...]:
        return self._params

    def error_for(self, key: str) -> str | None:
        return self._errors.get(key)

    def compiled_for(self, key: str) -> CompiledFormula | None:
        return self._compiled.get(key)

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self._by_key.keys())

    def transitive_dependencies(self, key: str) -> tuple[str, ...]:
        """Return all non-virtual base channel keys transitively required by ``key``."""
        seen: set[str] = set()
        base: list[str] = []

        def _visit(current: str) -> None:
            if current in seen:
                return
            seen.add(current)
            compiled = self._compiled.get(current)
            if compiled is None:
                return
            for dep in compiled.dependencies:
                if dep in self._by_key:
                    _visit(dep)
                elif dep not in seen:
                    seen.add(dep)
                    base.append(dep)

        _visit(key)
        return tuple(base)

    def validate_candidate(
        self,
        formula: str,
        *,
        self_key: str | None = None,
        extra_params: Iterable[VirtualParam] = (),
    ) -> FormulaValidation:
        """Validate a formula draft against current and candidate virtuals."""
        all_params: list[VirtualParam] = [
            param for param in self._params if param.key != self_key
        ]
        all_params.extend(extra_params)
        if self_key is not None and not any(p.key == self_key for p in all_params):
            all_params.append(
                VirtualParam(
                    id="vp-draft",
                    name=self_key.removeprefix("fx:"),
                    alias=self_key.removeprefix("fx:"),
                    formula=formula,
                )
            )
        preview_specs = [
            ChannelSpec(
                key=param.key,
                label=param.name,
                group="Virtual (fx)",
                unit=param.unit,
                digits=param.digits,
                alias=param.effective_alias,
                numeric=True,
                description=param.description,
                source="virtual",
                is_virtual=True,
                formula=param.formula,
            )
            for param in all_params
        ]
        preview_catalog = self._base_catalog.with_virtuals(preview_specs)
        try:
            compiled = compile_formula(formula, preview_catalog)
        except FormulaError as error:
            return FormulaValidation(ok=False, error=error.message)

        if self_key is not None:
            dep_graph: dict[str, tuple[str, ...]] = {}
            for param in all_params:
                if param.key == self_key:
                    dep_graph[param.key] = compiled.dependencies
                    continue
                try:
                    other = compile_formula(param.formula, preview_catalog)
                except FormulaError:
                    dep_graph[param.key] = ()
                else:
                    dep_graph[param.key] = other.dependencies
            cycle = detect_cycle(self_key, compiled.dependencies, dep_graph)
            if cycle is not None:
                return FormulaValidation(
                    ok=False,
                    error="Circular reference: " + " -> ".join(cycle) + ".",
                )
        return FormulaValidation(
            ok=True,
            dependencies=compiled.dependencies,
            compiled=compiled,
        )

    def evaluate(
        self,
        key: str,
        read_value: Callable[[str], Any],
        *,
        _memo: dict[str, float | None] | None = None,
        _stack: set[str] | None = None,
    ) -> float | None:
        """Evaluate one virtual parameter over live values or a replay row."""
        if _memo is not None and key in _memo:
            return _memo[key]
        compiled = self._compiled.get(key)
        if compiled is None:
            return None
        stack = _stack if _stack is not None else set()
        if key in stack:
            return None
        stack.add(key)
        try:
            def resolve_dep(dep_key: str) -> Any:
                if dep_key in self._by_key:
                    return self.evaluate(
                        dep_key,
                        read_value,
                        _memo=_memo,
                        _stack=stack,
                    )
                return read_value(dep_key)

            result = evaluate_compiled(compiled, resolve_dep)
        finally:
            stack.remove(key)
        if _memo is not None:
            _memo[key] = result
        return result

    def evaluate_column(
        self,
        key: str,
        columns: Mapping[str, Sequence[float]],
        length: int,
        *,
        _memo: dict[str, array] | None = None,
    ) -> array:
        """Vector-evaluate a virtual parameter over aligned ``array('f')`` columns."""
        return self.evaluate_column_slice(key, columns, 0, max(0, int(length)), _memo=_memo)

    def evaluate_column_slice(
        self,
        key: str,
        columns: Mapping[str, Sequence[float]],
        start: int,
        stop: int,
        *,
        _memo: dict[str, array] | None = None,
    ) -> array:
        """Vector-evaluate a virtual parameter over ``[start:stop]`` of aligned columns."""
        if _memo is not None and key in _memo:
            return _memo[key]
        nan = math.nan
        s0 = max(0, int(start))
        s1 = max(s0, int(stop))
        length = s1 - s0
        compiled = self._compiled.get(key)
        if compiled is None or length <= 0:
            res = array("f", [nan] * max(0, length))
            if _memo is not None:
                _memo[key] = res
            return res

        memo = _memo if _memo is not None else {}
        dep_cols: list[Sequence[float] | None] = []
        cols_by_key: dict[str, Sequence[float]] = {}
        for dep in compiled.col_deps:
            if dep in self._by_key:
                dep_arr = self.evaluate_column_slice(dep, columns, s0, s1, _memo=memo)
                dep_cols.append(dep_arr)
                cols_by_key[dep] = dep_arr
            else:
                raw_col = columns.get(dep)
                if raw_col is None:
                    dep_cols.append(None)
                else:
                    sl = raw_col if (s0 == 0 and len(raw_col) == length) else raw_col[s0:s1]
                    dep_cols.append(sl)
                    cols_by_key[dep] = sl

        vec_out = _eval_vec_ast(compiled.tree, compiled.bindings, cols_by_key, length)
        if vec_out is not None:
            memo[key] = vec_out
            return vec_out

        if any(col is None for col in dep_cols):
            # Missing column still needs evaluation for constants / if(...) branches.
            missing_col = array("f", [nan] * length)
            resolved_cols = [missing_col if col is None else col for col in dep_cols]
        else:
            resolved_cols = dep_cols  # type: ignore[assignment]

        col_eval = compiled.col_eval
        out = array("f")
        if col_eval is not None:
            n_deps = len(resolved_cols)
            if n_deps == 0:
                val = col_eval(())
                fill = nan if val is None else val
                out = array("f", [fill] * length)
            elif n_deps == 1:
                c0 = resolved_cols[0]
                row = [0.0]
                out_list = [nan] * length
                for i in range(length):
                    row[0] = c0[i]
                    v = col_eval(row)
                    if v is not None:
                        out_list[i] = v
                out.fromlist(out_list)
            elif n_deps == 2:
                c0, c1 = resolved_cols
                row = [0.0, 0.0]
                out_list = [nan] * length
                for i in range(length):
                    row[0] = c0[i]
                    row[1] = c1[i]
                    v = col_eval(row)
                    if v is not None:
                        out_list[i] = v
                out.fromlist(out_list)
            elif n_deps == 4:
                c0, c1, c2, c3 = resolved_cols
                row = [0.0, 0.0, 0.0, 0.0]
                out_list = [nan] * length
                for i in range(length):
                    row[0] = c0[i]
                    row[1] = c1[i]
                    row[2] = c2[i]
                    row[3] = c3[i]
                    v = col_eval(row)
                    if v is not None:
                        out_list[i] = v
                out.fromlist(out_list)
            else:
                row = [0.0] * n_deps
                out_list = [nan] * length
                for i in range(length):
                    for d_idx in range(n_deps):
                        row[d_idx] = resolved_cols[d_idx][i]
                    v = col_eval(row)
                    if v is not None:
                        out_list[i] = v
                out.fromlist(out_list)
        else:
            out_list = [nan] * length
            for i in range(length):
                row_map = {
                    dep: resolved_cols[d_idx][i]
                    for d_idx, dep in enumerate(compiled.col_deps)
                    if resolved_cols[d_idx][i] == resolved_cols[d_idx][i]
                }
                v = self.evaluate(key, row_map.get)
                if v is not None:
                    out_list[i] = v
            out.fromlist(out_list)
        memo[key] = out
        return out

    def evaluate_all(
        self,
        read_value: Callable[[str], Any],
    ) -> dict[str, float | None]:
        """Evaluate every registered virtual parameter with shared memoization."""
        memo: dict[str, float | None] = {}
        for key in self._by_key:
            self.evaluate(
                key,
                read_value,
                _memo=memo,
            )
        return memo


class DerivedEngine:
    """DAG-ordered evaluator for declarative ``TelemetryDef.derived`` channels.

    Evaluates canonical (non-``fx:``) derived channel formulas over the shared
    safe AST/stateful engine, supporting ``null``, ``deriv(x, window_s)``, and
    ``ema(x, tau_s)`` without any GUI dependency.
    """

    def __init__(
        self,
        base_catalog: ChannelCatalog,
        definitions: Sequence[tuple[ChannelSpec, str]] = (),
    ) -> None:
        self._state = StatefulEvalContext()
        self._compiled: dict[str, CompiledFormula] = {}
        self._errors: dict[str, str] = {}
        self._topo_order: tuple[str, ...] = ()
        self._dependents: dict[str, set[str]] = {}

        derived_specs: list[ChannelSpec] = []
        formulas: dict[str, str] = {}
        for spec, formula in definitions:
            if spec.key in formulas:
                continue
            formulas[spec.key] = formula
            derived_specs.append(spec)

        full_catalog = base_catalog.with_virtuals(derived_specs)
        raw_compiled: dict[str, CompiledFormula] = {}
        dep_graph: dict[str, tuple[str, ...]] = {}
        for key, formula in formulas.items():
            try:
                comp = compile_formula(formula, full_catalog, allow_stateful=True)
            except FormulaError as exc:
                self._errors[key] = exc.message
                dep_graph[key] = ()
            else:
                raw_compiled[key] = comp
                dep_graph[key] = comp.dependencies

        for key, comp in raw_compiled.items():
            cyc = detect_cycle(key, comp.dependencies, dep_graph)
            if cyc is not None:
                self._errors[key] = "Circular reference: " + " -> ".join(cyc) + "."
            else:
                self._compiled[key] = comp

        order: list[str] = []
        visited: set[str] = set()

        def _visit(k: str) -> None:
            if k in visited or k not in self._compiled:
                return
            visited.add(k)
            for dep in self._compiled[k].dependencies:
                if dep in self._compiled:
                    _visit(dep)
            order.append(k)

        for key in formulas:
            _visit(key)
        self._topo_order = tuple(order)

        for key in self._topo_order:
            seen: set[str] = set()
            stack = list(self._compiled[key].dependencies)
            while stack:
                dep = stack.pop()
                if dep in seen:
                    continue
                seen.add(dep)
                self._dependents.setdefault(dep, set()).add(key)
                if dep in self._compiled:
                    stack.extend(self._compiled[dep].dependencies)

    @property
    def errors(self) -> Mapping[str, str]:
        return dict(self._errors)

    @property
    def keys(self) -> tuple[str, ...]:
        return self._topo_order

    def reset(self) -> None:
        self._state.reset()

    def evaluate_all(
        self,
        values: Mapping[str, Any],
        *,
        timestamp: float | None = None,
        changed_keys: Iterable[str] | None = None,
    ) -> dict[str, float | None]:
        """Evaluate derived channels affected by ``changed_keys`` (or all if ``None``).

        Returns a mapping for every evaluated channel, including ``None`` when
        a formula evaluates to ``null`` or lacks valid inputs, so downstream
        derived channels and callers never read stale cached values.
        """
        if not self._topo_order:
            return {}
        if changed_keys is not None:
            active: set[str] = set()
            for ck in changed_keys:
                deps = self._dependents.get(ck)
                if deps:
                    active.update(deps)
            if not active:
                return {}
        else:
            active = set(self._topo_order)

        evaluated: dict[str, float | None] = {}

        def _reader(k: str) -> Any:
            if k in evaluated:
                return evaluated[k]
            return values.get(k)

        for key in self._topo_order:
            if key not in active:
                continue
            comp = self._compiled[key]
            evaluated[key] = evaluate_compiled(
                comp,
                _reader,
                timestamp=timestamp,
                state=self._state,
            )
        return evaluated
