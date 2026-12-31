"""Sizing, centering, multi-monitor clamping, and layout-transition helpers for UpdateDialog."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QDialog, QLayout, QSizePolicy, QWidget

if TYPE_CHECKING:
    from collections.abc import Generator

    from PySide6.QtGui import QMoveEvent, QResizeEvent, QScreen

    from nulz.qt_ui.dialogs.update_dialog import UpdateDialog

UPDATE_DIALOG_MIN_WIDTH = 700
UPDATE_DIALOG_DEFAULT_WIDTH = 720
UPDATE_DIALOG_EXPANDED_HEIGHT = 568
_NOTES_DEFAULT_MIN_HEIGHT = 140
_TABLE_DEFAULT_MIN_HEIGHT = 105
_SCROLL_AREA_MIN_HINT_FLOOR = 70


@dataclass
class UpdateDialogGeometryState:
    """Mutable positioning state shared by UpdateDialog geometry helpers."""

    shown_once: bool = False
    settling: bool = False
    positioning_programmatically: bool = False
    user_moved: bool = False
    user_resized: bool = False
    user_width: int | None = None
    user_expanded_height: int | None = None
    expected_positions: tuple[QPoint, ...] = ()
    expected_sizes: tuple[QSize, ...] = ()


def _rect_center(rect: QRect) -> QPoint:
    return QPoint(rect.x() + rect.width() // 2, rect.y() + rect.height() // 2)


def _point_distance_sq_to_rect(point: QPoint, rect: QRect) -> int:
    dx = (
        rect.left() - point.x()
        if point.x() < rect.left()
        else (point.x() - rect.right() if point.x() > rect.right() else 0)
    )
    dy = (
        rect.top() - point.y()
        if point.y() < rect.top()
        else (point.y() - rect.bottom() if point.y() > rect.bottom() else 0)
    )
    return dx * dx + dy * dy


def compute_clamped_dialog_geometry(
    *,
    desired_size: QSize,
    anchor_center: QPoint | None,
    available_geometry: QRect,
    frame_margins: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> tuple[QPoint, QSize]:
    """Return ``(frame_top_left, client_size)`` centered and clamped to ``available_geometry``."""
    left_m, top_m, right_m, bottom_m = (max(0, int(v)) for v in frame_margins)
    if not available_geometry.isValid() or available_geometry.isEmpty():
        size = QSize(max(1, desired_size.width()), max(1, desired_size.height()))
        center = anchor_center if anchor_center is not None else QPoint(0, 0)
        return QPoint(center.x() - size.width() // 2, center.y() - size.height() // 2), size

    max_client_w = max(1, available_geometry.width() - left_m - right_m)
    max_client_h = max(1, available_geometry.height() - top_m - bottom_m)
    client_w = max(1, min(desired_size.width(), max_client_w))
    client_h = max(1, min(desired_size.height(), max_client_h))

    frame_w = client_w + left_m + right_m
    frame_h = client_h + top_m + bottom_m
    center = anchor_center if anchor_center is not None else _rect_center(available_geometry)

    frame_x = center.x() - frame_w // 2
    frame_y = center.y() - frame_h // 2

    min_x = available_geometry.left()
    max_x = available_geometry.left() + max(0, available_geometry.width() - frame_w)
    min_y = available_geometry.top()
    max_y = available_geometry.top() + max(0, available_geometry.height() - frame_h)

    return (
        QPoint(max(min_x, min(frame_x, max_x)), max(min_y, min(frame_y, max_y))),
        QSize(client_w, client_h),
    )


def dialog_frame_margins(dlg: QDialog) -> tuple[int, int, int, int]:
    """Return non-negative ``(left, top, right, bottom)`` window decoration margins when known."""
    if not dlg.isVisible():
        return (0, 0, 0, 0)
    frame = dlg.frameGeometry()
    client = dlg.geometry()
    if (
        not frame.isValid()
        or not client.isValid()
        or frame.width() < client.width()
        or frame.height() < client.height()
    ):
        return (0, 0, 0, 0)
    return (
        max(0, client.left() - frame.left()),
        max(0, client.top() - frame.top()),
        max(0, frame.right() - client.right()),
        max(0, frame.bottom() - client.bottom()),
    )


def _usable_parent_window(dlg: QDialog) -> QWidget | None:
    parent = dlg.parentWidget()
    if parent is None:
        return None
    parent_win = parent.window()
    if parent_win.isMinimized():
        return None
    if not parent_win.isVisible() and not parent_win.testAttribute(Qt.WidgetAttribute.WA_Moved):
        return None
    return parent_win


def parent_anchor_center(dlg: QDialog) -> QPoint | None:
    """Return the top-level parent's frame center when it is usable for centering."""
    parent_win = _usable_parent_window(dlg)
    if parent_win is None:
        return None
    rect = parent_win.frameGeometry()
    if not rect.isValid() or rect.isEmpty():
        return None
    return _rect_center(rect)


