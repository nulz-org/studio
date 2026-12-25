"""Pure CPU-raster QPainter telemetry widgets registered via WidgetFactoryRegistry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.qt_ui.widgets.bars import CombinedBarsWidgetCard
from nulz.qt_ui.widgets.channel_table import ChannelTableWidgetCard
from nulz.qt_ui.widgets.note import NoteWidgetCard
from nulz.qt_ui.widgets.number_scale import (
    NumberWidgetCard,
    ScaleWidgetCard,
)
from nulz.qt_ui.widgets.road_dyno import RoadDynoWidgetCard
from nulz.qt_ui.widgets.time_plot import TimePlotWidgetCard
from nulz.qt_ui.widgets.timers import AccelTimersWidgetCard

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtWidgets import QWidget

    from nulz.qt_ui.grid import WidgetFactoryRegistry
    from nulz.qt_ui.services import DialogService
    from nulz.workspace import WidgetSpec


def register_telemetry_widgets(
    registry: WidgetFactoryRegistry,
    *,
    dialogs_provider: Callable[[], DialogService] | None = None,
) -> WidgetFactoryRegistry:
    """Register all built-in workbench widget types on ``registry``."""
    registry.register("instrument", NumberWidgetCard)
    registry.register("scale", ScaleWidgetCard)
    registry.register("plot", TimePlotWidgetCard)
    registry.register("table", ChannelTableWidgetCard)
    registry.register("bars", CombinedBarsWidgetCard)
    registry.register("timers", AccelTimersWidgetCard)
    registry.register("road_dyno", RoadDynoWidgetCard)
    if dialogs_provider is None:
        registry.register("note", NoteWidgetCard)
    else:

        def _make_note(
            spec: WidgetSpec,
            parent: QWidget | None = None,
        ) -> NoteWidgetCard:
            return NoteWidgetCard(spec, parent, dialogs_provider=dialogs_provider)

        registry.register("note", _make_note)
    return registry


__all__ = [
    "AccelTimersWidgetCard",
    "ChannelTableWidgetCard",
    "CombinedBarsWidgetCard",
    "NoteWidgetCard",
    "NumberWidgetCard",
    "RoadDynoWidgetCard",
    "ScaleWidgetCard",
    "TimePlotWidgetCard",
    "register_telemetry_widgets",
]
