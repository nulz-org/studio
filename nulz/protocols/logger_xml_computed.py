"""Dependency planning, unit resolution, and evaluation for RomRaider ``<depends>`` params."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, cast

from nulz import units as unit_conv
from nulz.protocols.logger_xml_expr import (
    CompiledComputedExpr,
    LoggerParamRef,
    compile_computed_expr,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.protocols.logger_xml_models import (
        LoggerConversionDef,
        LoggerEcuParamDef,
        LoggerParamDef,
        LoggerResolvedItem,
        LoggerSwitchDef,
    )

RELATIVE_PRESSURE_UNITS: dict[str, str] = {
    "kpa": "kPa(g)",
    "bar": "bar(g)",
    "psi": "psi(g)",
}

_GAUGE_PRESSURE_UNIT_KEYS = frozenset({"kpag", "barg", "psig"})
_SWITCH_UNIT_KEYS = frozenset({"bool", "bit", "flag", "raw"})

_EvalCacheKey = tuple[str, bool, str | None]


def normalize_relative_pressure_unit(
    units_txt: str,
    *,
    relative_pressure: bool = False,
    source_unit: str = "",
) -> str:
    """Map bare ``kPa``/``bar``/``psi`` to gauge units when the source is relative pressure."""
    if not units_txt:
        return units_txt
    is_gauge_source = relative_pressure or (
        bool(source_unit) and unit_conv.normalize_unit_key(source_unit) in _GAUGE_PRESSURE_UNIT_KEYS
    )
    if not is_gauge_source:
        return units_txt
    return RELATIVE_PRESSURE_UNITS.get(units_txt.strip().lower(), units_txt)


def _fallback_unit_conversion(
    src_u: str,
    target_u: str,
    *,
    relative_pressure: bool,
) -> unit_conv.UnitConversion | None:
    if not src_u or not target_u:
        return None
    eff_target = normalize_relative_pressure_unit(
        target_u,
        relative_pressure=relative_pressure,
        source_unit=src_u,
    )
    return unit_conv.conversion_between(src_u, eff_target)


def _lookup_resolved_item(
    param_id: str,
    by_id: Mapping[str, LoggerResolvedItem],
    by_id_ci: Mapping[str, LoggerResolvedItem],
) -> LoggerResolvedItem | None:
    return by_id.get(param_id) or by_id_ci.get(param_id.lower())


def _match_conversion_by_key(
    conversions: tuple[LoggerConversionDef, ...],
    want_raw: str,
    want_key: str,
) -> LoggerConversionDef | None:
    for conv in conversions:
        if conv.units.strip().lower() == want_raw:
            return conv
    if want_key:
        for conv in conversions:
            if unit_conv.normalize_unit_key(conv.units) == want_key:
                return conv
    return None


def find_matching_conversion(
    conversions: tuple[LoggerConversionDef, ...],
    unit: str,
    *,
    relative_pressure: bool = False,
) -> LoggerConversionDef | None:
    """Find a ``<conversion>`` matching ``unit`` (exact first, then normalized unit key)."""
    if not conversions or not unit:
        return None
    want_raw = unit.strip().lower()
    want_key = unit_conv.normalize_unit_key(unit)
    found = _match_conversion_by_key(conversions, want_raw, want_key)
    if found is not None or not relative_pressure:
        return found
    gauge_unit = RELATIVE_PRESSURE_UNITS.get(want_raw)
    if gauge_unit is None:
        return None
    return _match_conversion_by_key(
        conversions,
        gauge_unit.lower(),
        unit_conv.normalize_unit_key(gauge_unit),
    )


def _is_relative_pressure_defn(
    defn: LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
) -> bool:
    return defn.id.strip().upper() == "P25" or "relative pressure" in defn.name.strip().lower()


def _is_computed_defn(
    defn: LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
) -> bool:
    return getattr(defn, "address", None) is None and bool(getattr(defn, "depends_refs", ()))


def _default_base_conversion(
    conversions: tuple[LoggerConversionDef, ...],
) -> LoggerConversionDef | None:
    return conversions[0] if conversions else None


def _computed_conversion_supported(
    defn: LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
    conv: LoggerConversionDef,
    *,
    by_id: Mapping[str, LoggerResolvedItem],
    by_id_ci: Mapping[str, LoggerResolvedItem],
    visiting: set[str] | None = None,
) -> bool:
    seen = set() if visiting is None else set(visiting)
    if defn.id in seen:
        return False
    seen.add(defn.id)
    depends_refs = cast("tuple[str, ...]", getattr(defn, "depends_refs", ()))
    try:
        compiled = compile_computed_expr(conv.expr, depends_refs)
    except ValueError:
        return False
    req_ids = tuple(dict.fromkeys((*depends_refs, *compiled.param_ids)))
    for dep_id in req_ids:
        if _lookup_resolved_item(dep_id, by_id, by_id_ci) is None:
            return False
    for ref in compiled.refs:
        item = _lookup_resolved_item(ref.param_id, by_id, by_id_ci)
        if item is None or not can_resolve_ref_unit(
            item[1],
            ref.unit,
            by_id=by_id,
            by_id_ci=by_id_ci,
            visiting=seen,
        ):
            return False
    return True


def _conversion_ready_for_defn(
    defn: LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
    conv: LoggerConversionDef,
    *,
    by_id: Mapping[str, LoggerResolvedItem],
    by_id_ci: Mapping[str, LoggerResolvedItem],
    visiting: set[str] | None,
) -> bool:
    if not _is_computed_defn(defn):
        return True
    return _computed_conversion_supported(
        defn, conv, by_id=by_id, by_id_ci=by_id_ci, visiting=visiting
    )


def can_resolve_ref_unit(
    defn: LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
    unit: str | None,
    *,
    by_id: Mapping[str, LoggerResolvedItem],
    by_id_ci: Mapping[str, LoggerResolvedItem],
    visiting: set[str] | None = None,
) -> bool:
    """Return True if ``defn`` can produce values in ``unit`` (or default unit when None)."""
    conversions = getattr(defn, "conversions", None)
    if unit is None:
        base_conv = _default_base_conversion(conversions or ())
        return (not _is_computed_defn(defn)) or (
            base_conv is not None
            and _computed_conversion_supported(
                defn, base_conv, by_id=by_id, by_id_ci=by_id_ci, visiting=visiting
            )
        )
    if conversions is None:
        return unit.strip().lower() in _SWITCH_UNIT_KEYS
    direct = find_matching_conversion(
        conversions, unit, relative_pressure=_is_relative_pressure_defn(defn)
    )
    if direct is not None:
        return _conversion_ready_for_defn(
            defn, direct, by_id=by_id, by_id_ci=by_id_ci, visiting=visiting
        )
    base_conv = _default_base_conversion(conversions)
    if (
        base_conv is None
        or _fallback_unit_conversion(
            base_conv.units, unit, relative_pressure=_is_relative_pressure_defn(defn)
        )
        is None
    ):
        return False
    return _conversion_ready_for_defn(
        defn, base_conv, by_id=by_id, by_id_ci=by_id_ci, visiting=visiting
    )


def _select_computed_conversion(
    defn: LoggerParamDef,
    *,
    unit_system: str,
    requested_unit: str | None,
    use_unit_system: bool,
) -> tuple[LoggerConversionDef, LoggerConversionDef | None]:
    if use_unit_system:
        conv = defn.select_conversion(unit_system=unit_system)
        return conv, conv
    if requested_unit is not None:
        rel_p = _is_relative_pressure_defn(defn)
        direct = find_matching_conversion(defn.conversions, requested_unit, relative_pressure=rel_p)
        conv = (
            direct
            or _default_base_conversion(defn.conversions)
            or defn.select_conversion(unit_system=unit_system)
        )
        return conv, direct
    conv = _default_base_conversion(defn.conversions) or defn.select_conversion(
        unit_system=unit_system
    )
    return conv, None


class _DependencyExpander:
    """Transitively expand computed ``<depends>`` parameters into required wire keys."""

    def __init__(
        self,
        resolved_list: Sequence[LoggerResolvedItem],
        *,
        unit_system: str,
    ) -> None:
        self._by_key = {pp.key: (pp, defn) for pp, defn in resolved_list}
        self._by_id = {defn.id: (pp, defn) for pp, defn in resolved_list}
        self._by_id_ci = {defn.id.lower(): (pp, defn) for pp, defn in resolved_list}
        self._unit_system = unit_system
        self.wire_keys: list[str] = []
        self._wire_seen: set[str] = set()
        self.computed_keys: list[str] = []
        self._computed_seen: set[str] = set()
        self._expanded: set[_EvalCacheKey] = set()

    def _add_wire(self, key: str) -> None:
        if key not in self._wire_seen:
            self._wire_seen.add(key)
            self.wire_keys.append(key)

    def _expand_computed(
        self,
        defn: LoggerParamDef,
        requested_unit: str | None,
        *,
        use_unit_system: bool,
    ) -> None:
        visit_key: _EvalCacheKey = (
            defn.id,
            use_unit_system,
            self._unit_system if use_unit_system else requested_unit,
        )
        if visit_key in self._expanded:
            return
        self._expanded.add(visit_key)
        conv, _direct = _select_computed_conversion(
            defn,
            unit_system=self._unit_system,
            requested_unit=requested_unit,
            use_unit_system=use_unit_system,
        )
        try:
            compiled = compile_computed_expr(conv.expr, defn.depends_refs)
        except ValueError:
            return
        req_refs = list(compiled.refs)
        seen_ids = {r.param_id for r in req_refs}
        req_refs.extend(
            LoggerParamRef(dep_id, None) for dep_id in defn.depends_refs if dep_id not in seen_ids
        )
        for ref in req_refs:
            item = _lookup_resolved_item(ref.param_id, self._by_id, self._by_id_ci)
            if item is None:
                continue
            dep_pp, dep_defn = item
            if dep_pp.address is not None:
                self._add_wire(dep_pp.key)
            elif _is_computed_defn(dep_defn):
                self._expand_computed(
                    cast("LoggerParamDef", dep_defn), ref.unit, use_unit_system=False
                )

    def expand_selected(self, selected_keys: Sequence[str]) -> tuple[list[str], list[str]]:
        for key in selected_keys:
            item = self._by_key.get(key)
            if item is None:
                continue
            pp, defn = item
            if pp.address is not None:
                self._add_wire(pp.key)
            elif _is_computed_defn(defn):
                if pp.key not in self._computed_seen:
                    self._computed_seen.add(pp.key)
                    self.computed_keys.append(pp.key)
                self._expand_computed(cast("LoggerParamDef", defn), None, use_unit_system=True)
        return self.wire_keys, self.computed_keys


def collect_computed_dependencies(
    selected_keys: Sequence[str],
    resolved_list: Sequence[LoggerResolvedItem],
    *,
    unit_system: str = "metric",
) -> tuple[list[str], list[str]]:
    """Expand ``selected_keys`` into ``(wire_keys, computed_keys)`` with auto-subscribed deps."""
    return _DependencyExpander(resolved_list, unit_system=unit_system).expand_selected(
        selected_keys
    )


def _decode_switch_dep(
    item: LoggerResolvedItem,
    chunk: bytes,
    requested_unit: str | None,
    decode_raw: Callable[..., float],
) -> float | None:
    if requested_unit is not None and requested_unit.strip().lower() not in _SWITCH_UNIT_KEYS:
        return None
    pp = item[0]
    try:
        val = float(decode_raw(chunk, storage_type=pp.storage_type, endian=pp.endian, bit=pp.bit))
    except (ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _decode_address_dep(
    item: LoggerResolvedItem,
    raw_chunks_by_id: Mapping[str, bytes],
    requested_unit: str | None,
    decode_raw: Callable[..., float],
) -> float | None:
    pp, defn = item
    chunk = raw_chunks_by_id.get(defn.id)
    if chunk is None:
        return None
    conversions = getattr(defn, "conversions", None)
    if conversions is None:
        return _decode_switch_dep(item, chunk, requested_unit, decode_raw)

    direct = (
        find_matching_conversion(
            conversions, requested_unit, relative_pressure=_is_relative_pressure_defn(defn)
        )
        if requested_unit is not None
        else _default_base_conversion(conversions)
    )
    conv = direct if direct is not None else _default_base_conversion(conversions)
    try:
        eff_st = (
            conv.resolved_storage_type(len(chunk))
            if (conv is not None and conv.storage_type is not None and conv.storage_type)
            else pp.storage_type
        )
        eff_endian = conv.endian if conv is not None else pp.endian
        raw_num = decode_raw(chunk, storage_type=eff_st, endian=eff_endian, bit=pp.bit)
        val = float(conv.evaluate(raw_num)) if conv is not None else float(raw_num)
    except (ZeroDivisionError, ValueError, OverflowError):
        return None
    if not math.isfinite(val):
        return None
    if requested_unit is not None and direct is None:
        src_u = conv.units if conv is not None else ""
        uconv = _fallback_unit_conversion(
            src_u, requested_unit, relative_pressure=_is_relative_pressure_defn(defn)
        )
        if uconv is None:
            return None
        val = float(uconv.apply(val))
    return val if math.isfinite(val) else None


class _ComputedEvalSession:
    """Per-poll evaluator with shared memoization across computed ``<depends>`` params."""

    def __init__(
        self,
        resolved_list: Sequence[LoggerResolvedItem],
        raw_chunks_by_id: Mapping[str, bytes],
        decode_raw: Callable[..., float],
        *,
        unit_system: str,
    ) -> None:
        self._by_id = {defn.id: (pp, defn) for pp, defn in resolved_list}
        self._by_id_ci = {defn.id.lower(): (pp, defn) for pp, defn in resolved_list}
        self._raw_chunks_by_id = raw_chunks_by_id
        self._decode_raw = decode_raw
        self._unit_system = unit_system
        self._memo: dict[_EvalCacheKey, float | None] = {}
        self._visiting: set[str] = set()

    def _resolve_ref(self, ref: LoggerParamRef) -> float | None:
        item = _lookup_resolved_item(ref.param_id, self._by_id, self._by_id_ci)
        if item is None:
            return None
        dep_pp, dep_defn = item
        if dep_pp.address is not None:
            dep_key: _EvalCacheKey = (dep_defn.id, False, ref.unit)
            if dep_key not in self._memo:
                self._memo[dep_key] = _decode_address_dep(
                    item, self._raw_chunks_by_id, ref.unit, self._decode_raw
                )
            return self._memo[dep_key]
        if _is_computed_defn(dep_defn):
            return self.evaluate(
                cast("LoggerParamDef", dep_defn),
                requested_unit=ref.unit,
                use_unit_system=False,
            )
        return None

    def _eval_compiled(
        self,
        compiled: CompiledComputedExpr,
        conv_units: str,
        *,
        requested_unit: str | None,
        convert_output: bool,
        relative_pressure: bool,
    ) -> float | None:
        ref_vals: list[float] = []
        for ref in compiled.refs:
            dep_val = self._resolve_ref(ref)
            if dep_val is None or not math.isfinite(dep_val):
                return None
            ref_vals.append(dep_val)
        val = compiled.evaluate(ref_vals)
        if convert_output and requested_unit is not None:
            uconv = _fallback_unit_conversion(
                conv_units, requested_unit, relative_pressure=relative_pressure
            )
            if uconv is None:
                return None
            val = float(uconv.apply(val))
        return val if math.isfinite(val) else None

    def evaluate(
        self,
        defn: LoggerParamDef,
        *,
        requested_unit: str | None = None,
        use_unit_system: bool = True,
    ) -> float | None:
        cache_key: _EvalCacheKey = (
            defn.id,
            use_unit_system,
            self._unit_system if use_unit_system else requested_unit,
        )
        if cache_key in self._memo:
            return self._memo[cache_key]
        if defn.id in self._visiting:
            return None
        conv, direct_conv = _select_computed_conversion(
            defn,
            unit_system=self._unit_system,
            requested_unit=requested_unit,
            use_unit_system=use_unit_system,
        )
        try:
            compiled = compile_computed_expr(conv.expr, defn.depends_refs)
        except ValueError:
            self._memo[cache_key] = None
            return None

        self._visiting.add(defn.id)
        try:
            result = self._eval_compiled(
                compiled,
                conv.units,
                requested_unit=requested_unit,
                convert_output=(not use_unit_system and direct_conv is None),
                relative_pressure=_is_relative_pressure_defn(defn),
            )
        except (ZeroDivisionError, ValueError, OverflowError):
            result = None
        finally:
            self._visiting.discard(defn.id)
        self._memo[cache_key] = result
        return result


def evaluate_computed_batch(
    computed_keys: Sequence[str],
    resolved_list: Sequence[LoggerResolvedItem],
    raw_chunks_by_id: Mapping[str, bytes],
    decode_raw: Callable[..., float],
    *,
    unit_system: str = "metric",
) -> tuple[dict[str, float], dict[str, float]]:
    """Evaluate selected computed ``<depends>`` parameters into ``(values, logparam_values)``."""
    by_key = {pp.key: (pp, defn) for pp, defn in resolved_list}
    evaluator = _ComputedEvalSession(
        resolved_list,
        raw_chunks_by_id,
        decode_raw,
        unit_system=unit_system,
    )
    values: dict[str, float] = {}
    logparam_values: dict[str, float] = {}
    for key in computed_keys:
        item = by_key.get(key)
        if item is None:
            continue
        pp, defn = item
        if not _is_computed_defn(defn):
            continue
        val = evaluator.evaluate(cast("LoggerParamDef", defn), use_unit_system=True)
        if val is None or not math.isfinite(val):
            continue
        values[pp.key] = val
        if pp.logparam is not None and pp.logparam:
            logparam_values[pp.logparam] = val
    return values, logparam_values


__all__ = [
    "RELATIVE_PRESSURE_UNITS",
    "CompiledComputedExpr",
    "LoggerParamRef",
    "can_resolve_ref_unit",
    "collect_computed_dependencies",
    "compile_computed_expr",
    "evaluate_computed_batch",
    "find_matching_conversion",
    "normalize_relative_pressure_unit",
]
