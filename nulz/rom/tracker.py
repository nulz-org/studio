"""Toolkit-free live telemetry map tracker: crosshair, snake trail, hit counts, log average."""

from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
import math
import operator
from typing import Callable, Literal, Mapping, Sequence

from nulz.rom.engine import RomSession
from nulz import units as dashboard_units

TRAIL_LENGTH_CHOICES: tuple[int, ...] = (12, 24, 48)
DEFAULT_TRAIL_LENGTH = 24
DEFAULT_MOVE_THRESHOLD = 0.08
ResetScope = Literal["trail", "hits", "all"]
HitMode = Literal["cadence", "on_entry"]


def project_axis(value: float, breakpoints: Sequence[float]) -> tuple[float, int]:
    """Project ``value`` onto monotonic ascending or descending ``breakpoints``.

    Returns ``(fractional_index, nearest_cell_index)`` clamped cleanly to
    ``[0, len(breakpoints) - 1]``.
    """
    n = len(breakpoints)
    if n == 0:
        return 0.0, 0
    if n == 1:
        return 0.0, 0
    fval = float(value)
    if math.isnan(fval):
        return 0.0, 0

    nums = [float(b) for b in breakpoints]
    if all(math.isfinite(v) for v in nums):
        is_asc = all(nums[i] <= nums[i + 1] for i in range(n - 1)) and nums[0] < nums[-1]
        is_desc = all(nums[i] >= nums[i + 1] for i in range(n - 1)) and nums[0] > nums[-1]
        if is_asc:
            if fval < nums[0]:
                return 0.0, 0
            for idx in range(n - 1):
                a = nums[idx]
                b = nums[idx + 1]
                if a <= fval <= b:
                    span = b - a
                    frac = 0.0 if abs(span) < 1e-12 else (fval - a) / span
                    coord = idx + max(0.0, min(1.0, frac))
                    return coord, int(round(coord))
            return float(n - 1), n - 1
        if is_desc:
            if fval > nums[0]:
                return 0.0, 0
            for idx in range(n - 1):
                a = nums[idx]
                b = nums[idx + 1]
                if a >= fval >= b:
                    span = b - a
                    frac = 0.0 if abs(span) < 1e-12 else (fval - a) / span
                    coord = idx + max(0.0, min(1.0, frac))
                    return coord, int(round(coord))
            return float(n - 1), n - 1

    # Fallback for non-monotonic or partially non-finite axis: pick nearest finite breakpoint.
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


