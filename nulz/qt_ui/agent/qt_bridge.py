"""Thread-safe QtWorkbenchBridge marshaling MCP calls onto the Qt main thread."""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from typing import TYPE_CHECKING, Callable, TypeVar

from PySide6.QtCore import QObject, Qt, QThread, Signal

from tools.can_dashboard.controller import DashboardController
from tools.can_dashboard.mcp.bridge import UiFocusSnapshot
from tools.can_dashboard.mcp.errors import BridgeClosedError, McpToolError
from tools.can_dashboard.raw_bus import RawBusMonitor
from tools.can_dashboard.rom.engine import RomSession
from tools.can_dashboard.rom.tracker import RomLiveTracker
from tools.can_dashboard.workspace import Workspace

if TYPE_CHECKING:
    from tools.can_dashboard.qt_ui.shell import DashboardMainWindow

T = TypeVar("T")


class QtWorkbenchBridge(QObject):
    """Marshal background MCP tool calls safely onto the Qt main UI thread."""

    _dispatch_requested = Signal(object)

    def __init__(self, window: DashboardMainWindow) -> None:
        super().__init__(window)
        self.window = window
        self._closed = False
        self._dispatch_requested.connect(
            self._run_dispatched,
            Qt.ConnectionType.QueuedConnection,
        )

    def close(self) -> None:
        self._closed = True

    def _is_closed(self) -> bool:
        return bool(
            self._closed
            or getattr(self.window, "closed", False)
            or self.window.controller.closing
        )

    def _run_dispatched(self, payload: tuple[Callable[[], object], Future]) -> None:
        fn, future = payload
        if future.cancelled():
            return
        if self._is_closed():
            future.set_exception(BridgeClosedError("Dashboard window is closing."))
            return
        try:
            future.set_result(fn())
        except BaseException as error:
            future.set_exception(error)

    def invoke(self, fn: Callable[[], T], *, timeout_s: float = 15.0) -> T:
        if self._is_closed():
            raise BridgeClosedError("Dashboard window is closing.")
        if QThread.currentThread() == self.thread():
            return fn()
        future: Future = Future()
        self._dispatch_requested.emit((fn, future))
        try:
            return future.result(timeout=timeout_s)
        except FutureTimeoutError as error:
            future.cancel()
            raise McpToolError(
                f"Timed out waiting {timeout_s:.1f}s for the Qt UI thread."
            ) from error

    def controller(self) -> DashboardController:
        return self.window.controller

    def workspace(self) -> Workspace:
        return self.window.workspace

    def rom_session(self) -> RomSession | None:
        rom_plugin = getattr(self.window, "rom_plugin", None)
        return getattr(rom_plugin, "session", None)

    def rom_tracker(self) -> RomLiveTracker | None:
        rom_plugin = getattr(self.window, "rom_plugin", None)
        return getattr(rom_plugin, "tracker", None)

    def raw_bus_monitor(self) -> RawBusMonitor:
        return self.window.controller.raw_bus_monitor

    def ui_focus(self) -> UiFocusSnapshot:
        ws = self.window.workspace
        active_tab = ws.active_tab
        canvas = self.window.workspace_area.canvas
        focused_id = getattr(canvas, "_selected_id", None)
        cards = getattr(canvas, "_cards", {})
        focused_card = cards.get(focused_id) if focused_id else None
        focused_type = (
            focused_card.spec.type if focused_card is not None else None
        )

        active_rom_table_id: str | None = None
        selected_rom_cells: tuple[tuple[int, int], ...] = ()
        candidate_cards = []
        if focused_card is not None:
            candidate_cards.append(focused_card)
        for card in cards.values():
            if card is not focused_card:
                candidate_cards.append(card)
        for card in candidate_cards:
            body = getattr(card, "body", None)
            table_id = getattr(body, "table_id", None)
            if not table_id:
                opts = getattr(card.spec, "options", None) or {}
                raw_tid = opts.get("table_id")
                table_id = raw_tid if isinstance(raw_tid, str) and raw_tid else None
            if table_id:
                active_rom_table_id = table_id
                tcanvas = getattr(body, "table_canvas", None)
                if tcanvas is not None and hasattr(tcanvas, "selected_cells"):
                    selected_rom_cells = tuple(
                        (int(r), int(c)) for r, c in tcanvas.selected_cells()
                    )
                break

        visible_docks = tuple(
            spec.dock_id
            for spec in self.window.dock_registry.all()
            if self.window.dock_host.is_dock_visible(spec.dock_id)
        )
        rom_plugin = getattr(self.window, "rom_plugin", None)
        compare_view = str(getattr(rom_plugin, "_compare_view", "current"))
        footer = getattr(self.window, "footer", None)

        return UiFocusSnapshot(
            active_tab_id=active_tab.id if active_tab is not None else None,
            active_tab_name=active_tab.name if active_tab is not None else None,
            focused_widget_id=focused_id if isinstance(focused_id, str) else None,
            focused_widget_type=focused_type,
            active_rom_table_id=active_rom_table_id,
            selected_rom_cells=selected_rom_cells,
            visible_docks=visible_docks,
            theme=self.window.controller.settings.theme,
            rom_compare_view=compare_view,
            health_footer_expanded=bool(getattr(footer, "expanded", False)),
            fps_overlay=bool(self.window.controller.settings.show_fps_overlay),
        )
