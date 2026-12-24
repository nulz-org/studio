"""Axis projection, bilinear interpolation, scale expression compiler, and map state."""

from __future__ import annotations

import ast
import math
import operator
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Protocol

from nulz import units as dashboard_units
from nulz.channels import UNIVERSAL_SEMANTIC_PRIORITY

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.rom.models import AxisDef
    from nulz.rom.scaling import ScalingDef

TRAIL_LENGTH_CHOICES: tuple[int, ...] = (12, 24, 48)
DEFAULT_TRAIL_LENGTH = 24
DEFAULT_MOVE_THRESHOLD = 0.08
ResetScope = Literal["trail", "hits", "all"]
HitMode = Literal["cadence", "on_entry"]


class _ChannelSpecLike(Protocol):
    @property
    def key(self) -> str: ...


class _CatalogLike(Protocol):
    def find_by_semantic(self, tag: str) -> _ChannelSpecLike | None: ...

    def resolve_logparam(self, logparam: str) -> str | None: ...

    def base_unit_for(self, key: str) -> str: ...


class _AxisBindingRegistryLike(Protocol):
    def resolve(
        self,
        axis: Any,  # noqa: ANN401
        scaling: Any = None,  # noqa: ANN401
    ) -> tuple[str | None, float]: ...


def _project_monotonic(fval: float, nums: Sequence[float], *, ascending: bool) -> tuple[float, int]:
    n = len(nums)
    if (ascending and fval < nums[0]) or (not ascending and fval > nums[0]):
        return 0.0, 0
    for idx in range(n - 1):
        a = nums[idx]
        b = nums[idx + 1]
        in_seg = (a <= fval <= b) if ascending else (a >= fval >= b)
        if in_seg:
            span = b - a
            frac = 0.0 if abs(span) < 1e-12 else (fval - a) / span
            coord = idx + max(0.0, min(1.0, frac))
            return coord, round(coord)
    return float(n - 1), n - 1


def project_axis(value: float, breakpoints: Sequence[float]) -> tuple[float, int]:
    """Project ``value`` onto monotonic ascending or descending ``breakpoints``.

    Returns ``(fractional_index, nearest_cell_index)`` clamped cleanly to
    ``[0, len(breakpoints) - 1]``.
    """
    n = len(breakpoints)
    fval = float(value)
    if n <= 1 or math.isnan(fval):
        return 0.0, 0

    nums = [float(b) for b in breakpoints]
    if all(math.isfinite(v) for v in nums):
        is_asc = all(nums[i] <= nums[i + 1] for i in range(n - 1)) and nums[0] < nums[-1]
        is_desc = all(nums[i] >= nums[i + 1] for i in range(n - 1)) and nums[0] > nums[-1]
        if is_asc or is_desc:
            return _project_monotonic(fval, nums, ascending=is_asc)

    finite_indices = [i for i in range(n) if math.isfinite(nums[i])]
    if not finite_indices:
        return 0.0, 0
    if math.isinf(fval):
        best_idx = (
            max(finite_indices, key=lambda i: nums[i])
            if fval > 0
            else min(finite_indices, key=lambda i: nums[i])
        )
        return float(best_idx), best_idx
    best_idx = min(finite_indices, key=lambda i: abs(nums[i] - fval))
    return float(best_idx), best_idx


def interpolate_map_output(matrix: Sequence[Sequence[float]], fy: float, fx: float) -> float | None:
    """Bilinearly (3D) or linearly (2D) interpolate ``matrix`` at ``(fy, fx)``."""
    rows = len(matrix)
    if rows == 0:
        return None
    cols = len(matrix[0])
    if cols == 0:
        return None
    if not (math.isfinite(float(fx)) and math.isfinite(float(fy))):
        return None

    cx = max(0.0, min(float(cols - 1), float(fx)))
    cy = max(0.0, min(float(rows - 1), float(fy)))
    c0 = math.floor(cx)
    c1 = min(cols - 1, c0 + 1)
    r0 = math.floor(cy)
    r1 = min(rows - 1, r0 + 1)
    tx = cx - c0
    ty = cy - r0

    v00 = float(matrix[r0][c0])
    v01 = float(matrix[r0][c1])
    v10 = float(matrix[r1][c0])
    v11 = float(matrix[r1][c1])
    if not all(math.isfinite(v) for v in (v00, v01, v10, v11)):
        return None
    top = v00 + tx * (v01 - v00)
    bot = v10 + tx * (v11 - v10)
    result = top + ty * (bot - top)
    return result if math.isfinite(result) else None