def interpolate_map_output(
    matrix: Sequence[Sequence[float]], fy: float, fx: float
) -> float | None:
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
    c0 = int(math.floor(cx))
    c1 = min(cols - 1, c0 + 1)
    r0 = int(math.floor(cy))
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
    value: float, base_scaling, active_scaling
) -> tuple[float, str]:
    """Convert a live telemetry axis value from base definition scaling into active display scaling."""
    base_u = (getattr(base_scaling, "units", "") or "") if base_scaling is not None else ""
    if active_scaling is None or base_scaling is None or active_scaling == base_scaling:
        return value, (getattr(active_scaling, "units", "") if active_scaling is not None else base_u)
    if getattr(base_scaling, "is_writable", False):
        try:
            raw = base_scaling.eng_to_raw(float(value))
            conv = active_scaling.raw_to_eng(raw)
            if math.isfinite(conv):
                return conv, (active_scaling.units or "")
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

    def _build(node: ast.AST) -> Callable[[float], float]:
        if isinstance(node, ast.Expression):
            return _build(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(f"unsupported constant {node.value!r}")
            cval = float(node.value)
            if not math.isfinite(cval):
                raise ValueError("non-finite constant")
            return lambda _x, _c=cval: _c
        if isinstance(node, ast.Name):
            if node.id == "x":
                return lambda x: x
            raise ValueError(f"unknown identifier {node.id!r}")
        if isinstance(node, ast.UnaryOp):
            op = _SCALE_UNARYOPS.get(type(node.op))
            if op is None:
                raise ValueError(f"unsupported unary op in {expr!r}")
            sub = _build(node.operand)
            return lambda x, _op=op, _s=sub: _op(_s(x))
        if isinstance(node, ast.BinOp):
            op = _SCALE_BINOPS.get(type(node.op))
            if op is None:
                raise ValueError(f"unsupported binary op in {expr!r}")
            left = _build(node.left)
            right = _build(node.right)
            if isinstance(node.op, ast.Div):
                def _div(x: float, _l=left, _r=right) -> float:
                    rv = _r(x)
                    if rv == 0.0:
                        raise ValueError("division by zero")
                    val = _l(x) / rv
                    if not math.isfinite(val):
                        raise ValueError("non-finite result")
                    return val
                return _div
            def _bin(x: float, _op=op, _l=left, _r=right) -> float:
                val = _op(_l(x), _r(x))
                if not math.isfinite(val):
                    raise ValueError("non-finite result")
                return val
            return _bin
        raise ValueError(f"unsupported syntax {type(node).__name__}")

    return _build(tree)


def _scale_expr_is_linear_in_x(expr: str) -> bool:
    """Return True when ``x`` never appears inside a divisor or product with itself."""
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError):
        return False

    def _deg(node: ast.AST) -> int | None:
        if isinstance(node, ast.Expression):
            return _deg(node.body)
        if isinstance(node, ast.Constant):
            return 0
        if isinstance(node, ast.Name):
            return 1 if node.id == "x" else None
        if isinstance(node, ast.UnaryOp):
            return _deg(node.operand)
        if isinstance(node, ast.BinOp):
            ld = _deg(node.left)
            rd = _deg(node.right)
            if ld is None or rd is None:
                return None
            if isinstance(node.op, (ast.Add, ast.Sub)):
                return max(ld, rd)
            if isinstance(node.op, ast.Mult):
                return ld + rd if (ld + rd) <= 1 else None
            if isinstance(node.op, ast.Div):
                return ld if rd == 0 else None
        return None

    return _deg(tree) == 1


def _normalize_scale_expr(expr: str | None) -> tuple[float, str | None]:
    """Normalize a raw ``scale_expr`` into ``(linear_scale, affine_or_nonlinear_expr)``.

    Pure identity expressions (``x``, ``x * 1.0``, ``x / 1``) collapse to ``(1.0, None)``
    so automatic unit conversion remains active and no AST evaluation runs on hot paths.
    Pure homogeneous linear expressions (``x * 0.5``) collapse to ``(0.5, None)``.
    Affine or non-linear expressions (``x * 0.5 + 10``) return ``(1.0, expr)``.
    """
    if not expr or not str(expr).strip():
        return 1.0, None
    text = str(expr).strip()
    try:
        fn = _compile_scale_expr(text)
    except ValueError:
        return 1.0, None
    if not _scale_expr_uses_x(text):
        try:
            val = fn(1.0)
        except ValueError:
            return 1.0, None
        return (val if math.isfinite(val) and val != 0.0 else 1.0), None
    if _scale_expr_is_linear_in_x(text):
        try:
            z0 = fn(0.0)
            z1 = fn(1.0)
        except ValueError:
            return 1.0, text
        if abs(z0) <= 1e-12:
            if math.isfinite(z1) and z1 != 0.0:
                if abs(z1 - 1.0) <= 1e-12:
                    return 1.0, None
                return z1, None
    return 1.0, text


def _axis_scale_expr(axis) -> str | None:
    _scale, expr = _normalize_scale_expr(getattr(axis, "scale_expr", None))
    return expr


def _axis_scale_factor(axis) -> float:
    scale, _expr = _normalize_scale_expr(getattr(axis, "scale_expr", None))
    return scale


def _apply_axis_scale(raw_value: float, scale: float, scale_expr: str | None) -> float:
    if scale_expr:
        try:
            fn = _compile_scale_expr(scale_expr)
            return fn(float(raw_value))
        except ValueError:
            return float("nan")
    return raw_value * scale


