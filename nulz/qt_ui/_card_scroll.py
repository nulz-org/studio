"""Native Qt6 workspace-level wheel handoff and momentum suppression for nested card scrollers."""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QChildEvent, QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QAbstractScrollArea, QScrollBar, QWidget

if TYPE_CHECKING:
    from collections.abc import Callable

_GestureOwner = Literal["none", "workspace", "inner"]


def _scroll_areas_at(host: QWidget, pos: QPoint) -> list[QAbstractScrollArea]:
    """Return descendant ``QAbstractScrollArea`` widgets under ``pos``, innermost first."""
    areas: list[QAbstractScrollArea] = []
    child = host.childAt(pos)
    while child is not None and child is not host:
        if isinstance(child, QAbstractScrollArea):
            areas.append(child)
        child = child.parentWidget()
    return areas


def _owning_scroll_area(widget: QWidget, *, stop_at: QWidget) -> QAbstractScrollArea | None:
    """Return the nearest enclosing ``QAbstractScrollArea`` below ``stop_at``."""
    cursor = widget.parentWidget()
    while cursor is not None and cursor is not stop_at:
        if isinstance(cursor, QAbstractScrollArea):
            return cursor
        cursor = cursor.parentWidget()
    return None


def _wheel_delta(event: QWheelEvent) -> tuple[int, int]:
    """Return signed ``(dx, dy)`` deltas in one unit space, preferring non-null ``pixelDelta``."""
    pixel = event.pixelDelta()
    if not pixel.isNull():
        return pixel.x(), pixel.y()
    angle = event.angleDelta()
    return angle.x(), angle.y()


def _axis_bar_and_delta(
    area: QAbstractScrollArea, dx: int, dy: int
) -> tuple[QScrollBar, int] | None:
    """Select the dominant axis scrollbar matching ``QAbstractScrollArea.wheelEvent`` routing."""
    if dy != 0 and abs(dy) >= abs(dx):
        return area.verticalScrollBar(), dy
    if dx != 0:
        return area.horizontalScrollBar(), dx
    return None


def _bar_has_range(bar: QScrollBar) -> bool:
    return bar.maximum() > bar.minimum()


def _bar_can_scroll(bar: QScrollBar, delta: int) -> bool:
    if delta == 0 or bar.maximum() <= bar.minimum():
        return False
    increases_value = (delta < 0) if bar.invertedControls() else (delta > 0)
    return bar.value() < bar.maximum() if increases_value else bar.value() > bar.minimum()


def _classify_axis_travel(areas: list[QAbstractScrollArea], dx: int, dy: int) -> tuple[bool, bool]:
    """Return ``(has_axis_range, can_scroll_inner)`` for the dominant wheel axis across areas."""
    has_axis_range = False
    for area in areas:
        resolved = _axis_bar_and_delta(area, dx, dy)
        if resolved is None:
            continue
        bar, axis_delta = resolved
        if _bar_has_range(bar):
            has_axis_range = True
            if _bar_can_scroll(bar, axis_delta):
                return True, True
    return has_axis_range, False


def _is_direct_scrollbar_hit(
    area: QAbstractScrollArea, bar: QScrollBar, event: QWheelEvent
) -> bool:
    """Return ``True`` when ``event`` landed directly on ``bar`` rather than ``area.viewport()``."""
    local = area.mapFromGlobal(event.globalPosition().toPoint())
    return area.childAt(local) is bar


