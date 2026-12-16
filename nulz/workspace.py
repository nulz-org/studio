"""Toolkit-free workbench layout model, JSON serialization, and 28..112 grid solvers."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Iterable, Mapping
import uuid

from tools.can_dashboard.channels import (
    COLOR_MODES,
    AlertRule,
    ChannelCatalog,
    is_valid_color_spec,
    normalize_color_spec,
    parse_numeric,
    sanitize_alerts,
)
from tools.can_dashboard.extensions import (
    WidgetRegistry,
    default_widget_registry,
)
from tools.can_dashboard.virtuals import (
    MAX_VIRTUAL_PARAMS,
    VirtualParam,
)


WORKSPACE_VERSION = 1
GRID_COLS = 28
GRID_MAX_COLS = 112
GRID_MAX_ROWS = 1000
MIN_WIDGET_H = 3
MIN_LOAD_WIDGET_H = 2
MAX_TABS = 100
MAX_WIDGETS_PER_TAB = 250
MAX_PRESETS = 100

_ID_RE = re.compile(r"^[\w-]{1,80}$")
_WIDGET_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
DEFAULT_TIMER_RANGES: tuple[tuple[float, float], ...] = (
    (0.0, 100.0),
    (100.0, 200.0),
)


def new_id(prefix: str = "w") -> str:
    """Return a fresh identifier compatible with workspace ID validation."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class GridRect:
    """Axis-aligned rectangle in workbench grid cells."""

    x: int
    y: int
    w: int
    h: int

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    def overlaps(self, other: GridRect) -> bool:
        return (
            self.x < other.x + other.w
            and other.x < self.x + self.w
            and self.y < other.y + other.h
            and other.y < self.y + self.h
        )

    def in_bounds(
        self,
        *,
        max_cols: int = GRID_MAX_COLS,
        max_rows: int = GRID_MAX_ROWS,
    ) -> bool:
        return (
            self.x >= 0
            and self.y >= 0
            and self.w >= 1
            and self.h >= 1
            and self.x + self.w <= max_cols
            and self.y + self.h <= max_rows
        )


@dataclass(frozen=True)
class TimerRange:
    """Speed interval [from_kph, to_kph] for an acceleration timer widget."""

    from_kph: float
    to_kph: float

    def to_dict(self) -> dict[str, float]:
        return {"from": self.from_kph, "to": self.to_kph}


def sanitize_timer_ranges(raw_list: Any) -> tuple[TimerRange, ...]:
    """Extract valid speed intervals, falling back to 0-100 and 100-200 km/h."""
    defaults = tuple(TimerRange(a, b) for a, b in DEFAULT_TIMER_RANGES)
    if not isinstance(raw_list, (list, tuple)):
        return defaults
    cleaned: list[TimerRange] = []
    for item in raw_list:
        if isinstance(item, TimerRange):
            start, stop = item.from_kph, item.to_kph
        elif isinstance(item, Mapping):
            start = parse_numeric(item.get("from"))
            stop = parse_numeric(item.get("to"))
        else:
            continue
        if (
            start is not None
            and stop is not None
            and start >= 0.0
            and stop > start
        ):
            cleaned.append(TimerRange(float(start), float(stop)))
    return tuple(cleaned) if cleaned else defaults


