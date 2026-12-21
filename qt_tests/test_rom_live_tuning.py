"""Offscreen PySide6 tests for ROM Workbench Live Edit UI and provider lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QKeyEvent, QPainter
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QLabel, QMessageBox

from nulz import cli
from nulz.flashing import FlashCapabilities, SimulatedFlashProvider
from nulz.plugins.api import LiveTuningProvider
from nulz.plugins.flashers import UdsFlashProvider
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog
from nulz.qt_ui.rom.tree_dock import LIVE_BADGE_ROLE
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.checksums import recalculate_checksums
from nulz.rom.defs import RomDefinition, TableDef
from nulz.rom.engine import RomSession, Transaction
from nulz.rom.live_tuning import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningError,
    LiveTuningManagerProtocol,
    LiveTuningStateListener,
    LiveTuningStatus,
)


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest-qt-rom-live-tuning"])
    return app


def _render_to_image(widget) -> QImage:
    widget.resize(max(420, widget.width()), max(260, widget.height()))
    img = QImage(widget.size(), QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


def _assert_rendered_non_blank(img: QImage) -> None:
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


def _create_synthetic_live_roms_and_pack(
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


class _MockLiveTuningManager:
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
        self.telemetry_context: dict = {}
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
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass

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

    def table_state(self, table: TableDef) -> LiveSyncState:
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


class _MockLiveTuningProvider:
    """In-memory ``LiveTuningProvider`` registered in ``PluginHost`` for tests."""

    provider_id = "sim.live_tuning"
    display_name = "Simulated Live Tuning Provider"

    def __init__(self) -> None:
        self.created_managers: list[_MockLiveTuningManager] = []

    def supports_rom(self, rom_def: RomDefinition) -> bool:
        return getattr(rom_def, "live_tuning", None) is not None

    def create_manager(
        self, session: RomSession, controller: object, **kwargs
    ) -> _MockLiveTuningManager:
        del kwargs
        mgr = _MockLiveTuningManager(session, controller)
        self.created_managers.append(mgr)
        return mgr


def _make_window_with_syn_live(
    tmp_path: Path,
) -> tuple[
    DashboardMainWindow,
    object,
    RomSession,
    _MockLiveTuningProvider,
    _MockLiveTuningManager,
    Path,
]:
    pack_path, rom1_path, rom2_path = _create_synthetic_live_roms_and_pack(tmp_path)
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
    provider = _MockLiveTuningProvider()
    assert isinstance(provider, LiveTuningProvider)
    window.plugin_host.live_tuning_providers.register(provider)

    plugin = getattr(window, "rom_plugin", None) or install_rom_plugin(window)
    plugin.load_definition_pack(pack_path, persist=False)
    session = plugin.open_rom(
        rom1_path,
        persist=False,
        reveal_dock=False,
        interactive=False,
    )
    assert session.definition.live_tuning is not None
    mgr = plugin.live_tuning
    assert isinstance(mgr, _MockLiveTuningManager)
    assert isinstance(mgr, LiveTuningManagerProtocol)
    return window, plugin, session, provider, mgr, rom2_path


def test_live_tuning_provider_lookup_sync_badges_and_flash_only_rejection(
    qt_app, tmp_path
) -> None:
    window, plugin, session, provider, mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        matches = window.plugin_host.live_tuning_providers.for_rom(session.definition)
        assert matches == (provider,)

        live_2d = session.table("tbl-live-2d")
        flash_2d = session.table("tbl-flash-2d")
        live_3d = session.table("tbl-live-3d")
        live_scalar = session.table("tbl-live-scalar")

        # Initial off state: normal topbar button visible with "Live" and compact tree live icon (no [LIVE]/[FLASH] text).
        assert not plugin.live_status_pill.isHidden()
        assert window._topbar_widget_actions[plugin.live_status_pill].isVisible()
        assert plugin.live_status_pill.text() == "Live"
        assert not plugin.live_status_pill.icon().isNull()
        assert "[LIVE]" not in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert "[FLASH]" not in plugin.tree_dock._table_items[flash_2d.id].text(0)
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == "live"
        assert plugin.tree_dock._table_items[flash_2d.id].data(0, LIVE_BADGE_ROLE) == ""
        assert "Live Tuning: LIVE" in plugin.tree_dock._table_items[live_2d.id].toolTip(0)
        assert "FLASH-ONLY" in plugin.tree_dock._table_items[flash_2d.id].toolTip(0)

        # Open 2D (live + flash-only), 3D (live), and Parameters cards.
        spec_live_2d = plugin.open_table_widget(live_2d.id)
        spec_flash_2d = plugin.open_table_widget(flash_2d.id)
        spec_live_3d = plugin.open_table_widget(live_3d.id)
        spec_params = plugin.open_params_widget(category=live_scalar.category)
        assert (
            spec_live_2d is not None
            and spec_flash_2d is not None
            and spec_live_3d is not None
            and spec_params is not None
        )
        qt_app.processEvents()

        cards = window.workspace_area.canvas._cards
        card_live_2d = cards[spec_live_2d.id]
        card_flash_2d = cards[spec_flash_2d.id]
        card_live_3d = cards[spec_live_3d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card_live_2d, Rom2DWidgetCard)
        assert isinstance(card_flash_2d, Rom2DWidgetCard)
        assert isinstance(card_live_3d, Rom3DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)

        assert not card_live_2d.live_sync_badge.isHidden()
        assert card_live_2d.live_sync_badge.text() == "LIVE"
        assert card_flash_2d.live_sync_badge.text() == "FLASH-ONLY"
        assert card_live_3d.live_sync_badge.text() == "LIVE"
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "LIVE"
        assert card_params._row_refs["tbl-flash-scalar"]["live_badge"].text() == "FLASH-ONLY"

        # Enable Live Edit and verify topbar button + ROM menu action state.
        status = plugin.arm_live_tuning()
        qt_app.processEvents()
        assert status is not None and status.armed
        assert plugin.live_status_pill.text() == "Live \u00b7 0/8"
        arm_action = window._menu_actions["rom.live.toggle_arm"]
        assert arm_action.isChecked()
        assert arm_action.text() == "Disable Live Edit..."

        # Edit a cell on the live 2D table -> syncs to RAM and updates cell/card/tree badges.
        sc_live = session.active_scaling(live_2d.id)
        orig_val = session.read_cell(live_2d.id, 0, 0)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): orig_val + sc_live.fine_step()}, label="Live 2D edit"
        )
        qt_app.processEvents()

        assert mgr.write_count >= 2
        assert mgr.table_state(live_2d) == LiveSyncState.SYNCED
        assert card_live_2d.table_canvas._cell_live_state(live_2d, 0, 0) == LiveSyncState.SYNCED
        assert card_live_2d.live_sync_badge.text() == "SYNCED"
        assert "[SYNCED]" in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == "synced"
        assert plugin.live_status_pill.text() == "Live \u00b7 1/8"

        # Edit a cell on the live 3D table and direct scalar -> SYNCED on both cards.
        sc_3d = session.active_scaling(live_3d.id)
        assert session.write_table_cells(
            live_3d.id,
            {(0, 0): session.read_cell(live_3d.id, 0, 0) + sc_3d.fine_step()},
            label="Live 3D edit",
        )
        sc_1d = session.active_scaling(live_scalar.id)
        assert session.write_table_cells(
            live_scalar.id,
            {(0, 0): session.read_cell(live_scalar.id, 0, 0) + sc_1d.fine_step()},
            label="Live scalar edit",
        )
        qt_app.processEvents()
        assert card_live_3d.live_sync_badge.text() == "SYNCED"
        assert card_live_3d.table_canvas._cell_live_state(live_3d, 0, 0) == LiveSyncState.SYNCED
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "SYNCED"

        # Render 2D table canvas (with corner triangle sync indicator), 3D canvas, and tree dock in dark & day themes.
        card_live_2d.view_toggle_btn.setChecked(True)
        for theme_name in ("dark", "day"):
            window.apply_theme_name(theme_name)
            qt_app.processEvents()
            _assert_rendered_non_blank(_render_to_image(card_live_2d))
            _assert_rendered_non_blank(_render_to_image(card_live_3d))
            _assert_rendered_non_blank(_render_to_image(plugin.tree_dock))

        # Edit a cell on the flash_only 2D table -> calm LOCAL ONLY with ZERO ECU writes, ZERO error toasts, and calm green topbar.
        toasts: list[str] = []
        orig_push = window.toasts.push

        def _record_toast(msg: str, *args, **kwargs):
            toasts.append(msg)
            return orig_push(msg, *args, **kwargs)

        writes_before = mgr.write_count
        sc_flash = session.active_scaling(flash_2d.id)
        orig_flash_val = session.read_cell(flash_2d.id, 0, 0)
        with mock.patch.object(window.toasts, "push", side_effect=_record_toast):
            assert session.write_table_cells(
                flash_2d.id,
                {(0, 0): orig_flash_val + sc_flash.fine_step()},
                label="Flash-only edit",
            )
            qt_app.processEvents()

            assert mgr.write_count == writes_before
            assert not mgr.status.ram_diverged
            assert card_flash_2d.live_sync_badge.text() == "LOCAL ONLY"
            assert "[LOCAL]" in plugin.tree_dock._table_items[flash_2d.id].text(0)
            assert "[FAILED]" not in plugin.tree_dock._table_items[flash_2d.id].text(0)
            assert plugin.live_status_pill.text() == "Live \u00b7 2/8"
            assert toasts == []

            # Real CAN/ECU write error on a live-tunable table still fails closed -> FAILED + error toast.
            mgr.fail_next_live_write = "ECU CAN write timeout (0x0100)"
            assert session.write_table_cells(
                live_2d.id,
                {(0, 0): orig_val + 2 * sc_live.fine_step()},
                label="Live write fault",
            )
            qt_app.processEvents()
            assert mgr.table_state(live_2d) == LiveSyncState.FAILED
            assert card_live_2d.live_sync_badge.text() == "FAILED"
            assert "[FAILED]" in plugin.tree_dock._table_items[live_2d.id].text(0)
            assert any("CAN write timeout" in m for m in toasts)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_bus_lifecycle_disconnect_ecu_reset_map_slot_and_revert(
    qt_app, tmp_path
) -> None:
    window, plugin, session, _provider, mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")
        spec_live_2d = plugin.open_table_widget(live_2d.id)
        assert spec_live_2d is not None
        qt_app.processEvents()
        card_live_2d = window.workspace_area.canvas._cards[spec_live_2d.id]
        assert isinstance(card_live_2d, Rom2DWidgetCard)

        # Verify generic semantic telemetry context forwarding via model.value()
        # and semantic catalog lookup on telemetry_context_changed events.
        with mock.patch.object(
            window.controller.model,
            "value",
            side_effect=lambda k, default=None: 3 if k == "active_map_slot" else default,
        ):
            window.controller.emit_bus_lifecycle("telemetry_context_changed")
            qt_app.processEvents()
        assert mgr.telemetry_context == {"active_map_slot": 3}

        window.controller.model.active_map_slot = 1  # type: ignore[attr-defined]
        try:
            window.controller.emit_bus_lifecycle("telemetry_context_changed")
            qt_app.processEvents()
            assert mgr.telemetry_context == {"active_map_slot": 1}
        finally:
            if hasattr(window.controller.model, "active_map_slot"):
                delattr(window.controller.model, "active_map_slot")

        plugin.arm_live_tuning()
        sc_live = session.active_scaling(live_2d.id)
        orig_val = session.read_cell(live_2d.id, 0, 0)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): orig_val + sc_live.fine_step()}, label="Live edit"
        )
        qt_app.processEvents()
        assert mgr.armed
        assert card_live_2d.live_sync_badge.text() == "SYNCED"

        # CAN bus disconnect auto-disarms fail-closed, shows Diverged on topbar, and keeps SYNCED on card (Q3).
        window.controller.emit_bus_lifecycle("disconnected")
        qt_app.processEvents()
        assert not mgr.armed
        assert mgr.status.ram_diverged
        assert plugin.live_status_pill.text() == "Live \u00b7 Diverged"
        assert card_live_2d.live_sync_badge.text() == "SYNCED"

        # Re-enable recovers active slots.
        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert mgr.armed
        assert len(mgr.status.allocations) == 1
        assert plugin.live_status_pill.text() == "Live \u00b7 1/8"

        # Transient telemetry stall (ecu_reset while RAM intact) is ignored.
        mgr.ecu_reset_cleared = False
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert mgr.armed
        assert len(mgr.status.allocations) == 1

        # Real ECU reset clears RAM overlays, auto-disarms, and marks cells FAILED/Diverged.
        mgr.ecu_reset_cleared = True
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert not mgr.armed
        assert mgr.status.ram_diverged
        assert mgr.status.allocations == ()
        assert plugin.live_status_pill.text() == "Live \u00b7 Diverged"
        assert card_live_2d.live_sync_badge.text() == "FAILED"

        # Revert All clears divergence and restores LIVE badge (compact icon in tree, no [LIVE] text).
        rev_status = plugin.live_revert_all()
        qt_app.processEvents()
        assert rev_status is not None
        assert mgr.revert_count == 1
        assert not mgr.armed
        assert not mgr.status.ram_diverged
        assert plugin.live_status_pill.text() == "Live"
        assert card_live_2d.live_sync_badge.text() == "LIVE"
        assert "[LIVE]" not in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert plugin.tree_dock._table_items[live_2d.id].data(0, LIVE_BADGE_ROLE) == "live"
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_lock_ram_verify_reconnect_and_commit_to_flash_handoff(
    qt_app, tmp_path
) -> None:
    window, plugin, session, _provider, mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")
        live_scalar = session.table("tbl-live-scalar")
        spec_params = plugin.open_params_widget(category=live_scalar.category)
        assert spec_params is not None
        qt_app.processEvents()
        card_params = window.workspace_area.canvas._cards[spec_params.id]
        assert isinstance(card_params, RomParamsWidgetCard)

        plugin.arm_live_tuning()
        sc_2d = session.active_scaling(live_2d.id)
        assert session.write_table_cells(
            live_2d.id,
            {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc_2d.fine_step()},
            label="2D edit",
        )
        sc_1d = session.active_scaling(live_scalar.id)
        assert session.write_table_cells(
            live_scalar.id,
            {(0, 0): session.read_cell(live_scalar.id, 0, 0) + sc_1d.fine_step()},
            label="Scalar edit",
        )
        qt_app.processEvents()
        assert card_params._row_refs[live_scalar.id]["live_badge"].text() == "SYNCED"

        # Readback verification succeeds against simulated ECU RAM.
        assert plugin.live_verify_readback() is True

        # Disarm with revert=False keeps changes active in RAM (no "LOCKED" jargon in UI).
        lock_status = plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()
        assert lock_status is not None and lock_status.locked_keep_ram
        assert plugin.live_status_pill.text() == "Live \u00b7 RAM active"

        # Reconnect Sync discovers mapped slot.
        discovered = plugin.live_reconnect_sync()
        assert len(discovered) == 1
        assert discovered[0].rom_addr == live_2d.address

        # Re-arm and verify Commit Changes to Flash disarms Live Edit and passes working bytes.
        plugin.arm_live_tuning()
        assert mgr.armed
        captured: list[FlashDialog] = []

        def _fake_exec(dlg_self: FlashDialog) -> int:
            captured.append(dlg_self)
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _fake_exec):
            plugin.commit_live_to_rom_flash()
        qt_app.processEvents()

        assert not mgr.armed
        assert len(captured) == 1
        assert captured[0]._target_image == bytes(session.working)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_non_live_tuning_rom_hides_live_ui_and_disables_actions(
    qt_app, tmp_path
) -> None:
    pack_path, _rom1_path, rom2_path = _create_synthetic_live_roms_and_pack(tmp_path)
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
    provider = _MockLiveTuningProvider()
    window.plugin_host.live_tuning_providers.register(provider)
    plugin = getattr(window, "rom_plugin", None) or install_rom_plugin(window)
    try:
        plugin.load_definition_pack(pack_path, persist=False)
        session = plugin.open_rom(
            rom2_path,
            persist=False,
            reveal_dock=False,
            interactive=False,
        )
        qt_app.processEvents()

        assert session.definition.live_tuning is None
        assert window.plugin_host.live_tuning_providers.for_rom(session.definition) == ()
        assert plugin.live_tuning is None
        assert plugin.live_status_pill.isHidden()
        assert not window._topbar_widget_actions[plugin.live_status_pill].isVisible()

        for item in plugin.tree_dock._table_items.values():
            txt = item.text(0)
            assert "[LIVE]" not in txt
            assert "[FLASH]" not in txt
            assert item.data(0, LIVE_BADGE_ROLE) == ""

        spec_2d = plugin.open_table_widget("syn02-2d")
        spec_3d = plugin.open_table_widget("syn02-3d")
        spec_params = plugin.open_params_widget(category="Limiters")
        assert spec_2d is not None and spec_3d is not None and spec_params is not None
        qt_app.processEvents()

        cards = window.workspace_area.canvas._cards
        card_2d = cards[spec_2d.id]
        card_3d = cards[spec_3d.id]
        card_params = cards[spec_params.id]
        assert isinstance(card_2d, Rom2DWidgetCard)
        assert isinstance(card_3d, Rom3DWidgetCard)
        assert isinstance(card_params, RomParamsWidgetCard)
        assert card_2d.live_sync_badge.isHidden()
        assert card_3d.live_sync_badge.isHidden()
        assert len(card_params._row_refs) > 0
        assert all(
            ref["live_badge"].isHidden() for ref in card_params._row_refs.values()
        )

        for action_id in (
            "rom.live.toggle_arm",
            "rom.live.revert_all",
            "rom.live.verify",
            "rom.live.reconnect",
        ):
            assert not window._menu_actions[action_id].isEnabled()
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_rom_switch_close_shutdown_teardown_and_zero_listener_leaks(
    qt_app, tmp_path
) -> None:
    window, plugin, session, provider, mgr, rom2_path = _make_window_with_syn_live(
        tmp_path
    )
    ctrl = window.controller
    try:
        syn01_sid = plugin.session_manager.active_session_id
        assert syn01_sid is not None
        assert len(provider.created_managers) == 1
        assert len(ctrl._bus_lifecycle_listeners) == 1

        # Opening SYN02 (non-live) tears down and closes the SYN01 manager cleanly.
        plugin.open_rom(
            rom2_path,
            persist=False,
            reveal_dock=False,
            interactive=False,
        )
        syn02_sid = plugin.session_manager.active_session_id
        assert syn02_sid is not None
        assert plugin.live_tuning is None
        assert mgr.closed is True
        assert mgr.close_count == 1
        assert len(session._transaction_listeners) == 0

        # Stale status from the previous ROM's manager must be ignored (no toast pushed).
        stale_toasts: list[str] = []
        with mock.patch.object(
            window.toasts,
            "push",
            side_effect=lambda m, *a, **kw: stale_toasts.append(m),
        ):
            plugin._apply_live_tuning_status(
                mgr, LiveTuningStatus(last_error="stale error from old ROM")
            )
            qt_app.processEvents()
        assert stale_toasts == []

        # Switching back to SYN01 creates a fresh manager without leaking the previous one.
        plugin.switch_active_rom(syn01_sid)
        mgr2 = plugin.live_tuning
        assert isinstance(mgr2, _MockLiveTuningManager)
        assert mgr2 is not mgr
        assert len(provider.created_managers) == 2

        # Closing SYN01 closes mgr2 and removes all transaction listeners.
        assert plugin.close_rom(syn01_sid, interactive=False)
        assert mgr2.closed is True
        assert mgr2.close_count == 1
        assert plugin.live_tuning is None
        assert len(session._transaction_listeners) == 0
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()

    # After shutdown, ZERO bus lifecycle listeners remain on controller and late calls are no-ops.
    assert len(ctrl._bus_lifecycle_listeners) == 0
    plugin._handle_bus_lifecycle_event("disconnected")
    plugin._apply_live_tuning_status(
        plugin._live_tuning, LiveTuningStatus(last_error="post-shutdown error")
    )


def test_interactive_live_tuning_errors_and_lock_keep_ram_failure(
    qt_app, tmp_path
) -> None:
    window, plugin, session, _provider, mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    toasts: list[str] = []
    orig_push = window.toasts.push

    def _record_toast(msg: str, *args, **kwargs):
        toasts.append(msg)
        return orig_push(msg, *args, **kwargs)

    try:
        live_2d = session.table("tbl-live-2d")
        with mock.patch.object(window.toasts, "push", side_effect=_record_toast):
            # 1. arm_live_tuning(interactive=True) when mgr.arm raises LiveTuningError.
            toasts.clear()
            with mock.patch.object(
                mgr, "arm", side_effect=LiveTuningError("direct arm error")
            ):
                st = plugin.arm_live_tuning(interactive=True)
            qt_app.processEvents()
            assert st is not None and not st.armed
            assert len(toasts) == 1
            assert "direct arm error" in toasts[0]

            # 2. Arm normally and edit a 2D table.
            toasts.clear()
            st = plugin.arm_live_tuning(interactive=True)
            assert st is not None and st.armed
            sc_2d = session.active_scaling(live_2d.id)
            assert session.write_table_cells(
                live_2d.id,
                {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc_2d.fine_step()},
                label="Interactive setup edit",
            )
            qt_app.processEvents()

            # 3. live_verify_readback(interactive=True) when returning (False, [error]).
            toasts.clear()
            mgr.verify_override = (False, ["byte mismatch at 0x0100"])
            ok = plugin.live_verify_readback(interactive=True)
            mgr.verify_override = None
            qt_app.processEvents()
            assert ok is False
            assert len(toasts) == 1
            assert "byte mismatch" in toasts[0]

            # 4. live_verify_readback(interactive=True) when raising LiveTuningError.
            toasts.clear()
            with mock.patch.object(
                mgr,
                "readback_verify_all",
                side_effect=LiveTuningError("verify transport fault"),
            ):
                ok = plugin.live_verify_readback(interactive=True)
            qt_app.processEvents()
            assert ok is False
            assert len(toasts) == 1
            assert "verify transport fault" in toasts[0]

            # 5. live_reconnect_sync(interactive=True) when raising TimeoutError.
            toasts.clear()
            with mock.patch.object(
                mgr, "reconnect_sync", side_effect=TimeoutError("discover timeout")
            ):
                slots = plugin.live_reconnect_sync(interactive=True)
            qt_app.processEvents()
            assert slots == ()
            assert len(toasts) == 1
            assert "discover timeout" in toasts[0]

            # 6. live_revert_all(interactive=True) when raising TimeoutError.
            toasts.clear()
            with mock.patch.object(
                mgr, "revert_all", side_effect=TimeoutError("revert timeout")
            ):
                rev_st = plugin.live_revert_all(interactive=True)
            qt_app.processEvents()
            assert rev_st is not None
            assert len(toasts) == 1
            assert "revert timeout" in toasts[0]

            # 7. disarm_live_tuning when LOCK_KEEP_RAM fails -> no contradicting "disarmed" toast.
            toasts.clear()
            mgr.fail_lock_keep_ram = True
            dis_st = plugin.disarm_live_tuning(revert=False, interactive=True)
            qt_app.processEvents()
            assert dis_st is not None and not dis_st.armed and not dis_st.locked_keep_ram
            assert "LOCK_KEEP_RAM" in dis_st.last_error
            assert len(toasts) == 1
            assert "LOCK_KEEP_RAM" in toasts[0]
            assert not any("Live Edit disabled" in m for m in toasts)

            # 8. commit_live_to_rom_flash when LOCK_KEEP_RAM fails -> surfaces clear warning.
            assert plugin.arm_live_tuning(interactive=True) is not None
            assert mgr.armed
            toasts.clear()
            with mock.patch.object(
                FlashDialog, "exec", return_value=int(FlashDialog.DialogCode.Rejected)
            ):
                plugin.commit_live_to_rom_flash()
            qt_app.processEvents()
            assert not mgr.armed
            assert any("LOCK_KEEP_RAM" in m for m in toasts)
            assert any(
                "Warning: ECU RAM lock failed before flashing" in m for m in toasts
            )
            assert not any("Live Edit disabled" in m for m in toasts)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_flash_dialog_conflict_banner_and_auto_disarm_on_disconnect_for_flashing(
    qt_app, tmp_path
) -> None:
    window, plugin, _session, _provider, mgr, _rom2 = _make_window_with_syn_live(
        tmp_path
    )
    try:
        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert mgr.armed

        banner_visible_when_armed: list[bool] = []
        banner_texts: list[str] = []
        banner_hidden_after_disconnect: list[bool] = []

        def _inspect_and_reject(dlg_self: FlashDialog) -> int:
            banner_visible_when_armed.append(not dlg_self._bus_banner.isHidden())
            banner_texts.append(dlg_self.bus_conflict_label.text())
            window._disconnect_live_bus_for_flashing()
            dlg_self._refresh_bus_conflict_banner()
            banner_hidden_after_disconnect.append(dlg_self._bus_banner.isHidden())
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _inspect_and_reject):
            window.open_flash_dialog()
        qt_app.processEvents()

        assert banner_visible_when_armed == [True]
        assert len(banner_texts) == 1
        assert "active Live Edit session" in banner_texts[0]
        assert not mgr.armed
        assert banner_hidden_after_disconnect == [True]
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_popover_unmap_and_disable_choice_dialog(
    qt_app, tmp_path
) -> None:
    window, plugin, session, _provider, mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")

        # Click Live button while OFF -> compact popover with Enable Live Edit & Reconnect Sync.
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop.isVisible()
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: Off"
        assert "enable" in pop.action_buttons
        assert pop.action_buttons["enable"].text() == "Enable Live Edit"
        assert "reconnect" in pop.action_buttons
        _assert_rendered_non_blank(_render_to_image(pop))
        pop.close()

        # Enable Live Edit, edit live_2d -> popover shows pool progress bar, active slot + Unmap button.
        plugin.arm_live_tuning()
        sc = session.active_scaling(live_2d.id)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc.fine_step()}
        )
        qt_app.processEvents()

        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop.isVisible()
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: Enabled"
        assert pop.pool_bar is not None and pop.pool_bar.value() == live_2d.byte_length
        assert pop.pool_summary_label is not None and "Slots: 1/8" in pop.pool_summary_label.text()
        assert "slot:0" in pop._item_unmap_buttons
        assert pop.action_buttons["disable"].text() == "Disable Live Edit..."
        assert "verify" in pop.action_buttons
        assert "commit" in pop.action_buttons
        _assert_rendered_non_blank(_render_to_image(pop))

        # Click Unmap button inside popover -> unmaps slot:0 and updates topbar & popover.
        pop._item_unmap_buttons["slot:0"].click()
        qt_app.processEvents()
        assert mgr.status.active_allocation_count == 0
        assert plugin.live_status_pill.text() == "Live \u00b7 0/8"
        pop.close()

        # Disable choice dialog: option 1 -> "Keep changes active in RAM (until ignition off)".
        def _pick_keep_ram(box_self: QMessageBox) -> int:
            for btn in box_self.buttons():
                if "Keep changes active in RAM" in btn.text():
                    box_self._chosen_btn = btn
                    return 0
            raise AssertionError("Keep RAM choice button missing")

        with (
            mock.patch.object(QMessageBox, "exec", _pick_keep_ram),
            mock.patch.object(
                QMessageBox, "clickedButton", lambda self: getattr(self, "_chosen_btn", None)
            ),
        ):
            res = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()
        assert res is not None and not res.armed and res.locked_keep_ram
        assert plugin.live_status_pill.text() == "Live \u00b7 RAM active"

        # Popover in RAM active state shows "Live Edit: RAM active" and "Revert RAM to Flash".
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None
        assert pop.header_label is not None and pop.header_label.text() == "Live Edit: RAM active"
        assert "revert" in pop.action_buttons
        assert pop.action_buttons["revert"].text() == "Revert RAM to Flash"
        pop.close()

        # Re-enable and test option 2 -> "Revert ECU back to Flash".
        plugin.arm_live_tuning()
        assert mgr.armed

        def _pick_revert_flash(box_self: QMessageBox) -> int:
            for btn in box_self.buttons():
                if "Revert ECU back to Flash" in btn.text():
                    box_self._chosen_btn = btn
                    return 0
            raise AssertionError("Revert to Flash choice button missing")

        with (
            mock.patch.object(QMessageBox, "exec", _pick_revert_flash),
            mock.patch.object(
                QMessageBox, "clickedButton", lambda self: getattr(self, "_chosen_btn", None)
            ),
        ):
            res2 = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()
        assert res2 is not None and not res2.armed and not res2.locked_keep_ram
        assert plugin.live_status_pill.text() == "Live"
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_flash_dialog_checksum_audit_provider_autoselect_and_view_diff(
    qt_app, tmp_path
) -> None:
    """FlashDialog validates checksums via checksum_layout/registry, auto-selects ECU provider, and opens View Diff."""
    rom_size = 0x1000
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNCS01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYNCS01",
                    "ecu_id": "BENCH-ECU-01",
                    "make": "BenchMotor",
                    "model": "BenchECU",
                    "memmodel": "SH705X",
                    "endian": "big",
                    "file_size": rom_size,
                },
                "checksum_layout": {
                    "key": "bench_sum16",
                    "rom_size": rom_size,
                    "recalculation_order": ["main_sum16"],
                    "sum16": [
                        {
                            "key": "main_sum16",
                            "field": 0x0FFE,
                            "start": 0x0000,
                            "end": 0x1000,
                            "exclusions": [0x0FFE],
                        }
                    ],
                    "runtime32": [],
                },
                "tables": [
                    {
                        "id": "tbl-cs-2d",
                        "type": "2D",
                        "name": "Test Curve",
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
                            "static_values": [1, 2, 3, 4],
                        },
                    }
                ],
            }
        ],
    }
    pack_path = tmp_path / "cs_pack.json"
    pack_path.write_text(json.dumps(pack_doc), encoding="utf-8")

    raw = bytearray(rom_size)
    raw[0x0010 : 0x0017] = b"SYNCS01"
    raw[0x0100:0x0104] = bytes([10, 20, 30, 40])
    from nulz.rom.defs import load_definition_pack

    loaded_pack = load_definition_pack(pack_path)
    rom_def = loaded_pack.by_id("SYNCS01")
    assert rom_def is not None and rom_def.checksum_layout is not None
    valid_rom = recalculate_checksums(bytes(raw), rom_def.checksum_layout)
    rom_path = tmp_path / "SYNCS01.bin"
    rom_path.write_bytes(valid_rom)

    class _BenchMatchedFlashProvider(SimulatedFlashProvider):
        provider_id = "bench.sh705x.can"
        display_name = "Bench SH705X CAN Flasher"
        supported_ecus = ("SH705X", "BenchMotor")

        def capabilities(self) -> FlashCapabilities:
            return FlashCapabilities(
                supports_read=True,
                supports_verify=True,
                supports_write=True,
                write_hardware_qualified=True,
                supported_transports=("simulated",),
                expected_rom_sizes=(rom_size,),
                ecu_part_prefixes=("BENCH-ECU-",),
            )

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
    try:
        # Register generic UDS fallback FIRST, then the ECU-matching provider SECOND.
        window.plugin_host.flash_providers.register(UdsFlashProvider())
        window.plugin_host.flash_providers.register(
            _BenchMatchedFlashProvider(
                valid_rom,
                provider_id="bench.sh705x.can",
                display_name="Bench SH705X CAN Flasher",
            )
        )

        plugin = getattr(window, "rom_plugin", None) or install_rom_plugin(window)
        plugin.load_definition_pack(pack_path, persist=False)
        session = plugin.open_rom(rom_path, persist=False, reveal_dock=False, interactive=False)
        qt_app.processEvents()

        # 1. Clean ROM: Checksums OK (never "no definition"), ECU provider auto-selected, View Diff disabled.
        inspected: list[dict[str, object]] = []

        def _inspect_clean(dlg_self: FlashDialog) -> int:
            prov = dlg_self.selected_provider()
            inspected.append(
                {
                    "cs_text": dlg_self.check_checksum_badge.text(),
                    "cs_valid": dlg_self._last_checksum_valid,
                    "provider_id": prov.provider_id if prov is not None else "",
                    "diff_enabled": dlg_self.view_diff_btn.isEnabled(),
                }
            )
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _inspect_clean):
            window.open_flash_dialog()
        assert len(inspected) == 1
        assert inspected[0]["cs_valid"] is True
        assert "no definition" not in str(inspected[0]["cs_text"]).lower()
        assert "OK" in str(inspected[0]["cs_text"])
        assert inspected[0]["provider_id"] == "bench.sh705x.can"
        assert inspected[0]["diff_enabled"] is False

        # 2. Edited ROM: View Diff... enabled and clicking it opens RomDiffSummaryDialog.
        assert session.write_table_cells("tbl-cs-2d", {(0, 0): 25.0})
        diff_opened: list[bool] = []

        def _inspect_dirty(dlg_self: FlashDialog) -> int:
            assert dlg_self.view_diff_btn.isEnabled()
            assert "no definition" not in dlg_self.check_checksum_badge.text().lower()
            with mock.patch.object(
                RomDiffSummaryDialog,
                "exec",
                lambda _self: (diff_opened.append(True), int(RomDiffSummaryDialog.DialogCode.Accepted))[1],
            ):
                dlg_self.view_diff_btn.click()
            return int(FlashDialog.DialogCode.Rejected)

        with mock.patch.object(FlashDialog, "exec", _inspect_dirty):
            window.open_flash_dialog()
        assert diff_opened == [True]
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_table_editor_hotkey_consistency_across_table_2d_and_3d(
    qt_app, tmp_path
) -> None:
    """Verify -, Shift+-, =, Shift+=, Numpad +/-, Shift+Numpad +/-, and Enter/F2 hotkeys."""
    window, plugin, session, _provider, _mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        tbl_3d = session.table("tbl-live-3d")  # fine=1.0, coarse=2.0
        tbl_2d = session.table("tbl-live-2d")  # fine=0.5, coarse=2.0
        spec_3d = plugin.open_table_widget(tbl_3d.id)
        spec_2d = plugin.open_table_widget(tbl_2d.id)
        assert spec_3d is not None and spec_2d is not None
        qt_app.processEvents()

        card_3d = window.workspace_area.canvas._cards[spec_3d.id]
        card_2d = window.workspace_area.canvas._cards[spec_2d.id]
        assert isinstance(card_3d, Rom3DWidgetCard)
        assert isinstance(card_2d, Rom2DWidgetCard)

        math_calls: list[str] = []
        card_3d.table_canvas.math_requested.disconnect(card_3d.open_math_dialog)
        card_3d.table_canvas.math_requested.connect(math_calls.append)

        canvas = card_3d.table_canvas
        canvas.select_cells([(0, 0)], anchor=(0, 0))
        base = session.read_cell(tbl_3d.id, 0, 0)

        def _send(widget, key, mods=Qt.KeyboardModifier.NoModifier, text=""):
            widget.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, key, mods, text))

        # Plain '-' -> fine decrement (-1.0)
        _send(canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.NoModifier, "-")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 1.0)

        # Shift+'-' (Key_Minus + Shift) -> coarse decrement (-2.0)
        _send(canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 3.0)

        # Shift+'-' delivered as Key_Underscore on US keyboard -> coarse decrement (-2.0)
        _send(canvas, Qt.Key.Key_Underscore, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 5.0)

        # Plain '=' -> fine increment (+1.0), MUST NOT open math dialog!
        _send(canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 4.0)
        assert math_calls == []

        # Shift+'=' (Key_Equal + Shift) -> coarse increment (+2.0)
        _send(canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.ShiftModifier, "+")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 2.0)

        # Shift+'=' delivered as Key_Plus + Shift on US keyboard -> coarse increment (+2.0)
        _send(canvas, Qt.Key.Key_Plus, Qt.KeyboardModifier.ShiftModifier, "+")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base)

        # Numpad '+' -> fine increment (+1.0)
        _send(canvas, Qt.Key.Key_Plus, Qt.KeyboardModifier.KeypadModifier, "+")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 1.0)

        # Shift+Numpad '+' -> coarse increment (+2.0)
        _send(
            canvas,
            Qt.Key.Key_Plus,
            Qt.KeyboardModifier.KeypadModifier | Qt.KeyboardModifier.ShiftModifier,
            "+",
        )
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 3.0)

        # Numpad '-' -> fine decrement (-1.0)
        _send(canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.KeypadModifier, "-")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 2.0)

        # Shift+Numpad '-' -> coarse decrement (-2.0)
        _send(
            canvas,
            Qt.Key.Key_Minus,
            Qt.KeyboardModifier.KeypadModifier | Qt.KeyboardModifier.ShiftModifier,
            "-",
        )
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base)

        # Enter / Return / F2 open Set Value / Adjust dialog.
        _send(canvas, Qt.Key.Key_Return)
        _send(canvas, Qt.Key.Key_Enter)
        _send(canvas, Qt.Key.Key_F2)
        assert math_calls == ["", "", ""]

        # Verify consistency on 2D curve canvas and 3D surface canvas as well.
        base_2d = session.read_cell(tbl_2d.id, 0, 0)
        card_2d.curve_canvas.math_requested.disconnect(card_2d.open_math_dialog)
        curve_math: list[str] = []
        card_2d.curve_canvas.math_requested.connect(curve_math.append)
        _send(card_2d.curve_canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        assert session.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d + 0.5)
        assert curve_math == []
        _send(card_2d.curve_canvas, Qt.Key.Key_Underscore, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d - 1.5)
        _send(card_2d.curve_canvas, Qt.Key.Key_F2)
        assert curve_math == [""]

        _send(card_3d.surface_canvas, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base + 1.0)
        _send(card_3d.surface_canvas, Qt.Key.Key_Minus, Qt.KeyboardModifier.ShiftModifier, "_")
        assert session.read_cell(tbl_3d.id, 0, 0) == pytest.approx(base - 1.0)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_compare_button_defaults_to_open_rom_chooser_or_file_picker(
    qt_app, tmp_path
) -> None:
    """Compare button auto-compares 1 other open ROM, offers chooser for 2+, or opens file dialog for 0."""
    window, plugin, session1, _provider, _mgr, rom2_path = _make_window_with_syn_live(tmp_path)
    try:
        # 1. With 0 other open ROMs -> opens .bin file dialog.
        with mock.patch.object(
            QFileDialog, "getOpenFileName", return_value=("", "")
        ) as file_dlg:
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert file_dlg.call_count == 1
        assert not session1.has_compare

        # 2. Open a second ROM -> switching back to ROM1 and clicking Compare auto-compares with NO file dialog.
        sid1 = plugin.session_manager.active_session_id
        assert sid1 is not None
        sess2 = plugin.open_rom(rom2_path, persist=False, reveal_dock=False, interactive=False)
        plugin.switch_active_rom(sid1)
        qt_app.processEvents()

        with mock.patch.object(
            QFileDialog, "getOpenFileName", side_effect=AssertionError("must not open file picker")
        ):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert session1.compare_session is sess2

        # 2b. Repeat-click Compare while already comparing with the single other open ROM ->
        # opens chooser with open ROM, "Browse .bin...", and "Clear Compare".
        repeat_items: list[list[str]] = []

        def _pick_clear(_parent, _title, _label, items, *_args):
            repeat_items.append(list(items))
            return "Clear Compare", True

        with mock.patch.object(QInputDialog, "getItem", side_effect=_pick_clear):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert len(repeat_items) == 1
        assert "Browse .bin..." in repeat_items[0]
        assert "Clear Compare" in repeat_items[0]
        assert not session1.has_compare

        # 3. Open a third ROM -> clicking Compare offers quick chooser with "Browse .bin..." option.
        rom3_path = tmp_path / "SYN02_copy.bin"
        rom3_path.write_bytes(rom2_path.read_bytes())
        sess3 = plugin.open_rom(rom3_path, persist=False, reveal_dock=False, interactive=False)
        plugin.switch_active_rom(sid1)
        plugin.clear_compare()
        qt_app.processEvents()

        captured_items: list[list[str]] = []

        def _pick_second_open(_parent, _title, _label, items, *_args):
            captured_items.append(list(items))
            return items[1], True

        with mock.patch.object(QInputDialog, "getItem", side_effect=_pick_second_open):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert len(captured_items) == 1
        assert captured_items[0][-1] == "Browse .bin..."
        assert session1.compare_session is sess3

        # Choosing "Browse .bin..." from the 2+ chooser invokes the file picker.
        with (
            mock.patch.object(QInputDialog, "getItem", return_value=("Browse .bin...", True)),
            mock.patch.object(QFileDialog, "getOpenFileName", return_value=("", "")) as browse_dlg,
        ):
            plugin.tree_dock.compare_btn.click()
            qt_app.processEvents()
        assert browse_dlg.call_count == 1
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_popover_ram_active_unmap_disabled_autohide_toggle_and_cancel_menu_sync(
    qt_app, tmp_path
) -> None:
    """Verify popover Unmap disabled when RAM active, auto-hide toggle, single rebuild, error guard, and Cancel checkmark sync."""
    window, plugin, session, _provider, mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        live_2d = session.table("tbl-live-2d")
        arm_action = window._menu_actions["rom.live.toggle_arm"]

        # 1. Enable Live Edit, edit live_2d to allocate slot 0, then disable keeping RAM active.
        plugin.arm_live_tuning()
        sc = session.active_scaling(live_2d.id)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): session.read_cell(live_2d.id, 0, 0) + sc.fine_step()}
        )
        qt_app.processEvents()
        assert arm_action.isChecked()

        # Simulate clicking checkable menu action (Qt toggles it False) and pressing Cancel in dialog.
        arm_action.setChecked(False)
        with (
            mock.patch.object(QMessageBox, "exec", return_value=int(QMessageBox.StandardButton.Cancel)),
            mock.patch.object(QMessageBox, "clickedButton", return_value=None),
        ):
            res = plugin.prompt_disable_live_tuning()
        qt_app.processEvents()
        assert res is None
        assert mgr.armed
        assert arm_action.isChecked() is True

        # Disable with Keep RAM -> Unmap button in popover MUST be disabled while not armed.
        plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()
        assert not mgr.armed and mgr.status.locked_keep_ram
        assert arm_action.isChecked() is False

        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop.isVisible()
        assert plugin.live_status_pill.iconSize() == window.rec_btn.iconSize()
        pop_texts = [lbl.text() for lbl in pop.findChildren(QLabel)]
        assert session.definition.rom_id.xmlid in pop_texts
        assert not any(txt.startswith("FP ") for txt in pop_texts)
        assert "slot:0" in pop._item_unmap_buttons
        assert not pop._item_unmap_buttons["slot:0"].isEnabled()

        # Simulate Qt Popup auto-hide on pill click: hide() records _last_hidden_at, immediate click stays closed.
        pop.hide()
        qt_app.processEvents()
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        assert plugin._live_popover is None

        # Next click immediately reopens the popover.
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        assert plugin._live_popover is not None and plugin._live_popover.isVisible()

        # Clicking inline actions (Enable Live Edit) keeps popover open and updates status/error in place.
        pop = plugin._live_popover
        assert "enable" in pop.action_buttons
        def _fail_arm(*_a, **_kw):
            mgr._last_error = "CAN bus offline"
            raise LiveTuningError("CAN bus offline")

        with mock.patch.object(mgr, "arm", side_effect=_fail_arm):
            pop.action_buttons["enable"].click()
        qt_app.processEvents()
        assert plugin._live_popover is pop and pop.isVisible()
        assert any("CAN bus offline" in lbl.text() for lbl in pop.findChildren(QLabel))

        # Successful Enable Live Edit from popover keeps it open and transitions header to Enabled.
        pop.action_buttons["enable"].click()
        qt_app.processEvents()
        assert plugin._live_popover is pop and pop.isVisible()
        assert pop.header_label is not None and "Enabled" in pop.header_label.text()
        assert "verify" in pop.action_buttons and "disable" in pop.action_buttons

        # Verify RAM Readback also keeps popover open; Disable Live Edit... closes it before modal prompt.
        pop.action_buttons["verify"].click()
        qt_app.processEvents()
        assert plugin._live_popover is pop and pop.isVisible()

        with (
            mock.patch.object(QMessageBox, "exec", return_value=int(QMessageBox.StandardButton.Cancel)),
            mock.patch.object(QMessageBox, "clickedButton", return_value=None),
        ):
            pop.action_buttons["disable"].click()
        qt_app.processEvents()
        assert plugin._live_popover is None
        plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()

        # Simulate arm failure after checkable menu item toggled True -> checkmark restored to False.
        arm_action.setChecked(True)
        with mock.patch.object(mgr, "arm", side_effect=LiveTuningError("bus busy")):
            plugin.arm_live_tuning(interactive=True)
        qt_app.processEvents()
        assert not mgr.armed
        assert arm_action.isChecked() is False

        # Re-arm -> Unmap enabled, single rebuild on unmap, and error status suppresses success toast.
        plugin.arm_live_tuning()
        qt_app.processEvents()
        plugin._on_live_pill_clicked()
        qt_app.processEvents()
        pop = plugin._live_popover
        assert pop is not None and pop._item_unmap_buttons["slot:0"].isEnabled()

        toasts: list[str] = []
        err_status = LiveTuningStatus(
            armed=True,
            connected=True,
            allocations=mgr.status.allocations,
            resources=mgr.status.resources,
            last_error="slot unmap refused",
        )
        with (
            mock.patch.object(mgr, "unmap_item", return_value=err_status),
            mock.patch.object(window.toasts, "push", side_effect=lambda m, *a, **kw: toasts.append(m)),
        ):
            plugin.live_unmap_item("slot:0", interactive=True)
        assert not any("Unmapped ECU RAM allocation" in m for m in toasts)
        assert any("slot unmap refused" in m for m in toasts)

        # Normal unmap emits status -> popover rebuilds once (not twice).
        gen_before = pop._rebuild_gen
        pop._item_unmap_buttons["slot:0"].click()
        qt_app.processEvents()
        assert pop._rebuild_gen == gen_before + 1

        # Flash-only notice in status.last_error does NOT trigger lock-failure error toast in disarm/commit.
        toasts.clear()
        flash_notice_status = LiveTuningStatus(
            armed=False,
            locked_keep_ram=False,
            connected=True,
            last_error="table is flash_only",
        )
        with (
            mock.patch.object(mgr, "disarm", return_value=flash_notice_status),
            mock.patch.object(window.toasts, "push", side_effect=lambda m, *a, **kw: toasts.append(m)),
        ):
            plugin.disarm_live_tuning(revert=False, interactive=True)
        assert not any("flash_only" in m for m in toasts)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_multi_segment_table_properties_diff_jump_provider_tokens_and_2d_key_guards(
    qt_app, tmp_path
) -> None:
    """Verify multi-segment TablePropertiesDialog hex, hidden Diff jump_btn, provider token boundary, delegate sizeHint, and 2D curve key guards."""
    from PySide6.QtWidgets import QStyleOptionViewItem

    from nulz.qt_ui.rom.dialogs import TablePropertiesDialog
    from nulz.rom.defs import parse_definition_pack_document

    # 1. TablePropertiesDialog multi-segment switch properties + per-segment raw hex + RomDiffSummaryDialog jump_btn.
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYN_PROP",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYN_PROP",
                    "make": "Bench",
                    "model": "STI",
                    "memmodel": "CAN",
                    "file_size": 0x400,
                },
                "tables": [
                    {
                        "id": "sw-multi",
                        "type": "Switch",
                        "name": "Multi-Seg DTC",
                        "category": "Diagnostics",
                        "storage_type": "bloblist",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "states": [
                            {
                                "name": "Enabled",
                                "segments": [
                                    {"address": 0x0100, "data": "11223344"},
                                    {"address": 0x0240, "data": "AABB"},
                                ],
                            },
                            {
                                "name": "Disabled",
                                "segments": [
                                    {"address": 0x0100, "data": "00000000"},
                                    {"address": 0x0240, "data": "0000"},
                                ],
                            },
                        ],
                    }
                ],
            }
        ],
    }
    rom_def = parse_definition_pack_document(pack_doc).by_id("SYN_PROP")
    assert rom_def is not None
    raw = bytearray(0x400)
    raw[0x0010:0x0018] = b"SYN_PROP"
    raw[0x0100:0x0104] = bytes.fromhex("11223344")
    raw[0x0104:0x0108] = bytes.fromhex("DEADBEEF")
    raw[0x0240:0x0242] = bytes.fromhex("AABB")
    sess = RomSession(rom_def, bytes(raw))

    prop_dlg = TablePropertiesDialog(sess, "sw-multi")
    try:
        assert "0x000100..0x000103 (4B)" in prop_dlg.addresses_label.text()
        assert "0x000240..0x000241 (2B)" in prop_dlg.addresses_label.text()
        assert prop_dlg.region_combo.count() == 2
        assert prop_dlg.region_combo.itemData(0) == "segment:0"
        assert prop_dlg.region_combo.itemData(1) == "segment:1"
        seg0_hex = prop_dlg.hex_view.toPlainText()
        assert "0x000100" in seg0_hex and "11" in seg0_hex and "44" in seg0_hex
        assert "DE" not in seg0_hex and "AD" not in seg0_hex

        prop_dlg.region_combo.setCurrentIndex(1)
        seg1_hex = prop_dlg.hex_view.toPlainText()
        assert "0x000240" in seg1_hex and "AA" in seg1_hex and "BB" in seg1_hex
    finally:
        prop_dlg.close()

    diff_no_jump = RomDiffSummaryDialog(sess, on_jump=None)
    diff_with_jump = RomDiffSummaryDialog(sess, on_jump=lambda _tid: None)
    try:
        assert diff_no_jump.jump_btn.isHidden() is True
        assert diff_with_jump.jump_btn.isHidden() is False
    finally:
        diff_no_jump.close()
        diff_with_jump.close()

    # 2. FlashDialog _best_matching_provider_id token boundaries: "STI"/"CAN" must not match "diagnostics"/"scan".
    window, plugin, live_sess, _provider, _mgr, _rom2 = _make_window_with_syn_live(tmp_path)
    try:
        class _FalseSubstrProvider(SimulatedFlashProvider):
            provider_id = "generic.scan.diagnostics"
            display_name = "Generic Scan & Diagnostics Program"
            supported_ecus = ("ScanDiagnostics",)

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    supported_transports=("simulated",),
                    expected_rom_sizes=(),
                )

        class _ExactTokenProvider(SimulatedFlashProvider):
            provider_id = "subaru.can.sti"
            display_name = "Subaru STI CAN Flasher"
            supported_ecus = ("STI", "CAN")

            def capabilities(self) -> FlashCapabilities:
                return FlashCapabilities(
                    supports_read=True,
                    supports_verify=True,
                    supports_write=True,
                    supported_transports=("simulated",),
                    expected_rom_sizes=(),
                )

        from nulz.plugins.api import FlashRegistry

        # False substring ("scan"/"diagnostics"/"program") must NOT score above generic UDS fallback.
        reg_false = FlashRegistry()
        reg_false.register(UdsFlashProvider())
        reg_false.register(
            _FalseSubstrProvider(
                bytes(raw),
                provider_id="generic.scan.diagnostics",
                display_name="Generic Scan & Diagnostics Program",
            )
        )
        dlg_false = FlashDialog(
            reg_false,
            active_rom_bytes=bytes(raw),
            active_rom_definition=rom_def,
            parent=window,
        )
        try:
            assert dlg_false._best_matching_provider_id() == ""
        finally:
            dlg_false.close()

        # Real token-bounded match ("STI", "CAN") selects the matching provider.
        reg = FlashRegistry()
        reg.register(
            _FalseSubstrProvider(
                bytes(raw),
                provider_id="generic.scan.diagnostics",
                display_name="Generic Scan & Diagnostics Program",
            )
        )
        reg.register(
            _ExactTokenProvider(
                bytes(raw),
                provider_id="subaru.can.sti",
                display_name="Subaru STI CAN Flasher",
            )
        )

        dlg = FlashDialog(
            reg,
            active_rom_bytes=bytes(raw),
            active_rom_definition=rom_def,
            parent=window,
        )
        try:
            assert dlg._best_matching_provider_id() == "subaru.can.sti"
        finally:
            dlg.close()

        # 3. _RomTreeItemDelegate.sizeHint reserves badge width for live-badged items.
        live_item = plugin.tree_dock._table_items["tbl-live-2d"]
        flash_item = plugin.tree_dock._table_items["tbl-flash-2d"]
        delegate = plugin.tree_dock._tree_delegate
        opt = QStyleOptionViewItem()
        live_idx = plugin.tree_dock.tree.indexFromItem(live_item, 0)
        flash_idx = plugin.tree_dock.tree.indexFromItem(flash_item, 0)
        assert live_item.data(0, LIVE_BADGE_ROLE)
        assert not flash_item.data(0, LIVE_BADGE_ROLE)
        live_base_w = super(type(delegate), delegate).sizeHint(opt, live_idx).width()
        assert delegate.sizeHint(opt, live_idx).width() == live_base_w + delegate._badge_width()
        flash_base_w = super(type(delegate), delegate).sizeHint(opt, flash_idx).width()
        assert delegate.sizeHint(opt, flash_idx).width() == flash_base_w

        # 4. 2D curve canvas guards Ctrl+Up / Alt+Up and non-current view mode.
        tbl_2d = live_sess.table("tbl-live-2d")
        spec_2d = plugin.open_table_widget(tbl_2d.id)
        assert spec_2d is not None
        qt_app.processEvents()
        card_2d = window.workspace_area.canvas._cards[spec_2d.id]
        assert isinstance(card_2d, Rom2DWidgetCard)
        base_2d = live_sess.read_cell(tbl_2d.id, 0, 0)

        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.ControlModifier, "")
        )
        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier, "")
        )
        assert live_sess.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d)

        card_2d.curve_canvas.set_view_mode("compare")
        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier, "")
        )
        card_2d.curve_canvas.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier, "=")
        )
        assert live_sess.read_cell(tbl_2d.id, 0, 0) == pytest.approx(base_2d)
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()


def test_live_tuning_receives_live_telemetry_context_updates_and_reset(
    qt_app, tmp_path
) -> None:
    from nulz.channels import ChannelSpec

    window, plugin, _session, _provider, mgr, _rom2 = _make_window_with_syn_live(
        tmp_path
    )
    try:
        # Register a channel tagged with active_map_slot semantic on controller catalog.
        window.controller.catalog = window.controller.catalog.with_channels(
            (
                ChannelSpec(
                    key="active_map_index",
                    label="Active map slot",
                    group="Context",
                    unit="idx",
                    semantics=("active_map_slot",),
                    semantic_priority=10,
                ),
            )
        )
        assert mgr.telemetry_context == {}

        # Live snapshot arrives with active_map_index = 2 -> forwarded via semantic tag.
        window.controller.model.values["active_map_index"] = 2.0
        window.controller._notify_snapshot_listeners(
            {"active_map_index": 2.0}, 1.0, is_seek=False
        )
        assert mgr.telemetry_context == {"active_map_slot": 2.0}

        # Map switch to slot 4 arrives -> forwarded immediately.
        window.controller.model.values["active_map_index"] = 4.0
        window.controller._notify_snapshot_listeners(
            {"active_map_index": 4.0}, 2.0, is_seek=False
        )
        assert mgr.telemetry_context == {"active_map_slot": 4.0}

        # Telemetry reset clears active_map_index -> manager notified with None (no stale slot).
        window.controller.model.values.pop("active_map_index", None)
        window.controller._notify_snapshot_listeners({}, 3.0, is_seek=False)
        assert mgr.telemetry_context == {"active_map_slot": None}

        # Replay snapshots must NOT contaminate live tuning context.
        window.controller.model.values["active_map_index"] = 3.0
        window.controller._notify_snapshot_listeners(
            {"active_map_index": 3.0}, 4.0, is_seek=False
        )
        assert mgr.telemetry_context == {"active_map_slot": 3.0}
        window.controller.player = object()
        try:
            window.controller.model.values["active_map_index"] = 1.0
            window.controller._notify_snapshot_listeners(
                {"active_map_index": 1.0}, 5.0, is_seek=True
            )
            assert mgr.telemetry_context == {"active_map_slot": 3.0}
        finally:
            window.controller.player = None

        # Bus disconnect clears live telemetry context so stale slots do not survive.
        plugin._handle_bus_lifecycle_event("disconnected")
        assert mgr.telemetry_context == {"active_map_slot": None}

        # live_reconnect_sync forces fresh telemetry context sync before reconnect_sync().
        window.controller.model.values["active_map_index"] = 2.0
        plugin.live_reconnect_sync()
        assert mgr.telemetry_context == {"active_map_slot": 2.0}

        # Live plugin reload tears down old manager cleanly and re-binds if still available.
        plugin.on_plugins_reloaded()
        assert plugin._live_tuning is not None
    finally:
        window.shutdown()
        window.close()
        qt_app.processEvents()
