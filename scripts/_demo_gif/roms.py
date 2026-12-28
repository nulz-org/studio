"""Deterministic universal Stock/Stage 1 ROM bundle builder for demo captures."""

from __future__ import annotations

import json
import math
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

ROM_SIZE = 0x6000
LOAD_AXIS: tuple[int, ...] = (15, 25, 35, 45, 55, 65, 75, 85, 95, 105)
RPM_AXIS: tuple[int, ...] = (800, 1200, 1800, 2400, 3200, 4000, 4800, 5600, 6400, 7200)
TPS_AXIS: tuple[int, ...] = (0, 8, 16, 25, 35, 48, 62, 76, 88, 100)
TPS_CURVE: tuple[int, ...] = (0, 5, 12, 22, 35, 52, 70, 84, 94, 100)
ECT_AXIS: tuple[int, ...] = (-20, 0, 20, 40, 60, 80, 90, 100)
IDLE_CURVE: tuple[int, ...] = (58, 50, 44, 38, 33, 29, 28, 28)


@dataclass(frozen=True, slots=True)
class DemoRomBundle:
    """Generated vendor-agnostic definition pack and Stock / Stage 1 ROM binaries."""

    pack_path: Path
    stock_path: Path
    stage1_path: Path


def _axis_load(length: int) -> dict[str, Any]:
    return {
        "kind": "rom",
        "name": "Engine Load",
        "address": 0x0100,
        "storage_type": "uint8",
        "endian": "big",
        "length": length,
        "channel_key": "engine_load_pct",
        "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
    }


def _axis_rpm(length: int) -> dict[str, Any]:
    return {
        "kind": "rom",
        "name": "Engine Speed",
        "address": 0x0120,
        "storage_type": "uint16",
        "endian": "big",
        "length": length,
        "channel_key": "engine_rpm",
        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
    }


def _tables_3d_schema(nx: int, ny: int) -> list[dict[str, Any]]:
    return [
        {
            "id": "tbl-ign-main",
            "type": "3D",
            "name": "High-Octane Ignition Timing",
            "category": "Ignition",
            "description": "Primary spark advance surface vs engine load and RPM.",
            "address": 0x0200,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {
                "units": "deg",
                "expression": "x*0.5-10",
                "to_raw": "(x+10)*2",
                "format": "0.1",
                "fine": 0.5,
                "coarse": 2.0,
            },
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
            "live_tuning": {"live_tunable": True, "mode": "ram_overlay"},
        },
        {
            "id": "tbl-ign-low",
            "type": "3D",
            "name": "Regular-Octane Ignition Timing",
            "category": "Ignition",
            "description": "Knock-fallback spark advance surface.",
            "address": 0x0300,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {
                "units": "deg",
                "expression": "x*0.5-10",
                "to_raw": "(x+10)*2",
                "format": "0.1",
            },
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
            "live_tuning": {"live_tunable": True, "mode": "ram_overlay"},
        },
        {
            "id": "tbl-ign-knock",
            "type": "3D",
            "name": "Knock Retard Limit",
            "category": "Ignition",
            "description": "Maximum closed-loop knock timing retard.",
            "address": 0x0380,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {
                "units": "deg",
                "expression": "x*0.25",
                "to_raw": "x*4",
                "format": "0.1",
            },
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
        },
        {
            "id": "tbl-fuel-main",
            "type": "3D",
            "name": "Target Fuel Lambda",
            "category": "Fueling",
            "description": "Open-loop target equivalence ratio vs load and RPM.",
            "address": 0x0400,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {
                "units": "lambda",
                "expression": "0.70+x*0.002",
                "to_raw": "(x-0.70)/0.002",
                "format": "0.00",
                "fine": 0.01,
                "coarse": 0.05,
            },
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
            "live_tuning": {"live_tunable": True, "mode": "ram_overlay"},
        },
        {
            "id": "tbl-fuel-comp",
            "type": "3D",
            "name": "Fuel Compensation (K-Map)",
            "category": "Fueling",
            "description": "Volumetric efficiency fuel trim table.",
            "address": 0x0500,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {
                "units": "%",
                "expression": "x*0.5+60",
                "to_raw": "(x-60)*2",
                "format": "0.1",
            },
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
            "live_tuning": {"live_tunable": True, "mode": "ram_overlay"},
        },
        {
            "id": "tbl-cam-intake",
            "type": "3D",
            "name": "Intake Cam Advance (VTC)",
            "category": "Cam Timing",
            "description": "Target intake camshaft phase advance vs load and RPM.",
            "address": 0x0600,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {"units": "deg", "expression": "x*0.5", "to_raw": "x*2", "format": "0.1"},
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
            "live_tuning": {"live_tunable": True, "mode": "ram_overlay"},
        },
        {
            "id": "tbl-cam-exhaust",
            "type": "3D",
            "name": "Exhaust Cam Retard (eVTC)",
            "category": "Cam Timing",
            "description": "Target exhaust camshaft phase retard.",
            "address": 0x0700,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": nx,
            "size_y": ny,
            "scaling": {"units": "deg", "expression": "x*0.5", "to_raw": "x*2", "format": "0.1"},
            "x_axis": _axis_load(nx),
            "y_axis": _axis_rpm(ny),
        },
    ]