@dataclass(frozen=True)
class TrailPoint:
    fx: float
    fy: float
    timestamp: float
    x_val: float
    y_val: float


@dataclass
class MapAxisBinding:
    x_channel: str | None = None
    y_channel: str | None = None
    overlay_channel: str | None = None
    x_scale: float = 1.0
    y_scale: float = 1.0
    x_scale_expr: str | None = None
    y_scale_expr: str | None = None


def convert_axis_live_value(
    value: float,
    base_scaling: ScalingDef | None,
    active_scaling: ScalingDef | None,
) -> tuple[float, str]:
    """Convert a live telemetry axis value from base scaling into active display scaling."""
    base_u = str(base_scaling.units or "") if base_scaling is not None else ""
    if active_scaling is None or base_scaling is None or active_scaling == base_scaling:
        active_u = str(active_scaling.units or "") if active_scaling is not None else base_u
        return value, active_u
    if base_scaling.is_writable:
        try:
            raw = base_scaling.eng_to_raw(float(value))
            conv = float(active_scaling.raw_to_eng(raw))
            if math.isfinite(conv):
                return conv, str(active_scaling.units or "")
        except (ValueError, ZeroDivisionError, OverflowError):
            pass
    return value, base_u


_SCALE_BINOPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_SCALE_UNARYOPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _scale_expr_uses_x(expr: str) -> bool:
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False
    return any(isinstance(n, ast.Name) and n.id == "x" for n in ast.walk(tree))


def _make_const_fn(cval: float) -> Callable[[float], float]:
    def _const(_x: float) -> float:
        return cval

    return _const


def _make_unary_fn(
    op: Callable[[float], float], sub: Callable[[float], float]
) -> Callable[[float], float]:
    def _unary(x: float) -> float:
        return op(sub(x))

    return _unary


def _make_div_fn(
    left: Callable[[float], float], right: Callable[[float], float]
) -> Callable[[float], float]:
    def _div(x: float) -> float:
        rv = right(x)
        if rv == 0.0:
            raise ValueError("division by zero")
        val = left(x) / rv
        if not math.isfinite(val):
            raise ValueError("non-finite result")
        return val

    return _div


def _make_bin_fn(
    op: Callable[[float, float], float],
    left: Callable[[float], float],
    right: Callable[[float], float],
) -> Callable[[float], float]:
    def _bin(x: float) -> float:
        val = op(left(x), right(x))
        if not math.isfinite(val):
            raise ValueError("non-finite result")
        return val

    return _bin


def _build_scale_binop(node: ast.BinOp, expr: str) -> Callable[[float], float]:
    op = _SCALE_BINOPS.get(type(node.op))
    if op is None:
        raise ValueError(f"unsupported binary op in {expr!r}")
    left = _build_scale_node(node.left, expr)
    right = _build_scale_node(node.right, expr)
    if isinstance(node.op, ast.Div):
        return _make_div_fn(left, right)
    return _make_bin_fn(op, left, right)


def _build_scale_node(node: ast.AST, expr: str) -> Callable[[float], float]:
    if isinstance(node, ast.Expression):
        return _build_scale_node(node.body, expr)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError(f"unsupported constant {node.value!r}")
        cval = float(node.value)
        if not math.isfinite(cval):
            raise ValueError("non-finite constant")
        return _make_const_fn(cval)
    if isinstance(node, ast.Name):
        if node.id == "x":
            return lambda x: x
        raise ValueError(f"unknown identifier {node.id!r}")
    if isinstance(node, ast.UnaryOp):
        op = _SCALE_UNARYOPS.get(type(node.op))
        if op is None:
            raise ValueError(f"unsupported unary op in {expr!r}")
        return _make_unary_fn(op, _build_scale_node(node.operand, expr))
    if isinstance(node, ast.BinOp):
        return _build_scale_binop(node, expr)
    raise ValueError(f"unsupported syntax {type(node).__name__}")


