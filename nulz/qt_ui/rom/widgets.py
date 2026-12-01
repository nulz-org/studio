"""Public facade re-exporting ROM calibration widgets and heatmap helpers."""

from __future__ import annotations

from tools.can_dashboard.qt_ui.rom.card_2d import Rom2DWidgetCard, _Rom2DCurveCanvas
from tools.can_dashboard.qt_ui.rom.card_3d import Rom3DWidgetCard, _Rom3DSurfaceCanvas
from tools.can_dashboard.qt_ui.rom.card_params import RomParamsWidgetCard
from tools.can_dashboard.qt_ui.rom.heatmap import delta_color, heatmap_color
from tools.can_dashboard.qt_ui.rom.table_canvas import _RomTableCanvas

__all__ = [
    "Rom2DWidgetCard",
    "Rom3DWidgetCard",
    "RomParamsWidgetCard",
    "_Rom2DCurveCanvas",
    "_Rom3DSurfaceCanvas",
    "_RomTableCanvas",
    "delta_color",
    "heatmap_color",
]