def _infer_axis_binding_with_expr(
    axis,
    scaling=None,
    *,
    axis_bindings=None,
    catalog=None,
) -> tuple[str | None, float, str | None]:
    """Resolve an axis's telemetry channel, linear scale, and optional non-linear/affine expr."""
    if axis is None:
        return None, 1.0, None
    scale, scale_expr = _normalize_scale_expr(getattr(axis, "scale_expr", None))
    if axis.channel_key:
        return axis.channel_key, scale, scale_expr
    semantics = getattr(axis, "semantics", ()) or ()
    if semantics and catalog is not None and hasattr(catalog, "find_by_semantic"):
        for tag in semantics:
            spec = catalog.find_by_semantic(tag)
            if spec is not None:
                return spec.key, scale, scale_expr
    logparam = getattr(axis, "logparam", None)
    if logparam and str(logparam).strip():
        return str(logparam).strip(), scale, scale_expr
    registry = axis_bindings
    if registry is None:
        from nulz.plugins import default_plugin_host

        registry = default_plugin_host().axis_bindings
    resolve_rule = getattr(registry, "resolve_rule", None)
    if callable(resolve_rule):
        rule = resolve_rule(axis, scaling)
        if rule is None:
            return None, 1.0, None
        r_scale, r_expr = _normalize_scale_expr(getattr(rule, "scale_expr", None))
        return rule.channel_key, r_scale, r_expr
    ch, r_scale = registry.resolve(axis, scaling)
    return ch, r_scale, None


def _infer_axis_binding(
    axis,
    scaling=None,
    *,
    axis_bindings=None,
    catalog=None,
) -> tuple[str | None, float]:
    """Resolve an axis's telemetry channel and scale factor into base definition breakpoint units.

    Resolution priority:
    1. Explicit ``axis.channel_key`` (with optional ``axis.scale_expr``).
    2. Explicit ``axis.semantics`` tag lookup in the active ``ChannelCatalog``.
    3. ``axis.logparam`` or plugin ``AxisBindingRegistry`` rules.
    """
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
                if val > best:
                    best = val
        return best

    def reset_trail(self) -> None:
        self.trail.clear()

    def reset_hits(self) -> None:
        for r in range(self.rows):
            for c in range(self.cols):
                self.hits[r][c] = 0
                self.overlay_sum[r][c] = 0.0
                self.overlay_count[r][c] = 0
        self._last_hit_time = None
        self._last_hit_cell = None