@lru_cache(maxsize=256)
def _compile_scale_expr(expr: str) -> Callable[[float], float]:
    """Compile a safe arithmetic scale expression over ``x`` once for hot-path evaluation."""
    text = expr.strip()
    if not text or len(text) > 256:
        raise ValueError(f"invalid scale expression {expr!r}")
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError(f"invalid scale expression {expr!r}: {exc}") from exc
    return _build_scale_node(tree, expr)


def _node_degree_in_x(node: ast.AST) -> int | None:
    result: int | None = None
    if isinstance(node, ast.Expression):
        result = _node_degree_in_x(node.body)
    elif isinstance(node, ast.Constant):
        result = 0
    elif isinstance(node, ast.Name):
        result = 1 if node.id == "x" else None
    elif isinstance(node, ast.UnaryOp):
        result = _node_degree_in_x(node.operand)
    elif isinstance(node, ast.BinOp):
        ld = _node_degree_in_x(node.left)
        rd = _node_degree_in_x(node.right)
        if ld is not None and rd is not None:
            if isinstance(node.op, (ast.Add, ast.Sub)):
                result = max(ld, rd)
            elif isinstance(node.op, ast.Mult):
                result = ld + rd if (ld + rd) <= 1 else None
            elif isinstance(node.op, ast.Div):
                result = ld if rd == 0 else None
    return result


def _scale_expr_is_linear_in_x(expr: str) -> bool:
    """Return True when ``x`` never appears inside a divisor or product with itself."""
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False
    return _node_degree_in_x(tree) == 1


def _normalize_scale_expr(expr: str | None) -> tuple[float, str | None]:
    """Normalize a raw ``scale_expr`` into ``(linear_scale, affine_or_nonlinear_expr)``."""
    if expr is None or not str(expr).strip():
        return 1.0, None
    text = str(expr).strip()
    try:
        fn = _compile_scale_expr(text)
    except ValueError:
        return 1.0, None
    result: tuple[float, str | None] = (1.0, text)
    if not _scale_expr_uses_x(text):
        try:
            val = fn(1.0)
            result = ((val if math.isfinite(val) and val != 0.0 else 1.0), None)
        except ValueError:
            result = (1.0, None)
    elif _scale_expr_is_linear_in_x(text):
        try:
            z0 = fn(0.0)
            z1 = fn(1.0)
            if abs(z0) <= 1e-12 and math.isfinite(z1) and z1 != 0.0:
                result = (1.0, None) if abs(z1 - 1.0) <= 1e-12 else (z1, None)
        except ValueError:
            result = (1.0, text)
    return result


def _axis_scale_expr(axis: AxisDef | None) -> str | None:
    _scale, expr = _normalize_scale_expr(getattr(axis, "scale_expr", None))
    return expr


def _axis_scale_factor(axis: AxisDef | None) -> float:
    scale, _expr = _normalize_scale_expr(getattr(axis, "scale_expr", None))
    return scale


def _apply_axis_scale(raw_value: float, scale: float, scale_expr: str | None) -> float:
    if scale_expr is not None and scale_expr:
        try:
            fn = _compile_scale_expr(scale_expr)
            return fn(float(raw_value))
        except ValueError:
            return float("nan")
    return raw_value * scale


