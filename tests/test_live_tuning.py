"""Toolkit-free unit tests for vendor-neutral Live Tuning contracts and controller hooks."""

from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast
from unittest import mock

import nulz_studio_sdk as sdk

from nulz import controller as dashboard_controller
from nulz import model, sources
from nulz import settings as dashboard_settings
from nulz.inbox import Inbox, WorkerExited
from nulz.model import FrameRecord
from nulz.plugins import (
    PLUGIN_API_VERSION,
    LiveTuningProvider,
    LiveTuningRegistry,
    PluginContext,
    PluginHost,
    PluginManifest,
    verify_plugin_contract,
)
from nulz.rom import (
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningError,
    LiveTuningManagerProtocol,
    LiveTuningRomMeta,
    LiveTuningSession,
    LiveTuningStateListener,
    LiveTuningStatus,
    LiveTuningTableMeta,
    RomDefinition,
    RomLiveTracker,
    RomSession,
    Transaction,
    XmlChecksumDef,
)
from nulz.rom.defs import parse_definition_pack_document


class _FakeClock:
    def __init__(self, monotonic: float = 100.0, wall_time: float = 1700000000.0) -> None:
        self._monotonic = monotonic
        self._wall_time = wall_time

    def advance(self, seconds: float) -> float:
        self._monotonic += seconds
        self._wall_time += seconds
        return self._monotonic

    def monotonic(self) -> float:
        return self._monotonic

    def wall_time(self) -> float:
        return self._wall_time

    def strftime(self, fmt: str) -> str:
        del fmt
        return "2026-12-20_12-00-00"


class _AliveWorker:
    name = "fake-can-worker"

    def __init__(self, alive: bool = True) -> None:
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


def _sample_pack_dict(*, include_rom_defaults_only: bool = False) -> dict[str, Any]:
    rom_lt: dict[str, Any]
    if include_rom_defaults_only:
        rom_lt = {
            "allowed_windows": [[0x0100, 0x0300]],
        }
    else:
        rom_lt = {
            "protocol": "generic_ramtune_v1",
            "allowed_windows": [[0x0100, 0x0200], [0x0240, 0x02C0]],
            "capabilities": ["ram_overlay", "direct_scalar"],
            "bus_coexistence": "shared_can_control",
            "safety_semantics": ["engine_speed", "knock_retard", "afr_b1"],
            "protocol_meta": {
                "pool_size": 2048,
                "max_slots": 16,
                "max_slot_length": 512,
                "staging_size": 128,
                "pool_base": 0x20001000,
                "direct_scalars": [
                    {
                        "scalar_id": 0,
                        "name": "fuel_k_factor",
                        "rom_addr": 0x0110,
                        "width": 2,
                    },
                    {
                        "scalar_id": 7,
                        "name": "rev_limit_cut",
                        "rom_addr": None,
                        "width": 2,
                    },
                ],
            },
        }

    return {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNTH_LT01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYNTH_LT01",
                    "ecu_id": "SYNTH_LT01",
                    "make": "Generic",
                    "model": "Bench",
                    "file_size": 0x400,
                },
                "checksum_layout": {
                    "key": "synth_dual",
                    "rom_size": 0x400,
                    "recalculation_order": ["sum16_cal", "runtime32_main"],
                    "sum16": [
                        {
                            "key": "sum16_cal",
                            "field": 0x03F0,
                            "start": 0x0000,
                            "end": 0x03F2,
                            "exclusions": [0x03F0],
                        }
                    ],
                    "runtime32": [
                        {
                            "key": "runtime32_main",
                            "sum_field": 0x03F8,
                            "xor_field": 0x03FC,
                            "start": 0x0000,
                            "end": 0x0400,
                            "exclusions": [0x03F8, 0x03FC],
                        }
                    ],
                },
                "live_tuning": rom_lt,
                "tables": [
                    {
                        "id": "fuel_map",
                        "type": "3D",
                        "name": "Base Fuel Map",
                        "category": "Fuel",
                        "address": 0x0120,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 2,
                        "scaling": {
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "live_tuning": {
                            "live_tunable": True,
                            "mode": "ram_overlay",
                            "context_selector": {"active_map_slot": 1},
                            "protocol_meta": {
                                "capability": "2d_finisher",
                                "linked_addresses": [0x0130, 0x0140],
                            },
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0160,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "semantics": ["engine_speed"],
                            "scale_expr": "x * 1.0",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x * 50",
                                "to_raw": "x / 50",
                                "format": "0",
                            },
                            "live_tuning": {
                                "live_tunable": True,
                                "mode": "ram_overlay",
                                "axis_mono": "u8",
                                "protocol_meta": {"capability": "explicit_axis"},
                            },
                        },
                        "y_axis": {
                            "kind": "static",
                            "name": "Row",
                            "length": 2,
                            "static_values": [0, 1],
                        },
                    },
                    {
                        "id": "rev_limit_map1",
                        "type": "1D",
                        "name": "Rev Limit Slot 1",
                        "category": "Limiters",
                        "address": 0x0180,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "live_tuning": {
                            "live_tunable": True,
                            "mode": "direct_scalar",
                            "context_selector": {"active_map_slot": 1},
                            "protocol_meta": {
                                "capability": "ms_limiter_shadow",
                                "scalar_id": 7,
                                "sub_off": 2,
                            },
                        },
                    },
                    {
                        "id": "flash_only_tbl",
                        "type": "1D",
                        "name": "Flash Only Parameter",
                        "category": "Misc",
                        "address": 0x0190,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "units": "raw",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "live_tuning": {
                            "live_tunable": False,
                            "mode": "flash_only",
                        },
                    },
                ],
            }
        ],
    }


def _make_sample_image() -> bytearray:
    buf = bytearray(0x400)
    buf[0x0010 : 0x0010 + len(b"SYNTH_LT01")] = b"SYNTH_LT01"
    for idx in range(8):
        buf[0x0120 + idx] = 10 + idx
    for idx in range(4):
        buf[0x0160 + idx] = 20 + idx * 10
    return buf


