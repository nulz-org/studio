"""Core PySide6 dialogs for the CAN dashboard workbench."""

from __future__ import annotations

from tools.can_dashboard.qt_ui.dialogs.colors_dialog import (
    ColorPickerDialog,
    ColorsDialog,
)
from tools.can_dashboard.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from tools.can_dashboard.qt_ui.dialogs.dynamic_page_dialog import DynamicPageDialog
from tools.can_dashboard.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from tools.can_dashboard.qt_ui.dialogs.events_dialog import EventsDialog
from tools.can_dashboard.qt_ui.dialogs.export_loop_dialog import ExportLoopDialog
from tools.can_dashboard.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from tools.can_dashboard.qt_ui.dialogs.presets_dialog import PresetsDialog
from tools.can_dashboard.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from tools.can_dashboard.qt_ui.dialogs.settings_dialog import SettingsDialog
from tools.can_dashboard.qt_ui.dialogs.update_dialog import UpdateDialog
from tools.can_dashboard.qt_ui.dialogs.virtuals_dialog import VirtualsDialog
from tools.can_dashboard.qt_ui.dialogs.widget_editor import WidgetEditorDialog

__all__ = [
    "ColorPickerDialog",
    "ColorsDialog",
    "DtcManagerDialog",
    "DynamicPageDialog",
    "EcuToolsDialog",
    "EventsDialog",
    "ExportLoopDialog",
    "PluginManagerDialog",
    "PresetsDialog",
    "ProtocolInfoDialog",
    "SettingsDialog",
    "UpdateDialog",
    "VirtualsDialog",
    "WidgetEditorDialog",
]