def _tables_2d_and_params_schema(tps_len: int, ect_len: int) -> list[dict[str, Any]]:
    return [
        {
            "id": "tbl-inj-dead",
            "type": "2D",
            "name": "Injector Latency vs Voltage",
            "category": "Fueling",
            "description": "Dead-time compensation by battery voltage.",
            "address": 0x0840,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": ect_len,
            "size_y": 1,
            "scaling": {
                "units": "ms",
                "expression": "x*0.02",
                "to_raw": "x/0.02",
                "format": "0.00",
            },
            "x_axis": {
                "kind": "rom",
                "name": "Battery",
                "address": 0x0860,
                "storage_type": "uint8",
                "endian": "big",
                "length": ect_len,
                "scaling": {"units": "V", "expression": "x*0.1", "to_raw": "x*10", "format": "0.1"},
            },
        },
        {
            "id": "tbl-dbw-2d",
            "type": "2D",
            "name": "Drive-by-Wire Torque Request",
            "category": "Throttle & Airflow",
            "description": "Requested torque % versus pedal/throttle position.",
            "address": 0x0800,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": tps_len,
            "size_y": 1,
            "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
            "x_axis": {
                "kind": "rom",
                "name": "Throttle",
                "address": 0x0820,
                "storage_type": "uint8",
                "endian": "big",
                "length": tps_len,
                "channel_key": "throttle_pct",
                "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
            },
            "live_tuning": {"live_tunable": True, "mode": "ram_overlay"},
        },
        {
            "id": "tbl-maf-2d",
            "type": "2D",
            "name": "MAF Sensor Transfer Curve",
            "category": "Throttle & Airflow",
            "description": "Mass airflow calibration vs sensor voltage.",
            "address": 0x0880,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": tps_len,
            "size_y": 1,
            "scaling": {"units": "g/s", "expression": "x*2", "to_raw": "x/2", "format": "0"},
            "x_axis": {
                "kind": "rom",
                "name": "MAF Voltage",
                "address": 0x0820,
                "storage_type": "uint8",
                "endian": "big",
                "length": tps_len,
                "scaling": {
                    "units": "V",
                    "expression": "x*0.05",
                    "to_raw": "x*20",
                    "format": "0.1",
                },
            },
        },
        {
            "id": "tbl-idle-2d",
            "type": "2D",
            "name": "Target Idle Speed (Drive)",
            "category": "Idle",
            "description": "Target idle RPM vs coolant temperature.",
            "address": 0x08A0,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": ect_len,
            "size_y": 1,
            "scaling": {"units": "RPM", "expression": "x*25", "to_raw": "x/25", "format": "0"},
            "x_axis": {
                "kind": "rom",
                "name": "Coolant Temp",
                "address": 0x08C0,
                "storage_type": "uint8",
                "endian": "big",
                "length": ect_len,
                "channel_key": "coolant_temp_c",
                "scaling": {"units": "C", "expression": "x-40", "to_raw": "x+40", "format": "0"},
            },
        },
        {
            "id": "tbl-rev-1d",
            "type": "1D",
            "name": "Rev Limiter",
            "category": "Limits",
            "description": "Fuel-cut engine speed limit.",
            "address": 0x0900,
            "storage_type": "uint16",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
            "live_tuning": {
                "live_tunable": True,
                "mode": "direct_scalar",
                "protocol_meta": {"scalar_id": 0, "sub_off": 0},
            },
        },
        {
            "id": "tbl-launch-1d",
            "type": "1D",
            "name": "Launch Control RPM",
            "category": "Limits",
            "description": "Stationary launch rev limit.",
            "address": 0x0904,
            "storage_type": "uint16",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
        },
        {
            "id": "tbl-feature-flags",
            "type": "BitwiseSwitch",
            "name": "Calibration Feature Flags",
            "category": "Feature Switches",
            "description": "Multi-address calibration feature toggles.",
            "address": 0x0908,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "bits": [
                {
                    "position": 0,
                    "name": "Launch Control Limiter",
                    "description": "Enable stationary two-step rev cut.",
                },
                {
                    "position": 1,
                    "name": "Flat-Foot Shift Cut",
                    "description": "Hold boost during full-throttle upshifts.",
                },
                {
                    "position": 2,
                    "name": "Closed-Loop Wideband O2",
                    "address": 0x0909,
                    "description": "Trim open-loop lambda target from wideband feedback.",
                },
            ],
        },
        {
            "id": "tbl-speed-1d",
            "type": "1D",
            "name": "Speed Limiter",
            "category": "Vehicle & Thermal",
            "description": "Top vehicle speed cut threshold.",
            "address": 0x0902,
            "storage_type": "uint16",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "km/h", "expression": "x", "to_raw": "x", "format": "0"},
        },
        {
            "id": "tbl-fan-1d",
            "type": "1D",
            "name": "Cooling Fan High On",
            "category": "Vehicle & Thermal",
            "description": "High-speed radiator fan activation coolant temp.",
            "address": 0x0906,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "C", "expression": "x-40", "to_raw": "x+40", "format": "0"},
        },
        {
            "id": "tbl-fan-low-1d",
            "type": "1D",
            "name": "Cooling Fan Low On",
            "category": "Vehicle & Thermal",
            "description": "Low-speed radiator fan activation coolant temp.",
            "address": 0x0907,
            "storage_type": "uint8",
            "endian": "big",
            "size_x": 1,
            "size_y": 1,
            "scaling": {"units": "C", "expression": "x-40", "to_raw": "x+40", "format": "0"},
        },
    ]


