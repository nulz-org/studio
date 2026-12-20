"""Offscreen PySide6 tests for ROM Workbench Live Edit UI and provider lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from nulz import cli
from nulz.plugins.api import LiveTuningProvider
from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.rom.widgets import (
    Rom2DWidgetCard,
    Rom3DWidgetCard,
    RomParamsWidgetCard,
)
from nulz.qt_ui.shell import DashboardMainWindow
from nulz.rom.defs import RomDefinition, TableDef
from nulz.rom.engine import RomSession, Transaction
from nulz.rom.live_tuning import (
    LiveSlotAllocation,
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
                    "pool_size": 1024,
                    "max_slots": 8,
                    "max_slot_length": 256,
                    "staging_size": 64,
                    "pool_base": 0x20004000,
                    "allowed_windows": [[0x0080, 0x0600]],
                    "direct_scalars": [
                        {
                            "scalar_id": 0,
                            "name": "fuel_trim_gain",
                            "rom_addr": 0x0300,
                            "shadow_off": 0x00,
                            "width": 2,
                            "total_bytes": 2,
                            "allowed_sub_offs": [0],
                            "reject_zero": True,
                        }
                    ],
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
                            "capability": "explicit_1d",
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
                            "capability": "flash_only",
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
                            "capability": "2d_finisher",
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
                            "capability": "direct_scalar",
                            "scalar_id": 0,
                            "sub_off": 0,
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
                            "capability": "flash_only",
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
        self.max_slots: int = rom_meta.max_slots if rom_meta is not None else 8
        self._pool_size: int = rom_meta.pool_size if rom_meta is not None else 1024
        self._armed: bool = False
        self._locked_keep_ram: bool = False
        self._connected: bool = False
        self._ram_diverged: bool = False
        self._last_error: str = ""
        self._fingerprint_hex: str = "A1B2C3D4"
        self._slots: dict[int, LiveSlotAllocation] = {}
        self._ram_bytes: dict[int, int] = {}
        self._cell_states: dict[int, LiveSyncState] = {}
        self._listeners: list[LiveTuningStateListener] = []
        self.write_count: int = 0
        self.revert_count: int = 0
        self.close_count: int = 0
        self.closed: bool = False
        self.active_map_slot: int | None = None
        self.ecu_reset_cleared: bool = False
        self.fail_lock_keep_ram: bool = False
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
            active_slots=ordered,
            pool_used=pool_used,
            pool_size=self._pool_size,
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

    def _slot_for_rom_addr(self, rom_addr: int) -> LiveSlotAllocation | None:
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
                for off in range(ch.offset, ch.offset + len(ch.after)):
                    self._cell_states[off] = LiveSyncState.FAILED
                self._last_error = (
                    f"flash_only: table {tbl.name if tbl else hex(ch.offset)} requires ROM flash"
                )
                self._emit()
                return
            if meta.capability != "direct_scalar":
                existing = self._slot_for_rom_addr(tbl.address)
                if existing is None:
                    slot_idx = 0
                    while slot_idx in self._slots:
                        slot_idx += 1
                    pool_off = sum(s.length for s in self._slots.values())
                    self._slots[slot_idx] = LiveSlotAllocation(
                        slot=slot_idx,
                        rom_addr=tbl.address,
                        pool_off=pool_off,
                        length=tbl.byte_length,
                        flags=0,
                        gen=1,
                        table_name=tbl.name,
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

    def unmap_slot(self, slot: int) -> LiveTuningStatus:
        alloc = self._slots.pop(slot, None)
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

    def on_active_map_slot_changed(self, map_slot: int | None) -> None:
        self.active_map_slot = map_slot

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

        # Initial disarmed state: pill visible with LIVE: OFF and tree tags present.
        assert not plugin.live_status_pill.isHidden()
        assert plugin.live_status_pill.text() == "LIVE: OFF"
        assert "[LIVE]" in plugin.tree_dock._table_items[live_2d.id].text(0)
        assert "[FLASH]" in plugin.tree_dock._table_items[flash_2d.id].text(0)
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

        # Arm Live Edit and verify topbar pill + ROM menu action state.
        status = plugin.arm_live_tuning()
        qt_app.processEvents()
        assert status is not None and status.armed
        assert plugin.live_status_pill.text() == "LIVE: ARMED (0/8, 0/1024 B)"
        arm_action = window._menu_actions["rom.live.toggle_arm"]
        assert arm_action.isChecked()
        assert "Disarm" in arm_action.text()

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
        assert plugin.live_status_pill.text() == (
            f"LIVE: ARMED (1/8, {live_2d.byte_length}/1024 B)"
        )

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

        # Render 2D table canvas (with 3px corner sync indicator) and 3D canvas in dark & day themes.
        card_live_2d.view_toggle_btn.setChecked(True)
        for theme_name in ("dark", "day"):
            window.apply_theme_name(theme_name)
            qt_app.processEvents()
            _assert_rendered_non_blank(_render_to_image(card_live_2d))
            _assert_rendered_non_blank(_render_to_image(card_live_3d))

        # Edit a cell on the flash_only 2D table -> fail-closed FAILED with ZERO ECU writes.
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
            assert mgr.table_state(flash_2d) == LiveSyncState.FAILED
            assert card_flash_2d.live_sync_badge.text() == "FAILED"
            assert "[FAILED]" in plugin.tree_dock._table_items[flash_2d.id].text(0)
            assert "flash_only" in mgr.status.last_error
            assert "flash_only" in plugin.live_status_pill.toolTip()
            assert len([m for m in toasts if "flash_only" in m]) == 1

            # Repeating the same rejected edit still surfaces a fresh toast.
            assert session.write_table_cells(
                flash_2d.id,
                {(0, 0): orig_flash_val + 2 * sc_flash.fine_step()},
                label="Flash-only repeat edit",
            )
            qt_app.processEvents()
            assert len([m for m in toasts if "flash_only" in m]) == 2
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

        # Verify 1-based -> 0-based map_slot normalization via model.value("selected_map")
        # and direct attribute access on map_slot_changed bus lifecycle events.
        with mock.patch.object(
            window.controller.model,
            "value",
            side_effect=lambda k, default=None: 3 if k == "selected_map" else default,
        ):
            window.controller.emit_bus_lifecycle("map_slot_changed")
            qt_app.processEvents()
        assert mgr.active_map_slot == 2

        window.controller.model.selected_map = 1  # type: ignore[attr-defined]
        try:
            window.controller.emit_bus_lifecycle("map_slot_changed")
            qt_app.processEvents()
            assert mgr.active_map_slot == 0
        finally:
            if hasattr(window.controller.model, "selected_map"):
                delattr(window.controller.model, "selected_map")

        plugin.arm_live_tuning()
        sc_live = session.active_scaling(live_2d.id)
        orig_val = session.read_cell(live_2d.id, 0, 0)
        assert session.write_table_cells(
            live_2d.id, {(0, 0): orig_val + sc_live.fine_step()}, label="Live edit"
        )
        qt_app.processEvents()
        assert mgr.armed
        assert card_live_2d.live_sync_badge.text() == "SYNCED"

        # CAN bus disconnect auto-disarms fail-closed and shows DIVERGED.
        window.controller.emit_bus_lifecycle("disconnected")
        qt_app.processEvents()
        assert not mgr.armed
        assert mgr.status.ram_diverged
        assert plugin.live_status_pill.text() == "LIVE: DIVERGED (DISARMED)"

        # Re-arm recovers active slots.
        plugin.arm_live_tuning()
        qt_app.processEvents()
        assert mgr.armed
        assert len(mgr.status.active_slots) == 1
        assert f"1/8, {live_2d.byte_length}/1024 B" in plugin.live_status_pill.text()

        # Transient telemetry stall (ecu_reset while RAM intact) is ignored.
        mgr.ecu_reset_cleared = False
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert mgr.armed
        assert len(mgr.status.active_slots) == 1

        # Real ECU reset clears RAM overlays, auto-disarms, and marks cells FAILED/DIVERGED.
        mgr.ecu_reset_cleared = True
        window.controller.emit_bus_lifecycle("ecu_reset")
        qt_app.processEvents()
        assert not mgr.armed
        assert mgr.status.ram_diverged
        assert mgr.status.active_slots == ()
        assert plugin.live_status_pill.text() == "LIVE: DIVERGED (DISARMED)"
        assert card_live_2d.live_sync_badge.text() == "FAILED"

        # Revert All clears divergence and restores LIVE badge.
        rev_status = plugin.live_revert_all()
        qt_app.processEvents()
        assert rev_status is not None
        assert mgr.revert_count == 1
        assert not mgr.armed
        assert not mgr.status.ram_diverged
        assert plugin.live_status_pill.text() == "LIVE: OFF"
        assert card_live_2d.live_sync_badge.text() == "LIVE"
        assert "[LIVE]" in plugin.tree_dock._table_items[live_2d.id].text(0)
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

        # Disarm with revert=False locks RAM overlays in place.
        lock_status = plugin.disarm_live_tuning(revert=False)
        qt_app.processEvents()
        assert lock_status is not None and lock_status.locked_keep_ram
        assert plugin.live_status_pill.text() == "LIVE: LOCKED (RAM)"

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

        for item in plugin.tree_dock._table_items.values():
            txt = item.text(0)
            assert "[LIVE]" not in txt
            assert "[FLASH]" not in txt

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
            assert not any("Live Edit disarmed" in m for m in toasts)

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
            assert not any("Live Edit disarmed" in m for m in toasts)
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
