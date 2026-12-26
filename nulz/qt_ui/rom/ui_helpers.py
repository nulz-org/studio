"""Shared window, toast, chat attachment, and live-tuning lookup helpers for ROM widgets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

from nulz.rom.live_tuning import LiveSyncState, LiveTuningManagerProtocol, LiveTuningStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtWidgets import QWidget

    from nulz.rom.defs import TableDef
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


def safe_live_status(mgr: LiveTuningManagerProtocol | None) -> LiveTuningStatus:
    """Read ``LiveTuningStatus`` from ``mgr`` whether exposed as a property or method."""
    if mgr is None:
        return LiveTuningStatus()
    raw: object = getattr(mgr, "status", None)
    if callable(raw):
        res = raw()
        return res if isinstance(res, LiveTuningStatus) else LiveTuningStatus()
    if isinstance(raw, LiveTuningStatus):
        return raw
    return LiveTuningStatus()


def is_live_tuning_status_active(status: LiveTuningStatus) -> bool:
    """Return True when live tuning is armed or has active/diverged ECU RAM state."""
    return bool(
        status.armed
        or status.locked_keep_ram
        or status.ram_diverged
        or status.active_allocation_count > 0
    )


def is_live_tuning_active(
    mgr: LiveTuningManagerProtocol | None,
    session: RomSession | None,
) -> bool:
    """Return True when ``mgr`` matches ``session`` and has active live-tuning or RAM state."""
    if mgr is None or session is None or mgr.session is not session:
        return False
    return bool(getattr(mgr, "armed", False)) or is_live_tuning_status_active(safe_live_status(mgr))


def safe_table_live_state(
    mgr: LiveTuningManagerProtocol | None,
    session: RomSession | None,
    tbl: TableDef,
) -> LiveSyncState:
    """Query the live-sync state of ``tbl`` safely when ``mgr`` matches ``session``."""
    if mgr is None or session is None or mgr.session is not session:
        return LiveSyncState.IDLE
    try:
        return mgr.table_state(tbl)
    except KeyError:
        return LiveSyncState.IDLE
    except TypeError:
        table_state_fn = cast("Callable[[object], LiveSyncState]", mgr.table_state)
        try:
            return table_state_fn(tbl.id)
        except (KeyError, TypeError):
            return LiveSyncState.IDLE
