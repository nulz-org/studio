"""Shared synthetic ROM fixtures and mock Live Tuning provider for offscreen Qt tests."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from nulz import cli
from nulz.plugins.api import LiveTuningProvider
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.plugin import RomWorkbenchPlugin
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.live_tuning import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningManagerProtocol,
    LiveTuningStateListener,
    LiveTuningStatus,
)

if TYPE_CHECKING:
    from pathlib import Path

    from nulz_studio_sdk.rom import TableDefProtocol

    from nulz.rom.defs import RomDefinition, TableDef
    from nulz.rom.engine import RomSession, Transaction


def ensure_qapp(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(argv or ["pytest-qt-rom-live-tuning"])
    return app


def render_to_image(widget) -> QImage:
    widget.resize(max(420, widget.width()), max(260, widget.height()))
    img = QImage(widget.size(), QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


def assert_rendered_non_blank(img: QImage) -> None:
    """Verify a rendered offscreen widget image has real multi-color painted pixels."""
    assert not img.isNull()
    w, h = img.width(), img.height()
    assert w > 0 and h > 0
    step_x = max(1, w // 48)
    step_y = max(1, h // 32)
    opaque_colors: set[int] = set()
    opaque_count = 0
    for y in range(0, h, step_y):
        for x in range(0, w, step_x):
            argb = img.pixel(x, y)
            if (argb >> 24) & 0xFF:
                opaque_count += 1
                opaque_colors.add(argb)
    assert opaque_count > 0, "rendered widget image is completely transparent/blank"
    assert len(opaque_colors) >= 3, (
        f"rendered widget image has only {len(opaque_colors)} opaque color(s)"
    )


def create_synthetic_live_roms_and_pack(
    tmp_path: Path,
) -> tuple[Path, Path, Path]:
    """Build synthetic SYN01 (live-tunable) and SYN02 (non-live) ROMs + nulz-json pack."""
    rom_size = 0x1000
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYN01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN01",
                    "ecu_id": "SYN-ECU-01",
                    "case_id": "BENCH-01",
                    "make": "Generic",
                    "model": "BenchECU",
                    "submodel": "I4-2000",
                    "market": "WW",
                    "transmission": "MT",
                    "memmodel": "MCU32",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "live_tuning": {
                    "protocol": "sim_ramtune_v1",
                    "allowed_windows": [[0x0080, 0x0600]],
                    "capabilities": ["ram_overlay", "direct_scalar"],
                    "protocol_meta": {
                        "pool_size": 1024,
                        "max_slots": 8,
                        "max_slot_length": 256,
                        "staging_size": 64,
                        "pool_base": 0x20004000,
                        "direct_scalars": [
                            {
                                "scalar_id": 0,
                                "name": "fuel_trim_gain",
                                "rom_addr": 0x0300,
                                "width": 2,
                            }
                        ],
                    },
                },
                "tables": [
                    {
                        "id": "tbl-live-2d",
                        "type": "2D",
                        "name": "Live Fuel Correction",
                        "category": "Fuel",
                        "description": "Live-tunable 2D fuel correction curve.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 8,
                        "scaling": {
                            "units": "%",
                            "expression": "x*0.5",
                            "to_raw": "x*2",
                            "format": "0.0",
                            "fine": 0.5,
                            "coarse": 2.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 8,
                            "scaling": {
                                "units": "RPM",
                                "expression": "x*50",
                                "to_raw": "x/50",
                                "format": "0",
                            },
                        },
                        "live_tuning": {
                            "live_tunable": True,
                            "mode": "ram_overlay",
                        },
                    },
                    {
                        "id": "tbl-flash-2d",
                        "type": "2D",
                        "name": "Flash-Only Cranking Curve",
                        "category": "Fuel",
                        "description": "Flash-only 2D calibration curve.",
                        "address": 0x0140,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 8,
                        "scaling": {
                            "units": "ms",
                            "expression": "x*0.25",
                            "to_raw": "x*4",
                            "format": "0.00",
                            "fine": 0.25,
                            "coarse": 1.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Coolant Temp",
                            "address": 0x0090,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 8,
                            "scaling": {
                                "units": "C",
                                "expression": "x-40",
                                "to_raw": "x+40",
                                "format": "0",
                            },
                        },
                        "live_tuning": {
                            "live_tunable": False,
                            "mode": "flash_only",
                        },
                    },
                    {
                        "id": "tbl-live-3d",
                        "type": "3D",
                        "name": "Live Ignition Map",
                        "category": "Ignition",
                        "description": "Live-tunable 3D ignition timing surface.",
                        "address": 0x0200,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x-20",
                            "to_raw": "x+20",
                            "format": "0.0",
                            "fine": 1.0,
                            "coarse": 2.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x00A0,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x00B0,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "scaling": {
                                "units": "RPM",
                                "expression": "x*50",
                                "to_raw": "x/50",
                                "format": "0",
                            },
                        },
                        "live_tuning": {
                            "live_tunable": True,
                            "mode": "ram_overlay",
                        },
                    },
                    {
                        "id": "tbl-live-scalar",
                        "type": "1D",
                        "name": "Fuel Trim Gain",
                        "category": "Scalars",
                        "description": "Direct RAM scalar parameter.",
                        "address": 0x0300,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "scaling": {
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                            "fine": 1.0,
                            "coarse": 10.0,
                        },
                        "live_tuning": {
                            "live_tunable": True,
                            "mode": "direct_scalar",
                            "protocol_meta": {"scalar_id": 0, "sub_off": 0},
                        },
                    },
                    {
                        "id": "tbl-flash-scalar",
                        "type": "1D",
                        "name": "Static Config Word",
                        "category": "Scalars",
                        "description": "Flash-only scalar parameter.",
                        "address": 0x0310,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "scaling": {
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                            "fine": 1.0,
                            "coarse": 10.0,
                        },
                        "live_tuning": {
                            "live_tunable": False,
                            "mode": "flash_only",
                        },
                    },
                ],
            },
            {
                "rom_id": {
                    "xmlid": "SYN02",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN02",
                    "ecu_id": "SYN-ECU-02",
                    "case_id": "BENCH-02",
                    "make": "Generic",
                    "model": "BenchECU",
                    "submodel": "I4-1600",
                    "market": "WW",
                    "transmission": "MT",
                    "memmodel": "MCU32",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "tables": [
                    {
                        "id": "syn02-2d",
                        "type": "2D",
                        "name": "Base Fuel Curve",
                        "category": "Fuel",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "scaling": {
                            "units": "%",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "static",
                            "name": "Index",
                            "static_values": [1000, 2000, 3000, 4000],
                        },
                    },
                    {
                        "id": "syn02-3d",
                        "type": "3D",
                        "name": "Base Ignition Map",
                        "category": "Ignition",
                        "address": 0x0200,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "static",
                            "name": "Load",
                            "static_values": [20, 40, 60, 80],
                        },
                        "y_axis": {
                            "kind": "static",
                            "name": "RPM",
                            "static_values": [1000, 2000, 3000, 4000],
                        },
                    },
                    {
                        "id": "syn02-param",
                        "type": "1D",
                        "name": "Rev Limit",
                        "category": "Limiters",
                        "address": 0x0300,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ],
            },
        ],
    }

    pack_path = tmp_path / "syn_live_defs.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2), encoding="utf-8")

    def _build_rom(ident: bytes) -> bytes:
        buf = bytearray(rom_size)
        buf[0x0010 : 0x0010 + len(ident)] = ident
        for i in range(8):
            buf[0x0080 + i] = 10 + i * 10
            buf[0x0090 + i] = 20 + i * 10
            buf[0x0100 + i] = 100 + i * 2
            buf[0x0140 + i] = 40 + i * 4
        for i in range(4):
            buf[0x00A0 + i] = 20 + i * 20
            buf[0x00B0 + i] = 20 + i * 20
        for r in range(4):
            for c in range(4):
                buf[0x0200 + r * 4 + c] = 30 + r * 2 + c
        buf[0x0300:0x0302] = (1024).to_bytes(2, "big")
        buf[0x0310:0x0312] = (500).to_bytes(2, "big")
        return bytes(buf)

    rom1_path = tmp_path / "SYN01.bin"
    rom1_path.write_bytes(_build_rom(b"SYN01"))
    rom2_path = tmp_path / "SYN02.bin"
    rom2_path.write_bytes(_build_rom(b"SYN02"))
    return pack_path, rom1_path, rom2_path


class MockLiveTuningManager:
    """In-memory ``LiveTuningManagerProtocol`` for offscreen Qt workbench tests."""

    def __init__(self, session: RomSession, controller: object) -> None:
        self._session = session
        self._controller = controller
        rom_meta = session.definition.live_tuning
        pm = rom_meta.protocol_meta if rom_meta is not None else {}
        self.max_slots: int = int(pm.get("max_slots", 8))
        self._pool_size: int = int(pm.get("pool_size", 1024))
        self._armed: bool = False
        self._locked_keep_ram: bool = False
        self._connected: bool = False
        self._ram_diverged: bool = False
        self._last_error: str = ""
        self._fingerprint_hex: str = "A1B2C3D4"
        self._slots: dict[str, LiveAllocationItem] = {}
        self._ram_bytes: dict[int, int] = {}
        self._cell_states: dict[int, LiveSyncState] = {}
        self._listeners: list[LiveTuningStateListener] = []
        self.write_count: int = 0
        self.revert_count: int = 0
        self.close_count: int = 0
        self.closed: bool = False
        self.telemetry_context: dict[str, object] = {}
        self.ecu_reset_cleared: bool = False
        self.fail_lock_keep_ram: bool = False
        self.fail_next_live_write: str = ""
        self.verify_override: tuple[bool, list[str]] | None = None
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
                LiveResourceUsage("Slots", len(ordered), self.max_slots),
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
                # Flash-only edits stay local without ECU writes, divergence, or error alarm.
                return
            if self.fail_next_live_write:
                err = self.fail_next_live_write
                self.fail_next_live_write = ""
                for off in range(ch.offset, ch.offset + len(ch.after)):
                    self._cell_states[off] = LiveSyncState.FAILED
                self._last_error = err
                self._emit()
                return
            if meta.mode != "direct_scalar":
                existing = self._slot_for_rom_addr(tbl.address)
                if existing is None:
                    slot_idx = 0
                    while f"slot:{slot_idx}" in self._slots:
                        slot_idx += 1
                    item_id = f"slot:{slot_idx}"
                    pool_off = sum(s.length for s in self._slots.values())
                    self._slots[item_id] = LiveAllocationItem(
                        item_id=item_id,
                        table_name=tbl.name,
                        rom_addr=tbl.address,
                        length=tbl.byte_length,
                        state="active",
                        detail=f"slot #{slot_idx}",
                        protocol_meta={"slot": slot_idx, "pool_off": pool_off},
                    )
                    self.write_count += 1
                    for i in range(tbl.byte_length):
                        addr = tbl.address + i
                        self._ram_bytes[addr] = self._session.working[addr]
            for idx, bval in enumerate(ch.after):
                addr = ch.offset + idx
                self._ram_bytes[addr] = bval
                self._cell_states[addr] = LiveSyncState.SYNCED
            self.write_count += 1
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
        if lock_keep_ram and self.fail_lock_keep_ram:
            self._locked_keep_ram = False
            self._last_error = "LOCK_KEEP_RAM rejected by ECU"
        else:
            self._locked_keep_ram = bool(lock_keep_ram)
            self._last_error = ""
        self._emit()
        return self.status

    def revert_all(self) -> LiveTuningStatus:
        self.revert_count += 1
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
        if self.verify_override is not None:
            ok, errs = self.verify_override
            if not ok and errs:
                self._last_error = "; ".join(errs)
                self._emit()
            return ok, list(errs)
        errors: list[str] = []
        for addr, expected in sorted(self._ram_bytes.items()):
            actual = self._session.working[addr]
            if actual != expected:
                errors.append(f"mismatch at 0x{addr:04X}: ram={expected} working={actual}")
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
        was_active = self._armed or bool(self._slots) or bool(self._ram_bytes)
        self._armed = False
        self._connected = False
        if was_active:
            self._ram_diverged = True
            self._last_error = "CAN bus disconnected while Live Edit was active"
        self._emit()

    def on_ecu_reset(self) -> None:
        if not self.ecu_reset_cleared:
            return
        self._armed = False
        self._locked_keep_ram = False
        self._ram_diverged = True
        for off in list(self._ram_bytes.keys()):
            self._cell_states[off] = LiveSyncState.FAILED
        self._slots.clear()
        self._ram_bytes.clear()
        self._last_error = "ECU reset detected; RAM overlays cleared"
        self._emit()

    def required_telemetry_semantics(self) -> frozenset[str]:
        return frozenset({"active_map_slot"})

    def on_telemetry_context(self, values) -> None:
        self.telemetry_context = dict(values)

    def close(self) -> None:
        self._session.remove_transaction_listener(self._on_transaction)
        self._listeners.clear()
        self.closed = True
        self.close_count += 1


class MockLiveTuningProvider:
    """In-memory ``LiveTuningProvider`` registered in ``PluginHost`` for tests."""

    provider_id = "sim.live_tuning"
    display_name = "Simulated Live Tuning Provider"

    def __init__(self) -> None:
        self.created_managers: list[MockLiveTuningManager] = []

    def supports_rom(self, rom_def: RomDefinition) -> bool:
        return getattr(rom_def, "live_tuning", None) is not None

    def create_manager(
        self, session: RomSession, controller: object, **kwargs
    ) -> MockLiveTuningManager:
        del kwargs
        mgr = MockLiveTuningManager(session, controller)
        self.created_managers.append(mgr)
        return mgr


def make_window_with_syn_live(
    tmp_path: Path,
) -> tuple[
    DashboardMainWindow,
    RomWorkbenchPlugin,
    RomSession,
    MockLiveTuningProvider,
    MockLiveTuningManager,
    Path,
]:
    pack_path, rom1_path, rom2_path = create_synthetic_live_roms_and_pack(tmp_path)
    plan = cli.parse_cli(
        [
            "--demo",
            "--no-auto-connect",
            "--no-log-file",
            "--settings",
            str(tmp_path / "settings.json"),
        ]
    )
    assert isinstance(plan, cli.LaunchDashboard)
    window = DashboardMainWindow(plan)
    provider = MockLiveTuningProvider()
    assert isinstance(provider, LiveTuningProvider)
    window.plugin_host.live_tuning_providers.register(provider)

    raw_plugin = getattr(window, "rom_plugin", None)
    plugin = (
        raw_plugin if isinstance(raw_plugin, RomWorkbenchPlugin) else install_rom_plugin(window)
    )
    plugin.load_definition_pack(pack_path, persist=False)
    session = plugin.open_rom(
        rom1_path,
        persist=False,
        reveal_dock=False,
        interactive=False,
    )
    assert session.definition.live_tuning is not None
    mgr = plugin.live_tuning
    assert isinstance(mgr, MockLiveTuningManager)
    assert isinstance(mgr, LiveTuningManagerProtocol)
    return window, plugin, session, provider, mgr, rom2_path