class _StubLiveManager:
    """Minimal neutral manager implementing ``LiveTuningManagerProtocol``."""

    def __init__(self, session: RomSession) -> None:
        self._session = session
        self._res = (LiveResourceUsage("RAM Pool", 0, 2048, "B"),)
        self._status = LiveTuningStatus(resources=self._res)
        self._listeners: list[LiveTuningStateListener] = []
        self.telemetry_context: dict[str, Any] = {}

    @property
    def armed(self) -> bool:
        return self._status.armed

    @property
    def status(self) -> LiveTuningStatus:
        return self._status

    @property
    def session(self) -> RomSession:
        return self._session

    def add_listener(self, listener: LiveTuningStateListener) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: LiveTuningStateListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def arm(self, session_key: int | None = None) -> LiveTuningStatus:
        del session_key
        self._status = LiveTuningStatus(armed=True, connected=True, resources=self._res)
        return self._status

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        del revert, session_key
        self._status = LiveTuningStatus(
            armed=False, locked_keep_ram=lock_keep_ram, connected=True, resources=self._res
        )
        return self._status

    def revert_all(self) -> LiveTuningStatus:
        self._status = LiveTuningStatus(
            armed=self._status.armed, connected=True, resources=self._res
        )
        return self._status

    def readback_verify_all(self) -> tuple[bool, list[str]]:
        return True, []

    def reconnect_sync(self) -> LiveTuningStatus:
        return self._status

    def unmap_item(self, item_id: str) -> LiveTuningStatus:
        del item_id
        return self._status

    def cell_state(self, rom_addr: int) -> LiveSyncState:
        del rom_addr
        return LiveSyncState.IDLE

    def table_state(self, table) -> LiveSyncState:
        del table
        return LiveSyncState.IDLE

    def on_bus_disconnect(self) -> None:
        self._status = LiveTuningStatus(armed=False, connected=False, resources=self._res)

    def on_ecu_reset(self) -> None:
        self._status = LiveTuningStatus(armed=False, connected=False, resources=self._res)

    def required_telemetry_semantics(self) -> frozenset[str]:
        return frozenset({"active_map_slot"})

    def on_telemetry_context(self, values) -> None:
        self.telemetry_context = dict(values)

    def close(self) -> None:
        self._listeners.clear()


class _MatchingLiveTuningProvider:
    provider_id = "acme.ramtune"
    display_name = "Acme Live Tuning"

    def supports_rom(self, rom_def: RomDefinition) -> bool:
        lt = getattr(rom_def, "live_tuning", None)
        return bool(lt is not None and lt.protocol == "generic_ramtune_v1")

    def create_manager(self, session: RomSession, controller, **kwargs) -> _StubLiveManager:
        del controller, kwargs
        return _StubLiveManager(session)


class _OtherLiveTuningProvider:
    provider_id = "other.ramtune"
    display_name = "Other Live Tuning"

    def supports_rom(self, rom_def: RomDefinition) -> bool:
        lt = getattr(rom_def, "live_tuning", None)
        return bool(lt is not None and lt.protocol == "other_protocol_v2")

    def create_manager(self, session: RomSession, controller, **kwargs):
        del session, controller, kwargs


class _LegacyLiveTuningProvider:
    provider_id = "legacy.live"
    display_name = "Legacy Stub Provider"


class _BrokenLiveTuningProvider:
    provider_id = "broken.live"
    display_name = "Broken Provider"

    def supports_rom(self, rom_def) -> bool:
        del rom_def
        raise RuntimeError("boom in supports_rom")

    def create_manager(self, session, controller, **kwargs):
        del session, controller, kwargs


