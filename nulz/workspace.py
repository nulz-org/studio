"""Toolkit-free workbench layout model, JSON serialization, and 28..112 grid solvers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz_studio_sdk.workspace import (
    DEFAULT_TIMER_RANGES,
    GRID_COLS,
    GRID_MAX_COLS,
    GRID_MAX_ROWS,
    MAX_PRESETS,
    MAX_TABS,
    MAX_WIDGETS_PER_TAB,
    MIN_LOAD_WIDGET_H,
    MIN_WIDGET_H,
    WORKSPACE_VERSION,
    GridRect,
    SessionPreset,
    TabSpec,
    TimerRange,
    WidgetSpec,
    Workspace,
    neutral_default_workspace,
    new_id,
    sanitize_timer_ranges,
    sanitize_widget_options,
)

from nulz._workspace_layout import (
    _rects_valid_and_disjoint,
    compute_move_layout,
    compute_resize_layout,
    compute_swap_layout,
    find_free_rect,
    grid_cols_for,
    resolve_downward_collisions,
    resolve_rightward_collisions,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from nulz.channels import ChannelCatalog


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


def delete_workspace_tab(workspace: Workspace, tab_id: str) -> Workspace | None:
    """Remove ``tab_id`` from ``workspace``, activating a neighboring tab when needed."""
    target_idx = next(
        (idx for idx, tab in enumerate(workspace.tabs) if tab.id == tab_id),
        -1,
    )
    if target_idx < 0:
        return None
    remaining = tuple(tab for tab in workspace.tabs if tab.id != tab_id)
    if not remaining:
        next_active: str | None = None
    elif workspace.active_tab_id == tab_id or not any(
        tab.id == workspace.active_tab_id for tab in remaining
    ):
        next_active = remaining[min(target_idx, len(remaining) - 1)].id
    else:
        next_active = workspace.active_tab_id
    return Workspace(
        version=workspace.version,
        tabs=remaining,
        active_tab_id=next_active,
        virtuals=workspace.virtuals,
        colors=dict(workspace.colors),
        color_mode=workspace.color_mode,
    )


def reorder_workspace_tab(
    workspace: Workspace,
    tab_id: str,
    target_index: int,
) -> tuple[Workspace, int, bool] | None:
    """Move ``tab_id`` to clamped ``target_index``; return ``(workspace, index, changed)``."""
    tabs = list(workspace.tabs)
    cur_idx = next((idx for idx, tab in enumerate(tabs) if tab.id == tab_id), -1)
    if cur_idx < 0:
        return None
    dst = max(0, min(len(tabs) - 1, target_index))
    if dst == cur_idx:
        return workspace, dst, False
    tab = tabs.pop(cur_idx)
    tabs.insert(dst, tab)
    next_ws = Workspace(
        version=workspace.version,
        tabs=tuple(tabs),
        active_tab_id=workspace.active_tab_id,
        virtuals=workspace.virtuals,
        colors=dict(workspace.colors),
        color_mode=workspace.color_mode,
    )
    return next_ws, dst, True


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
    "delete_workspace_tab",
    "find_free_rect",
    "grid_cols_for",
    "group_ids_by_unit",
    "neutral_default_workspace",
    "new_id",
    "reorder_workspace_tab",
    "resolve_downward_collisions",
    "resolve_plot_panes",
    "resolve_rightward_collisions",
    "sanitize_timer_ranges",
    "sanitize_widget_options",
]
