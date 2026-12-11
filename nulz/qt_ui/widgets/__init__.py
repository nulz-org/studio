"""Pure CPU-raster QPainter telemetry widgets registered via WidgetFactoryRegistry."""

from __future__ import annotations

from tools.can_dashboard.qt_ui.grid import WidgetFactoryRegistry
from tools.can_dashboard.qt_ui.widgets.bars import CombinedBarsWidgetCard
from tools.can_dashboard.qt_ui.widgets.channel_table import ChannelTableWidgetCard
from tools.can_dashboard.qt_ui.widgets.note import NoteWidgetCard
from tools.can_dashboard.qt_ui.widgets.number_scale import (
    NumberWidgetCard,
    ScaleWidgetCard,
)
from tools.can_dashboard.qt_ui.widgets.road_dyno import RoadDynoWidgetCard
from tools.can_dashboard.qt_ui.widgets.time_plot import TimePlotWidgetCard
from tools.can_dashboard.qt_ui.widgets.timers import AccelTimersWidgetCard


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
