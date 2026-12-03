"""WorkbenchBridge contract and toolkit-free HeadlessWorkbenchBridge."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, TypeVar

from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.mcp.errors import BridgeClosedError
from tools.can_dashboard.raw_bus import RawBusMonitor
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.rom.tracker import RomLiveTracker
from tools.can_dashboard.workspace import Workspace

T = TypeVar("T")


@dataclass(frozen=True)
class UiFocusSnapshot:
    """Live operator UI focus and selection visible to both embedded and external MCP agents."""

    active_tab_id: str | None = None
    active_tab_name: str | None = None
    focused_widget_id: str | None = None
    focused_widget_type: str | None = None
    active_rom_table_id: str | None = None
    selected_rom_cells: tuple[tuple[int, int], ...] = ()
    visible_docks: tuple[str, ...] = ()
    theme: str = "dark"
    rom_compare_view: str = "current"
    health_footer_expanded: bool = False
    fps_overlay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_tab_id": self.active_tab_id,
            "active_tab_name": self.active_tab_name,
            "focused_widget_id": self.focused_widget_id,
            "focused_widget_type": self.focused_widget_type,
            "active_rom_table_id": self.active_rom_table_id,
            "selected_rom_cells": [list(cell) for cell in self.selected_rom_cells],
            "visible_docks": list(self.visible_docks),
            "theme": self.theme,
            "rom_compare_view": self.rom_compare_view,
            "health_footer_expanded": self.health_footer_expanded,
            "fps_overlay": self.fps_overlay,
        }


class WorkbenchBridge(Protocol):
    """Thread-safe bridge from background MCP threads onto the workbench owner."""

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        """Execute ``fn`` on the workbench owner thread and return its result."""
        ...

    def controller(self) -> DashboardController:
        ...

    def workspace(self) -> Workspace:
        ...

    def rom_session(self) -> RomSession | None:
        ...

    def rom_tracker(self) -> RomLiveTracker | None:
        ...

    def raw_bus_monitor(self) -> RawBusMonitor:
        ...

    def ui_focus(self) -> UiFocusSnapshot:
        ...


class HeadlessWorkbenchBridge:
    """Direct synchronous WorkbenchBridge for toolkit-free unit and integration tests."""

    def __init__(
        self,
        controller: DashboardController,
        *,
        workspace: Workspace | None = None,
        rom_session: RomSession | None = None,
        rom_tracker: RomLiveTracker | None = None,
        ui_focus: UiFocusSnapshot | None = None,
    ) -> None:
        self._controller = controller
        self._workspace = workspace
        self._rom_session = rom_session
        self._rom_tracker = rom_tracker
        self._ui_focus = ui_focus or UiFocusSnapshot(theme=controller.settings.theme)
        self._closed = False

    def set_rom_session(self, session: RomSession | None) -> None:
        self._rom_session = session

    def set_rom_tracker(self, tracker: RomLiveTracker | None) -> None:
        self._rom_tracker = tracker

    def set_workspace(self, workspace: Workspace) -> None:
        self._workspace = workspace

    def set_ui_focus(self, focus: UiFocusSnapshot) -> None:
        self._ui_focus = focus

    def close(self) -> None:
        self._closed = True

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        del timeout_s
        if self._closed or self._controller.closing:
            raise BridgeClosedError("Dashboard bridge is closed.")
        return fn()

    def controller(self) -> DashboardController:
        return self._controller

    def workspace(self) -> Workspace:
        if self._workspace is not None:
            return self._workspace
        from tools.can_dashboard import settings as dashboard_settings

        return dashboard_settings.effective_workspace(self._controller.settings)

    def rom_session(self) -> RomSession | None:
        return self._rom_session

    def rom_tracker(self) -> RomLiveTracker | None:
        return self._rom_tracker

    def raw_bus_monitor(self) -> RawBusMonitor:
        return self._controller.raw_bus_monitor

    def ui_focus(self) -> UiFocusSnapshot:
        focus = self._ui_focus
        ws = self.workspace()
        active_tab = ws.active_tab
        if focus.active_tab_id is None and active_tab is not None:
            return UiFocusSnapshot(
                active_tab_id=active_tab.id,
                active_tab_name=active_tab.name,
                focused_widget_id=focus.focused_widget_id,
                focused_widget_type=focus.focused_widget_type,
                active_rom_table_id=focus.active_rom_table_id,
                selected_rom_cells=focus.selected_rom_cells,
                visible_docks=focus.visible_docks,
                theme=self._controller.settings.theme,
                rom_compare_view=focus.rom_compare_view,
                health_footer_expanded=focus.health_footer_expanded,
                fps_overlay=bool(self._controller.settings.show_fps_overlay),
            )
        return focus
