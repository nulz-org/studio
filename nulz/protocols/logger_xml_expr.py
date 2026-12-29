"""Safe JEP multi-variable expression compiler for RomRaider ``<depends>`` parameters."""

from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, cast

from nulz.jep import (
    MAX_JEP_AST_NODES,
    MAX_JEP_EXPR_LEN,
    SAFE_CONSTANTS,
    compile_safe_jep_lambda,
    parse_and_rewrite_jep,
    preprocess_jep_expr,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

MAX_COMPUTED_EXPR_LEN = MAX_JEP_EXPR_LEN
MAX_COMPUTED_AST_NODES = MAX_JEP_AST_NODES

_BRACKET_REF_RE = re.compile(r"\[([A-Za-z][A-Za-z0-9_]*)(?::([^\]]*))?\]")


@dataclass(frozen=True)
class LoggerParamRef:
    """One parameter reference inside a RomRaider ``<depends>`` expression."""

    param_id: str
    unit: str | None = None


@dataclass(frozen=True)
class CompiledComputedExpr:
    """Compiled sandboxed evaluator for a multi-parameter RomRaider expression."""

    expr: str
    refs: tuple[LoggerParamRef, ...]
    param_ids: tuple[str, ...]
    _fn: Callable[[Sequence[float]], float]

    def evaluate(self, values: Sequence[float]) -> float:
        val = float(self._fn(values))
        if not math.isfinite(val):
            raise ValueError(f"non-finite computed result in {self.expr!r}")
        return val


def _extract_bracket_refs(
    text: str,
    depends_exact: Mapping[str, str],
    depends_ci: Mapping[str, str],
) -> tuple[str, list[LoggerParamRef], dict[LoggerParamRef, int], dict[str, int]]:
    refs: list[LoggerParamRef] = []
    ref_to_slot: dict[LoggerParamRef, int] = {}
    placeholder_to_slot: dict[str, int] = {}
    slot_to_placeholder: dict[int, str] = {}

    def _replace(match: re.Match[str]) -> str:
        raw_id = str(match.group(1)).strip()
        raw_unit_opt = match.group(2)
        unit: str | None = None
        if raw_unit_opt is not None:
            unit = str(raw_unit_opt).strip()
            if not unit:
                raise ValueError(f"empty unit qualifier in computed expression {text!r}")
        canonical_id = depends_exact.get(raw_id) or depends_ci.get(raw_id.lower()) or raw_id
        ref = LoggerParamRef(param_id=canonical_id, unit=unit)
        slot = ref_to_slot.get(ref)
        if slot is None:
            slot = len(refs)
            refs.append(ref)
            ref_to_slot[ref] = slot
            token = f"__lr_{slot}_"
            while token in text or token in placeholder_to_slot:
                token += "x"
            placeholder_to_slot[token] = slot
            slot_to_placeholder[slot] = token
        return slot_to_placeholder[slot]

    substituted = _BRACKET_REF_RE.sub(_replace, text)
    if "[" in substituted or "]" in substituted:
        raise ValueError(f"malformed bracketed reference in computed expression {text!r}")
    return substituted, refs, ref_to_slot, placeholder_to_slot


def _slot_node(slot: int) -> ast.expr:
    return ast.Subscript(
        value=ast.Name(id="_v", ctx=ast.Load()),
        slice=ast.Constant(value=slot),
        ctx=ast.Load(),
    )


def _make_computed_name_resolver(  # noqa: PLR0913
    expr: str,
    *,
    depends_exact: Mapping[str, str],
    depends_ci: Mapping[str, str],
    refs: list[LoggerParamRef],
    ref_to_slot: dict[LoggerParamRef, int],
    placeholder_to_slot: Mapping[str, int],
) -> Callable[[str], ast.expr]:
    def _resolve_name(ident: str) -> ast.expr:
        slot = placeholder_to_slot.get(ident)
        if slot is not None:
            return _slot_node(slot)
        if ident.startswith("_"):
            raise ValueError(f"disallowed identifier {ident!r} in computed expression {expr!r}")
        canonical = depends_exact.get(ident) or depends_ci.get(ident.lower())
        if canonical is not None:
            ref = LoggerParamRef(param_id=canonical, unit=None)
            existing = ref_to_slot.get(ref)
            if existing is None:
                existing = len(refs)
                refs.append(ref)
                ref_to_slot[ref] = existing
            return _slot_node(existing)
        low = ident.lower()
        if low in SAFE_CONSTANTS:
            return ast.Constant(value=SAFE_CONSTANTS[low])
        raise ValueError(f"unsupported identifier {ident!r} in computed expression {expr!r}")

    return _resolve_name


@lru_cache(maxsize=512)
def compile_computed_expr(
    expr: str,
    depends_refs: tuple[str, ...] = (),
) -> CompiledComputedExpr:
    """Compile a RomRaider ``<depends>`` expression into a cached sandboxed callable."""
    text = (expr or "").strip()
    if not text:
        raise ValueError("computed expression cannot be empty")
    if len(text) > MAX_COMPUTED_EXPR_LEN:
        raise ValueError(
            f"computed expression length {len(text)} exceeds limit {MAX_COMPUTED_EXPR_LEN}"
        )

    depends_exact: dict[str, str] = {}
    depends_ci: dict[str, str] = {}
    for raw_dep in depends_refs:
        dep = raw_dep.strip()
        if dep:
            depends_exact.setdefault(dep, dep)
            depends_ci.setdefault(dep.lower(), dep)

    substituted, refs, ref_to_slot, placeholder_to_slot = _extract_bracket_refs(
        text, depends_exact, depends_ci
    )
    preprocessed = preprocess_jep_expr(
        substituted,
        default_expr=None,
        max_len=max(MAX_COMPUTED_EXPR_LEN, len(substituted)),
        kind="computed expression",
    )
    resolve_name = _make_computed_name_resolver(
        expr,
        depends_exact=depends_exact,
        depends_ci=depends_ci,
        refs=refs,
        ref_to_slot=ref_to_slot,
        placeholder_to_slot=placeholder_to_slot,
    )
    rewritten = parse_and_rewrite_jep(
        preprocessed,
        expr,
        resolve_name,
        max_nodes=MAX_COMPUTED_AST_NODES,
        kind="computed expression",
    )
    fn = cast(
        "Callable[[Sequence[float]], float]",
        compile_safe_jep_lambda(rewritten.body, "_v", filename="<logger_computed_expr>"),
    )
    param_ids = tuple(dict.fromkeys(ref.param_id for ref in refs))
    return CompiledComputedExpr(
        expr=text,
        refs=tuple(refs),
        param_ids=param_ids,
        _fn=fn,
    )


__all__ = [
    "MAX_COMPUTED_AST_NODES",
    "MAX_COMPUTED_EXPR_LEN",
    "CompiledComputedExpr",
    "LoggerParamRef",
    "compile_computed_expr",
]
