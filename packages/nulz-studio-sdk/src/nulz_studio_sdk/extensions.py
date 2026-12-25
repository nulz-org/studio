"""Toolkit-free extension registries for workbench widgets, docks, and menus.

Built-in telemetry widgets and extension modules register their widget types,
side docks, toolbar items, status pills, settings sections, and menu
contributions through these contracts without coupling core workbench modules
to extension-specific concepts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Callable

WidgetCategory = Literal["telemetry", "calibration", "custom"]
DockSide = Literal["left", "right", "bottom"]
ToolBarLocation = Literal["topbar", "tabbar"]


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
            raise ValueError(f"widget {spec.type_id!r} default size cannot be below min size")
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
            raise ValueError(f"dock {spec.dock_id!r} default_width must lie within min..max")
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
        items = [spec for spec in self._specs.values() if side is None or spec.side == side]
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

    def __init__(self, contributions: tuple[MenuContribution, ...] = ()) -> None:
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
            contribution.parent_menu.strip() if isinstance(contribution.parent_menu, str) else ""
        ) or None
        existing_ids = {item.item_id for item in self._items.get(menu_id, ())}
        seen_new: set[str] = set()
        for item in contribution.items:
            if not isinstance(item.item_id, str) or not item.item_id.strip():
                raise ValueError(f"menu {menu_id!r} item_id must be a non-empty string")
            if item.item_id in existing_ids or item.item_id in seen_new:
                raise ValueError(f"menu {menu_id!r} already has item {item.item_id!r}")
            seen_new.add(item.item_id)
        if menu_id not in self._titles:
            self._titles[menu_id] = contribution.title
            self._orders[menu_id] = contribution.order
            self._parents[menu_id] = norm_parent
            self._items[menu_id] = []
        else:
            self._orders[menu_id] = min(self._orders[menu_id], contribution.order)
            if norm_parent is not None and self._parents[menu_id] is None:
                self._parents[menu_id] = norm_parent
        self._items[menu_id].extend(contribution.items)

    def unregister_item(self, menu_id: str, item_id: str) -> None:
        items = self._items.get(menu_id)
        if items is None:
            return
        self._items[menu_id] = [item for item in items if item.item_id != item_id]
        if not self._items[menu_id]:
            self._items.pop(menu_id, None)
            self._titles.pop(menu_id, None)
            self._orders.pop(menu_id, None)
            self._parents.pop(menu_id, None)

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
        default_options_factory=lambda: {"preset": "generic_sedan"},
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
        side="left",
        default_width=244,
        min_width=180,
        max_width=580,
        shortcut="Alt+C",
        order=20,
    ),
)


def default_widget_registry() -> WidgetRegistry:
    """Return a fresh registry populated with the built-in telemetry widgets."""
    return WidgetRegistry(BUILTIN_WIDGET_SPECS)


def default_dock_registry() -> DockRegistry:
    """Return a fresh registry populated with the built-in workbench docks."""
    return DockRegistry(BUILTIN_DOCK_SPECS)


@dataclass(frozen=True)
class ToolBarItemSpec:
    """Declarative toolbar or tab-bar action button contributed by a plugin."""

    item_id: str
    label: str
    location: ToolBarLocation = "tabbar"
    tooltip: str = ""
    order: int = 100
    prepend: bool = False
    factory: Callable[..., Any] | None = None


class ToolBarRegistry:
    """Ordered registry of plugin-contributed toolbar and tab-bar items."""

    def __init__(self, specs: tuple[ToolBarItemSpec, ...] = ()) -> None:
        self._specs: dict[str, ToolBarItemSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolBarItemSpec, *, replace: bool = False) -> None:
        if not isinstance(spec.item_id, str) or not spec.item_id.strip():
            raise ValueError("toolbar item_id must be a non-empty string")
        if spec.item_id in self._specs and not replace:
            raise ValueError(f"toolbar item {spec.item_id!r} is already registered")
        self._specs[spec.item_id] = spec

    def unregister(self, item_id: str) -> None:
        self._specs.pop(item_id, None)

    def get(self, item_id: str) -> ToolBarItemSpec | None:
        return self._specs.get(item_id)

    def has(self, item_id: str) -> bool:
        return item_id in self._specs

    def all(self, location: ToolBarLocation | None = None) -> tuple[ToolBarItemSpec, ...]:
        items = [
            spec for spec in self._specs.values() if location is None or spec.location == location
        ]
        items.sort(key=lambda item: (item.order, item.item_id))
        return tuple(items)


@dataclass(frozen=True)
class StatusPillSpec:
    """Declarative top-bar status pill contributed by a plugin."""

    pill_id: str
    label: str
    tooltip: str = ""
    order: int = 100
    factory: Callable[..., Any] | None = None


class StatusPillRegistry:
    """Ordered registry of plugin-contributed top-bar status pills."""

    def __init__(self, specs: tuple[StatusPillSpec, ...] = ()) -> None:
        self._specs: dict[str, StatusPillSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: StatusPillSpec, *, replace: bool = False) -> None:
        if not isinstance(spec.pill_id, str) or not spec.pill_id.strip():
            raise ValueError("status pill_id must be a non-empty string")
        if spec.pill_id in self._specs and not replace:
            raise ValueError(f"status pill {spec.pill_id!r} is already registered")
        self._specs[spec.pill_id] = spec

    def unregister(self, pill_id: str) -> None:
        self._specs.pop(pill_id, None)

    def get(self, pill_id: str) -> StatusPillSpec | None:
        return self._specs.get(pill_id)

    def has(self, pill_id: str) -> bool:
        return pill_id in self._specs

    def all(self) -> tuple[StatusPillSpec, ...]:
        return tuple(sorted(self._specs.values(), key=lambda item: (item.order, item.pill_id)))


@dataclass(frozen=True)
class SettingsSectionSpec:
    """Declarative tab or section contributed to SettingsDialog by a plugin."""

    section_id: str
    title: str
    order: int = 100
    factory: Callable[..., Any] | None = None
    validate: Callable[[Any], None] | None = None
    on_apply: Callable[[Any], None] | None = None


class SettingsSectionRegistry:
    """Ordered registry of plugin-contributed Settings dialog sections."""

    def __init__(self, specs: tuple[SettingsSectionSpec, ...] = ()) -> None:
        self._specs: dict[str, SettingsSectionSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: SettingsSectionSpec, *, replace: bool = False) -> None:
        if not isinstance(spec.section_id, str) or not spec.section_id.strip():
            raise ValueError("settings section_id must be a non-empty string")
        if spec.section_id in self._specs and not replace:
            raise ValueError(f"settings section {spec.section_id!r} is already registered")
        self._specs[spec.section_id] = spec

    def unregister(self, section_id: str) -> None:
        self._specs.pop(section_id, None)

    def get(self, section_id: str) -> SettingsSectionSpec | None:
        return self._specs.get(section_id)

    def has(self, section_id: str) -> bool:
        return section_id in self._specs

    def all(self) -> tuple[SettingsSectionSpec, ...]:
        return tuple(sorted(self._specs.values(), key=lambda item: (item.order, item.section_id)))


__all__ = [
    "BUILTIN_DOCK_SPECS",
    "BUILTIN_WIDGET_SPECS",
    "DockRegistry",
    "DockSide",
    "DockSpec",
    "MenuContribution",
    "MenuItemSpec",
    "MenuRegistry",
    "SettingsSectionRegistry",
    "SettingsSectionSpec",
    "StatusPillRegistry",
    "StatusPillSpec",
    "ToolBarItemSpec",
    "ToolBarLocation",
    "ToolBarRegistry",
    "WidgetCategory",
    "WidgetRegistry",
    "WidgetTypeSpec",
    "default_dock_registry",
    "default_widget_registry",
]
