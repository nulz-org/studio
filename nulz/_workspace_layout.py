"""Pure 28..112 grid geometry, collision, resize, move, and swap layout solvers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from nulz.extensions import WidgetRegistry, default_widget_registry

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

GRID_COLS = 28
GRID_MAX_COLS = 112
GRID_MAX_ROWS = 1000
MIN_WIDGET_H = 3
MIN_LOAD_WIDGET_H = 2


class _HasWidgetLayout(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def type(self) -> str: ...

    @property
    def x(self) -> int: ...

    @property
    def w(self) -> int: ...

    @property
    def rect(self) -> GridRect: ...

    @property
    def options(self) -> dict[str, Any]: ...


class _HasHorizontalBounds(Protocol):
    @property
    def x(self) -> int: ...

    @property
    def w(self) -> int: ...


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


def grid_cols_for(
    widgets: Iterable[_HasHorizontalBounds],
    *,
    min_cols: int = GRID_COLS,
) -> int:
    """Return active column count in GRID_COLS..GRID_MAX_COLS covering all widgets."""
    max_col = min_cols
    for item in widgets:
        max_col = max(max_col, item.x + item.w)
    return min(GRID_MAX_COLS, max(GRID_COLS, max_col))


def find_free_rect(  # noqa: PLR0913
    widgets: Iterable[_HasWidgetLayout],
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
    for y in range(max_rows - h + 1):
        for x in range(scan_cols - w + 1):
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
    widgets: Iterable[_HasWidgetLayout],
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
                a_stays_above = a.id in locked_ids or ia.y < ib.y or (ia.y == ib.y and ia.x < ib.x)
                if a_stays_above and ra.y + ra.h > rb.y:
                    rects[b.id] = GridRect(rb.x, ra.y + ra.h, rb.w, rb.h)
                    moved = True
        if not moved:
            break
    return _rects_valid_and_disjoint(rects)


def resolve_rightward_collisions(
    rects: dict[str, GridRect],
    locked_ids: set[str] | frozenset[str],
    widgets: Iterable[_HasWidgetLayout],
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
                a_stays_left = a.id in locked_ids or ia.x < ib.x or (ia.x == ib.x and ia.y < ib.y)
                if a_stays_left and ra.x + ra.w > rb.x:
                    rects[b.id] = GridRect(ra.x + ra.w, rb.y, rb.w, rb.h)
                    moved = True
        if not moved:
            break
    return _rects_valid_and_disjoint(rects)


def _snap_left_after_shrink(
    widget_id: str,
    shrink_dx: int,
    rects: dict[str, GridRect],
    initial_rects: Mapping[str, GridRect],
    tab_widgets: Sequence[_HasWidgetLayout],
) -> None:
    orig = initial_rects[widget_id]
    sorted_x = sorted(
        (item for item in tab_widgets if item.id != widget_id),
        key=lambda item: (initial_rects[item.id].x, initial_rects[item.id].y),
    )
    pulled_x = {widget_id}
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
        max_left_x = max(
            (
                rects[other.id].right
                for other in tab_widgets
                if other.id != item.id
                and rects[other.id].y < o.bottom
                and o.y < rects[other.id].bottom
                and rects[other.id].right <= o.x
            ),
            default=0,
        )
        next_x = max(max_left_x, o.x - shrink_dx)
        if next_x < o.x:
            cand = GridRect(next_x, o.y, o.w, o.h)
            if not any(
                other.id != item.id and cand.overlaps(rects[other.id]) for other in tab_widgets
            ):
                rects[item.id] = cand
                pulled_x.add(item.id)


def _snap_up_after_shrink(
    widget_id: str,
    shrink_dy: int,
    rects: dict[str, GridRect],
    initial_rects: Mapping[str, GridRect],
    tab_widgets: Sequence[_HasWidgetLayout],
) -> None:
    orig = initial_rects[widget_id]
    sorted_y = sorted(
        (item for item in tab_widgets if item.id != widget_id),
        key=lambda item: (initial_rects[item.id].y, initial_rects[item.id].x),
    )
    pulled_y = {widget_id}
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
        max_top_y = max(
            (
                rects[other.id].bottom
                for other in tab_widgets
                if other.id != item.id
                and rects[other.id].x < cur.right
                and cur.x < rects[other.id].right
                and rects[other.id].bottom <= cur.y
            ),
            default=0,
        )
        next_y = max(max_top_y, cur.y - shrink_dy)
        if next_y < cur.y:
            cand = GridRect(cur.x, next_y, cur.w, cur.h)
            if not any(
                other.id != item.id and cand.overlaps(rects[other.id]) for other in tab_widgets
            ):
                rects[item.id] = cand
                pulled_y.add(item.id)


def compute_resize_layout(  # noqa: PLR0913
    widget: _HasWidgetLayout,
    target_w: int,
    target_h: int,
    initial_rects: Mapping[str, GridRect],
    widgets: Iterable[_HasWidgetLayout],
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
    min_self_h = 1 if bool(widget.options.get("collapsed")) else reg.min_height(widget.type, orig.h)
    new_w = min(GRID_MAX_COLS - orig.x, max(min_self_w, target_w))
    new_h = min(GRID_MAX_ROWS - orig.y, max(min_self_h, target_h))

    rects: dict[str, GridRect] = dict(initial_rects)
    rects[widget.id] = GridRect(orig.x, orig.y, new_w, orig.h)

    if new_w > orig.w:
        if not resolve_rightward_collisions(rects, {widget.id}, tab_widgets, initial_rects):
            return None
    elif new_w < orig.w:
        _snap_left_after_shrink(widget.id, orig.w - new_w, rects, initial_rects, tab_widgets)

    cur_self = rects[widget.id]
    rects[widget.id] = GridRect(cur_self.x, cur_self.y, cur_self.w, new_h)

    if new_h < orig.h:
        _snap_up_after_shrink(widget.id, orig.h - new_h, rects, initial_rects, tab_widgets)

    if not resolve_downward_collisions(rects, {widget.id}, tab_widgets, initial_rects):
        return None
    return rects


def compute_move_layout(
    widget: _HasWidgetLayout,
    target_x: int,
    target_y: int,
    initial_rects: Mapping[str, GridRect],
    widgets: Iterable[_HasWidgetLayout],
) -> dict[str, GridRect] | None:
    """Compute overlap-free layout after moving ``widget`` to (target_x, target_y)."""
    tab_widgets = list(widgets)
    orig = initial_rects[widget.id]
    nx = max(0, min(GRID_MAX_COLS - orig.w, target_x))
    ny = max(0, min(GRID_MAX_ROWS - orig.h, target_y))
    rects: dict[str, GridRect] = dict(initial_rects)
    rects[widget.id] = GridRect(nx, ny, orig.w, orig.h)
    if not resolve_downward_collisions(rects, {widget.id}, tab_widgets, initial_rects):
        return None
    return rects


def _direct_adjacent_swap(
    widget_id: str,
    target_id: str,
    ow: GridRect,
    ot: GridRect,
    rects: dict[str, GridRect],
) -> bool:
    if ow.y == ot.y and ow.h == ot.h and (ow.right == ot.x or ot.right == ow.x):
        if ow.x < ot.x:
            rects[target_id] = GridRect(ow.x, ot.y, ot.w, ot.h)
            rects[widget_id] = GridRect(ow.x + ot.w, ow.y, ow.w, ow.h)
        else:
            rects[widget_id] = GridRect(ot.x, ow.y, ow.w, ow.h)
            rects[target_id] = GridRect(ot.x + ow.w, ot.y, ot.w, ot.h)
        return True
    if ow.x == ot.x and ow.w == ot.w and (ow.bottom == ot.y or ot.bottom == ow.y):
        if ow.y < ot.y:
            rects[target_id] = GridRect(ot.x, ow.y, ot.w, ot.h)
            rects[widget_id] = GridRect(ow.x, ow.y + ot.h, ow.w, ow.h)
        else:
            rects[widget_id] = GridRect(ow.x, ot.y, ow.w, ow.h)
            rects[target_id] = GridRect(ot.x, ot.y + ow.h, ot.w, ot.h)
        return True
    if ow.w == ot.w and ow.h == ot.h:
        rects[widget_id] = GridRect(ot.x, ot.y, ow.w, ow.h)
        rects[target_id] = GridRect(ow.x, ow.y, ot.w, ot.h)
        return True
    return False


def compute_swap_layout(
    widget: _HasWidgetLayout,
    target: _HasWidgetLayout,
    initial_rects: Mapping[str, GridRect],
    widgets: Iterable[_HasWidgetLayout],
) -> dict[str, GridRect] | None:
    """Compute overlap-free layout swapping ``widget`` and ``target``."""
    if widget.id == target.id:
        return dict(initial_rects)
    tab_widgets = list(widgets)
    ow = initial_rects[widget.id]
    ot = initial_rects[target.id]
    rects: dict[str, GridRect] = dict(initial_rects)

    if _direct_adjacent_swap(widget.id, target.id, ow, ot, rects):
        return rects if _rects_valid_and_disjoint(rects) else None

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
    if resolve_downward_collisions(attempt, {widget.id, target.id}, tab_widgets, initial_rects):
        return attempt

    fallback = dict(rects)
    if resolve_downward_collisions(fallback, {widget.id}, tab_widgets, initial_rects):
        return fallback
    return None