def sanitize_widget_options(
    widget_type: str,
    raw_options: Any,
    *,
    registry: WidgetRegistry | None = None,
) -> dict[str, Any]:
    """Validate and normalize widget options for one widget type."""
    if not isinstance(raw_options, Mapping):
        opts: dict[str, Any] = {}
    else:
        opts = copy.deepcopy(dict(raw_options))

    spec = (registry or default_widget_registry()).get(widget_type)
    if spec is not None and spec.validate_options is not None:
        return spec.validate_options(opts)

    if "collapsed" in opts:
        opts["collapsed"] = bool(opts["collapsed"])
    if "expanded_h" in opts:
        raw_eh = parse_numeric(opts.get("expanded_h"))
        if raw_eh is not None and raw_eh >= MIN_LOAD_WIDGET_H:
            opts["expanded_h"] = max(MIN_LOAD_WIDGET_H, min(GRID_MAX_ROWS, int(round(raw_eh))))
        else:
            opts.pop("expanded_h", None)

    if "alerts" in opts:
        opts["alerts"] = [rule.to_dict() for rule in sanitize_alerts(opts["alerts"])]

    if widget_type in ("instrument", "scale"):
        default_face = "scale" if widget_type == "scale" else "history"
        face = opts.get("face", default_face)
        opts["face"] = face if face in ("history", "scale") else default_face
    elif widget_type == "bars":
        orient = opts.get("orientation", "vertical")
        opts["orientation"] = (
            orient if orient in ("vertical", "horizontal") else "vertical"
        )
        scale_mode = opts.get("scaleMode", "auto")
        opts["scaleMode"] = (
            scale_mode
            if scale_mode in ("auto", "fixed", "per-channel")
            else "auto"
        )
        if opts["scaleMode"] == "fixed":
            lo = parse_numeric(opts.get("min"))
            hi = parse_numeric(opts.get("max"))
            if lo is None or hi is None or hi <= lo:
                lo, hi = 0.0, 50.0
            opts["min"] = lo
            opts["max"] = hi
        else:
            opts.pop("min", None)
            opts.pop("max", None)
    elif widget_type == "timers":
        opts["ranges"] = [
            item.to_dict() for item in sanitize_timer_ranges(opts.get("ranges"))
        ]
    elif widget_type == "road_dyno":
        from tools.can_dashboard.road_dyno import VehicleDynoProfile

        preset = str(opts.get("preset", "") or "").strip().lower()
        clean = VehicleDynoProfile.from_dict(opts).to_dict()
        if preset:
            clean["preset"] = preset
        opts.update(clean)
    elif widget_type == "table":
        for flag in ("paired", "extrema", "mean", "history"):
            if flag in opts:
                opts[flag] = bool(opts[flag])
    elif widget_type == "plot":
        raw_panes = opts.get("panes")
        if raw_panes is not None:
            if isinstance(raw_panes, list):
                clean_panes = [
                    [item for item in pane if isinstance(item, str) and item]
                    for pane in raw_panes
                    if isinstance(pane, list)
                ]
                clean_panes = [pane for pane in clean_panes if pane]
                if clean_panes:
                    opts["panes"] = clean_panes
                else:
                    opts.pop("panes", None)
            else:
                opts.pop("panes", None)
    elif widget_type == "note":
        opts["markdown"] = str(opts.get("markdown", ""))
        raw_imgs = opts.get("images")
        clean_imgs: list[dict[str, str]] = []
        if isinstance(raw_imgs, list):
            for item in raw_imgs[:24]:
                if not isinstance(item, Mapping):
                    continue
                img_id = str(item.get("id", "")).strip()
                data_b64 = str(item.get("data_b64", "")).strip()
                if not img_id or not data_b64:
                    continue
                mime = str(item.get("mime", "image/png")).strip() or "image/png"
                if not mime.startswith("image/"):
                    mime = "image/png"
                name = str(item.get("name", img_id)).strip() or img_id
                clean_imgs.append(
                    {
                        "id": img_id,
                        "name": name,
                        "mime": mime,
                        "data_b64": data_b64,
                    }
                )
        opts["images"] = clean_imgs

    return opts