class WorkspaceScrollCoordinator(QObject):
    """Coordinates active wheel/trackpad gesture ownership across a workspace and its cards.

    Tracks three monotone gesture owners per scroll gesture using native Qt6
    ``QWheelEvent.phase()`` and observational viewport/area wheel event filtering (no timers and
    no ``QScrollBar.valueChanged`` hooks):

    - ``"none"``: no widget has consumed wheel travel yet in the current gesture.
    - ``"workspace"``: the parent workspace scroll area owns the gesture (either started over
      non-scrollable workspace content or handed off from a card already at its boundary). Cards
      sliding under the cursor at their boundary continue propagating ``ScrollUpdate`` and
      ``ScrollMomentum`` without stalling.
    - ``"inner"``: a descendant scroll area inside a card consumed a wheel event (including
      sub-row ``ScrollPerItem`` accumulation). Remains absorbing until ``ScrollEnd``,
      ``ScrollBegin``, or ``NoScrollPhase``, suppressing boundary ``ScrollUpdate`` /
      ``ScrollMomentum`` overshoot.
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._owner: _GestureOwner = "none"
        self._in_flight_area: weakref.ref[QAbstractScrollArea] | None = None
        self._in_flight_prev_owner: _GestureOwner = "none"
        self._workspace_host: weakref.ref[QWidget] | None = None
        self._workspace_scroll: weakref.ref[QAbstractScrollArea] | None = None

    def attach_workspace(self, host: QWidget, scroll_area: QAbstractScrollArea) -> None:
        """Observe wheel arrival on the parent workspace scroller and reset on host leave/hide."""
        self._workspace_host = weakref.ref(host)
        self._workspace_scroll = weakref.ref(scroll_area)
        host.installEventFilter(self)
        scroll_area.viewport().installEventFilter(self)
        scroll_area.verticalScrollBar().installEventFilter(self)
        scroll_area.horizontalScrollBar().installEventFilter(self)

    def reset(self) -> None:
        """Reset tracked gesture ownership to idle."""
        self._owner = "none"
        self._in_flight_area = None
        self._in_flight_prev_owner = "none"

    def on_inner_wheel_enter(self, area: QAbstractScrollArea, event: QWheelEvent) -> None:
        """Tentatively mark inner consumption before ``area`` handles ``event``."""
        phase = event.phase()
        dx, dy = _wheel_delta(event)
        if phase == Qt.ScrollPhase.ScrollEnd:
            self._in_flight_area = None
            return
        if phase == Qt.ScrollPhase.NoScrollPhase:
            self.reset()
            return
        if phase == Qt.ScrollPhase.ScrollBegin:
            if dx == 0 and dy == 0:
                self.reset()
                return
            self._in_flight_prev_owner = "none"
            self._in_flight_area = weakref.ref(area)
            self._owner = "inner"
            return
        if dx == 0 and dy == 0:
            self._in_flight_area = None
            return
        self._in_flight_prev_owner = self._owner
        self._in_flight_area = weakref.ref(area)
        self._owner = "inner"

    def on_inner_wheel_ignored(self, area: QAbstractScrollArea) -> None:
        """Roll back tentative inner ownership when ``area`` ignored the wheel event."""
        if self._in_flight_area is not None and self._in_flight_area() is area:
            self._owner = self._in_flight_prev_owner
            self._in_flight_area = None

    def on_workspace_wheel(self, event: QWheelEvent) -> None:
        """Record workspace gesture ownership when a wheel event reaches the parent scroller."""
        self._in_flight_area = None
        phase = event.phase()
        dx, dy = _wheel_delta(event)
        if phase in (Qt.ScrollPhase.ScrollEnd, Qt.ScrollPhase.NoScrollPhase):
            self.reset()
            return
        if phase == Qt.ScrollPhase.ScrollBegin:
            self._owner = "workspace" if (dx != 0 or dy != 0) else "none"
            return
        if (dx != 0 or dy != 0) and self._owner != "inner":
            self._owner = "workspace"

    def _handle_scroll_end(self, areas: list[QAbstractScrollArea], dx: int, dy: int) -> bool:
        was_workspace = self._owner == "workspace"
        self.reset()
        if not areas or (dx == 0 and dy == 0):
            return False
        has_axis_range, can_scroll_inner = _classify_axis_travel(areas, dx, dy)
        if can_scroll_inner:
            return True
        return has_axis_range and not was_workspace

    def _handle_scroll_begin(self, areas: list[QAbstractScrollArea], dx: int, dy: int) -> bool:
        self._owner = "none"
        if not areas or (dx == 0 and dy == 0):
            return False
        has_axis_range, can_scroll_inner = _classify_axis_travel(areas, dx, dy)
        if can_scroll_inner:
            self._owner = "inner"
            return True
        if has_axis_range:
            self._owner = "workspace"
        return False

    def _handle_boundary_phase(self, phase: Qt.ScrollPhase) -> bool:
        if phase == Qt.ScrollPhase.ScrollUpdate:
            if self._owner == "inner":
                return True
            self._owner = "workspace"
            return False
        if self._owner == "workspace":
            return False
        self._owner = "inner"
        return True

    def should_accept_card_wheel(self, card: QWidget, event: QWheelEvent) -> bool:
        """Return ``True`` to capture ``event`` inside ``card``, ``False`` to hand off to parent."""
        self._in_flight_area = None
        phase = event.phase()
        areas = _scroll_areas_at(card, event.position().toPoint())
        dx, dy = _wheel_delta(event)

        if phase == Qt.ScrollPhase.ScrollEnd:
            return self._handle_scroll_end(areas, dx, dy)
        if phase == Qt.ScrollPhase.NoScrollPhase:
            self.reset()
            return bool(areas) and (dx != 0 or dy != 0) and _classify_axis_travel(areas, dx, dy)[1]
        if phase == Qt.ScrollPhase.ScrollBegin:
            return self._handle_scroll_begin(areas, dx, dy)
        if not areas or (dx == 0 and dy == 0):
            return False
        has_axis_range, can_scroll_inner = _classify_axis_travel(areas, dx, dy)
        if can_scroll_inner:
            self._owner = "inner"
            return True
        return has_axis_range and self._handle_boundary_phase(phase)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        host = self._workspace_host() if self._workspace_host is not None else None
        if host is not None and watched is host:
            if event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
                self.reset()
            return False

        if event.type() != QEvent.Type.Wheel or not isinstance(event, QWheelEvent):
            return False
        scroll = self._workspace_scroll() if self._workspace_scroll is not None else None
        if scroll is None:
            return False
        if watched is scroll.viewport() or (
            isinstance(watched, QScrollBar) and _is_direct_scrollbar_hit(scroll, watched, event)
        ):
            self.on_workspace_wheel(event)
        return False


def resolve_scroll_coordinator(
    widget: QWidget, fallback: WorkspaceScrollCoordinator
) -> WorkspaceScrollCoordinator:
    """Find the enclosing ``WorkspaceScrollCoordinator`` on an ancestor, or return ``fallback``."""
    cursor = widget.parentWidget()
    while cursor is not None:
        coord = getattr(cursor, "_scroll_coordinator", None)
        if isinstance(coord, WorkspaceScrollCoordinator):
            return coord
        cursor = cursor.parentWidget()
    return fallback


class CardScrollWatcher(QObject):
    """Installs observational wheel filters on descendant ``QAbstractScrollArea`` widgets."""

    def __init__(
        self,
        card: QWidget,
        body: QWidget,
        resolve_coordinator: Callable[[], WorkspaceScrollCoordinator],
    ) -> None:
        super().__init__(card)
        self._card = card
        self._body = body
        self._resolve_coordinator = resolve_coordinator
        self._watched_targets: weakref.WeakSet[QObject] = weakref.WeakSet()
        self._watch_target(body)

    def _watch_target(self, target: QObject) -> None:
        if target in self._watched_targets:
            return
        self._watched_targets.add(target)
        target.installEventFilter(self)

    def watch_area(self, area: QAbstractScrollArea) -> None:
        """Observe wheel entry on ``area``'s viewport/scrollbars and rejection on ``area``."""
        self._watch_target(area)
        self._watch_target(area.viewport())
        self._watch_target(area.verticalScrollBar())
        self._watch_target(area.horizontalScrollBar())

    def sync_descendants(self, root: QWidget | None = None) -> None:
        """Attach observation filters to every descendant ``QAbstractScrollArea`` under ``root``."""
        target = self._body if root is None else root
        if isinstance(target, QAbstractScrollArea):
            self.watch_area(target)
        for area in target.findChildren(QAbstractScrollArea):
            self.watch_area(area)

    def watch_at(self, pos: QPoint) -> None:
        """Ensure every descendant ``QAbstractScrollArea`` under ``pos`` is observed."""
        for area in _scroll_areas_at(self._card, pos):
            self.watch_area(area)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if watched is self._body and etype == QEvent.Type.ChildAdded:
            if isinstance(event, QChildEvent):
                child = event.child()
                if isinstance(child, QWidget):
                    self.sync_descendants(child)
            return False

        if etype != QEvent.Type.Wheel or not isinstance(event, QWheelEvent):
            return False
        coord = self._resolve_coordinator()
        if isinstance(watched, QAbstractScrollArea):
            coord.on_inner_wheel_ignored(watched)
        elif isinstance(watched, QScrollBar):
            area = _owning_scroll_area(watched, stop_at=self._card)
            if area is not None and _is_direct_scrollbar_hit(area, watched, event):
                coord.on_inner_wheel_enter(area, event)
        elif isinstance(watched, QWidget):
            parent = watched.parentWidget()
            if isinstance(parent, QAbstractScrollArea) and parent.viewport() is watched:
                coord.on_inner_wheel_enter(parent, event)
        return False
