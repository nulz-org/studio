"""Live-tuning runtime contracts and toolkit-free status/provider helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, cast

from nulz_studio_sdk.live_tuning import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningError,
    LiveTuningManagerProtocol,
    LiveTuningSession,
    LiveTuningStateListener,
    LiveTuningStatus,
)

if TYPE_CHECKING:
    from nulz.rom.engine import RomSession
    from nulz.rom.models import TableDef


def _iter_non_text(raw: object) -> Iterable[object]:
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        return raw
    return ()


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
    if mgr is None or session is None or getattr(mgr, "session", None) is not session:
        return False
    return bool(getattr(mgr, "armed", False)) or is_live_tuning_status_active(safe_live_status(mgr))


def safe_table_live_state(
    mgr: LiveTuningManagerProtocol | None,
    session: RomSession | None,
    tbl: TableDef,
) -> LiveSyncState:
    """Query the live-sync state of ``tbl`` safely when ``mgr`` matches ``session``."""
    if mgr is None or session is None or getattr(mgr, "session", None) is not session:
        return LiveSyncState.IDLE
    try:
        state: object = mgr.table_state(tbl)
    except KeyError:
        return LiveSyncState.IDLE
    except TypeError:
        table_state_fn = cast("Callable[[object], object]", mgr.table_state)
        try:
            state = table_state_fn(tbl.id)
        except (KeyError, TypeError):
            return LiveSyncState.IDLE
    return state if isinstance(state, LiveSyncState) else LiveSyncState.IDLE


def find_live_tuning_provider(
    plugin_host: object | None,
    session: RomSession | None,
) -> object | None:
    """Return the first registered live-tuning provider matching ``session``, or ``None``."""
    if plugin_host is None or session is None or session.definition.live_tuning is None:
        return None
    registry = getattr(plugin_host, "live_tuning_providers", None)
    if registry is None:
        return None
    for_rom = getattr(registry, "for_rom", None)
    if callable(for_rom):
        matches = tuple(_iter_non_text(for_rom(session.definition)))
        return matches[0] if matches else None
    providers_fn = getattr(registry, "providers", None)
    if not callable(providers_fn):
        return None
    for provider in _iter_non_text(providers_fn()):
        supports = getattr(provider, "supports_rom", None)
        if callable(supports) and supports(session.definition):
            return provider
    return None


__all__ = [
    "LiveAllocationItem",
    "LiveResourceUsage",
    "LiveSyncState",
    "LiveTuningError",
    "LiveTuningManagerProtocol",
    "LiveTuningSession",
    "LiveTuningStateListener",
    "LiveTuningStatus",
    "find_live_tuning_provider",
    "is_live_tuning_active",
    "is_live_tuning_status_active",
    "safe_live_status",
    "safe_table_live_state",
]