@dataclass(frozen=True)
class WidgetSpec:
    """One placed widget on a workbench tab."""

    id: str
    type: str
    title: str
    ids: tuple[str, ...]
    x: int
    y: int
    w: int
    h: int
    options: dict[str, Any] = field(default_factory=dict)

    @property
    def rect(self) -> GridRect:
        return GridRect(self.x, self.y, self.w, self.h)

    @property
    def alerts(self) -> tuple[AlertRule, ...]:
        return sanitize_alerts(self.options.get("alerts"))

    def with_rect(self, rect: GridRect) -> WidgetSpec:
        return WidgetSpec(
            id=self.id,
            type=self.type,
            title=self.title,
            ids=self.ids,
            x=rect.x,
            y=rect.y,
            w=rect.w,
            h=rect.h,
            options=copy.deepcopy(self.options),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "ids": list(self.ids),
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "options": copy.deepcopy(self.options),
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        registry: WidgetRegistry | None = None,
        allow_unknown_types: bool = False,
    ) -> WidgetSpec:
        if not isinstance(data, Mapping):
            raise ValueError("widget must be an object")
        reg = registry or default_widget_registry()
        widget_id = data.get("id")
        widget_type = data.get("type")
        title = data.get("title")
        ids = data.get("ids")
        x, y, w, h = data.get("x"), data.get("y"), data.get("w"), data.get("h")
        raw_options = data.get("options", {})
        if not isinstance(widget_id, str) or not _ID_RE.fullmatch(widget_id):
            raise ValueError(f"invalid widget id {widget_id!r}")
        if not isinstance(widget_type, str) or (
            not reg.has(widget_type)
            and not (allow_unknown_types and _WIDGET_TYPE_RE.fullmatch(widget_type))
        ):
            raise ValueError(f"unknown widget type {widget_type!r}")
        if not isinstance(title, str) or len(title) > 120:
            raise ValueError("widget title must be a string <= 120 chars")
        if not isinstance(ids, list) or not all(isinstance(k, str) and k for k in ids):
            raise ValueError("widget ids must be a list of non-empty strings")
        if not all(type(val) is int for val in (x, y, w, h)):
            raise ValueError("widget geometry must use integers")
        min_h = (
            1
            if (isinstance(raw_options, Mapping) and bool(raw_options.get("collapsed")))
            else MIN_LOAD_WIDGET_H
        )
        if (
            x < 0
            or y < 0
            or w < 1
            or h < min_h
            or x + w > GRID_MAX_COLS
            or y + h > GRID_MAX_ROWS
        ):
            raise ValueError(f"widget {widget_id!r} geometry out of bounds")
        if not isinstance(raw_options, Mapping):
            raise ValueError(f"widget {widget_id!r} options must be an object")
        return cls(
            id=widget_id,
            type=widget_type,
            title=title,
            ids=tuple(ids),
            x=x,
            y=y,
            w=w,
            h=h,
            options=sanitize_widget_options(widget_type, raw_options, registry=reg),
        )


@dataclass(frozen=True)
class TabSpec:
    """One workbench tab holding non-overlapping widgets."""

    id: str
    name: str
    widgets: tuple[WidgetSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "widgets": [widget.to_dict() for widget in self.widgets],
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        registry: WidgetRegistry | None = None,
        allow_unknown_types: bool = False,
    ) -> TabSpec:
        if not isinstance(data, Mapping):
            raise ValueError("tab must be an object")
        tab_id = data.get("id")
        name = data.get("name")
        raw_widgets = data.get("widgets")
        if not isinstance(tab_id, str) or not _ID_RE.fullmatch(tab_id):
            raise ValueError(f"invalid tab id {tab_id!r}")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64:
            raise ValueError("tab name must be 1..64 characters")
        if not isinstance(raw_widgets, list) or len(raw_widgets) > MAX_WIDGETS_PER_TAB:
            raise ValueError("tab widgets must be a list within the widget limit")
        widgets: list[WidgetSpec] = []
        seen_widget_ids: set[str] = set()
        for item in raw_widgets:
            widget = WidgetSpec.from_dict(
                item,
                registry=registry,
                allow_unknown_types=allow_unknown_types,
            )
            if widget.id in seen_widget_ids:
                raise ValueError(f"duplicate widget id {widget.id!r}")
            for existing in widgets:
                if existing.rect.overlaps(widget.rect):
                    raise ValueError(
                        f"widgets {existing.id!r} and {widget.id!r} overlap on tab {tab_id!r}"
                    )
            seen_widget_ids.add(widget.id)
            widgets.append(widget)
        return cls(id=tab_id, name=name.strip(), widgets=tuple(widgets))