def _screen_for_parent(dlg: QDialog) -> QScreen | None:
    parent_win = _usable_parent_window(dlg)
    if parent_win is None:
        return None
    p_rect = parent_win.frameGeometry()
    if p_rect.isValid() and not p_rect.isEmpty():
        scr = QGuiApplication.screenAt(_rect_center(p_rect))
        if scr is not None:
            return scr
    return cast("QScreen | None", parent_win.screen())


def _nearest_screen(point: QPoint) -> QScreen | None:
    valid_screens = [
        scr
        for scr in QGuiApplication.screens()
        if scr.geometry().isValid() and not scr.geometry().isEmpty()
    ]
    if not valid_screens:
        return None
    return min(
        valid_screens,
        key=lambda scr: _point_distance_sq_to_rect(point, scr.geometry()),
    )


def _first_available_screen(candidates: tuple[QScreen | None, ...]) -> QScreen | None:
    for scr in candidates:
        if scr is not None:
            return scr
    screens = QGuiApplication.screens()
    return screens[0] if screens else None


def resolve_dialog_available_geometry(
    dlg: QDialog,
    *,
    anchor_point: QPoint | None = None,
    prefer_parent: bool = True,
) -> QRect | None:
    """Resolve the active screen's ``availableGeometry()`` on single- and multi-monitor layouts."""
    at_anchor = QGuiApplication.screenAt(anchor_point) if anchor_point is not None else None
    if at_anchor is not None:
        screen: QScreen | None = at_anchor
    elif prefer_parent:
        screen = _first_available_screen(
            (
                _screen_for_parent(dlg),
                _nearest_screen(anchor_point) if anchor_point is not None else None,
                cast("QScreen | None", QGuiApplication.primaryScreen()),
                cast("QScreen | None", dlg.screen()),
            )
        )
    else:
        screen = _first_available_screen(
            (
                _nearest_screen(anchor_point) if anchor_point is not None else None,
                cast("QScreen | None", dlg.screen()),
                _screen_for_parent(dlg),
                cast("QScreen | None", QGuiApplication.primaryScreen()),
            )
        )
    if screen is None:
        return None
    avail = screen.availableGeometry()
    return avail if avail.isValid() and not avail.isEmpty() else None


def _apply_section_height(widget: QWidget, min_h: int) -> None:
    v_policy = (
        QSizePolicy.Policy.Ignored
        if min_h < _SCROLL_AREA_MIN_HINT_FLOOR
        else QSizePolicy.Policy.Expanding
    )
    sp = widget.sizePolicy()
    if sp.verticalPolicy() != v_policy:
        sp.setVerticalPolicy(v_policy)
        widget.setSizePolicy(sp)
    if widget.minimumHeight() != min_h:
        widget.setMinimumHeight(min_h)


@dataclass(frozen=True)
class _ClampContext:
    anchor_center: QPoint | None
    avail: QRect | None
    margins: tuple[int, int, int, int]


def _allocate_scrollable_heights(
    remaining: int,
    *,
    table_vis: bool,
    notes_vis: bool,
) -> tuple[int, int]:
    total_default = _TABLE_DEFAULT_MIN_HEIGHT + _NOTES_DEFAULT_MIN_HEIGHT
    if table_vis and notes_vis:
        if remaining >= total_default:
            return _TABLE_DEFAULT_MIN_HEIGHT, _NOTES_DEFAULT_MIN_HEIGHT
        table_min = min(
            _TABLE_DEFAULT_MIN_HEIGHT,
            (remaining * _TABLE_DEFAULT_MIN_HEIGHT) // total_default,
        )
        return table_min, min(_NOTES_DEFAULT_MIN_HEIGHT, max(0, remaining - table_min))
    if table_vis:
        return min(_TABLE_DEFAULT_MIN_HEIGHT, remaining), _NOTES_DEFAULT_MIN_HEIGHT
    return _TABLE_DEFAULT_MIN_HEIGHT, min(_NOTES_DEFAULT_MIN_HEIGHT, remaining)


