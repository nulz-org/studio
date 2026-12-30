"""Unit and MCP tests for dynamic ROM image resolution, overlays, and feature-aware compare."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any

import pytest
from nulz_studio_sdk import (
    LiveTuningTableMeta,
    OverlayTableSpec,
    PluginHost,
    RomDefinitionOverlay,
    RomDefinitionOverlayRegistry,
    RomFeatureInfo,
    RomImageResolution,
    RomImageResolverRegistry,
    RomLiveTuningMeta,
)

from nulz.controller import DashboardController
from nulz.mcp import DashboardMcpServer, HeadlessWorkbenchBridge, McpProtocolHandler
from nulz.rom import (
    RomDefinition,
    RomDefinitionPack,
    RomSession,
    RomSessionManager,
    compare_table_availability,
    compare_table_status,
    compute_diff_summary,
    compute_feature_compare_summary,
    compute_view_matrix,
    copy_table_between_sessions,
    copy_table_from_compare,
    definitions_effectively_equal,
    load_definition_pack,
    materialize_rom_overlay,
    resolve_rom_image,
)
from nulz.rom.byte_diff import ByteDiffOptions, compute_rom_byte_diff
from nulz.rom.codec import match_table_in_definition, match_table_with_fallback
from nulz.rom.live_tuning import find_live_tuning_provider

if TYPE_CHECKING:
    from pathlib import Path

_ROM_SIZE = 512
_MAGIC_ADDR = 0x1E0
_MAGIC_PATCH_A = b"P1A!"
_MAGIC_PATCH_B = b"P1B!"  # Same logical features, relocated addresses
_MAGIC_PATCH_C = b"P1C!"  # Subset of features (map_switching only, no launch_control)
_MAGIC_VARIANT = b"VAR1"


def _write_stock_pack(tmp_path: Path) -> Path:
    """Create a strictly stock synthetic ROM definition pack (zero unpatched tables)."""
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNTH_STOCK_A",
                    "internal_id_address": 0,
                    "internal_id_string": "SYNT01",
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_timing",
                        "type": "3D",
                        "name": "Main Timing",
                        "category": "Ignition",
                        "description": "Stock ignition map",
                        "address": 0x0020,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 2,
                        "size_y": 2,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Load",
                            "address": 0x0030,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 2,
                            "scaling": {
                                "name": "pct",
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0034,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 2,
                            "scaling": {
                                "name": "rpm",
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "rev_limit",
                        "type": "1D",
                        "name": "Rev Limit",
                        "category": "Limiters",
                        "description": "Fuel cut RPM",
                        "address": 0x0040,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "name": "rpm",
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                    {
                        "id": "stock_curve",
                        "type": "2D",
                        "name": "Target Curve",
                        "category": "Fuel",
                        "description": "Base 2D curve",
                        "address": 0x0050,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 3,
                        "size_y": 1,
                        "scaling": {
                            "name": "deg",
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ],
            }
        ],
    }
    pack_path = tmp_path / "synth_stock.romdef.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2), encoding="utf-8")
    return pack_path


def _make_base_image(
    *,
    internal_id: bytes = b"SYNT01",
    timing: tuple[int, int, int, int] = (10, 12, 14, 16),
    rev_limit: int = 7000,
    curve: tuple[int, int, int] = (20, 25, 30),
) -> bytearray:
    buf = bytearray(b"\xff" * _ROM_SIZE)
    buf[0 : len(internal_id)] = internal_id
    buf[0x20:0x24] = bytes(timing)
    buf[0x30:0x32] = bytes((20, 80))
    struct.pack_into(">2H", buf, 0x34, 2000, 6000)
    struct.pack_into(">H", buf, 0x40, rev_limit)
    buf[0x50:0x53] = bytes(curve)
    return buf


def _make_patched_image(
    *,
    magic: bytes = _MAGIC_PATCH_A,
    timing: tuple[int, int, int, int] = (10, 12, 14, 16),
    slot2_timing: tuple[int, int, int, int] = (10, 12, 14, 16),
    slot2_rev: int = 7000,
    launch_rpm: int = 4200,
    launch_switch: int = 1,
    rev_limit: int = 7000,
) -> bytes:
    buf = _make_base_image(timing=timing, rev_limit=rev_limit)
    buf[_MAGIC_ADDR : _MAGIC_ADDR + 4] = magic
    if magic == _MAGIC_PATCH_B:
        slot2_addr, slot2_rev_addr, launch_addr, sw_addr = 0x100, 0x110, 0x114, 0x118
    else:
        slot2_addr, slot2_rev_addr, launch_addr, sw_addr = 0x090, 0x0A0, 0x0A4, 0x0A8
    buf[slot2_addr : slot2_addr + 4] = bytes(slot2_timing)
    struct.pack_into(">H", buf, slot2_rev_addr, slot2_rev)
    if magic != _MAGIC_PATCH_C:
        struct.pack_into(">H", buf, launch_addr, launch_rpm)
        buf[sw_addr] = launch_switch
    return bytes(buf)


def _build_overlay_for_magic(magic: bytes, *, include_live: bool = True) -> RomDefinitionOverlay:
    relocated = magic == _MAGIC_PATCH_B
    slot2_addr = 0x100 if relocated else 0x090
    slot2_rev_addr = 0x110 if relocated else 0x0A0
    launch_addr = 0x114 if relocated else 0x0A4
    sw_addr = 0x118 if relocated else 0x0A8

    features: list[RomFeatureInfo] = [
        RomFeatureInfo(
            id="map_switching",
            label="Map Switching",
            source="synth.overlay",
            details={"slots": 2},
        ),
    ]
    added: list[OverlayTableSpec] = [
        OverlayTableSpec(
            id="slot2_main_timing",
            feature_id="map_switching",
            compare_base_table_id="main_timing",
            definition={
                "type": "3D",
                "name": "Map 2 - Main Timing",
                "category": "Ignition",
                "description": "Relocated multi-map ignition slot 2",
                "address": slot2_addr,
                "storage_type": "uint8",
                "endian": "big",
                "size_x": 2,
                "size_y": 2,
                "scaling": {
                    "name": "deg",
                    "units": "deg",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                },
                "x_axis": {
                    "kind": "rom",
                    "name": "Load",
                    "address": 0x0030,
                    "storage_type": "uint8",
                    "endian": "big",
                    "length": 2,
                    "scaling": {
                        "name": "pct",
                        "units": "%",
                        "expression": "x",
                        "to_raw": "x",
                        "format": "0",
                    },
                },
                "y_axis": {
                    "kind": "rom",
                    "name": "RPM",
                    "address": 0x0034,
                    "storage_type": "uint16",
                    "endian": "big",
                    "length": 2,
                    "scaling": {
                        "name": "rpm",
                        "units": "RPM",
                        "expression": "x",
                        "to_raw": "x",
                        "format": "0",
                    },
                },
            },
        ),
        OverlayTableSpec(
            id="slot2_rev_limit",
            feature_id="map_switching",
            compare_base_table_id="rev_limit",
            definition={
                "type": "1D",
                "name": "Map 2 - Rev Limit",
                "category": "Limiters",
                "description": "Slot 2 rev limit",
                "address": slot2_rev_addr,
                "storage_type": "uint16",
                "endian": "big",
                "size_x": 1,
                "size_y": 1,
                "scaling": {
                    "name": "rpm",
                    "units": "RPM",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                },
            },
        ),
    ]
    if magic != _MAGIC_PATCH_C:
        features.append(
            RomFeatureInfo(
                id="launch_control",
                label="Launch Control",
                source="synth.overlay",
                details={"mode": "stationary"},
            )
        )
        added.extend(
            [
                OverlayTableSpec(
                    id="launch_rpm",
                    feature_id="launch_control",
                    compare_base_table_id=None,
                    definition={
                        "type": "1D",
                        "name": "Launch Control RPM",
                        "category": "Custom Features",
                        "description": "Stationary launch target RPM",
                        "address": launch_addr,
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "scaling": {
                            "name": "rpm",
                            "units": "RPM",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                    },
                ),
                OverlayTableSpec(
                    id="launch_enable",
                    feature_id="launch_control",
                    compare_base_table_id=None,
                    definition={
                        "type": "Switch",
                        "name": "Launch Control Enable",
                        "category": "Custom Features",
                        "description": "Enable/disable launch control",
                        "address": sw_addr,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "states": [
                            {"name": "Disabled", "data": "00"},
                            {"name": "Enabled", "data": "01"},
                        ],
                    },
                ),
            ]
        )

    live_meta = (
        RomLiveTuningMeta(
            protocol="synth-ram",
            allowed_windows=((0xFFFF8000, 0xFFFF9000),),
            protocol_meta={
                "config_addr": 0x01C0 if not relocated else 0x01D0,
                "pool_base": 0xFFFF8000,
                "pool_size": 0x1000,
                "layout": "reloc" if relocated else "std",
            },
        )
        if include_live
        else None
    )
    return RomDefinitionOverlay(
        detected_features=tuple(features),
        table_renames={
            "main_timing": "Map 1 - Main Timing",
            "rev_limit": "Map 1 - Rev Limit",
        },
        added_tables=tuple(added),
        live_tuning=live_meta,
        table_live_tuning={
            "main_timing": LiveTuningTableMeta(
                live_tunable=True, mode="ram_pool", protocol_meta={"slot_id": 0}
            ),
            "slot2_main_timing": LiveTuningTableMeta(
                live_tunable=True, mode="ram_pool", protocol_meta={"slot_id": 1}
            ),
        },
    )


class _SynthResolver:
    resolver_id = "synth.resolver"
    display_name = "Synth Resolver"
    priority = 50

    def resolve_image(
        self,
        image_bytes: bytes,
        *,
        base_definition: Any = None,
        pack: Any = None,
    ) -> RomImageResolution | None:
        del pack
        tag = image_bytes[_MAGIC_ADDR : _MAGIC_ADDR + 4]
        if tag == _MAGIC_VARIANT:
            return RomImageResolution(
                match_kind="calibration_variant",
                code_layout_id="code_layout_v1",
                checksum_layout_id="cs_layout_v1",
                base_xmlid="SYNTH_STOCK_A",
            )
        if tag in (_MAGIC_PATCH_A, _MAGIC_PATCH_B, _MAGIC_PATCH_C):
            return RomImageResolution(
                match_kind="patched",
                code_layout_id="code_layout_b" if tag == _MAGIC_PATCH_B else "code_layout_a",
                checksum_layout_id="cs_layout_v1",
                base_definition=base_definition,
                base_xmlid="SYNTH_STOCK_A",
            )
        if base_definition is not None:
            return RomImageResolution(
                match_kind="known_stock",
                code_layout_id="code_layout_stock",
                checksum_layout_id="cs_layout_v1",
                base_definition=base_definition,
            )
        return None


class _SynthOverlayProvider:
    provider_id = "synth.overlay"
    display_name = "Synth Overlay Provider"
    priority = 50

    def __init__(self, *, include_live: bool = True) -> None:
        self._include_live = include_live

    def resolve_overlay(
        self,
        image_bytes: bytes,
        base_definition: Any,
    ) -> RomDefinitionOverlay | None:
        del base_definition
        tag = image_bytes[_MAGIC_ADDR : _MAGIC_ADDR + 4]
        if tag in (_MAGIC_PATCH_A, _MAGIC_PATCH_B, _MAGIC_PATCH_C):
            return _build_overlay_for_magic(tag, include_live=self._include_live)
        return None


class _StubLiveProvider:
    provider_id = "synth.live_provider"
    display_name = "Synth Live Provider"
    priority = 10

    def supports_rom(self, rom_def: Any) -> bool:
        return rom_def.live_tuning is not None

    def create_manager(self, session: Any, controller: Any = None, **kwargs: Any) -> Any:
        del session, controller, kwargs
        return object()


def _registries(
    *, include_live: bool = True
) -> tuple[RomImageResolverRegistry, RomDefinitionOverlayRegistry]:
    res_reg = RomImageResolverRegistry()
    res_reg.register(_SynthResolver())
    ov_reg = RomDefinitionOverlayRegistry()
    ov_reg.register(_SynthOverlayProvider(include_live=include_live))
    return res_reg, ov_reg


def _mcp_call(handler: McpProtocolHandler, name: str, args: dict[str, Any]) -> dict[str, Any]:
    resp = handler.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    assert isinstance(resp, dict)
    result = resp["result"]
    assert not result.get("isError", False), result
    return json.loads(result["content"][0]["text"])


def test_stock_vs_patched_materialization_and_two_level_live_tuning(tmp_path: Path) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    res_reg, ov_reg = _registries(include_live=True)
    host = PluginHost()
    host.live_tuning_providers.register(_StubLiveProvider())

    stock_path = tmp_path / "stock.bin"
    stock_path.write_bytes(bytes(_make_base_image()))
    stock_sess = RomSession.open_image(
        stock_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    assert stock_sess.definition.match_kind == "known_stock"
    assert stock_sess.definition.code_layout_id == "code_layout_stock"
    assert stock_sess.definition.checksum_layout_id == "cs_layout_v1"
    assert stock_sess.definition.detected_features == ()
    assert stock_sess.definition.live_tuning is None
    assert tuple(t.id for t in stock_sess.base_definition.tables) == tuple(
        t.id for t in stock_sess.definition.tables
    )
    assert stock_sess.definition.table_by_id("slot2_main_timing") is None
    assert find_live_tuning_provider(host, stock_sess) is None

    # Patched ROM materializes renames, added tables, detected_features, and two-level live_tuning.
    patched_path = tmp_path / "patched.bin"
    patched_path.write_bytes(_make_patched_image(magic=_MAGIC_PATCH_A))
    patched_sess = RomSession.open_image(
        patched_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    pdef = patched_sess.definition
    assert pdef.match_kind == "patched"
    assert pdef.code_layout_id == "code_layout_a"
    assert pdef.checksum_layout_id == "cs_layout_v1"
    assert tuple(f.id for f in pdef.detected_features) == ("map_switching", "launch_control")
    base_main = patched_sess.base_definition.table_by_id("main_timing")
    assert base_main is not None
    assert base_main.name == "Main Timing"
    renamed = pdef.table_by_id("main_timing")
    assert renamed is not None
    assert renamed.name == "Map 1 - Main Timing"
    assert renamed.feature_id is None
    assert renamed.live_tuning is not None
    assert renamed.live_tuning.protocol_meta["slot_id"] == 0
    slot2 = pdef.table_by_id("slot2_main_timing")
    assert slot2 is not None
    assert slot2.feature_id == "map_switching"
    assert slot2.compare_base_table_id == "main_timing"
    assert slot2.live_tuning is not None
    assert slot2.live_tuning.protocol_meta["slot_id"] == 1
    assert pdef.live_tuning is not None
    assert pdef.live_tuning.allowed_windows == ((0xFFFF8000, 0xFFFF9000),)
    assert find_live_tuning_provider(host, patched_sess) is not None

    # Two-level Live Tuning: when ROM-level live_tuning is None, per-table metadata is stripped.
    res_nolive, ov_nolive = _registries(include_live=False)
    nolive_sess = RomSession.open_image(
        patched_path, pack, resolver_registry=res_nolive, overlay_registry=ov_nolive
    )
    assert nolive_sess.definition.live_tuning is None
    assert nolive_sess.table("main_timing").live_tuning is None
    assert nolive_sess.table("slot2_main_timing").live_tuning is None
    assert find_live_tuning_provider(host, nolive_sess) is None

    # Calibration variant with unrecognized internal ID resolves via resolver base_xmlid.
    var_buf = _make_base_image(internal_id=b"UNKN99")
    var_buf[_MAGIC_ADDR : _MAGIC_ADDR + 4] = _MAGIC_VARIANT
    var_path = tmp_path / "variant.bin"
    var_path.write_bytes(bytes(var_buf))
    var_sess = RomSession.open_image(
        var_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    assert var_sess.definition.rom_id.xmlid == "SYNTH_STOCK_A"
    assert var_sess.definition.match_kind == "calibration_variant"
    assert var_sess.definition.detected_features == ()


def test_compare_patched_vs_stock_fallback_unavailable_and_copy(tmp_path: Path) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    res_reg, ov_reg = _registries()

    stock_path = tmp_path / "stock.bin"
    stock_path.write_bytes(bytes(_make_base_image(timing=(10, 12, 14, 16), rev_limit=7000)))

    patched_path = tmp_path / "patched.bin"
    patched_path.write_bytes(
        _make_patched_image(
            magic=_MAGIC_PATCH_A,
            timing=(11, 12, 14, 16),  # +1 deg on Map 1 (0,0) vs stock
            slot2_timing=(10, 12, 14, 16),  # unmodified vs stock base!
            slot2_rev=7400,  # +400 RPM vs stock Rev Limit
            launch_rpm=4500,
        )
    )

    sess = RomSession.open_image(
        patched_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    sess.load_compare(stock_path, pack=pack)

    # Same xmlid, different overlays -> MUST use compare_session, NOT raw compare_bytes.
    assert sess.compare_session is not None
    assert sess.compare_bytes is None
    assert not definitions_effectively_equal(sess.definition, sess.compare_session.definition)

    # Renamed stock table pairs directly (via_base_fallback=False).
    st_main = compare_table_status(sess, "main_timing")
    assert st_main.available is True
    assert st_main.via_base_fallback is False
    assert st_main.compare_table_id == "main_timing"
    assert st_main.compare_table_name == "Main Timing"

    # Slot 2 matches Stock base via compare_base_table_id fallback.
    st_slot2 = compare_table_status(sess, "slot2_main_timing")
    assert st_slot2.available is True
    assert st_slot2.via_base_fallback is True
    assert st_slot2.compare_table_id == "main_timing"
    assert st_slot2.compare_table_name == "Main Timing"

    # Patch-only tables with compare_base_table_id=None are unavailable with clear reason.
    st_launch = compare_table_status(sess, "launch_rpm")
    assert st_launch.available is False
    assert st_launch.via_base_fallback is False
    assert st_launch.reason is not None
    assert "Launch Control" in st_launch.reason
    avail, reason = compare_table_availability(sess, "launch_enable")
    assert avail is False
    assert reason is not None

    # Diff summary: slot2_main_timing matches stock base (0 diff -> omitted);
    # main_timing (+1) and slot2_rev_limit (+400 via_base_fallback=True) appear.
    diffs = {d.table_id: d for d in compute_diff_summary(sess, against="compare")}
    assert "main_timing" in diffs
    assert diffs["main_timing"].via_base_fallback is False
    assert "slot2_main_timing" not in diffs
    assert "slot2_rev_limit" in diffs
    assert diffs["slot2_rev_limit"].via_base_fallback is True
    assert diffs["slot2_rev_limit"].compare_table_id == "rev_limit"
    assert "launch_rpm" not in diffs
    assert "launch_enable" not in diffs

    # Tune slot2_main_timing -> delta appears with via_base_fallback=True, Copy From Compare resets!
    sess.write_table_cells("slot2_main_timing", {(0, 0): 18.0}, label="Tune slot2")
    diffs_after = {d.table_id: d for d in compute_diff_summary(sess, against="compare")}
    assert "slot2_main_timing" in diffs_after
    assert diffs_after["slot2_main_timing"].via_base_fallback is True
    copy_res = copy_table_from_compare(sess, "slot2_main_timing")
    assert copy_res.via_base_fallback is True
    assert copy_res.cells_copied == 1
    assert sess.read_cell("slot2_main_timing", 0, 0) == pytest.approx(10.0)
    assert "slot2_main_timing" not in {
        d.table_id for d in compute_diff_summary(sess, against="compare")
    }

    # Copy From Compare on patch-only table is blocked and preserves bytes.
    before_bytes = bytes(sess.working)
    with pytest.raises(KeyError, match="Launch Control"):
        copy_table_from_compare(sess, "launch_rpm")
    assert bytes(sess.working) == before_bytes

    # Feature compare summary reports primary-only features, fallback count, and unavailable list.
    fsum = compute_feature_compare_summary(sess)
    assert fsum is not None
    assert fsum.differs is True
    assert tuple(f.id for f in fsum.only_in_primary) == ("map_switching", "launch_control")
    assert fsum.only_in_compare == ()
    assert fsum.shared_ids == ()
    assert fsum.fallback_tables_count == 2
    assert {tid for tid, _n, _f, _r in fsum.unavailable_tables} == {"launch_rpm", "launch_enable"}


def test_compare_stock_vs_patched_relocated_patched_vs_patched_and_stock_vs_stock(
    tmp_path: Path,
) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    res_reg, ov_reg = _registries()

    stock_a_path = tmp_path / "stock_a.bin"
    stock_b_path = tmp_path / "stock_b.bin"
    patched_a_path = tmp_path / "patched_a.bin"
    patched_b_path = tmp_path / "patched_b.bin"
    patched_c_path = tmp_path / "patched_c.bin"

    stock_a_path.write_bytes(bytes(_make_base_image(timing=(10, 12, 14, 16), rev_limit=7000)))
    stock_b_path.write_bytes(bytes(_make_base_image(timing=(10, 12, 14, 18), rev_limit=7000)))
    patched_a_path.write_bytes(
        _make_patched_image(
            magic=_MAGIC_PATCH_A,
            timing=(13, 12, 14, 16),
            slot2_timing=(15, 16, 17, 18),
            launch_rpm=4200,
        )
    )
    patched_b_path.write_bytes(
        _make_patched_image(
            magic=_MAGIC_PATCH_B,
            timing=(13, 12, 14, 16),
            slot2_timing=(15, 16, 17, 20),  # differs at (1,1) despite relocated address 0x100
            launch_rpm=4600,  # differs despite relocated address 0x114
        )
    )
    patched_c_path.write_bytes(
        _make_patched_image(
            magic=_MAGIC_PATCH_C,
            timing=(13, 12, 14, 16),
            slot2_timing=(15, 16, 17, 19),
        )
    )

    # 1. Stock vs Patched: renamed base tables pair cleanly, zero patch-only leakage into stock.
    s_stock = RomSession.open_image(
        stock_a_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    s_stock.load_compare(patched_a_path, pack=pack)
    assert s_stock.compare_session is not None
    assert s_stock.definition.table_by_id("slot2_main_timing") is None
    assert s_stock.definition.table_by_id("launch_rpm") is None
    st_main = compare_table_status(s_stock, "main_timing")
    assert st_main.available is True
    assert st_main.via_base_fallback is False
    assert st_main.compare_table_name == "Map 1 - Main Timing"
    stock_diffs = {d.table_id: d for d in compute_diff_summary(s_stock, against="compare")}
    assert list(stock_diffs) == ["main_timing"]
    fsum_sp = compute_feature_compare_summary(s_stock)
    assert fsum_sp is not None
    assert fsum_sp.differs is True
    assert fsum_sp.only_in_primary == ()
    assert tuple(f.id for f in fsum_sp.only_in_compare) == ("map_switching", "launch_control")

    # 2. Patched (A) vs Patched (B) with different relocated addresses under the SAME xmlid.
    s_pa = RomSession.open_image(
        patched_a_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    s_pa.load_compare(patched_b_path, pack=pack)
    assert s_pa.compare_session is not None
    assert s_pa.compare_bytes is None
    assert s_pa.table("slot2_main_timing").address == 0x090
    assert s_pa.compare_session.table("slot2_main_timing").address == 0x100
    assert compare_table_status(s_pa, "slot2_main_timing").via_base_fallback is False
    assert compare_table_status(s_pa, "launch_rpm").via_base_fallback is False
    pb_diffs = {d.table_id: d for d in compute_diff_summary(s_pa, against="compare")}
    assert set(pb_diffs) == {"slot2_main_timing", "launch_rpm"}
    assert pb_diffs["slot2_main_timing"].changed_cells == 1
    assert pb_diffs["slot2_main_timing"].via_base_fallback is False
    assert pb_diffs["launch_rpm"].max_delta == pytest.approx(-400.0)
    fsum_pp = compute_feature_compare_summary(s_pa)
    assert fsum_pp is not None
    assert fsum_pp.differs is False
    assert fsum_pp.shared_ids == ("map_switching", "launch_control")

    # 3. Patched (A) vs Patched (C) partial subset: shared slot pairs directly, missing is N/A.
    s_pa.load_compare(patched_c_path, pack=pack)
    assert compare_table_status(s_pa, "slot2_main_timing").available is True
    assert compare_table_status(s_pa, "slot2_main_timing").via_base_fallback is False
    assert compare_table_status(s_pa, "launch_rpm").available is False

    # 4. Stock vs Stock fast path preserved (compare_bytes used, compare_session is None).
    s_fast = RomSession.open_image(
        stock_a_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    s_fast.load_compare(stock_b_path, pack=pack)
    assert s_fast.compare_session is None
    assert s_fast.compare_bytes is not None
    fast_diffs = compute_diff_summary(s_fast, against="compare")
    assert len(fast_diffs) == 1
    assert fast_diffs[0].table_id == "main_timing"
    assert fast_diffs[0].changed_cells == 1


def test_session_manager_and_mcp_tools_expose_overlay_and_compare_semantics(
    tmp_path: Path,
) -> None:
    pack_path = _write_stock_pack(tmp_path)
    pack = load_definition_pack(pack_path)
    stock_path = tmp_path / "stock.bin"
    patched_path = tmp_path / "patched.bin"
    stock_path.write_bytes(bytes(_make_base_image(timing=(10, 12, 14, 16), rev_limit=7000)))
    patched_path.write_bytes(
        _make_patched_image(
            magic=_MAGIC_PATCH_A,
            timing=(12, 12, 14, 16),
            slot2_timing=(14, 12, 14, 16),
            slot2_rev=7300,
            launch_rpm=4300,
        )
    )

    # RomSessionManager integrates resolver/overlay registries and fallback copy.
    res_reg, ov_reg = _registries()
    mgr = RomSessionManager(resolver_registry=res_reg, overlay_registry=ov_reg)
    _sid_p, sess_p = mgr.open_image(patched_path, pack)
    _sid_s, sess_s = mgr.open_image(stock_path, pack)
    cross_res = copy_table_between_sessions(sess_s, "main_timing", sess_p, "slot2_main_timing")
    assert cross_res.cells_copied == 1
    assert sess_p.read_cell("slot2_main_timing", 0, 0) == pytest.approx(10.0)

    # MCP end-to-end with HeadlessWorkbenchBridge & PluginHost registries.
    ctrl = DashboardController(settings_path=None)
    ctrl.plugin_host.rom_image_resolvers.register(_SynthResolver())
    ctrl.plugin_host.rom_overlay_providers.register(_SynthOverlayProvider(include_live=True))
    ctrl.plugin_host.live_tuning_providers.register(_StubLiveProvider())
    bridge = HeadlessWorkbenchBridge(ctrl)
    mcp_server = DashboardMcpServer(bridge, write_runtime_file=False)
    handler = mcp_server.protocol

    try:
        # Open Stock ROM -> stock-only metadata, live tuning unsupported.
        _mcp_call(
            handler,
            "open_rom_session",
            {"action": "open", "path": str(stock_path), "defs_path": str(pack_path)},
        )
        stock_info = _mcp_call(handler, "get_rom_info", {})
        assert stock_info["match_kind"] == "known_stock"
        assert stock_info["detected_features"] == []
        assert stock_info["live_tuning"]["supported"] is False
        assert stock_info["live_tuning"]["provider_available"] is False
        stock_tables = _mcp_call(handler, "list_rom_tables", {})
        assert {t["id"] for t in stock_tables["tables"]} == {
            "main_timing",
            "rev_limit",
            "stock_curve",
        }

        # Open Patched ROM + load Stock Compare ROM.
        _mcp_call(
            handler,
            "open_rom_session",
            {"action": "open", "path": str(patched_path), "defs_path": str(pack_path)},
        )
        _mcp_call(handler, "open_rom_session", {"action": "load_compare", "path": str(stock_path)})

        p_info = _mcp_call(handler, "get_rom_info", {})
        assert p_info["match_kind"] == "patched"
        assert p_info["code_layout_id"] == "code_layout_a"
        assert p_info["checksum_layout_id"] == "cs_layout_v1"
        assert [f["id"] for f in p_info["detected_features"]] == [
            "map_switching",
            "launch_control",
        ]
        assert p_info["live_tuning"]["supported"] is True
        assert p_info["live_tuning"]["provider_available"] is True

        state = _mcp_call(handler, "get_dashboard_state", {})
        assert state["rom"]["match_kind"] == "patched"
        assert len(state["rom"]["detected_features"]) == 2

        tables_res = _mcp_call(handler, "list_rom_tables", {})
        by_id = {t["id"]: t for t in tables_res["tables"]}
        assert by_id["main_timing"]["name"] == "Map 1 - Main Timing"
        assert by_id["slot2_main_timing"]["feature_id"] == "map_switching"
        assert by_id["slot2_main_timing"]["compare_base_table_id"] == "main_timing"
        assert by_id["launch_rpm"]["feature_id"] == "launch_control"
        assert by_id["launch_rpm"]["compare_base_table_id"] is None

        # read_rom_table on fallback table reports via_base_fallback and delta vs stock base.
        slot2_delta = _mcp_call(
            handler,
            "read_rom_table",
            {"table_id": "slot2_main_timing", "mode": "delta_compare"},
        )
        assert slot2_delta["via_base_fallback"] is True
        assert slot2_delta["compare_status"]["via_base_fallback"] is True
        assert slot2_delta["values"][0][0] == pytest.approx(4.0)

        # read_rom_table on unavailable patch-only table returns clean validation error in compare.
        err_resp = handler.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "read_rom_table",
                    "arguments": {"table_id": "launch_enable", "mode": "delta_compare"},
                },
            }
        )
        assert isinstance(err_resp, dict)
        assert err_resp["result"]["isError"] is True
        assert "Launch Control" in err_resp["result"]["content"][0]["text"]

        # get_rom_diff surfaces compare_features, via_base_fallback, and unavailable_tables.
        diff_res = _mcp_call(handler, "get_rom_diff", {"against": "compare"})
        assert diff_res["match_kind"] == "patched"
        assert diff_res["compare_match_kind"] == "known_stock"
        assert diff_res["compare_features"]["differs"] is True
        assert diff_res["compare_features"]["fallback_tables_count"] == 2
        assert diff_res["unavailable_table_count"] == 2
        assert {u["table_id"] for u in diff_res["unavailable_tables"]} == {
            "launch_rpm",
            "launch_enable",
        }
        diff_rows = {row["table_id"]: row for row in diff_res["tables"]}
        assert diff_rows["main_timing"]["via_base_fallback"] is False
        assert diff_rows["slot2_main_timing"]["via_base_fallback"] is True
        assert diff_rows["slot2_rev_limit"]["via_base_fallback"] is True

        diff_summary_only = _mcp_call(
            handler, "get_rom_diff", {"against": "compare", "summary_only": True}
        )
        assert diff_summary_only["unavailable_table_count"] == 2
        assert "unavailable_tables" not in diff_summary_only

        # Raw byte diff: same base ROM (cross_rom=False) but distinct code_layout_id
        # (code_layout_a vs code_layout_stock) keeps address_space_aligned=False.
        cur_sess = bridge.rom_session()
        assert cur_sess is not None
        bdiff = compute_rom_byte_diff(
            cur_sess, options=ByteDiffOptions(against="compare", unmapped_only=False)
        )
        assert bdiff.cross_rom is False
        assert bdiff.address_space_aligned is False
        mapped_tids = {tid for run in bdiff.runs for tid in run.table_ids}
        assert "slot2_main_timing" in mapped_tids
        assert "launch_rpm" in mapped_tids
    finally:
        bridge.close()


def test_materialize_rom_overlay_validates_duplicate_and_unknown_refs(tmp_path: Path) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    base_def: RomDefinition = pack.roms[0]
    bad_overlay = RomDefinitionOverlay(
        added_tables=(
            OverlayTableSpec(
                id="main_timing",
                definition={
                    "type": "1D",
                    "name": "Dup",
                    "address": 0x80,
                    "storage_type": "uint8",
                },
            ),
        )
    )
    with pytest.raises(ValueError, match="collides with existing table id"):
        materialize_rom_overlay(
            base_def,
            RomImageResolution(match_kind="patched", overlay=bad_overlay),
        )


def test_overlay_table_spec_frozen_containers_materialize_scalings_live_tuning_and_switch(
    tmp_path: Path,
) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    base_def: RomDefinition = pack.roms[0]
    rich_spec = OverlayTableSpec.from_dict(
        {
            "id": "rich_2d",
            "type": "2D",
            "name": "Rich Overlay Table",
            "category": "Fuel",
            "address": 0x00A0,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 3,
            "size_y": 1,
            "scaling": {
                "name": "deg",
                "units": "deg",
                "expression": "x",
                "to_raw": "x",
                "format": "0",
            },
            "scalings": [
                {
                    "name": "deg",
                    "units": "deg",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                },
                {
                    "name": "half_deg",
                    "units": "0.5deg",
                    "expression": "x*0.5",
                    "to_raw": "x*2",
                    "format": "0.0",
                },
            ],
            "live_tuning": {"live_tunable": True, "mode": "ram_pool", "capability": "ram2d"},
            "x_axis": {
                "kind": "rom",
                "name": "RPM",
                "address": 0x0058,
                "storage_type": "uint16",
                "endian": "big",
                "length": 3,
                "scaling": {
                    "name": "rpm",
                    "units": "RPM",
                    "expression": "x",
                    "to_raw": "x",
                    "format": "0",
                },
                "scalings": [
                    {
                        "name": "rpm",
                        "units": "RPM",
                        "expression": "x",
                        "to_raw": "x",
                        "format": "0",
                    },
                    {
                        "name": "krpm",
                        "units": "kRPM",
                        "expression": "x/1000",
                        "to_raw": "x*1000",
                        "format": "0.0",
                    },
                ],
                "live_tuning": {
                    "live_tunable": True,
                    "mode": "ram_pool",
                    "axis_mono": "strict_asc",
                },
            },
        },
        feature_id="rich_feat",
    )
    multi_sw_spec = OverlayTableSpec.from_dict(
        {
            "id": "multi_sw",
            "type": "Switch",
            "name": "Multi Switch",
            "category": "Switches",
            "storage_type": "uint8",
            "states": [
                {
                    "name": "Off",
                    "segments": [
                        {"address": 0x00B0, "data_hex": "00"},
                        {"address": 0x00B4, "data_hex": "01"},
                    ],
                },
                {
                    "name": "On",
                    "segments": [
                        {"address": 0x00B0, "data_hex": "FF"},
                        {"address": 0x00B4, "data_hex": "FE"},
                    ],
                },
            ],
        },
        feature_id="rich_feat",
    )
    overlay = RomDefinitionOverlay(
        detected_features=(RomFeatureInfo(id="rich_feat", label="Rich", source="test"),),
        added_tables=(rich_spec, multi_sw_spec),
        live_tuning=RomLiveTuningMeta(protocol="synth-ram"),
    )
    mat = materialize_rom_overlay(
        base_def,
        RomImageResolution(match_kind="patched", overlay=overlay),
    )
    rich_tbl = mat.table_by_id("rich_2d")
    assert rich_tbl is not None
    assert len(rich_tbl.scalings) == 2
    assert rich_tbl.live_tuning is not None and rich_tbl.live_tuning.is_live_tunable
    assert rich_tbl.x_axis is not None
    assert len(rich_tbl.x_axis.scalings) == 2
    assert rich_tbl.x_axis.live_tuning is not None and rich_tbl.x_axis.live_tuning.is_live_tunable

    sw_tbl = mat.table_by_id("multi_sw")
    assert sw_tbl is not None and sw_tbl.is_multi_segment_switch
    assert sw_tbl.states is not None and len(sw_tbl.states) == 2


def test_resolve_rom_image_merge_invariants_error_isolation_and_fallback_warnings(
    tmp_path: Path,
) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    base_a: RomDefinition = pack.roms[0]
    from dataclasses import replace as dc_replace

    base_b = dc_replace(
        base_a,
        rom_id=dc_replace(base_a.rom_id, xmlid="SYNTH_STOCK_B", internal_id_string="SYNT02"),
    )
    pack_ab = RomDefinitionPack(
        schema_version=1, source_path=pack.source_path, roms=(base_a, base_b)
    )
    img = bytes(_make_base_image())

    # 1. Overlay-only merge upgrades known_stock -> patched when overlay is non-empty.
    class _StockRes:
        resolver_id = "r.stock"
        display_name = "Stock Res"
        priority = 10

        def resolve_image(self, image: bytes, /, *, base_definition: Any = None, pack: Any = None):
            del image, pack
            return RomImageResolution(
                match_kind="known_stock",
                code_layout_id="code_1",
                base_definition=base_definition,
            )

    class _OvOnly:
        provider_id = "p.ov"
        display_name = "Ov"
        priority = 10

        def resolve_overlay(self, image: bytes, base_definition: Any, /):
            del image, base_definition
            return RomDefinitionOverlay(
                detected_features=(RomFeatureInfo(id="f1", label="F1", source="p.ov"),)
            )

    _, res1 = resolve_rom_image(
        img,
        pack_ab,
        resolver_registry=RomImageResolverRegistry([_StockRes()]),
        overlay_registry=RomDefinitionOverlayRegistry([_OvOnly()]),
    )
    assert res1 is not None
    assert res1.match_kind == "patched"
    assert res1.base_definition is base_a and res1.base_xmlid == "SYNTH_STOCK_A"

    # 2. Merging resolver(base_xmlid=A) + overlay(base_definition=B) syncs base_definition/xmlid.
    class _XmlIdRes:
        resolver_id = "r.xmlid"
        display_name = "XmlId"
        priority = 10

        def resolve_image(self, image: bytes, /, *, base_definition: Any = None, pack: Any = None):
            del image, base_definition, pack
            return RomImageResolution(match_kind="known_stock", base_xmlid="SYNTH_STOCK_A")

    class _OvSwitchBase:
        provider_id = "p.switch"
        display_name = "Switch"
        priority = 10

        def resolve_overlay(self, image: bytes, base_definition: Any, /):
            del image, base_definition
            return RomImageResolution(
                match_kind="patched",
                base_definition=base_b,
                overlay=RomDefinitionOverlay(
                    detected_features=(RomFeatureInfo(id="f2", label="F2", source="p.switch"),)
                ),
            )

    next_base, res2 = resolve_rom_image(
        img,
        pack_ab,
        resolver_registry=RomImageResolverRegistry([_XmlIdRes()]),
        overlay_registry=RomDefinitionOverlayRegistry([_OvSwitchBase()]),
    )
    assert next_base is base_b
    assert res2 is not None
    assert res2.match_kind == "patched"
    assert res2.base_definition is base_b and res2.base_xmlid == "SYNTH_STOCK_B"

    # 3. Unknown base_xmlid in first resolver is isolated into warnings; second resolver succeeds.
    class _BadXmlIdRes:
        resolver_id = "r.bad"
        display_name = "Bad"
        priority = 1

        def resolve_image(self, image: bytes, /, *, base_definition: Any = None, pack: Any = None):
            del image, base_definition, pack
            return RomImageResolution(match_kind="patched", base_xmlid="MISSING_ROM")

    class _GoodRes:
        resolver_id = "r.good"
        display_name = "Good"
        priority = 20

        def resolve_image(self, image: bytes, /, *, base_definition: Any = None, pack: Any = None):
            del image, base_definition, pack
            return RomImageResolution(match_kind="known_stock", base_definition=base_b)

    w_bad: list[str] = []
    # Image with mismatched size triggers fallback warning on base_a, but _GoodRes replaces base_a
    # with base_b so fallback size warning for base_a must NOT leak into w_bad.
    wrong_size_img = bytes(_make_base_image())[:128]
    chosen, res3 = resolve_rom_image(
        wrong_size_img,
        pack_ab,
        resolver_registry=RomImageResolverRegistry([_BadXmlIdRes(), _GoodRes()]),
        warnings=w_bad,
    )
    assert chosen is base_b
    assert res3 is not None
    assert any("MISSING_ROM" in w for w in w_bad)
    assert not any("Image size 128 bytes differs" in w for w in w_bad)


def test_load_compare_without_pack_blocks_silent_raw_fallback_and_calls_resolver(
    tmp_path: Path,
) -> None:
    pack = load_definition_pack(_write_stock_pack(tmp_path))
    res_reg = RomImageResolverRegistry([_SynthResolver()])
    ov_reg = RomDefinitionOverlayRegistry([_SynthOverlayProvider()])
    stock_path = tmp_path / "stock.bin"
    patched_path = tmp_path / "patched.bin"
    stock_path.write_bytes(bytes(_make_base_image()))
    patched_path.write_bytes(
        _make_patched_image(
            magic=_MAGIC_PATCH_A,
            slot2_timing=(14, 12, 14, 16),
            slot2_rev=7400,
            launch_rpm=4400,
        )
    )
    psess = RomSession.open_image(
        patched_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    # Strip hooks to simulate manual/hookless session with active overlay calling load_compare
    # with pack=None against stock ROM: must NOT read 0xFF (255.0) from raw compare_bytes.
    psess._resolver_registry = None
    psess._overlay_registry = None
    notes = psess.load_compare(stock_path, pack=None)
    assert psess.compare_session is not None
    assert psess.compare_bytes is None
    assert notes and any("stock base definition" in n.lower() for n in notes)
    assert compare_table_status(psess, "slot2_main_timing").via_base_fallback is True
    assert compute_view_matrix(psess, "slot2_main_timing", "compare")[0][0] == pytest.approx(10.0)
    assert not compare_table_status(psess, "launch_rpm").available

    # When pack=None and resolver_registry is present, resolver runs even if compare ID differs.
    from dataclasses import replace as dc_replace

    base_b = dc_replace(
        pack.roms[0],
        rom_id=dc_replace(pack.roms[0].rom_id, xmlid="SYNTH_STOCK_B", internal_id_string="SYNT02"),
    )
    other_buf = _make_base_image(internal_id=b"SYNT02", rev_limit=7300)
    other_path = tmp_path / "other.bin"
    other_path.write_bytes(bytes(other_buf))
    called: list[int] = []

    class _TrackRes:
        resolver_id = "track.res"
        display_name = "Track"
        priority = 1

        def resolve_image(self, image: bytes, /, *, base_definition: Any = None, pack: Any = None):
            del base_definition, pack
            called.append(len(image))
            if image[0:6] == b"SYNT02":
                return RomImageResolution(match_kind="known_stock", base_definition=base_b)
            return None

    stock_sess = RomSession.open_image(stock_path, pack)
    stock_sess.load_compare(
        other_path, pack=None, resolver_registry=RomImageResolverRegistry([_TrackRes()])
    )
    assert called == [_ROM_SIZE]
    assert stock_sess.compare_session is not None
    assert stock_sess.compare_session.definition.rom_id.xmlid == "SYNTH_STOCK_B"

    # Resolver warning must not suppress size-mismatch diagnostic in load_compare.
    class _WarnRes:
        resolver_id = "warn.res"
        display_name = "Warn"
        priority = 1

        def resolve_image(self, image: bytes, /, *, base_definition: Any = None, pack: Any = None):
            del image, pack
            return RomImageResolution(
                match_kind="known_stock",
                base_definition=base_definition,
                warnings=("custom resolver note",),
            )

    short_buf = _make_base_image()[:256]
    short_path = tmp_path / "short.bin"
    short_path.write_bytes(bytes(short_buf))
    warn_notes = stock_sess.load_compare(
        short_path,
        pack=None,
        resolver_registry=RomImageResolverRegistry([_WarnRes()]),
    )
    assert any("custom resolver note" in n for n in warn_notes)
    assert any("size" in n.lower() for n in warn_notes)


def test_cross_rom_renamed_base_table_matching_with_shifted_ids_and_mcp_meta(
    tmp_path: Path,
) -> None:
    from dataclasses import replace as dc_replace

    pack = load_definition_pack(_write_stock_pack(tmp_path))
    base_a: RomDefinition = pack.roms[0]
    # ROM B has shifted table IDs (as in address-keyed RomRaider XML definitions).
    shifted_tables = tuple(dc_replace(t, id=f"0x1000:{t.name}") for t in base_a.tables)
    base_b = dc_replace(
        base_a,
        rom_id=dc_replace(base_a.rom_id, xmlid="SYNTH_STOCK_B", internal_id_string="SYNT02"),
        tables=shifted_tables,
    )
    ov_a = RomDefinitionOverlay(
        detected_features=(RomFeatureInfo(id="map_switching", label="Map Switching", source="t"),),
        table_renames={"main_timing": "Map 1 - Main Timing"},
        added_tables=(
            OverlayTableSpec(
                id="slot2_timing",
                feature_id="map_switching",
                compare_base_table_id="main_timing",
                definition={
                    "type": "3D",
                    "name": "Map 2 - Main Timing",
                    "category": "Ignition",
                    "address": 0x0090,
                    "storage_type": "uint8",
                    "endian": "big",
                    "size_x": 2,
                    "size_y": 2,
                    "scaling": {
                        "name": "deg",
                        "units": "deg",
                        "expression": "x",
                        "to_raw": "x",
                        "format": "0",
                    },
                },
            ),
        ),
    )
    patched_a = materialize_rom_overlay(
        base_a, RomImageResolution(match_kind="patched", overlay=ov_a)
    )
    renamed_tbl = patched_a.table_by_id("main_timing")
    slot2_tbl = patched_a.table_by_id("slot2_timing")
    assert renamed_tbl is not None and slot2_tbl is not None

    # Direct cross-ROM match uses unrenamed base_a name to pair with base_b's shifted ID.
    matched = match_table_in_definition(
        renamed_tbl, base_b, source_base_def=base_a, target_base_def=base_b
    )
    assert matched is not None and matched.id == "0x1000:Main Timing"

    # Fallback match pairs slot2_timing -> base_a.main_timing -> base_b's shifted ID.
    fb_match = match_table_with_fallback(
        slot2_tbl, base_b, source_base_def=base_a, target_base_def=base_b
    )
    assert fb_match is not None and fb_match[1] is True and fb_match[0].id == "0x1000:Main Timing"

    # Reverse direction (Stock B -> Patched A) uses target_base_def to pair back.
    b_tbl = base_b.table_by_id("0x1000:Main Timing")
    assert b_tbl is not None
    rev_match = match_table_in_definition(
        b_tbl, patched_a, source_base_def=base_b, target_base_def=base_a
    )
    assert rev_match is not None and rev_match.id == "main_timing"

    # Empty overlay still strips stray table/axis live_tuning when base_definition.live_tuning=None.
    stray_tbl = dc_replace(
        base_a.tables[0],
        live_tuning=LiveTuningTableMeta(live_tunable=True, mode="ram_pool"),
        x_axis=dc_replace(
            base_a.tables[0].x_axis,
            live_tuning=LiveTuningTableMeta(live_tunable=True, mode="ram_pool"),
        )
        if base_a.tables[0].x_axis is not None
        else None,
    )
    stray_base = dc_replace(base_a, tables=(stray_tbl, *base_a.tables[1:]), live_tuning=None)
    cleaned = materialize_rom_overlay(
        stray_base, RomImageResolution(match_kind="known_stock", overlay=RomDefinitionOverlay())
    )
    assert cleaned.tables[0].live_tuning is None
    assert cleaned.tables[0].x_axis is not None and cleaned.tables[0].x_axis.live_tuning is None

    # MCP read_rom_table(mode="compare") on via_base_fallback reports meta_tbl's feature metadata,
    # and serialize_axis_live_tuning gates axes on session.definition.live_tuning.
    from nulz.mcp.tools_read_rom_live import (
        serialize_axis_live_tuning,
        serialize_runtime_live_tuning,
    )

    stray_sess = RomSession(stray_base, bytes(_make_base_image()))
    ctrl = DashboardController(settings_path=tmp_path / "settings_cmp.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    try:
        ax_doc = serialize_axis_live_tuning(stray_tbl.x_axis, session=stray_sess)
        assert ax_doc is not None and ax_doc["live_tunable"] is False
        rt_doc = serialize_runtime_live_tuning(bridge, stray_sess, include_rom_meta=True)
        assert rt_doc["live_tunable_tables"] == 0

        ps = RomSession(
            patched_a, _make_patched_image(magic=_MAGIC_PATCH_A), base_definition=base_a
        )
        bs = RomSession(base_b, bytes(_make_base_image()), base_definition=base_b)
        ps.set_compare_session(bs, label="SYNTH_STOCK_B")
        bridge._rom_session = ps
        server = DashboardMcpServer(bridge)
        handler = McpProtocolHandler(server.registry)
        cmp_doc = _mcp_call(
            handler, "read_rom_table", {"table_id": "slot2_timing", "mode": "compare"}
        )
        assert cmp_doc["via_base_fallback"] is True
        assert cmp_doc["table"]["id"] == "0x1000:Main Timing"
        assert cmp_doc["table"]["feature_id"] is None
        assert cmp_doc["table"]["compare_base_table_id"] is None
    finally:
        bridge.close()
