"""GUI-thread-safe delivery and clean teardown for plugin UI CAN RX and bus lifecycle hooks."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.shell import DashboardMainWindow

LOG = logging.getLogger(__name__)


class _UiBusLifecycleBridge(QObject):
    """Marshals background-thread bus lifecycle events onto the Qt GUI thread."""

    lifecycle_event = Signal(str)


class UiBusHooks:
    """Owns GUI-thread CAN RX and bus lifecycle subscriptions for ``UiPluginContext``."""

    def __init__(self, window: DashboardMainWindow) -> None:
        self._window = window
        self._bridge = _UiBusLifecycleBridge(window)
        self._bridge.lifecycle_event.connect(
            self._on_lifecycle_on_gui_thread,
            Qt.ConnectionType.AutoConnection,
        )
        self._can_rx_wrappers: dict[Callable[[int, bytes], None], Callable[[int, bytes], None]] = {}
        self._lifecycle_listeners: list[Callable[[str], None]] = []
        self._lifecycle_hooked: bool = False

    def register_can_rx_listener(
        self,
        arb_id: int | None,
        fn: Callable[[int, bytes], None],
        *,
        live_only: bool = True,
    ) -> None:
        if self._window.closed:
            return
        wrapper = self._can_rx_wrappers.get(fn)
        if wrapper is None:

            def _guarded(
                rx_arb_id: int,
                payload: bytes,
                cb: Callable[[int, bytes], None] = fn,
            ) -> None:
                if self._window.closed or cb not in self._can_rx_wrappers:
                    return
                cb(rx_arb_id, payload)

            wrapper = _guarded
            self._can_rx_wrappers[fn] = wrapper
        self._window.controller.add_pump_can_rx_listener(
            arb_id,
            wrapper,
            live_only=bool(live_only),
        )

    def unregister_can_rx_listener(self, fn: Callable[[int, bytes], None]) -> None:
        wrapper = self._can_rx_wrappers.pop(fn, None)
        if wrapper is not None:
            self._window.controller.remove_pump_can_rx_listener(wrapper)

    def register_bus_lifecycle_listener(self, fn: Callable[[str], None]) -> None:
        if self._window.closed:
            return
        if fn not in self._lifecycle_listeners:
            self._lifecycle_listeners.append(fn)
        if not self._lifecycle_hooked:
            self._lifecycle_hooked = True
            self._window.controller.add_bus_lifecycle_listener(self._on_controller_lifecycle)

    def unregister_bus_lifecycle_listener(self, fn: Callable[[str], None]) -> None:
        with contextlib.suppress(ValueError):
            self._lifecycle_listeners.remove(fn)
        if not self._lifecycle_listeners and self._lifecycle_hooked:
            self._lifecycle_hooked = False
            self._window.controller.remove_bus_lifecycle_listener(self._on_controller_lifecycle)

    def _on_controller_lifecycle(self, event: str) -> None:
        if self._window.closed or not self._lifecycle_listeners:
            return
        with contextlib.suppress(RuntimeError):
            self._bridge.lifecycle_event.emit(str(event))

    def _is_closed(self) -> bool:
        return bool(self._window.closed)

    def _on_lifecycle_on_gui_thread(self, event: str) -> None:
        if self._is_closed():
            return
        for cb in tuple(self._lifecycle_listeners):
            if self._is_closed() or cb not in self._lifecycle_listeners:
                continue
            try:
                cb(event)
            except Exception:
                LOG.exception("UI bus lifecycle listener failed for %s", event)

    def shutdown(self) -> None:
        """Detach all UI CAN RX and bus lifecycle listeners before controller teardown."""
        wrappers = list(self._can_rx_wrappers.values())
        self._can_rx_wrappers.clear()
        for wrapper in wrappers:
            with contextlib.suppress(Exception):
                self._window.controller.remove_pump_can_rx_listener(wrapper)
        self._lifecycle_listeners.clear()
        if self._lifecycle_hooked:
            self._lifecycle_hooked = False
            with contextlib.suppress(Exception):
                self._window.controller.remove_bus_lifecycle_listener(self._on_controller_lifecycle)
        with contextlib.suppress(RuntimeError, TypeError):
            self._bridge.lifecycle_event.disconnect(self._on_lifecycle_on_gui_thread)


__all__ = ["UiBusHooks"]
