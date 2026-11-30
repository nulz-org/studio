"""Core PySide6 dialogs for the CAN dashboard workbench."""

from __future__ import annotations

from tools.can_dashboard.qt_ui.dialogs.dynamic_page_dialog import DynamicPageDialog
from tools.can_dashboard.qt_ui.dialogs.events_dialog import EventsDialog
from tools.can_dashboard.qt_ui.dialogs.export_loop_dialog import ExportLoopDialog
from tools.can_dashboard.qt_ui.dialogs.live_feed_dialog import LiveFeedDialog
from tools.can_dashboard.qt_ui.dialogs.presets_dialog import PresetsDialog
from tools.can_dashboard.qt_ui.dialogs.protocol_info_dialog import ProtocolInfoDialog
from tools.can_dashboard.qt_ui.dialogs.settings_dialog import SettingsDialog

__all__ = [
    "DynamicPageDialog",
    "EventsDialog",
    "ExportLoopDialog",
    "LiveFeedDialog",
    "PresetsDialog",
    "ProtocolInfoDialog",
    "SettingsDialog",
]
