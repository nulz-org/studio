"""Workbench virtual parameter (fx) engine built on ``nulz_telemetry.formulas``.

Re-exports the shared AST formula compiler and ``DerivedEngine`` from
``nulz-telemetry`` and provides user-defined ``VirtualParam`` and
``VirtualEngine`` bound to ``nulz.channels.ChannelCatalog``.
"""

from __future__ import annotations

import math
from array import array
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from nulz_studio_sdk.records import MAX_VIRTUAL_PARAMS, VirtualParam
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
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

_MISSING_CHANNEL_PREFIX = "\x00missing:"


class _PermissiveChannelResolver:
    """Resolver wrapper that records channels absent from the active catalog."""

    def __init__(self, catalog: ChannelCatalog) -> None:
        self._catalog = catalog
        self.missing: list[str] = []
        self._seen_missing: set[str] = set()

    def resolve_key(self, token: str, *, prefer_exact: bool = False) -> str | None:
        resolved = self._catalog.resolve_key(token, prefer_exact=prefer_exact)
        if resolved is not None:
            return resolved
        display = f"[{token}]" if prefer_exact else token
        if display not in self._seen_missing:
            self._seen_missing.add(display)
            self.missing.append(display)
        return f"{_MISSING_CHANNEL_PREFIX}{display}"


@dataclass(frozen=True)
class _PermissiveCompileRow:
    compiled: CompiledFormula | None
    resolved_deps: tuple[str, ...]
    missing: tuple[str, ...]
    error: str


@dataclass(frozen=True)
class VirtualCandidateCheck:
    """Detailed validation outcome separating structural errors from missing source channels."""

    ok: bool
    dependencies: tuple[str, ...] = ()
    missing_channels: tuple[str, ...] = ()
    error: str = ""
    compiled: CompiledFormula | None = None
    missing_channels_only: bool = False


@dataclass(frozen=True)
class VirtualParamEditCheck:
    """Save and UI validation status for one virtual parameter during editing."""

    status: Literal["valid", "unavailable", "error"]
    check: VirtualCandidateCheck

    @property
    def allows_save(self) -> bool:
        return self.status != "error"


def _virtual_channel_specs(params: Iterable[VirtualParam]) -> list[ChannelSpec]:
    return [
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
        for param in params
    ]


def _compile_permissive(formula: str, catalog: ChannelCatalog) -> _PermissiveCompileRow:
    resolver = _PermissiveChannelResolver(catalog)
    try:
        compiled = compile_formula(formula, resolver)
    except FormulaError as error:
        return _PermissiveCompileRow(None, (), (), error.message)
    resolved_deps = tuple(
        dep for dep in compiled.dependencies if not dep.startswith(_MISSING_CHANNEL_PREFIX)
    )
    return _PermissiveCompileRow(compiled, resolved_deps, tuple(resolver.missing), "")


def _finalize_candidate_check(
    self_key: str | None,
    row: _PermissiveCompileRow,
    dep_graph: Mapping[str, tuple[str, ...]],
) -> VirtualCandidateCheck:
    if row.error or row.compiled is None:
        return VirtualCandidateCheck(ok=False, error=row.error)
    if self_key is not None:
        cycle = detect_cycle(self_key, row.resolved_deps, dep_graph)
        if cycle is not None:
            return VirtualCandidateCheck(
                ok=False,
                dependencies=row.resolved_deps,
                missing_channels=row.missing,
                error="Circular reference: " + " -> ".join(cycle) + ".",
            )
    if row.missing:
        formatted = ", ".join(f'"{item}"' for item in row.missing)
        return VirtualCandidateCheck(
            ok=False,
            dependencies=row.resolved_deps,
            missing_channels=row.missing,
            error=f"Unknown channel {formatted}.",
            missing_channels_only=True,
        )
    return VirtualCandidateCheck(
        ok=True,
        dependencies=row.compiled.dependencies,
        compiled=row.compiled,
    )


