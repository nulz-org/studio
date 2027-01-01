"""Dynamic per-step sizing, centering, and screen-bound clamping for RomBuilderDialog."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QRect, QSize, QTimer
from PySide6.QtWidgets import QLayout, QWidget

from nulz.qt_ui.dialogs._update_dialog_geometry import (
    compute_clamped_dialog_geometry,
    dialog_frame_margins,
    parent_anchor_center,
    resolve_dialog_available_geometry,
)
from nulz.qt_ui.rom_builder._dialog_steps import STEP_FEATURES, STEP_SOURCE
from nulz.qt_ui.theme import scaled_px

if TYPE_CHECKING:
    from collections.abc import Generator

    from PySide6.QtGui import QMoveEvent, QResizeEvent

    from nulz.qt_ui.rom_builder.dialog import RomBuilderDialog

__all__ = [
    "ROM_BUILDER_DEFAULT_WIDTH",
    "ROM_BUILDER_FEATURES_HEIGHT",
    "ROM_BUILDER_MIN_HEIGHT",
    "ROM_BUILDER_MIN_WIDTH",
    "RomBuilderGeometryState",
    "handle_rom_builder_show",
    "record_rom_builder_move",
    "record_rom_builder_resize",
    "suspend_rom_builder_layout_resize",
    "sync_rom_builder_geometry",
]

ROM_BUILDER_MIN_WIDTH = 780
ROM_BUILDER_MIN_HEIGHT = 440
ROM_BUILDER_DEFAULT_WIDTH = 980
ROM_BUILDER_FEATURES_HEIGHT = 720
_SCROLL_CONTENT_BUFFER = 14


@dataclass
class RomBuilderGeometryState:
    """Mutable positioning and user-resize tracking state for RomBuilderDialog."""

    shown_once: bool = False
    settling: bool = False
    positioning_programmatically: bool = False
    user_moved: bool = False
    user_resized: bool = False
    user_width: int | None = None
    user_features_height: int | None = None
    expected_positions: tuple[QPoint, ...] = ()
    expected_sizes: tuple[QSize, ...] = ()


def _rect_center(rect: QRect) -> QPoint:
    return QPoint(rect.x() + rect.width() // 2, rect.y() + rect.height() // 2)


@contextlib.contextmanager
def suspend_rom_builder_layout_resize(dlg: RomBuilderDialog) -> Generator[None, None, None]:
    """Suppress intermediate layout-driven resizeEvents while toggling step content."""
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


def _invalidate_tree(widget: QWidget) -> None:
    for child in widget.findChildren(QWidget):
        lay = child.layout()
        if lay is not None:
            lay.invalidate()
    lay = widget.layout()
    if lay is not None:
        lay.invalidate()
        lay.activate()
    widget.updateGeometry()


def _measure_scroll_page_height(inner: QWidget, *, content_w: int) -> int:
    _invalidate_tree(inner)
    lay = inner.layout()
    if lay is None:
        return max(0, inner.sizeHint().height())
    if lay.hasHeightForWidth():
        hfw = lay.heightForWidth(content_w)
        min_hfw = lay.minimumHeightForWidth(content_w)
        if hfw > 0:
            return max(hfw, min_hfw)
    return max(lay.sizeHint().height(), lay.minimumSize().height())


def _measure_chrome_height(dlg: RomBuilderDialog) -> int:
    root = dlg.layout()
    if root is None:
        return scaled_px(110)
    m = root.contentsMargins()
    spacing = max(0, root.spacing())
    hdr_h = max(dlg.step_header.sizeHint().height(), dlg.step_header.minimumSizeHint().height())
    footer_buttons = (
        dlg.cancel_btn,
        dlg.back_btn,
        dlg.next_btn,
        dlg.build_btn,
        dlg.retry_build_btn,
        dlg.save_btn,
        dlg.open_in_editor_btn,
        dlg.use_in_flasher_btn,
    )
    footer_h = max(
        (
            max(btn.sizeHint().height(), btn.minimumSizeHint().height())
            for btn in footer_buttons
            if not btn.isHidden()
        ),
        default=scaled_px(28),
    )
    return m.top() + m.bottom() + (2 * spacing) + hdr_h + footer_h


def _desired_step_height(dlg: RomBuilderDialog, *, desired_w: int) -> int:
    state = dlg._geom  # noqa: SLF001
    step = dlg.current_step
    if step == STEP_FEATURES:
        base_h = scaled_px(ROM_BUILDER_FEATURES_HEIGHT)
        if state.user_features_height is not None:
            return max(scaled_px(ROM_BUILDER_MIN_HEIGHT), state.user_features_height)
        return base_h

    inner = dlg.source_page_content if step == STEP_SOURCE else dlg.output_page_content
    root = dlg.layout()
    horiz_margins = 32
    if root is not None:
        m = root.contentsMargins()
        horiz_margins = m.left() + m.right()
    content_w = max(240, desired_w - horiz_margins - 4)
    chrome_h = _measure_chrome_height(dlg)
    inner_h = _measure_scroll_page_height(inner, content_w=content_w)
    floor_h = scaled_px(ROM_BUILDER_MIN_HEIGHT)
    return max(floor_h, chrome_h + inner_h + scaled_px(_SCROLL_CONTENT_BUFFER))


def _settle_after_show(dlg: RomBuilderDialog) -> None:
    state = dlg._geom  # noqa: SLF001
    state.settling = False
    if dlg._closed or not dlg.isVisible() or state.user_moved:  # noqa: SLF001
        return
    sync_rom_builder_geometry(dlg, recenter=True)


def handle_rom_builder_show(dlg: RomBuilderDialog) -> None:
    state = dlg._geom  # noqa: SLF001
    if not state.shown_once:
        state.shown_once = True
        sync_rom_builder_geometry(dlg, recenter=True)
        state.settling = True
        QTimer.singleShot(0, dlg, lambda: _settle_after_show(dlg))


def record_rom_builder_move(dlg: RomBuilderDialog, event: QMoveEvent) -> None:
    state = dlg._geom  # noqa: SLF001
    if not state.shown_once or not dlg.isVisible() or state.positioning_programmatically:
        return
    if state.settling and event.spontaneous():
        return
    if dlg.pos() in state.expected_positions:
        return
    state.user_moved = True


def record_rom_builder_resize(dlg: RomBuilderDialog, event: QResizeEvent) -> None:
    state = dlg._geom  # noqa: SLF001
    if not state.shown_once or not dlg.isVisible() or state.positioning_programmatically:
        return
    if state.settling and event.spontaneous():
        return
    if dlg.size() in state.expected_sizes:
        return
    state.user_resized = True
    state.user_width = dlg.width()
    if dlg.current_step == STEP_FEATURES:
        state.user_features_height = dlg.height()


@dataclass(frozen=True)
class _ClampContext:
    anchor_center: QPoint | None
    avail: QRect | None
    margins: tuple[int, int, int, int]


def _apply_geometry(
    dlg: RomBuilderDialog,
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

    if target_pos is not None and dlg.isVisible():
        expected_positions.append(target_pos)
        if dlg.pos() != target_pos:
            dlg.move(target_pos)
        expected_positions.append(dlg.pos())

    expected_sizes.append(target_size)
    if dlg.size() != target_size:
        dlg.resize(target_size)
    actual_size = dlg.size()
    expected_sizes.append(actual_size)

    if clamp_ctx.avail is not None and dlg.isVisible() and actual_size != target_size:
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


def sync_rom_builder_geometry(dlg: RomBuilderDialog, *, recenter: bool = False) -> None:
    """Adapt dialog height to the active wizard step while clamping to screen bounds."""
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

    base_min_w = scaled_px(ROM_BUILDER_MIN_WIDTH)
    base_min_h = scaled_px(ROM_BUILDER_MIN_HEIGHT)
    eff_min_w = max(1, min(base_min_w, max_client_w)) if max_client_w is not None else base_min_w
    eff_min_h = max(1, min(base_min_h, max_client_h)) if max_client_h is not None else base_min_h

    with suspend_rom_builder_layout_resize(dlg):
        if dlg.minimumWidth() != eff_min_w or dlg.minimumHeight() != eff_min_h:
            dlg.setMinimumSize(eff_min_w, eff_min_h)

        default_w = scaled_px(ROM_BUILDER_DEFAULT_WIDTH)
        desired_w = (
            max(eff_min_w, state.user_width)
            if (state.user_resized and state.user_width is not None)
            else default_w
        )
        if max_client_w is not None:
            desired_w = min(desired_w, max_client_w)

        desired_h = _desired_step_height(dlg, desired_w=desired_w)

        if avail is not None:
            target_pos, target_size = compute_clamped_dialog_geometry(
                desired_size=QSize(desired_w, desired_h),
                anchor_center=anchor_center,
                available_geometry=avail,
                frame_margins=margins,
            )
        else:
            target_size = QSize(max(eff_min_w, desired_w), max(eff_min_h, desired_h))
            target_pos = None

        _apply_geometry(
            dlg,
            target_size=target_size,
            target_pos=target_pos,
            clamp_ctx=_ClampContext(anchor_center=anchor_center, avail=avail, margins=margins),
        )