class _LiveTuningPlugin:
    manifest = PluginManifest(
        plugin_id="acme.live_tuning",
        name="Acme Live Tuning Plugin",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        capabilities=("live_tuning",),
        builtin=True,
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_live_tuning(_MatchingLiveTuningProvider())


class LiveTuningMetadataAndContractsTest(unittest.TestCase):
    def test_parse_full_live_tuning_metadata_from_json_pack(self) -> None:
        pack = parse_definition_pack_document(_sample_pack_dict())
        rom = pack.by_id("SYNTH_LT01")
        self.assertIsNotNone(rom)
        assert rom is not None

        lt = rom.live_tuning
        self.assertIsInstance(lt, LiveTuningRomMeta)
        assert lt is not None
        self.assertEqual(lt.protocol, "generic_ramtune_v1")
        self.assertEqual(lt.allowed_windows, ((0x0100, 0x0200), (0x0240, 0x02C0)))
        self.assertEqual(lt.capabilities, frozenset({"ram_overlay", "direct_scalar"}))
        self.assertEqual(lt.bus_coexistence, "shared_can_control")
        self.assertEqual(lt.safety_semantics, ("engine_speed", "knock_retard", "afr_b1"))
        self.assertEqual(lt.protocol_meta["pool_size"], 2048)
        self.assertEqual(lt.protocol_meta["max_slots"], 16)
        self.assertEqual(lt.protocol_meta["pool_base"], 0x20001000)
        self.assertEqual(len(lt.protocol_meta["direct_scalars"]), 2)

        self.assertTrue(lt.contains_rom_range(0x0100, 0x100))
        self.assertTrue(lt.contains_rom_range(0x0240, 0x80))
        self.assertFalse(lt.contains_rom_range(0x0100, 0x101))
        self.assertFalse(lt.contains_rom_range(0x01F0, 0x60))
        self.assertFalse(lt.contains_rom_range(0x0120, 0))
        self.assertFalse(lt.contains_rom_range(0x0120, -4))

        fuel = rom.table_by_id("fuel_map")
        assert fuel is not None
        self.assertIsInstance(fuel.live_tuning, LiveTuningTableMeta)
        assert fuel.live_tuning is not None
        self.assertTrue(fuel.live_tuning.is_live_tunable)
        self.assertEqual(fuel.live_tuning.mode, "ram_overlay")
        self.assertEqual(fuel.live_tuning.context_selector, {"active_map_slot": 1})
        self.assertEqual(fuel.live_tuning.protocol_meta["capability"], "2d_finisher")
        self.assertEqual(fuel.live_tuning.protocol_meta["linked_addresses"], [0x0130, 0x0140])

        assert fuel.x_axis is not None and fuel.x_axis.live_tuning is not None
        self.assertEqual(fuel.x_axis.semantics, ("engine_speed",))
        self.assertEqual(fuel.x_axis.scale_expr, "x * 1.0")
        self.assertTrue(fuel.x_axis.live_tuning.is_live_tunable)
        self.assertEqual(fuel.x_axis.live_tuning.mode, "ram_overlay")
        self.assertEqual(fuel.x_axis.live_tuning.axis_mono, "u8")

        assert fuel.y_axis is not None
        self.assertIsNone(fuel.y_axis.live_tuning)

        rev = rom.table_by_id("rev_limit_map1")
        assert rev is not None and rev.live_tuning is not None
        self.assertTrue(rev.live_tuning.is_live_tunable)
        self.assertEqual(rev.live_tuning.mode, "direct_scalar")
        self.assertEqual(rev.live_tuning.context_selector, {"active_map_slot": 1})
        self.assertEqual(rev.live_tuning.protocol_meta["scalar_id"], 7)

        flash_only = rom.table_by_id("flash_only_tbl")
        assert flash_only is not None and flash_only.live_tuning is not None
        self.assertFalse(flash_only.live_tuning.is_live_tunable)

    def test_neutral_defaults_and_semantic_axis_tracker_binding(self) -> None:
        default_rom_meta = LiveTuningRomMeta()
        self.assertEqual(default_rom_meta.protocol, "")
        self.assertEqual(default_rom_meta.allowed_windows, ())
        self.assertEqual(default_rom_meta.capabilities, frozenset())
        self.assertEqual(default_rom_meta.safety_semantics, ())
        self.assertEqual(dict(default_rom_meta.protocol_meta), {})

        default_tbl_meta = LiveTuningTableMeta()
        self.assertEqual(default_tbl_meta.mode, "flash_only")
        self.assertFalse(default_tbl_meta.is_live_tunable)

        pack = parse_definition_pack_document(_sample_pack_dict(include_rom_defaults_only=True))
        rom = pack.by_id("SYNTH_LT01")
        assert rom is not None and rom.live_tuning is not None
        self.assertEqual(rom.live_tuning.protocol, "")
        self.assertEqual(dict(rom.live_tuning.protocol_meta), {})

        # Verify declarative AxisDef.semantics resolves through attached controller catalog
        from nulz.channels import ChannelCatalog, ChannelSpec

        session = RomSession(rom, bytes(_make_sample_image()))
        tracker = RomLiveTracker(session)
        fake_ctrl = mock.MagicMock()
        fake_ctrl.catalog = ChannelCatalog(
            (
                ChannelSpec(
                    key="custom_ecu_rpm",
                    label="Custom ECU RPM",
                    group="Engine",
                    unit="RPM",
                    semantics=("engine_speed",),
                    semantic_priority=10,
                ),
            )
        )
        tracker.attach_controller(fake_ctrl)
        self.assertEqual(tracker.binding_for("fuel_map").x_channel, "custom_ecu_rpm")

    def test_live_tuning_invalid_protocol_meta_rejected(self) -> None:
        doc_bad = _sample_pack_dict()
        doc_bad["roms"][0]["live_tuning"]["protocol_meta"] = ["not-a-dict"]
        with self.assertRaises(ValueError):
            parse_definition_pack_document(doc_bad)

    def test_live_tuning_status_error_and_protocol_exports(self) -> None:
        alloc = LiveAllocationItem(
            item_id="slot:0",
            table_name="Base Fuel Map",
            rom_addr=0x0120,
            length=8,
            state="active",
            detail="slot #0",
            protocol_meta={"slot": 0, "pool_off": 0},
        )
        res_slots = LiveResourceUsage("Slots", 1, 16)
        res_pool = LiveResourceUsage("RAM Pool", 8, 2048, "B")
        status = LiveTuningStatus(
            armed=True,
            connected=True,
            allocations=(alloc,),
            resources=(res_slots, res_pool),
            fingerprint_hex="DEADBEEF",
        )
        self.assertEqual(status.active_allocation_count, 1)
        self.assertEqual(res_pool.format_short(), "RAM Pool: 8/2048 B")
        self.assertEqual(LiveSyncState.SYNCED.value, "synced")

        err = LiveTuningError("gate rejected", status="ERR_LOCKED")
        self.assertEqual(str(err), "gate rejected")
        self.assertEqual(err.status, "ERR_LOCKED")

        pack = parse_definition_pack_document(_sample_pack_dict())
        rom = pack.by_id("SYNTH_LT01")
        assert rom is not None
        session = RomSession(rom, bytes(_make_sample_image()))
        mgr = _StubLiveManager(session)
        self.assertIsInstance(mgr, LiveTuningManagerProtocol)
        self.assertIs(LiveTuningSession, LiveTuningManagerProtocol)

        for name in (
            "LiveTuningProvider",
            "LiveTuningRegistry",
            "LiveTuningManagerProtocol",
            "LiveTuningSession",
            "LiveSyncState",
            "LiveTuningError",
            "LiveAllocationItem",
            "LiveResourceUsage",
            "LiveTuningStatus",
            "LiveTuningStateListener",
            "LiveTuningTableMeta",
            "LiveTuningRomMeta",
            "TransactionListener",
        ):
            self.assertTrue(hasattr(sdk, name), f"nulz_studio_sdk missing {name}")
            self.assertIn(name, sdk.__all__)
        self.assertFalse(hasattr(sdk, "LiveTuningDirectScalarMeta"))
        self.assertFalse(hasattr(sdk, "LiveSlotAllocation"))


class RomSessionLiveHooksTest(unittest.TestCase):
    def test_checksum_offsets_cover_layout_xml_and_synced_offsets(self) -> None:
        pack = parse_definition_pack_document(_sample_pack_dict())
        rom = pack.by_id("SYNTH_LT01")
        assert rom is not None
        rom_with_xml = RomDefinition(
            rom_id=rom.rom_id,
            checksum_layout=rom.checksum_layout,
            tables=rom.tables,
            xml_checksums=(
                XmlChecksumDef(type="subarudbw16", sum_loc=0x03E0, xor_loc=0x03E4),
                XmlChecksumDef(type="subarudbw32", sum_loc=0x03D0, xor_loc=0x03D8),
            ),
            live_tuning=rom.live_tuning,
        )
        session = RomSession(rom_with_xml, bytes(_make_sample_image()))
        offsets = session.checksum_offsets()

        for expected in (
            *range(0x03F0, 0x03F2),
            *range(0x03F8, 0x0400),
            *range(0x03E0, 0x03E2),
            *range(0x03E4, 0x03E6),
            *range(0x03D0, 0x03D4),
            *range(0x03D8, 0x03DC),
        ):
            self.assertIn(expected, offsets)
        self.assertNotIn(0x0120, offsets)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "out.bin"
            session.write_table_cells("fuel_map", {(0, 0): 99.0})
            session.save_as(out_path, recalculate_checksums=True)
            after_save = session.checksum_offsets()
            self.assertTrue(offsets.issubset(after_save))

    def test_transaction_listeners_emit_commit_undo_redo_and_unsubscribe(self) -> None:
        pack = parse_definition_pack_document(_sample_pack_dict())
        rom = pack.by_id("SYNTH_LT01")
        assert rom is not None
        session = RomSession(rom, bytes(_make_sample_image()))

        events: list[tuple[str, str | None, int]] = []

        def listener(tx: Transaction, kind: str) -> None:
            events.append((kind, tx.table_id, len(tx.changes)))

        session.add_transaction_listener(listener)
        session.add_transaction_listener(listener)  # duplicate ignored

        self.assertTrue(session.write_table_cells("fuel_map", {(0, 0): 42.0}))
        self.assertEqual(events, [("commit", "fuel_map", 1)])

        undone = session.undo()
        self.assertIsNotNone(undone)
        self.assertEqual(events[-1], ("undo", "fuel_map", 1))

        redone = session.redo()
        self.assertIsNotNone(redone)
        self.assertEqual(events[-1], ("redo", "fuel_map", 1))

        session.remove_transaction_listener(listener)
        session.remove_transaction_listener(listener)  # idempotent
        self.assertTrue(session.write_table_cells("fuel_map", {(0, 1): 77.0}))
        self.assertEqual(len(events), 3)


class LiveTuningPluginContractTest(unittest.TestCase):
    def test_registry_for_rom_and_plugin_host_contract(self) -> None:
        pack = parse_definition_pack_document(_sample_pack_dict())
        rom = pack.by_id("SYNTH_LT01")
        assert rom is not None

        reg = LiveTuningRegistry(
            (
                _MatchingLiveTuningProvider(),
                _OtherLiveTuningProvider(),
                cast("Any", _LegacyLiveTuningProvider()),
                _BrokenLiveTuningProvider(),
            )
        )
        matched = reg.for_rom(rom)
        self.assertEqual([p.provider_id for p in matched], ["acme.ramtune"])
        self.assertIsInstance(matched[0], LiveTuningProvider)

        host = PluginHost()
        host.register_builtin(_LiveTuningPlugin())
        records = host.load_core(include_entry_points=False)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].state, "loaded")
        self.assertEqual(
            [p.provider_id for p in host.live_tuning_providers.for_rom(rom)],
            ["acme.ramtune"],
        )

        self.assertTrue(host.unload_plugin("acme.live_tuning"))
        self.assertEqual(host.live_tuning_providers.providers(), ())
        self.assertEqual(host.live_tuning_providers.for_rom(rom), ())

        report = verify_plugin_contract(_LiveTuningPlugin())
        self.assertTrue(report.passed, f"contract issues: {report.issues}")
        self.assertEqual(report.errors, ())
        self.assertEqual(report.warnings, ())