def _invalidate_dialog_layouts(dlg: UpdateDialog) -> None:
    sec_layout = dlg.updates_section.layout()
    if sec_layout is not None:
        sec_layout.invalidate()
        sec_layout.activate()
    dlg.updates_section.updateGeometry()
    dlg.updates_table.updateGeometry()
    dlg.notes_browser.updateGeometry()
    layout = dlg.layout()
    if layout is not None:
        layout.invalidate()
        layout.activate()


def _measured_layout_min_height(dlg: UpdateDialog, *, target_w: int) -> int:
    _invalidate_dialog_layouts(dlg)
    layout = dlg.layout()
    if layout is None:
        return dlg.minimumSizeHint().height()
    min_h = layout.minimumSize().height()
    if layout.hasHeightForWidth():
        min_h = max(min_h, layout.minimumHeightForWidth(target_w))
    return min_h


def _fit_scrollable_sections_to_budget(
    dlg: UpdateDialog,
    max_client_h: int | None,
    *,
    target_w: int,
) -> None:
    table_vis = not dlg.updates_section.isHidden()
    notes_vis = not dlg.notes_browser.isHidden()
    _apply_section_height(dlg.updates_table, _TABLE_DEFAULT_MIN_HEIGHT)
    _apply_section_height(dlg.notes_browser, _NOTES_DEFAULT_MIN_HEIGHT)
    if max_client_h is None or (not table_vis and not notes_vis):
        _invalidate_dialog_layouts(dlg)
        return

    if _measured_layout_min_height(dlg, target_w=target_w) <= max_client_h:
        return

    if table_vis:
        _apply_section_height(dlg.updates_table, 0)
    if notes_vis:
        _apply_section_height(dlg.notes_browser, 0)
    fixed_h = _measured_layout_min_height(dlg, target_w=target_w)

    table_min, notes_min = _allocate_scrollable_heights(
        max(0, max_client_h - fixed_h),
        table_vis=table_vis,
        notes_vis=notes_vis,
    )
    _apply_section_height(dlg.updates_table, table_min)
    _apply_section_height(dlg.notes_browser, notes_min)
    _invalidate_dialog_layouts(dlg)


@contextlib.contextmanager
def suspend_dialog_layout_resize(dlg: UpdateDialog) -> Generator[None, None, None]:
    """Suppress intermediate layout-driven resizeEvents while toggling sections before sync."""
    layout = dlg.layout()
    prev_constraint = layout.sizeConstraint() if layout is not None else None
    state = dlg._geom  # noqa: SLF001
    prev_prog = state.positioning_programmatically
    state.positioning_programmatically = True
    if layout is not None:
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
    try:
        yield
    finally:
        if layout is not None and prev_constraint is not None:
            layout.setSizeConstraint(prev_constraint)
        state.positioning_programmatically = prev_prog


def _settle_after_show(dlg: UpdateDialog) -> None:
    state = dlg._geom  # noqa: SLF001
    state.settling = False
    if dlg._closed or not dlg.isVisible() or state.user_moved:  # noqa: SLF001
        return
    sync_update_dialog_geometry(dlg, recenter=True)


def handle_update_dialog_show(dlg: UpdateDialog) -> None:
    state = dlg._geom  # noqa: SLF001
    if not state.shown_once:
        state.shown_once = True
        sync_update_dialog_geometry(dlg, recenter=True)
        state.settling = True
        QTimer.singleShot(0, dlg, lambda: _settle_after_show(dlg))


def record_update_dialog_move(dlg: UpdateDialog, event: QMoveEvent) -> None:
    state = dlg._geom  # noqa: SLF001
    if not state.shown_once or not dlg.isVisible() or state.positioning_programmatically:
        return
    if state.settling and event.spontaneous():
        return
    if dlg.pos() in state.expected_positions:
        return
    state.user_moved = True


def record_update_dialog_resize(dlg: UpdateDialog, event: QResizeEvent) -> None:
    state = dlg._geom  # noqa: SLF001
    if not state.shown_once or not dlg.isVisible() or state.positioning_programmatically:
        return
    if state.settling and event.spontaneous():
        return
    if dlg.size() in state.expected_sizes:
        return
    state.user_resized = True
    state.user_width = dlg.width()
    is_expanded = (not dlg.updates_section.isHidden()) or (not dlg.notes_browser.isHidden())
    if is_expanded:
        state.user_expanded_height = dlg.height()


