"""Toolkit-free extension registries for workbench widgets, docks, and menus.

Built-in telemetry widgets and future extension modules (such as an offline
ROM calibration editor) register their widget types, side docks, and menu
contributions through these contracts without coupling core workbench modules
to extension-specific concepts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

WidgetCategory = Literal["telemetry", "calibration", "custom"]
DockSide = Literal["left", "right", "bottom"]


@dataclass(frozen=True)
class WidgetTypeSpec:
    """Declarative specification of one workbench widget type."""

    type_id: str
    label: str
    category: WidgetCategory = "telemetry"
    default_w: int = 4
    default_h: int = 3
    min_w: int = 4
    min_h: int = 3
    max_channels: int | None = None
    requires_channels: bool = True
    supports_alerts: bool = True
    compact: bool = False
    default_options_factory: Callable[[], dict[str, Any]] | None = None
    validate_options: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    factory: Callable[..., Any] | None = None

    def default_options(self) -> dict[str, Any]:
        if self.default_options_factory is None:
            return {}
        return dict(self.default_options_factory())


class WidgetRegistry:
    """Registry of available workbench widget types."""

    def __init__(self, specs: tuple[WidgetTypeSpec, ...] = ()) -> None:
        self._specs: dict[str, WidgetTypeSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: WidgetTypeSpec, *, replace: bool = False) -> None:
        if not isinstance(spec.type_id, str) or not spec.type_id.strip():
            raise ValueError("widget type_id must be a non-empty string")
        if spec.min_w < 1 or spec.min_h < 1:
            raise ValueError(f"widget {spec.type_id!r} minimum size must be >= 1")
        if spec.default_w < spec.min_w or spec.default_h < spec.min_h:
            raise ValueError(
                f"widget {spec.type_id!r} default size cannot be below min size"
            )
        if spec.type_id in self._specs and not replace:
            raise ValueError(f"widget type {spec.type_id!r} is already registered")
        self._specs[spec.type_id] = spec

    def unregister(self, type_id: str) -> None:
        self._specs.pop(type_id, None)

    def get(self, type_id: str) -> WidgetTypeSpec | None:
        return self._specs.get(type_id)

    def require(self, type_id: str) -> WidgetTypeSpec:
        spec = self._specs.get(type_id)
        if spec is None:
            raise KeyError(f"unknown widget type {type_id!r}")
        return spec

    def has(self, type_id: str) -> bool:
        return type_id in self._specs

    def all(self) -> tuple[WidgetTypeSpec, ...]:
        return tuple(self._specs.values())

    def by_category(self, category: WidgetCategory) -> tuple[WidgetTypeSpec, ...]:
        return tuple(spec for spec in self._specs.values() if spec.category == category)

    def type_ids(self) -> frozenset[str]:
        return frozenset(self._specs)

    def min_width(self, type_id: str, orig_w: int | None = None) -> int:
        spec = self._specs.get(type_id)
        base = spec.min_w if spec is not None else 4
        return min(base, orig_w) if orig_w is not None else base

    def min_height(self, type_id: str, orig_h: int | None = None) -> int:
        spec = self._specs.get(type_id)
        base = spec.min_h if spec is not None else 3
        return min(base, orig_h) if orig_h is not None else base

    def copy(self) -> WidgetRegistry:
        return WidgetRegistry(self.all())


@dataclass(frozen=True)
class DockSpec:
    """Declarative specification of one workbench side dock panel."""

    dock_id: str
    title: str
    side: DockSide = "left"
    default_width: int = 244
    min_width: int = 180
    max_width: int = 580
    shortcut: str = ""
    exclusive_group: str = "left_dock"
    order: int = 100
    factory: Callable[..., Any] | None = None


class DockRegistry:
    """Registry of workbench side dock panels."""

    def __init__(self, specs: tuple[DockSpec, ...] = ()) -> None:
        self._specs: dict[str, DockSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: DockSpec, *, replace: bool = False) -> None:
        if not isinstance(spec.dock_id, str) or not spec.dock_id.strip():
            raise ValueError("dock_id must be a non-empty string")
        if spec.min_width <= 0 or spec.max_width < spec.min_width:
            raise ValueError(f"dock {spec.dock_id!r} width bounds are invalid")
        if not spec.min_width <= spec.default_width <= spec.max_width:
            raise ValueError(
                f"dock {spec.dock_id!r} default_width must lie within min..max"
            )
        if spec.dock_id in self._specs and not replace:
            raise ValueError(f"dock {spec.dock_id!r} is already registered")
        self._specs[spec.dock_id] = spec

    def unregister(self, dock_id: str) -> None:
        self._specs.pop(dock_id, None)

    def get(self, dock_id: str) -> DockSpec | None:
        return self._specs.get(dock_id)

    def has(self, dock_id: str) -> bool:
        return dock_id in self._specs

    def all(self, side: DockSide | None = None) -> tuple[DockSpec, ...]:
        items = [
            spec
            for spec in self._specs.values()
            if side is None or spec.side == side
        ]
        items.sort(key=lambda item: (item.order, item.dock_id))
        return tuple(items)

    def clamp_width(self, dock_id: str, width: int) -> int:
        spec = self._specs.get(dock_id)
        if spec is None:
            return max(180, min(580, int(width)))
        return max(spec.min_width, min(spec.max_width, int(width)))

    def copy(self) -> DockRegistry:
        return DockRegistry(self.all())


@dataclass(frozen=True)
class MenuItemSpec:
    """One declarative menu item contributed to a workbench menu."""

    item_id: str
    label: str
    action_id: str = ""
    shortcut: str = ""
    checkable: bool = False
    separator_before: bool = False
    order: int = 100
    enabled_when: Callable[[Any], bool] | None = None
    handler: Callable[..., Any] | None = None


@dataclass(frozen=True)
class MenuContribution:
    """One menu or menu-extension contribution."""

    menu_id: str
    title: str
    items: tuple[MenuItemSpec, ...] = ()
    order: int = 100
    parent_menu: str | None = None


class MenuRegistry:
    """Ordered registry that merges menu contributions by menu_id."""

    def __init__(
        self, contributions: tuple[MenuContribution, ...] = ()
    ) -> None:
        self._titles: dict[str, str] = {}
        self._orders: dict[str, int] = {}
        self._parents: dict[str, str | None] = {}
        self._items: dict[str, list[MenuItemSpec]] = {}
        for contribution in contributions:
            self.register(contribution)

    def register(self, contribution: MenuContribution) -> None:
        menu_id = contribution.menu_id
        if not isinstance(menu_id, str) or not menu_id.strip():
            raise ValueError("menu_id must be a non-empty string")
        norm_parent = (
            contribution.parent_menu.strip()
            if isinstance(contribution.parent_menu, str)
            else ""
        ) or None
        if menu_id not in self._titles:
            self._titles[menu_id] = contribution.title
            self._orders[menu_id] = contribution.order
            self._parents[menu_id] = norm_parent
            self._items[menu_id] = []
        else:
            self._orders[menu_id] = min(self._orders[menu_id], contribution.order)
            if norm_parent is not None and self._parents[menu_id] is None:
                self._parents[menu_id] = norm_parent
        existing_ids = {item.item_id for item in self._items[menu_id]}
        for item in contribution.items:
            if item.item_id in existing_ids:
                raise ValueError(
                    f"menu {menu_id!r} already has item {item.item_id!r}"
                )
            existing_ids.add(item.item_id)
            self._items[menu_id].append(item)

    def items_for(self, menu_id: str) -> tuple[MenuItemSpec, ...]:
        items = self._items.get(menu_id, ())
        return tuple(sorted(items, key=lambda item: (item.order, item.item_id)))

    def menus(self) -> tuple[MenuContribution, ...]:
        ordered_ids = sorted(
            self._titles,
            key=lambda menu_id: (self._orders[menu_id], menu_id),
        )
        return tuple(
            MenuContribution(
                menu_id=menu_id,
                title=self._titles[menu_id],
                items=self.items_for(menu_id),
                order=self._orders[menu_id],
                parent_menu=self._parents[menu_id],
            )
            for menu_id in ordered_ids
        )


BUILTIN_WIDGET_SPECS: tuple[WidgetTypeSpec, ...] = (
    WidgetTypeSpec(
        type_id="instrument",
        label="Number",
        category="telemetry",
        default_w=4,
        default_h=3,
        min_w=3,
        min_h=3,
        max_channels=1,
        requires_channels=True,
        supports_alerts=True,
        compact=True,
        default_options_factory=lambda: {"face": "history"},
    ),
    WidgetTypeSpec(
        type_id="scale",
        label="Scale",
        category="telemetry",
        default_w=4,
        default_h=3,
        min_w=3,
        min_h=3,
        max_channels=1,
        requires_channels=True,
        supports_alerts=True,
        compact=True,
        default_options_factory=lambda: {"face": "scale"},
    ),
    WidgetTypeSpec(
        type_id="plot",
        label="Time plot",
        category="telemetry",
        default_w=14,
        default_h=9,
        min_w=4,
        min_h=3,
        max_channels=None,
        requires_channels=True,
        supports_alerts=True,
        compact=False,
    ),
    WidgetTypeSpec(
        type_id="table",
        label="Channel table",
        category="telemetry",
        default_w=7,
        default_h=9,
        min_w=4,
        min_h=3,
        max_channels=None,
        requires_channels=True,
        supports_alerts=True,
        compact=False,
    ),
    WidgetTypeSpec(
        type_id="bars",
        label="Combined bars",
        category="telemetry",
        default_w=7,
        default_h=6,
        min_w=4,
        min_h=3,
        max_channels=None,
        requires_channels=True,
        supports_alerts=True,
        compact=False,
        default_options_factory=lambda: {
            "orientation": "vertical",
            "scaleMode": "auto",
        },
    ),
    WidgetTypeSpec(
        type_id="timers",
        label="Accel timers",
        category="telemetry",
        default_w=10,
        default_h=5,
        min_w=4,
        min_h=3,
        max_channels=1,
        requires_channels=False,
        supports_alerts=False,
        compact=False,
        default_options_factory=lambda: {
            "ranges": [{"from": 0.0, "to": 100.0}, {"from": 100.0, "to": 200.0}]
        },
    ),
    WidgetTypeSpec(
        type_id="road_dyno",
        label="Road Dyno",
        category="telemetry",
        default_w=14,
        default_h=9,
        min_w=8,
        min_h=6,
        max_channels=0,
        requires_channels=False,
        supports_alerts=False,
        compact=False,
        default_options_factory=lambda: {"preset": "vq25hr_v36_5at"},
    ),
    WidgetTypeSpec(
        type_id="note",
        label="Note",
        category="custom",
        default_w=8,
        default_h=8,
        min_w=4,
        min_h=3,
        max_channels=0,
        requires_channels=False,
        supports_alerts=False,
        compact=False,
        default_options_factory=lambda: {"markdown": "", "images": []},
    ),
)

BUILTIN_DOCK_SPECS: tuple[DockSpec, ...] = (
    DockSpec(
        dock_id="channels",
        title="Channels",
        side="right",
        default_width=244,
        min_width=180,
        max_width=580,
        shortcut="Alt+C",
        exclusive_group="right_dock",
        order=10,
    ),
)


def default_widget_registry() -> WidgetRegistry:
    """Return a fresh registry populated with the built-in telemetry widgets."""
    return WidgetRegistry(BUILTIN_WIDGET_SPECS)


def default_dock_registry() -> DockRegistry:
    """Return a fresh registry populated with the built-in workbench docks."""
    return DockRegistry(BUILTIN_DOCK_SPECS)