def _encode_3d_surfaces(*, stage1: bool) -> dict[int, bytes]:
    ign_hi, ign_lo, knock_lim = bytearray(), bytearray(), bytearray()
    fuel_lam, fuel_k = bytearray(), bytearray()
    cam_in, cam_ex = bytearray(), bytearray()
    for rpm in RPM_AXIS:
        for load in LOAD_AXIS:
            r_n = (rpm - 800.0) / 6400.0
            l_n = (load - 15.0) / 90.0
            cruise_ridge = (
                9.0
                * math.exp(-(((l_n - 0.22) / 0.28) ** 2))
                * math.sin(min(1.0, r_n * 1.15) * math.pi * 0.85)
            )
            tq_valley = -5.5 * math.exp(-(((r_n - 0.52) / 0.22) ** 2)) * (l_n**1.4)
            deg = 13.0 + 20.5 * (r_n**0.85) - 16.0 * (l_n**1.15) + cruise_ridge + tq_valley

            lam = (
                1.00
                - 0.04 * (l_n**2)
                - 0.16 * max(0.0, (load - 45.0) / 60.0) ** 1.25
                - 0.045 * (r_n**1.2) * l_n
            )
            lam = max(0.76, min(1.00, lam))
            k_val = 96.0 + 14.0 * math.sin(r_n * math.pi) * (0.4 + 0.6 * l_n)
            cam_wave = math.sin(min(1.0, (rpm - 800.0) / 5400.0) * math.pi)
            cam = 36.0 * cam_wave * (0.35 + 0.65 * l_n)
            cam_e = 18.0 * math.sin(min(1.0, (rpm - 1200.0) / 5600.0) * math.pi) * l_n

            if stage1 and load >= 65 and rpm >= 2400:
                bump = (
                    2.5
                    * math.exp(-(((rpm - 4600.0) / 2400.0) ** 2))
                    * min(1.0, (load - 55.0) / 30.0)
                )
                deg += round(bump * 2.0) / 2.0
                lam = max(0.76, lam - 0.02)
                cam += 3.5

            deg = max(4.0, min(44.0, deg))
            ign_hi.append(round((deg + 10.0) * 2.0))
            ign_lo.append(round((max(2.0, deg - 4.0) + 10.0) * 2.0))
            knock_lim.append(round((4.0 + 8.0 * l_n) * 4.0))
            fuel_lam.append(round((lam - 0.70) / 0.002))
            fuel_k.append(round((k_val - 60.0) * 2.0))
            cam_in.append(round(max(0.0, min(50.0, cam)) * 2.0))
            cam_ex.append(round(max(0.0, min(35.0, cam_e)) * 2.0))

    return {
        0x0200: bytes(ign_hi),
        0x0300: bytes(ign_lo),
        0x0380: bytes(knock_lim),
        0x0400: bytes(fuel_lam),
        0x0500: bytes(fuel_k),
        0x0600: bytes(cam_in),
        0x0700: bytes(cam_ex),
    }