def _apply_geometry_without_overflow(
    dlg: UpdateDialog,
    *,
    target_size: QSize,
    target_pos: QPoint | None,
    clamp_ctx: _ClampContext,
) -> None:
    state = dlg._geom  # noqa: SLF001
    expected_positions: list[QPoint] = []
    expected_sizes: list[QSize] = []

    cur_size = dlg.size()
    shrink_w = min(cur_size.width(), target_size.width())
    shrink_h = min(cur_size.height(), target_size.height())
    if shrink_w < cur_size.width() or shrink_h < cur_size.height():
        shrink_size = QSize(shrink_w, shrink_h)
        expected_sizes.append(shrink_size)
        dlg.resize(shrink_size)
        expected_sizes.append(dlg.size())

    if target_pos is not None:
        expected_positions.append(target_pos)
        if dlg.pos() != target_pos:
            dlg.move(target_pos)
        expected_positions.append(dlg.pos())

    expected_sizes.append(target_size)
    if dlg.size() != target_size:
        dlg.resize(target_size)
    actual_size = dlg.size()
    expected_sizes.append(actual_size)

    if clamp_ctx.avail is not None and actual_size != target_size:
        final_pos, _ = compute_clamped_dialog_geometry(
            desired_size=actual_size,
            anchor_center=clamp_ctx.anchor_center,
            available_geometry=clamp_ctx.avail,
            frame_margins=clamp_ctx.margins,
        )
        expected_positions.append(final_pos)
        if dlg.pos() != final_pos:
            dlg.move(final_pos)
        expected_positions.append(dlg.pos())

    state.expected_positions = tuple(expected_positions)
    state.expected_sizes = tuple(expected_sizes)


def sync_update_dialog_geometry(dlg: UpdateDialog, *, recenter: bool = False) -> None:
    """Size, center, and clamp ``UpdateDialog`` strictly within the active screen bounds."""
    state = dlg._geom  # noqa: SLF001
    prefer_parent = recenter or not state.user_moved
    anchor_center = (
        parent_anchor_center(dlg) if prefer_parent else _rect_center(dlg.frameGeometry())
    )

    avail = resolve_dialog_available_geometry(
        dlg,
        anchor_point=anchor_center,
        prefer_parent=prefer_parent,
    )
    margins = dialog_frame_margins(dlg)
    max_client_w = max(1, avail.width() - margins[0] - margins[2]) if avail is not None else None
    max_client_h = max(1, avail.height() - margins[1] - margins[3]) if avail is not None else None

    eff_min_w = (
        max(1, min(UPDATE_DIALOG_MIN_WIDTH, max_client_w))
        if max_client_w is not None
        else UPDATE_DIALOG_MIN_WIDTH
    )

    with suspend_dialog_layout_resize(dlg):
        if dlg.minimumWidth() != eff_min_w:
            dlg.setMinimumWidth(eff_min_w)

        est_w = (
            min(UPDATE_DIALOG_DEFAULT_WIDTH, max_client_w)
            if max_client_w is not None
            else UPDATE_DIALOG_DEFAULT_WIDTH
        )
        _fit_scrollable_sections_to_budget(dlg, max_client_h, target_w=max(eff_min_w, est_w))

        layout = dlg.layout()
        if layout is not None:
            layout.activate()

        is_expanded = (not dlg.updates_section.isHidden()) or (not dlg.notes_browser.isHidden())
        hint = dlg.sizeHint()
        min_hint = dlg.minimumSizeHint()

        base_w = max(UPDATE_DIALOG_DEFAULT_WIDTH, min_hint.width())
        if state.user_resized and state.user_width is not None:
            desired_w = max(base_w, state.user_width)
        else:
            desired_w = base_w

        if is_expanded:
            base_h = max(UPDATE_DIALOG_EXPANDED_HEIGHT, min_hint.height())
            desired_h = max(base_h, state.user_expanded_height or 0)
            if state.user_resized and dlg.isVisible():
                desired_h = max(desired_h, dlg.height())
        else:
            hfw = (
                layout.heightForWidth(desired_w)
                if (layout is not None and layout.hasHeightForWidth())
                else -1
            )
            desired_h = max(min_hint.height(), hint.height(), hfw)

        if avail is not None:
            target_pos, target_size = compute_clamped_dialog_geometry(
                desired_size=QSize(desired_w, desired_h),
                anchor_center=anchor_center,
                available_geometry=avail,
                frame_margins=margins,
            )
        else:
            target_size = QSize(max(eff_min_w, desired_w), max(1, desired_h))
            target_pos = None

        _apply_geometry_without_overflow(
            dlg,
            target_size=target_size,
            target_pos=target_pos,
            clamp_ctx=_ClampContext(anchor_center=anchor_center, avail=avail, margins=margins),
        )
