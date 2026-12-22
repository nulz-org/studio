"""Toolkit-free workbench layout model, JSON serialization, and 28..112 grid solvers."""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz._workspace_layout import (
    GRID_COLS,
    GRID_MAX_COLS,
    GRID_MAX_ROWS,
    MIN_LOAD_WIDGET_H,
    MIN_WIDGET_H,
    GridRect,
    _rects_valid_and_disjoint,
    compute_move_layout,
    compute_resize_layout,
    compute_swap_layout,
    find_free_rect,
    grid_cols_for,
    resolve_downward_collisions,
    resolve_rightward_collisions,
)
from nulz.channels import (
    COLOR_MODES,
    AlertRule,
    ChannelCatalog,
    is_valid_color_spec,
    normalize_color_spec,
    parse_numeric,
    sanitize_alert_mode,
    sanitize_alerts,
)
from nulz.extensions import (
    WidgetRegistry,
    default_widget_registry,
)
from nulz.road_dyno import VehicleDynoProfile
from nulz.virtuals import (
    MAX_VIRTUAL_PARAMS,
    VirtualParam,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

WORKSPACE_VERSION = 1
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
class TimerRange:
    """Speed interval [from_kph, to_kph] for an acceleration timer widget."""

    from_kph: float
    to_kph: float

    def to_dict(self) -> dict[str, float]:
        return {"from": self.from_kph, "to": self.to_kph}


def sanitize_timer_ranges(raw_list: object) -> tuple[TimerRange, ...]:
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
        if start is not None and stop is not None and start >= 0.0 and stop > start:
            cleaned.append(TimerRange(float(start), float(stop)))
    return tuple(cleaned) if cleaned else defaults


def _sanitize_bars_options(opts: dict[str, Any]) -> None:
    orient = opts.get("orientation", "vertical")
    opts["orientation"] = orient if orient in ("vertical", "horizontal") else "vertical"
    scale_mode = opts.get("scaleMode", "auto")
    opts["scaleMode"] = scale_mode if scale_mode in ("auto", "fixed", "per-channel") else "auto"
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


def _sanitize_plot_options(opts: dict[str, Any]) -> None:
    raw_panes = opts.get("panes")
    if raw_panes is None:
        return
    if not isinstance(raw_panes, list):
        opts.pop("panes", None)
        return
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


def _sanitize_note_options(opts: dict[str, Any]) -> None:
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
            clean_imgs.append({"id": img_id, "name": name, "mime": mime, "data_b64": data_b64})
    opts["images"] = clean_imgs


def _sanitize_table_options(opts: dict[str, Any]) -> None:
    for flag in ("paired", "extrema", "mean", "history"):
        if flag in opts:
            opts[flag] = bool(opts[flag])


def _sanitize_road_dyno_options(opts: dict[str, Any]) -> None:
    preset = str(opts.get("preset", "") or "").strip().lower()
    clean = VehicleDynoProfile.from_dict(opts).to_dict()
    if preset:
        clean["preset"] = preset
    opts.update(clean)


def _sanitize_timers_options(opts: dict[str, Any]) -> None:
    opts["ranges"] = [item.to_dict() for item in sanitize_timer_ranges(opts.get("ranges"))]


_TYPED_OPTION_SANITIZERS = {
    "bars": _sanitize_bars_options,
    "timers": _sanitize_timers_options,
    "road_dyno": _sanitize_road_dyno_options,
    "table": _sanitize_table_options,
    "plot": _sanitize_plot_options,
    "note": _sanitize_note_options,
}


def _sanitize_typed_widget_options(widget_type: str, opts: dict[str, Any]) -> None:
    if widget_type in ("instrument", "scale"):
        default_face = "scale" if widget_type == "scale" else "history"
        face = opts.get("face", default_face)
        opts["face"] = face if face in ("history", "scale") else default_face
        return
    handler = _TYPED_OPTION_SANITIZERS.get(widget_type)
    if handler is not None:
        handler(opts)


def sanitize_widget_options(
    widget_type: str,
    raw_options: object,
    *,
    registry: WidgetRegistry | None = None,
) -> dict[str, Any]:
    """Validate and normalize widget options for one widget type."""
    opts: dict[str, Any] = (
        copy.deepcopy(dict(raw_options)) if isinstance(raw_options, Mapping) else {}
    )

    spec = (registry or default_widget_registry()).get(widget_type)
    if spec is not None and spec.validate_options is not None:
        return spec.validate_options(opts)

    if "collapsed" in opts:
        opts["collapsed"] = bool(opts["collapsed"])
    if "expanded_h" in opts:
        raw_eh = parse_numeric(opts.get("expanded_h"))
        if raw_eh is not None and raw_eh >= MIN_LOAD_WIDGET_H:
            opts["expanded_h"] = max(MIN_LOAD_WIDGET_H, min(GRID_MAX_ROWS, round(raw_eh)))
        else:
            opts.pop("expanded_h", None)

    if "alerts" in opts:
        opts["alerts"] = [rule.to_dict() for rule in sanitize_alerts(opts["alerts"])]
    if "alert_mode" in opts:
        opts["alert_mode"] = sanitize_alert_mode(opts["alert_mode"])

    _sanitize_typed_widget_options(widget_type, opts)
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

    @property
    def alert_mode(self) -> str:
        return sanitize_alert_mode(self.options.get("alert_mode"))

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
        if not (type(x) is int and type(y) is int and type(w) is int and type(h) is int):
            raise ValueError("widget geometry must use integers")
        min_h = (
            1
            if (isinstance(raw_options, Mapping) and bool(raw_options.get("collapsed")))
            else MIN_LOAD_WIDGET_H
        )
        if x < 0 or y < 0 or w < 1 or h < min_h or x + w > GRID_MAX_COLS or y + h > GRID_MAX_ROWS:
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


def _parse_workspace_colors(raw_colors: object) -> dict[str, str]:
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
    return colors


def _parse_workspace_virtuals(raw_virtuals: object) -> tuple[VirtualParam, ...]:
    if not isinstance(raw_virtuals, list) or len(raw_virtuals) > MAX_VIRTUAL_PARAMS:
        raise ValueError("workspace virtuals must be a list within limit")
    virtuals: list[VirtualParam] = []
    seen_names: set[str] = set()
    seen_keys: set[str] = set()
    for item in raw_virtuals:
        param = VirtualParam.from_dict(item)
        if param.name in seen_names or param.key in seen_keys:
            raise ValueError(f"duplicate virtual parameter {param.name!r}")
        seen_names.add(param.name)
        seen_keys.add(param.key)
        virtuals.append(param)
    return tuple(virtuals)


def _parse_workspace_tabs(
    raw_tabs: object,
    *,
    registry: WidgetRegistry | None,
    allow_unknown_types: bool,
) -> tuple[TabSpec, ...]:
    if not isinstance(raw_tabs, list) or len(raw_tabs) > MAX_TABS:
        raise ValueError("workspace tabs must be a list within the tab limit")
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
    return tuple(tabs)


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
        color_mode = data.get("colorMode", "significant")
        if not isinstance(color_mode, str) or color_mode not in COLOR_MODES:
            raise ValueError(f"unknown color mode {color_mode!r}")

        colors = _parse_workspace_colors(data.get("colors", {}))
        virtuals = _parse_workspace_virtuals(data.get("virtuals", []))
        tabs = _parse_workspace_tabs(
            data.get("tabs"),
            registry=registry,
            allow_unknown_types=allow_unknown_types,
        )

        raw_active = data.get("active")
        if not tabs:
            if raw_active is not None:
                raise ValueError("empty workspace must have active=None")
            active_tab_id: str | None = None
        else:
            tab_ids = {tab.id for tab in tabs}
            if not isinstance(raw_active, str) or raw_active not in tab_ids:
                raise ValueError(f"active tab {raw_active!r} does not match any workspace tab")
            active_tab_id = raw_active

        return cls(
            version=WORKSPACE_VERSION,
            active_tab_id=active_tab_id,
            tabs=tabs,
            color_mode=color_mode,
            colors=colors,
            virtuals=virtuals,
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
        if not isinstance(raw_workspace, Mapping):
            raise ValueError("workspace must be an object")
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


def group_ids_by_unit(ids: Iterable[str], catalog: ChannelCatalog) -> list[list[str]]:
    """Group channel keys into separate plot panes by display unit."""
    by_unit: dict[str, list[str]] = {}
    for key in ids:
        unit = catalog.unit_for(key)
        by_unit.setdefault(unit, []).append(key)
    return list(by_unit.values())


def _extract_valid_panes(
    raw_panes: list[object],
    allowed: set[str],
) -> tuple[list[list[str]], set[str]]:
    placed: set[str] = set()
    panes: list[list[str]] = []
    for raw in raw_panes:
        if not isinstance(raw, list):
            continue
        clean: list[str] = []
        for key in raw:
            if isinstance(key, str) and key in allowed and key not in placed:
                placed.add(key)
                clean.append(key)
        if clean:
            panes.append(clean)
    return panes, placed


def resolve_plot_panes(widget: WidgetSpec, catalog: ChannelCatalog) -> list[list[str]]:
    """Resolve effective plot panes, assigning any unlisted channels by unit."""
    ids = list(widget.ids)
    if not ids:
        return []
    raw_panes = widget.options.get("panes")
    if isinstance(raw_panes, list) and raw_panes:
        panes, placed = _extract_valid_panes(raw_panes, set(ids))
        for key in ids:
            if key in placed:
                continue
            unit = catalog.unit_for(key)
            target = next(
                (pane for pane in panes if all(catalog.unit_for(pid) == unit for pid in pane)),
                None,
            )
            if target is not None:
                target.append(key)
            else:
                panes.append([key])
        return panes
    return group_ids_by_unit(ids, catalog)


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


__all__ = [
    "DEFAULT_TIMER_RANGES",
    "GRID_COLS",
    "GRID_MAX_COLS",
    "GRID_MAX_ROWS",
    "MAX_PRESETS",
    "MAX_TABS",
    "MAX_WIDGETS_PER_TAB",
    "MIN_LOAD_WIDGET_H",
    "MIN_WIDGET_H",
    "WORKSPACE_VERSION",
    "GridRect",
    "SessionPreset",
    "TabSpec",
    "TimerRange",
    "WidgetSpec",
    "Workspace",
    "_rects_valid_and_disjoint",
    "compute_move_layout",
    "compute_resize_layout",
    "compute_swap_layout",
    "find_free_rect",
    "grid_cols_for",
    "group_ids_by_unit",
    "neutral_default_workspace",
    "new_id",
    "resolve_downward_collisions",
    "resolve_plot_panes",
    "resolve_rightward_collisions",
    "sanitize_timer_ranges",
    "sanitize_widget_options",
]