def _inspect_param_sequence(
    base_catalog: ChannelCatalog,
    params: Sequence[VirtualParam],
) -> tuple[VirtualCandidateCheck, ...]:
    if not params:
        return ()
    preview_catalog = base_catalog.with_virtuals(_virtual_channel_specs(params))
    compiled_rows: list[_PermissiveCompileRow] = []
    dep_graph: dict[str, tuple[str, ...]] = {}
    for param in params:
        row = _compile_permissive(param.formula, preview_catalog)
        compiled_rows.append(row)
        dep_graph.setdefault(param.key, row.resolved_deps)
    return tuple(
        _finalize_candidate_check(param.key, row, dep_graph)
        for param, row in zip(params, compiled_rows, strict=True)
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

    def inspect_candidate(
        self,
        formula: str,
        *,
        self_key: str | None = None,
        extra_params: Iterable[VirtualParam] = (),
    ) -> VirtualCandidateCheck:
        """Validate a formula draft, separating structural errors from missing base channels."""
        by_key: dict[str, VirtualParam] = {}
        self_template: VirtualParam | None = None
        for param in (*extra_params, *self._params):
            if self_key is not None and param.key == self_key:
                if self_template is None:
                    self_template = param
                continue
            by_key.setdefault(param.key, param)
        if self_key is not None:
            if self_template is not None:
                by_key[self_key] = replace(self_template, formula=formula)
            else:
                alias = self_key.removeprefix("fx:")
                by_key[self_key] = VirtualParam(
                    id="vp-draft",
                    name=alias,
                    alias=alias,
                    formula=formula,
                )
        all_params = list(by_key.values())
        preview_catalog = self._base_catalog.with_virtuals(_virtual_channel_specs(all_params))
        target_row = _compile_permissive(formula, preview_catalog)
        dep_graph: dict[str, tuple[str, ...]] = {}
        if self_key is not None and not target_row.error and target_row.compiled is not None:
            for param in all_params:
                if param.key == self_key:
                    dep_graph[param.key] = target_row.resolved_deps
                    continue
                dep_graph[param.key] = _compile_permissive(
                    param.formula, preview_catalog
                ).resolved_deps
        return _finalize_candidate_check(self_key, target_row, dep_graph)

    def validate_candidate(
        self,
        formula: str,
        *,
        self_key: str | None = None,
        extra_params: Iterable[VirtualParam] = (),
    ) -> FormulaValidation:
        """Validate a formula draft against current and candidate virtuals."""
        check = self.inspect_candidate(formula, self_key=self_key, extra_params=extra_params)
        return FormulaValidation(
            ok=check.ok,
            dependencies=check.dependencies,
            error=check.error,
            compiled=check.compiled,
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
            memo[key] = vec_out
            return vec_out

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


def _schema_error_for_index(index: int, params: Sequence[VirtualParam]) -> str:
    if len(params) > MAX_VIRTUAL_PARAMS:
        return f"Maximum of {MAX_VIRTUAL_PARAMS} virtual parameters exceeded."
    param = params[index]
    try:
        VirtualParam.from_dict(param.to_dict())
    except ValueError as error:
        return str(error)
    target_name = param.name.strip()
    target_key = param.key
    for other_idx, other in enumerate(params):
        if other_idx == index:
            continue
        if other.key == target_key:
            return f'Duplicate virtual key "{target_key}".'
        if other.name.strip() == target_name:
            return f'Duplicate virtual parameter name "{target_name}".'
    return ""


def _sequence_cache_key(params: Sequence[VirtualParam]) -> tuple[tuple[str, str, str], ...]:
    return tuple((param.key, param.name, param.formula) for param in params)


class VirtualEditValidator:
    """Validate interactive virtual-parameter edits against an active base catalog.

    Enforces workspace schema invariants (unique key/name, field bounds, parameter
    count limit) and full formula validation (syntax, AST safety, cycle checks, and
    active-source channel resolution) on new and edited formulas while preserving
    untouched pre-existing virtuals whose only issue is channels absent from the
    active source.
    """

    def __init__(
        self,
        base_catalog: ChannelCatalog,
        initial_params: Iterable[VirtualParam],
    ) -> None:
        self._base_catalog = base_catalog
        initial_tuple = tuple(initial_params)
        initial_checks = _inspect_param_sequence(base_catalog, initial_tuple)
        self._initial_by_id: dict[str, VirtualParam] = {}
        self._initial_missing: dict[str, frozenset[str]] = {}
        for param, check in zip(initial_tuple, initial_checks, strict=True):
            if param.id not in self._initial_by_id:
                self._initial_by_id[param.id] = param
                self._initial_missing[param.id] = frozenset(check.missing_channels)
        self._cached_key: tuple[tuple[str, str, str], ...] | None = _sequence_cache_key(
            initial_tuple
        )
        self._cached_checks: tuple[VirtualCandidateCheck, ...] = initial_checks

    def _inspect_cached(
        self,
        current_params: Sequence[VirtualParam],
    ) -> tuple[VirtualCandidateCheck, ...]:
        key = _sequence_cache_key(current_params)
        if self._cached_key != key:
            self._cached_checks = _inspect_param_sequence(self._base_catalog, current_params)
            self._cached_key = key
        return self._cached_checks

    def _classify(
        self,
        index: int,
        current_params: Sequence[VirtualParam],
        check: VirtualCandidateCheck,
    ) -> VirtualParamEditCheck:
        schema_error = _schema_error_for_index(index, current_params)
        if schema_error:
            return VirtualParamEditCheck(
                status="error",
                check=VirtualCandidateCheck(ok=False, error=schema_error),
            )
        if check.ok:
            return VirtualParamEditCheck(status="valid", check=check)
        param = current_params[index]
        initial = self._initial_by_id.get(param.id)
        if (
            initial is not None
            and check.missing_channels_only
            and param.formula.strip() == initial.formula.strip()
            and set(check.missing_channels) <= self._initial_missing.get(param.id, frozenset())
        ):
            return VirtualParamEditCheck(status="unavailable", check=check)
        return VirtualParamEditCheck(status="error", check=check)

    def check_index(
        self,
        index: int,
        current_params: Sequence[VirtualParam],
    ) -> VirtualParamEditCheck:
        """Validate the parameter at ``index`` within ``current_params``."""
        checks = self._inspect_cached(current_params)
        return self._classify(index, current_params, checks[index])

    def first_blocking_index(
        self,
        current_params: Sequence[VirtualParam],
        *,
        prefer_index: int | None = None,
    ) -> int | None:
        """Return the first index blocking save, or ``None`` when all items can be saved."""
        checks = self._inspect_cached(current_params)
        if (
            prefer_index is not None
            and 0 <= prefer_index < len(current_params)
            and not self._classify(prefer_index, current_params, checks[prefer_index]).allows_save
        ):
            return prefer_index
        for idx, check in enumerate(checks):
            if not self._classify(idx, current_params, check).allows_save:
                return idx
        return None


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
    "VirtualCandidateCheck",
    "VirtualEditValidator",
    "VirtualEngine",
    "VirtualParam",
    "VirtualParamEditCheck",
    "compile_formula",
    "detect_cycle",
    "eval_compiled_vector",
    "evaluate_compiled",
]
