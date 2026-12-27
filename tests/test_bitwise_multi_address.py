"""Tests for multi-address BitwiseSwitch controls, per-bit descriptions, and bit search."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from nulz_studio_sdk.rom import TableDefProtocol

from nulz.rom.codec import match_bitwise_bit_names, normalize_bitwise_bit_name
from nulz.rom.defs import load_definition_pack
from nulz.rom.engine import RomSession
from nulz.rom.manager import copy_table_between_sessions
from nulz.rom.ops_compare import compare_table_availability, read_param_compare_info
from nulz.rom.ops_view import compute_diff_summary

if TYPE_CHECKING:
    from pathlib import Path


def _write_multi_bitwise_pack(tmp_path: Path) -> tuple[Path, Path, Path]:
    pack_json = tmp_path / "semantic_dtc.json"
    pack_data = {
        "schema_version": 1,
        "roms": [
            {
                "rom_id": {
                    "xmlid": "BWM1",
                    "internal_id_address": 0,
                    "internal_id_string": "BWM1",
                    "file_size": 64,
                },
                "tables": [
                    {
                        "id": "dtc:catalyst",
                        "type": "BitwiseSwitch",
                        "name": "Catalyst & Rear O2 Monitors",
                        "category": "Diagnostics / DTC",
                        "description": "Catalyst efficiency and downstream O2 monitor flags.",
                        "address": None,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "bits": [
                            {
                                "name": "P0420 - Catalyst Efficiency Bank 1",
                                "position": 6,
                                "address": "0x20",
                                "description": "Disables Bank 1 catalyst monitor and rear-O2 trim.",
                            },
                            {
                                "name": "P0430 - Catalyst Efficiency Bank 2",
                                "position": 5,
                                "address": 0x20,
                                "description": "Disables Bank 2 catalyst monitor and rear-O2 trim.",
                            },
                            {
                                "name": "P0138 - Rear O2 High Voltage Bank 1",
                                "position": 1,
                                "address": 0x22,
                                "description": "Monitors downstream O2 high-voltage faults.",
                            },
                        ],
                    },
                    {
                        "id": "dtc:misfire",
                        "type": "BitwiseSwitch",
                        "name": "Misfire & Ignition Monitors",
                        "category": "Diagnostics / DTC",
                        "description": "Engine misfire detection monitors.",
                        "address": 0x20,
                        "storage_type": "uint8",
                        "endian": "big",
                        "size_x": 1,
                        "size_y": 1,
                        "bits": [
                            {
                                "name": "P0300 - Multiple Cylinder Misfire",
                                "position": 7,
                                "address": 0x20,
                                "description": "Master misfire switch also gating P0301-P0306.",
                            },
                            {
                                "name": "P0350 - Ignition Primary Circuit",
                                "position": 0,
                                "address": 0x23,
                                "description": "Ignition coil primary circuit diagnostics.",
                            },
                        ],
                    },
                ],
            }
        ],
    }
    pack_json.write_text(json.dumps(pack_data), encoding="utf-8")

    bin_a = tmp_path / "bwm1_a.bin"
    buf_a = bytearray(64)
    buf_a[0:4] = b"BWM1"
    # Byte 0x20: bit7=1 (P0300), bit6=1 (P0420), bit5=0 (P0430), bit0=1 (unlisted preserved)
    buf_a[0x20] = 0b1100_0001
    # Byte 0x22: bit1=1 (P0138), bit4=1 (unlisted preserved)
    buf_a[0x22] = 0b0001_0010
    # Byte 0x23: bit0=1 (P0350)
    buf_a[0x23] = 0b0000_0001
    bin_a.write_bytes(bytes(buf_a))

    bin_b = tmp_path / "bwm1_b.bin"
    buf_b = bytearray(buf_a)
    buf_b[0x20] = 0b1010_0001  # P0420=0, P0430=1
    buf_b[0x22] = 0b0001_0000  # P0138=0
    bin_b.write_bytes(bytes(buf_b))
    return pack_json, bin_a, bin_b


def test_multi_address_bitwise_read_write_isolation_revert_and_undo(tmp_path: Path) -> None:
    pack_json, bin_a, bin_b = _write_multi_bitwise_pack(tmp_path)
    pack = load_definition_pack(pack_json)
    session = RomSession.open_image(bin_a, pack)

    cat = session.definition.table_by_id("dtc:catalyst")
    mis = session.definition.table_by_id("dtc:misfire")
    assert cat is not None and mis is not None
    assert cat.is_multi_address_bitwise
    assert mis.is_multi_address_bitwise
    assert cat.address == 0x20
    assert cat.bitwise_regions == ((0x20, 1), (0x22, 1))
    assert cat.bitwise_address_masks == ((0x20, 0x60), (0x22, 0x02))
    assert cat.byte_length == 2
    assert session.read_table_raw_bytes(cat.id) == bytes([0b1100_0001, 0b0001_0010])

    # Search matches table name, bit name, and bit description.
    assert cat.matches_query("p0420")
    assert cat.matches_query("rear-o2 trim")
    assert mis.matches_query("p0301-p0306")
    assert not mis.matches_query("p0420")

    # Initial state matches stock bytes.
    assert session.read_bitwise_state(cat.id) == {
        "P0420 - Catalyst Efficiency Bank 1": True,
        "P0430 - Catalyst Efficiency Bank 2": False,
        "P0138 - Rear O2 High Voltage Bank 1": True,
    }

    # Edit both groups sharing byte 0x20 and verify strict bit isolation.
    session.write_bitwise_bit(cat.id, "P0420 - Catalyst Efficiency Bank 1", enabled=False)
    session.write_bitwise_bit(cat.id, "P0138 - Rear O2 High Voltage Bank 1", enabled=False)
    session.write_bitwise_bit(mis.id, "P0300 - Multiple Cylinder Misfire", enabled=False)

    # Unlisted bits (0x20 bit0 and 0x22 bit4) stay intact.
    assert session.working[0x20] == 0b0000_0001
    assert session.working[0x22] == 0b0001_0000
    assert session.is_table_modified(cat.id)
    assert session.is_table_modified(mis.id)

    diffs = {d.table_id: d for d in compute_diff_summary(session)}
    assert diffs[cat.id].changed_cells == 2
    assert diffs[cat.id].total_cells == 3
    assert diffs[mis.id].changed_cells == 1
    assert diffs[mis.id].total_cells == 2

    # Short-term baseline + undo_short_term restores only cat's owned bits.
    session.capture_short_term_baseline(cat.id)
    session.write_bitwise_bit(cat.id, "P0430 - Catalyst Efficiency Bank 2", enabled=True)
    assert session.working[0x20] == 0b0010_0001
    assert session.undo_short_term(cat.id)
    assert session.working[0x20] == 0b0000_0001
    assert not session.read_bitwise_state(mis.id)["P0300 - Multiple Cylinder Misfire"]

    # Reverting cat restores ONLY cat's bits in 0x20 and 0x22, preserving mis's edit in 0x20!
    assert session.revert_table(cat.id)
    assert not session.is_table_modified(cat.id)
    assert session.is_table_modified(mis.id)
    assert session.working[0x20] == 0b0100_0001  # P0420 back to 1, P0300 still 0, bit0 still 1
    assert session.working[0x22] == 0b0001_0010  # P0138 back to 1, bit4 still 1

    # Undo/redo round-trip.
    assert session.undo()
    assert session.is_table_modified(cat.id)
    assert session.redo()
    assert not session.is_table_modified(cat.id)

    # Cross-ROM copy copies bit values cleanly by name across multi-address bits.
    sess_b = RomSession.open_image(bin_b, pack)
    res = copy_table_between_sessions(sess_b, cat.id, session, cat.id)
    assert res.cells_copied == 3
    assert session.read_bitwise_state(cat.id) == sess_b.read_bitwise_state(cat.id)
    assert not session.read_bitwise_state(mis.id)["P0300 - Multiple Cylinder Misfire"]


def test_multi_address_bitwise_rejects_mirrors_and_negative_address(tmp_path: Path) -> None:
    bad_mirrors = tmp_path / "bad_mirrors.json"
    bad_mirrors.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "BAD1",
                            "internal_id_address": 0,
                            "internal_id_string": "BAD1",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "t1",
                                "type": "BitwiseSwitch",
                                "name": "Bad Multi Mirrors",
                                "category": "Diagnostics",
                                "address": 0x10,
                                "mirrors": [0x20],
                                "storage_type": "uint8",
                                "bits": [
                                    {"name": "A", "position": 0, "address": 0x10},
                                    {"name": "B", "position": 1, "address": 0x11},
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot define mirrors"):
        load_definition_pack(bad_mirrors)

    bad_addr = tmp_path / "bad_addr.json"
    bad_addr.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "BAD2",
                            "internal_id_address": 0,
                            "internal_id_string": "BAD2",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "t2",
                                "type": "BitwiseSwitch",
                                "name": "Bad Bit Address",
                                "category": "Diagnostics",
                                "address": 0x10,
                                "storage_type": "uint8",
                                "bits": [{"name": "A", "position": 0, "address": -1}],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-negative"):
        load_definition_pack(bad_addr)


def test_cross_rom_bitwise_diff_and_copy_normalize_advisory_tags(tmp_path: Path) -> None:
    assert (
        normalize_bitwise_bit_name(
            "P0011 - Intake Valve Timing (Primary) [CAUTION: VVEL/LTFT shift]"
        )
        == "p0011 - intake valve timing (primary)"
    )
    assert (
        normalize_bitwise_bit_name("P0605 - ECM ROM [NOTE: secondary checksum flag remains active]")
        == "p0605 - ecm rom"
    )
    # Ambiguous stripped names on either side do not cross-wire.
    assert (
        match_bitwise_bit_names(
            ["Flag A [NOTE: 1]", "Flag A [NOTE: 2]"],
            ["Flag A"],
        )
        == {}
    )
    assert (
        match_bitwise_bit_names(
            ["Flag A"],
            ["Flag A [NOTE: 1]", "Flag A [NOTE: 2]"],
        )
        == {}
    )

    pack_json = tmp_path / "cross_rom_tags.json"
    pack_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "ROMA",
                            "internal_id_address": 0,
                            "internal_id_string": "ROMA",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "dtc:vvt",
                                "type": "BitwiseSwitch",
                                "name": "Valve Timing & Camshafts",
                                "category": "Diagnostics / DTC",
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 1,
                                "size_y": 1,
                                "bits": [
                                    {
                                        "name": "P0011 - Intake Valve Timing Bank 1 (Primary)",
                                        "position": 3,
                                        "address": 0x20,
                                    },
                                    {
                                        "name": "P0605 - ECM ROM (Periodic Checksum)",
                                        "position": 7,
                                        "address": 0x21,
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "rom_id": {
                            "xmlid": "ROMB",
                            "internal_id_address": 0,
                            "internal_id_string": "ROMB",
                            "file_size": 64,
                        },
                        "tables": [
                            {
                                "id": "dtc:vvt",
                                "type": "BitwiseSwitch",
                                "name": "Valve Timing & Camshafts",
                                "category": "Diagnostics / DTC",
                                "storage_type": "uint8",
                                "endian": "big",
                                "size_x": 1,
                                "size_y": 1,
                                "bits": [
                                    {
                                        "name": (
                                            "P0011 - Intake Valve Timing Bank 1 (Primary) "
                                            "[CAUTION: VVEL/LTFT shift if both P0011 & P0021 off]"
                                        ),
                                        "position": 3,
                                        "address": 0x30,
                                    },
                                    {
                                        "name": (
                                            "P0605 - ECM ROM (Periodic Checksum) "
                                            "[NOTE: secondary checksum flag remains active]"
                                        ),
                                        "position": 7,
                                        "address": 0x31,
                                    },
                                ],
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    bin_a = tmp_path / "roma.bin"
    buf_a = bytearray(64)
    buf_a[0:4] = b"ROMA"
    buf_a[0x20] = 0b0000_1000  # P0011=1
    buf_a[0x21] = 0b1000_0000  # P0605=1
    bin_a.write_bytes(bytes(buf_a))

    bin_b = tmp_path / "romb.bin"
    buf_b = bytearray(64)
    buf_b[0:4] = b"ROMB"
    buf_b[0x30] = 0b0000_0000  # P0011=0
    buf_b[0x31] = 0b1000_0000  # P0605=1
    bin_b.write_bytes(bytes(buf_b))

    pack = load_definition_pack(pack_json)
    sess_a = RomSession.open_image(bin_a, pack)
    sess_b = RomSession.open_image(bin_b, pack)
    tbl_a = sess_a.definition.table_by_id("dtc:vvt")
    assert tbl_a is not None
    assert isinstance(tbl_a, TableDefProtocol)

    sess_a.set_compare_session(sess_b)
    assert compare_table_availability(sess_a, "dtc:vvt") == (True, "")
    cmp_info = read_param_compare_info(sess_a, "dtc:vvt")
    assert cmp_info.available is True
    assert cmp_info.differs is True
    assert cmp_info.differing_bits == frozenset({"P0011 - Intake Valve Timing Bank 1 (Primary)"})
    assert cmp_info.compare_bits == {
        "P0011 - Intake Valve Timing Bank 1 (Primary)": False,
        "P0605 - ECM ROM (Periodic Checksum)": True,
    }
    diffs = {d.table_id: d for d in compute_diff_summary(sess_a, against="compare")}
    assert "dtc:vvt" in diffs
    assert diffs["dtc:vvt"].changed_cells == 1
    assert diffs["dtc:vvt"].total_cells == 2

    res = copy_table_between_sessions(sess_b, "dtc:vvt", sess_a, "dtc:vvt")
    assert res.warnings == ()
    assert res.cells_copied == 1
    assert sess_a.working[0x20] == 0
    assert sess_a.working[0x21] == 0x80

    # Flipping the [NOTE: ...] bit in sess_b and copying proves it also maps cleanly.
    sess_b.write_bitwise_bit(
        "dtc:vvt",
        "P0605 - ECM ROM (Periodic Checksum) [NOTE: secondary checksum flag remains active]",
        enabled=False,
    )
    res2 = copy_table_between_sessions(sess_b, "dtc:vvt", sess_a, "dtc:vvt")
    assert res2.warnings == ()
    assert res2.cells_copied == 1
    assert sess_a.working[0x21] == 0
