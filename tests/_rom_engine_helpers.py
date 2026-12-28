"""Shared synthetic ROM fixtures and checksum helpers for ROM engine tests."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

from nulz.rom import (
    RomDefinition,
    RomDefinitionPack,
    load_definition_pack,
)
from nulz.rom.checksums import (
    ChecksumRegistry,
    ChecksumReport,
    Subaru16BitChecksumProvider,
    Subaru32BitDensoChecksumProvider,
    recalculate_checksums,
    verify_checksums,
)

ROOT = Path(__file__).resolve().parents[1]


class _LayoutChecksumProvider:
    """Generic ChecksumProvider backed by RomDefinition.checksum_layout (sum16 + runtime32)."""

    provider_id = "test-layout-checksums"
    display_name = "Test Layout Checksums"
    aliases: tuple[str, ...] = ()

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(self, image: bytes | bytearray, definition: RomDefinition) -> ChecksumReport:
        assert definition.checksum_layout is not None
        return verify_checksums(image, definition.checksum_layout)

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return recalculate_checksums(image, definition.checksum_layout)


def _subaru_checksum_registry() -> ChecksumRegistry:
    return ChecksumRegistry((Subaru32BitDensoChecksumProvider(), Subaru16BitChecksumProvider()))


def _synthetic_json_pack_dict() -> dict[str, Any]:
    """Return a self-contained nulz-json definition pack with tables, mirrors, and checksums."""
    return {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "SYNTH01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYNTH01",
                    "ecu_id": "SYNTH01",
                    "make": "Generic",
                    "model": "Bench",
                    "file_size": 0x400,
                },
                "checksum_layout": {
                    "key": "synth_dual_domain",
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
                "tables": [
                    {
                        "id": "0x0100:Main Timing Target",
                        "type": "3D",
                        "name": "Main Timing Target",
                        "category": "Ignition",
                        "description": "Primary 8x8 ignition target map.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 8,
                        "size_y": 8,
                        "userlevel": 1,
                        "scaling": {
                            "units": "deg",
                            "expression": "(x-128)*0.5",
                            "to_raw": "x*2+128",
                            "format": "0.0",
                            "fine_inc": 0.5,
                            "coarse_inc": 2.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0040,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 8,
                            "channel_key": "engine_load_pct",
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0.0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0050,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 8,
                            "channel_key": "engine_rpm",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x*50",
                                "to_raw": "x/50",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "0x0180:Masked Knock Map",
                        "type": "3D",
                        "name": "Masked Knock Map",
                        "category": "Ignition",
                        "description": "3D table with 7-bit bit_mask preserving high bit.",
                        "address": 0x0180,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "bit_mask": 0x7F,
                        "scaling": {
                            "units": "deg",
                            "expression": "x",
                            "to_raw": "x",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "static",
                            "name": "Load",
                            "length": 4,
                            "static_values": [20.0, 40.0, 60.0, 80.0],
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        "y_axis": {
                            "kind": "static",
                            "name": "RPM",
                            "length": 4,
                            "static_values": [1000.0, 2000.0, 3000.0, 4000.0],
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "0x0200:Mirrored Torque Map",
                        "type": "3D",
                        "name": "Mirrored Torque Map",
                        "category": "Torque",
                        "description": "3D torque map with synchronized validation mirror.",
                        "address": 0x0200,
                        "mirrors": [0x0240],
                        "storage_type": "uint16",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "Nm",
                            "expression": "x*0.5",
                            "to_raw": "x*2",
                            "format": "0.0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Throttle",
                            "address": 0x0060,
                            "mirrors": [0x0070],
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "scaling": {
                                "units": "%",
                                "expression": "x*0.5",
                                "to_raw": "x*2",
                                "format": "0.0",
                            },
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0080,
                            "mirrors": [0x0090],
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "0x0280:Coolant Temp Comp",
                        "type": "2D",
                        "name": "Coolant Temp Comp",
                        "category": "Fuel",
                        "description": "2D enrichment curve.",
                        "address": 0x0280,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
                        "x_axis": {
                            "kind": "static",
                            "name": "Coolant",
                            "length": 4,
                            "static_values": [0.0, 40.0, 80.0, 100.0],
                            "scaling": {
                                "units": "degC",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "0x0290:Rev Limit",
                        "type": "1D",
                        "name": "Rev Limit",
                        "category": "Limiters",
                        "description": "Fuel-cut engine speed threshold.",
                        "address": 0x0290,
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
                    },
                    {
                        "id": "0x02A0:Feature Switch",
                        "type": "Switch",
                        "name": "Feature Switch",
                        "category": "Switches",
                        "description": "Multi-byte feature enable switch.",
                        "address": 0x02A0,
                        "storage_type": "bloblist",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 2,
                        "userlevel": 5,
                        "states": [
                            {"name": "Enabled (Stock)", "data_hex": "0001"},
                            {"name": "Disabled (Custom)", "data_hex": "FFFF"},
                        ],
                    },
                    {
                        "id": "0x02B0:Map Flags",
                        "type": "BitwiseSwitch",
                        "name": "Map Flags",
                        "category": "Switches",
                        "description": "Bitwise feature enable flags.",
                        "address": 0x02B0,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "userlevel": 5,
                        "bits": [
                            {"position": 0, "name": "Flag 0"},
                            {"position": 1, "name": "Flag 1"},
                            {"position": 2, "name": "Flag 2"},
                        ],
                    },
                ],
            },
            {
                "rom_id": {
                    "xmlid": "SYNTH02",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "SYNTH02",
                    "ecu_id": "SYNTH02",
                    "make": "Generic",
                    "model": "BenchB",
                    "file_size": 0x400,
                },
                "tables": [
                    {
                        "id": "0x0100:Main Timing Target",
                        "type": "3D",
                        "name": "Main Timing Target",
                        "category": "Ignition",
                        "description": "Alternate ROM variant.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 8,
                        "size_y": 8,
                        "scaling": {
                            "units": "deg",
                            "expression": "(x-128)*0.5",
                            "to_raw": "x*2+128",
                            "format": "0.0",
                        },
                    }
                ],
            },
        ],
    }


def _build_synthetic_fixture(
    tmp_dir: Path,
) -> tuple[Path, Path, RomDefinitionPack, ChecksumRegistry]:
    """Write synthetic rom-defs.json and matching SYNTH01.bin with valid checksums into tmp_dir."""
    pack_path = tmp_dir / "rom-defs.json"
    pack_path.write_text(json.dumps(_synthetic_json_pack_dict(), indent=2), encoding="utf-8")
    pack = load_definition_pack(pack_path)
    reg = ChecksumRegistry((_LayoutChecksumProvider(),))

    buf = bytearray(0x400)
    buf[0x0010:0x0017] = b"SYNTH01"
    buf[0x0040:0x0048] = bytes([10, 20, 30, 40, 50, 60, 70, 80])
    buf[0x0050:0x0058] = bytes([16, 24, 32, 48, 64, 80, 100, 120])
    for i, val in enumerate((20, 50, 100, 200)):
        struct.pack_into(">H", buf, 0x0060 + i * 2, val)
        struct.pack_into(">H", buf, 0x0070 + i * 2, val)
    for i, val in enumerate((1000, 2500, 4500, 6500)):
        struct.pack_into(">H", buf, 0x0080 + i * 2, val)
        struct.pack_into(">H", buf, 0x0090 + i * 2, val)
    for idx in range(64):
        buf[0x0100 + idx] = 148 + (idx % 16)
    for idx in range(16):
        buf[0x0180 + idx] = 0x80 | (10 + idx)
    for idx in range(16):
        struct.pack_into(">H", buf, 0x0200 + idx * 2, 100 + idx * 10)
        struct.pack_into(">H", buf, 0x0240 + idx * 2, 100 + idx * 10)
    buf[0x0280:0x0284] = bytes([120, 110, 100, 95])
    struct.pack_into(">H", buf, 0x0290, 7200)
    buf[0x02A0:0x02A2] = bytes.fromhex("0001")
    buf[0x02B0] = 0b0000_0101

    synth_def = pack.by_id("SYNTH01")
    assert synth_def is not None and synth_def.checksum_layout is not None
    final_bytes = recalculate_checksums(bytes(buf), synth_def.checksum_layout)
    rom_path = tmp_dir / "SYNTH01-stock.bin"
    rom_path.write_bytes(final_bytes)
    return pack_path, rom_path, pack, reg


_SUBARU_STYLE_MULTI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <scalingbase name="TempC" units="degC" expression="x-40" to_byte="x+40"
               format="0.0" fineincrement="1" coarseincrement="5"/>
  <scalingbase name="TempF" units="degF" expression="(x-40)*1.8+32" to_byte="(x-32)/1.8+40"
               format="0.0" fineincrement="1" coarseincrement="5"/>
  <scalingbase name="BoostFloat" units="bar" expression="x" to_byte="x" format="0.000"
               storagetype="float" endian="big" fineincrement="0.01" coarseincrement="0.05"/>

  <!-- Child declared BEFORE parent to verify order-independent multi-level inheritance -->
  <rom base="MIDBASE">
    <romid>
      <xmlid>SUBTEST01</xmlid>
      <internalidstring>SUBTEST01</internalidstring>
      <ecuid>1A2B3C4D5E</ecuid>
      <year>2008</year>
      <model>Impreza</model>
      <submodel>WRX STI</submodel>
    </romid>
    <checksum type="subarudbw" start="0x0" end="0x200"/>
    <table name="Target Boost" storageaddress="0x0040">
      <table type="X Axis" storageaddress="0x0020"/>
      <table type="Y Axis" storageaddress="0x0030"/>
    </table>
    <table name="Coolant Comp" storageaddress="0x0080">
      <table type="Y Axis" storageaddress="0x0070"/>
    </table>
    <table name="DTC P0420" storageaddress="0x00A0"/>
    <table name="Raw Flag Byte" storageaddress="0x00B0"/>
  </rom>

  <rom base="ROOTBASE">
    <romid>
      <xmlid>MIDBASE</xmlid>
      <internalidaddress>0008</internalidaddress>
      <filesize>512</filesize>
      <make>Subaru</make>
      <checksummodule>subarudbw</checksummodule>
    </romid>
    <table name="Target Boost" swapxy="true" flipx="true" flipy="true" userlevel="2">
      <scaling name="BoostFloat"/>
      <scaling units="PSI" expression="x*14.50377" to_byte="x/14.50377" format="0.00"/>
    </table>
  </rom>

  <rom>
    <romid>
      <xmlid>ROOTBASE</xmlid>
      <memmodel>SH7058</memmodel>
      <endian>big</endian>
    </romid>
    <table name="Target Boost" type="3D" category="Turbo//Boost" sizex="3" sizey="2">
      <description>3D float boost surface with swapxy/flipx/flipy.</description>
      <scaling name="BoostFloat"/>
      <table type="X Axis" name="Throttle" storagetype="float" sizex="3">
        <scaling units="%" expression="x" to_byte="x" format="0.0"/>
      </table>
      <table type="Y Axis" name="Engine Speed" storagetype="float" sizey="2">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
    <table name="Coolant Comp" type="2D" category="Fuel//Warmup" storagetype="uint8"
           sizey="4" flipy="true" userlevel="4">
      <scaling name="TempC"/>
      <scaling name="TempF"/>
      <table type="Y Axis" name="Coolant Temp" storagetype="uint8" sizey="4">
        <scaling name="TempC"/>
        <scaling name="TempF"/>
      </table>
    </table>
    <table name="DTC P0420" type="Switch" category="Diagnostics//DTC"
           storagetype="bloblist" userlevel="5">
      <state name="Enabled" data="01 02 03 04"/>
      <state name="Disabled" data="00 00 00 00"/>
    </table>
    <table name="Raw Flag Byte" type="1D" category="Diagnostics//Flags"
           storagetype="hex" userlevel="5">
      <scaling units="hex" expression="x" to_byte="x" format="hex"/>
    </table>
    <table name="Unimplemented Base Table" type="1D" category="Fuel" storagetype="uint8">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
</roms>
"""

_LITTLE_ENDIAN_FLOAT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>LETEST01</xmlid>
      <internalidaddress>0008</internalidaddress>
      <internalidstring>LETEST01</internalidstring>
      <filesize>512</filesize>
      <endian>little</endian>
    </romid>
    <table name="Little Endian Float Scalar" type="1D" category="Custom//Scalars"
           storageaddress="0x00C0" storagetype="float" endian="little" userlevel="3">
      <scaling units="Nm" expression="x*2" to_byte="x/2" format="0.00"/>
    </table>
  </rom>
</roms>
"""
