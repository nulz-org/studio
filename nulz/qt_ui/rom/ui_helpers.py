"""Shared window, toast, chat attachment, and live-tuning lookup helpers for ROM widgets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from nulz.rom.live_tuning import (
    LiveTuningManagerProtocol,
    LiveTuningStatus,
    is_live_tuning_active,
    is_live_tuning_status_active,
    safe_live_status,
    safe_table_live_state,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

    from nulz.rom.engine import RomSession


@runtime_checkable
class _ToastStackProtocol(Protocol):
    def push(self, _message: str, /) -> object: ...


@runtime_checkable
class _AgentPluginProtocol(Protocol):
    def attach_to_chat(self, _attachment: object, /) -> object: ...


def push_window_toast(widget: QWidget, message: str) -> None:
    """Push a toast notification on the owning main window when available."""
    win = widget.window()
    toasts = getattr(win, "toasts", None)
    if isinstance(toasts, _ToastStackProtocol):
        toasts.push(message)


def window_dialog_dir(widget: QWidget, key: str) -> str:
    """Return the remembered file dialog directory from the owning main window."""
    win = widget.window()
    fn = getattr(win, "dialog_dir", None)
    if callable(fn):
        res = fn(key)
        return str(res) if res is not None else ""
    return ""


def remember_window_dialog_dir(widget: QWidget, key: str, path: str) -> None:
    """Persist the chosen file dialog directory on the owning main window."""
    win = widget.window()
    fn = getattr(win, "remember_dialog_dir", None)
    if callable(fn):
        fn(key, path)


def has_agent_plugin(widget: QWidget) -> bool:
    """Return True when the owning main window hosts an AI agent plugin."""
    win = widget.window()
    return getattr(win, "agent_plugin", None) is not None


def attach_rom_table_to_chat(
    widget: QWidget,
    table_id: str,
    *,
    cells: list[tuple[int, int]] | None = None,
) -> None:
    """Attach a ROM table (and optional cell selection) to the AI chat dock."""
    win = widget.window()
    agent_plugin = getattr(win, "agent_plugin", None)
    if not isinstance(agent_plugin, _AgentPluginProtocol):
        return
    # Circular import: element_picker imports table_canvas and tree_dock.
    from nulz.qt_ui.agent.element_picker import build_rom_attachment  # noqa: PLC0415

    att = build_rom_attachment(win, table_id, cells=cells)
    if att is not None:
        agent_plugin.attach_to_chat(att)


@dataclass(frozen=True)
class LiveTuningUiState:
    """Unified UI gating snapshot for Live Tuning menus, topbar pill, and popover."""

    session: RomSession | None
    mgr: LiveTuningManagerProtocol | None
    status: LiveTuningStatus
    available: bool
    active: bool


def safe_live_error_text(mgr: LiveTuningManagerProtocol | None) -> str:
    """Read the last error string from ``mgr`` or its status snapshot safely."""
    if mgr is None:
        return ""
    direct = getattr(mgr, "last_error", "")
    if direct:
        return str(direct)
    try:
        return str(safe_live_status(mgr).last_error or "")
    except Exception:  # noqa: BLE001
        return ""


__all__ = [
    "LiveTuningUiState",
    "attach_rom_table_to_chat",
    "has_agent_plugin",
    "is_live_tuning_active",
    "is_live_tuning_status_active",
    "push_window_toast",
    "remember_window_dialog_dir",
    "safe_live_error_text",
    "safe_live_status",
    "safe_table_live_state",
    "window_dialog_dir",
]