def _resolve_registry_axis_binding(
    axis: AxisDef,
    scaling: ScalingDef | None,
    axis_bindings: _AxisBindingRegistryLike | None,
) -> tuple[str | None, float, str | None]:
    registry = axis_bindings
    if registry is None:
        from nulz.plugins import default_plugin_host  # noqa: PLC0415

        registry = default_plugin_host().axis_bindings
    resolve_rule = getattr(registry, "resolve_rule", None)
    if callable(resolve_rule):
        rule = resolve_rule(axis, scaling)
        if rule is None:
            return None, 1.0, None
        r_scale, r_expr = _normalize_scale_expr(getattr(rule, "scale_expr", None))
        ch_key = getattr(rule, "channel_key", None)
        return (str(ch_key) if ch_key is not None else None), r_scale, r_expr
    ch, r_scale = registry.resolve(axis, scaling)
    return ch, float(r_scale), None


def _axis_unit_for_binding(axis: AxisDef, scaling: ScalingDef | None) -> str:
    if scaling is not None and scaling.units:
        return str(scaling.units).strip()
    if axis.scaling.units:
        return str(axis.scaling.units).strip()
    return ""


def _semantic_specs_for_tag(catalog: _CatalogLike, tag: str) -> tuple[object, ...]:
    by_sem = getattr(catalog, "by_semantic", None)
    if callable(by_sem):
        items = by_sem(tag)
        if isinstance(items, (tuple, list)):
            return tuple(items)
    found = catalog.find_by_semantic(tag)
    return (found,) if found is not None else ()


def _fallback_semantic_channel(
    axis: AxisDef,
    scaling: ScalingDef | None,
    catalog: _CatalogLike,
    *,
    scale: float,
    scale_expr: str | None,
) -> str | None:
    axis_unit = _axis_unit_for_binding(axis, scaling)
    check_units = bool(axis_unit) and scale == 1.0 and (scale_expr is None or not scale_expr)
    for tag in axis.semantics:
        for spec in _semantic_specs_for_tag(catalog, tag):
            if int(getattr(spec, "semantic_priority", 100)) < UNIVERSAL_SEMANTIC_PRIORITY:
                continue
            spec_key = getattr(spec, "key", None)
            if not spec_key:
                continue
            key_str = str(spec_key)
            if check_units:
                chan_unit = (
                    catalog.base_unit_for(key_str)
                    if hasattr(catalog, "base_unit_for")
                    else str(getattr(spec, "base_unit", "") or getattr(spec, "unit", ""))
                )
                if (
                    chan_unit
                    and dashboard_units.unit_projection_affine(chan_unit, axis_unit) is None
                ):
                    continue
            return key_str
    return None


def _primary_semantic_channel(axis: AxisDef, catalog: _CatalogLike) -> str | None:
    for tag in axis.semantics:
        spec = catalog.find_by_semantic(tag)
        if (
            spec is not None
            and int(getattr(spec, "semantic_priority", 100)) < UNIVERSAL_SEMANTIC_PRIORITY
        ):
            return str(spec.key)
    return None


def _infer_axis_binding_with_expr(
    axis: AxisDef | None,
    scaling: ScalingDef | None = None,
    *,
    axis_bindings: _AxisBindingRegistryLike | None = None,
    catalog: _CatalogLike | None = None,
) -> tuple[str | None, float, str | None]:
    """Resolve an axis's telemetry channel, linear scale, and optional non-linear/affine expr."""
    if axis is None:
        return None, 1.0, None
    scale, scale_expr = _normalize_scale_expr(axis.scale_expr)
    sem_catalog = (
        catalog
        if (axis.semantics and catalog is not None and hasattr(catalog, "find_by_semantic"))
        else None
    )
    direct_ch: str | None = None
    if axis.channel_key is not None and axis.channel_key:
        direct_ch = axis.channel_key
    elif sem_catalog is not None:
        direct_ch = _primary_semantic_channel(axis, sem_catalog)
    if direct_ch is None and axis.logparam is not None and axis.logparam.strip():
        direct_ch = axis.logparam.strip()
    if direct_ch is not None:
        return direct_ch, scale, scale_expr
    reg_ch, reg_scale, reg_expr = _resolve_registry_axis_binding(axis, scaling, axis_bindings)
    if reg_ch is not None:
        return reg_ch, reg_scale, reg_expr
    if sem_catalog is not None:
        fallback_ch = _fallback_semantic_channel(
            axis,
            scaling,
            sem_catalog,
            scale=scale,
            scale_expr=scale_expr,
        )
        if fallback_ch is not None:
            return fallback_ch, scale, scale_expr
    return None, 1.0, None


