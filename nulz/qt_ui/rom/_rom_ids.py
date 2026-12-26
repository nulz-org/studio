"""Neutral UI identifier registration helpers for near-limit ROM UI modules."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.qt_ui.rom.card_3d import Rom3DWidgetCard


def tag_rom3d_card(card: Rom3DWidgetCard) -> None:
    """Attach stable ``ui_id`` properties to a ``Rom3DWidgetCard``."""
    set_ui_ids(
        (
            (card.surface_btn, "rom3d.surface_btn"),
            (card.heat_btn, "rom3d.heat_btn"),
            (card.cross_btn, "rom3d.cross_btn"),
            (card.trail_btn, "rom3d.trail_btn"),
            (card.hits_btn, "rom3d.hits_btn"),
            (card.view_mode_btn, "rom3d.view_mode_btn"),
            (card.fit_btn, "rom3d.fit_btn"),
            (card.table_canvas, "rom3d.table_canvas"),
            (card.surface_canvas, "rom3d.surface_canvas"),
            (card.edit_mode_btn, "rom3d.edit_mode_btn"),
            (card.proj_btn, "rom3d.proj_btn"),
            (card.reset_cam_btn, "rom3d.reset_cam_btn"),
        )
    )