class ControllerLiveTuningHooksTest(unittest.TestCase):
    def _make_controller(
        self,
    ) -> tuple[dashboard_controller.DashboardController, _FakeClock, list[str]]:
        clock = _FakeClock()
        control_statuses: list[str] = []
        ctrl = dashboard_controller.DashboardController(
            model=model.TelemetryModel(),
            settings=dashboard_settings.Settings(),
            inbox=Inbox(clock),
            clock=clock,
            on_control_status=control_statuses.append,
        )
        ctrl.generation = 1
        return ctrl, clock, control_statuses

    def test_allocate_request_id_is_thread_safe(self) -> None:
        ctrl, _clock, _statuses = self._make_controller()

        def worker(_idx: int) -> list[int]:
            return [ctrl._allocate_request_id() for _ in range(100)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(8)))
        all_ids = [rid for batch in results for rid in batch]
        self.assertEqual(len(all_ids), 800)
        self.assertEqual(len(set(all_ids)), 800)
        self.assertEqual(min(all_ids), 1)
        self.assertEqual(max(all_ids), 800)

    def test_can_rx_listener_filtering_and_large_burst_capture_to_pump_dedup(self) -> None:
        ctrl, clock, _statuses = self._make_controller()
        port = ctrl.allocate_source_port()
        capture = ctrl.source_capture()

        filtered_rx: list[tuple[int, bytes]] = []
        wildcard_rx: list[tuple[int, bytes]] = []
        ctrl.add_can_rx_listener(0x5A0, lambda arb, data: filtered_rx.append((arb, data)))
        ctrl.add_can_rx_listener(None, lambda arb, data: wildcard_rx.append((arb, data)))

        # Simulate a 300-frame multi-packet burst (>200) passing through capture AND inbox pump.
        for idx in range(300):
            ts = clock.advance(0.001)
            payload = bytes([idx & 0xFF, (idx >> 8) & 0xFF, 0, 0, 0, 0, 0, 0])
            frame = FrameRecord(
                arbitration_id=0x5A0,
                data=payload,
                timestamp=ts,
                received_monotonic=ts,
            )
            stamped = capture(frame, stamp=True)
            port(stamped)

        # Also send an unrelated ID and a remote frame through capture + pump.
        ts = clock.advance(0.001)
        other_frame = FrameRecord(
            arbitration_id=0x5A1,
            data=b"\xaa" * 8,
            timestamp=ts,
            received_monotonic=ts,
        )
        port(capture(other_frame, stamp=True))
        rtr_frame = FrameRecord(
            arbitration_id=0x5A0,
            data=b"",
            timestamp=ts,
            received_monotonic=ts,
            is_remote_frame=True,
        )
        port(capture(rtr_frame, stamp=True))

        # Capture already delivered each frame once.
        self.assertEqual(len(filtered_rx), 300)
        self.assertEqual(len(wildcard_rx), 301)

        # Drain all 302 frames via pump_step; zero replays must occur.
        unbounded = dashboard_controller.PumpBudget(max_ns=0)
        while ctrl.pump_step(unbounded).more_work:
            pass
        self.assertEqual(len(filtered_rx), 300)
        self.assertEqual(len(wildcard_rx), 301)

        # A frame injected directly into the inbox (bypassing capture) is still delivered once.
        ts = clock.advance(0.001)
        direct_frame = FrameRecord(
            arbitration_id=0x5A0,
            data=b"\xde\xad\xbe\xef\x01\x02\x03\x04",
            timestamp=ts,
            received_monotonic=ts,
        )
        port(direct_frame)
        self.assertFalse(ctrl.pump_step(unbounded).more_work)
        self.assertEqual(len(filtered_rx), 301)
        self.assertEqual(filtered_rx[-1], (0x5A0, b"\xde\xad\xbe\xef\x01\x02\x03\x04"))

        # Unsubscribe removes callbacks cleanly.
        def _noop_cb(arb: int, data: bytes) -> None:
            del arb, data

        def _cb(arb: int, data: bytes) -> None:
            filtered_rx.append((arb, data))

        ctrl.remove_can_rx_listener(_noop_cb)  # non-registered noop
        ctrl.add_can_rx_listener(0x5A0, _cb)
        ctrl.remove_can_rx_listener(_cb)

        # stop_source clears any un-pumped capture dedup entries.
        pending_frame = FrameRecord(
            arbitration_id=0x5A0,
            data=b"\x00" * 8,
            timestamp=clock.advance(0.001),
            received_monotonic=clock.monotonic(),
        )
        capture(pending_frame, stamp=True)
        self.assertGreater(len(ctrl._can_rx_capture_seen), 0)
        ctrl.stop_source()
        self.assertEqual(len(ctrl._can_rx_capture_seen), 0)

    def test_send_can_frame_validation_gates_and_live_tuning_control_status(self) -> None:
        ctrl, _clock, control_statuses = self._make_controller()
        payload = bytes(range(8))

        # Validation errors (empty or >8 byte payload, out-of-range ID, bool ID).
        with self.assertRaises(ValueError):
            ctrl.send_can_frame(0x500, b"")
        with self.assertRaises(ValueError):
            ctrl.send_can_frame(0x500, b"\x00" * 9)
        with self.assertRaises(ValueError):
            ctrl.send_can_frame(0x800, payload)
        with self.assertRaises(ValueError):
            ctrl.send_can_frame(-1, payload)
        with self.assertRaises(TypeError):
            ctrl.send_can_frame(True, payload)  # type: ignore[arg-type]

        # Stopped session rejected.
        self.assertFalse(ctrl.send_can_frame(0x500, payload))

        # Active mailbox but listen-only rejected.
        mailbox = sources.ControlMailbox(capacity=8)
        ctrl.control_requests = mailbox
        ctrl.control_active = False
        ctrl.worker = cast("Any", _AliveWorker(True))
        self.assertFalse(ctrl.send_can_frame(0x500, payload))

        # Demo rejected.
        ctrl.control_active = True
        ctrl.demo_source = True
        self.assertFalse(ctrl.send_can_frame(0x500, payload))
        ctrl.demo_source = False

        # Replay rejected.
        ctrl.player = mock.Mock()
        self.assertFalse(ctrl.send_can_frame(0x500, payload))
        ctrl.player = None

        # Dead worker rejected.
        ctrl.worker = cast("Any", _AliveWorker(False))
        self.assertFalse(ctrl.send_can_frame(0x500, payload))

        # Active ACK session succeeds for standard and extended frames.
        ctrl.worker = cast("Any", _AliveWorker(True))
        self.assertTrue(ctrl.send_can_frame(0x500, payload))
        self.assertTrue(
            ctrl.send_can_frame(0x18DAF110, payload, command="custom_cmd", is_extended_id=True)
        )
        drained = [mailbox.get_nowait(), mailbox.get_nowait()]
        self.assertTrue(mailbox.empty())
        self.assertEqual(len(drained), 2)
        self.assertEqual(drained[0].command, "live_tuning")
        self.assertEqual(drained[0].can_id, 0x500)
        self.assertEqual(drained[0].payload, payload)
        self.assertFalse(drained[0].is_extended_id)
        self.assertTrue(drained[0].final)
        self.assertEqual(drained[1].command, "custom_cmd")
        self.assertEqual(drained[1].can_id, 0x18DAF110)
        self.assertTrue(drained[1].is_extended_id)

        # Retry on transient "busy" up to 5 attempts.
        outcomes = iter(["busy", "busy", "accepted"])
        with mock.patch.object(
            ctrl, "_submit_control_batch", side_effect=lambda _b: next(outcomes)
        ) as submit_mock:
            self.assertTrue(ctrl.send_can_frame(0x500, payload))
            self.assertEqual(submit_mock.call_count, 3)

        # ControlStatus("sent", ..., "live_tuning") must NOT overwrite control_status.
        port = ctrl.allocate_source_port()
        ctrl.set_control_status("Control: ready")
        before_len = len(control_statuses)
        unbounded = dashboard_controller.PumpBudget(max_ns=0)
        port(sources.ControlStatus("sent", "tx ok", "live_tuning"))
        ctrl.pump_step(unbounded)
        self.assertEqual(ctrl.control_status, "Control: ready")
        self.assertEqual(len(control_statuses), before_len)

        # ControlStatus("error", ..., "live_tuning") DOES update control_status.
        port(sources.ControlStatus("error", "tx failed", "live_tuning"))
        ctrl.pump_step(unbounded)
        self.assertEqual(ctrl.control_status, "Control error: tx failed")

    def test_bus_lifecycle_listeners_and_disconnect_rules(self) -> None:
        ctrl, clock, _statuses = self._make_controller()
        events: list[str] = []
        ctrl.add_bus_lifecycle_listener(events.append)

        # Stopping while already stopped emits nothing.
        ctrl.stop_source()
        self.assertEqual(events, [])

        # Stopping a demo session emits nothing.
        ctrl.demo_source = True
        ctrl.source_state = "connected"
        ctrl.worker = cast("Any", _AliveWorker(True))
        ctrl.stop_source()
        self.assertEqual(events, [])

        # Stopping an active live CAN session emits "disconnected".
        ctrl.source_state = "connected"
        ctrl.worker = cast("Any", _AliveWorker(True))
        ctrl.stop_source()
        self.assertEqual(events, ["disconnected"])

        # WorkerExited in pump_step emits "disconnected".
        events.clear()
        port = ctrl.allocate_source_port()
        port(WorkerExited(at=clock.advance(1.0), detail="adapter removed"))
        ctrl.pump_step(dashboard_controller.PumpBudget(max_ns=0))
        self.assertEqual(events, ["disconnected"])

        # Plugins/decoders can emit ecu_reset and map_slot_changed directly.
        ctrl.emit_bus_lifecycle("ecu_reset")
        ctrl.emit_bus_lifecycle("map_slot_changed")
        self.assertEqual(events, ["disconnected", "ecu_reset", "map_slot_changed"])

        ctrl.remove_bus_lifecycle_listener(events.append)
        ctrl.emit_bus_lifecycle("ecu_reset")
        self.assertEqual(events, ["disconnected", "ecu_reset", "map_slot_changed"])

    def test_controller_base_catalog_merges_can_decoder_telemetry_def_semantics(
        self,
    ) -> None:
        from nulz.telemetry import TelemetryFrameDecoder, load_telemetry_def

        tdef = load_telemetry_def(
            {
                "schema": "nulz.telemetry.v1",
                "id": "test.semantic.can",
                "display_name": "Test Semantic CAN",
                "transport": "can",
                "byte_order": "big",
                "base_can_id": "0x6F0",
                "frames": [
                    {
                        "id": "ecu_0",
                        "group": "ecu_stream",
                        "can_id_offset": 0,
                        "dlc_exact": 8,
                        "signals": [
                            {
                                "key": "active_map_index",
                                "offset": 0,
                                "width": 1,
                                "codec": {"kind": "linear", "factor": 1.0, "offset": 0.0},
                                "channel": {
                                    "label": "Active Map Slot",
                                    "unit": "idx",
                                    "group": "Context",
                                    "digits": 0,
                                    "semantics": ["active_map_slot"],
                                    "semantic_priority": 10,
                                },
                            },
                            {
                                "key": "vehicle_speed_kmh",
                                "offset": 1,
                                "width": 2,
                                "codec": {"kind": "linear", "factor": 0.01},
                                "channel": {
                                    "label": "Vehicle speed",
                                    "unit": "km/h",
                                    "group": "Vehicle",
                                    "digits": 1,
                                    "semantics": ["vehicle_speed"],
                                    "semantic_priority": 10,
                                },
                            },
                        ],
                    }
                ],
            }
        )
        decoder = TelemetryFrameDecoder(tdef)
        ctrl, _clock, _statuses = self._make_controller()
        ctrl.plugin_host.can_decoders.register(decoder)
        ctrl.set_primary_source("can_decoder")

        assert ctrl.catalog is not None
        slot_spec = ctrl.catalog.find_by_semantic("active_map_slot")
        self.assertIsNotNone(slot_spec)
        assert slot_spec is not None
        self.assertEqual(slot_spec.key, "active_map_index")

        # CAN decoder TelemetryDef publishes vehicle_speed semantic onto ctrl.catalog.
        vss_spec = ctrl.catalog.find_by_semantic("vehicle_speed")
        self.assertIsNotNone(vss_spec)
        assert vss_spec is not None
        self.assertEqual(vss_spec.key, "vehicle_speed_kmh")

        # Also verify non-TelemetryDef CanFrameDecoderProvider using channel_defs()
        # publishes into ChannelCatalog, feeds VirtualEngine (fx:), and unregisters cleanly.
        from dataclasses import replace as dc_replace

        from nulz.protocols.base import ProtocolParameter
        from nulz.virtuals import VirtualParam
        from nulz.workspace import Workspace

        class _HookDecoder:
            decoder_id = "test.hook_decoder"
            display_name = "Hook Decoder"

            def channel_defs(self):
                return (
                    ProtocolParameter(
                        key="custom_maf_a",
                        param_id="custom_maf_a",
                        label="Custom MAF A",
                        group="Airflow",
                        unit="V",
                        digits=2,
                        numeric=True,
                    ),
                    ProtocolParameter(
                        key="custom_maf_b",
                        param_id="custom_maf_b",
                        label="Custom MAF B",
                        group="Airflow",
                        unit="V",
                        digits=2,
                        numeric=True,
                    ),
                )

            def decode_frame(self, can_id, data, *, is_extended_id=False, timestamp=0.0):
                return None

        ctrl.plugin_host.can_decoders.register(_HookDecoder())
        ws = Workspace(
            virtuals=(
                VirtualParam(
                    id="vp-custom-avg",
                    name="Custom MAF Avg",
                    alias="custom_maf_avg",
                    formula="(custom_maf_a + custom_maf_b) / 2",
                    unit="V",
                    digits=2,
                ),
            )
        )
        ctrl.settings = dc_replace(ctrl.settings, workspace=ws)
        ctrl.sync_workspace_runtime()

        assert ctrl.catalog is not None
        assert ctrl.virtual_engine is not None
        ch_a = ctrl.catalog.get("custom_maf_a")
        self.assertIsNotNone(ch_a)
        assert ch_a is not None
        self.assertEqual(ch_a.label, "Custom MAF A")
        self.assertEqual(ch_a.unit, "V")
        self.assertIsNone(ctrl.virtual_engine.error_for("fx:custom_maf_avg"))
        sample = {"custom_maf_a": 2.0, "custom_maf_b": 3.0}
        evaluated = ctrl.virtual_engine.evaluate_all(sample.get)
        self.assertAlmostEqual(evaluated["fx:custom_maf_avg"] or 0.0, 2.5, places=6)

        ctrl.plugin_host.can_decoders.unregister("test.hook_decoder")
        ctrl.sync_workspace_runtime()
        assert ctrl.catalog is not None
        self.assertIsNone(ctrl.catalog.get("custom_maf_a"))

    def test_tracker_refreshes_on_catalog_update_and_applies_affine_scale_expr(
        self,
    ) -> None:
        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.rom.tracker import RomLiveTracker

        doc = _sample_pack_dict(include_rom_defaults_only=True)
        # Use an affine scale_expr (x * 2 + 10) and semantic binding on X axis.
        tbl_doc = doc["roms"][0]["tables"][0]
        tbl_doc["x_axis"]["scale_expr"] = "x * 2 + 10"
        tbl_doc["x_axis"]["static_values"] = [10.0, 210.0]
        tbl_doc["x_axis"]["kind"] = "static"
        tbl_doc["x_axis"]["elements"] = 2
        tbl_doc["size_x"] = 2
        tbl_doc["size_y"] = 1
        tbl_doc["type"] = "2D"
        tbl_doc["y_axis"] = None
        pack = parse_definition_pack_document(doc)
        sess = RomSession(pack.roms[0], bytes(0x400))

        class _FakeCtrl:
            def __init__(self, cat: ChannelCatalog) -> None:
                self.catalog = cat
                self._listeners: list[Any] = []

            def add_snapshot_listener(self, listener) -> None:
                self._listeners.append(listener)

            def remove_snapshot_listener(self, listener) -> None:
                self._listeners.remove(listener)

        fake_ctrl = _FakeCtrl(ChannelCatalog(model.demo_channels()))
        tracker = RomLiveTracker(sess)
        tracker.attach_controller(fake_ctrl)
        # Initially falls back to the demo channel carrying engine_speed (priority 200).
        self.assertEqual(tracker.binding_for("fuel_map").x_channel, "engine_rpm")

        # Updating controller.catalog with a higher-priority plugin channel auto-refreshes bindings.
        fake_ctrl.catalog = fake_ctrl.catalog.with_channels(
            (
                ChannelSpec(
                    key="my_rpm",
                    label="RPM",
                    group="Engine",
                    unit="RPM",
                    semantics=("engine_speed",),
                ),
            )
        )
        binding = tracker.binding_for("fuel_map")
        self.assertEqual(binding.x_channel, "my_rpm")
        self.assertEqual(binding.x_scale_expr, "x * 2 + 10")

        tracker.watch_table("fuel_map")
        tracker.observe({"my_rpm": 50.0}, timestamp=1.0)
        st = tracker.state_for("fuel_map")
        # Affine expression: 50 * 2 + 10 = 110 -> midpoint of [10.0, 210.0] => fx == 0.5.
        self.assertAlmostEqual(st.x_val or 0.0, 110.0, places=6)
        self.assertAlmostEqual(st.fx or 0.0, 0.5, places=6)

    def test_catalog_semantic_priority_and_plugin_logparams_for_can_decoders(
        self,
    ) -> None:
        from nulz_telemetry import ChannelDef

        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.controller import DashboardController

        # Merging a semantic with priority > 100 onto an existing channel without
        # semantics must keep the incoming priority rather than clamping to 100.
        cat = ChannelCatalog(
            (
                ChannelSpec(
                    key="vehicle_speed_kmh",
                    label="Vehicle speed",
                    group="Vehicle",
                    unit="km/h",
                    digits=1,
                ),
            )
        ).with_channels(
            (
                ChannelSpec(
                    key="vehicle_speed_kmh",
                    label="Fallback VSS",
                    group="Stock",
                    unit="km/h",
                    semantics=("vehicle_speed", "VEHICLE_SPEED"),
                    semantic_priority=200,
                ),
                ChannelSpec(
                    key="ecu_vss",
                    label="Primary ECU VSS",
                    group="ECU",
                    unit="km/h",
                    semantics=("vehicle_speed",),
                    semantic_priority=150,
                ),
            )
        )
        winner = cat.find_by_semantic("vehicle_speed")
        self.assertIsNotNone(winner)
        assert winner is not None
        self.assertEqual(winner.key, "ecu_vss")
        vss_spec = cat.get("vehicle_speed_kmh")
        self.assertIsNotNone(vss_spec)
        assert vss_spec is not None
        self.assertEqual(vss_spec.semantic_priority, 200)
        self.assertEqual(vss_spec.semantics, ("vehicle_speed",))

        # Controller base_catalog preserves plugin_host.logparam_aliases pointing to
        # CAN decoder channels and converts ChannelDef(kind="enum") as non-numeric.
        ctrl = DashboardController()

        class _EnumChannelDefDecoder:
            decoder_id = "test.enum_channel_def"
            display_name = "Test Enum ChannelDef"
            priority = 40

            def channel_defs(self):
                return (
                    ChannelDef(
                        key="ecu_mode_state",
                        label="ECU Mode",
                        unit="",
                        group="Context",
                        digits=0,
                        kind="enum",
                    ),
                )

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, Any] | None:
                del can_id, data, is_extended_id, timestamp
                return None

        ctrl.plugin_host.can_decoders.register(_EnumChannelDefDecoder())
        ctrl.plugin_host.logparam_aliases.register("P999", "ecu_mode_state")
        ctrl.set_primary_source("can_decoder")

        assert ctrl.catalog is not None
        enum_spec = ctrl.catalog.get("ecu_mode_state")
        self.assertIsNotNone(enum_spec)
        assert enum_spec is not None
        self.assertFalse(enum_spec.numeric)
        self.assertEqual(ctrl.catalog.resolve_logparam("P999"), "ecu_mode_state")

    def test_tracker_identity_scale_expr_unit_conversion_rule_precedence_and_missing_table(
        self,
    ) -> None:
        from nulz.channels import ChannelCatalog, ChannelSpec
        from nulz.plugins.api import AxisBindingRegistry, AxisBindingRule
        from nulz.rom.tracker import RomLiveTracker

        # 1. Identity scale_expr ("x * 1.0") must not disable degC -> degF conversion.
        doc = _sample_pack_dict(include_rom_defaults_only=True)
        tbl_doc = doc["roms"][0]["tables"][0]
        tbl_doc["type"] = "2D"
        tbl_doc["size_x"] = 2
        tbl_doc["size_y"] = 1
        tbl_doc["y_axis"] = None
        tbl_doc["x_axis"]["kind"] = "static"
        tbl_doc["x_axis"]["elements"] = 2
        tbl_doc["x_axis"]["static_values"] = [32.0, 212.0]
        tbl_doc["x_axis"]["scaling"] = {"units": "degF", "to_expr": "x", "from_expr": "x"}
        tbl_doc["x_axis"]["semantics"] = ["coolant_temp"]
        tbl_doc["x_axis"]["scale_expr"] = "x * 1.0"
        pack = parse_definition_pack_document(doc)
        sess = RomSession(pack.roms[0], bytes(0x400))

        class _FakeCtrl:
            def __init__(self, cat: ChannelCatalog) -> None:
                self.catalog = cat
                self._listeners: list[Any] = []

            def add_snapshot_listener(self, listener) -> None:
                self._listeners.append(listener)

            def remove_snapshot_listener(self, listener) -> None:
                self._listeners.remove(listener)

        cat = ChannelCatalog.default().with_channels(
            (
                ChannelSpec(
                    key="ect_c",
                    label="Coolant",
                    group="Temp",
                    unit="degC",
                    base_unit="degC",
                    semantics=("coolant_temp",),
                ),
            )
        )
        tracker = RomLiveTracker(sess)
        tracker.attach_controller(_FakeCtrl(cat))
        binding = tracker.binding_for("fuel_map")
        self.assertEqual(binding.x_channel, "ect_c")
        self.assertIsNone(binding.x_scale_expr)
        tracker.watch_table("fuel_map")
        # 50 degC == 122 degF == midpoint of [32.0, 212.0] -> fx == 0.5.
        tracker.observe({"ect_c": 50.0}, timestamp=1.0)
        st = tracker.state_for("fuel_map")
        self.assertAlmostEqual(st.x_val or 0.0, 122.0, places=5)
        self.assertAlmostEqual(st.fx or 0.0, 0.5, places=5)

        # 2. Fallback to AxisBindingRule must not be clobbered by unmatched axis.scale_expr.
        doc2 = _sample_pack_dict(include_rom_defaults_only=True)
        tbl2 = doc2["roms"][0]["tables"][0]
        tbl2["type"] = "2D"
        tbl2["size_x"] = 2
        tbl2["size_y"] = 1
        tbl2["y_axis"] = None
        tbl2["x_axis"]["kind"] = "static"
        tbl2["x_axis"]["elements"] = 2
        tbl2["x_axis"]["static_values"] = [0.0, 100.0]
        tbl2["x_axis"]["scaling"] = {"units": "custom_flow", "to_expr": "x", "from_expr": "x"}
        tbl2["x_axis"]["semantics"] = ["nonexistent_semantic"]
        tbl2["x_axis"]["scale_expr"] = "x * 99 + 50"
        pack2 = parse_definition_pack_document(doc2)
        sess2 = RomSession(pack2.roms[0], bytes(0x400))
        reg = AxisBindingRegistry(
            (
                AxisBindingRule(
                    rule_id="test.custom_flow",
                    channel_key="flow_raw",
                    units_all=("custom_flow",),
                    scale_expr="2.0",
                ),
            )
        )
        tracker2 = RomLiveTracker(sess2, axis_bindings=reg)
        b2 = tracker2.binding_for("fuel_map")
        self.assertEqual(b2.x_channel, "flow_raw")
        self.assertAlmostEqual(b2.x_scale, 2.0, places=6)
        self.assertIsNone(b2.x_scale_expr)

        # 3. set_binding on an unknown table_id must not raise KeyError.
        missing_b = tracker2.set_binding("unknown_table_id", x_channel=None)
        self.assertIsNone(missing_b.x_channel)

    def test_live_tuning_table_meta_honors_explicit_false_and_sdk_dynamic_watch(
        self,
    ) -> None:
        from nulz.plugins.sdk import _CAPABILITY_OWNED_KEYS

        self.assertFalse(
            LiveTuningTableMeta(live_tunable=False, mode="ram_overlay").is_live_tunable
        )
        self.assertFalse(LiveTuningTableMeta(live_tunable=True, mode="flash_only").is_live_tunable)
        self.assertTrue(LiveTuningTableMeta(live_tunable=True, mode="ram_overlay").is_live_tunable)
        self.assertIn("dynamic_watch", _CAPABILITY_OWNED_KEYS)


if __name__ == "__main__":
    unittest.main()