def _infer_axis_binding(
    axis: AxisDef | None,
    scaling: ScalingDef | None = None,
    *,
    axis_bindings: _AxisBindingRegistryLike | None = None,
    catalog: _CatalogLike | None = None,
) -> tuple[str | None, float]:
    """Resolve an axis's telemetry channel and scale factor into base breakpoint units."""
    ch, scale, _expr = _infer_axis_binding_with_expr(
        axis,
        scaling,
        axis_bindings=axis_bindings,
        catalog=catalog,
    )
    return ch, scale


@dataclass
class MapTrackingState:
    table_id: str
    rows: int
    cols: int
    trail_length: int = DEFAULT_TRAIL_LENGTH
    fx: float | None = None
    fy: float | None = None
    x_val: float | None = None
    y_val: float | None = None
    active_r: int | None = None
    active_c: int | None = None
    interpolated_output: float | None = None
    trail: deque[TrailPoint] = field(default_factory=lambda: deque(maxlen=DEFAULT_TRAIL_LENGTH))
    hits: list[list[int]] = field(default_factory=list)
    overlay_sum: list[list[float]] = field(default_factory=list)
    overlay_count: list[list[int]] = field(default_factory=list)
    _last_hit_time: float | None = None
    _last_hit_cell: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        if self.trail.maxlen != self.trail_length:
            self.trail = deque(self.trail, maxlen=self.trail_length)
        if not self.hits:
            self.hits = [[0 for _ in range(self.cols)] for _ in range(self.rows)]
        if not self.overlay_sum:
            self.overlay_sum = [[0.0 for _ in range(self.cols)] for _ in range(self.rows)]
        if not self.overlay_count:
            self.overlay_count = [[0 for _ in range(self.cols)] for _ in range(self.rows)]

    def resize_trail(self, length: int) -> None:
        self.trail_length = max(1, int(length))
        self.trail = deque(self.trail, maxlen=self.trail_length)

    def overlay_mean(self, row: int, col: int) -> float | None:
        count = self.overlay_count[row][col]
        if count <= 0:
            return None
        return self.overlay_sum[row][col] / float(count)

    def max_hits(self) -> int:
        best = 0
        for row in self.hits:
            for val in row:
                best = max(best, val)
        return best

    def reset_trail(self) -> None:
        self.trail.clear()

    def clear_position(self) -> None:
        self.fx = None
        self.fy = None
        self.x_val = None
        self.y_val = None
        self.active_r = None
        self.active_c = None
        self.interpolated_output = None

    def clear_hit_tracking(self) -> None:
        self._last_hit_time = None
        self._last_hit_cell = None

    def reset_hits(self) -> None:
        for r in range(self.rows):
            for c in range(self.cols):
                self.hits[r][c] = 0
                self.overlay_sum[r][c] = 0.0
                self.overlay_count[r][c] = 0
        self.clear_hit_tracking()

    def should_record_hit(
        self,
        cell: tuple[int, int],
        ts: float,
        *,
        hit_mode: HitMode,
        hit_interval_s: float,
    ) -> bool:
        if hit_mode == "on_entry":
            return cell != self._last_hit_cell
        if self._last_hit_time is None or ts < self._last_hit_time:
            return True
        return (ts - self._last_hit_time) >= hit_interval_s

    def record_hit(
        self,
        cell: tuple[int, int],
        ts: float,
        overlay_value: float | None,
    ) -> None:
        active_r, active_c = cell
        self.hits[active_r][active_c] += 1
        self._last_hit_time = ts
        self._last_hit_cell = cell
        if overlay_value is not None:
            self.overlay_sum[active_r][active_c] += overlay_value
            self.overlay_count[active_r][active_c] += 1