@dataclass(frozen=True)
class Workspace:
    """Complete serializable workbench state (tabs, colors, and virtual channels)."""

    version: int = WORKSPACE_VERSION
    active_tab_id: str | None = None
    tabs: tuple[TabSpec, ...] = ()
    color_mode: str = "significant"
    colors: dict[str, str] = field(default_factory=dict)
    virtuals: tuple[VirtualParam, ...] = ()

    @property
    def is_empty(self) -> bool:
        return len(self.tabs) == 0

    @property
    def active_tab(self) -> TabSpec | None:
        if not self.tabs:
            return None
        for tab in self.tabs:
            if tab.id == self.active_tab_id:
                return tab
        return self.tabs[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "active": self.active_tab_id,
            "tabs": [tab.to_dict() for tab in self.tabs],
            "colorMode": self.color_mode,
            "colors": dict(self.colors),
            "virtuals": [param.to_dict() for param in self.virtuals],
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent) + "\n"

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        registry: WidgetRegistry | None = None,
        allow_unknown_types: bool = False,
    ) -> Workspace:
        if not isinstance(data, Mapping):
            raise ValueError("workspace must be an object")
        version = data.get("version")
        if version != WORKSPACE_VERSION:
            raise ValueError(f"unsupported workspace version {version!r}")
        raw_tabs = data.get("tabs")
        if not isinstance(raw_tabs, list) or len(raw_tabs) > MAX_TABS:
            raise ValueError("workspace tabs must be a list within the tab limit")

        color_mode = data.get("colorMode", "significant")
        if color_mode not in COLOR_MODES:
            raise ValueError(f"unknown color mode {color_mode!r}")

        raw_colors = data.get("colors", {})
        if not isinstance(raw_colors, Mapping):
            raise ValueError("workspace colors must be an object")
        colors: dict[str, str] = {}
        for key, spec in raw_colors.items():
            if not isinstance(key, str) or not key or len(key) > 120:
                raise ValueError(f"invalid color channel key {key!r}")
            if not is_valid_color_spec(spec):
                raise ValueError(f"invalid color spec {spec!r} for {key!r}")
            normalized = normalize_color_spec(spec)
            if normalized is not None:
                colors[key] = normalized

        raw_virtuals = data.get("virtuals", [])
        if not isinstance(raw_virtuals, list) or len(raw_virtuals) > MAX_VIRTUAL_PARAMS:
            raise ValueError("workspace virtuals must be a list within limit")
        virtuals: list[VirtualParam] = []
        seen_vp_names: set[str] = set()
        seen_vp_keys: set[str] = set()
        for item in raw_virtuals:
            param = VirtualParam.from_dict(item)
            if param.name in seen_vp_names or param.key in seen_vp_keys:
                raise ValueError(f"duplicate virtual parameter {param.name!r}")
            seen_vp_names.add(param.name)
            seen_vp_keys.add(param.key)
            virtuals.append(param)

        tabs: list[TabSpec] = []
        seen_ids: set[str] = set()
        for raw_tab in raw_tabs:
            tab = TabSpec.from_dict(
                raw_tab,
                registry=registry,
                allow_unknown_types=allow_unknown_types,
            )
            if tab.id in seen_ids:
                raise ValueError(f"duplicate tab id {tab.id!r}")
            seen_ids.add(tab.id)
            for widget in tab.widgets:
                if widget.id in seen_ids:
                    raise ValueError(f"duplicate id {widget.id!r} across workspace")
                seen_ids.add(widget.id)
            tabs.append(tab)

        raw_active = data.get("active")
        if not tabs:
            if raw_active is not None:
                raise ValueError("empty workspace must have active=None")
            active_tab_id = None
        else:
            tab_ids = {tab.id for tab in tabs}
            if raw_active not in tab_ids:
                raise ValueError(
                    f"active tab {raw_active!r} does not match any workspace tab"
                )
            active_tab_id = raw_active

        return cls(
            version=WORKSPACE_VERSION,
            active_tab_id=active_tab_id,
            tabs=tuple(tabs),
            color_mode=color_mode,
            colors=colors,
            virtuals=tuple(virtuals),
        )

    @classmethod
    def from_json(
        cls,
        text: str,
        *,
        registry: WidgetRegistry | None = None,
    ) -> Workspace:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid workspace JSON: {error}") from error
        return cls.from_dict(data, registry=registry)


