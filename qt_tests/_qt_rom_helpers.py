"""Shared synthetic ROM fixtures and helpers for offscreen ROM Qt tests."""

from __future__ import annotations

import json
import struct
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from nulz.rom import checksums as rom_checksums
from nulz.rom import defs as rom_defs

if TYPE_CHECKING:
    from pathlib import Path


class SyntheticLayoutChecksumProvider:
    """Generic ChecksumProvider backed by RomDefinition.checksum_layout for synthetic ROM tests."""

    provider_id: str = "sim.layout_checksum"
    display_name: str = "Synthetic Layout Checksum"
    aliases: tuple[str, ...] = ("sim_layout",)

    def can_handle(self, definition: rom_defs.RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(
        self, image: bytes | bytearray, definition: rom_defs.RomDefinition
    ) -> rom_checksums.ChecksumReport:
        assert definition.checksum_layout is not None
        return rom_checksums.verify_checksums(image, definition.checksum_layout)

    def recalculate(self, image: bytes | bytearray, definition: rom_defs.RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return rom_checksums.recalculate_checksums(image, definition.checksum_layout)


def ensure_qapp(argv: list[str] | None = None) -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(argv or ["pytest-qt-rom"])
    return app


def render_to_image(widget) -> QImage:
    widget.resize(max(420, widget.width()), max(300, widget.height()))
    img = QImage(widget.size(), QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


def create_synthetic_rom_and_pack(tmp_path: Path) -> tuple[Path, Path]:
    """Create a compact synthetic ROM binary and nulz-json definition pack in ``tmp_path``."""
    rom_size = 0x1000  # 4 KiB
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
                "checksum_layout": {
                    "key": "syn01_layout",
                    "rom_size": rom_size,
                    "recalculation_order": ["rt_main", "sum_low", "sum_high"],
                    "sum16": [
                        {
                            "key": "sum_low",
                            "field": 0x07FE,
                            "start": 0x0000,
                            "end": 0x0800,
                            "exclusions": [0x07FE],
                        },
                        {
                            "key": "sum_high",
                            "field": 0x0FFE,
                            "start": 0x0800,
                            "end": 0x1000,
                            "exclusions": [0x0FFE],
                        },
                    ],
                    "runtime32": [
                        {
                            "key": "rt_main",
                            "xor_field": 0x07F0,
                            "sum_field": 0x07F4,
                            "start": 0x0000,
                            "end": 0x07F0,
                            "exclusions": [],
                        },
                    ],
                },
                "tables": [
                    {
                        "id": "tbl-cam-3d",
                        "type": "3D",
                        "name": "Main Cam Target",
                        "category": "Valve Timing",
                        "description": "Primary camshaft phase target surface.",
                        "address": 0x0100,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x*0.5",
                            "to_raw": "x*2",
                            "format": "0.0",
                            "fine": 0.5,
                            "coarse": 2.0,
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_load_pct",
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
                            "address": 0x0090,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_rpm",
                            "description": "Engine speed breakpoints for main cam target.",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-ign-shared",
                        "type": "3D",
                        "name": "Main Ignition Surface",
                        "category": "Ignition",
                        "description": (
                            "Primary ignition timing advance table sharing load/RPM axes."
                        ),
                        "address": 0x0140,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "deg",
                            "expression": "x-20",
                            "to_raw": "x+20",
                            "format": "0.0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Engine Load",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_load_pct",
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
                            "address": 0x0090,
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "engine_rpm",
                            "scaling": {
                                "units": "RPM",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-torq-mir",
                        "type": "3D",
                        "name": "Requested Torque Conversion",
                        "category": "Torque",
                        "description": "Mirrored requested torque lookup table.",
                        "address": 0x0200,
                        "mirrors": [0x0240],
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 4,
                        "scaling": {
                            "units": "Nm",
                            "expression": "x*2",
                            "to_raw": "x/2",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Pedal Position",
                            "address": 0x00A0,
                            "mirrors": [0x00C0],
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
                            "name": "Throttle Demand",
                            "address": 0x00B0,
                            "mirrors": [0x00D0],
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "description": (
                                "Throttle demand axis synced across torque validation copies."
                            ),
                            "scaling": {
                                "units": "%",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-idle-2d",
                        "type": "2D",
                        "name": "Target Idle Speed",
                        "category": "Idle",
                        "description": "Target idle RPM versus coolant temperature.",
                        "address": 0x0300,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 4,
                        "size_y": 1,
                        "scaling": {
                            "units": "RPM",
                            "expression": "x*25",
                            "to_raw": "x/25",
                            "format": "0",
                        },
                        "x_axis": {
                            "kind": "rom",
                            "name": "Coolant Temp",
                            "address": 0x0310,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 4,
                            "channel_key": "coolant_temp_c",
                            "scaling": {
                                "units": "C",
                                "expression": "x-40",
                                "to_raw": "x+40",
                                "format": "0",
                            },
                        },
                    },
                    {
                        "id": "tbl-rev-1d",
                        "type": "1D",
                        "name": "Rev Limiter",
                        "category": "Diagnostics",
                        "description": "Fuel-cut engine speed limit.",
                        "address": 0x0320,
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
                ],
            }
        ],
    }

    pack_path = tmp_path / "syn01-rom-defs.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2) + "\n", encoding="utf-8")

    pack = rom_defs.load_json_definition_pack(pack_path)
    rom_def = pack.by_id("SYN01")
    assert rom_def is not None and rom_def.checksum_layout is not None

    buf = bytearray(rom_size)
    buf[0x0010:0x0015] = b"SYN01"
    # Shared axes (load %, RPM)
    buf[0x0080:0x0084] = bytes([20, 45, 70, 95])
    struct.pack_into(">4H", buf, 0x0090, 1200, 2400, 4200, 6200)
    # Mirrored torque axes
    buf[0x00A0:0x00A4] = bytes([10, 35, 65, 100])
    buf[0x00C0:0x00C4] = bytes([10, 35, 65, 100])
    buf[0x00B0:0x00B4] = bytes([15, 40, 70, 95])
    buf[0x00D0:0x00D4] = bytes([15, 40, 70, 95])
    # 3D maps
    buf[0x0100:0x0110] = bytes(range(10, 26))
    buf[0x0140:0x0150] = bytes(range(30, 46))
    torq_data = bytes(range(40, 56))
    buf[0x0200:0x0210] = torq_data
    buf[0x0240:0x0250] = torq_data
    # 2D idle curve + axis
    buf[0x0300:0x0304] = bytes([52, 40, 32, 28])
    buf[0x0310:0x0314] = bytes([40, 70, 110, 130])
    # 1D rev limiter
    struct.pack_into(">H", buf, 0x0320, 7200)

    stamped = rom_checksums.recalculate_checksums(buf, rom_def.checksum_layout)
    rom_path = tmp_path / "syn01.bin"
    rom_path.write_bytes(stamped)
    return pack_path, rom_path
