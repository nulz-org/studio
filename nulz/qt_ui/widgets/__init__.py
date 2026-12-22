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
    from nulz.qt_ui.grid import WidgetFactoryRegistry


def register_telemetry_widgets(registry: WidgetFactoryRegistry) -> WidgetFactoryRegistry:
    """Register all built-in workbench widget types on ``registry``."""
    registry.register("instrument", NumberWidgetCard)
    registry.register("scale", ScaleWidgetCard)
    registry.register("plot", TimePlotWidgetCard)
    registry.register("table", ChannelTableWidgetCard)
    registry.register("bars", CombinedBarsWidgetCard)
    registry.register("timers", AccelTimersWidgetCard)
    registry.register("road_dyno", RoadDynoWidgetCard)
    registry.register("note", NoteWidgetCard)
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