@dataclass(frozen=True)
class SessionPreset:
    """Named reusable workspace snapshot."""

    id: str
    name: str
    workspace: Workspace
    builtin: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "workspace": self.workspace.to_dict(),
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        registry: WidgetRegistry | None = None,
        allow_unknown_types: bool = False,
    ) -> SessionPreset:
        if not isinstance(data, Mapping):
            raise ValueError("preset must be an object")
        preset_id = data.get("id")
        name = data.get("name")
        raw_desc = data.get("description", "")
        raw_workspace = data.get("workspace")
        if not isinstance(preset_id, str) or not _ID_RE.fullmatch(preset_id):
            raise ValueError(f"invalid preset id {preset_id!r}")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64:
            raise ValueError("preset name must be 1..64 characters")
        if not isinstance(raw_desc, str) or len(raw_desc) > 256:
            raise ValueError("preset description must be <= 256 characters")
        ws = Workspace.from_dict(
            raw_workspace,
            registry=registry,
            allow_unknown_types=allow_unknown_types,
        )
        return cls(
            id=preset_id,
            name=name.strip(),
            workspace=ws,
            builtin=False,
            description=raw_desc.strip(),
        )


# ---------- Plot pane grouping helpers ----------


def group_ids_by_unit(
    ids: Iterable[str], catalog: ChannelCatalog
) -> list[list[str]]:
    """Group channel keys into separate plot panes by display unit."""
    by_unit: dict[str, list[str]] = {}
    for key in ids:
        unit = catalog.unit_for(key)
        by_unit.setdefault(unit, []).append(key)
    return list(by_unit.values())


def resolve_plot_panes(
    widget: WidgetSpec, catalog: ChannelCatalog
) -> list[list[str]]:
    """Resolve effective plot panes, assigning any unlisted channels by unit."""
    ids = list(widget.ids)
    if not ids:
        return []
    allowed = set(ids)
    raw_panes = widget.options.get("panes")
    if isinstance(raw_panes, list) and raw_panes:
        placed: set[str] = set()
        panes: list[list[str]] = []
        for raw in raw_panes:
            if not isinstance(raw, list):
                continue
            clean: list[str] = []
            for key in raw:
                if key in allowed and key not in placed:
                    placed.add(key)
                    clean.append(key)
            if clean:
                panes.append(clean)
        for key in ids:
            if key in placed:
                continue
            unit = catalog.unit_for(key)
            target = next(
                (
                    pane
                    for pane in panes
                    if all(catalog.unit_for(pid) == unit for pid in pane)
                ),
                None,
            )
            if target is not None:
                target.append(key)
            else:
                panes.append([key])
        return panes
    return group_ids_by_unit(ids, catalog)


# ---------- Pure 28..112 grid collision, resize, move, and swap solvers ----------


def grid_cols_for(
    widgets: Iterable[WidgetSpec | GridRect],
    *,
    min_cols: int = GRID_COLS,
) -> int:
    """Return active column count in GRID_COLS..GRID_MAX_COLS covering all widgets."""
    max_col = min_cols
    for item in widgets:
        max_col = max(max_col, item.x + item.w)
    return min(GRID_MAX_COLS, max(GRID_COLS, max_col))


def find_free_rect(
    widgets: Iterable[WidgetSpec],
    w: int,
    h: int,
    *,
    start: tuple[int, int] | None = None,
    max_cols: int = GRID_COLS,
    max_rows: int = GRID_MAX_ROWS,
) -> GridRect | None:
    """Find the first non-overlapping rectangle for a widget of size (w, h)."""
    if w < 1 or h < 1 or w > GRID_MAX_COLS or h > max_rows:
        return None
    existing = [item.rect for item in widgets]

    def fits(candidate: GridRect, limit_x: int) -> bool:
        if not candidate.in_bounds(max_cols=limit_x, max_rows=max_rows):
            return False
        return not any(other.overlaps(candidate) for other in existing)

    if start is not None:
        sx, sy = start
        cand = GridRect(sx, sy, w, h)
        if fits(cand, GRID_MAX_COLS):
            return cand

    scan_cols = min(GRID_MAX_COLS, max(max_cols, w))
    for y in range(0, max_rows - h + 1):
        for x in range(0, scan_cols - w + 1):
            cand = GridRect(x, y, w, h)
            if fits(cand, scan_cols):
                return cand
    return None


