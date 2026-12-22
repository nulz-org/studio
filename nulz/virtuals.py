"""Workbench virtual parameter (fx) engine built on ``nulz_telemetry.formulas``.

Re-exports the shared AST formula compiler and ``DerivedEngine`` from
``nulz-telemetry`` and provides user-defined ``VirtualParam`` and
``VirtualEngine`` bound to ``nulz.channels.ChannelCatalog``.
"""

from __future__ import annotations

import math
import re
from array import array
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from nulz_telemetry.formulas import (
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_FORMULA_LENGTH,
    MAX_POWER_EXPONENT,
    MAX_STATEFUL_HISTORY,
    CompiledFormula,
    DerivedEngine,
    FormulaError,
    FormulaValidation,
    StatefulEvalContext,
    compile_formula,
    detect_cycle,
    eval_compiled_vector,
    evaluate_compiled,
)

from nulz.channels import (
    ChannelCatalog,
    ChannelSpec,
    sanitize_alias,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

MAX_VIRTUAL_PARAMS = 100

_ID_RE = re.compile(r"^[\w-]{1,80}$")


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

        final_specs: list[ChannelSpec] = []
        for spec in initial_specs:
            key = spec.key
            compiled = raw_compiled.get(key)
            if compiled is not None:
                cycle = detect_cycle(key, compiled.dependencies, dep_graph)
                if cycle is not None:
                    self._errors[key] = "Circular reference: " + " -> ".join(cycle) + "."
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
        all_params: list[VirtualParam] = [param for param in self._params if param.key != self_key]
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

            def resolve_dep(dep_key: str) -> object:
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
        _memo: dict[str, array[float]] | None = None,
    ) -> array[float]:
        """Vector-evaluate a virtual parameter over aligned ``array('f')`` columns."""
        return self.evaluate_column_slice(key, columns, 0, max(0, int(length)), _memo=_memo)

    def _resolve_dep_columns(
        self,
        compiled: CompiledFormula,
        columns: Mapping[str, Sequence[float]],
        bounds: tuple[int, int, int],
        memo: dict[str, array[float]],
    ) -> tuple[list[Sequence[float]], dict[str, Sequence[float]]]:
        s0, s1, length = bounds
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
        if any(col is None for col in dep_cols):
            missing_col = array("f", [math.nan] * length)
            resolved = [missing_col if col is None else col for col in dep_cols]
        else:
            resolved = [col for col in dep_cols if col is not None]
        return resolved, cols_by_key

    @staticmethod
    def _eval_compiled_col_eval_1(
        col_eval: Callable[[list[float]], float | None],
        c0: Sequence[float],
        length: int,
    ) -> list[float]:
        row = [0.0]
        out_list = [math.nan] * length
        for i in range(length):
            row[0] = c0[i]
            v = col_eval(row)
            if v is not None:
                out_list[i] = v
        return out_list

    @staticmethod
    def _eval_compiled_col_eval_2(
        col_eval: Callable[[list[float]], float | None],
        c0: Sequence[float],
        c1: Sequence[float],
        length: int,
    ) -> list[float]:
        row = [0.0, 0.0]
        out_list = [math.nan] * length
        for i in range(length):
            row[0] = c0[i]
            row[1] = c1[i]
            v = col_eval(row)
            if v is not None:
                out_list[i] = v
        return out_list

    @staticmethod
    def _eval_compiled_col_eval_4(
        col_eval: Callable[[list[float]], float | None],
        cols: list[Sequence[float]],
        length: int,
    ) -> list[float]:
        c0, c1, c2, c3 = cols
        row = [0.0, 0.0, 0.0, 0.0]
        out_list = [math.nan] * length
        for i in range(length):
            row[0] = c0[i]
            row[1] = c1[i]
            row[2] = c2[i]
            row[3] = c3[i]
            v = col_eval(row)
            if v is not None:
                out_list[i] = v
        return out_list

    @staticmethod
    def _eval_compiled_col_eval_n(
        col_eval: Callable[[list[float]], float | None],
        cols: list[Sequence[float]],
        length: int,
    ) -> list[float]:
        n_deps = len(cols)
        row = [0.0] * n_deps
        out_list = [math.nan] * length
        for i in range(length):
            for d_idx in range(n_deps):
                row[d_idx] = cols[d_idx][i]
            v = col_eval(row)
            if v is not None:
                out_list[i] = v
        return out_list

    @classmethod
    def _eval_compiled_col_eval(
        cls,
        col_eval: Callable[[list[float]], float | None],
        resolved_cols: list[Sequence[float]],
        length: int,
    ) -> array[float]:
        n_deps = len(resolved_cols)
        if n_deps == 0:
            val = col_eval([])
            fill = math.nan if val is None else val
            return array("f", [fill] * length)
        if n_deps == 1:
            out_list = cls._eval_compiled_col_eval_1(col_eval, resolved_cols[0], length)
        elif n_deps == 2:
            out_list = cls._eval_compiled_col_eval_2(
                col_eval, resolved_cols[0], resolved_cols[1], length
            )
        elif n_deps == 4:
            out_list = cls._eval_compiled_col_eval_4(col_eval, resolved_cols, length)
        else:
            out_list = cls._eval_compiled_col_eval_n(col_eval, resolved_cols, length)
        out = array("f")
        out.fromlist(out_list)
        return out

    def evaluate_column_slice(
        self,
        key: str,
        columns: Mapping[str, Sequence[float]],
        start: int,
        stop: int,
        *,
        _memo: dict[str, array[float]] | None = None,
    ) -> array[float]:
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
        resolved_cols, cols_by_key = self._resolve_dep_columns(
            compiled, columns, (s0, s1, length), memo
        )

        vec_out = eval_compiled_vector(compiled, cols_by_key, length)
        if vec_out is not None:
            typed_vec = cast("array[float]", vec_out)
            memo[key] = typed_vec
            return typed_vec

        col_eval = compiled.col_eval
        if col_eval is not None:
            out = self._eval_compiled_col_eval(col_eval, resolved_cols, length)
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
            out = array("f")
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


__all__ = [
    "MAX_AST_DEPTH",
    "MAX_AST_NODES",
    "MAX_FORMULA_LENGTH",
    "MAX_POWER_EXPONENT",
    "MAX_STATEFUL_HISTORY",
    "MAX_VIRTUAL_PARAMS",
    "CompiledFormula",
    "DerivedEngine",
    "FormulaError",
    "FormulaValidation",
    "StatefulEvalContext",
    "VirtualEngine",
    "VirtualParam",
    "compile_formula",
    "detect_cycle",
    "eval_compiled_vector",
    "evaluate_compiled",
]