class RomLiveTracker:
    """Projects live CAN and Replay telemetry onto active 3D and 2D ROM maps."""

    def __init__(
        self,
        session: RomSession | None = None,
        *,
        trail_length: int = DEFAULT_TRAIL_LENGTH,
        move_threshold: float = DEFAULT_MOVE_THRESHOLD,
        hit_mode: HitMode = "cadence",
        hit_interval_s: float = 0.05,
        default_overlay_channel: str | None = "",
        axis_bindings=None,
    ) -> None:
        self._session: RomSession | None = None
        self._trail_length = max(1, int(trail_length))
        self._move_threshold = max(0.0, float(move_threshold))
        self._hit_mode: HitMode = hit_mode
        self._hit_interval_s = max(0.0, float(hit_interval_s))
        self._default_overlay_channel = default_overlay_channel
        self._axis_bindings = axis_bindings
        self._bindings: dict[str, MapAxisBinding] = {}
        self._custom_x_bindings: set[str] = set()
        self._custom_y_bindings: set[str] = set()
        self._states: dict[str, MapTrackingState] = {}
        self._tracked_tables: set[str] = set()
        self._controller = None
        self._catalog_ref = None
        self._bp_cache_rev: int = -1
        self._bp_cache: dict[tuple[str, str], tuple[float, ...] | None] = {}
        if session is not None:
            self.set_session(session)

    @property
    def session(self) -> RomSession | None:
        return self._session

    @property
    def trail_length(self) -> int:
        return self._trail_length

    @property
    def hit_mode(self) -> HitMode:
        return self._hit_mode

    def _active_catalog(self):
        return getattr(self._controller, "catalog", None) if self._controller is not None else None

    def set_session(self, session: RomSession | None) -> None:
        self._session = session
        self._states.clear()
        self._tracked_tables.clear()
        self._bindings.clear()
        self._custom_x_bindings.clear()
        self._custom_y_bindings.clear()
        self._bp_cache.clear()
        self._bp_cache_rev = -1
        if session is None:
            return
        cat = self._active_catalog()
        self._catalog_ref = cat
        for tbl in session.definition.tables:
            if not (tbl.is_3d or tbl.is_2d):
                continue
            x_ch, x_scale, x_expr = _infer_axis_binding_with_expr(
                tbl.x_axis,
                session.active_axis_scaling(tbl.id, "x"),
                axis_bindings=self._axis_bindings,
                catalog=cat,
            )
            y_ch, y_scale, y_expr = (
                _infer_axis_binding_with_expr(
                    tbl.y_axis,
                    session.active_axis_scaling(tbl.id, "y"),
                    axis_bindings=self._axis_bindings,
                    catalog=cat,
                )
                if tbl.is_3d
                else (None, 1.0, None)
            )
            self._bindings[tbl.id] = MapAxisBinding(
                x_channel=x_ch,
                y_channel=y_ch,
                overlay_channel=self._default_overlay_channel,
                x_scale=x_scale,
                y_scale=y_scale,
                x_scale_expr=x_expr,
                y_scale_expr=y_expr,
            )

    def watch_table(self, table_id: str) -> MapTrackingState:
        """Ensure ``table_id`` is actively tracked and return its state."""
        state = self.state_for(table_id)
        self._tracked_tables.add(table_id)
        return state

    def unwatch_table(self, table_id: str) -> None:
        self._tracked_tables.discard(table_id)

    def tracked_table_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._tracked_tables))

    def _sync_revision(self) -> None:
        if self._session is None:
            return
        rev = self._session.revision
        cat = self._active_catalog()
        if rev != self._bp_cache_rev or cat is not self._catalog_ref:
            if rev != self._bp_cache_rev:
                self._bp_cache.clear()
                self._bp_cache_rev = rev
            self._catalog_ref = cat
            self._refresh_auto_bindings()

    def binding_for(self, table_id: str) -> MapAxisBinding:
        self._sync_revision()
        binding = self._bindings.get(table_id)
        if binding is None:
            binding = MapAxisBinding(overlay_channel=self._default_overlay_channel)
            self._bindings[table_id] = binding
        return binding

    def _auto_axis_binding_with_expr(
        self, table_id: str, axis: str
    ) -> tuple[str | None, float, str | None]:
        if self._session is None:
            return None, 1.0, None
        try:
            tbl = self._session.table(table_id)
        except KeyError:
            return None, 1.0, None
        cat = self._active_catalog()
        if axis == "x":
            return _infer_axis_binding_with_expr(
                tbl.x_axis,
                self._session.active_axis_scaling(tbl.id, "x"),
                axis_bindings=self._axis_bindings,
                catalog=cat,
            )
        if tbl.is_3d:
            return _infer_axis_binding_with_expr(
                tbl.y_axis,
                self._session.active_axis_scaling(tbl.id, "y"),
                axis_bindings=self._axis_bindings,
                catalog=cat,
            )
        return None, 1.0, None

    def _auto_axis_binding(
        self, table_id: str, axis: str
    ) -> tuple[str | None, float]:
        ch, scale, _expr = self._auto_axis_binding_with_expr(table_id, axis)
        return ch, scale

    def set_binding(
        self,
        table_id: str,
        *,
        x_channel: str | None = None,
        y_channel: str | None = None,
        overlay_channel: str | None = None,
        keep_unset: bool = False,
    ) -> MapAxisBinding:
        cur = self.binding_for(table_id)
        auto_x_ch, auto_x_scale, auto_x_expr = self._auto_axis_binding_with_expr(
            table_id, "x"
        )
        auto_y_ch, auto_y_scale, auto_y_expr = self._auto_axis_binding_with_expr(
            table_id, "y"
        )

        new_x = cur.x_channel if (keep_unset and x_channel is None) else x_channel
        new_y = cur.y_channel if (keep_unset and y_channel is None) else y_channel
        new_ov = (
            cur.overlay_channel
            if (keep_unset and overlay_channel is None)
            else overlay_channel
        )

        if keep_unset and x_channel is None:
            new_x_scale = cur.x_scale
            new_x_expr = cur.x_scale_expr
        elif new_x == auto_x_ch:
            new_x_scale = auto_x_scale
            new_x_expr = auto_x_expr if new_x is not None else None
            self._custom_x_bindings.discard(table_id)
        else:
            new_x_scale = 1.0
            new_x_expr = None
            self._custom_x_bindings.add(table_id)

        if keep_unset and y_channel is None:
            new_y_scale = cur.y_scale
            new_y_expr = cur.y_scale_expr
        elif new_y == auto_y_ch:
            new_y_scale = auto_y_scale
            new_y_expr = auto_y_expr if new_y is not None else None
            self._custom_y_bindings.discard(table_id)
        else:
            new_y_scale = 1.0
            new_y_expr = None
            self._custom_y_bindings.add(table_id)

        updated = MapAxisBinding(
            x_channel=new_x,
            y_channel=new_y,
            overlay_channel=new_ov,
            x_scale=new_x_scale,
            y_scale=new_y_scale,
            x_scale_expr=new_x_expr,
            y_scale_expr=new_y_expr,
        )
        self._bindings[table_id] = updated
        if table_id in self._states:
            st = self._states[table_id]
            st.reset_trail()
            st.reset_hits()
            if new_x != cur.x_channel or new_y != cur.y_channel:
                st.fx = None
                st.fy = None
                st.x_val = None
                st.y_val = None
                st.active_r = None
                st.active_c = None
                st.interpolated_output = None
        return updated

    def set_trail_length(self, length: int) -> None:
        self._trail_length = max(1, int(length))
        for state in self._states.values():
            state.resize_trail(self._trail_length)

    def set_hit_mode(self, mode: HitMode, *, interval_s: float | None = None) -> None:
        self._hit_mode = mode
        if interval_s is not None:
            iv = float(interval_s)
            if not math.isfinite(iv):
                raise ValueError(f"interval_s must be finite, got {interval_s!r}")
            self._hit_interval_s = max(0.0, iv)

    def state_for(self, table_id: str) -> MapTrackingState:
        state = self._states.get(table_id)
        if state is not None:
            return state
        if self._session is None:
            raise ValueError("no ROM session is attached to RomLiveTracker")
        tbl = self._session.table(table_id)
        state = MapTrackingState(
            table_id=table_id,
            rows=tbl.rows,
            cols=tbl.cols,
            trail_length=self._trail_length,
        )
        self._states[table_id] = state
        return state

    def attach_controller(self, controller) -> None:
        """Subscribe to a toolkit-free DashboardController for live/replay updates."""
        if self._controller is controller:
            return
        self.detach_controller()
        self._controller = controller
        controller.add_snapshot_listener(self._on_controller_snapshot)
        self._refresh_auto_bindings()

    def detach_controller(self) -> None:
        if self._controller is not None:
            self._controller.remove_snapshot_listener(self._on_controller_snapshot)
            self._controller = None

    def _on_controller_snapshot(
        self, values: dict[str, float], timestamp: float, is_seek: bool
    ) -> None:
        self.observe(values, timestamp, is_seek=is_seek)

    def _refresh_auto_bindings(self) -> None:
        if self._session is None:
            return
        cat = self._active_catalog()
        self._catalog_ref = cat
        for tbl in self._session.definition.tables:
            if not (tbl.is_3d or tbl.is_2d):
                continue
            cur = self._bindings.get(tbl.id)
            if tbl.id in self._custom_x_bindings and cur is not None:
                x_ch, x_scale, x_expr = cur.x_channel, cur.x_scale, cur.x_scale_expr
            else:
                x_ch, x_scale, x_expr = _infer_axis_binding_with_expr(
                    tbl.x_axis,
                    self._session.active_axis_scaling(tbl.id, "x"),
                    axis_bindings=self._axis_bindings,
                    catalog=cat,
                )
            if tbl.id in self._custom_y_bindings and cur is not None:
                y_ch, y_scale, y_expr = cur.y_channel, cur.y_scale, cur.y_scale_expr
            elif tbl.is_3d:
                y_ch, y_scale, y_expr = _infer_axis_binding_with_expr(
                    tbl.y_axis,
                    self._session.active_axis_scaling(tbl.id, "y"),
                    axis_bindings=self._axis_bindings,
                    catalog=cat,
                )
            else:
                y_ch, y_scale, y_expr = None, 1.0, None
            overlay = cur.overlay_channel if cur is not None else self._default_overlay_channel
            self._bindings[tbl.id] = MapAxisBinding(
                x_channel=x_ch,
                y_channel=y_ch,
                overlay_channel=overlay,
                x_scale=x_scale,
                y_scale=y_scale,
                x_scale_expr=x_expr,
                y_scale_expr=y_expr,
            )
            if (
                cur is not None
                and tbl.id in self._states
                and (x_ch != cur.x_channel or y_ch != cur.y_channel)
            ):
                st = self._states[tbl.id]
                st.reset_trail()
                st.fx = None
                st.fy = None
                st.x_val = None
                st.y_val = None
                st.active_r = None
                st.active_c = None
                st.interpolated_output = None

    def _numeric_breakpoints(
        self, table_id: str, axis: Literal["x", "y"]
    ) -> tuple[float, ...] | None:
        assert self._session is not None
        self._sync_revision()
        key = (table_id, axis)
        if key in self._bp_cache:
            return self._bp_cache[key]
        tbl = self._session.table(table_id)
        ax = tbl.x_axis if axis == "x" else tbl.y_axis
        if ax is not None:
            raw = self._session.read_axis_values(table_id, axis, scaling=ax.scaling)
        else:
            raw = self._session.read_axis_values_cached(table_id, axis)
        try:
            nums = tuple(float(v) for v in raw)
        except (TypeError, ValueError):
            self._bp_cache[key] = None
            return None
        if not nums or not all(math.isfinite(v) for v in nums):
            self._bp_cache[key] = None
            return None
        self._bp_cache[key] = nums
        return nums

    def _resolve_live_value(
        self,
        ch_key: str | None,
        values: Mapping[str, float],
        *,
        target_unit: str = "",
        channel_units: Mapping[str, str] | None = None,
    ) -> float | None:
        if not ch_key:
            return None
        resolved_key = ch_key
        raw = values.get(resolved_key)
        if raw is None:
            cat = getattr(self._controller, "catalog", None) if self._controller is not None else None
            if cat is not None:
                mapped = cat.resolve_logparam(ch_key)
                if mapped is not None and mapped in values:
                    resolved_key = mapped
                    raw = values.get(mapped)
        if raw is None:
            return None
        val = float(raw)
        if not math.isfinite(val):
            return None
        if target_unit:
            src_unit = ""
            if channel_units is not None:
                src_unit = channel_units.get(resolved_key, "") or channel_units.get(ch_key, "")
            if not src_unit and self._controller is not None:
                cat = getattr(self._controller, "catalog", None)
                if cat is not None:
                    src_unit = cat.base_unit_for(resolved_key)
                    if not src_unit:
                        mapped = cat.resolve_logparam(ch_key)
                        if mapped is not None:
                            src_unit = cat.base_unit_for(mapped)
            if src_unit:
                val = dashboard_units.convert_value(val, src_unit, target_unit)
        return val if math.isfinite(val) else None

    def observe(
        self,
        values: Mapping[str, float],
        timestamp: float,
        *,
        is_seek: bool = False,
        table_ids: Sequence[str] | None = None,
        channel_units: Mapping[str, str] | None = None,
    ) -> None:
        """Update operating point, trail, hit counts, and overlay averages."""
        if self._session is None or not math.isfinite(float(timestamp)):
            return
        ts = float(timestamp)
        self._sync_revision()
        targets = tuple(table_ids) if table_ids is not None else tuple(self._tracked_tables)
        for table_id in targets:
            try:
                tbl = self._session.table(table_id)
            except KeyError:
                continue
            if not (tbl.is_3d or tbl.is_2d):
                continue
            state = self.state_for(table_id)
            if is_seek:
                state.reset_trail()
                state._last_hit_time = None
                state._last_hit_cell = None
            binding = self.binding_for(table_id)
            x_target_u = (
                (tbl.x_axis.scaling.units or "")
                if (
                    tbl.x_axis is not None
                    and tbl.x_axis.scaling is not None
                    and binding.x_scale == 1.0
                    and not binding.x_scale_expr
                )
                else ""
            )
            x_raw = self._resolve_live_value(
                binding.x_channel,
                values,
                target_unit=x_target_u,
                channel_units=channel_units,
            )
            if x_raw is None:
                continue
            x_val = _apply_axis_scale(x_raw, binding.x_scale, binding.x_scale_expr)
            if not math.isfinite(x_val):
                continue
            x_bp = self._numeric_breakpoints(table_id, "x")
            if x_bp is None:
                continue
            fx, active_c = project_axis(x_val, x_bp)
            fx = max(0.0, min(float(max(0, state.cols - 1)), fx))
            active_c = max(0, min(state.cols - 1, active_c))

            if tbl.is_3d:
                y_target_u = (
                    (tbl.y_axis.scaling.units or "")
                    if (
                        tbl.y_axis is not None
                        and tbl.y_axis.scaling is not None
                        and binding.y_scale == 1.0
                        and not binding.y_scale_expr
                    )
                    else ""
                )
                y_raw = self._resolve_live_value(
                    binding.y_channel,
                    values,
                    target_unit=y_target_u,
                    channel_units=channel_units,
                )
                if y_raw is None:
                    continue
                y_val = _apply_axis_scale(y_raw, binding.y_scale, binding.y_scale_expr)
                if not math.isfinite(y_val):
                    continue
                y_bp = self._numeric_breakpoints(table_id, "y")
                if y_bp is None:
                    continue
                fy, active_r = project_axis(y_val, y_bp)
                fy = max(0.0, min(float(max(0, state.rows - 1)), fy))
                active_r = max(0, min(state.rows - 1, active_r))
            else:
                y_val = 0.0
                fy = 0.0
                active_r = 0

            matrix = self._session.read_table_matrix_cached(table_id)
            interp = interpolate_map_output(matrix, fy, fx)

            state.fx = fx
            state.fy = fy
            state.x_val = x_val
            state.y_val = y_val
            state.active_r = active_r
            state.active_c = active_c
            state.interpolated_output = interp

            # Append to bounded snake trail when moved beyond threshold.
            if not state.trail:
                state.trail.append(TrailPoint(fx, fy, ts, x_val, y_val))
            else:
                prev = state.trail[-1]
                if math.hypot(fx - prev.fx, fy - prev.fy) >= self._move_threshold:
                    state.trail.append(TrailPoint(fx, fy, ts, x_val, y_val))

            # Hit counter and logged overlay average.
            cell = (active_r, active_c)
            record_hit = False
            if self._hit_mode == "on_entry":
                record_hit = cell != state._last_hit_cell
            else:
                if state._last_hit_time is None:
                    record_hit = True
                elif ts < state._last_hit_time:
                    record_hit = True
                elif (ts - state._last_hit_time) >= self._hit_interval_s:
                    record_hit = True

            if record_hit:
                state.hits[active_r][active_c] += 1
                state._last_hit_time = ts
                state._last_hit_cell = cell
                ov_val = self._resolve_live_value(
                    binding.overlay_channel,
                    values,
                    channel_units=channel_units,
                )
                if ov_val is not None:
                    state.overlay_sum[active_r][active_c] += ov_val
                    state.overlay_count[active_r][active_c] += 1

    def reset(
        self,
        table_id: str | None = None,
        *,
        scope: ResetScope = "all",
    ) -> None:
        """Reset trail, hits/overlay, or both for one table or globally."""
        if table_id is None:
            targets = list(self._states.values())
        else:
            state = self._states.get(table_id)
            targets = [state] if state is not None else []
        for state in targets:
            if scope in ("trail", "all"):
                state.reset_trail()
            if scope in ("hits", "all"):
                state.reset_hits()