def _rects_valid_and_disjoint(rects: Mapping[str, GridRect]) -> bool:
    values = list(rects.values())
    for rect in values:
        if not rect.in_bounds(max_cols=GRID_MAX_COLS, max_rows=GRID_MAX_ROWS):
            return False
    for i in range(len(values)):
        for j in range(i + 1, len(values)):
            if values[i].overlaps(values[j]):
                return False
    return True


def resolve_downward_collisions(
    rects: dict[str, GridRect],
    locked_ids: set[str] | frozenset[str],
    widgets: Iterable[WidgetSpec],
    initial_rects: Mapping[str, GridRect],
) -> bool:
    """Push overlapping unlocked widgets downward until disjoint or out of bounds."""
    order = sorted(
        widgets,
        key=lambda item: (initial_rects[item.id].y, initial_rects[item.id].x),
    )
    for _pass in range(len(order) + 3):
        moved = False
        for i, a in enumerate(order):
            ra = rects[a.id]
            ia = initial_rects[a.id]
            for j, b in enumerate(order):
                if i == j or b.id in locked_ids:
                    continue
                rb = rects[b.id]
                if not ra.overlaps(rb):
                    continue
                ib = initial_rects[b.id]
                a_stays_above = (
                    a.id in locked_ids
                    or ia.y < ib.y
                    or (ia.y == ib.y and ia.x < ib.x)
                )
                if a_stays_above:
                    next_y = ra.y + ra.h
                    if next_y > rb.y:
                        rects[b.id] = GridRect(rb.x, next_y, rb.w, rb.h)
                        moved = True
        if not moved:
            break
    return _rects_valid_and_disjoint(rects)


def resolve_rightward_collisions(
    rects: dict[str, GridRect],
    locked_ids: set[str] | frozenset[str],
    widgets: Iterable[WidgetSpec],
    initial_rects: Mapping[str, GridRect],
) -> bool:
    """Push overlapping unlocked widgets rightward up to GRID_MAX_COLS."""
    by_x = sorted(
        widgets,
        key=lambda item: (initial_rects[item.id].x, initial_rects[item.id].y),
    )
    for _pass in range(len(by_x) + 3):
        moved = False
        for i, a in enumerate(by_x):
            ra = rects[a.id]
            ia = initial_rects[a.id]
            for j, b in enumerate(by_x):
                if i == j or b.id in locked_ids:
                    continue
                rb = rects[b.id]
                if not ra.overlaps(rb):
                    continue
                ib = initial_rects[b.id]
                a_stays_left = (
                    a.id in locked_ids
                    or ia.x < ib.x
                    or (ia.x == ib.x and ia.y < ib.y)
                )
                if a_stays_left:
                    next_x = ra.x + ra.w
                    if next_x > rb.x:
                        rects[b.id] = GridRect(next_x, rb.y, rb.w, rb.h)
                        moved = True
        if not moved:
            break
    return _rects_valid_and_disjoint(rects)