def _make_rom_image(*, stage1: bool) -> bytes:
    buf = bytearray(ROM_SIZE)
    buf[0x0010:0x0015] = b"ECU01"
    buf[0x0100 : 0x0100 + len(LOAD_AXIS)] = bytes(LOAD_AXIS)
    struct.pack_into(f">{len(RPM_AXIS)}H", buf, 0x0120, *RPM_AXIS)

    for base_addr, payload in _encode_3d_surfaces(stage1=stage1).items():
        buf[base_addr : base_addr + len(payload)] = payload

    buf[0x0800 : 0x0800 + len(TPS_CURVE)] = bytes(TPS_CURVE)
    buf[0x0820 : 0x0820 + len(TPS_AXIS)] = bytes(TPS_AXIS)
    buf[0x0840 : 0x0840 + len(ECT_AXIS)] = bytes([95, 78, 64, 52, 44, 38, 34, 31])
    buf[0x0860 : 0x0860 + len(ECT_AXIS)] = bytes([80, 95, 110, 120, 130, 140, 150, 160])
    buf[0x0880 : 0x0880 + len(TPS_CURVE)] = bytes([3, 8, 16, 28, 44, 66, 94, 130, 174, 224])
    buf[0x08A0 : 0x08A0 + len(IDLE_CURVE)] = bytes(IDLE_CURVE)
    buf[0x08C0 : 0x08C0 + len(ECT_AXIS)] = bytes([v + 40 for v in ECT_AXIS])
    struct.pack_into(">H", buf, 0x0900, 7600 if stage1 else 7400)
    struct.pack_into(">H", buf, 0x0902, 280 if stage1 else 180)
    struct.pack_into(">H", buf, 0x0904, 4200 if stage1 else 0)
    buf[0x0906] = (92 if stage1 else 98) + 40
    buf[0x0907] = (86 if stage1 else 92) + 40
    # Multi-address BitwiseSwitch flags: 0x0908 bits 0..1 differ vs stock; 0x0909 bit 2 enabled.
    buf[0x0908] = 0b0000_0011 if stage1 else 0b0000_0000
    buf[0x0909] = 0b0000_0100
    return bytes(buf)


def build_demo_roms(out_dir: Path) -> DemoRomBundle:
    """Build deterministic universal 10x10 Stock + Stage 1 ROM pair and definition pack."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tables = [
        *_tables_3d_schema(len(LOAD_AXIS), len(RPM_AXIS)),
        *_tables_2d_and_params_schema(len(TPS_AXIS), len(ECT_AXIS)),
    ]
    pack_doc: dict[str, Any] = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "ECU01",
                    "internal_id_address": 0x0010,
                    "internal_id_string": "ECU01",
                    "ecu_id": "ECU-DEMO-01",
                    "case_id": "BENCH-01",
                    "make": "Generic",
                    "model": "BenchECU",
                    "submodel": "I4-2.0T",
                    "market": "WW",
                    "transmission": "6MT",
                    "memmodel": "MCU32",
                    "endian": "big",
                    "file_size": ROM_SIZE,
                },
                "live_tuning": {
                    "protocol": "demo_ramtune_v1",
                    "allowed_windows": [[0x0200, 0x0920]],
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
                                "name": "rev_limiter",
                                "rom_addr": 0x0900,
                                "width": 2,
                            }
                        ],
                    },
                },
                "tables": tables,
            }
        ],
    }

    pack_path = out_dir / "demo-ecu-defs.json"
    pack_path.write_text(json.dumps(pack_doc, indent=2) + "\n", encoding="utf-8", newline="\n")

    stock_path = out_dir / "ecu01_stock.bin"
    stage1_path = out_dir / "ecu01_stage1.bin"
    stock_path.write_bytes(_make_rom_image(stage1=False))
    stage1_path.write_bytes(_make_rom_image(stage1=True))
    return DemoRomBundle(pack_path=pack_path, stock_path=stock_path, stage1_path=stage1_path)
