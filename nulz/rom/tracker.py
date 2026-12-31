"""Toolkit-free live telemetry map tracker: crosshair, snake trail, hit counts, log average."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from nulz import units as dashboard_units
from nulz.rom.tracker_math import (
    DEFAULT_MOVE_THRESHOLD,
    DEFAULT_TRAIL_LENGTH,
    TRAIL_LENGTH_CHOICES,
    HitMode,
    MapAxisBinding,
    MapTrackingState,
    ResetScope,
    TrailPoint,
    _apply_axis_scale,
    _axis_scale_expr,
    _axis_scale_factor,
    _AxisBindingRegistryLike,
    _CatalogLike,
    _compile_scale_expr,
    _infer_axis_binding,
    _infer_axis_binding_with_expr,
    _normalize_scale_expr,
    _scale_expr_is_linear_in_x,
    _scale_expr_uses_x,
    convert_axis_live_value,
    interpolate_map_output,
    project_axis,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef

# Narrow RomRaider logparam fallback: SSM2 over CAN sessions without RAM reads
# lack E32 (Engine Load Direct, g/rev) and expose calculated P200 (g/rev) instead.
_LOGPARAM_FALLBACK_ALIASES: dict[str, tuple[str, ...]] = {
    "e32": ("P200",),
    "ssm:e32": ("ssm:P200", "P200"),
}


class _ControllerLike(Protocol):
    @property
    def catalog(self) -> Any: ...  # noqa: ANN401

    def add_snapshot_listener(
        self, listener: Callable[[dict[str, float], float, bool], None]
    ) -> None: ...

    def remove_snapshot_listener(
        self, listener: Callable[[dict[str, float], float, bool], None]
    ) -> None: ...


class RomLiveTracker:
    """Projects live CAN and Replay telemetry onto active 3D and 2D ROM maps."""

    def __init__(  # noqa: PLR0913
        self,
        session: RomSession | None = None,
        *,
        trail_length: int = DEFAULT_TRAIL_LENGTH,
        move_threshold: float = DEFAULT_MOVE_THRESHOLD,
        hit_mode: HitMode = "cadence",
        hit_interval_s: float = 0.05,
        default_overlay_channel: str | None = "",
        axis_bindings: _AxisBindingRegistryLike | None = None,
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
        self._controller: _ControllerLike | None = None
        self._controller_subscribed: bool = False
        self._catalog_ref: _CatalogLike | None = None
        self._bp_cache_rev: int = -1
        self._bp_cache: dict[tuple[str, str], tuple[float, ...] | None] = {}
        self._revision: int = 0
        if session is not None:
            self.set_session(session)

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def session(self) -> RomSession | None:
        return self._session

    @property
    def trail_length(self) -> int:
        return self._trail_length

    @property
    def hit_mode(self) -> HitMode:
        return self._hit_mode

    def _active_catalog(self) -> _CatalogLike | None:
        if self._controller is None:
            return None
        return cast("_CatalogLike | None", getattr(self._controller, "catalog", None))

    def _wants_controller_snapshots(self) -> bool:
        return (
            self._controller is not None
            and self._session is not None
            and bool(self._tracked_tables)
        )

    def _sync_controller_subscription(self) -> None:
        ctrl = self._controller
        if ctrl is None:
            self._controller_subscribed = False
            return
        want = self._wants_controller_snapshots()
        if want and not self._controller_subscribed:
            ctrl.add_snapshot_listener(self._on_controller_snapshot)
            self._controller_subscribed = True
        elif not want and self._controller_subscribed:
            ctrl.remove_snapshot_listener(self._on_controller_snapshot)
            self._controller_subscribed = False

    def set_session(self, session: RomSession | None) -> None:
        self._revision += 1
        self._session = session
        self._states.clear()
        self._tracked_tables.clear()
        self._bindings.clear()
        self._custom_x_bindings.clear()
        self._custom_y_bindings.clear()
        self._bp_cache.clear()
        self._bp_cache_rev = -1
        self._sync_controller_subscription()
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
        self._sync_controller_subscription()
        return state

    def unwatch_table(self, table_id: str) -> None:
        self._tracked_tables.discard(table_id)
        self._sync_controller_subscription()

    def tracked_table_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._tracked_tables))

    def invalidate_bindings(self) -> None:
        """Invalidate cached axis bindings and breakpoints after plugin reload or session rebind."""
        prev_bp = dict(self._bp_cache)
        self._bp_cache.clear()
        self._bp_cache_rev = -1
        self._catalog_ref = None
        self._revision += 1
        if self._session is None:
            self._bindings.clear()
            self._states.clear()
            self._tracked_tables.clear()
            self._sync_controller_subscription()
            return
        self._refresh_auto_bindings()
        self._bp_cache_rev = self._session.revision
        axes: tuple[Literal["x", "y"], ...] = ("x", "y")
        for tid, st in self._states.items():
            for axis in axes:
                if (tid, axis) not in prev_bp:
                    continue
                if self._numeric_breakpoints(tid, axis) != prev_bp[(tid, axis)]:
                    st.reset_trail()
                    st.reset_hits()
                    st.clear_position()
                    break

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

    def _auto_axis_binding(self, table_id: str, axis: str) -> tuple[str | None, float]:
        ch, scale, _expr = self._auto_axis_binding_with_expr(table_id, axis)
        return ch, scale

    def _resolve_axis_binding_override(
        self,
        table_id: str,
        axis: Literal["x", "y"],
        requested: str | None,
        cur: MapAxisBinding,
        *,
        keep_unset: bool,
    ) -> tuple[str | None, float, str | None]:
        cur_ch = cur.x_channel if axis == "x" else cur.y_channel
        cur_scale = cur.x_scale if axis == "x" else cur.y_scale
        cur_expr = cur.x_scale_expr if axis == "x" else cur.y_scale_expr
        custom_set = self._custom_x_bindings if axis == "x" else self._custom_y_bindings
        if keep_unset and requested is None:
            return cur_ch, cur_scale, cur_expr
        auto_ch, auto_scale, auto_expr = self._auto_axis_binding_with_expr(table_id, axis)
        if requested == auto_ch:
            custom_set.discard(table_id)
            return requested, auto_scale, (auto_expr if requested is not None else None)
        custom_set.add(table_id)
        return requested, 1.0, None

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
        new_x, new_x_scale, new_x_expr = self._resolve_axis_binding_override(
            table_id, "x", x_channel, cur, keep_unset=keep_unset
        )
        new_y, new_y_scale, new_y_expr = self._resolve_axis_binding_override(
            table_id, "y", y_channel, cur, keep_unset=keep_unset
        )
        new_ov = (
            cur.overlay_channel if (keep_unset and overlay_channel is None) else overlay_channel
        )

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
                st.clear_position()
        self._revision += 1
        return updated

    def set_trail_length(self, length: int) -> None:
        self._trail_length = max(1, int(length))
        for state in self._states.values():
            state.resize_trail(self._trail_length)
        self._revision += 1

    def set_hit_mode(self, mode: HitMode, *, interval_s: float | None = None) -> None:
        self._hit_mode = mode
        if interval_s is not None:
            iv = float(interval_s)
            if not math.isfinite(iv):
                raise ValueError(f"interval_s must be finite, got {interval_s!r}")
            self._hit_interval_s = max(0.0, iv)
        self._revision += 1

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

    def attach_controller(self, controller: _ControllerLike) -> None:
        """Subscribe to a toolkit-free DashboardController when tables are tracked."""
        if self._controller is controller:
            self._sync_controller_subscription()
            return
        self.detach_controller()
        self._controller = controller
        self._sync_controller_subscription()
        self._refresh_auto_bindings()

    def detach_controller(self) -> None:
        if self._controller is not None:
            if self._controller_subscribed:
                self._controller.remove_snapshot_listener(self._on_controller_snapshot)
                self._controller_subscribed = False
            self._controller = None

    def _on_controller_snapshot(
        self,
        values: dict[str, float],
        timestamp: float,
        is_seek: bool,  # noqa: FBT001
    ) -> None:
        self.observe(values, timestamp, is_seek=is_seek)

    def _prune_stale_table_state(self, valid_tables: dict[str, TableDef]) -> None:
        valid_ids = set(valid_tables.keys())
        for stale_id in [tid for tid in self._bindings if tid not in valid_ids]:
            del self._bindings[stale_id]
        for stale_id in [tid for tid in self._states if tid not in valid_ids]:
            del self._states[stale_id]
        self._custom_x_bindings.intersection_update(valid_ids)
        self._custom_y_bindings.intersection_update(valid_ids)
        if not self._tracked_tables.issubset(valid_ids):
            self._tracked_tables.intersection_update(valid_ids)
            self._sync_controller_subscription()
        for tbl in valid_tables.values():
            existing_state = self._states.get(tbl.id)
            if existing_state is not None and (
                existing_state.rows != tbl.rows or existing_state.cols != tbl.cols
            ):
                self._states[tbl.id] = MapTrackingState(
                    table_id=tbl.id,
                    rows=tbl.rows,
                    cols=tbl.cols,
                    trail_length=self._trail_length,
                )

    def _refresh_auto_bindings(self) -> None:
        if self._session is None:
            return
        cat = self._active_catalog()
        self._catalog_ref = cat
        valid_tables = {
            tbl.id: tbl for tbl in self._session.definition.tables if tbl.is_3d or tbl.is_2d
        }
        self._prune_stale_table_state(valid_tables)

        for tbl in valid_tables.values():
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
                and (
                    x_ch != cur.x_channel
                    or y_ch != cur.y_channel
                    or x_scale != cur.x_scale
                    or y_scale != cur.y_scale
                    or x_expr != cur.x_scale_expr
                    or y_expr != cur.y_scale_expr
                )
            ):
                st = self._states[tbl.id]
                st.reset_trail()
                st.reset_hits()
                st.clear_position()

    def _numeric_breakpoints(
        self, table_id: str, axis: Literal["x", "y"]
    ) -> tuple[float, ...] | None:
        if self._session is None:
            return None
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

    def _resolve_source_unit(
        self,
        ch_key: str,
        resolved_key: str,
        channel_units: Mapping[str, str] | None,
    ) -> str:
        src_unit = ""
        if channel_units is not None:
            src_unit = channel_units.get(resolved_key, "") or channel_units.get(ch_key, "")
        if not src_unit:
            cat = self._active_catalog()
            if cat is not None:
                src_unit = cat.base_unit_for(resolved_key)
                if not src_unit:
                    mapped = cat.resolve_logparam(ch_key)
                    if mapped is not None:
                        src_unit = cat.base_unit_for(mapped)
        return src_unit

    @staticmethod
    def channel_fallback_candidates(ch_key: str) -> tuple[str, ...]:
        """Return ``ch_key`` followed by any narrow fallback aliases (e.g. ``E32 -> P200``)."""
        cleaned = str(ch_key or "").strip()
        if not cleaned:
            return ()
        return (cleaned, *_LOGPARAM_FALLBACK_ALIASES.get(cleaned.lower(), ()))

    def _lookup_live_channel(
        self,
        ch_key: str,
        values: Mapping[str, float],
    ) -> tuple[str, str, float] | None:
        cat = self._active_catalog()
        for candidate in self.channel_fallback_candidates(ch_key):
            resolved_key = candidate
            raw = values.get(resolved_key)
            if raw is None and cat is not None:
                mapped = cat.resolve_logparam(candidate)
                if mapped is not None and mapped in values:
                    resolved_key = mapped
                    raw = values.get(mapped)
            if raw is None:
                continue
            val = float(raw)
            if math.isfinite(val):
                return candidate, resolved_key, val
        return None

    def _resolve_live_value(
        self,
        ch_key: str | None,
        values: Mapping[str, float],
        *,
        target_unit: str = "",
        channel_units: Mapping[str, str] | None = None,
    ) -> float | None:
        if ch_key is None or not ch_key:
            return None
        found = self._lookup_live_channel(ch_key, values)
        if found is None:
            return None
        source_key, resolved_key, val = found
        if target_unit:
            src_unit = self._resolve_source_unit(source_key, resolved_key, channel_units)
            if src_unit:
                val = dashboard_units.convert_value(val, src_unit, target_unit)
        return val if math.isfinite(val) else None

    def _project_live_axis(
        self,
        tbl: TableDef,
        axis: Literal["x", "y"],
        binding: MapAxisBinding,
        values: Mapping[str, float],
        channel_units: Mapping[str, str] | None,
    ) -> tuple[float, float, int] | None:
        ax_def = tbl.x_axis if axis == "x" else tbl.y_axis
        ch_key = binding.x_channel if axis == "x" else binding.y_channel
        scale = binding.x_scale if axis == "x" else binding.y_scale
        scale_expr = binding.x_scale_expr if axis == "x" else binding.y_scale_expr
        limit = tbl.cols if axis == "x" else tbl.rows
        target_u = (
            (ax_def.scaling.units or "")
            if (ax_def is not None and scale == 1.0 and (scale_expr is None or not scale_expr))
            else ""
        )
        raw = self._resolve_live_value(
            ch_key, values, target_unit=target_u, channel_units=channel_units
        )
        if raw is None:
            return None
        val = _apply_axis_scale(raw, scale, scale_expr)
        if not math.isfinite(val):
            return None
        bp = self._numeric_breakpoints(tbl.id, axis)
        if bp is None:
            return None
        frac, cell_idx = project_axis(val, bp)
        frac = max(0.0, min(float(max(0, limit - 1)), frac))
        cell_idx = max(0, min(limit - 1, cell_idx))
        return val, frac, cell_idx

    def _observe_table(
        self,
        tbl: TableDef,
        values: Mapping[str, float],
        ts: float,
        *,
        is_seek: bool,
        channel_units: Mapping[str, str] | None,
    ) -> None:
        if self._session is None:
            return
        state = self.state_for(tbl.id)
        if is_seek:
            state.reset_trail()
            state.clear_hit_tracking()
        binding = self.binding_for(tbl.id)
        x_proj = self._project_live_axis(tbl, "x", binding, values, channel_units)
        if x_proj is None:
            return
        x_val, fx, active_c = x_proj
        if tbl.is_3d:
            y_proj = self._project_live_axis(tbl, "y", binding, values, channel_units)
            if y_proj is None:
                return
            y_val, fy, active_r = y_proj
        else:
            y_val, fy, active_r = 0.0, 0.0, 0

        matrix = self._session.read_table_matrix_cached(tbl.id)
        state.fx = fx
        state.fy = fy
        state.x_val = x_val
        state.y_val = y_val
        state.active_r = active_r
        state.active_c = active_c
        state.interpolated_output = interpolate_map_output(matrix, fy, fx)

        if not state.trail:
            state.trail.append(TrailPoint(fx, fy, ts, x_val, y_val))
        else:
            prev = state.trail[-1]
            if math.hypot(fx - prev.fx, fy - prev.fy) >= self._move_threshold:
                state.trail.append(TrailPoint(fx, fy, ts, x_val, y_val))

        cell = (active_r, active_c)
        if state.should_record_hit(
            cell, ts, hit_mode=self._hit_mode, hit_interval_s=self._hit_interval_s
        ):
            ov_val = self._resolve_live_value(
                binding.overlay_channel, values, channel_units=channel_units
            )
            state.record_hit(cell, ts, ov_val)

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
            if tbl.is_3d or tbl.is_2d:
                self._observe_table(tbl, values, ts, is_seek=is_seek, channel_units=channel_units)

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
        self._revision += 1


__all__ = [
    "DEFAULT_MOVE_THRESHOLD",
    "DEFAULT_TRAIL_LENGTH",
    "TRAIL_LENGTH_CHOICES",
    "HitMode",
    "MapAxisBinding",
    "MapTrackingState",
    "ResetScope",
    "RomLiveTracker",
    "TrailPoint",
    "_apply_axis_scale",
    "_axis_scale_expr",
    "_axis_scale_factor",
    "_compile_scale_expr",
    "_infer_axis_binding",
    "_infer_axis_binding_with_expr",
    "_normalize_scale_expr",
    "_scale_expr_is_linear_in_x",
    "_scale_expr_uses_x",
    "convert_axis_live_value",
    "interpolate_map_output",
    "project_axis",
]
