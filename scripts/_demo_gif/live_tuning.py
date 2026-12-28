"""Deterministic in-memory LiveTuningProvider and manager for demo captures."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from nulz.rom.live_tuning import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningStateListener,
    LiveTuningStatus,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz_studio_sdk.rom import TableDefProtocol

    from nulz.rom.defs import RomDefinition, TableDef
    from nulz.rom.engine import RomSession, Transaction


class DemoLiveTuningManager:
    """Deterministic in-memory ``LiveTuningManagerProtocol`` for demo captures."""

    def __init__(self, session: RomSession, controller: object) -> None:
        self._session = session
        self._controller = controller
        rom_meta = session.definition.live_tuning
        pm = rom_meta.protocol_meta if rom_meta is not None else {}
        self._max_slots = int(pm.get("max_slots", 8))
        self._pool_size = int(pm.get("pool_size", 1024))
        self._armed = False
        self._locked_keep_ram = False
        self._connected = True
        self._ram_diverged = False
        self._last_error = ""
        self._fingerprint_hex = "EC01A55A"
        self._slots: dict[str, LiveAllocationItem] = {}
        self._ram_bytes: dict[int, int] = {}
        self._cell_states: dict[int, LiveSyncState] = {}
        self._listeners: list[LiveTuningStateListener] = []
        self._session.add_transaction_listener(self._on_transaction)

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def session(self) -> RomSession:
        return self._session

    @property
    def status(self) -> LiveTuningStatus:
        ordered = tuple(self._slots[k] for k in sorted(self._slots))
        pool_used = sum(s.length for s in ordered)
        return LiveTuningStatus(
            armed=self._armed,
            locked_keep_ram=self._locked_keep_ram,
            connected=self._connected,
            ram_diverged=self._ram_diverged,
            allocations=ordered,
            resources=(
                LiveResourceUsage("Slots", len(ordered), self._max_slots),
                LiveResourceUsage("RAM Pool", pool_used, self._pool_size, "B"),
            ),
            last_error=self._last_error,
            fingerprint_hex=self._fingerprint_hex,
        )

    def _emit(self) -> None:
        snap = self.status
        for cb in tuple(self._listeners):
            cb(snap)

    def add_listener(self, listener: LiveTuningStateListener) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: LiveTuningStateListener) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(listener)

    def _table_for_offset(self, offset: int) -> TableDef | None:
        for tbl in self._session.definition.tables:
            for base in tbl.all_addresses:
                if base <= offset < base + max(1, tbl.byte_length):
                    return tbl
        return None

    def _slot_for_rom_addr(self, rom_addr: int) -> LiveAllocationItem | None:
        for alloc in self._slots.values():
            if alloc.rom_addr == rom_addr:
                return alloc
        return None

    def _on_transaction(self, tx: Transaction, _kind: str) -> None:
        if not self._armed:
            return
        for ch in tx.changes:
            tbl = self._table_for_offset(ch.offset)
            meta = tbl.live_tuning if tbl is not None else None
            if tbl is None or meta is None or not meta.is_live_tunable:
                return
            if meta.mode != "direct_scalar" and self._slot_for_rom_addr(tbl.address) is None:
                slot_idx = 0
                while f"slot:{slot_idx}" in self._slots:
                    slot_idx += 1
                pool_off = sum(s.length for s in self._slots.values())
                self._slots[f"slot:{slot_idx}"] = LiveAllocationItem(
                    item_id=f"slot:{slot_idx}",
                    table_name=tbl.name,
                    rom_addr=tbl.address,
                    length=tbl.byte_length,
                    state="active",
                    detail=f"slot #{slot_idx}",
                    protocol_meta={"slot": slot_idx, "pool_off": pool_off},
                )
                for idx in range(tbl.byte_length):
                    addr = tbl.address + idx
                    self._ram_bytes[addr] = self._session.working[addr]
            for idx, bval in enumerate(ch.after):
                addr = ch.offset + idx
                self._ram_bytes[addr] = bval
                self._cell_states[addr] = LiveSyncState.SYNCED
        self._last_error = ""
        self._emit()

    def arm(self, session_key: int | None = None) -> LiveTuningStatus:
        del session_key
        self._armed = True
        self._locked_keep_ram = False
        self._connected = True
        self._ram_diverged = False
        self._last_error = ""
        self._emit()
        return self.status

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        del session_key
        if revert:
            return self.revert_all()
        self._armed = False
        self._locked_keep_ram = bool(lock_keep_ram)
        self._last_error = ""
        self._emit()
        return self.status

    def revert_all(self) -> LiveTuningStatus:
        self._armed = False
        self._locked_keep_ram = False
        self._ram_diverged = False
        self._last_error = ""
        self._slots.clear()
        self._ram_bytes.clear()
        self._cell_states.clear()
        self._emit()
        return self.status

    def readback_verify_all(self) -> tuple[bool, list[str]]:
        errors = [
            f"mismatch at 0x{addr:04X}: ram={expected} working={self._session.working[addr]}"
            for addr, expected in sorted(self._ram_bytes.items())
            if self._session.working[addr] != expected
        ]
        if errors:
            self._last_error = "; ".join(errors)
            self._emit()
            return False, errors
        self._last_error = ""
        return True, []

    def reconnect_sync(self) -> LiveTuningStatus:
        self._connected = True
        self._last_error = ""
        self._emit()
        return self.status

    def unmap_item(self, item_id: str) -> LiveTuningStatus:
        alloc = self._slots.pop(str(item_id), None)
        if alloc is not None:
            for off in range(alloc.rom_addr, alloc.rom_addr + alloc.length):
                self._cell_states.pop(off, None)
                self._ram_bytes.pop(off, None)
        self._emit()
        return self.status

    def cell_state(self, rom_addr: int) -> LiveSyncState:
        return self._cell_states.get(rom_addr, LiveSyncState.IDLE)

    def table_state(self, table: TableDefProtocol) -> LiveSyncState:
        has_pending = False
        has_synced = False
        for base in table.all_addresses:
            for off in range(base, base + max(1, table.byte_length)):
                st = self._cell_states.get(off, LiveSyncState.IDLE)
                if st == LiveSyncState.FAILED:
                    return LiveSyncState.FAILED
                if st == LiveSyncState.PENDING:
                    has_pending = True
                elif st == LiveSyncState.SYNCED:
                    has_synced = True
        if has_pending:
            return LiveSyncState.PENDING
        if has_synced:
            return LiveSyncState.SYNCED
        return LiveSyncState.IDLE

    def on_bus_disconnect(self) -> None:
        self._armed = False
        self._connected = False
        self._emit()

    def on_ecu_reset(self) -> None:
        self._armed = False
        self._locked_keep_ram = False
        self._slots.clear()
        self._ram_bytes.clear()
        self._cell_states.clear()
        self._emit()

    def required_telemetry_semantics(self) -> frozenset[str]:
        return frozenset()

    def on_telemetry_context(self, values: Mapping[str, object]) -> None:
        del values

    def close(self) -> None:
        self._session.remove_transaction_listener(self._on_transaction)
        self._listeners.clear()


class DemoLiveTuningProvider:
    """In-memory ``LiveTuningProvider`` registered during demo capture."""

    provider_id = "demo.live_tuning"
    display_name = "Demo ECU Live RAM Provider"

    def supports_rom(self, rom_def: RomDefinition) -> bool:
        return getattr(rom_def, "live_tuning", None) is not None

    def create_manager(
        self,
        session: RomSession,
        controller: object,
        **_kwargs: object,
    ) -> DemoLiveTuningManager:
        return DemoLiveTuningManager(session, controller)
