"""Toolkit-free, vendor-neutral Live Tuning (real-time RAM calibration) contracts.

Defines the shared status models, sync-state enum, error type, and manager
protocol implemented by ``LiveTuningProvider`` plugins without importing PySide6
or any vendor-specific protocol constants.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Protocol, runtime_checkable

from nulz.rom.defs import TableDef
from nulz.rom.engine import RomSession


class LiveSyncState(str, Enum):
    """Per-offset or per-table live RAM synchronization state."""

    IDLE = "idle"
    PENDING = "pending"
    SYNCED = "synced"
    FAILED = "failed"


class LiveTuningError(RuntimeError):
    """Raised when a live-tuning control operation fails or violates a safety gate."""

    def __init__(self, message: str, *, status: Any = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class LiveSlotAllocation:
    """One active ROM-to-RAM redirect slot tracked in the ECU pool."""

    slot: int
    rom_addr: int
    pool_off: int
    length: int
    flags: int
    gen: int
    table_name: str


@dataclass(frozen=True)
class LiveTuningStatus:
    """Immutable snapshot of live-tuning session state for UI and diagnostics."""

    armed: bool = False
    locked_keep_ram: bool = False
    connected: bool = False
    ram_diverged: bool = False
    active_slots: tuple[LiveSlotAllocation, ...] = ()
    pool_used: int = 0
    pool_size: int = 0
    last_error: str = ""
    fingerprint_hex: str = ""

    @property
    def active_slot_count(self) -> int:
        return len(self.active_slots)


LiveTuningStateListener = Callable[[LiveTuningStatus], None]


@runtime_checkable
class LiveTuningManagerProtocol(Protocol):
    """Runtime contract implemented by plugin-provided live-tuning session managers."""

    @property
    def armed(self) -> bool:
        ...

    @property
    def status(self) -> LiveTuningStatus:
        ...

    @property
    def session(self) -> RomSession:
        ...

    def add_listener(self, listener: LiveTuningStateListener) -> None:
        ...

    def remove_listener(self, listener: LiveTuningStateListener) -> None:
        ...

    def arm(self, session_key: int | None = None) -> LiveTuningStatus:
        ...

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        ...

    def revert_all(self) -> LiveTuningStatus:
        ...

    def readback_verify_all(self) -> tuple[bool, list[str]]:
        ...

    def reconnect_sync(self) -> LiveTuningStatus:
        ...

    def unmap_slot(self, slot: int) -> LiveTuningStatus:
        ...

    def cell_state(self, rom_addr: int) -> LiveSyncState:
        ...

    def table_state(self, table: TableDef) -> LiveSyncState:
        ...

    def on_bus_disconnect(self) -> None:
        ...

    def on_ecu_reset(self) -> None:
        ...

    def on_active_map_slot_changed(self, map_slot: int | None) -> None:
        ...

    def close(self) -> None:
        ...


LiveTuningSession = LiveTuningManagerProtocol

__all__ = [
    "LiveSlotAllocation",
    "LiveSyncState",
    "LiveTuningError",
    "LiveTuningManagerProtocol",
    "LiveTuningSession",
    "LiveTuningStateListener",
    "LiveTuningStatus",
]
