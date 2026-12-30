"""Tests for byte_diff address-space alignment and bidirectional overlay coverage."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk import (
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomFeatureInfo,
    RomImageResolution,
    RomImageResolverRegistry,
)
from nulz_studio_sdk.rom_overlays import RomDefinitionOverlayRegistry

from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.server import DashboardMcpServer
from nulz.rom.byte_diff import ByteDiffOptions, compute_rom_byte_diff
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession

if TYPE_CHECKING:
    from pathlib import Path

_ROM_SIZE = 512
_MAGIC_ADDR = 0x1E0
_MAGIC_PATCH = b"ALN1"
_MAGIC_RELOC = b"ALN2"


def _mcp_call(handler: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = handler.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert isinstance(resp, dict)
    assert resp["result"].get("isError", False) is False, resp
    return json.loads(resp["result"]["content"][0]["text"])


def _write_pack(tmp_path: Path) -> Path:
    pack_doc = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "ALIGN_ROM_A",
                    "internal_id_address": 0,
                    "internal_id_string": "ALNROM",
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_timing",
                        "type": "3D",
                        "name": "Main Timing",
                        "category": "Ignition",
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
                    },
                    {
                        "id": "rev_limit",
                        "type": "1D",
                        "name": "Rev Limit",
                        "category": "Limiters",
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
                ],
            },
            {
                "rom_id": {
                    "xmlid": "ALIGN_ROM_B",
                    "internal_id_address": 0,
                    "internal_id_string": "OTHROM",
                    "file_size": _ROM_SIZE,
                    "endian": "big",
                },
                "tables": [
                    {
                        "id": "main_timing",
                        "type": "3D",
                        "name": "Main Timing",
                        "category": "Ignition",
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
                    },
                ],
            },
        ],
    }
    path = tmp_path / "align.romdef.json"
    path.write_text(json.dumps(pack_doc, indent=2), encoding="utf-8")
    return path


def _make_base_image(
    ident: bytes = b"ALNROM", timing: tuple[int, ...] = (10, 12, 14, 16)
) -> bytearray:
    buf = bytearray(b"\xff" * _ROM_SIZE)
    buf[0 : len(ident)] = ident
    buf[0x20:0x24] = bytes(timing)
    struct.pack_into(">H", buf, 0x40, 7000)
    return buf


def _make_patched_image(magic: bytes = _MAGIC_PATCH) -> bytes:
    buf = _make_base_image(timing=(12, 12, 14, 16))
    buf[_MAGIC_ADDR : _MAGIC_ADDR + 4] = magic
    reloc = magic == _MAGIC_RELOC
    s2_addr = 0x100 if reloc else 0x090
    l_addr = 0x110 if reloc else 0x0A0
    buf[s2_addr : s2_addr + 4] = bytes((14, 15, 16, 17))
    struct.pack_into(">H", buf, l_addr, 4500)
    return bytes(buf)


class _SharedLayoutResolver:
    resolver_id = "test.shared_layout"
    display_name = "Shared Layout Resolver"
    priority = 50

    def __init__(self, *, layout_id: str = "layout_shared") -> None:
        self._layout_id = layout_id

    def resolve_image(
        self, image_bytes: bytes, *, base_definition: Any = None, pack: Any = None
    ) -> RomImageResolution | None:
        del pack
        if base_definition is None or base_definition.rom_id.xmlid != "ALIGN_ROM_A":
            return None
        tag = image_bytes[_MAGIC_ADDR : _MAGIC_ADDR + 4]
        if tag == _MAGIC_RELOC:
            return RomImageResolution(
                match_kind="patched",
                code_layout_id="layout_relocated",
                base_definition=base_definition,
                base_xmlid="ALIGN_ROM_A",
            )
        if tag == _MAGIC_PATCH:
            return RomImageResolution(
                match_kind="patched",
                code_layout_id=self._layout_id,
                base_definition=base_definition,
                base_xmlid="ALIGN_ROM_A",
            )
        return RomImageResolution(
            match_kind="known_stock",
            code_layout_id=self._layout_id,
            base_definition=base_definition,
        )


class _SharedOverlayProvider:
    provider_id = "test.shared_overlay"
    display_name = "Shared Overlay Provider"
    priority = 50

    def resolve_overlay(
        self, image_bytes: bytes, base_definition: Any
    ) -> RomDefinitionOverlay | None:
        del base_definition
        tag = image_bytes[_MAGIC_ADDR : _MAGIC_ADDR + 4]
        if tag not in (_MAGIC_PATCH, _MAGIC_RELOC):
            return None
        reloc = tag == _MAGIC_RELOC
        s2_addr = 0x100 if reloc else 0x090
        l_addr = 0x110 if reloc else 0x0A0
        return RomDefinitionOverlay(
            detected_features=(
                RomFeatureInfo(id="map_switching", label="Map Switching", source="test.overlay"),
                RomFeatureInfo(id="launch_control", label="Launch Control", source="test.overlay"),
            ),
            table_renames={"main_timing": "Map 1 - Main Timing"},
            added_tables=(
                OverlayTableSpec(
                    id="slot2_main_timing",
                    feature_id="map_switching",
                    compare_base_table_id="main_timing",
                    definition={
                        "type": "3D",
                        "name": "Map 2 - Main Timing",
                        "category": "Ignition",
                        "address": s2_addr,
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
                OverlayTableSpec(
                    id="launch_rpm",
                    feature_id="launch_control",
                    definition={
                        "type": "1D",
                        "name": "Launch Control RPM",
                        "category": "Limiters",
                        "address": l_addr,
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
            ),
        )


def test_byte_diff_same_rom_stock_patched_aligned_both_directions_via_mcp(tmp_path: Path) -> None:
    pack_path = _write_pack(tmp_path)
    stock_path = tmp_path / "stock.bin"
    patched_path = tmp_path / "patched.bin"
    stock_path.write_bytes(bytes(_make_base_image()))
    patched_path.write_bytes(_make_patched_image(_MAGIC_PATCH))

    ctrl = DashboardController(settings_path=None)
    ctrl.plugin_host.rom_image_resolvers.register(_SharedLayoutResolver(layout_id="layout_shared"))
    ctrl.plugin_host.rom_overlay_providers.register(_SharedOverlayProvider())
    bridge = HeadlessWorkbenchBridge(ctrl)
    mcp_server = DashboardMcpServer(bridge, write_runtime_file=False)
    handler = mcp_server.protocol

    try:
        # 1. Forward direction: Patched primary vs Stock compare.
        _mcp_call(
            handler,
            "open_rom_session",
            {"action": "open", "path": str(patched_path), "defs_path": str(pack_path)},
        )
        _mcp_call(handler, "open_rom_session", {"action": "load_compare", "path": str(stock_path)})

        fwd_unmapped = _mcp_call(
            handler, "diff_rom_bytes", {"against": "compare", "unmapped_only": True}
        )
        assert fwd_unmapped["cross_rom"] is False
        assert fwd_unmapped["address_space_aligned"] is True
        # Only the 4-byte magic signature at 0x1E0..0x1E4 is unmapped;
        # main_timing (1B) + slot2_main_timing (4B) + launch_rpm (2B) = 7 mapped bytes.
        assert fwd_unmapped["unmapped_changed_bytes"] == 4
        assert fwd_unmapped["mapped_changed_bytes"] == 7
        assert [(r["start"], r["end"]) for r in fwd_unmapped["runs"]] == [("0x1E0", "0x1E4")]

        fwd_all = _mcp_call(
            handler, "diff_rom_bytes", {"against": "compare", "unmapped_only": False}
        )
        fwd_tids = {tid for run in fwd_all["runs"] for tid in run.get("table_ids", ())}
        assert {"main_timing", "slot2_main_timing", "launch_rpm"} <= fwd_tids

        fwd_diff = _mcp_call(
            handler,
            "get_rom_diff",
            {"against": "compare", "include_unmapped": True},
        )
        assert fwd_diff["unmapped_bytes"]["cross_rom"] is False
        assert fwd_diff["unmapped_bytes"]["address_space_aligned"] is True
        assert fwd_diff["unmapped_bytes"]["unmapped_changed_bytes"] == 4

        # 2. Reverse direction: Stock primary vs Patched compare.
        _mcp_call(
            handler,
            "open_rom_session",
            {"action": "open", "path": str(stock_path), "defs_path": str(pack_path)},
        )
        _mcp_call(
            handler, "open_rom_session", {"action": "load_compare", "path": str(patched_path)}
        )

        rev_unmapped = _mcp_call(
            handler, "diff_rom_bytes", {"against": "compare", "unmapped_only": True}
        )
        assert rev_unmapped["cross_rom"] is False
        assert rev_unmapped["address_space_aligned"] is True
        # Known patch tables from compare_session.definition are attributed, NOT unmapped!
        assert rev_unmapped["unmapped_changed_bytes"] == 4
        assert rev_unmapped["mapped_changed_bytes"] == 7
        assert [(r["start"], r["end"]) for r in rev_unmapped["runs"]] == [("0x1E0", "0x1E4")]

        rev_all = _mcp_call(
            handler, "diff_rom_bytes", {"against": "compare", "unmapped_only": False}
        )
        rev_tids = {tid for run in rev_all["runs"] for tid in run.get("table_ids", ())}
        assert {"main_timing", "slot2_main_timing", "launch_rpm"} <= rev_tids

        rev_diff = _mcp_call(
            handler,
            "get_rom_diff",
            {"against": "compare", "include_unmapped": True},
        )
        assert rev_diff["unmapped_bytes"]["cross_rom"] is False
        assert rev_diff["unmapped_bytes"]["address_space_aligned"] is True
        assert rev_diff["unmapped_bytes"]["unmapped_changed_bytes"] == 4
    finally:
        bridge.close()


def test_byte_diff_alignment_edges_code_layout_size_and_cross_rom(tmp_path: Path) -> None:
    pack = load_definition_pack(_write_pack(tmp_path))
    stock_path = tmp_path / "stock.bin"
    patched_path = tmp_path / "patched.bin"
    reloc_path = tmp_path / "reloc.bin"
    other_path = tmp_path / "other.bin"
    short_path = tmp_path / "short.bin"
    same_raw_path = tmp_path / "same_raw.bin"

    stock_bytes = bytes(_make_base_image())
    stock_path.write_bytes(stock_bytes)
    patched_path.write_bytes(_make_patched_image(_MAGIC_PATCH))
    reloc_path.write_bytes(_make_patched_image(_MAGIC_RELOC))
    other_path.write_bytes(bytes(_make_base_image(ident=b"OTHROM")))
    short_path.write_bytes(stock_bytes[:384])
    same_raw_path.write_bytes(stock_bytes)

    res_reg = RomImageResolverRegistry()
    res_reg.register(_SharedLayoutResolver(layout_id="layout_shared"))
    ov_reg = RomDefinitionOverlayRegistry()
    ov_reg.register(_SharedOverlayProvider())

    # 1. Empty code_layout_id on both sides (overlay-only provider without resolver) is aligned.
    ov_only_stock = RomSession.open_image(stock_path, pack, overlay_registry=ov_reg)
    ov_only_stock.load_compare(patched_path, pack=pack, overlay_registry=ov_reg)
    ov_res = compute_rom_byte_diff(
        ov_only_stock, options=ByteDiffOptions(against="compare", unmapped_only=False)
    )
    assert ov_res.cross_rom is False
    assert ov_res.address_space_aligned is True
    assert ov_res.unmapped_changed_bytes == 4
    assert "slot2_main_timing" in {tid for r in ov_res.runs for tid in r.table_ids}

    # 2. Same base ROM with different code_layout_id -> cross_rom=False, aligned=False,
    # and relocated compare tables are NOT merged into primary coverage.
    stock_sess = RomSession.open_image(
        stock_path, pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    stock_sess.load_compare(
        reloc_path, pack=pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    reloc_res = compute_rom_byte_diff(
        stock_sess, options=ByteDiffOptions(against="compare", unmapped_only=False)
    )
    assert reloc_res.cross_rom is False
    assert reloc_res.address_space_aligned is False
    reloc_tids = {tid for r in reloc_res.runs for tid in r.table_ids}
    assert "slot2_main_timing" not in reloc_tids
    assert "launch_rpm" not in reloc_tids
    assert reloc_res.unmapped_changed_bytes == 10  # 4 magic + 4 reloc slot2 + 2 reloc launch

    # 3. Different base ROM xmlid -> cross_rom=True, aligned=False.
    stock_sess.load_compare(
        other_path, pack=pack, resolver_registry=res_reg, overlay_registry=ov_reg
    )
    other_res = compute_rom_byte_diff(stock_sess, options=ByteDiffOptions(against="compare"))
    assert other_res.cross_rom is True
    assert other_res.address_space_aligned is False

    # 4. Raw compare_bytes branch: same size -> aligned=True; different size -> aligned=False.
    plain_stock = RomSession.open_image(stock_path, pack)
    plain_stock.load_compare(same_raw_path)
    assert plain_stock.compare_session is None
    raw_same = compute_rom_byte_diff(plain_stock, options=ByteDiffOptions(against="compare"))
    assert raw_same.cross_rom is False
    assert raw_same.address_space_aligned is True

    plain_stock.load_compare(short_path)
    assert plain_stock.compare_session is None
    raw_short = compute_rom_byte_diff(plain_stock, options=ByteDiffOptions(against="compare"))
    assert raw_short.cross_rom is False
    assert raw_short.size_mismatch is True
    assert raw_short.address_space_aligned is False
