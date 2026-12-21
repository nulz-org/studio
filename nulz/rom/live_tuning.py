"""Toolkit-free, vendor-neutral Live Tuning (real-time RAM calibration) contracts.

Defines the shared resource/allocation models, sync-state enum, error type,
and manager protocol implemented by ``LiveTuningProvider`` plugins without
importing PySide6 or any vendor-specific protocol constants.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from nulz.rom.defs import TableDef
from nulz.rom.engine import RomSession


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not raw:
        return MappingProxyType({})
    return MappingProxyType(dict(raw))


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
class LiveResourceUsage:
    """One vendor-neutral resource meter reported by a Live Tuning backend."""

    label: str
    used: int
    total: int
    unit: str = ""

    @property
    def pct(self) -> int:
        if self.total <= 0:
            return 0
        return max(0, min(100, int(round((100.0 * self.used) / self.total))))

    def format_short(self) -> str:
        suffix = f" {self.unit}" if self.unit else ""
        if self.total > 0:
            return f"{self.label}: {self.used}/{self.total}{suffix}"
        return f"{self.label}: {self.used}{suffix}"


@dataclass(frozen=True)
class LiveAllocationItem:
    """One active live-tuned table/overlay allocation reported by a backend."""

    item_id: str
    table_name: str
    rom_addr: int
    length: int
    state: str = "active"
    detail: str = ""
    protocol_meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "protocol_meta", _freeze_mapping(self.protocol_meta))


@dataclass(frozen=True)
class LiveTuningStatus:
    """Immutable snapshot of live-tuning session state for UI and diagnostics."""

    armed: bool = False
    locked_keep_ram: bool = False
    connected: bool = False
    ram_diverged: bool = False
    allocations: tuple[LiveAllocationItem, ...] = ()
    resources: tuple[LiveResourceUsage, ...] = ()
    last_error: str = ""
    fingerprint_hex: str = ""

    @property
    def active_allocation_count(self) -> int:
        return len(self.allocations)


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

    def unmap_item(self, item_id: str) -> LiveTuningStatus:
        ...

    def cell_state(self, rom_addr: int) -> LiveSyncState:
        ...

    def table_state(self, table: TableDef) -> LiveSyncState:
        ...

    def on_bus_disconnect(self) -> None:
        ...

    def on_ecu_reset(self) -> None:
        ...

    def required_telemetry_semantics(self) -> frozenset[str]:
        ...

    def on_telemetry_context(self, values: Mapping[str, Any]) -> None:
        ...

    def close(self) -> None:
        ...


LiveTuningSession = LiveTuningManagerProtocol

__all__ = [
    "LiveAllocationItem",
    "LiveResourceUsage",
    "LiveSyncState",
    "LiveTuningError",
    "LiveTuningManagerProtocol",
    "LiveTuningSession",
    "LiveTuningStateListener",
    "LiveTuningStatus",
]