def compute_resize_layout(
    widget: WidgetSpec,
    target_w: int,
    target_h: int,
    initial_rects: Mapping[str, GridRect],
    widgets: Iterable[WidgetSpec],
    *,
    registry: WidgetRegistry | None = None,
) -> dict[str, GridRect] | None:
    """Compute overlap-free layout after resizing ``widget`` to (target_w, target_h).

    Phase 1 resolves horizontal growth (push-right into up to 112 cols) or
    horizontal shrink (pull-left snap-back of adjacent right neighbors).
    Phase 2 resolves vertical shrink (pull-up snap-back of adjacent lower
    neighbors) and downward collision push.
    """
    tab_widgets = list(widgets)
    orig = initial_rects[widget.id]
    reg = registry or default_widget_registry()
    min_self_w = reg.min_width(widget.type, orig.w)
    min_self_h = (
        1
        if bool(widget.options.get("collapsed"))
        else reg.min_height(widget.type, orig.h)
    )
    new_w = min(GRID_MAX_COLS - orig.x, max(min_self_w, target_w))
    new_h = min(GRID_MAX_ROWS - orig.y, max(min_self_h, target_h))

    rects: dict[str, GridRect] = dict(initial_rects)
    rects[widget.id] = GridRect(orig.x, orig.y, new_w, orig.h)

    # Phase 1: Horizontal push-right or pull-left snap-back.
    if new_w > orig.w:
        if not resolve_rightward_collisions(
            rects, {widget.id}, tab_widgets, initial_rects
        ):
            return None
    elif new_w < orig.w:
        shrink_dx = orig.w - new_w
        sorted_x = sorted(
            (item for item in tab_widgets if item.id != widget.id),
            key=lambda item: (initial_rects[item.id].x, initial_rects[item.id].y),
        )
        pulled_x = {widget.id}
        for item in sorted_x:
            o = initial_rects[item.id]
            if o.x < orig.x + orig.w:
                continue
            touches_pulled = any(
                o.y < initial_rects[pid].bottom
                and initial_rects[pid].y < o.bottom
                and o.x == initial_rects[pid].right
                for pid in pulled_x
            )
            if not touches_pulled:
                continue
            max_left_x = 0
            for other in tab_widgets:
                if other.id == item.id:
                    continue
                ro = rects[other.id]
                if ro.y < o.bottom and o.y < ro.bottom and ro.right <= o.x:
                    max_left_x = max(max_left_x, ro.right)
            next_x = max(max_left_x, o.x - shrink_dx)
            if next_x < o.x:
                cand = GridRect(next_x, o.y, o.w, o.h)
                if not any(
                    other.id != item.id and cand.overlaps(rects[other.id])
                    for other in tab_widgets
                ):
                    rects[item.id] = cand
                    pulled_x.add(item.id)

    # Phase 2: Vertical height change with pull-up snap-back and downward push.
    cur_self = rects[widget.id]
    rects[widget.id] = GridRect(cur_self.x, cur_self.y, cur_self.w, new_h)

    if new_h < orig.h:
        shrink_dy = orig.h - new_h
        sorted_y = sorted(
            (item for item in tab_widgets if item.id != widget.id),
            key=lambda item: (initial_rects[item.id].y, initial_rects[item.id].x),
        )
        pulled_y = {widget.id}
        for item in sorted_y:
            o = initial_rects[item.id]
            if o.y < orig.y + orig.h:
                continue
            touches_pulled = any(
                o.x < initial_rects[pid].right
                and initial_rects[pid].x < o.right
                and o.y == initial_rects[pid].bottom
                for pid in pulled_y
            )
            if not touches_pulled:
                continue
            cur = rects[item.id]
            max_top_y = 0
            for other in tab_widgets:
                if other.id == item.id:
                    continue
                ro = rects[other.id]
                if ro.x < cur.right and cur.x < ro.right and ro.bottom <= cur.y:
                    max_top_y = max(max_top_y, ro.bottom)
            next_y = max(max_top_y, cur.y - shrink_dy)
            if next_y < cur.y:
                cand = GridRect(cur.x, next_y, cur.w, cur.h)
                if not any(
                    other.id != item.id and cand.overlaps(rects[other.id])
                    for other in tab_widgets
                ):
                    rects[item.id] = cand
                    pulled_y.add(item.id)

    if not resolve_downward_collisions(
        rects, {widget.id}, tab_widgets, initial_rects
    ):
        return None
    return rects


