"""Core PySide6 dialogs for the CAN dashboard workbench."""

from __future__ import annotations

from nulz.qt_ui.dialogs.about_dialog import AboutDialog
from nulz.qt_ui.dialogs.colors_dialog import (
    ColorPickerDialog,
    ColorsDialog,
)
from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
from nulz.qt_ui.dialogs.dynamic_watch_dialog import DynamicWatchDialog
from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog
from nulz.qt_ui.dialogs.events_dialog import EventsDialog
from nulz.qt_ui.dialogs.export_loop_dialog import ExportLoopDialog
from nulz.qt_ui.dialogs.plugins_dialog import PluginManagerDialog
from nulz.qt_ui.dialogs.presets_dialog import PresetsDialog
from nulz.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from nulz.qt_ui.dialogs.protocol_params_dialog import ProtocolParametersDialog
from nulz.qt_ui.dialogs.service_functions_dialog import ServiceFunctionsDialog
from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
from nulz.qt_ui.dialogs.update_dialog import UpdateDialog
from nulz.qt_ui.dialogs.virtuals_dialog import VirtualsDialog
from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog

__all__ = [
    "AboutDialog",
    "ColorPickerDialog",
    "ColorsDialog",
    "DtcManagerDialog",
    "DynamicWatchDialog",
    "EcuToolsDialog",
    "EventsDialog",
    "ExportLoopDialog",
    "PluginManagerDialog",
    "PresetsDialog",
    "ProtocolInfoDialog",
    "ProtocolParametersDialog",
    "ServiceFunctionsDialog",
    "SettingsDialog",
    "UpdateDialog",
    "VirtualsDialog",
    "WidgetEditorDialog",
]
