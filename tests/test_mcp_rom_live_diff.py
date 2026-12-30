"""Unit tests for MCP ROM Live Tuning, axis channel_key, diff filters, and byte diffs."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from nulz.controller import DashboardController
from nulz.mcp import AuthStore, DashboardMcpServer, HeadlessWorkbenchBridge
from nulz.rom import (
    AxisDef,
    BitDef,
    ChecksumLayoutDef,
    LiveAllocationItem,
    LiveResourceUsage,
    LiveSyncState,
    LiveTuningRomMeta,
    LiveTuningStatus,
    LiveTuningTableMeta,
    RomDefinition,
    RomIdDef,
    RomLiveTracker,
    RomSession,
    ScalingDef,
    Sum16DomainDef,
    SwitchStateDef,
    TableDef,
)
from nulz.rom.byte_diff import (
    ByteDiffOptions,
    compute_rom_byte_diff,
    compute_rom_byte_diff_from_snapshot,
    snapshot_rom_byte_diff,
)
from nulz.rom.defs import parse_definition_pack_document
from nulz.rom.live_tuning import (
    find_live_tuning_provider,
    is_live_tuning_active,
    is_live_tuning_status_active,
    safe_live_status,
    safe_table_live_state,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from nulz.rom.live_tuning import LiveTuningStateListener


def _call_tool(
    server: DashboardMcpServer, name: str, args: dict[str, Any] | None = None
) -> dict[str, Any]:
    resp = server.protocol.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args or {}},
        }
    )
    assert isinstance(resp, dict) and "result" in resp
    return resp["result"]


def _tool_json(
    server: DashboardMcpServer, name: str, args: dict[str, Any] | None = None
) -> dict[str, Any]:
    res = _call_tool(server, name, args)
    assert res["isError"] is False, res
    return json.loads(res["content"][0]["text"])


class _FakeLiveManager:
    """Neutral in-memory LiveTuningManagerProtocol for MCP unit tests."""

    def __init__(
        self,
        session: RomSession,
        *,
        status: LiveTuningStatus | None = None,
        table_states: dict[str, LiveSyncState] | None = None,
    ) -> None:
        self._session = session
        self._status = status or LiveTuningStatus()
        self._table_states: dict[str, LiveSyncState] = dict(table_states or {})
        self._listeners: list[LiveTuningStateListener] = []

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
        return self._status

    def disarm(
        self,
        *,
        revert: bool = False,
        lock_keep_ram: bool = False,
        session_key: int | None = None,
    ) -> LiveTuningStatus:
        del revert, lock_keep_ram, session_key
        return self._status

    def revert_all(self) -> LiveTuningStatus:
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

    def table_state(self, table: Any) -> LiveSyncState:
        tid = str(getattr(table, "id", table))
        return self._table_states.get(tid, LiveSyncState.IDLE)

    def on_bus_disconnect(self) -> None:
        return None

    def on_ecu_reset(self) -> None:
        return None

    def required_telemetry_semantics(self) -> frozenset[str]:
        return frozenset()

    def on_telemetry_context(self, values: Mapping[str, Any]) -> None:
        del values

    def close(self) -> None:
        return None


def _make_rich_rom_session(
    tmp_path: Path,
    *,
    xmlid: str = "SYNTH_MCP138",
    with_live_tuning: bool = True,
) -> RomSession:
    sc_deg = ScalingDef(units="deg", expression="x*0.5", to_raw="x*2", format="0.0")
    sc_rpm = ScalingDef(units="RPM", expression="x*50", to_raw="x/50", format="0")
    sc_raw = ScalingDef(units="raw", expression="x", to_raw="x", format="0")

    ign_tbl = TableDef(
        id="ign_main",
        type="3D",
        name="Main Ignition",
        category="Ignition",
        description="Primary timing map.",
        address=0x0040,
        mirrors=(0x0050,),
        storage_type="uint8",
        endian="big",
        size_x=2,
        size_y=2,
        scaling=sc_deg,
        x_axis=AxisDef(
            kind="rom",
            name="Engine Load",
            address=0x0060,
            mirrors=(0x0064,),
            storage_type="uint8",
            endian="big",
            length=2,
            scaling=sc_raw,
            static_values=None,
            channel_key="engine_load_pct",
            live_tuning=(
                LiveTuningTableMeta(
                    live_tunable=True,
                    mode="ram_overlay",
                    axis_mono="u8",
                    protocol_meta={"capability": "explicit_axis"},
                )
                if with_live_tuning
                else None
            ),
        ),
        y_axis=AxisDef(
            kind="rom",
            name="Engine RPM",
            address=0x0068,
            storage_type="uint8",
            endian="big",
            length=2,
            scaling=sc_rpm,
            static_values=None,
            channel_key="engine_rpm",
        ),
        live_tuning=(
            LiveTuningTableMeta(
                live_tunable=True,
                mode="ram_overlay",
                context_selector={"active_map_slot": 1},
                protocol_meta={"capability": "2d_finisher", "linked_addresses": [0x0050]},
            )
            if with_live_tuning
            else None
        ),
    )

    fuel_2d = TableDef(
        id="fuel_trim",
        type="2D",
        name="Fuel Trim Curve",
        category="Fuel",
        description="Warmup fuel trim.",
        address=0x0070,
        storage_type="uint8",
        endian="big",
        size_x=2,
        size_y=1,
        scaling=sc_raw,
        x_axis=AxisDef(
            kind="static",
            name="Coolant Temp",
            address=None,
            storage_type=None,
            endian="big",
            length=2,
            scaling=ScalingDef(units="C", expression="x", to_raw="x"),
            static_values=(20.0, 80.0),
            channel_key="coolant_temp_c",
        ),
        live_tuning=(
            LiveTuningTableMeta(
                live_tunable=False,
                mode="flash_only",
            )
            if with_live_tuning
            else None
        ),
    )

    rev_1d = TableDef(
        id="rev_limit",
        type="1D",
        name="Rev Limit",
        category="Limiters",
        description="Primary RPM limiter.",
        address=0x0080,
        storage_type="uint16",
        endian="big",
        size_x=1,
        size_y=1,
        scaling=sc_raw,
        live_tuning=(
            LiveTuningTableMeta(
                live_tunable=True,
                mode="direct_scalar",
                context_selector={"active_map_slot": 1},
                protocol_meta={"capability": "ms_limiter_shadow", "scalar_id": 7},
            )
            if with_live_tuning
            else None
        ),
    )

    sw_single = TableDef(
        id="sw_launch",
        type="Switch",
        name="Launch Control Switch",
        category="Features",
        description="Single-region switch with mirror.",
        address=0x0090,
        mirrors=(0x0094,),
        storage_type="bloblist",
        endian="big",
        size_x=2,
        size_y=1,
        states=(
            SwitchStateDef(name="Disabled", data=b"\x00\x00"),
            SwitchStateDef(name="Enabled", data=b"\x00\x01"),
        ),
    )

    sw_multi = TableDef(
        id="sw_multi",
        type="Switch",
        name="Multi-Segment Feature",
        category="Features",
        description="Two disjoint segments.",
        address=0x00A0,
        storage_type="bloblist",
        endian="big",
        size_x=4,
        size_y=1,
        states=(
            SwitchStateDef(
                name="Stock",
                data=b"\x11\x22\x33\x44",
                segments=((0x00A0, b"\x11\x22"), (0x00A8, b"\x33\x44")),
            ),
            SwitchStateDef(
                name="Active",
                data=b"\xaa\xbb\xcc\xdd",
                segments=((0x00A0, b"\xaa\xbb"), (0x00A8, b"\xcc\xdd")),
            ),
        ),
    )

    bw_single = TableDef(
        id="bw_flags",
        type="BitwiseSwitch",
        name="Diagnostic Flags",
        category="Diagnostics",
        description="Partial-mask 8-bit flags.",
        address=0x00B0,
        mirrors=(0x00B4,),
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(
            BitDef(name="P0420 Catalyst", position=0, description="Catalyst monitor"),
            BitDef(name="P0171 Lean", position=1, description="Bank 1 lean monitor"),
        ),
    )

    bw_multi = TableDef(
        id="bw_multi",
        type="BitwiseSwitch",
        name="Multi-Address DTC Mask",
        category="Diagnostics",
        description="Bits across two addresses.",
        address=0x00C0,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(
            BitDef(name="DTC_A", position=0, address=0x00C0, description="First DTC"),
            BitDef(name="DTC_B", position=2, address=0x00C2, description="Second DTC"),
        ),
    )

    raw_blob = TableDef(
        id="raw_blob",
        type="1D",
        name="Raw Calibration Blob",
        category="Misc",
        description="Opaque bloblist without switch/bitwise semantics.",
        address=0x00D0,
        storage_type="bloblist",
        endian="big",
        size_x=4,
        size_y=1,
    )

    checksum_layout = ChecksumLayoutDef(
        key="synth_sum16",
        rom_size=0x0200,
        recalculation_order=("sum16_main",),
        sum16_domains=(
            Sum16DomainDef(
                key="sum16_main",
                field=0x01FE,
                start=0x0000,
                end=0x0200,
                exclusions=frozenset({0x01FE}),
            ),
        ),
        runtime32_domains=(),
    )

    rom_lt = (
        LiveTuningRomMeta(
            protocol="generic_ramtune_v1",
            allowed_windows=((0x0040, 0x0090),),
            capabilities=frozenset({"ram_overlay", "direct_scalar"}),
            bus_coexistence="shared_can_control",
            safety_semantics=("engine_speed", "knock_retard"),
            protocol_meta={"pool_size": 2048, "max_slots": 16},
        )
        if with_live_tuning
        else None
    )

    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid=xmlid,
            internal_id_address=0x0000,
            internal_id_string=xmlid,
            file_size=0x0200,
        ),
        checksum_layout=checksum_layout,
        tables=(ign_tbl, fuel_2d, rev_1d, sw_single, sw_multi, bw_single, bw_multi, raw_blob),
        live_tuning=rom_lt,
    )

    buf = bytearray(0x0200)
    buf[0 : len(xmlid)] = xmlid.encode("ascii")
    # Main Ignition + mirror
    buf[0x0040:0x0044] = bytes([20, 22, 24, 26])
    buf[0x0050:0x0054] = bytes([20, 22, 24, 26])
    # X axis + mirror, Y axis
    buf[0x0060:0x0062] = bytes([30, 60])
    buf[0x0064:0x0066] = bytes([30, 60])
    buf[0x0068:0x006A] = bytes([20, 40])
    # Fuel Trim
    buf[0x0070:0x0072] = bytes([100, 110])
    # Rev Limit (uint16 big-endian = 7000)
    buf[0x0080:0x0082] = (7000).to_bytes(2, "big")
    # Switch single + mirror: Disabled
    buf[0x0090:0x0092] = b"\x00\x00"
    buf[0x0094:0x0096] = b"\x00\x00"
    # Switch multi: Stock
    buf[0x00A0:0x00A2] = b"\x11\x22"
    buf[0x00A8:0x00AA] = b"\x33\x44"
    # Bitwise single + mirror: bit 0 ON, bit 1 OFF
    buf[0x00B0] = 0x01
    buf[0x00B4] = 0x01
    # Bitwise multi: DTC_A OFF, DTC_B ON (bit 2 = 0x04)
    buf[0x00C0] = 0x00
    buf[0x00C2] = 0x04
    # Raw blob
    buf[0x00D0:0x00D4] = b"\x01\x02\x03\x04"

    rom_path = tmp_path / f"{xmlid}.bin"
    rom_path.write_bytes(bytes(buf))
    return RomSession(rom_def, bytes(buf), source_path=rom_path)


def _make_server(
    tmp_path: Path,
    session: RomSession,
    *,
    live_tuning: Any = None,
    suffix: str = "1",
) -> tuple[DashboardMcpServer, HeadlessWorkbenchBridge, DashboardController]:
    ctrl = DashboardController(settings_path=tmp_path / f"settings_{suffix}.json")
    bridge = HeadlessWorkbenchBridge(
        ctrl,
        rom_session=session,
        rom_tracker=RomLiveTracker(session),
        live_tuning=live_tuning,
        artifacts_dir=tmp_path / f"art_{suffix}",
    )
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / f"cfg_{suffix}"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    return server, bridge, ctrl


def test_mcp_live_tuning_metadata_runtime_status_and_axis_channel_keys(tmp_path: Path) -> None:
    session = _make_rich_rom_session(tmp_path, with_live_tuning=True)
    status = LiveTuningStatus(
        armed=True,
        locked_keep_ram=False,
        connected=True,
        ram_diverged=False,
        allocations=(
            LiveAllocationItem(
                item_id="slot:0",
                table_name="Main Ignition",
                rom_addr=0x0040,
                length=4,
                state="synced",
                detail="slot 0",
                protocol_meta={"slot_id": 0},
            ),
        ),
        resources=(
            LiveResourceUsage("RAM Pool", 64, 2048, "B"),
            LiveResourceUsage("Slots", 1, 16, ""),
        ),
        last_error="",
        fingerprint_hex="DEADBEEF",
    )
    mgr = _FakeLiveManager(
        session,
        status=status,
        table_states={"ign_main": LiveSyncState.SYNCED, "rev_limit": LiveSyncState.PENDING},
    )
    server, bridge, ctrl = _make_server(tmp_path, session, live_tuning=mgr)

    class _FakeLiveProvider:
        provider_id = "test_ramtune"
        display_name = "Test RAMTune"

        def supports_rom(self, rom_def: Any) -> bool:
            return rom_def.live_tuning is not None

        def create_manager(self, session: Any, controller: Any, **kwargs: Any) -> Any:
            del controller, kwargs
            return _FakeLiveManager(session)

    # Register a provider to also test provider_available when manager is detached.
    ctrl.plugin_host.live_tuning_providers.register(_FakeLiveProvider())

    # 1. get_rom_info exposes ROM-level live_tuning metadata and runtime Live Edit status.
    info = _tool_json(server, "get_rom_info")
    lt = info["live_tuning"]
    assert lt["supported"] is True
    assert lt["provider_available"] is True
    assert lt["protocol"] == "generic_ramtune_v1"
    assert lt["capabilities"] == ["direct_scalar", "ram_overlay"]
    assert lt["bus_coexistence"] == "shared_can_control"
    assert lt["safety_semantics"] == ["engine_speed", "knock_retard"]
    assert lt["allowed_windows"] == [{"start": "0x40", "end": "0x90"}]
    assert lt["protocol_meta"]["pool_size"] == 2048
    assert lt["live_tunable_tables"] == 2
    assert lt["armed"] is True
    assert lt["active"] is True
    assert lt["connected"] is True
    assert lt["fingerprint_hex"] == "DEADBEEF"
    assert lt["active_allocation_count"] == 1
    assert lt["resources"][0] == {
        "label": "RAM Pool",
        "used": 64,
        "total": 2048,
        "unit": "B",
        "pct": 3,
    }
    assert lt["allocations"][0]["item_id"] == "slot:0"
    assert lt["allocations"][0]["rom_addr"] == "0x40"
    assert lt["allocations"][0]["protocol_meta"] == {"slot_id": 0}

    # 2. list_rom_tables exposes runtime status, per-table live_tuning, and axis channel_key.
    listing = _tool_json(server, "list_rom_tables")
    assert listing["live_tuning"]["armed"] is True
    assert listing["live_tuning"]["active_allocation_count"] == 1
    by_id = {row["id"]: row for row in listing["tables"]}

    ign_row = by_id["ign_main"]
    assert ign_row["live_tuning"] == {
        "live_tunable": True,
        "mode": "ram_overlay",
        "capability": "2d_finisher",
        "context_selector": {"active_map_slot": 1},
        "sync_state": "synced",
    }
    assert ign_row["x_axis"] == {
        "name": "Engine Load",
        "unit": "raw",
        "channel_key": "engine_load_pct",
    }
    assert ign_row["y_axis"] == {
        "name": "Engine RPM",
        "unit": "RPM",
        "channel_key": "engine_rpm",
    }

    rev_row = by_id["rev_limit"]
    assert rev_row["live_tuning"]["live_tunable"] is True
    assert rev_row["live_tuning"]["mode"] == "direct_scalar"
    assert rev_row["live_tuning"]["capability"] == "ms_limiter_shadow"
    assert rev_row["live_tuning"]["sync_state"] == "pending"
    assert rev_row["x_axis"] is None
    assert rev_row["y_axis"] is None

    fuel_row = by_id["fuel_trim"]
    assert fuel_row["live_tuning"]["live_tunable"] is False
    assert fuel_row["live_tuning"]["mode"] == "flash_only"
    assert fuel_row["live_tuning"]["capability"] is None
    assert fuel_row["live_tuning"]["sync_state"] == "idle"
    assert fuel_row["x_axis"]["channel_key"] == "coolant_temp_c"
    assert fuel_row["y_axis"] is None

    # 3. read_rom_table returns table/axis live_tuning, runtime status, and axis channel_key.
    ign_read = _tool_json(server, "read_rom_table", {"table_id": "ign_main"})
    assert ign_read["live_tuning"]["armed"] is True
    assert ign_read["table"]["live_tuning"]["live_tunable"] is True
    assert ign_read["table"]["live_tuning"]["capability"] == "2d_finisher"
    assert ign_read["table"]["live_tuning"]["context_selector"] == {"active_map_slot": 1}
    assert ign_read["table"]["live_tuning"]["sync_state"] == "synced"
    assert ign_read["table"]["live_tuning"]["protocol_meta"]["linked_addresses"] == [0x0050]
    assert ign_read["x_axis"]["channel_key"] == "engine_load_pct"
    assert ign_read["x_axis"]["live_tuning"] == {
        "live_tunable": True,
        "mode": "ram_overlay",
        "capability": "explicit_axis",
        "axis_mono": "u8",
        "context_selector": {},
    }
    assert ign_read["y_axis"]["channel_key"] == "engine_rpm"
    assert ign_read["y_axis"]["live_tuning"]["live_tunable"] is False

    # Non-numeric read_rom_table also exposes live_tuning and axis channel_key=None.
    sw_read = _tool_json(server, "read_rom_table", {"table_id": "sw_launch"})
    assert sw_read["live_tuning"]["armed"] is True
    assert sw_read["table"]["live_tuning"]["live_tunable"] is False
    assert sw_read["x_axis"]["channel_key"] is None
    assert sw_read["y_axis"]["channel_key"] is None

    # 4. Detached manager or manager belonging to a different session falls back cleanly.
    other_session = _make_rich_rom_session(tmp_path, xmlid="OTHER01", with_live_tuning=False)
    bridge.set_live_tuning_manager(None)
    info_unarmed = _tool_json(server, "get_rom_info")
    assert info_unarmed["live_tuning"]["supported"] is True
    assert info_unarmed["live_tuning"]["provider_available"] is True
    assert info_unarmed["live_tuning"]["armed"] is False
    assert info_unarmed["live_tuning"]["active"] is False

    bridge.set_rom_session(other_session)
    bridge.set_live_tuning_manager(mgr)  # stale manager bound to old `session`
    other_info = _tool_json(server, "get_rom_info")
    assert other_info["live_tuning"]["supported"] is False
    assert other_info["live_tuning"]["provider_available"] is False
    assert other_info["live_tuning"]["armed"] is False
    assert other_info["live_tuning"]["allocations"] == []
    other_ign = _tool_json(server, "read_rom_table", {"table_id": "ign_main"})
    assert other_ign["table"]["live_tuning"]["sync_state"] == "idle"


def test_def_parsing_preserves_top_level_live_tuning_capability() -> None:
    pack = parse_definition_pack_document(
        {
            "schema_version": 1,
            "roms": [
                {
                    "rom_id": {
                        "xmlid": "CAP_TEST",
                        "internal_id_address": 0,
                        "internal_id_string": "CAP_TEST",
                        "file_size": 64,
                    },
                    "tables": [
                        {
                            "id": "t1",
                            "type": "1D",
                            "name": "Scalar",
                            "category": "Fuel",
                            "address": 16,
                            "storage_type": "uint8",
                            "endian": "big",
                            "size_x": 1,
                            "size_y": 1,
                            "live_tuning": {
                                "live_tunable": True,
                                "mode": "direct_scalar",
                                "capability": "top_level_cap",
                            },
                        }
                    ],
                }
            ],
        }
    )
    rom = pack.by_id("CAP_TEST")
    assert rom is not None
    tbl = rom.table_by_id("t1")
    assert tbl is not None and tbl.live_tuning is not None
    assert tbl.live_tuning.protocol_meta["capability"] == "top_level_cap"


def test_mcp_get_rom_diff_filters_summary_only_and_include_unmapped(tmp_path: Path) -> None:
    session = _make_rich_rom_session(tmp_path)
    # Apply edits across multiple categories/kinds + axis + unmapped + checksum bytes.
    session.write_table_cells("ign_main", {(0, 0): 12.0})
    session.write_axis_values("ign_main", "x", {0: 35.0})
    session.write_table_cells("fuel_trim", {(0, 0): 105.0})
    session.write_table_cells("rev_limit", {(0, 0): 7200.0})
    session.write_switch_state("sw_launch", "Enabled")
    session.write_bitwise_bit("bw_flags", "P0171 Lean", True)
    # Direct unmapped patch outside all tables/axes and checksums, plus checksum change.
    session.working[0x0120:0x0123] = b"\xde\xad\xbe"
    session.working[0x01FE:0x0200] = b"\x55\xaa"
    session._bump_revision()

    server, _bridge, _ctrl = _make_server(tmp_path, session, suffix="diff")

    full = _tool_json(server, "get_rom_diff", {"against": "stock"})
    assert full["changed_tables"] == 5
    assert full["total_changed_tables"] == 5
    assert "unmapped_bytes" not in full

    # Filter by category (case-insensitive substring)
    cat_ign = _tool_json(server, "get_rom_diff", {"category": "ign"})
    assert cat_ign["changed_tables"] == 1
    assert cat_ign["total_changed_tables"] == 5
    assert cat_ign["tables"][0]["table_id"] == "ign_main"
    assert cat_ign["tables"][0]["changed_axes"] == ["x"]

    # Filter by kind (exact, case-insensitive)
    kind_sw = _tool_json(server, "get_rom_diff", {"kind": "switch"})
    assert [t["table_id"] for t in kind_sw["tables"]] == ["sw_launch"]

    # Filter by search matching BitwiseSwitch bit description/name
    bit_search = _tool_json(server, "get_rom_diff", {"search": "p0171"})
    assert [t["table_id"] for t in bit_search["tables"]] == ["bw_flags"]

    # Combined filters
    combo = _tool_json(server, "get_rom_diff", {"category": "diagnostics", "kind": "BitwiseSwitch"})
    assert [t["table_id"] for t in combo["tables"]] == ["bw_flags"]

    # Compact summary_only mode omits "tables" and aggregates by category & kind
    summary = _tool_json(server, "get_rom_diff", {"summary_only": True})
    assert summary["summary_only"] is True
    assert "tables" not in summary
    assert summary["changed_tables"] == 5
    assert summary["total_changed_tables"] == 5
    assert summary["changed_axes_tables"] == 1
    assert summary["by_kind"] == {"1D": 1, "2D": 1, "3D": 1, "BitwiseSwitch": 1, "Switch": 1}
    cat_names = [b["category"] for b in summary["by_category"]]
    assert cat_names == ["Diagnostics", "Features", "Fuel", "Ignition", "Limiters"]

    # summary_only combined with filter + include_unmapped (omits runs in summary mode)
    summary_unm = _tool_json(
        server,
        "get_rom_diff",
        {"category": "Ignition", "summary_only": True, "include_unmapped": True},
    )
    assert summary_unm["changed_tables"] == 1
    assert summary_unm["total_changed_tables"] == 5
    assert "runs" not in summary_unm["unmapped_bytes"]
    assert summary_unm["unmapped_bytes"]["changed_bytes"] == 3
    assert summary_unm["unmapped_bytes"]["checksum_changed_bytes"] == 2
    assert summary_unm["unmapped_bytes"]["run_count"] == 1

    # include_unmapped with summary_only=False returns detailed runs
    with_unm = _tool_json(
        server, "get_rom_diff", {"category": "Ignition", "include_unmapped": True}
    )
    assert with_unm["unmapped_bytes"]["run_count"] == 1
    assert with_unm["unmapped_bytes"]["runs"][0]["start"] == "0x120"
    assert with_unm["unmapped_bytes"]["runs"][0]["end"] == "0x123"
    assert with_unm["unmapped_bytes"]["runs"][0]["after_hex"] == "DE AD BE"

    # include_checksums=True includes checksum run in unmapped_bytes
    with_cs = _tool_json(
        server,
        "get_rom_diff",
        {"include_unmapped": True, "include_checksums": True},
    )
    assert with_cs["unmapped_bytes"]["changed_bytes"] == 5
    assert with_cs["unmapped_bytes"]["run_count"] == 2
    assert any(r["in_checksum"] for r in with_cs["unmapped_bytes"]["runs"])

    # Invalid filter types return validation_error
    bad_summary = _call_tool(server, "get_rom_diff", {"summary_only": "yes"})
    assert bad_summary["isError"] is True
    assert "validation_error" in bad_summary["content"][0]["text"]


def test_mcp_read_rom_table_switch_and_bitwise_deltas(tmp_path: Path) -> None:
    session = _make_rich_rom_session(tmp_path)
    server, _bridge, _ctrl = _make_server(tmp_path, session, suffix="deltas")

    # 1. Unchanged Switch and BitwiseSwitch delta_stock
    sw_same = _tool_json(server, "read_rom_table", {"table_id": "sw_launch", "mode": "delta_stock"})
    assert sw_same["changed"] is False
    assert sw_same["state"] == "Disabled"
    assert sw_same["baseline_state"] == "Disabled"
    assert sw_same["delta"]["changed"] is False
    assert sw_same["delta"]["from_state"] == "Disabled"
    assert sw_same["delta"]["to_state"] == "Disabled"

    bw_same = _tool_json(server, "read_rom_table", {"table_id": "bw_flags", "mode": "delta_stock"})
    assert bw_same["changed"] is False
    assert bw_same["changed_bits"] == []
    assert bw_same["delta"]["changed_count"] == 0
    assert bw_same["delta"]["compared_bits"] == 2

    # 2. Mutate single-region Switch, multi-segment Switch, single & multi-address BitwiseSwitch
    session.write_switch_state("sw_launch", "Enabled")
    session.write_switch_state("sw_multi", "Active")
    session.write_bitwise_bits("bw_flags", {"P0420 Catalyst": False, "P0171 Lean": True})
    session.write_bitwise_bit("bw_multi", "DTC_A", True)

    sw_delta = _tool_json(
        server, "read_rom_table", {"table_id": "sw_launch", "mode": "delta_stock"}
    )
    assert sw_delta["changed"] is True
    assert sw_delta["state"] == "Enabled"
    assert sw_delta["baseline_state"] == "Disabled"
    assert sw_delta["raw_hex"] == "00 01"
    assert sw_delta["baseline_raw_hex"] == "00 00"
    assert sw_delta["delta"] == {
        "against": "stock",
        "changed": True,
        "from_state": "Disabled",
        "to_state": "Enabled",
        "from_raw_hex": "00 00",
        "to_raw_hex": "00 01",
    }

    sw_multi_delta = _tool_json(
        server, "read_rom_table", {"table_id": "sw_multi", "mode": "delta_stock"}
    )
    assert sw_multi_delta["changed"] is True
    assert sw_multi_delta["delta"]["from_state"] == "Stock"
    assert sw_multi_delta["delta"]["to_state"] == "Active"
    assert sw_multi_delta["delta"]["from_raw_hex"] == "11 22 33 44"
    assert sw_multi_delta["delta"]["to_raw_hex"] == "AA BB CC DD"

    bw_delta = _tool_json(server, "read_rom_table", {"table_id": "bw_flags", "mode": "delta_stock"})
    assert bw_delta["changed"] is True
    assert bw_delta["bits"] == {"P0420 Catalyst": False, "P0171 Lean": True}
    assert bw_delta["baseline_bits"] == {"P0420 Catalyst": True, "P0171 Lean": False}
    assert bw_delta["delta"]["changed_count"] == 2
    assert bw_delta["changed_bits"] == [
        {
            "name": "P0420 Catalyst",
            "from": True,
            "to": False,
            "transition": "ON -> OFF",
            "position": 0,
            "description": "Catalyst monitor",
        },
        {
            "name": "P0171 Lean",
            "from": False,
            "to": True,
            "transition": "OFF -> ON",
            "position": 1,
            "description": "Bank 1 lean monitor",
        },
    ]

    bw_multi_delta = _tool_json(
        server, "read_rom_table", {"table_id": "bw_multi", "mode": "delta_stock"}
    )
    assert bw_multi_delta["changed"] is True
    assert len(bw_multi_delta["changed_bits"]) == 1
    assert bw_multi_delta["changed_bits"][0]["name"] == "DTC_A"
    assert bw_multi_delta["changed_bits"][0]["address"] == "0x0000C0"
    assert bw_multi_delta["changed_bits"][0]["transition"] == "OFF -> ON"

    # 3. Same-ROM delta_compare + mirror divergence detection
    cmp_bytes = bytearray(session.working)
    cmp_bytes[0x0090:0x0092] = b"\x00\x00"  # Disabled in compare
    cmp_bytes[0x0094:0x0096] = b"\x00\x00"
    cmp_bytes[0x00B0] = 0x02  # Same primary as current working (bit1=ON, bit0=OFF)
    cmp_bytes[0x00B4] = 0x03  # Mirror differs from working mirror!
    cmp_path = tmp_path / "cmp_same.bin"
    cmp_path.write_bytes(bytes(cmp_bytes))
    session.load_compare(cmp_path)

    sw_cmp = _tool_json(
        server, "read_rom_table", {"table_id": "sw_launch", "mode": "delta_compare"}
    )
    assert sw_cmp["changed"] is True
    assert sw_cmp["delta"]["against"] == "compare"
    assert sw_cmp["delta"]["from_state"] == "Disabled"
    assert sw_cmp["delta"]["to_state"] == "Enabled"

    bw_mirror_cmp = _tool_json(
        server, "read_rom_table", {"table_id": "bw_flags", "mode": "delta_compare"}
    )
    assert bw_mirror_cmp["changed"] is True
    assert bw_mirror_cmp["changed_bits"] == []
    assert bw_mirror_cmp["delta"]["mirror_diff"] is True

    # 4. Cross-ROM delta_compare (different ROM IDs and fuzzy bit-name match)
    cmp_other = _make_rich_rom_session(tmp_path, xmlid="OTHER_CMP02")
    # Rebuild other session with slightly different bit name on bw_flags to verify fuzzy match
    other_bw = TableDef(
        id="bw_flags_other",
        type="BitwiseSwitch",
        name="Diagnostic Flags",
        category="Diagnostics",
        description="",
        address=0x00B0,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(BitDef(name="P0420 Catalyst [NOTE: Bank1]", position=0),),
    )
    other_tables = tuple(other_bw if t.id == "bw_flags" else t for t in cmp_other.definition.tables)
    other_def = RomDefinition(
        rom_id=cmp_other.definition.rom_id,
        checksum_layout=cmp_other.definition.checksum_layout,
        tables=other_tables,
    )
    other_sess = RomSession(other_def, bytes(cmp_other.working))
    session.set_compare_session(other_sess, label="OTHER_CMP02")

    sw_cross = _tool_json(
        server, "read_rom_table", {"table_id": "sw_launch", "mode": "delta_compare"}
    )
    assert sw_cross["compare_rom_id"] == "OTHER_CMP02"
    assert sw_cross["changed"] is True
    assert sw_cross["delta"]["from_state"] == "Disabled"
    assert sw_cross["delta"]["to_state"] == "Enabled"

    bw_cross = _tool_json(
        server, "read_rom_table", {"table_id": "bw_flags", "mode": "delta_compare"}
    )
    assert bw_cross["compare_rom_id"] == "OTHER_CMP02"
    assert bw_cross["changed"] is True
    assert bw_cross["delta"]["unmatched_bits"] == ["P0171 Lean"]
    assert bw_cross["changed_bits"][0]["name"] == "P0420 Catalyst"
    assert bw_cross["changed_bits"][0]["compare_name"] == "P0420 Catalyst [NOTE: Bank1]"
    assert bw_cross["changed_bits"][0]["transition"] == "ON -> OFF"

    # 5. Plain raw bloblist (not Switch, not BitwiseSwitch) still rejects delta_stock/delta_compare.
    raw_err = _call_tool(server, "read_rom_table", {"table_id": "raw_blob", "mode": "delta_stock"})
    assert raw_err["isError"] is True
    assert "validation_error" in raw_err["content"][0]["text"]


def test_mcp_diff_rom_bytes_unmapped_masked_checksums_bounds_and_compare(tmp_path: Path) -> None:
    session = _make_rich_rom_session(tmp_path)
    server, _bridge, _ctrl = _make_server(tmp_path, session, suffix="bytes")

    # 1. Clean ROM -> zero diffs
    clean = _tool_json(server, "diff_rom_bytes")
    assert clean["total_changed_bytes"] == 0
    assert clean["run_count"] == 0
    assert clean["runs"] == []

    # 2. Apply mapped edits (3D table + mirror + ROM axis + owned BitwiseSwitch bit)
    session.write_table_cells("ign_main", {(0, 0): 15.0})
    session.write_axis_values("ign_main", "x", {0: 45.0})
    session.write_bitwise_bit("bw_flags", "P0171 Lean", True)
    # Also apply unmapped bit edit in the SAME byte as bw_flags (bit 7 = 0x80, outside mask 0x03)
    session.working[0x00B0] |= 0x80
    # Unmapped contiguous code/data patch at 0x0140..0x0146
    session.working[0x0140:0x0146] = b"\xaa\xbb\xcc\xdd\xee\xff"
    # Adjacent unmapped (0x006F) + mapped fuel_trim (0x0070) to test boundary splitting
    session.working[0x006F] = 0x99
    session.working[0x0070] = 0x77
    # Checksum bytes at 0x01FE..0x0200
    session.working[0x01FE:0x0200] = b"\x12\x34"
    session._bump_revision()

    # Default: unmapped_only=True, include_checksums=False
    unm = _tool_json(server, "diff_rom_bytes")
    assert unm["unmapped_only"] is True
    assert unm["include_checksums"] is False
    assert unm["address_space_aligned"] is True
    # Unmapped bytes: 0x006F (1), 0x00B0 unowned bit (1), 0x0140..0x0146 (6) => 8 bytes in 3 runs
    assert unm["unmapped_changed_bytes"] == 8
    assert unm["matched_changed_bytes"] == 8
    assert unm["checksum_changed_bytes"] == 2
    assert unm["mapped_changed_bytes"] > 0
    assert unm["total_changed_bytes"] == (
        unm["mapped_changed_bytes"] + unm["unmapped_changed_bytes"] + unm["checksum_changed_bytes"]
    )
    assert [(r["start"], r["end"], r["length"]) for r in unm["runs"]] == [
        ("0x6F", "0x70", 1),
        ("0xB0", "0xB1", 1),
        ("0x140", "0x146", 6),
    ]
    assert all(r["mapped"] is False and r["in_checksum"] is False for r in unm["runs"])

    # include_checksums=True surfaces checksum run cleanly
    with_cs = _tool_json(server, "diff_rom_bytes", {"include_checksums": True})
    assert with_cs["matched_changed_bytes"] == 10
    assert with_cs["total_changed_bytes"] == unm["total_changed_bytes"]
    assert with_cs["run_count"] == 4
    cs_run = with_cs["runs"][-1]
    assert cs_run["start"] == "0x1FE"
    assert cs_run["end"] == "0x200"
    assert cs_run["in_checksum"] is True
    assert cs_run["after_hex"] == "12 34"

    # unmapped_only=False splits adjacent unmapped (0x6F) and mapped (0x70) and tags table_ids
    all_runs = _tool_json(
        server,
        "diff_rom_bytes",
        {"unmapped_only": False, "start_address": "0x6E", "end_address": "0x74"},
    )
    assert [(r["start"], r["end"], r["mapped"]) for r in all_runs["runs"]] == [
        ("0x6F", "0x70", False),
        ("0x70", "0x71", True),
    ]
    assert all_runs["runs"][1]["table_ids"] == ["fuel_trim"]

    # context_bytes + max_bytes_per_run truncation + max_runs capping
    ctx_res = _tool_json(
        server,
        "diff_rom_bytes",
        {
            "start_address": 0x0130,
            "end_address": 0x0150,
            "context_bytes": 2,
            "max_bytes_per_run": 3,
        },
    )
    assert ctx_res["returned_runs"] == 1
    run = ctx_res["runs"][0]
    assert run["length"] == 6
    assert run["truncated"] is True
    assert run["after_hex"] == "AA BB CC"
    assert run["leading_context_hex"] == "00 00"
    assert run["trailing_context_hex"] == "00 00"

    capped = _tool_json(server, "diff_rom_bytes", {"max_runs": 1})
    assert capped["run_count"] == 3
    assert capped["returned_runs"] == 1
    assert capped["truncated_runs"] is True
    assert capped["matched_changed_bytes"] == 8
    assert capped["total_changed_bytes"] == unm["total_changed_bytes"]

    # Validation errors for invalid address bounds and missing compare ROM
    inv_range = _call_tool(
        server, "diff_rom_bytes", {"start_address": "0x200", "end_address": "0x100"}
    )
    assert inv_range["isError"] is True
    assert "validation_error" in inv_range["content"][0]["text"]

    no_cmp = _call_tool(server, "diff_rom_bytes", {"against": "compare"})
    assert no_cmp["isError"] is True
    assert "validation_error" in no_cmp["content"][0]["text"]

    # Compare against shorter binary reports size_mismatch and uncompared_tail_bytes
    short_cmp = bytearray(session.stock_bytes[:0x0180])
    short_cmp[0x0140:0x0142] = b"\xaa\xbb"  # first 2 bytes match working; 0x0142..0x0146 differ
    short_path = tmp_path / "short_cmp.bin"
    short_path.write_bytes(bytes(short_cmp))
    session.load_compare(short_path)

    cmp_diff = _tool_json(
        server, "diff_rom_bytes", {"against": "compare", "start_address": "0x140"}
    )
    assert cmp_diff["size_mismatch"] is True
    assert cmp_diff["uncompared_tail_bytes"] == 0x80
    assert cmp_diff["cross_rom"] is False
    assert cmp_diff["address_space_aligned"] is False
    assert cmp_diff["runs"][0]["start"] == "0x142"
    assert cmp_diff["runs"][0]["end"] == "0x146"
    assert cmp_diff["runs"][0]["after_hex"] == "CC DD EE FF"

    # Cross-ROM compare session sets cross_rom=True, address_space_aligned=False, compare_rom_id
    other_sess = _make_rich_rom_session(tmp_path, xmlid="CROSS_BYTE01")
    session.set_compare_session(other_sess, label="CROSS_BYTE01")
    cross_diff = _tool_json(
        server,
        "diff_rom_bytes",
        {"against": "compare", "start_address": "0x140", "end_address": "0x150"},
    )
    assert cross_diff["cross_rom"] is True
    assert cross_diff["address_space_aligned"] is False
    assert cross_diff["compare_rom_id"] == "CROSS_BYTE01"
    assert cross_diff["runs"][0]["start"] == "0x140"
    assert cross_diff["runs"][0]["length"] == 6

    # get_rom_diff(..., against="compare", include_unmapped=True) surfaces address_space_aligned
    cross_rom_diff = _tool_json(
        server,
        "get_rom_diff",
        {"against": "compare", "summary_only": True, "include_unmapped": True},
    )
    assert cross_rom_diff["unmapped_bytes"]["cross_rom"] is True
    assert cross_rom_diff["unmapped_bytes"]["address_space_aligned"] is False

    # Tool is read-only and visible in read_only tool list
    ro_names = {spec.name for spec in server.registry.list_specs(read_only=True)}
    assert "diff_rom_bytes" in ro_names


def test_byte_diff_mapped_only_invariant_cross_rom_checksums_and_bit_mask_attribution(
    tmp_path: Path,
) -> None:
    # 1. Mapped-only edit preserves total_changed_bytes == mapped + unmapped + checksum
    session = _make_rich_rom_session(tmp_path)
    session.working[0x0070] = 0x77  # fuel_trim mapped byte only
    session._bump_revision()
    server, _bridge, _ctrl = _make_server(tmp_path, session, suffix="inv")
    mapped_only = _tool_json(server, "diff_rom_bytes")
    assert mapped_only["mapped_changed_bytes"] == 1
    assert mapped_only["unmapped_changed_bytes"] == 0
    assert mapped_only["checksum_changed_bytes"] == 0
    assert mapped_only["total_changed_bytes"] == 1
    assert mapped_only["matched_changed_bytes"] == 0
    assert mapped_only["run_count"] == 0

    # 2. Same-definition compare_session reports cross_rom=False and address_space_aligned=True
    same_def_sess = RomSession(session.definition, bytes(session.stock_bytes))
    session.set_compare_session(same_def_sess, label="SAME_DEF")
    same_cmp = _tool_json(server, "diff_rom_bytes", {"against": "compare"})
    assert same_cmp["cross_rom"] is False
    assert same_cmp["address_space_aligned"] is True
    assert same_cmp["compare_rom_id"] == session.definition.rom_id.xmlid

    # 3. Compare session with distinct checksum field excludes compare checksum offsets too
    cmp_cs_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="CMP_CS_ALT",
            internal_id_address=0,
            internal_id_string="CMP_CS_ALT",
            file_size=0x200,
        ),
        checksum_layout=ChecksumLayoutDef(
            key="cmp_alt_sum16",
            rom_size=0x200,
            recalculation_order=("sum16",),
            sum16_domains=(Sum16DomainDef(key="alt", start=0, end=0x1FC, field=0x1FA),),
            runtime32_domains=(),
        ),
        tables=session.definition.tables,
    )
    cmp_cs_buf = bytearray(session.stock_bytes)
    cmp_cs_buf[0x1FA:0x1FC] = b"\xaa\xbb"  # differs at compare session's checksum field
    cmp_cs_sess = RomSession(cmp_cs_def, bytes(cmp_cs_buf))
    session.set_compare_session(cmp_cs_sess, label="CMP_CS_ALT")
    cs_res = _tool_json(
        server,
        "diff_rom_bytes",
        {"against": "compare", "start_address": "0x1F8", "end_address": "0x200"},
    )
    assert cs_res["cross_rom"] is True
    assert cs_res["address_space_aligned"] is False
    assert cs_res["checksum_changed_bytes"] == 2
    assert cs_res["unmapped_changed_bytes"] == 0
    assert cs_res["matched_changed_bytes"] == 0
    assert cs_res["total_changed_bytes"] == 2
    assert cs_res["runs"] == []

    # 4. Bit-mask-aware table_ids attribution for shared-byte BitwiseSwitch & 16-bit masked tables
    bw_a = TableDef(
        id="bw_bit0",
        type="BitwiseSwitch",
        name="Bit 0",
        category="Diag",
        description="",
        address=0x0010,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(BitDef(name="B0", position=0),),  # mask 0x01
    )
    bw_b = TableDef(
        id="bw_bits12",
        type="BitwiseSwitch",
        name="Bits 1-2",
        category="Diag",
        description="",
        address=0x0010,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=(BitDef(name="B1", position=1), BitDef(name="B2", position=2)),  # mask 0x06
    )
    bw_c = TableDef(
        id="bw_high5",
        type="BitwiseSwitch",
        name="Bits 3-7",
        category="Diag",
        description="",
        address=0x0010,
        storage_type="uint8",
        endian="big",
        size_x=1,
        size_y=1,
        bits=tuple(BitDef(name=f"B{p}", position=p) for p in range(3, 8)),  # mask 0xF8
    )
    masked_u16 = TableDef(
        id="masked_low_byte",
        type="1D",
        name="Low Byte Only",
        category="Fuel",
        description="",
        address=0x0020,
        storage_type="uint16",
        endian="big",
        size_x=1,
        size_y=1,
        bit_mask=0x00FF,  # 0x20 has mask 0x00 (unowned), 0x21 has mask 0xFF (owned)
        scaling=ScalingDef(),
    )
    mask_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid="MASK_ATTR",
            internal_id_address=0,
            internal_id_string="MASK_ATTR",
            file_size=0x40,
        ),
        checksum_layout=None,
        tables=(bw_a, bw_b, bw_c, masked_u16),
    )
    mask_sess = RomSession(mask_def, bytes(0x40))
    mask_sess.working[0x0010] ^= 0x01  # only bw_bit0's bit changed
    mask_sess.working[0x0020] ^= 0x55  # high byte of uint16 with byte_mask == 0 -> unmapped
    mask_sess.working[0x0021] ^= 0x33  # low byte of uint16 with byte_mask == 0xFF -> mapped
    mask_res = compute_rom_byte_diff(
        mask_sess, options=ByteDiffOptions(unmapped_only=False, include_checksums=False)
    )
    by_start = {run.start: run for run in mask_res.runs}
    assert by_start[0x0010].mapped is True
    assert by_start[0x0010].table_ids == ("bw_bit0",)
    assert by_start[0x0020].mapped is False
    assert by_start[0x0020].table_ids == ()
    assert by_start[0x0021].mapped is True
    assert by_start[0x0021].table_ids == ("masked_low_byte",)


def test_mcp_byte_diff_scans_outside_bridge_invoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _make_rich_rom_session(tmp_path)
    session.working[0x0140:0x0144] = b"\x01\x02\x03\x04"
    session._bump_revision()
    server, bridge, _ctrl = _make_server(tmp_path, session, suffix="offui")

    in_invoke = False
    orig_invoke = bridge.invoke

    def _tracked_invoke(fn: Any) -> Any:
        nonlocal in_invoke
        in_invoke = True
        try:
            return orig_invoke(fn)
        finally:
            in_invoke = False

    observed_in_invoke: list[bool] = []
    orig_from_snapshot = compute_rom_byte_diff_from_snapshot

    def _tracked_compute(snapshot: Any, *, options: Any = None) -> Any:
        observed_in_invoke.append(in_invoke)
        return orig_from_snapshot(snapshot, options=options)

    monkeypatch.setattr(bridge, "invoke", _tracked_invoke)
    monkeypatch.setattr(
        "nulz.mcp.tools_read_rom_diff.compute_rom_byte_diff_from_snapshot",
        _tracked_compute,
    )

    _tool_json(server, "diff_rom_bytes")
    _tool_json(server, "get_rom_diff", {"include_unmapped": True})
    assert observed_in_invoke == [False, False]


def test_core_live_tuning_helpers_and_byte_diff_validation(tmp_path: Path) -> None:
    session = _make_rich_rom_session(tmp_path)
    assert safe_live_status(None) == LiveTuningStatus()
    assert is_live_tuning_status_active(LiveTuningStatus()) is False
    assert is_live_tuning_status_active(LiveTuningStatus(locked_keep_ram=True)) is True
    assert is_live_tuning_active(None, session) is False
    tbl = session.definition.tables[0]
    assert safe_table_live_state(None, session, tbl) is LiveSyncState.IDLE
    assert find_live_tuning_provider(None, session) is None

    snap = snapshot_rom_byte_diff(session, against="stock")
    with pytest.raises(ValueError, match=r"options\.against"):
        compute_rom_byte_diff_from_snapshot(snap, options=ByteDiffOptions(against="compare"))
    with pytest.raises(ValueError, match="max_runs"):
        compute_rom_byte_diff(session, options=ByteDiffOptions(max_runs=0))
    with pytest.raises(ValueError, match="max_bytes_per_run"):
        compute_rom_byte_diff(session, options=ByteDiffOptions(max_bytes_per_run=0))
    with pytest.raises(ValueError, match="context_bytes"):
        compute_rom_byte_diff(session, options=ByteDiffOptions(context_bytes=-1))