def compute_move_layout(
    widget: WidgetSpec,
    target_x: int,
    target_y: int,
    initial_rects: Mapping[str, GridRect],
    widgets: Iterable[WidgetSpec],
) -> dict[str, GridRect] | None:
    """Compute overlap-free layout after moving ``widget`` to (target_x, target_y)."""
    tab_widgets = list(widgets)
    orig = initial_rects[widget.id]
    nx = max(0, min(GRID_MAX_COLS - orig.w, target_x))
    ny = max(0, min(GRID_MAX_ROWS - orig.h, target_y))
    rects: dict[str, GridRect] = dict(initial_rects)
    rects[widget.id] = GridRect(nx, ny, orig.w, orig.h)
    if not resolve_downward_collisions(
        rects, {widget.id}, tab_widgets, initial_rects
    ):
        return None
    return rects


def compute_swap_layout(
    widget: WidgetSpec,
    target: WidgetSpec,
    initial_rects: Mapping[str, GridRect],
    widgets: Iterable[WidgetSpec],
) -> dict[str, GridRect] | None:
    """Compute overlap-free layout swapping ``widget`` and ``target``."""
    if widget.id == target.id:
        return dict(initial_rects)
    tab_widgets = list(widgets)
    ow = initial_rects[widget.id]
    ot = initial_rects[target.id]
    rects: dict[str, GridRect] = dict(initial_rects)

    # 1. Same vertical band and touching horizontally.
    if (
        ow.y == ot.y
        and ow.h == ot.h
        and (ow.right == ot.x or ot.right == ow.x)
    ):
        if ow.x < ot.x:
            rects[target.id] = GridRect(ow.x, ot.y, ot.w, ot.h)
            rects[widget.id] = GridRect(ow.x + ot.w, ow.y, ow.w, ow.h)
        else:
            rects[widget.id] = GridRect(ot.x, ow.y, ow.w, ow.h)
            rects[target.id] = GridRect(ot.x + ow.w, ot.y, ot.w, ot.h)
        return rects if _rects_valid_and_disjoint(rects) else None

    # 2. Same column band and touching vertically.
    if (
        ow.x == ot.x
        and ow.w == ot.w
        and (ow.bottom == ot.y or ot.bottom == ow.y)
    ):
        if ow.y < ot.y:
            rects[target.id] = GridRect(ot.x, ow.y, ot.w, ot.h)
            rects[widget.id] = GridRect(ow.x, ow.y + ot.h, ow.w, ow.h)
        else:
            rects[widget.id] = GridRect(ow.x, ot.y, ow.w, ow.h)
            rects[target.id] = GridRect(ot.x, ot.y + ow.h, ot.w, ot.h)
        return rects if _rects_valid_and_disjoint(rects) else None

    # 3. Identical dimensions -> direct coordinate exchange.
    if ow.w == ot.w and ow.h == ot.h:
        rects[widget.id] = GridRect(ot.x, ot.y, ow.w, ow.h)
        rects[target.id] = GridRect(ow.x, ow.y, ot.w, ot.h)
        return rects if _rects_valid_and_disjoint(rects) else None

    # 4. General swap clamped to grid with downward collision resolution.
    new_w = GridRect(min(GRID_MAX_COLS - ow.w, ot.x), ot.y, ow.w, ow.h)
    new_t = GridRect(min(GRID_MAX_COLS - ot.w, ow.x), ow.y, ot.w, ot.h)
    if new_w.overlaps(new_t):
        if new_w.y <= new_t.y:
            new_t = GridRect(new_t.x, new_w.bottom, new_t.w, new_t.h)
        else:
            new_w = GridRect(new_w.x, new_t.bottom, new_w.w, new_w.h)
    rects[widget.id] = new_w
    rects[target.id] = new_t

    attempt = dict(rects)
    if resolve_downward_collisions(
        attempt, {widget.id, target.id}, tab_widgets, initial_rects
    ):
        return attempt

    fallback = dict(rects)
    if resolve_downward_collisions(
        fallback, {widget.id}, tab_widgets, initial_rects
    ):
        return fallback
    return None


def neutral_default_workspace() -> Workspace:
    """Return a clean, protocol-agnostic single-tab workspace with zero vendor assumptions."""
    tab = TabSpec(id="tab-overview", name="Overview", widgets=())
    return Workspace(
        version=WORKSPACE_VERSION,
        active_tab_id=tab.id,
        tabs=(tab,),
        color_mode="significant",
        colors={},
        virtuals=(),
    )
