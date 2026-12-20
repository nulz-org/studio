"""PySide6 ROM calibration editor extension for the CAN dashboard workbench."""

from nulz.qt_ui.rom.plugin import (
    ROM_DOCK_ID,
    ROM_MENU_ID,
    ROM_WIDGET_SPECS,
    RomWorkbenchPlugin,
    install_rom_plugin,
)

__all__ = [
    "ROM_DOCK_ID",
    "ROM_MENU_ID",
    "ROM_WIDGET_SPECS",
    "RomWorkbenchPlugin",
    "install_rom_plugin",
]
